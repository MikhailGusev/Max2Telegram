"""Шлюз помощника: вопросы из групп MAX — внешнему помощнику (Claude на другом сервере), ответы — обратно.

Кто-то в группе MAX пишет метку (ASSISTANT_TAGS, например «#СайберИИ») или отвечает на сообщение
помощника — шлюз кладёт вопрос в таблицу assistant_in (со скриншотами и файлами в ASSISTANT_DIR,
и со скриншотом, на который ответили). Помощник забирает вопросы и кладёт ответы в assistant_out
(через `python -m maxbridge.cli.assistant`), шлюз отправляет их в MAX ответом на вопрос — от имени
владельца аккаунта, с пометкой ASSISTANT_PREFIX. Частота ответов ограничена (ASSISTANT_MAX_PER_HOUR):
автоматические сообщения с личного аккаунта не должны выглядеть как спам.

Связь с помощником — только «он забирает сам»: сервер MaxBridge в России, до помощника не достучаться.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from ..models import MaxMessage

log = logging.getLogger("maxbridge.assistant")

SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_in (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    max_chat_id INTEGER NOT NULL,
    max_msg_id  TEXT NOT NULL,
    chat_title  TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    files       TEXT NOT NULL DEFAULT '[]',
    context     TEXT NOT NULL DEFAULT '',
    ts          INTEGER NOT NULL,
    taken       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (max_chat_id, max_msg_id)
);
CREATE TABLE IF NOT EXISTS assistant_out (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    max_chat_id INTEGER NOT NULL,
    reply_to    TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    file        TEXT NOT NULL DEFAULT '',
    created     INTEGER NOT NULL,
    sent        INTEGER NOT NULL DEFAULT 0,
    error       TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS assistant_sent (
    max_chat_id INTEGER NOT NULL,
    max_msg_id  TEXT NOT NULL,
    PRIMARY KEY (max_chat_id, max_msg_id)
);
"""

MEDIA_KINDS = {"photo", "file", "video", "voice", "audio"}
MAX_FILE = 20 * 1024 * 1024


def ensure_schema(storage: Any) -> None:
    with storage._lock:  # noqa: SLF001 — общий коннект и замок хранилища
        storage._db.executescript(SCHEMA)  # noqa: SLF001
        storage._db.commit()  # noqa: SLF001


class AssistantGateway:
    def __init__(self, router: Any, storage: Any, tags: list[str], folder: Path, prefix: str = "🤖 CyberAI:",
                 max_per_hour: int = 20, chats: set[int] | None = None) -> None:
        self.router = router
        self.storage = storage
        self.tags = [t.lower() for t in tags if t.strip()]
        self.folder = folder
        self.prefix = prefix
        self.max_per_hour = max_per_hour
        self.chats = chats or set()
        self._recent: OrderedDict[tuple[int, str], MaxMessage] = OrderedDict()
        self._sent_times: list[float] = []
        ensure_schema(storage)

    @classmethod
    def from_env(cls, router: Any, storage: Any, data_dir: Path) -> "AssistantGateway | None":
        raw = os.getenv("ASSISTANT_TAGS", "").strip()
        if not raw:
            return None
        chats = {int(c) for c in re.split(r"[,\s]+", os.getenv("ASSISTANT_CHATS", "")) if c.lstrip("-").isdigit()}
        return cls(
            router, storage,
            tags=[t.strip() for t in raw.split(",")],
            folder=Path(os.getenv("ASSISTANT_DIR", "") or data_dir / "assistant"),
            prefix=os.getenv("ASSISTANT_PREFIX", "🤖 CyberAI:").strip(),
            max_per_hour=int(os.getenv("ASSISTANT_MAX_PER_HOUR", "20") or 20),
            chats=chats,
        )

    # ------------------------------------------------------------- вопросы
    def _remember(self, message: MaxMessage) -> None:
        self._recent[(message.chat_id, str(message.message_id))] = message
        while len(self._recent) > 500:
            self._recent.popitem(last=False)

    def _is_ours(self, chat_id: int, msg_id: str) -> bool:
        with self.storage._lock:  # noqa: SLF001
            row = self.storage._db.execute(  # noqa: SLF001
                "SELECT 1 FROM assistant_sent WHERE max_chat_id=? AND max_msg_id=?", (chat_id, msg_id)
            ).fetchone()
        return row is not None

    def called(self, message: MaxMessage) -> bool:
        text = (message.text or "").lower()
        if any(t in text for t in self.tags):
            return True
        return bool(message.reply_to) and self._is_ours(message.chat_id, str(message.reply_to))

    def strip_tags(self, text: str) -> str:
        for t in self.tags:
            text = re.sub(re.escape(t), "", text, flags=re.IGNORECASE)
        return text.strip()

    async def consider(self, message: MaxMessage) -> bool:
        """Вызывается роутером на каждое входящее. -> взят ли вопрос."""
        if message.outgoing or message.chat_kind == "dialog":
            return False
        if self.chats and message.chat_id not in self.chats:
            return False
        self._remember(message)
        if not self.called(message):
            return False
        files = await self._files(message)
        context = ""
        if message.reply_to and not self._is_ours(message.chat_id, str(message.reply_to)):
            replied = self._recent.get((message.chat_id, str(message.reply_to)))
            if replied is not None:
                files += await self._files(replied)
                context = f"{replied.sender_name or 'кто-то'}: {replied.text or '[вложение]'}"
        title = message.chat_title or self.router.transport.chat_title(message.chat_id) or str(message.chat_id)
        with self.storage._lock:  # noqa: SLF001
            self.storage._db.execute(  # noqa: SLF001
                "INSERT OR IGNORE INTO assistant_in"
                " (max_chat_id, max_msg_id, chat_title, sender_name, text, files, context, ts)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (message.chat_id, str(message.message_id), title, message.sender_name or "",
                 self.strip_tags(message.text or ""), json.dumps(files, ensure_ascii=False), context, int(time.time())),
            )
            self.storage._db.commit()  # noqa: SLF001
        log.info("помощник: вопрос из «%s» от %s", title, message.sender_name)
        return True

    async def _files(self, message: MaxMessage) -> list[str]:
        out: list[str] = []
        self.folder.mkdir(parents=True, exist_ok=True)
        for i, att in enumerate(message.attachments):
            if att.kind not in MEDIA_KINDS:
                continue
            try:
                data, name = await self.router.transport.fetch_attachment(message, i)
            except Exception as exc:  # noqa: BLE001 — без вложения вопрос всё равно уходит
                log.warning("помощник: вложение не скачалось: %s", exc)
                continue
            if len(data) > MAX_FILE:
                continue
            safe = re.sub(r"[^\w.\-]+", "_", name or f"{att.kind}.bin")[-80:]
            path = self.folder / f"{int(time.time())}_{message.message_id}_{i}_{safe}"
            path.write_bytes(data)
            out.append(str(path))
            if att.kind == "voice":
                try:
                    heard = await self.router.transport.transcribe_voice(message, i)
                    if heard:
                        out.append(f"[голосовое: {heard}]")
                except Exception:  # noqa: BLE001
                    pass
        return out

    # -------------------------------------------------------------- ответы
    def _rate_ok(self) -> bool:
        now = time.time()
        self._sent_times = [t for t in self._sent_times if now - t < 3600]
        return len(self._sent_times) < self.max_per_hour

    async def send_pending(self) -> int:
        with self.storage._lock:  # noqa: SLF001
            rows = self.storage._db.execute(  # noqa: SLF001
                "SELECT * FROM assistant_out WHERE sent=0 ORDER BY id LIMIT 10"
            ).fetchall()
        done = 0
        for row in rows:
            if not self._rate_ok():
                log.warning("помощник: предел %s ответов в час — жду", self.max_per_hour)
                break
            text = f"{self.prefix} {row['text']}".strip() if row["text"] else ""
            try:
                if row["file"]:
                    path = Path(row["file"])
                    msg_id = await self.router.send_media_to_max(
                        int(row["max_chat_id"]), path.read_bytes(), filename=path.name,
                        kind="photo" if path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") else "file",
                        caption=text, reply_to=row["reply_to"],
                    )
                else:
                    msg_id = await self.router.send_to_max(int(row["max_chat_id"]), text, reply_to=row["reply_to"])
                status, error = 1, ""
            except Exception as exc:  # noqa: BLE001
                log.exception("помощник: ответ не ушёл")
                msg_id, status, error = "", 2, str(exc)[:300]
            with self.storage._lock:  # noqa: SLF001
                self.storage._db.execute(  # noqa: SLF001
                    "UPDATE assistant_out SET sent=?, error=? WHERE id=?", (status, error, row["id"])
                )
                if msg_id:
                    self.storage._db.execute(  # noqa: SLF001
                        "INSERT OR IGNORE INTO assistant_sent VALUES (?,?)", (int(row["max_chat_id"]), str(msg_id))
                    )
                self.storage._db.commit()  # noqa: SLF001
            if status == 1:
                self._sent_times.append(time.time())
                done += 1
        return done

    async def run(self, every: float = 3.0) -> None:
        log.info("помощник: метки %s, предел %s ответов/час", ", ".join(self.tags), self.max_per_hour)
        while True:
            try:
                await self.send_pending()
            except Exception:  # noqa: BLE001
                log.exception("помощник: сбой отправки")
            await asyncio.sleep(every)
