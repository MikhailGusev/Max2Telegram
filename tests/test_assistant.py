"""Шлюз помощника: метка и ответ помощнику — вопрос в очередь, ответы — в MAX с пределом частоты."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from maxbridge.cli import assistant as cli  # noqa: E402
from maxbridge.core.assistant import AssistantGateway  # noqa: E402
from maxbridge.db import Storage  # noqa: E402
from maxbridge.models import Attachment, MaxMessage  # noqa: E402


class Transport:
    def __init__(self):
        self.fetched = []

    def chat_title(self, chat_id):
        return "Поток МИСИС"

    async def fetch_attachment(self, message, index=0):
        self.fetched.append((message.message_id, index))
        return b"\x89PNG-data", "screen.png"

    async def transcribe_voice(self, message, index=0):
        return "почему не сохраняется"


class Router:
    def __init__(self):
        self.transport = Transport()
        self.sent = []
        self.n = 900

    async def send_to_max(self, chat_id, text, *, reply_to=""):
        self.n += 1
        self.sent.append(("text", chat_id, text, reply_to))
        return str(self.n)

    async def send_media_to_max(self, chat_id, data, *, filename, kind="file", caption="", reply_to=""):
        self.n += 1
        self.sent.append(("media", chat_id, caption, reply_to, filename, kind))
        return str(self.n)


def gw(tmp_path, **kw):
    storage = Storage(tmp_path / "mb.db")
    router = Router()
    g = AssistantGateway(router, storage, ["#СайберИИ"], tmp_path / "files", **kw)
    return g, router, storage


def msg(mid, text="", chat=-10, kind="chat", reply_to="", atts=None, outgoing=False):
    return MaxMessage(chat_id=chat, message_id=str(mid), text=text, sender_name="Иван", chat_kind=kind,
                      reply_to=reply_to, attachments=atts or [], outgoing=outgoing)


def rows(storage, table):
    return [dict(r) for r in storage._db.execute(f"SELECT * FROM {table} ORDER BY id")]


async def test_tag_takes_question_and_ignores_chatter(tmp_path):
    g, router, storage = gw(tmp_path)
    assert not await g.consider(msg(1, "кто сделал лабу?"))
    assert not await g.consider(msg(2, "#сайберии привет", kind="dialog"))  # личка — не наше
    assert not await g.consider(msg(3, "#СайберИИ", outgoing=True))  # своё — не вопрос
    assert await g.consider(msg(4, "#сайберИИ почему серые «Связи»?"))
    (q,) = rows(storage, "assistant_in")
    assert q["text"] == "почему серые «Связи»?" and q["sender_name"] == "Иван" and q["chat_title"] == "Поток МИСИС"


async def test_reply_to_screenshot_brings_files(tmp_path):
    g, router, storage = gw(tmp_path)
    shot = msg(10, "", atts=[Attachment(kind="photo", url="u")])
    await g.consider(shot)  # без метки — только запомнили
    await g.consider(msg(11, "#СайберИИ что тут не так?", reply_to="10"))
    (q,) = rows(storage, "assistant_in")
    files = json.loads(q["files"])
    assert len(files) == 1 and Path(files[0]).read_bytes() == b"\x89PNG-data"
    assert q["context"].startswith("Иван:")


async def test_reply_to_assistant_answer_is_a_question(tmp_path):
    g, router, storage = gw(tmp_path)
    cli_db = __import__("sqlite3").connect(tmp_path / "mb.db")
    cli_db.row_factory = __import__("sqlite3").Row
    cli.send(cli_db, -10, "4", "Нажмите «Сохранить теги»")
    assert await g.send_pending() == 1
    kind, chat, text, reply_to = router.sent[0]
    assert text == "🤖 CyberAI: Нажмите «Сохранить теги»" and reply_to == "4"
    answer_id = str(router.n)
    assert await g.consider(msg(20, "а если не помогло?", reply_to=answer_id))  # ответ помощнику без метки


async def test_rate_limit_and_take_via_cli(tmp_path, monkeypatch):
    g, router, storage = gw(tmp_path, max_per_hour=2)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "mb.db"))
    db = cli.connect()
    for i in range(3):
        cli.send(db, -10, str(i), f"ответ {i}")
    assert await g.send_pending() == 2  # третий ждёт часа
    assert db.execute("SELECT count(*) FROM assistant_out WHERE sent=0").fetchone()[0] == 1
    await g.consider(msg(30, "#СайберИИ вопрос"))
    got = cli.take(db)
    assert len(got) == 1 and got[0]["text"] == "вопрос" and got[0]["chat"] == -10
    assert cli.take(db) == []  # взятое второй раз не отдаётся


async def test_voice_is_transcribed(tmp_path):
    g, router, storage = gw(tmp_path)
    await g.consider(msg(40, "#СайберИИ", atts=[Attachment(kind="voice")]))
    files = json.loads(rows(storage, "assistant_in")[0]["files"])
    assert "[голосовое: почему не сохраняется]" in files
