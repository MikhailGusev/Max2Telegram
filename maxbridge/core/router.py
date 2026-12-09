"""Роутер — сердце моста. Гоняет сообщения в обе стороны.

MAX -> Telegram:
    транспорт -> дедупликация -> правила -> (AI) -> запись в БД ->
    доставка в тему форума -> автоответ и отметка о прочтении (если не стелс)

Telegram -> MAX:
    ответ в теме -> определяем чат -> отправляем от имени владельца ->
    помечаем переписку отвеченной (снимает эскалацию и радар незакрытых)
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from ..config import Config
from ..db import Storage
from ..models import MaxMessage
from ..transports.base import MaxTransport
from . import rules
from .rules import Verdict
from .ai import AiAssistant
from .rules import Verdict

log = logging.getLogger("maxbridge.router")


def is_service_message(message: MaxMessage) -> bool:
    """Нет текста и нет «настоящих» вложений — только системные (CONTROL) или ничего."""
    if (message.text or "").strip():
        return False
    return all(a.kind == "system" for a in message.attachments)


class TelegramSink(Protocol):
    """То, что роутер ожидает от Telegram-стороны."""

    async def deliver(self, message: MaxMessage, verdict: Verdict) -> int | None: ...

    async def deliver_mirror(
        self, message: MaxMessage, tg_chat_id: int, *, data: bytes | None = None, filename: str = ""
    ) -> int | None: ...

    async def deliver_copy(
        self, message: MaxMessage, data: bytes | None = None, filename: str = ""
    ) -> int | None: ...


class Router:
    def __init__(
        self,
        config: Config,
        storage: Storage,
        transport: MaxTransport,
        ai: AiAssistant,
    ) -> None:
        self.config = config
        self.storage = storage
        self.transport = transport
        self.ai = ai
        self.telegram: TelegramSink | None = None
        self.billing: Any = None
        self._seen: set[tuple[int, str]] = set()
        # что мы сами положили в зеркальные группы MAX — их эхо не возвращаем в TG
        self._mirror_sent: set[tuple[int, str]] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._mirror_inflight: dict[int, int] = {}
        self.assistant: Any = None  # AssistantGateway, если включён (ASSISTANT_TAGS)

    #: сколько ждать ответа на нашу отправку, прежде чем решить, что «своё»
    #: сообщение в зеркальной группе написано владельцем в приложении MAX
    MIRROR_ECHO_WAIT = 3.0

    def attach_telegram(self, sink: TelegramSink) -> None:
        self.telegram = sink

    def attach_billing(self, billing: Any) -> None:
        self.billing = billing

    # ------------------------------------------------------- MAX -> Telegram
    async def handle_max_message(self, message: MaxMessage) -> None:
        key = (message.chat_id, str(message.message_id))
        if key in self._seen:
            return
        self._seen.add(key)
        if len(self._seen) > 5000:  # не даём множеству расти бесконечно
            self._seen = set(list(self._seen)[-2000:])

        # служебные сообщения MAX («контакт теперь в MAX» и т.п.: без текста,
        # только системное вложение) и пустые — не доставляем. Именно они
        # плодили мусорные темы «MAX 473269620» с «· неизвестный 📎 system».
        if not message.outgoing and is_service_message(message):
            log.debug("служебное сообщение в чате %s — не доставляю", message.chat_id)
            return

        if self.assistant is not None and not message.outgoing:
            # отдельной задачей: скачивание скриншотов не должно задерживать доставку
            task = asyncio.create_task(self._to_assistant(message))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        mirror = self.storage.mirror_by_max(message.chat_id)
        if mirror is not None:
            await self._handle_mirror(message, int(mirror["tg_chat_id"]))
            return

        title = message.chat_title or self.transport.chat_title(message.chat_id)
        if not title:
            known = self.storage.get_chat(message.chat_id)
            title = known["title"] if known else ""
        message.chat_title = title
        self.storage.upsert_chat(message.chat_id, title, message.chat_kind)

        # своё же сообщение (отправлено с телефона) — просто фиксируем и
        # считаем переписку отвеченной
        if message.outgoing:
            self.storage.save_message(message)
            self.storage.mark_chat_answered(message.chat_id)
            return

        verdict = rules.classify(message, self.storage)
        verdict = await self._maybe_refine(message, verdict)

        row_id = self.storage.save_message(
            message,
            priority=verdict.priority,
            intent=verdict.intent,
            needs_reply=verdict.needs_reply,
        )
        if row_id is None:  # такое сообщение уже лежит в базе
            return

        if self.telegram is not None:
            try:
                tg_id = await self.telegram.deliver(message, verdict)
                if tg_id:
                    self.storage.link_tg_message(row_id, tg_id)
            except Exception:  # noqa: BLE001 - доставка не должна ронять приём
                log.exception("не смог доставить сообщение в Telegram")

        if verdict.autoreply:
            await self._autoreply(message, verdict.autoreply)

        if not self.config.stealth_mode:
            try:
                await self.transport.mark_read(message.chat_id, str(message.message_id))
            except Exception as exc:  # noqa: BLE001
                log.debug("не смог пометить прочитанным: %s", exc)

    async def _to_assistant(self, message: MaxMessage) -> None:
        try:
            await self.assistant.consider(message)
        except Exception:  # noqa: BLE001 - помощник не должен ронять приём
            log.exception("помощник: вопрос не принят")

    # ------------------------------------------------------- зеркальные группы
    async def _handle_mirror(self, message: MaxMessage, tg_chat_id: int) -> None:
        """Сообщение из зеркальной группы MAX -> в связанную группу Telegram.

        Не идёт в личный форум владельца, без приоритетов и AI: это общая
        группа, в Telegram её и так видят все. Своё сообщение (с моего
        аккаунта) — либо эхо того, что мост переложил из TG (его пропускаем),
        либо владелец написал прямо в MAX (его показываем в TG).
        """
        message.chat_title = message.chat_title or self.transport.chat_title(message.chat_id)
        if message.outgoing and not message.sender_name:
            # в общей группе «Я» непонятно — подписываем настоящим именем
            message.sender_name = self.transport.my_name()
        if self.telegram is None:
            self.storage.save_message(message)
            return
        if message.outgoing:
            task = asyncio.create_task(self._mirror_own_later(message, tg_chat_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return
        await self._deliver_mirror(message, tg_chat_id)
        await self._mirror_to_inbox(message)

    async def _mirror_to_inbox(self, message: MaxMessage) -> None:
        """Копия в личный форум владельца — если для этой группы включён контроль."""
        mirror = self.storage.mirror_by_max(message.chat_id)
        row_id = self.storage.save_message(message)
        if mirror is None or not mirror["inbox"] or self.telegram is None:
            return
        try:
            tg_id = await self.telegram.deliver(message, Verdict())
        except Exception:  # noqa: BLE001
            log.exception("зеркало: копия в личный форум не ушла")
            return
        if tg_id and row_id:
            self.storage.link_tg_message(row_id, tg_id)

    async def _mirror_own_later(self, message: MaxMessage, tg_chat_id: int) -> None:
        # эхо может прийти раньше, чем ответ на нашу же отправку — подождём,
        # пока в этот чат не закончатся наши отправки (большой файл — долго)
        await asyncio.sleep(self.MIRROR_ECHO_WAIT)
        for _ in range(240):
            if not self._mirror_inflight.get(message.chat_id):
                break
            await asyncio.sleep(0.5)
        if (message.chat_id, str(message.message_id)) in self._mirror_sent:
            return
        await self._deliver_mirror(message, tg_chat_id)
        await self._mirror_to_inbox(message)

    async def _deliver_mirror(self, message: MaxMessage, tg_chat_id: int) -> None:
        assert self.telegram is not None
        try:
            tg_id = await self.telegram.deliver_mirror(message, tg_chat_id)
        except Exception:  # noqa: BLE001 - доставка не должна ронять приём
            log.exception("зеркало: не смог переложить сообщение из MAX в Telegram")
            return
        if tg_id:
            self.storage.link_mirror_msg(message.chat_id, str(message.message_id), tg_chat_id, tg_id)

    async def mirror_send(
        self, chat_id: int, text: str, *, reply_to: str = "", author: str = "", bold: int = 0
    ) -> str:
        """Текст из зеркальной TG-группы -> в группу MAX (эхо не вернётся).

        author — кто написал в TG (для копии в личном форуме), bold — сколько
        первых символов выделить жирным в MAX (имя автора)."""
        self._mirror_inflight[chat_id] = self._mirror_inflight.get(chat_id, 0) + 1
        try:
            message_id = await self.send_to_max(
                chat_id, text, reply_to=reply_to, mirror_out=False, bold=bold
            )
            self.remember_mirror_sent(chat_id, message_id)
            await self._sent_to_inbox(chat_id, message_id, text, author=author)
            return message_id
        finally:
            self._mirror_inflight[chat_id] -= 1

    async def mirror_send_media(
        self,
        chat_id: int,
        data: bytes,
        *,
        filename: str,
        kind: str,
        caption: str,
        reply_to: str = "",
        author: str = "",
        bold: int = 0,
    ) -> str:
        self._mirror_inflight[chat_id] = self._mirror_inflight.get(chat_id, 0) + 1
        try:
            message_id = await self.send_media_to_max(
                chat_id, data, filename=filename, kind=kind, caption=caption, reply_to=reply_to,
                mirror_out=False, bold=bold,
            )
            self.remember_mirror_sent(chat_id, message_id)
            await self._sent_to_inbox(
                chat_id, message_id, caption, data=data, filename=filename, author=author
            )
            return message_id
        finally:
            self._mirror_inflight[chat_id] -= 1

    async def _sent_to_inbox(
        self,
        chat_id: int,
        message_id: str,
        text: str,
        *,
        data: bytes | None = None,
        filename: str = "",
        author: str = "",
    ) -> None:
        """То, что мост положил в MAX-группу из Telegram, — в личный форум,
        ровно в том виде, как это видят в MAX (для контроля)."""
        mirror = self.storage.mirror_by_max(chat_id)
        if mirror is None or not mirror["inbox"] or self.telegram is None:
            return
        self._seen.add((chat_id, str(message_id)))  # эхо этого сообщения уже не нужно
        sender = self.transport.my_name() or "Я"
        if author:
            # копия от имени настоящего автора; строку-подпись «Имя (TG)» из
            # текста убираем — она уже в заголовке
            sender = f"{author} (TG)"
            first, _, rest = text.partition("\n")
            if first.startswith(author):
                text = rest
        copy = MaxMessage(
            chat_id=chat_id,
            message_id=str(message_id),
            text=text,
            outgoing=True,
            sender_name=sender,
            chat_title=self.transport.chat_title(chat_id) or str(mirror["title"] or ""),
            chat_kind="chat",
        )
        try:
            # сам файл (а не строка «📎 имя») с отметкой, что он ушёл в MAX
            await self.telegram.deliver_copy(copy, data, filename)
        except Exception:  # noqa: BLE001
            log.exception("зеркало: копия отправленного в личный форум не ушла")

    async def _echo_to_mirror(
        self,
        chat_id: int,
        message_id: str,
        text: str,
        *,
        reply_to: str = "",
        data: bytes | None = None,
        filename: str = "",
    ) -> None:
        """Владелец написал в зеркальную группу MAX из личного MaxBridge ->
        то же сообщение в связанную TG-группу (от его имени, · MAX)."""
        mirror = self.storage.mirror_by_max(chat_id)
        if mirror is None or self.telegram is None or not message_id:
            return
        # если MAX всё-таки пришлёт эхо — не задвоим
        self.remember_mirror_sent(chat_id, message_id)
        tg_chat_id = int(mirror["tg_chat_id"])
        copy = MaxMessage(
            chat_id=chat_id,
            message_id=str(message_id),
            text=text,
            outgoing=True,
            sender_name=self.transport.my_name() or "Я",
            chat_title=self.transport.chat_title(chat_id),
            chat_kind="chat",
            reply_to=reply_to,
        )
        try:
            tg_id = await self.telegram.deliver_mirror(copy, tg_chat_id, data=data, filename=filename)
        except Exception:  # noqa: BLE001 - в MAX уже ушло, TG-копия — вторична
            log.exception("зеркало: не смог продублировать в TG-группу")
            return
        if tg_id:
            self.storage.link_mirror_msg(chat_id, str(message_id), tg_chat_id, tg_id)

    def remember_mirror_sent(self, chat_id: int, message_id: str) -> None:
        if not message_id:
            return
        self._mirror_sent.add((chat_id, str(message_id)))
        if len(self._mirror_sent) > 5000:
            self._mirror_sent = set(list(self._mirror_sent)[-2000:])

    async def _maybe_refine(self, message: MaxMessage, verdict: Verdict) -> Verdict:
        """Спрашиваем модель только там, где правила не дали уверенного ответа."""
        if not self.ai.enabled or not self.config.ai_active:
            return verdict
        # умные AI-приоритеты на каждое входящее — премиум-функция: на free
        # это мгновенно сожгло бы дневной лимит. Free живёт на правилах.
        if self.billing is not None and not self.billing.is_premium(self.config.owner_id):
            return verdict
        if verdict.priority != "normal" or verdict.intent:
            return verdict  # правила уже всё решили — экономим вызов
        if len(message.text.strip()) < 12:
            return verdict

        try:
            refined = await asyncio.wait_for(
                self.ai.classify(
                    message.text, chat=message.chat_title, sender=message.sender_name
                ),
                timeout=20,
            )
        except asyncio.TimeoutError:
            log.debug("AI-классификация не уложилась в таймаут")
            return verdict
        if refined is None:
            return verdict

        verdict.priority = refined.priority
        verdict.intent = refined.intent
        verdict.needs_reply = refined.needs_reply
        verdict.reason = f"AI: {refined.reason}"
        return verdict

    async def _autoreply(self, message: MaxMessage, text: str) -> None:
        try:
            await self.transport.send(message.chat_id, text, reply_to=str(message.message_id))
            log.info("автоответ отправлен в чат %s", message.chat_id)
        except Exception:  # noqa: BLE001
            log.exception("автоответ не ушёл")

    # ------------------------------------------------------- Telegram -> MAX
    async def send_to_max(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: str = "",
        mirror_out: bool = True,
        bold: int = 0,
    ) -> str:
        """Отправляет ответ в MAX и фиксирует его в истории.

        mirror_out: если чат — зеркальная группа, продублировать в её TG-группу.
        Эха от своей же сессии MAX не присылает, поэтому без этого то, что
        владелец пишет в группу из личного MaxBridge, в TG-группу не попадало.
        """
        extra = {"bold": bold} if bold else {}
        message_id = await self.transport.send(chat_id, text, reply_to=reply_to, **extra)
        if mirror_out:
            await self._echo_to_mirror(chat_id, message_id, text, reply_to=reply_to)
        self.storage.save_message(
            MaxMessage(
                chat_id=chat_id,
                message_id=message_id or f"local-{id(text)}",
                text=text,
                outgoing=True,
                chat_title=self.transport.chat_title(chat_id),
            )
        )
        self.storage.mark_chat_answered(chat_id)
        return message_id

    async def send_media_to_max(
        self,
        chat_id: int,
        data: bytes,
        *,
        filename: str,
        kind: str = "file",
        caption: str = "",
        reply_to: str = "",
        mirror_out: bool = True,
        bold: int = 0,
    ) -> str:
        """Отправляет файл в MAX и фиксирует его в истории."""
        extra = {"bold": bold} if bold else {}
        message_id = await self.transport.send_media(
            chat_id, data, filename=filename, kind=kind, caption=caption, reply_to=reply_to, **extra
        )
        if mirror_out:
            await self._echo_to_mirror(
                chat_id, message_id, caption, reply_to=reply_to, data=data, filename=filename
            )
        self.storage.save_message(
            MaxMessage(
                chat_id=chat_id,
                message_id=message_id or f"local-file-{filename}",
                text=caption or f"[{kind}] {filename}",
                outgoing=True,
                chat_title=self.transport.chat_title(chat_id),
            )
        )
        self.storage.mark_chat_answered(chat_id)
        log.info("файл %s (%.0f КБ) отправлен в чат %s", filename, len(data) / 1024, chat_id)
        return message_id

    async def handle_external_reply(self, text: str, sender: str = "") -> str:
        """Ответ, пришедший не из Telegram, а из внешнего канала (WhatsApp).

        Два формата:
            «#42 текст»  — явно указан чат MAX (номер виден в /chats);
            «текст»      — уходит в чат последней эскалации.
        """
        text = text.strip()
        if not text:
            return "пустое сообщение"

        chat_id = 0
        if text.startswith("#"):
            head, _, rest = text[1:].partition(" ")
            if head.lstrip("-").isdigit():
                chat_id, text = int(head), rest.strip()

        if not chat_id:
            stored = self.storage.get("last_escalated_chat")
            if not stored:
                return "не понимаю, в какой чат отправить: напиши «#<id> текст»"
            chat_id = int(stored)

        if not text:
            return "текст пустой"

        await self.send_to_max(chat_id, text)
        chat = self.storage.get_chat(chat_id)
        title = (chat["title"] if chat else "") or str(chat_id)
        log.info("ответ из внешнего канала (%s) ушёл в чат %s", sender or "?", title)
        return f"отправлено в «{title}»"

    # --------------------------------------------------------------- запуск
    async def run(self) -> None:
        self.transport.on_message(self.handle_max_message)
        log.info(
            "транспорт MAX: %s (%s)",
            self.transport.name,
            "видит все сообщения" if self.transport.sees_everything
            else "видит только адресованное боту",
        )
        await self.transport.start()

    def context_lines(self, chat_id: int, limit: int = 15) -> list[str]:
        """История чата в виде строк — для черновиков ответа."""
        lines: list[str] = []
        for row in self.storage.recent(chat_id, limit):
            who = "Я" if row["outgoing"] else (row["sender_name"] or "Собеседник")
            lines.append(f"{who}: {row['text']}")
        return lines

    def describe_state(self) -> dict[str, Any]:
        stats = self.storage.stats()
        return {
            "transport": self.transport.name,
            "sees_everything": self.transport.sees_everything,
            "stealth": self.config.stealth_mode,
            "ai": self.ai.enabled,
            **stats,
        }
