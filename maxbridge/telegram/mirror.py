"""Зеркальные группы: группа Telegram <-> группа MAX, все видят всех.

Кто-то из коллег есть только в MAX, кто-то только в Telegram. Бот сидит в
TG-группе (админом — иначе не видит обычные сообщения), а в MAX пишет от
аккаунта владельца моста:

  * TG -> MAX: «Иван Петров (TG):\\nтекст», фото и файлы — файлами;
    сообщения самого владельца уходят без подписи (это и так он);
  * MAX -> TG: «<b>Мария</b> · MAX» + текст/файл;
  * ответы остаются ответами в обе стороны (таблица mirror_msgs);
  * эхо собственных отправок в MAX назад не возвращается (Router).

Команды (только владелец, внутри TG-группы):
  /mirror_new [название] — создать группу в MAX и связать с этой
  /mirror имя|id         — связать с существующей группой MAX
  /mirror_link           — ссылка-приглашение в группу MAX
  /unmirror              — разорвать связь
"""

from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING, Any

from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, Message, ReplyParameters

from ..core.rules import Verdict
from ..models import INLINE_KINDS, MaxMessage

if TYPE_CHECKING:
    from ..accounts import Account

log = logging.getLogger("maxbridge.mirror")

MEDIA_FILTER_KINDS = ("photo", "document", "video", "voice", "audio")

#: сколько обычный Bot API отдаёт боту на скачивание (getFile)
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024


class FileTooBig(Exception):
    """Файл больше лимита Bot API на скачивание — бот его не заберёт."""

    def __init__(self, filename: str, size: int) -> None:
        self.filename, self.size = filename, size
        super().__init__(file_too_big_text(filename, size))


def file_too_big_text(filename: str, size: int) -> str:
    mb = size / 1024 / 1024
    return (
        f"Файл «{filename}» весит {mb:.1f} МБ, а Telegram даёт ботам скачивать "
        "только до 20 МБ — переложить его в MAX я не могу. Отправь его в MAX "
        "напрямую или ссылкой (Яндекс.Диск и т.п.)."
    )


def tg_media_info(message: Message) -> tuple[str, str, str, int]:
    """(file_id, имя, kind для MAX, размер) вложения сообщения Telegram."""
    if message.photo:
        p = message.photo[-1]
        return p.file_id, "image.jpg", "photo", p.file_size or 0
    if message.video:
        v = message.video
        return v.file_id, v.file_name or "video.mp4", "video", v.file_size or 0
    if message.voice:
        return message.voice.file_id, "voice.ogg", "file", message.voice.file_size or 0
    if message.audio:
        a = message.audio
        return a.file_id, a.file_name or "audio.mp3", "file", a.file_size or 0
    d = message.document
    return d.file_id, d.file_name or "file.bin", "file", d.file_size or 0


def _arg(text: str | None) -> str:
    parts = (text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def tg_author(message: Message) -> str:
    user = message.from_user
    if message.sender_chat is not None:  # анонимный админ / пост от имени группы
        return message.sender_chat.title or "Группа"
    if user is None:
        return "Кто-то"
    return user.full_name or (f"@{user.username}" if user.username else "Кто-то")


def max_text_from_tg(author: str, text: str, *, is_owner: bool) -> str:
    """Как сообщение из Telegram выглядит в MAX: первая строка — автор (в MAX
    имя выделяется жирным, см. author_bold), дальше текст."""
    text = text.strip()
    if is_owner:
        return text
    return f"{author} (TG)\n{text}" if text else f"{author} (TG)"


def author_bold(author: str, *, is_owner: bool) -> int:
    """Сколько первых символов (UTF-16, как считает MAX) сделать жирными."""
    return 0 if is_owner else len(author.encode("utf-16-le")) // 2


class MirrorMixin:
    """Подмешивается в TelegramBridge. Опирается на его bot/accounts/_guard/…"""

    bot: Any
    mirror_bot: Any  # отдельный «групповой» бот или тот же основной
    accounts: Any

    HELP = (
        "Я связываю группу Telegram с группой в MAX: всё, что пишут здесь, "
        "появляется там, и наоборот.\n\n"
        "Добавь меня в группу <b>администратором</b> и там дай команду:\n"
        "/mirror_new Название — создать группу в MAX и связать\n"
        "/mirror Название — связать с существующей группой MAX\n"
        "/mirror_link — ссылка-приглашение в группу MAX\n"
        "/mirror_inbox — копия группы в личный MaxBridge (вкл/выкл)\n"
        "/unmirror — отвязать\n\n"
        "Команды принимаю только от владельца моста."
    )

    def register_mirror(self, dp: Dispatcher, *, with_help: bool = False) -> None:
        if with_help:
            dp.message.register(self._cmd_mirror_help, CommandStart())
            dp.message.register(self._cmd_mirror_help, Command("help"))
        dp.message.register(self._cmd_mirror_new, Command("mirror_new"))
        dp.message.register(self._cmd_mirror_link, Command("mirror_link"))
        dp.message.register(self._cmd_unmirror, Command("unmirror"))
        dp.message.register(self._cmd_mirror_inbox, Command("mirror_inbox"))
        dp.message.register(self._cmd_mirror, Command("mirror"))
        # обычные сообщения связанных групп — раньше тем и лички основного бота
        dp.message.register(self._on_mirror_message, self.is_mirror_chat)

    async def _cmd_mirror_help(self, message: Message) -> None:
        await message.answer(self.HELP, parse_mode="HTML")

    # ------------------------------------------------------------ поиск связи
    def _mirror_of(self, tg_chat_id: int) -> tuple["Account", int] | None:
        for account in self.accounts:
            row = account.storage.mirror_by_tg(tg_chat_id)
            if row is not None:
                return account, int(row["max_chat_id"])
        return None

    def is_mirror_chat(self, message: Message) -> bool:
        """Фильтр aiogram: сообщение из группы, связанной зеркалом."""
        if message.chat.type not in ("group", "supergroup"):
            return False
        return self._mirror_of(message.chat.id) is not None

    async def _mirror_owner_account(self, message: Message) -> "Account | None":
        if message.chat.type not in ("group", "supergroup"):
            await message.answer("Эту команду нужно дать внутри группы Telegram, которую зеркалим.")
            return None
        owned = self.accounts.owned_by(message.from_user.id) if message.from_user else []
        if not owned:
            return None
        return owned[0]

    async def _bot_sees_everything(self, chat_id: int) -> bool:
        try:
            me = await self.mirror_bot.get_me()
            member = await self.mirror_bot.get_chat_member(chat_id, me.id)
        except Exception:  # noqa: BLE001
            return True  # не знаем — не пугаем зря
        return member.status in ("administrator", "creator") or bool(me.can_read_all_group_messages)

    async def _admin_hint(self, chat_id: int) -> str:
        if await self._bot_sees_everything(chat_id):
            return ""
        return (
            "\n\n⚠️ Сделай меня <b>администратором</b> этой группы — иначе я вижу "
            "только команды, а обычные сообщения коллег в MAX не попадут."
        )

    # ---------------------------------------------------------------- команды
    async def _cmd_mirror_new(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = await self._mirror_owner_account(message)
        if account is None:
            return
        if self._mirror_of(message.chat.id) is not None:
            await message.answer("Эта группа уже связана с MAX. Ссылка: /mirror_link, отвязать: /unmirror")
            return
        title = _arg(message.text) or (message.chat.title or "Группа")
        try:
            max_chat_id, link = await account.transport.create_group(title[:200])
        except Exception as exc:  # noqa: BLE001
            log.exception("зеркало: не смог создать группу в MAX")
            await message.answer(f"Не смог создать группу в MAX: {exc}")
            return
        account.storage.add_mirror(message.chat.id, max_chat_id, title)
        account.storage.upsert_chat(max_chat_id, title, "chat")
        log.info("зеркало: TG %s <-> MAX %s «%s» (создана)", message.chat.id, max_chat_id, title)
        link_line = (
            f"Ссылка для коллег в MAX:\n{html.escape(link)}"
            if link
            else "Ссылку получить не удалось — попробуй /mirror_link"
        )
        await message.answer(
            f"✅ Группа MAX «{html.escape(title)}» создана и связана с этой.\n\n"
            f"{link_line}\n\n"
            "Всё, что пишут здесь, появится там, и наоборот."
            + await self._admin_hint(message.chat.id),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    async def _cmd_mirror(self, message: Message) -> None:
        if not await self._guard(message):
            return
        account = await self._mirror_owner_account(message)
        if account is None:
            return
        query = _arg(message.text)
        if not query:
            await message.answer(
                "С какой группой MAX связать? Например: /mirror Коллеги\n"
                "Создать новую группу в MAX: /mirror_new Название"
            )
            return
        if query.lstrip("-").isdigit():
            max_chat_id, title = int(query), account.transport.chat_title(int(query)) or query
        else:
            # зеркалим только группы: личный диалог с одним человеком — не то
            matches = [
                m
                for m in account.transport.find_chats(query, limit=8)
                if account.transport.chat_kind(m[0]) in ("chat", "channel")
            ]
            if not matches:
                await message.answer(f"Не нашёл в MAX группу «{query}».")
                return
            if len(matches) > 1:
                listing = "\n".join(f"{t} — /mirror {cid}" for cid, t in matches)
                await message.answer(f"Нашёл несколько, выбери:\n{listing}")
                return
            max_chat_id, title = matches[0]
        account.storage.add_mirror(message.chat.id, max_chat_id, title)
        log.info("зеркало: TG %s <-> MAX %s «%s» (связана)", message.chat.id, max_chat_id, title)
        await message.answer(
            f"✅ Связал с группой MAX «{html.escape(title)}»." + await self._admin_hint(message.chat.id),
            parse_mode="HTML",
        )

    async def _cmd_mirror_link(self, message: Message) -> None:
        if not await self._guard(message):
            return
        found = self._mirror_of(message.chat.id)
        if found is None:
            await message.answer("Эта группа не связана с MAX. Создать: /mirror_new Название")
            return
        account, max_chat_id = found
        try:
            link = await account.transport.invite_link(max_chat_id)
            if not link:
                link = await account.transport.invite_link(max_chat_id, new=True)
        except Exception as exc:  # noqa: BLE001
            await message.answer(f"Не смог получить ссылку: {exc}")
            return
        await message.answer(
            f"Ссылка в группу MAX:\n{link}" if link else "MAX не выдал ссылку.",
            disable_web_page_preview=True,
        )

    async def _cmd_mirror_inbox(self, message: Message) -> None:
        """Вкл/выкл копию группы в личный форум владельца (для контроля)."""
        if not await self._guard(message):
            return
        found = self._mirror_of(message.chat.id)
        if found is None:
            await message.answer("Эта группа не связана с MAX.")
            return
        account, _ = found
        arg = _arg(message.text).lower()
        current = bool(account.storage.mirror_by_tg(message.chat.id)["inbox"])
        on = arg in ("on", "вкл", "да", "1") if arg else not current
        account.storage.set_mirror_inbox(message.chat.id, on)
        await message.answer(
            "👁 Копия этой группы теперь приходит и в личный MaxBridge — отдельной темой."
            if on
            else "Копия в личный MaxBridge выключена."
        )

    async def _cmd_unmirror(self, message: Message) -> None:
        if not await self._guard(message):
            return
        found = self._mirror_of(message.chat.id)
        if found is None:
            await message.answer("Эта группа и так не связана с MAX.")
            return
        account, max_chat_id = found
        account.storage.remove_mirror(message.chat.id)
        log.info("зеркало: TG %s отвязана от MAX %s", message.chat.id, max_chat_id)
        await message.answer("Связь с MAX разорвана. Группа в MAX осталась, просто больше не зеркалится.")

    # ------------------------------------------------------------- TG -> MAX
    async def _on_mirror_message(self, message: Message) -> None:
        found = self._mirror_of(message.chat.id)
        if found is None:
            return
        account, max_chat_id = found
        text = message.text or message.caption or ""
        if message.text and message.text.startswith("/"):
            return  # чужие/неизвестные команды в MAX не тащим
        has_media = any(getattr(message, k) for k in MEDIA_FILTER_KINDS)
        if not text and not has_media:
            return  # служебное: вступил, вышел, закрепил…

        # без подписи — только владелец ЭТОГО зеркала: пишем с его аккаунта MAX
        is_owner = bool(message.from_user and message.from_user.id == account.owner_id)
        author = tg_author(message)
        body = max_text_from_tg(author, text, is_owner=is_owner)
        who = {} if is_owner else {"author": author, "bold": author_bold(author, is_owner=False)}
        reply_to = ""
        if message.reply_to_message is not None:
            reply_to = account.storage.mirror_max_msg(message.chat.id, message.reply_to_message.message_id)

        try:
            if has_media:
                data, filename, kind = await self._download_tg_media(message)
                max_id = await account.router.mirror_send_media(
                    max_chat_id, data, filename=filename, kind=kind, caption=body, reply_to=reply_to,
                    **who,
                )
            else:
                max_id = await account.router.mirror_send(max_chat_id, body, reply_to=reply_to, **who)
        except Exception as exc:  # noqa: BLE001
            # в общую группу ошибки НЕ пишем — их видели бы все коллеги;
            # сообщаем только владельцу, лично
            if isinstance(exc, FileTooBig):
                log.info("зеркало: %s", exc)
                reason = str(exc)
            else:
                log.exception("зеркало: не ушло в MAX")
                reason = f"Ошибка: {exc}"
            group = html.escape(getattr(message.chat, "title", None) or "группа")
            what = html.escape((text or "").strip()[:200]) or "(вложение)"
            await self.notify(
                account,
                f"⚠️ <b>Зеркало «{group}»</b>: сообщение от {html.escape(author)} "
                f"не ушло в MAX.\n<i>{what}</i>\n\n{html.escape(reason)}",
                parse_mode="HTML",
            )
            return
        account.storage.link_mirror_msg(max_chat_id, max_id, message.chat.id, message.message_id)

    async def _download_tg_media(self, message: Message) -> tuple[bytes, str, str]:
        file_id, filename, kind, size = tg_media_info(message)
        if size > TG_DOWNLOAD_LIMIT:
            raise FileTooBig(filename, size)
        try:
            info = await self.mirror_bot.get_file(file_id)
        except TelegramBadRequest as exc:
            if "too big" in str(exc).lower():
                raise FileTooBig(filename, size) from exc
            raise
        buffer = await self.mirror_bot.download_file(info.file_path)
        return buffer.read(), filename, kind

    # ------------------------------------------------------------- MAX -> TG
    async def deliver_mirror(
        self,
        account: "Account",
        message: MaxMessage,
        tg_chat_id: int,
        *,
        data: bytes | None = None,
        filename: str = "",
    ) -> int | None:
        """MAX -> TG-группа. data/filename — файл уже на руках (владелец отправил
        его из личного MaxBridge), качать из MAX не нужно."""
        who = message.sender_name or ("Я" if message.outgoing else "Кто-то")
        header = f"<b>{html.escape(who)}</b> · MAX"
        reply_id = 0
        if message.reply_to:
            reply_id = account.storage.mirror_tg_msg(message.chat_id, message.reply_to)
        reply = ReplyParameters(message_id=reply_id, allow_sending_without_reply=True) if reply_id else None

        def compose(with_attachments: bool) -> str:
            rendered = self._render(message, Verdict(), with_attachments=with_attachments)
            rest = rendered.split("\n", 1)[1] if "\n" in rendered else ""
            return f"{header}\n{rest}" if rest else header

        if data is not None:
            caption = compose(False)
            if len(caption) > 1024:
                caption = caption[:1021] + "…"
            file = BufferedInputFile(data, filename=filename or "file.bin")
            common: dict[str, Any] = {
                "chat_id": tg_chat_id, "caption": caption, "parse_mode": "HTML", "reply_parameters": reply,
            }
            if filename.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                sent = await self.mirror_bot.send_photo(photo=file, **common)
            else:
                sent = await self.mirror_bot.send_document(document=file, **common)
            return sent.message_id

        if (
            message.attachments
            and account.transport.supports_media
            and message.attachments[0].kind not in INLINE_KINDS
        ):
            sent_id = await self._deliver_media(
                account, message, tg_chat_id, None, compose(False), None, reply=reply,
                bot=self.mirror_bot,
            )
            if sent_id is not None:
                return sent_id
        sent = await self.mirror_bot.send_message(
            chat_id=tg_chat_id,
            text=compose(True),
            parse_mode="HTML",
            reply_parameters=reply,
            disable_web_page_preview=True,
        )
        return sent.message_id
