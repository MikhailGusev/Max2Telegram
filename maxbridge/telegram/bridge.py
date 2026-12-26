"""Telegram-сторона моста на aiogram 3.

Главная идея интерфейса: **тема форума = чат MAX**. Владелец просто отвечает
в теме, как в обычной переписке, — текст уходит в тот же чат MAX от его имени.
Никаких команд для ответа не нужно.

Один бот обслуживает сколько угодно аккаунтов MAX: у каждого своя группа-форум,
и по её id мост понимает, чей это чат. Аккаунт определяется тем, где написано
сообщение, поэтому переключать «текущий аккаунт» руками не нужно.

Требования к группе: супергруппа с включёнными Темами (Topics), бот — админ
с правом «Управление темами».
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from io import BytesIO
from typing import Any

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
)

from ..accounts import Account, AccountRegistry
from ..config import Config
from ..core.ai import AiAssistant, _hide_credentials as _hide_proxy
from ..core.digest import build_digest
from ..core.licensing import License
from ..core.rules import Verdict
from ..core.transcribe import Transcriber
from ..models import INLINE_KINDS, MaxMessage
from .mirror import TG_DOWNLOAD_LIMIT, MirrorMixin, file_too_big_text, tg_media_info

log = logging.getLogger("maxbridge.telegram")

PRIORITY_MARK = {"urgent": "🔥", "normal": "", "low": "· "}


def _command_arg(text: str | None) -> str:
    """Всё после команды. Режем по ЛЮБОМУ пробелу, а не только обычному.

    Мобильные клиенты часто вставляют неразрывный пробел (U+00A0) между
    командой и аргументом — при разборе по обычному пробелу аргумент терялся,
    и `/write Манечка` выглядел как пустой. str.split() бьёт по всем видам
    пробелов, включая неразрывный.
    """
    parts = (text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""

def _voice_label(duration: Any) -> str:
    """Строка вместо «📎 audio», когда голосовое не удалось переложить файлом."""
    text = "🎤 голосовое"
    if isinstance(duration, (int, float)) and duration > 0:
        seconds = int(duration // 1000 if duration >= 1000 else duration)  # мс или с
        text += f" {seconds // 60}:{seconds % 60:02d}"
    return text + " — слушать в MAX"


#: боты Telegram не могут ни скачивать, ни отправлять файлы больше 50 МБ
MAX_TELEGRAM_UPLOAD = 50 * 1024 * 1024


class AccountSink:
    """Адаптер: роутер аккаунта отдаёт сообщения в общий Telegram-бот."""

    def __init__(self, bridge: "TelegramBridge", account: Account) -> None:
        self.bridge = bridge
        self.account = account

    async def deliver(self, message: MaxMessage, verdict: Verdict) -> int | None:
        return await self.bridge.deliver(self.account, message, verdict)

    async def deliver_mirror(
        self, message: MaxMessage, tg_chat_id: int, *, data: bytes | None = None, filename: str = ""
    ) -> int | None:
        return await self.bridge.deliver_mirror(
            self.account, message, tg_chat_id, data=data, filename=filename
        )

    async def deliver_copy(
        self, message: MaxMessage, data: bytes | None = None, filename: str = ""
    ) -> int | None:
        return await self.bridge.deliver_copy(self.account, message, data, filename)


class TelegramBridge(MirrorMixin):
    def __init__(
        self,
        config: Config,
        accounts: AccountRegistry,
        ai: AiAssistant,
        license_: License,
        transcriber: Transcriber | None = None,
        billing: Any = None,
    ) -> None:
        self.config = config
        self.accounts = accounts
        self.ai = ai
        self.license = license_
        self.transcriber = transcriber or Transcriber()
        self.billing = billing
        # прокси нужен там, где провайдер режет api.telegram.org (российские
        # хостинги). MAX при этом ходит напрямую — его сессия остаётся местной.
        session = None
        if config.telegram_proxy:
            from aiogram.client.session.aiohttp import AiohttpSession

            session = AiohttpSession(proxy=config.telegram_proxy)
            log.info("Telegram через прокси %s", _hide_proxy(config.telegram_proxy))
        self.bot = Bot(token=config.telegram_token, session=session)
        self.dp = Dispatcher()
        # зеркальные группы могут жить в отдельном, «групповом» боте: у него
        # своё имя для коллег и только команды зеркала. Нет токена — всё в
        # основном боте, как раньше.
        if config.telegram_mirror_token:
            mirror_session = None
            if config.telegram_proxy:
                from aiogram.client.session.aiohttp import AiohttpSession

                mirror_session = AiohttpSession(proxy=config.telegram_proxy)
            self.mirror_bot = Bot(token=config.telegram_mirror_token, session=mirror_session)
            self.mirror_dp: Dispatcher | None = Dispatcher()
        else:
            self.mirror_bot = self.bot
            self.mirror_dp = None
        self._drafts: dict[tuple[str, int], list[str]] = {}
        # SaaS-онбординг: заполняется приложением через bind_onboarding(). Пусто —
        # приёма новых клиентов нет (мост работает только на аккаунтах владельца).
        self.clients: Any = None
        self.spin_up: Any = None
        self._onboarding: dict[int, Any] = {}  # tg_user_id -> активная попытка QR
        # авто-прочтение: таймеры на доставленные сообщения и их состояние
        self._read_pending: dict[tuple[str, int, str], asyncio.Task[None]] = {}
        self._read_held: set[tuple[str, int, str]] = set()   # владелец нажал «Не прочитано»
        self._read_done: set[tuple[str, int, str]] = set()   # уже прочитано (авто или вручную)
        self._read_tasks: set[asyncio.Task[None]] = set()
        self._register()
        if self.mirror_dp is not None:
            self.register_mirror(self.mirror_dp, with_help=True)

        for account in self.accounts:
            account.router.attach_telegram(AccountSink(self, account))

    def attach_account(self, account: Account) -> None:
        """Подключает роутер аккаунта к боту (используется при подъёме клиента)."""
        account.router.attach_telegram(AccountSink(self, account))

    def bind_onboarding(self, clients: Any, spin_up: Any) -> None:
        """Даёт боту хранилище клиентов и функцию подъёма аккаунта клиента."""
        self.clients = clients
        self.spin_up = spin_up

    # ------------------------------------------------------------- доставка
    async def deliver(
        self, account: Account, message: MaxMessage, verdict: Verdict
    ) -> int | None:
        """Доставляет входящее MAX-сообщение владельцу.

        Два режима. Форум (Premium): у аккаунта привязана группа-форум — каждый
        чат MAX едет в свою тему. Плоский (Free): группы нет — всё падает одной
        лентой в личку владельцу, с подписью «чат · отправитель». Ответ в обоих
        случаях — реплаем на сообщение (см. _on_topic_reply / _on_private_reply).
        """
        forum = bool(account.forum_chat_id)
        if forum:
            target = account.forum_chat_id
            thread_id: int | None = await self._ensure_topic(account, message)
        else:
            target = account.owner_id
            thread_id = None

        text = self._render(message, verdict, flat=not forum)
        keyboard = self._keyboard(account, message, verdict)

        if (
            message.attachments
            and account.transport.supports_media
            # звонок, контакт, геопозиция — не файлы: качать нечего, сразу текстом
            and message.attachments[0].kind not in INLINE_KINDS
        ):
            # подпись к файлу — без строки «📎 имя» (она уже на карточке файла)
            caption = self._render(message, verdict, flat=not forum, with_attachments=False)
            sent_id = await self._deliver_media(
                account, message, target, thread_id, caption, keyboard
            )
            if sent_id is not None:
                self._maybe_schedule_auto_read(account, message, target, sent_id)
                return sent_id
            # не получилось перетащить файл — ниже уйдёт текст со ссылкой

        try:
            sent = await self.bot.send_message(
                chat_id=target,
                message_thread_id=thread_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_notification=(verdict.priority == "low"),
            )
        except TelegramBadRequest as exc:
            # тему могли удалить руками — заводим заново и пробуем ещё раз
            if thread_id is not None and "thread not found" in str(exc).lower():
                account.storage.bind_topic(message.chat_id, 0)
                thread_id = await self._ensure_topic(account, message)
                sent = await self.bot.send_message(
                    chat_id=target,
                    message_thread_id=thread_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
            else:
                raise
        self._maybe_schedule_auto_read(account, message, target, sent.message_id)
        return sent.message_id

    # ------------------------------------------------------- авто-прочтение
    async def deliver_copy(
        self,
        account: Account,
        message: MaxMessage,
        data: bytes | None = None,
        filename: str = "",
    ) -> int | None:
        """Копия того, что мост сам отправил в MAX (зеркало), — в личный форум.

        Файл приходит файлом, с отметкой «✅ в MAX»: видно, что ушло и как.
        """
        forum = bool(account.forum_chat_id)
        if forum:
            target, thread_id = account.forum_chat_id, await self._ensure_topic(account, message)
        else:
            target, thread_id = account.owner_id, None
        text = self._render(message, Verdict(), flat=not forum, with_attachments=False)
        mark = "✅ <i>в MAX</i>"
        if data is None:
            sent = await self.bot.send_message(
                chat_id=target, message_thread_id=thread_id, text=f"{text}\n{mark}",
                parse_mode="HTML", disable_web_page_preview=True,
            )
            return sent.message_id
        caption = f"{text}\n{mark}"
        if len(caption) > 1024:
            caption = caption[:1000] + "…\n" + mark
        sent = await self.bot.send_document(
            chat_id=target,
            message_thread_id=thread_id,
            document=BufferedInputFile(data, filename=filename or "file.bin"),
            caption=caption,
            parse_mode="HTML",
        )
        return sent.message_id

    def _maybe_schedule_auto_read(
        self, account: Account, message: MaxMessage, tg_target: int, tg_msg: int
    ) -> None:
        """Ставит таймер: через auto_read_seconds пометить прочитанным и убрать
        кнопку, если владелец не нажал «Не прочитано». Только в стелс-режиме."""
        if not account.config.stealth_mode or self.config.auto_read_seconds <= 0:
            return
        key = (account.name, message.chat_id, str(message.message_id))
        task = asyncio.create_task(
            self._auto_read_later(
                account, key, tg_target, tg_msg, message.chat_id, str(message.message_id)
            )
        )
        self._read_pending[key] = task
        self._read_tasks.add(task)
        task.add_done_callback(self._read_tasks.discard)

    async def _auto_read_later(
        self,
        account: Account,
        key: tuple[str, int, str],
        tg_target: int,
        tg_msg: int,
        max_chat: int,
        max_msg: str,
    ) -> None:
        try:
            await asyncio.sleep(self.config.auto_read_seconds)
        except asyncio.CancelledError:
            return
        if key in self._read_held or key in self._read_done:
            return
        self._read_done.add(key)
        self._read_pending.pop(key, None)
        try:
            await account.transport.mark_read(max_chat, max_msg)
        except Exception as exc:  # noqa: BLE001
            log.debug("авто-прочтение не удалось для %s: %s", max_msg, exc)
        try:
            await self.bot.edit_message_reply_markup(
                chat_id=tg_target, message_id=tg_msg, reply_markup=None
            )
        except TelegramBadRequest:
            pass

    async def _hold_unread(self, query: CallbackQuery, account: Account, rest: str) -> None:
        """Кнопка «Не прочитано»: отменяет авто-прочтение, держит непрочитанным,
        меняет кнопку на «Прочитано» для ручной отметки позже."""
        chat_raw, _, msg = rest.partition(":")
        key = (account.name, int(chat_raw), msg)
        self._read_held.add(key)
        task = self._read_pending.pop(key, None)
        if task is not None:
            task.cancel()
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="👁 Прочитано", callback_data=f"readnow:{chat_raw}:{msg}")]
            ]
        )
        if query.message is not None:
            try:
                await query.message.edit_reply_markup(reply_markup=keyboard)
            except TelegramBadRequest:
                pass
        await query.answer("Оставил непрочитанным")

    async def _mark_read_now(self, query: CallbackQuery, account: Account, rest: str) -> None:
        """Кнопка «Прочитано»: помечает прочитанным в MAX и убирает кнопку."""
        chat_raw, _, msg = rest.partition(":")
        key = (account.name, int(chat_raw), msg)
        self._read_held.discard(key)
        self._read_done.add(key)
        task = self._read_pending.pop(key, None)
        if task is not None:
            task.cancel()
        try:
            await account.transport.mark_read(int(chat_raw), msg)
        except Exception:  # noqa: BLE001
            await query.answer("Не получилось", show_alert=True)
            return
        if query.message is not None:
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
        await query.answer("Прочитано")

    async def _deliver_media(
        self,
        account: Account,
        message: MaxMessage,
        target_chat_id: int,
        thread_id: int | None,
        caption: str,
        keyboard: InlineKeyboardMarkup | None,
        *,
        reply: Any = None,
        bot: Any = None,
    ) -> int | None:
        """Перекладывает вложение из MAX в Telegram настоящим файлом.

        `bot` — каким ботом слать (для зеркальных групп свой бот), по умолчанию
        основной.

        Возвращает None, если не получилось, — вызывающий отправит текст
        со ссылкой, чтобы сообщение не потерялось совсем.
        """
        bot = bot or self.bot
        attachment = message.attachments[0]
        try:
            data, filename = await account.transport.fetch_attachment(message, 0)
        except Exception as exc:  # noqa: BLE001
            log.warning("вложение «%s» не скачалось: %s", attachment.kind, exc)
            return None

        if len(data) > MAX_TELEGRAM_UPLOAD:
            log.info(
                "вложение %.1f МБ больше лимита Telegram — отправляю ссылкой",
                len(data) / 1024 / 1024,
            )
            return None

        # голосовое приходит текстом: его можно прочитать глазами, найти
        # поиском и скормить правилам приоритета
        recognized = ""
        if attachment.kind in {"audio", "voice"} and self.transcriber.enabled:
            recognized = await self.transcriber.transcribe(data, filename)
            if recognized:
                caption = f"{caption}\n\n🎧 <i>{html.escape(recognized)}</i>"
                account.storage.save_transcript(
                    message.chat_id, str(message.message_id), recognized
                )

        file = BufferedInputFile(data, filename=filename)
        # у медиа лимит подписи 1024 символа, у текста — 4096
        short = caption if len(caption) <= 1024 else caption[:1021] + "..."
        common: dict[str, Any] = {
            "chat_id": target_chat_id,
            "message_thread_id": thread_id,
            "caption": short,
            "parse_mode": "HTML",
            "reply_markup": keyboard,
        }
        if reply is not None:
            common["reply_parameters"] = reply

        try:
            if attachment.kind == "photo":
                sent = await bot.send_photo(photo=file, **common)
            elif attachment.kind == "video":
                sent = await bot.send_video(video=file, **common)
            elif attachment.kind in {"audio", "voice"}:
                try:
                    sent = await bot.send_voice(voice=file, **common)
                except TelegramBadRequest as exc:
                    # голосовым не взял (формат, запрет голосовых в чате) —
                    # отдаём файлом, чтобы запись не потерялась
                    log.info("голосовым не принял (%s) — отправляю файлом", exc)
                    file = BufferedInputFile(data, filename=filename)
                    sent = await bot.send_document(document=file, **common)
            else:
                sent = await bot.send_document(document=file, **common)
        except TelegramBadRequest as exc:
            log.warning("Telegram не принял вложение: %s", exc)
            return None

        if len(message.attachments) > 1:
            await bot.send_message(
                chat_id=target_chat_id,
                message_thread_id=thread_id,
                text=f"…и ещё вложений: {len(message.attachments) - 1}",
            )

        # своего распознавания нет — просим MAX расшифровать голосовое и
        # дописываем текст к уже отправленному сообщению (в фоне, не задерживая
        # доставку)
        if attachment.kind in {"audio", "voice"} and not recognized:
            self._spawn(
                self._transcribe_later(
                    account, message, target_chat_id, thread_id, sent.message_id, short, bot=bot
                )
            )
        return sent.message_id

    def _spawn(self, coro: Any) -> None:
        """Фоновая задача с удержанием ссылки (иначе её может собрать GC)."""
        task = asyncio.create_task(coro)
        tasks = self.__dict__.setdefault("_bg_tasks", set())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _transcribe_later(
        self,
        account: Account,
        message: MaxMessage,
        chat_id: int,
        thread_id: int | None,
        tg_msg_id: int,
        caption: str,
        *,
        bot: Any = None,
    ) -> None:
        """Расшифровка голосового средствами MAX -> текст под голосовым."""
        bot = bot or self.bot
        try:
            text = await account.transport.transcribe_voice(message, 0)
        except Exception as exc:  # noqa: BLE001 - расшифровка — бонус, не критично
            log.info("расшифровка голосового не удалась: %s", exc or type(exc).__name__)
            return
        if not text:
            return
        account.storage.save_transcript(message.chat_id, str(message.message_id), text)

        addition = f"📝 <i>{html.escape(text)}</i>"
        new_caption = f"{caption}\n\n{addition}" if caption else addition
        try:
            if len(new_caption) <= 1024:
                await bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=tg_msg_id,
                    caption=new_caption,
                    parse_mode="HTML",
                    reply_markup=self._current_keyboard(account, message),
                )
            else:
                # длинная расшифровка в подпись не влезает — отдельным ответом
                await bot.send_message(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    reply_to_message_id=tg_msg_id,
                    text=addition[:4096],
                    parse_mode="HTML",
                )
        except TelegramBadRequest as exc:
            log.info("не смог дописать расшифровку: %s", exc)

    def _current_keyboard(
        self, account: Account, message: MaxMessage
    ) -> InlineKeyboardMarkup | None:
        """Кнопка сообщения в её текущем состоянии (правка подписи иначе её снесёт)."""
        key = (account.name, message.chat_id, str(message.message_id))
        if key in self.__dict__.get("_read_done", set()):
            return None
        if key in self.__dict__.get("_read_held", set()):
            return InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="👁 Прочитано",
                            callback_data=f"readnow:{message.chat_id}:{message.message_id}",
                        )
                    ]
                ]
            )
        return self._keyboard(account, message, Verdict())

    async def _ensure_topic(self, account: Account, message: MaxMessage) -> int:
        # личный диалог без названия называем именем собеседника; группу по
        # имени отправителя не называем — у неё должно быть своё название
        title = message.chat_title or (
            message.sender_name if message.chat_kind == "dialog" else ""
        )
        return await self._ensure_topic_by(account, message.chat_id, title, message.chat_kind)

    async def _ensure_topic_by(
        self, account: Account, chat_id: int, title: str, kind: str = "dialog"
    ) -> int:
        """Тема для чата по его id — общий путь для входящих и для /write.

        Если тема уже есть, но создана под временным именем («MAX 123…»), а
        теперь настоящее имя известно, — переименовываем её.
        """
        chat = account.storage.get_chat(chat_id)
        if chat is not None and chat["tg_topic_id"]:
            topic_id = int(chat["tg_topic_id"])
            await self._maybe_rename_topic(account, chat_id, topic_id, title, chat)
            return topic_id

        name = title or f"MAX {chat_id}"
        account.storage.upsert_chat(chat_id, title, kind)
        created = await self.bot.create_forum_topic(
            chat_id=account.forum_chat_id, name=name[:128]
        )
        account.storage.bind_topic(chat_id, created.message_thread_id)
        # пустое имя запоминаем пустым — переименуем, когда узнаем настоящее
        account.storage.set_topic_title(chat_id, title)
        if not title:
            # не ждём уборки раз в 6 ч: спросим имя у MAX сразу, в фоне
            self._spawn(
                self._name_topic_later(account, chat_id, created.message_thread_id, kind)
            )
        log.info(
            "аккаунт «%s»: создана тема «%s» для чата MAX %s",
            account.name,
            name,
            chat_id,
        )
        return created.message_thread_id

    async def _name_topic_later(
        self, account: Account, chat_id: int, topic_id: int, kind: str
    ) -> None:
        try:
            title = await account.transport.resolve_title(chat_id, kind)
            if title:
                await self._maybe_rename_topic(account, chat_id, topic_id, title)
        except Exception as exc:  # noqa: BLE001 - косметика
            log.debug("не назвал тему чата %s: %s", chat_id, exc)

    # ---------------------------------------------------------- уход за темами
    async def _maybe_rename_topic(
        self, account: Account, chat_id: int, topic_id: int, title: str, chat: Any = None
    ) -> bool:
        """Переименовывает тему, если настоящее имя чата отличается от того,
        под которым тема создана. Возвращает True, если пытались переименовать."""
        if not title:
            return False
        if chat is None:
            chat = account.storage.get_chat(chat_id)
        current = chat["tg_topic_title"] if chat is not None else ""
        if title == current:
            return False
        try:
            await self.bot.edit_forum_topic(
                chat_id=account.forum_chat_id, message_thread_id=topic_id, name=title[:128]
            )
            log.info(
                "аккаунт «%s»: тема чата %s переименована в «%s»", account.name, chat_id, title
            )
        except Exception as exc:  # noqa: BLE001 - косметика, не роняем доставку
            if "not modified" not in str(exc).lower():
                # НЕ запоминаем: раньше имя записывалось и при сбое, и тема
                # навсегда оставалась «MAX 123…». Уборка тем повторит попытку.
                log.warning("не переименовал тему %s в «%s»: %s", topic_id, title, exc)
                return True
        account.storage.set_topic_title(chat_id, title)
        return True

    async def refresh_topic_names(self, account: Account) -> int:
        """Проход по всем темам: подставить настоящие имена вместо «MAX 123…»."""
        if not account.forum_chat_id:
            return 0
        renamed = 0
        for chat in account.storage.topic_chats():
            chat_id = int(chat["max_chat_id"])
            kind = (chat["kind"] if "kind" in chat.keys() else "") or "dialog"
            try:
                title = await account.transport.resolve_title(chat_id, kind)
            except Exception as exc:  # noqa: BLE001 - имя не критично
                log.debug("не узнал имя чата %s у MAX: %s", chat_id, exc)
                title = account.transport.chat_title(chat_id)
            title = title or chat["title"] or ""
            if await self._maybe_rename_topic(
                account, chat_id, int(chat["tg_topic_id"]), title, chat
            ):
                renamed += 1
                await asyncio.sleep(0.3)  # не упереться в лимиты Telegram
        return renamed

    async def cleanup_topics(
        self, account: Account, *, days: int, dry_run: bool = False
    ) -> list[tuple[int, str]]:
        """Удаляет темы без живой переписки старше days дней.

        «Без переписки» = ты в чате не писал, а от собеседника максимум одно
        сообщение (приветствие и тишина). Важные (⭐) не трогаем. История в базе
        остаётся; напишут снова — тема создастся заново. dry_run — только список.
        """
        if not account.forum_chat_id or days <= 0:
            return []
        cutoff = time.time() - days * 86400
        rows = account.storage.stale_topic_chats(int(cutoff * 1000), int(cutoff))
        found = [
            (int(r["max_chat_id"]), r["title"] or f"MAX {r['max_chat_id']}") for r in rows
        ]
        if dry_run:
            return found
        for row in rows:
            chat_id, topic_id = int(row["max_chat_id"]), int(row["tg_topic_id"])
            try:
                await self.bot.delete_forum_topic(
                    chat_id=account.forum_chat_id, message_thread_id=topic_id
                )
            except TelegramBadRequest as exc:
                # тему уже удалили руками — просто отвяжем
                log.debug("тема %s уже недоступна: %s", topic_id, exc)
            account.storage.bind_topic(chat_id, 0)
            account.storage.set_topic_title(chat_id, "")
            log.info(
                "аккаунт «%s»: удалена тема без переписки — «%s» (чат %s)",
                account.name,
                row["title"] or chat_id,
                chat_id,
            )
            await asyncio.sleep(0.3)
        return found

    async def topic_janitor(self, account: Account, *, interval: float = 6 * 3600) -> None:
        """Фоновая уборка: раз в 6 часов освежает названия тем и удаляет мёртвые."""
        await asyncio.sleep(90)  # дать мосту подняться и подтянуть имена
        while True:
            try:
                if account.forum_chat_id:
                    await self.refresh_topic_names(account)
                    days = account.config.topic_cleanup_days
                    if days > 0:
                        removed = await self.cleanup_topics(account, days=days)
                        if removed:
                            log.info(
                                "аккаунт «%s»: автоочистка удалила тем: %d",
                                account.name,
                                len(removed),
                            )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - уборка не должна ронять мост
                log.exception("уборка тем аккаунта «%s» сорвалась", account.name)
            await asyncio.sleep(interval)

    def _render(
        self,
        message: MaxMessage,
        verdict: Verdict,
        *,
        flat: bool = False,
        with_attachments: bool = True,
    ) -> str:
        mark = PRIORITY_MARK.get(verdict.priority, "")
        who = html.escape(message.sender_name or "неизвестный")
        body = html.escape(message.text or "")
        if flat:
            # одна лента: чат жирным, отправитель после точки — чтобы понять,
            # откуда сообщение, без отдельной темы
            chat = message.chat_title or message.sender_name or f"MAX {message.chat_id}"
            header = f"{mark}<b>{html.escape(chat)}</b>"
            if message.sender_name and message.sender_name != (message.chat_title or ""):
                header += f" · {who}"
            parts = [header]
        else:
            parts = [f"{mark}<b>{who}</b>"]
        if body:
            parts.append(body)
        # строку 📎 показываем только когда файл НЕ уходит настоящим вложением
        # (текстовый фолбэк). У доставленного документа имя и так на карточке —
        # дублировать незачем.
        if with_attachments:
            for attachment in message.attachments:
                if attachment.kind in {"audio", "voice"} and not attachment.url:
                    parts.append(_voice_label(attachment.raw.get("duration")))
                    continue
                label = attachment.name or attachment.kind
                if attachment.kind in INLINE_KINDS:
                    # у карточек своя иконка в name, скрепка лишняя
                    parts.append(
                        f'<a href="{html.escape(attachment.url)}">{html.escape(label)}</a>'
                        if attachment.url
                        else html.escape(label)
                    )
                    continue
                if attachment.url:
                    parts.append(
                        f'📎 <a href="{html.escape(attachment.url)}">{html.escape(label)}</a>'
                    )
                else:
                    parts.append(f"📎 {html.escape(label)}")
        if verdict.reason and verdict.priority == "urgent":
            parts.append(f"<i>{html.escape(verdict.reason)}</i>")
        return "\n".join(parts)

    def _keyboard(
        self, account: Account, message: MaxMessage, verdict: Verdict
    ) -> InlineKeyboardMarkup | None:
        """Одна кнопка «Не прочитано» — вето на авто-прочтение (только в стелсе).

        Без стелса мост и так помечает прочитанным сразу, кнопка не нужна. Через
        auto_read_seconds кнопка сама исчезнет и сообщение уйдёт прочитанным,
        если владелец её не нажал. Больше ленту ничем не засоряем.
        """
        if not account.config.stealth_mode:
            return None
        button = InlineKeyboardButton(
            text="🔵 Не прочитано",
            callback_data=f"keepunread:{message.chat_id}:{message.message_id}",
        )
        return InlineKeyboardMarkup(inline_keyboard=[[button]])

    # -------------------------------------------------------- выбор аккаунта
    def _account_for(self, event: Message | CallbackQuery) -> Account | None:
        """Аккаунт определяется тем, где написано сообщение.

        В группе — по её id. В личке с ботом — единственный аккаунт владельца;
        если их несколько, команду нужно писать в нужной группе.
        """
        chat = event.chat if isinstance(event, Message) else (
            event.message.chat if event.message is not None else None
        )
        if chat is not None:
            account = self.accounts.by_forum(chat.id)
            if account is not None:
                return account

        user = event.from_user
        if user is None:
            return None
        owned = self.accounts.owned_by(user.id)
        return owned[0] if len(owned) == 1 else None

    async def _need_account(self, message: Message) -> Account | None:
        account = self._account_for(message)
        if account is None:
            names = ", ".join(acc.name for acc in self.accounts.owned_by(message.from_user.id))
            await message.answer(
                "У тебя несколько аккаунтов MAX, поэтому непонятно, к какому "
                f"относится команда: {names}.\nНапиши её в группе нужного аккаунта."
            )
        return account

    # ------------------------------------------------------------ обработчики
    def _register(self) -> None:
        dp = self.dp
        dp.message.register(self._cmd_start, CommandStart())
        dp.message.register(self._cmd_bind, Command("bind"))
        dp.message.register(self._cmd_status, Command("status"))
        dp.message.register(self._cmd_accounts, Command("accounts"))
        dp.message.register(self._cmd_chats, Command("chats"))
        dp.message.register(self._cmd_write, Command("write"))
        dp.message.register(self._cmd_find, Command("find"))
        dp.message.register(self._cmd_digest, Command("digest"))
        dp.message.register(self._cmd_rule, Command("rule"))
        dp.message.register(self._cmd_rules, Command("rules"))
        dp.message.register(self._cmd_rmrule, Command("rmrule"))
        dp.message.register(self._cmd_autoreply, Command("autoreply"))
        dp.message.register(self._cmd_license, Command("license"))
        dp.message.register(self._cmd_premium, Command("premium"))
        dp.message.register(self._cmd_grant, Command("grant"))
        dp.message.register(self._cmd_cleanup, Command("cleanup"))
        dp.message.register(self._cmd_clients, Command("clients"))
        dp.message.register(self._cmd_registration, Command("registration"))
        dp.message.register(self._cmd_help, Command("help"))
        if self.mirror_dp is None:
            # своего бота у зеркала нет — его команды живут в основном
            self.register_mirror(dp)
        dp.message.register(self._on_topic_reply, F.message_thread_id.is_not(None), F.text)
        dp.message.register(
            self._on_topic_media,
            F.message_thread_id.is_not(None),
            F.photo | F.document | F.video | F.voice | F.audio,
        )
        # плоский режим (Free без форума): ответ — реплай на сообщение из ленты
        # в личке бота. Команды перехватываются выше, поэтому сюда доходит только
        # обычный текст/медиа, отвечающий на конкретное сообщение.
        dp.message.register(
            self._on_private_reply,
            F.chat.type == "private",
            F.reply_to_message.is_not(None),
            F.text,
        )
        dp.message.register(
            self._on_private_media,
            F.chat.type == "private",
            F.reply_to_message.is_not(None),
            F.photo | F.document | F.video | F.voice | F.audio,
        )
        dp.callback_query.register(self._on_callback)

    def _may_act(self, user_id: int, chat: Any) -> bool:
        """Вправе ли человек управлять мостом в этом чате.

        На сервере могут быть аккаунты разных людей, поэтому «владелец хоть
        какого-нибудь аккаунта» мало: группа, привязанная к аккаунту (форум или
        зеркало), слушается только своего владельца.
        """
        if chat is not None and chat.type != "private":
            account = self.accounts.by_forum(chat.id)
            if account is None:
                mirror = self._mirror_of(chat.id)
                account = mirror[0] if mirror is not None else None
            if account is not None:
                return account.owner_id == user_id
        return self.accounts.is_owner(user_id)

    async def _guard(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        # у кнопки чат лежит в сообщении, под которым она нажата
        chat = getattr(event, "chat", None) or getattr(
            getattr(event, "message", None), "chat", None
        )
        if user is not None and self._may_act(user.id, chat):
            return True
        if isinstance(event, CallbackQuery):
            await event.answer("Этот мост чужой", show_alert=True)
        return False

    async def _cmd_start(self, message: Message) -> None:
        user = message.from_user
        # уже владелец (в т.ч. подключённый клиент) — обычное приветствие
        if user is not None and self.accounts.is_owner(user.id):
            account = self._account_for(message)
            forum = account is not None and bool(account.forum_chat_id)
            how = (
                "Каждый чат MAX появится отдельной темой в группе. "
                "Отвечай прямо в теме — текст уйдёт в MAX от твоего имени."
                if forum
                else "Сообщения из MAX приходят сюда одной лентой. Чтобы ответить — "
                "сделай реплай на нужное сообщение, и текст уйдёт в MAX от твоего "
                "имени.\n\nХочешь каждый чат отдельной темой — это Premium: /premium"
            )
            await message.answer(f"MaxBridge на связи.\n\n{how}\n\nКоманды: /help")
            return

        # не владелец: возможно, новый клиент хочет подключиться (только в личке)
        if message.chat.type != "private":
            return
        ok, why = self._onboarding_open()
        if not ok:
            await message.answer(f"Этот бот подключает твой MAX к Telegram, но {why}.")
            return
        await self._begin_onboarding(message)

    # ----------------------------------------------------- SaaS-онбординг
    def _is_server_owner(self, user_id: int | None) -> bool:
        """Владелец всей установки (не путать с клиентом, который владеет только
        своим аккаунтом). Только ему доступна owner-панель."""
        return user_id is not None and user_id == self.config.owner_id

    def _owner_storage(self) -> Any:
        """База аккаунта владельца сервера — в ней держим рантайм-настройки."""
        for account in self.accounts:
            if account.owner_id == self.config.owner_id:
                return account.storage
        return None

    def _registration_enabled(self) -> bool:
        """Тумблер приёма клиентов: рантайм-override из БД важнее флага .env."""
        enabled = self.config.onboarding_enabled
        storage = self._owner_storage()
        if storage is not None:
            override = storage.get("onboarding_enabled", "")
            if override != "":
                enabled = override == "1"
        return enabled

    def _onboarding_open(self) -> tuple[bool, str]:
        """Можно ли принять нового клиента прямо сейчас."""
        if self.clients is None or self.spin_up is None:
            return False, "приём новых клиентов не настроен"
        if not self._registration_enabled():
            return False, "регистрация сейчас закрыта — напиши владельцу"
        cap = self.config.max_clients
        if cap and self.clients.count_active() >= cap:
            return False, "сервер сейчас заполнен, попробуй позже"
        return True, ""

    @staticmethod
    def _qr_png(link: str) -> bytes:
        import qrcode
        from qrcode.image.pure import PyPNGImage  # чистый PNG без Pillow

        buffer = BytesIO()
        qrcode.make(link, image_factory=PyPNGImage).save(buffer)
        return buffer.getvalue()

    async def _begin_onboarding(self, message: Message) -> None:
        from ..clients import client_name

        user_id = message.from_user.id
        if user_id in self._onboarding and not self._onboarding[user_id].done():
            await message.answer(
                "Ты уже подключаешься — отсканируй QR выше. Если код устарел, "
                "пришли /start ещё раз через минуту."
            )
            return

        session_path = self.config.db_path.parent / f"{client_name(user_id)}_session.json"
        self.clients.start_onboarding(user_id, str(session_path))
        await message.answer("Подключаю твой MAX. Сейчас пришлю QR-код для входа…")
        self._onboarding[user_id] = asyncio.create_task(
            self._run_onboarding(user_id, message.chat.id, session_path),
            name=f"onboard:{user_id}",
        )

    async def _run_onboarding(self, user_id: int, chat_id: int, session_path: Any) -> None:
        """Показывает QR, ждёт скан, сохраняет сессию и поднимает аккаунт клиента."""
        from ..clients import STATUS_ACTIVE
        from ..maxproto import MaxAuthError, MaxWSClient

        client = MaxWSClient(session_path)
        try:
            await client.connect()
            qr = await client.request_qr()
            try:
                png = self._qr_png(str(qr.get("qrLink") or ""))
            except ImportError:
                await self.bot.send_message(
                    chat_id, "На сервере не установлен пакет qrcode — сообщи владельцу."
                )
                return
            await self.bot.send_photo(
                chat_id,
                BufferedInputFile(png, filename="max-qr.png"),
                caption=(
                    "Открой приложение MAX → Настройки → Устройства → "
                    "Подключить устройство и наведи камеру на этот код.\n"
                    "Жду подтверждения…"
                ),
            )
            interval = max(1.0, float(qr.get("pollingInterval") or 2000) / 1000.0)
            expires_at = float(qr.get("expiresAt") or 0)
            timeout = (expires_at / 1000.0 - time.time()) if expires_at else 180.0
            await client.poll_qr(qr["trackId"], interval=interval, timeout=timeout)
            await client.login_by_qr(qr["trackId"])
        except MaxAuthError as exc:
            await self.bot.send_message(
                chat_id, f"Не получилось войти: {exc}\nПопробуй заново: /start"
            )
            return
        except Exception:  # noqa: BLE001
            log.exception("онбординг клиента %s сорвался", user_id)
            await self.bot.send_message(
                chat_id, "Что-то пошло не так при подключении. Попробуй позже: /start"
            )
            return
        finally:
            await client.close()
            self._onboarding.pop(user_id, None)

        # сессия сохранена — поднимаем изолированный аккаунт клиента в рантайме
        try:
            self.clients.set_status(user_id, STATUS_ACTIVE)
            self.spin_up(user_id)
        except Exception:  # noqa: BLE001
            log.exception("не смог поднять аккаунт клиента %s после входа", user_id)
            await self.bot.send_message(
                chat_id, "Вошёл, но не смог запустить мост. Напиши владельцу."
            )
            return

        await self.bot.send_message(
            chat_id,
            "🎉 Готово! Твой MAX подключён.\n\n"
            "Входящие сообщения будут приходить сюда одной лентой. Чтобы "
            "ответить — сделай реплай на нужное сообщение, и текст уйдёт в MAX "
            "от твоего имени.\n\nКоманды: /help",
        )

    async def _cmd_help(self, message: Message) -> None:
        if not await self._guard(message):
            return
        extra = "/accounts — список аккаунтов MAX\n" if self.accounts.multi else ""
        owner = ""
        if self._is_server_owner(message.from_user.id):
            owner = (
                "\n\n<b>Владельцу сервера</b>\n"
                "/clients — клиенты и статистика\n"
                "/registration on|off — приём новых клиентов\n"
                "/grant &lt;user_id&gt; &lt;дней&gt; — выдать Premium"
            )
        await message.answer(
            "<b>Что умею</b>\n"
            "/bind — привязать эту группу-форум как приёмник\n"
            "/status — состояние моста и статистика\n"
            f"{extra}"
            "/chats — список чатов MAX и их тем\n"
            "/write имя — начать чат с кем-то из MAX\n"
            "/find слово — поиск по всей истории MAX\n"
            "/digest — сводка «что я пропустил» за сутки\n"
            "/rule срочно|urgent — правило приоритета\n"
            "   действия: urgent, mute, autoreply=текст\n"
            "/rules, /rmrule N — список и удаление правил\n"
            "/autoreply текст — автоответ в текущей теме\n"
            "/cleanup — темы без переписки (now — удалить сразу)\n"
            "<b>Зеркальная группа</b> (команды внутри TG-группы):\n"
            "/mirror_new название — создать группу в MAX и связать\n"
            "/mirror имя — связать с существующей группой MAX\n"
            "/mirror_link — ссылка-приглашение в MAX, /unmirror — отвязать\n"
            "/premium — оформить подписку\n"
            "/license — что включено в этой установке"
            f"{owner}",
            parse_mode="HTML",
        )

    async def _cmd_bind(self, message: Message) -> None:
        if not await self._guard(message):
            return

        # отдельные темы (форум-группа) — функция Premium. Без подписки входящие
        # приходят одной лентой в личку, привязывать группу незачем.
        if self.billing is not None and not self.billing.is_premium(message.from_user.id):
            await message.answer(
                "🔒 Отдельные темы (форум-группа) — функция Premium.\n\n"
                "Сейчас все чаты приходят одной лентой сюда, в личку: отвечай "
                "реплаем на нужное сообщение — уйдёт в MAX.\n"
                "Открыть отдельные темы: /premium"
            )
            return

        owned = self.accounts.owned_by(message.from_user.id)
        argument = _command_arg(message.text)
        if argument:
            # только среди своих: иначе чужой аккаунт можно увести в свою группу
            account = next((a for a in owned if a.name.lower() == argument.strip().lower()), None)
            if account is None:
                await message.answer(f"Аккаунта «{argument}» нет. Есть: " + ", ".join(
                    acc.name for acc in owned
                ))
                return
        elif len(owned) == 1:
            account = owned[0]
        else:
            await message.answer(
                "Укажи, какой аккаунт привязать к этой группе: /bind имя\n"
                "Доступны: " + ", ".join(acc.name for acc in owned)
            )
            return

        self.accounts.rebind(account, message.chat.id)
        account.storage.set("forum_chat_id", str(message.chat.id))
        hint = (
            f"«{account.name}»: пропиши в accounts.json"
            if self.accounts.multi
            else "пропиши в .env"
        )
        await message.answer(
            f"Готово. Эта группа принимает аккаунт {hint}, чтобы пережить перезапуск:\n"
            f"<code>{message.chat.id}</code>",
            parse_mode="HTML",
        )

    async def _cmd_accounts(self, message: Message) -> None:
        if not await self._guard(message):
            return
        lines = []
        for account in self.accounts.owned_by(message.from_user.id):
            stats = account.storage.stats()
            bound = "группа привязана" if account.forum_chat_id else "⚠ группа не привязана"
            lines.append(
                f"<b>{html.escape(account.name)}</b> — {account.transport.name}, {bound}\n"
                f"чатов {stats['chats']}, сообщений {stats['messages']}, "
                f"ждут ответа {stats['pending']}"
            )
        await message.answer("\n\n".join(lines) or "Аккаунтов нет.", parse_mode="HTML")

    async def _cmd_status(self, message: Message) -> None:
        if not await self._guard(message):
            return
        blocks = []
        for account in self.accounts.owned_by(message.from_user.id):
            state = account.router.describe_state()
            coverage = (
                "все сообщения аккаунта"
                if state["sees_everything"]
                else "только адресованное боту"
            )
            title = f"<b>{html.escape(account.name)}</b>\n" if self.accounts.multi else ""
            blocks.append(
                f"{title}"
                f"<b>Транспорт:</b> {state['transport']} — {coverage}\n"
                f"<b>Стелс:</b> {'да' if state['stealth'] else 'нет'}\n"
                f"<b>AI:</b> {'включён' if state['ai'] else 'выключен'}\n"
                f"<b>Чатов:</b> {state['chats']}  <b>Сообщений:</b> {state['messages']}\n"
                f"<b>Отправлено:</b> {state['sent']}  <b>Ждут ответа:</b> {state['pending']}"
            )
        if self.billing is not None:
            blocks.append("💳 " + self.billing.status(message.from_user.id).describe())
        await message.answer("\n\n".join(blocks), parse_mode="HTML")

    async def _cmd_license(self, message: Message) -> None:
        if not await self._guard(message):
            return
        await message.answer(self.license.describe())

    # ------------------------------------------------------------- подписка
    async def _gate_ai(self, message: Message) -> bool:
        """True — AI-действие разрешено (и списано). Иначе объясняет и вернёт False."""
        if self.billing is None:
            return True
        user_id = message.from_user.id
        if self.billing.can_use_ai(user_id):
            self.billing.note_ai_use(user_id)
            return True
        await message.answer(
            "🔒 На сегодня бесплатные AI-действия закончились "
            f"({self.config.free_ai_per_day} в день).\n"
            "Оформи Premium — AI без ограничений: /premium",
        )
        return False

    async def _cmd_premium(self, message: Message) -> None:
        if not await self._guard(message):
            return
        user_id = message.from_user.id
        if self.billing is None:
            await message.answer("Это бесплатная версия — все функции уже доступны.")
            return
        st = self.billing.status(user_id)
        if st.premium:
            await message.answer(f"У тебя Premium 💎\n{st.describe()}")
            return

        url = self.billing.payment_url(user_id)
        text = (
            f"<b>Premium — {self.config.premium_price} ₽/мес</b>\n\n"
            "• AI-приоритеты 🔥 на каждое сообщение\n"
            "• AI-черновики ответов без лимита\n"
            "• Сводки «что я пропустил»\n"
            "• Голосовые → текст\n"
            "• Эскалация в SMS и WhatsApp\n\n"
        )
        if url:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="💳 Оплатить картой", url=url)]]
            )
            await message.answer(
                text + "После оплаты Premium включится автоматически.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        else:
            await message.answer(
                text + "Оплата пока не настроена — напиши владельцу для доступа.",
                parse_mode="HTML",
            )

    async def _cmd_grant(self, message: Message) -> None:
        """Только владелец сервера: выдать Premium. /grant <user_id> <дней>."""
        if not await self._guard(message):
            return
        if not self._is_server_owner(message.from_user.id):
            await message.answer("Эта команда — только для владельца сервера.")
            return
        if self.billing is None:
            await message.answer("Биллинг выключен.")
            return
        parts = _command_arg(message.text).split()
        if len(parts) != 2 or not parts[0].lstrip("-").isdigit() or not parts[1].isdigit():
            await message.answer(
                "Формат: /grant &lt;user_id&gt; &lt;дней&gt;\n"
                "Например: /grant 74906080 180 — премиум на полгода.\n"
                "Сроки: 30 / 150 / 180 / 365.\n"
                "user_id друга — через @userinfobot.",
                parse_mode="HTML",
            )
            return
        target, days = int(parts[0]), int(parts[1])
        until = self.billing.grant_premium(target, days=days, by=f"owner:{message.from_user.id}")
        from datetime import datetime, timezone

        when = datetime.fromtimestamp(until, timezone.utc).astimezone()
        await message.answer(f"Готово: Premium для {target} до {when:%d.%m.%Y}.")
        try:
            await self.bot.send_message(
                target,
                f"🎉 Тебе выдали Premium в MaxBridge до {when:%d.%m.%Y}. "
                "AI-функции теперь без ограничений.",
            )
        except TelegramBadRequest:
            pass  # друг ещё не писал боту — узнает сам через /status

    async def _cmd_cleanup(self, message: Message) -> None:
        """/cleanup — показать мёртвые темы; /cleanup now — удалить; число — дни."""
        if not await self._guard(message):
            return
        account = await self._need_account(message)
        if account is None:
            return
        if not account.forum_chat_id:
            await message.answer("Очистка тем работает только в режиме группы-форума.")
            return

        args = _command_arg(message.text).lower().split()
        go = any(a in {"now", "go", "да", "сейчас"} for a in args)
        days = next((int(a) for a in args if a.isdigit()), 0)
        days = days or account.config.topic_cleanup_days or 2

        found = await self.cleanup_topics(account, days=days, dry_run=not go)
        rule = f"старше {days} дн., ты не писал, от собеседника ≤1 сообщения"
        if not found:
            await message.answer(f"Мёртвых тем нет ({rule}).")
            return
        names = "\n".join(f"• {html.escape(title)}" for _, title in found[:40])
        more = f"\n…и ещё {len(found) - 40}" if len(found) > 40 else ""
        if go:
            await message.answer(f"Удалил тем: {len(found)}\n{names}{more}", parse_mode="HTML")
        else:
            await message.answer(
                f"Темы без переписки ({rule}): {len(found)}\n{names}{more}\n\n"
                "Удалить сейчас: /cleanup now",
                parse_mode="HTML",
            )

    # ------------------------------------------------------ owner-панель SaaS
    async def _cmd_registration(self, message: Message) -> None:
        """Владельцу сервера: включить/выключить приём новых клиентов."""
        if not self._is_server_owner(message.from_user.id):
            return
        arg = _command_arg(message.text).strip().lower()
        if arg not in {"on", "off", "вкл", "выкл"}:
            state = "включена" if self._registration_enabled() else "выключена"
            await message.answer(
                f"Регистрация клиентов сейчас {state}.\n"
                "Переключить: /registration on | off"
            )
            return
        storage = self._owner_storage()
        turn_on = arg in {"on", "вкл"}
        if storage is not None:
            storage.set("onboarding_enabled", "1" if turn_on else "0")
        await message.answer(
            "Регистрация клиентов включена — новые /start принимаются."
            if turn_on
            else "Регистрация клиентов выключена — новых не пускаю."
        )

    async def _cmd_clients(self, message: Message) -> None:
        """Владельцу сервера: список клиентов и статистика."""
        if not self._is_server_owner(message.from_user.id):
            return
        if self.clients is None:
            await message.answer("Онбординг клиентов не настроен.")
            return
        cap = self.config.max_clients
        limit = f" / {cap}" if cap else ""
        state = "включена" if self._registration_enabled() else "выключена"
        head = (
            f"<b>Клиенты сервера</b>\n"
            f"Активных: {self.clients.count_active()}{limit}\n"
            f"Регистрация: {state}\n"
        )
        records = self.clients.all()
        if not records:
            await message.answer(head + "\nПока никто не подключился.", parse_mode="HTML")
            return
        lines = []
        for record in records:
            account = self.accounts.by_name(record.name)
            msgs = account.storage.stats()["messages"] if account is not None else 0
            lines.append(
                f"• <code>{record.tg_user_id}</code> — {record.status}, сообщений {msgs}"
            )
        await message.answer(head + "\n" + "\n".join(lines), parse_mode="HTML")

    async def _cmd_chats(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = await self._need_account(message)
        if account is None:
            return
        rows = account.storage.list_chats()
        if not rows:
            await message.answer("Пока ни одного чата — жду первое сообщение из MAX.")
            return
        lines = []
        for row in rows[:50]:
            flags = "".join(["⭐" if row["vip"] else "", "🔕" if row["muted"] else ""])
            lines.append(f"{flags} {row['title'] or row['max_chat_id']}")
        await message.answer("\n".join(lines))

    async def _cmd_write(self, message: Message) -> None:
        """Начать чат с кем-то из MAX: находим по имени и открываем тему."""
        if not await self._guard(message):
            return
        account = await self._need_account(message)
        if account is None:
            return

        if not account.forum_chat_id:
            await message.answer(
                "В плоском режиме отдельную тему для нового чата не создать: "
                "напиши человеку прямо в приложении MAX, и его ответ прилетит "
                "сюда лентой. Отдельные темы с /write — в Premium: /premium"
            )
            return

        query = _command_arg(message.text)
        if not query:
            await message.answer(
                "Кому написать? Например: /write Пётр\n"
                "Ищу по имени среди твоих чатов и контактов MAX."
            )
            return

        matches = account.transport.find_chats(query, limit=8)
        if not matches:
            await message.answer(
                f"Никого похожего на «{query}» не нашёл среди чатов MAX.\n"
                "Попробуй другое написание имени."
            )
            return

        if len(matches) > 1:
            # даём кнопки выбора — раньше бот просто печатал список и замолкал
            buttons = [
                [InlineKeyboardButton(text=title, callback_data=f"write:{chat_id}")]
                for chat_id, title in matches
            ]
            await message.answer(
                f"Нашёл несколько на «{html.escape(query)}» — выбери, кому написать:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )
            return

        chat_id, title = matches[0]
        await self._open_write_topic(account, chat_id, title, notify=message.answer)

    async def _open_write_topic(
        self, account: Account, chat_id: int, title: str, *, notify: Any
    ) -> None:
        """Открывает тему для чата MAX и зовёт писать. `notify` — куда ответить."""
        try:
            topic_id = await self._ensure_topic_by(account, chat_id, title, "dialog")
        except Exception as exc:  # noqa: BLE001
            log.exception("не смог создать тему для /write")
            await notify(f"Не смог открыть тему: {exc}")
            return

        await self.bot.send_message(
            chat_id=account.forum_chat_id,
            message_thread_id=topic_id,
            text=(
                f"✍️ Чат с <b>{html.escape(title)}</b> открыт.\n"
                "Пиши сюда — сообщения уйдут в MAX от твоего имени."
            ),
            parse_mode="HTML",
        )
        await notify(f"Готово: тема «{title}» создана.")

    async def _cmd_find(self, message: Message) -> None:
        if not await self._guard(message):
            return
        query = _command_arg(message.text)
        if not query:
            await message.answer("Что ищем? Например: /find договор")
            return

        # искать удобнее сразу по всем своим аккаунтам
        blocks: list[str] = []
        for account in self.accounts.owned_by(message.from_user.id):
            rows = account.storage.search(query, limit=10)
            for row in rows:
                who = row["sender_name"] or ("я" if row["outgoing"] else "?")
                chat = row["chat_title"] or row["max_chat_id"]
                prefix = f"[{account.name}] " if self.accounts.multi else ""
                preview = " ".join((row["text"] or "").split())[:90]
                blocks.append(
                    f"{prefix}<b>{html.escape(str(chat))}</b> · {html.escape(who)}\n"
                    f"{html.escape(preview)}"
                )
        await message.answer("\n\n".join(blocks[:15]) or "Ничего не нашлось.", parse_mode="HTML")

    async def _cmd_digest(self, message: Message) -> None:
        if not await self._guard(message):
            return
        # сводка использует AI — тратит бесплатное действие (у premium безлимит)
        if self.ai.enabled and not await self._gate_ai(message):
            return
        blocks = []
        for account in self.accounts.owned_by(message.from_user.id):
            text = await build_digest(account.storage, self.ai, hours=24)
            if text:
                head = f"<b>[{html.escape(account.name)}]</b>\n" if self.accounts.multi else ""
                blocks.append(head + text)
        await message.answer("\n\n".join(blocks) or "За сутки ничего важного.", parse_mode="HTML")

    async def _cmd_rule(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = await self._need_account(message)
        if account is None:
            return
        payload = _command_arg(message.text)
        if "|" not in payload:
            await message.answer(
                "Формат: /rule слово|действие\n"
                "Действия: urgent, mute, autoreply=текст\n"
                "Пример: /rule счёт|urgent"
            )
            return
        pattern, _, action_raw = payload.partition("|")
        action, _, value = action_raw.strip().partition("=")
        action = action.strip().lower()
        if action not in {"urgent", "mute", "autoreply"}:
            await message.answer("Не знаю такое действие. Есть: urgent, mute, autoreply=текст")
            return
        rule_id = account.storage.add_rule(pattern.strip(), action, value.strip())
        await message.answer(f"Правило #{rule_id} создано.")

    async def _cmd_rules(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = await self._need_account(message)
        if account is None:
            return
        rows = account.storage.list_rules()
        if not rows:
            await message.answer("Правил пока нет.")
            return
        lines = [
            f"#{row['id']} «{row['pattern']}» → {row['action']}"
            + (f" ({row['payload']})" if row["payload"] else "")
            for row in rows
        ]
        await message.answer("\n".join(lines))

    async def _cmd_rmrule(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = await self._need_account(message)
        if account is None:
            return
        raw = _command_arg(message.text)
        if not raw.isdigit():
            await message.answer("Формат: /rmrule 3")
            return
        await message.answer("Удалил." if account.storage.delete_rule(int(raw)) else "Такого правила нет.")

    async def _cmd_autoreply(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = self.accounts.by_forum(message.chat.id)
        if account is None or message.message_thread_id is None:
            await message.answer("Эту команду нужно писать внутри темы нужного чата.")
            return
        chat = account.storage.chat_by_topic(message.message_thread_id)
        if chat is None:
            await message.answer("Не понял, какому чату MAX принадлежит эта тема.")
            return
        text = _command_arg(message.text)
        account.storage.set_chat_flag(int(chat["max_chat_id"]), "autoreply", text)
        await message.answer("Автоответ выключен." if not text else f"Автоответ: {text}")

    # ------------------------------------------------------- ответ из темы
    async def _on_topic_reply(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = self.accounts.by_forum(message.chat.id)
        if account is None:
            return
        text = (message.text or "").strip()
        if not text or text.startswith("/"):
            return

        chat = account.storage.chat_by_topic(message.message_thread_id or 0)
        if chat is None:
            await message.reply("Не знаю, в какой чат MAX это отправить.")
            return

        reply_to = ""
        if message.reply_to_message is not None:
            origin = account.storage.max_msg_by_tg(message.reply_to_message.message_id)
            if origin is not None:
                reply_to = origin["max_msg_id"]

        try:
            await account.router.send_to_max(int(chat["max_chat_id"]), text, reply_to=reply_to)
        except Exception as exc:  # noqa: BLE001
            log.exception("не смог отправить в MAX")
            await message.reply(f"Не ушло: {exc}")
            return

        # галочка вместо ответного сообщения: не засоряем тему
        try:
            await message.react([ReactionTypeEmoji(emoji="👍")])
        except TelegramBadRequest:
            pass

    async def _on_topic_media(self, message: Message) -> None:
        """Фото или файл, отправленный в тему, уходит в тот же чат MAX."""
        if not await self._guard(message):
            return
        account = self.accounts.by_forum(message.chat.id)
        if account is None:
            return

        chat = account.storage.chat_by_topic(message.message_thread_id or 0)
        if chat is None:
            await message.reply("Не знаю, в какой чат MAX это отправить.")
            return
        await self._forward_media_to_max(message, account, int(chat["max_chat_id"]))

    async def _forward_media_to_max(
        self, message: Message, account: Account, chat_id: int, *, reply_to: str = ""
    ) -> None:
        """Общий путь для медиа из темы и из личной ленты: файл -> в чат MAX."""
        if not account.transport.supports_media:
            await message.reply("Текущий транспорт MAX не умеет отправлять файлы.")
            return

        file_id, filename, kind, size = tg_media_info(message)
        if size > TG_DOWNLOAD_LIMIT:
            await message.reply("⚠️ " + file_too_big_text(filename, size))
            return
        try:
            info = await self.bot.get_file(file_id)
            buffer = await self.bot.download_file(info.file_path)
            data = buffer.read()
        except TelegramBadRequest as exc:
            if "too big" in str(exc).lower():
                await message.reply("⚠️ " + file_too_big_text(filename, size))
            else:
                await message.reply(f"Не смог забрать файл из Telegram: {exc}")
            return

        try:
            await account.router.send_media_to_max(
                chat_id,
                data,
                filename=filename,
                kind=kind,
                caption=(message.caption or "").strip(),
                reply_to=reply_to,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("файл не ушёл в MAX")
            await message.reply(f"Не ушло: {exc}")
            return

        try:
            await message.react([ReactionTypeEmoji(emoji="👍")])
        except TelegramBadRequest:
            pass

    # ------------------------------------------------ ответ из плоской ленты
    def _resolve_by_tg_reply(
        self, owner_id: int, tg_msg_id: int
    ) -> tuple[Account, int, str] | None:
        """По реплаю в личке находит аккаунт, чат MAX и id исходного сообщения.

        Ищем среди всех аккаунтов владельца: у какого в базе есть это
        tg-сообщение (доставленное из MAX). Так плоский режим работает и когда
        аккаунтов несколько.
        """
        for account in self.accounts.owned_by(owner_id):
            row = account.storage.max_msg_by_tg(tg_msg_id)
            if row is not None:
                return account, int(row["max_chat_id"]), str(row["max_msg_id"])
        return None

    async def _on_private_reply(self, message: Message) -> None:
        if not await self._guard(message):
            return
        text = (message.text or "").strip()
        if not text or text.startswith("/"):
            return
        found = self._resolve_by_tg_reply(
            message.from_user.id, message.reply_to_message.message_id
        )
        if found is None:
            await message.reply(
                "Не понял, какому чату MAX это адресовано. Ответь реплаем на "
                "конкретное сообщение из ленты."
            )
            return
        account, chat_id, reply_to = found
        try:
            await account.router.send_to_max(chat_id, text, reply_to=reply_to)
        except Exception as exc:  # noqa: BLE001
            log.exception("не смог отправить в MAX из личной ленты")
            await message.reply(f"Не ушло: {exc}")
            return
        try:
            await message.react([ReactionTypeEmoji(emoji="👍")])
        except TelegramBadRequest:
            pass

    async def _on_private_media(self, message: Message) -> None:
        if not await self._guard(message):
            return
        found = self._resolve_by_tg_reply(
            message.from_user.id, message.reply_to_message.message_id
        )
        if found is None:
            await message.reply(
                "Не понял, какому чату MAX это адресовано. Ответь реплаем на "
                "конкретное сообщение из ленты."
            )
            return
        account, chat_id, reply_to = found
        await self._forward_media_to_max(message, account, chat_id, reply_to=reply_to)

    # ---------------------------------------------------------- кнопки
    async def _on_callback(self, query: CallbackQuery) -> None:
        if not await self._guard(query):
            return
        account = self._account_for(query)
        if account is None:
            await query.answer("Не понял, к какому аккаунту относится кнопка", show_alert=True)
            return

        data = query.data or ""
        action, _, rest = data.partition(":")

        if action == "mute":
            account.storage.set_chat_flag(int(rest), "muted", 1)
            await query.answer("Чат приглушён")
        elif action == "vip":
            account.storage.set_chat_flag(int(rest), "vip", 1)
            await query.answer("Чат помечен важным")
        elif action == "read":
            chat_id, _, msg_id = rest.partition(":")
            try:
                await account.transport.mark_read(int(chat_id), msg_id)
                await query.answer("Отмечено прочитанным в MAX")
            except Exception:  # noqa: BLE001
                await query.answer("Не получилось", show_alert=True)
        elif action == "draft":
            await self._make_drafts(query, account, int(rest))
        elif action == "send":
            await self._send_draft(query, account, rest)
        elif action == "write":
            await self._write_from_callback(query, account, rest)
        elif action == "keepunread":
            await self._hold_unread(query, account, rest)
        elif action == "readnow":
            await self._mark_read_now(query, account, rest)
        else:
            await query.answer()

    async def _write_from_callback(
        self, query: CallbackQuery, account: Account, rest: str
    ) -> None:
        """Кнопка выбора из /write: открывает тему для выбранного контакта."""
        if not account.forum_chat_id:
            await query.answer("Нужна привязанная группа-форум", show_alert=True)
            return
        try:
            chat_id = int(rest)
        except ValueError:
            await query.answer("Не понял выбор", show_alert=True)
            return
        title = account.transport.chat_title(chat_id) or f"MAX {chat_id}"
        await self._open_write_topic(
            account, chat_id, title, notify=lambda text: query.answer(text)
        )
        if query.message is not None:
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass

    async def _make_drafts(self, query: CallbackQuery, account: Account, chat_id: int) -> None:
        # черновики — AI-действие: списываем бесплатное (у premium безлимит)
        if self.billing is not None:
            user_id = query.from_user.id
            if not self.billing.can_use_ai(user_id):
                await query.answer(
                    "Бесплатные AI-действия на сегодня кончились. Premium: /premium",
                    show_alert=True,
                )
                return
            self.billing.note_ai_use(user_id)
        await query.answer("Думаю…")
        history = account.router.context_lines(chat_id)
        incoming = history[-1] if history else ""
        drafts = await self.ai.drafts(history, incoming)
        if not drafts:
            await query.answer("Не смог придумать ответ", show_alert=True)
            return

        key = (account.name, chat_id)
        self._drafts[key] = [d.text for d in drafts]
        buttons = [
            [
                InlineKeyboardButton(
                    text=f"▶ {d.tone[:24]}", callback_data=f"send:{chat_id}:{i}"
                )
            ]
            for i, d in enumerate(drafts)
        ]
        body = "\n\n".join(
            f"<b>{html.escape(d.tone)}</b>\n{html.escape(d.text)}" for d in drafts
        )
        if query.message is not None:
            await query.message.reply(
                body,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )

    async def _send_draft(self, query: CallbackQuery, account: Account, rest: str) -> None:
        chat_raw, _, index_raw = rest.partition(":")
        try:
            chat_id, index = int(chat_raw), int(index_raw)
            text = self._drafts[(account.name, chat_id)][index]
        except (ValueError, KeyError, IndexError):
            await query.answer("Черновик потерялся, сгенерируй заново", show_alert=True)
            return
        try:
            await account.router.send_to_max(chat_id, text)
        except Exception as exc:  # noqa: BLE001
            await query.answer(f"Не ушло: {exc}", show_alert=True)
            return
        await query.answer("Отправлено")
        if query.message is not None:
            await query.message.edit_reply_markup(reply_markup=None)

    # --------------------------------------------------------------- запуск
    async def run(self) -> None:
        for account in self.accounts:
            # /bind — авторитетный источник: если группу привязывали командой,
            # сохранённый id главнее значения из .env (там может остаться
            # заглушка из шаблона, из-за которой доставка уходит в никуда).
            stored = account.storage.get("forum_chat_id")
            if stored and int(stored) != account.forum_chat_id:
                self.accounts.rebind(account, int(stored))
                log.info(
                    "аккаунт «%s»: группа-приёмник восстановлена из /bind (%s)",
                    account.name,
                    stored,
                )
        try:
            me = await self.bot.get_me()
        except TelegramNetworkError as exc:
            log.error(
                "Telegram недоступен: %s\n"
                "api.telegram.org не открывается с этой машины. Обычно это "
                "блокировка провайдера или фаервол — проверь командой:\n"
                "    curl -sS -o /dev/null -m 10 -w \"%%{http_code}\\n\" https://api.telegram.org\n"
                "Ответ 200 или 302 — всё в порядке, таймаут — доступа нет.",
                exc,
            )
            raise
        except TelegramUnauthorizedError:
            log.error("Telegram отверг токен: проверь TELEGRAM_BOT_TOKEN в .env")
            raise
        log.info("Telegram-бот @%s запущен, аккаунтов MAX: %d", me.username, len(self.accounts))
        if self.mirror_dp is None:
            await self.dp.start_polling(self.bot, handle_signals=False)
            return
        try:
            mirror_me = await self.mirror_bot.get_me()
            log.info("бот зеркальных групп @%s запущен", mirror_me.username)
        except Exception:  # noqa: BLE001 - без группового бота личный мост всё равно живёт
            log.exception("бот зеркальных групп не запустился (TELEGRAM_MIRROR_BOT_TOKEN)")
            await self.dp.start_polling(self.bot, handle_signals=False)
            return
        await asyncio.gather(
            self.dp.start_polling(self.bot, handle_signals=False),
            self.mirror_dp.start_polling(self.mirror_bot, handle_signals=False),
        )

    async def notify(self, account: Account, text: str, **kwargs: Any) -> None:
        """Личное сообщение владельцу аккаунта (сводки, радар незакрытых)."""
        try:
            await self.bot.send_message(account.owner_id, text, **kwargs)
            return
        except Exception as exc:  # noqa: BLE001
            # частый случай: владелец не нажал /start, и в личку бот писать не
            # может — тогда кладём уведомление в группу с темами (General)
            log.warning("не смог написать владельцу аккаунта «%s»: %s", account.name, exc)
        forum = getattr(account, "forum_chat_id", None)
        if not forum:
            return
        try:
            await self.bot.send_message(forum, text, **kwargs)
        except Exception:  # noqa: BLE001
            log.exception("не смог написать и в группу аккаунта «%s»", account.name)

    async def close(self) -> None:
        await self.bot.session.close()
        if self.mirror_bot is not self.bot:
            await self.mirror_bot.session.close()
