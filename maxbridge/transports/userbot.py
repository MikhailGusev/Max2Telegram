"""Транспорт «userbot»: аккаунт MAX целиком.

Видит ВСЕ входящие — личные диалоги, группы, каналы — и отвечает от имени
владельца аккаунта. Работает поверх внутреннего WS-протокола (см. maxproto/).

Ограничение по закону жанра: это неофициальный API, см. docs/LEGAL.md.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from ..maxproto import MaxProtocolError, MaxWSClient, Op
from ..models import Attachment, MaxMessage
from .base import MaxTransport

log = logging.getLogger("maxbridge.userbot")

#: как MAX называет типы вложений -> наши короткие имена
ATTACH_KINDS = {
    "PHOTO": "photo",
    "IMAGE": "photo",
    "VIDEO": "video",
    "AUDIO": "audio",
    "FILE": "file",
    "STICKER": "sticker",
    "SHARE": "link",
    "CONTROL": "system",
    "CALL": "call",
    "CONTACT": "contact",
    "LOCATION": "location",
}


class UserbotTransport(MaxTransport):
    name = "userbot"
    sees_everything = True
    supports_media = True

    def __init__(self, session_path: str | Path) -> None:
        super().__init__()
        self.client = MaxWSClient(session_path)
        self.client.on_packet(self._on_packet)
        self._titles: dict[int, str] = {}
        self._kinds: dict[int, str] = {}
        self._names: dict[int, str] = {}
        #: id собеседника -> id его личного диалога. Нужно, чтобы /write слал
        #: сообщение в чат, а не в id контакта (это разные числа в MAX).
        self._dialog_by_user: dict[int, int] = {}
        #: обратная связь: id диалога -> id собеседника. По ней chat_title()
        #: отдаёт имя, как только оно станет известно (в т.ч. после фонового
        #: резолва), — и тема «MAX 123…» переименовывается в нормальное имя.
        self._dialog_peer: dict[int, int] = {}
        self._task: asyncio.Task[None] | None = None
        self._resolving: set[int] = set()
        #: id, чьё имя MAX так и не отдал — не долбим повторно каждое сообщение
        self._unresolvable: set[int] = set()
        self._resolve_tasks: set[asyncio.Task[None]] = set()
        #: группы, по которым уже подтянули список участников (имена)
        self._members_loaded: set[int] = set()

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        await self.client.run_forever(on_ready=self._on_ready)

    async def stop(self) -> None:
        await self.client.close()

    async def _on_ready(self, payload: dict[str, Any]) -> None:
        """Вызывается после каждого успешного логина: обновляем справочники."""
        self._absorb_directory(payload)
        log.info(
            "MAX синхронизирован: чатов %d, известных имён %d",
            len(self._titles),
            len(self._names),
        )

    # ------------------------------------------------------------ справочники
    def _absorb_directory(self, payload: dict[str, Any]) -> None:
        """Разбирает ответ синхронизации: имена людей и названия чатов.

        Схема ответа MAX не документирована и меняется, поэтому парсим мягко —
        любое непонятное поле просто пропускаем.

        Порядок важен: сначала люди, потом чаты. Личные диалоги приходят вообще
        без поля title (у MAX их 98 из 100), и название приходится собирать из
        имени собеседника — без справочника имён получились бы «MAX -70123…».
        """
        for key in ("contacts", "profiles", "users"):
            for person in _iter_people(payload.get(key)):
                self._remember_person(person)

        for chat in payload.get("chats") or []:
            if not isinstance(chat, dict):
                continue
            chat_id = chat.get("id")
            if not isinstance(chat_id, int):
                continue

            kind = str(chat.get("type") or "CHAT").lower()
            kind = "dialog" if kind == "dialog" else kind
            self._kinds[chat_id] = kind

            if kind == "dialog":
                self._map_dialog(chat_id, chat)

            title = str(chat.get("title") or "")
            if not title and kind == "dialog":
                title = self._dialog_title(chat)
            if title:
                self._titles[chat_id] = title

    def _map_dialog(self, chat_id: int, chat: dict[str, Any]) -> None:
        """Запоминает, какому диалогу соответствует собеседник."""
        participants = chat.get("participants")
        if not isinstance(participants, dict):
            return
        for raw_id in participants:
            try:
                person_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if person_id and person_id != self.client.me_id:
                self._dialog_by_user[person_id] = chat_id
                self._dialog_peer[chat_id] = person_id

    def _dialog_title(self, chat: dict[str, Any]) -> str:
        """Имя собеседника в личном диалоге: участник, который не я."""
        participants = chat.get("participants")
        if not isinstance(participants, dict):
            return ""
        for raw_id in participants:
            try:
                person_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if person_id and person_id != self.client.me_id:
                return self._names.get(person_id, "")
        return ""

    def _remember_person(self, person: dict[str, Any]) -> None:
        contact = person.get("contact") if isinstance(person.get("contact"), dict) else {}
        person_id = person.get("id")
        if not isinstance(person_id, int):
            person_id = contact.get("id")
        if not isinstance(person_id, int):
            return
        name = _extract_name(person) or _extract_name(contact)
        if name:
            self._names[person_id] = str(name)

    def _schedule_resolve(self, user_id: int) -> None:
        """Запускает получение имени в фоне — НЕ блокируя приём сообщений.

        Раньше resolve ждали прямо в обработчике пакета, и таймаут opcode 32
        (MAX не отвечает на посторонних) морозил доставку всех сообщений на 30 с.
        Теперь сообщение уходит сразу, а имя (если MAX его отдаст) подтянется к
        следующим сообщениям этого отправителя.
        """
        if (
            not user_id
            or user_id in self._names
            or user_id in self._resolving
            or user_id in self._unresolvable
        ):
            return
        task = asyncio.create_task(self._resolve_user(user_id))
        self._resolve_tasks.add(task)
        task.add_done_callback(self._resolve_tasks.discard)

    def _schedule_members(self, chat_id: int) -> None:
        """Один раз на чат за сессию подтягивает список участников (для имён)."""
        if chat_id in self._members_loaded:
            return
        self._members_loaded.add(chat_id)
        task = asyncio.create_task(self._load_members(chat_id))
        self._resolve_tasks.add(task)
        task.add_done_callback(self._resolve_tasks.discard)

    async def _load_members(self, chat_id: int) -> None:
        """Забирает участников группы (опкод 59) и запоминает их имена.

        В ответе каждый участник — {contact:{id, names...}, presence, readMark};
        имя и id достаёт _remember_person из вложенного contact. Так «неизвестный»
        в группах превращается в реальные имена. Только чтение, ничего не меняет.
        """
        try:
            response = await asyncio.wait_for(
                self.client.invoke(
                    Op.GET_MEMBERS,
                    {"type": "MEMBER", "marker": 0, "chatId": chat_id, "count": 100},
                ),
                timeout=10,
            )
        except Exception as exc:  # noqa: BLE001 - имена не критичны для доставки
            # одна попытка на чат за сессию: для личных диалогов опкод может не
            # поддерживаться, и повтор на каждом сообщении был бы спамом
            log.debug("не смог получить участников чата %s: %s", chat_id, exc)
            return
        members = (response.get("payload") or {}).get("members") or []
        before = len(self._names)
        for member in members:
            if isinstance(member, dict):
                self._remember_person(member)
        log.info(
            "чат %s: участников %d, новых имён +%d",
            chat_id,
            len(members),
            len(self._names) - before,
        )

    async def _resolve_user(self, user_id: int) -> None:
        """Подтягивает имя отправителя. Вызывается в фоне через _schedule_resolve."""
        if user_id in self._names or user_id in self._resolving or not user_id:
            return
        self._resolving.add(user_id)
        try:
            # короткий таймаут: MAX на посторонних не отвечает, ждать 30 с незачем
            response = await asyncio.wait_for(
                self.client.invoke(Op.RESOLVE_USERS, {"contactIds": [user_id]}),
                timeout=10,
            )
            payload = response.get("payload") or {}
            # ответ MAX кладёт людей под разными ключами и то списком, то словарём
            # по id — забираем из всех известных вариантов
            for key in ("contacts", "profiles", "users"):
                for person in _iter_people(payload.get(key)):
                    self._remember_person(person)
            if user_id not in self._names:
                # имя не нашлось — покажем форму ответа (только ключи), чтобы
                # понять, где MAX прячет имя участника группы
                log.debug(
                    "RESOLVE_USERS не дал имя %s: ключи ответа=%s", user_id, sorted(payload.keys())
                )
                for key in ("contacts", "profiles", "users"):
                    sample = _first_person(payload.get(key))
                    if sample is not None:
                        log.debug("  %s[0] ключи=%s", key, sorted(sample.keys()))
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001 - имя не критично
            log.debug("не смог получить имя пользователя %s: %s", user_id, exc)
        finally:
            self._resolving.discard(user_id)
            if user_id not in self._names:
                # имя не отдали — помечаем, чтобы не долбить запрос на каждом
                # следующем сообщении (иначе поток фоновых таймаутов)
                self._unresolvable.add(user_id)

    def _peer_from_dialog_id(self, chat_id: int) -> int:
        """Собеседник личного диалога по id чата.

        У MAX id личного диалога = мой_id XOR id_собеседника (проверено на
        живых диалогах), так что собеседника можно вычислить даже для чата,
        которого нет в синхронизации и из которого ещё не было входящих.
        """
        me = self.client.me_id
        if not me or chat_id <= 0:
            return 0
        peer = chat_id ^ me
        return peer if 0 < peer != me else 0

    async def resolve_title(self, chat_id: int, kind: str = "dialog") -> str:
        """Название чата; для личного диалога без имени — спрашиваем имя у MAX."""
        title = self.chat_title(chat_id)
        if title or kind != "dialog":
            return title
        peer = self._dialog_peer.get(chat_id) or self._peer_from_dialog_id(chat_id)
        if not peer:
            return ""
        self._dialog_peer.setdefault(chat_id, peer)
        if peer not in self._names:
            self._unresolvable.discard(peer)  # явный запрос — даём ещё шанс
            await self._resolve_user(peer)
        name = self._names.get(peer, "")
        if not name:
            log.info("имя собеседника диалога %s (user %s) MAX не отдал", chat_id, peer)
        return name

    def chat_title(self, chat_id: int) -> str:
        title = self._titles.get(chat_id, "")
        if title:
            return title
        # личный диалог: название = имя собеседника, если уже узнали
        peer = self._dialog_peer.get(chat_id)
        return self._names.get(peer, "") if peer else ""

    @staticmethod
    def _match_tier(name: str, q: str) -> int:
        """Насколько хорошо имя совпадает с запросом. Меньше — точнее.

        0 — имя точно равно запросу («Аня» == «Аня»);
        1 — запрос начинает имя или одно из слов («Аня» → «Аня Бухмиллер»);
        2 — запрос где-то внутри («аня» → «Ваня», «Туманян»);
        3 — не совпало.
        Так точное имя не тонет среди случайных подстрок, и /write может
        выбрать одного человека вместо бесконечного «уточни».
        """
        name = name.casefold()
        if name == q:
            return 0
        if name.startswith(q) or any(word.startswith(q) for word in name.split()):
            return 1
        if q in name:
            return 2
        return 3

    def find_chats(self, query: str, limit: int = 10) -> list[tuple[int, str]]:
        """Поиск по синхронизированному при входе списку чатов и по контактам.

        Ищем среди названий чатов (групп и диалогов) и по именам контактов
        (у контакта id совпадает с chat_id личного диалога), затем оставляем
        только совпадения самого точного найденного уровня — см. _match_tier.
        """
        q = query.strip().casefold()
        if not q:
            return []

        # (tier, длина, имя_cf, chat_id, title)
        candidates: list[tuple[int, int, str, int, str]] = []
        seen: set[int] = set()

        def consider(chat_id: int, title: str) -> None:
            if not title or chat_id in seen:
                return
            tier = self._match_tier(title, q)
            if tier == 3:
                return
            seen.add(chat_id)
            candidates.append((tier, len(title), title.casefold(), chat_id, title))

        for chat_id, title in self._titles.items():
            consider(chat_id, title)

        # по имени собеседника: отправлять нужно в ЕГО ДИАЛОГ (chat_id),
        # а не в id контакта — это разные числа, иначе MAX ответит not.found
        for user_id, name in self._names.items():
            dialog_id = self._dialog_by_user.get(user_id)
            if dialog_id is not None:
                consider(dialog_id, name)

        if not candidates:
            return []

        best = min(item[0] for item in candidates)
        top = [item for item in candidates if item[0] == best]
        top.sort(key=lambda item: (item[1], item[2]))
        return [(chat_id, title) for _, _, _, chat_id, title in top][:limit]

    # --------------------------------------------------------------- события
    async def _on_packet(self, packet: dict[str, Any]) -> None:
        if packet.get("opcode") != Op.EVT_NEW_MESSAGE:
            return
        payload = packet.get("payload") or {}
        raw = payload.get("message") or {}
        chat_id = payload.get("chatId")
        if not isinstance(chat_id, int) or not raw:
            return

        sender_id = int(raw.get("sender") or raw.get("senderId") or 0)
        if sender_id and sender_id not in self._names:
            # в группе имена берём из списка участников (опкод 59 — работает).
            # В личном диалоге — resolve (опкод 32), а так как на людей не из
            # контактов он имени не отдаёт, один раз пробуем и список участников
            # диалога. Всё в фоне, чтобы не блокировать доставку.
            if self._kinds.get(chat_id) == "chat":
                self._schedule_members(chat_id)
            else:
                self._schedule_resolve(sender_id)
                self._schedule_members(chat_id)

        sender_name = self._names.get(sender_id, "")
        if not sender_name and sender_id != self.client.me_id:
            # диагностика групповых чатов: имя не определилось — покажем, в каком
            # поле пакета лежит отправитель (только КЛЮЧИ, без приватного текста)
            log.debug(
                "имя отправителя не определилось: chat=%s kind=%s sender_id=%s ключи_сообщения=%s",
                chat_id,
                self._kinds.get(chat_id, "?"),
                sender_id,
                sorted(raw.keys()),
            )

        # запоминаем собеседника личного диалога — имя подтянется позже, если
        # сейчас неизвестно (см. chat_title)
        if (
            sender_id
            and sender_id != self.client.me_id
            and self._kinds.get(chat_id, "dialog") == "dialog"
        ):
            self._dialog_peer.setdefault(chat_id, sender_id)

        # в личном диалоге собеседник и есть название чата: если при
        # синхронизации имени ещё не знали, забираем его из первого же письма
        if (
            sender_name
            and not self._titles.get(chat_id)
            and self._kinds.get(chat_id, "dialog") == "dialog"
            and sender_id != self.client.me_id
        ):
            self._titles[chat_id] = sender_name

        attaches_raw = raw.get("attaches") or []
        text_val = str(raw.get("text") or "")

        # пересланное сообщение (link.type=FORWARD): текст и файл лежат во
        # вложенном link.message, а внешнее — пустое. Достаём контент оттуда.
        link = raw.get("link") or {}
        fwd = (
            link.get("message")
            if isinstance(link, dict) and str(link.get("type") or "").upper() == "FORWARD"
            else None
        )
        fwd_chat = fwd_msg = None
        if isinstance(fwd, dict):
            if not attaches_raw:
                attaches_raw = fwd.get("attaches") or []
            if not text_val:
                text_val = str(fwd.get("text") or "")
            fwd_chat, fwd_msg = link.get("chatId"), fwd.get("id")

        outgoing = bool(sender_id and sender_id == self.client.me_id)
        attachments = _parse_attaches(attaches_raw, outgoing=outgoing)
        # для скачивания пересланного файла нужны координаты оригинала
        if fwd_chat is not None and fwd_msg is not None:
            for att in attachments:
                att.raw.setdefault("_fwd_chat", fwd_chat)
                att.raw.setdefault("_fwd_msg", fwd_msg)

        message = MaxMessage(
            chat_id=chat_id,
            message_id=str(raw.get("id") or ""),
            text=text_val,
            sender_id=sender_id,
            sender_name=sender_name,
            chat_title=self.chat_title(chat_id),
            chat_kind=self._kinds.get(chat_id, "dialog"),
            ts=int(raw.get("time") or 0) or int(time.time() * 1000),
            outgoing=outgoing,
            reply_to=str((link.get("messageId") if isinstance(link, dict) else "") or ""),
            attachments=attachments,
            raw=raw,
        )

        await self._emit(message)

    # ---------------------------------------------------------------- методы
    async def _send_with_reconnect(self, coro_factory: Any) -> dict[str, Any]:
        """Отправка, переживающая обрыв соединения.

        MAX иногда рвёт WS или оказывается в окне переподключения в момент
        отправки — ответ падал то с «соединение закрыто», то с «нет соединения
        с MAX». run_forever переподключается сам; здесь мы ждём восстановления
        связи и повторяем отправку. Повтор — НЕСКОЛЬКО раз: связь может «моргнуть»
        подряд (тогда одного повтора мало, и ошибка вылезала наружу).
        """
        for attempt in range(3):
            try:
                return await coro_factory()
            except MaxProtocolError as exc:
                msg = str(exc).lower()
                if "закры" not in msg and "нет соединения" not in msg:
                    raise
                log.info(
                    "нет связи с MAX при отправке (попытка %d) — жду переподключения",
                    attempt + 1,
                )
                reconnected = False
                for _ in range(40):  # до ~20 с ожидания реконнекта
                    if self.client.connected:
                        reconnected = True
                        break
                    await asyncio.sleep(0.5)
                if not reconnected:
                    break  # связь так и не встала — повторять нет смысла
        raise MaxProtocolError(
            "MAX недоступен: соединение не восстановилось (сетевой сбой, "
            "сбой на стороне MAX или бан IP/устройства)"
        )

    async def send(self, chat_id: int, text: str, *, reply_to: str = "", bold: int = 0) -> str:
        """bold — сколько первых символов (в UTF-16, как считает MAX) сделать жирными."""
        elements = _bold_elements(bold)
        try:
            response = await self._send_with_reconnect(
                lambda: self.client.send_message(
                    chat_id, text, reply_to=reply_to or None, elements=elements
                )
            )
        except MaxProtocolError as exc:
            if not elements or "proto." not in str(exc):
                raise
            # форматирование MAX не принял — главное, чтобы текст дошёл
            log.warning("MAX не принял жирный шрифт (%s) — отправляю без него", exc)
            response = await self._send_with_reconnect(
                lambda: self.client.send_message(chat_id, text, reply_to=reply_to or None)
            )
        payload = response.get("payload") or {}
        message = payload.get("message") or {}
        return str(message.get("id") or "")

    async def fetch_attachment(self, message: MaxMessage, index: int = 0) -> tuple[bytes, str]:
        """Скачивает вложение: фото по прямой ссылке, файлы и видео — через
        отдельный запрос ссылки (она подписанная и живёт недолго)."""
        if index >= len(message.attachments):
            raise ValueError("нет такого вложения")
        attachment = message.attachments[index]
        raw = attachment.raw

        # для пересланного файла качаем по координатам оригинала (иначе MAX
        # не найдёт файл в текущем сообщении)
        dl_chat = int(raw.get("_fwd_chat") or message.chat_id)
        dl_msg = str(raw.get("_fwd_msg") or message.message_id)

        # скачивание по id, а не по kind: аудио/голосовые/документы приходят с
        # fileId (как файлы), видео — с videoId. Фото обычно уже с прямым url.
        url = attachment.url
        if raw.get("videoId") is not None:
            url = await self.client.video_url(dl_chat, dl_msg, int(raw["videoId"]))
        elif raw.get("fileId") is not None:
            url = await self.client.file_url(dl_chat, dl_msg, int(raw["fileId"]))
        elif raw.get("audioId") is not None and not url:
            data = await self._download_audio(dl_chat, dl_msg, int(raw["audioId"]))
            return data, attachment.name or _sniff_name(data, attachment.kind)

        if not url:
            raise ValueError(f"не смог определить ссылку на вложение «{attachment.kind}»")

        data = await self.client.download(url)
        name = attachment.name
        if not name:
            # у голосовых имени нет — расширение по содержимому, чтобы Telegram
            # и плееры правильно поняли формат
            name = _sniff_name(data, attachment.kind)
        return data, name

    async def transcribe_voice(self, message: MaxMessage, index: int = 0) -> str:
        """Расшифровка голосового встроенными средствами MAX (опкод 202)."""
        if index >= len(message.attachments):
            return ""
        raw = message.attachments[index].raw
        media_id = raw.get("audioId") if raw.get("audioId") is not None else raw.get("videoId")
        if media_id is None:
            return ""
        # пересланное — по координатам оригинала, как и скачивание
        chat_id = int(raw.get("_fwd_chat") or message.chat_id)
        message_id = str(raw.get("_fwd_msg") or message.message_id)
        return await self.client.transcribe(chat_id, message_id, int(media_id))

    async def _download_audio(self, chat_id: int, message_id: str, audio_id: int) -> bytes:
        """Скачивает голосовое: перебирает ссылки-кандидаты, пока одна не отдаст файл."""
        candidates = await self.client.audio_candidates(chat_id, message_id, audio_id)
        errors: list[str] = []
        for label, url in candidates:
            try:
                data = await self.client.download(url)
            except Exception as exc:  # noqa: BLE001 - пробуем следующую ссылку
                errors.append(f"{label}: {exc}")
                continue
            if data:
                log.info("аудио %s: скачано через %s (%d байт)", audio_id, label, len(data))
                return data
            errors.append(f"{label}: пусто")
        detail = "; ".join(errors) or "ни одной ссылки"
        raise ValueError(f"голосовое не скачалось ({detail})")

    async def send_media(
        self,
        chat_id: int,
        data: bytes,
        *,
        filename: str,
        kind: str = "file",
        caption: str = "",
        reply_to: str = "",
        bold: int = 0,
    ) -> str:
        if kind == "photo":
            attach = await self.client.upload_photo(chat_id, data, filename)
        elif kind == "video":
            attach = await self.client.upload_video(chat_id, data, filename)
        else:
            # MAX отвергает загрузку по расширению (.html — проверено вживую
            # 8.12.2026: ни формой, ни raw, ни с text/html). Такие сразу в zip;
            # остальные — пробуем как есть, а на отказ 415 тоже отвечаем zip
            zip_it = filename.lower().endswith(BLOCKED_EXTENSIONS)
            if not zip_it:
                try:
                    attach = await self.client.upload_file(chat_id, data, filename)
                except MaxProtocolError as exc:
                    if "HTTP 415" not in str(exc):
                        raise
                    log.info("MAX не принял %s (415) — отправлю архивом", filename)
                    zip_it = True
            if zip_it:
                zipped, zip_name = _zip_one(data, filename)
                attach = await self.client.upload_file(chat_id, zipped, zip_name)
                note = f"(MAX не принимает такие файлы — {filename} внутри архива)"
                caption = f"{caption}\n{note}" if caption else note

        try:
            response = await self._send_with_reconnect(
                lambda: self.client.send_message(
                    chat_id, caption, reply_to=reply_to or None, attaches=[attach],
                    elements=_bold_elements(bold),
                )
            )
        except MaxProtocolError as exc:
            if not bold or "proto." not in str(exc):
                raise
            log.warning("MAX не принял жирный шрифт (%s) — отправляю без него", exc)
            response = await self._send_with_reconnect(
                lambda: self.client.send_message(
                    chat_id, caption, reply_to=reply_to or None, attaches=[attach]
                )
            )
        message = (response.get("payload") or {}).get("message") or {}
        return str(message.get("id") or "")

    def my_name(self) -> str:
        me = self.client.me_id
        return self._names.get(me, "") or str(_extract_name(self.client.profile or {}) or "")

    def chat_kind(self, chat_id: int) -> str:
        return self._kinds.get(chat_id, "")

    async def create_group(self, title: str) -> tuple[int, str]:
        """Создаёт группу MAX от имени владельца. Возвращает (chat_id, ссылка)."""
        chat = await self.client.create_chat(title)
        chat_id = int(chat["id"])
        self._titles[chat_id] = str(chat.get("title") or title)
        self._kinds[chat_id] = "chat"
        link = str(chat.get("link") or "")
        if not link:
            try:
                link = await self.client.invite_link(chat_id, new=True)
            except Exception as exc:  # noqa: BLE001 - группа уже есть, ссылку можно взять позже
                log.warning("группа %s создана, но ссылку не получил: %s", chat_id, exc)
        return chat_id, link

    async def invite_link(self, chat_id: int, *, new: bool = False) -> str:
        return await self.client.invite_link(chat_id, new=new)

    async def mark_read(self, chat_id: int, message_id: str) -> None:
        await self.client.mark_read(chat_id, message_id)

    async def react(self, chat_id: int, message_id: str, emoji: str) -> None:
        await self.client.react(chat_id, message_id, emoji)


def _iter_people(container: Any):
    """Перебирает людей в ответе MAX, где это может быть список ИЛИ словарь по id."""
    if isinstance(container, list):
        for item in container:
            if isinstance(item, dict):
                yield item
    elif isinstance(container, dict):
        for item in container.values():
            if isinstance(item, dict):
                yield item


def _first_person(container: Any) -> dict[str, Any] | None:
    for item in _iter_people(container):
        return item
    return None


def _extract_name(data: dict[str, Any]) -> str:
    """Достаёт отображаемое имя из объекта человека в любом из виденных форматов."""
    if not isinstance(data, dict):
        return ""
    names = data.get("names")
    if isinstance(names, list) and names and isinstance(names[0], dict):
        first = names[0].get("name")
        if first:
            return str(first)
    return str(data.get("name") or data.get("firstName") or "")


def _sniff_name(data: bytes, kind: str) -> str:
    """Имя файла с расширением по сигнатуре содержимого (для безымянных медиа)."""
    head = data[:12]
    if head.startswith(b"OggS"):
        ext = "ogg"
    elif head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        ext = "mp3"
    elif head[4:8] == b"ftyp":
        ext = "m4a" if kind in {"audio", "voice"} else "mp4"
    elif head.startswith(b"RIFF"):
        ext = "wav"
    else:
        return _default_name(kind)
    base = "voice" if kind in {"audio", "voice"} else kind or "file"
    return f"{base}.{ext}"


def _default_name(kind: str) -> str:
    return {
        "photo": "image.jpg",
        "video": "video.mp4",
        "audio": "audio.ogg",
        "sticker": "sticker.webp",
    }.get(kind, "file.bin")


def utf16_len(text: str) -> int:
    """Длина строки так, как её считает MAX (JS): в единицах UTF-16."""
    return len(text.encode("utf-16-le")) // 2


def _bold_elements(length: int) -> list[dict[str, Any]] | None:
    if length <= 0:
        return None
    return [{"type": "STRONG", "from": 0, "length": int(length)}]


#: расширения, которые MAX не принимает к загрузке (HTTP 415) — шлём в zip
BLOCKED_EXTENSIONS = (".html", ".htm")


def _zip_one(data: bytes, filename: str) -> tuple[bytes, str]:
    """Один файл -> zip в памяти. Имя архива: «имя_без_расширения.zip»."""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(filename, data)
    stem = filename.rsplit(".", 1)[0] or "file"
    return buffer.getvalue(), f"{stem}.zip"


def _fmt_duration(ms: Any) -> str:
    try:
        sec = int(ms) // 1000
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _call_label(item: dict[str, Any], outgoing: bool) -> str:
    """Подпись звонка — как в веб-клиенте MAX (hangupType + направление)."""
    video = str(item.get("callType") or "").upper() == "VIDEO"
    what = "видеозвонок" if video else "звонок"
    hangup = str(item.get("hangupType") or "HUNGUP").upper()
    if hangup == "HUNGUP":
        label = f"{'Исходящий' if outgoing else 'Входящий'} {what}"
        duration = _fmt_duration(item.get("duration"))
        if duration:
            label += f" · {duration}"
    elif hangup == "MISSED":
        label = f"Исходящий {what} · без ответа" if outgoing else f"Пропущенный {what}"
    else:  # REJECTED / CANCELED
        label = f"Отменённый {what}" if outgoing else f"Пропущенный {what}"
    return label


def _vcf_field(vcf: str, key: str) -> str:
    for line in vcf.splitlines():
        head, _, value = line.partition(":")
        if head.split(";")[0].strip().upper() == key and value.strip():
            return value.strip()
    return ""


def _contact_label(item: dict[str, Any]) -> tuple[str, str]:
    """(имя, телефон) контакта: из полей, а если их нет — из vCard."""
    vcf = str(item.get("vcfBody") or "")
    name = str(item.get("name") or "").strip() or " ".join(
        part for part in (str(item.get("firstName") or "").strip(), str(item.get("lastName") or "").strip()) if part
    )
    if not name and vcf:
        name = _vcf_field(vcf, "FN") or _vcf_field(vcf, "N").replace(";", " ").strip()
    phone = str(item.get("phone") or "").strip() or (_vcf_field(vcf, "TEL") if vcf else "")
    if phone and phone[0].isdigit() and len(phone) >= 10:
        phone = "+" + phone
    return name or "контакт", phone


def _parse_attaches(attaches: list[Any], *, outgoing: bool = False) -> list[Attachment]:
    result: list[Attachment] = []
    for item in attaches:
        if not isinstance(item, dict):
            continue
        raw_kind = str(item.get("_type") or item.get("type") or "").upper()
        kind = ATTACH_KINDS.get(raw_kind, "")
        if not kind:
            # тип неизвестен или UNSUPPORTED (так MAX шлёт голосовые нашему
            # web-клиенту) — определяем по идентификатору внутри вложения
            if item.get("audioId") is not None:
                kind = "audio"
            elif item.get("videoId") is not None:
                kind = "video"
            elif item.get("fileId") is not None:
                kind = "file"
            else:
                kind = raw_kind.lower() or "unknown"
        url = str(item.get("url") or item.get("baseUrl") or "")
        name = str(item.get("name") or item.get("fileName") or "")
        if kind == "call":
            name, url = "📞 " + _call_label(item, outgoing), str(item.get("joinLink") or "")
        elif kind == "contact":
            contact, phone = _contact_label(item)
            name, url = f"👤 {contact}" + (f", {phone}" if phone else ""), ""
        elif kind == "location":
            lat, lon = item.get("latitude"), item.get("longitude")
            name = "📍 Геопозиция"
            url = f"https://yandex.ru/maps/?pt={lon},{lat}&z=16&l=map" if lat is not None and lon is not None else ""
        result.append(Attachment(kind=kind, url=url, name=name, raw=item))
    return result
