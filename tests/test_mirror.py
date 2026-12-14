"""Зеркальные группы TG <-> MAX: маршрут, ответы, защита от эха."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from maxbridge.config import load_config
from maxbridge.core.ai import AiAssistant
from maxbridge.core.router import Router
from maxbridge.db import Storage
from maxbridge.models import MaxMessage
from maxbridge.telegram.mirror import max_text_from_tg, tg_author
from tests.test_router import FakeTransport

TG = -100777
MAX = 555


class MirrorSink:
    def __init__(self) -> None:
        self.forum: list[MaxMessage] = []
        self.mirror: list[tuple[MaxMessage, int]] = []
        self.files: list[tuple[str, bytes | None]] = []

    async def deliver(self, message, verdict):  # noqa: ANN001
        self.forum.append(message)
        return 1

    async def deliver_mirror(self, message, tg_chat_id):  # noqa: ANN001
        self.mirror.append((message, tg_chat_id))
        return 9000 + len(self.mirror)

    async def deliver_copy(self, message, data=None, filename=""):  # noqa: ANN001
        self.forum.append(message)
        self.files.append((filename, data))
        return 1


@pytest.fixture()
def setup(tmp_path: Path):
    config = load_config(tmp_path / "нет.env")
    config.db_path = tmp_path / "t.db"
    config.stealth_mode = True
    storage = Storage(config.db_path)
    router = Router(config, storage, FakeTransport(), AiAssistant(""))
    sink = MirrorSink()
    router.attach_telegram(sink)
    storage.add_mirror(TG, MAX, "Коллеги")
    router.MIRROR_ECHO_WAIT = 0.05
    return router, storage, sink


def msg(mid: str, *, outgoing=False, text="привет", reply_to="", chat=MAX) -> MaxMessage:
    return MaxMessage(chat_id=chat, message_id=mid, text=text, sender_id=7, sender_name="Мария",
                      outgoing=outgoing, reply_to=reply_to)


async def test_incoming_goes_to_mirror_not_forum(setup):
    router, storage, sink = setup
    await router.handle_max_message(msg("m1"))
    assert [(m.message_id, t) for m, t in sink.mirror] == [("m1", TG)]
    assert sink.forum == []
    assert storage.mirror_tg_msg(MAX, "m1") == 9001


async def test_other_chats_still_go_to_forum(setup):
    router, _, sink = setup
    await router.handle_max_message(msg("x1", chat=999))
    assert len(sink.forum) == 1 and sink.mirror == []


async def test_echo_of_our_send_is_dropped(setup):
    router, _, sink = setup
    sent_id = await router.mirror_send(MAX, "Иван (TG):\nпривет")
    await router.handle_max_message(msg(sent_id, outgoing=True))
    await asyncio.sleep(0.1)
    assert sink.mirror == [], "своё же пересланное не возвращаем в TG"


async def test_owner_writing_in_max_app_is_mirrored(setup):
    router, _, sink = setup
    await router.handle_max_message(msg("own-1", outgoing=True, text="написал из MAX"))
    await asyncio.sleep(0.1)
    assert [m.message_id for m, _ in sink.mirror] == ["own-1"]


def test_storage_links_both_ways(tmp_path: Path):
    storage = Storage(tmp_path / "s.db")
    storage.add_mirror(TG, MAX, "x")
    storage.link_mirror_msg(MAX, "m5", TG, 42)
    assert storage.mirror_max_msg(TG, 42) == "m5"
    assert storage.mirror_tg_msg(MAX, "m5") == 42
    # перепривязка группы убирает старую связь
    storage.add_mirror(TG, 777, "y")
    assert storage.mirror_by_max(MAX) is None and storage.mirror_by_tg(TG)["max_chat_id"] == 777
    assert storage.remove_mirror(TG) and storage.mirror_by_tg(TG) is None


def test_tg_text_format():
    assert max_text_from_tg("Иван Петров", "привет", is_owner=False) == "Иван Петров (TG)\nпривет"
    from maxbridge.telegram.mirror import author_bold
    assert author_bold("Иван Петров", is_owner=False) == 11
    assert author_bold("Seva 😀", is_owner=False) == 7, "эмодзи — две единицы UTF-16, как в MAX"
    assert author_bold("Михаил", is_owner=True) == 0
    assert max_text_from_tg("Михаил", "привет", is_owner=True) == "привет"
    user = SimpleNamespace(full_name="Иван Петров", username="ivan")
    assert tg_author(SimpleNamespace(from_user=user, sender_chat=None)) == "Иван Петров"


# ------------------------------------------------------- Telegram-сторона
from maxbridge.models import Attachment  # noqa: E402
from tests.test_topics import _bridge  # noqa: E402


class _MirrorBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, **kw):
        self.sent.append(kw)
        return SimpleNamespace(message_id=500 + len(self.sent))


def _tg_message(text: str, *, user_id: int, name: str, reply_to: int | None = None):
    replies = []
    return SimpleNamespace(
        chat=SimpleNamespace(id=TG, type="supergroup"),
        from_user=SimpleNamespace(id=user_id, full_name=name, username=None),
        sender_chat=None,
        text=text,
        caption=None,
        photo=None, document=None, video=None, voice=None, audio=None,
        reply_to_message=SimpleNamespace(message_id=reply_to) if reply_to else None,
        message_id=77,
        reply=lambda t: replies.append(t),
    )


async def test_max_to_tg_rendering_and_reply(tmp_path: Path):
    bridge, account, _ = _bridge(tmp_path)
    bridge.bot = _MirrorBot()
    bridge.mirror_bot = bridge.bot
    account.storage.add_mirror(TG, MAX, "Коллеги")
    account.storage.link_mirror_msg(MAX, "orig", TG, 321)
    account.transport = SimpleNamespace(supports_media=True, chat_title=lambda c: "")
    m = MaxMessage(chat_id=MAX, message_id="m1", text="есть <идея>", sender_name="Мария",
                   reply_to="orig",
                   attachments=[Attachment(kind="contact", name="👤 Бирюкова, +7916")])
    tg_id = await bridge.deliver_mirror(account, m, TG)
    sent = bridge.bot.sent[-1]
    assert tg_id == 501 and sent["chat_id"] == TG
    assert sent["text"].startswith("<b>Мария</b> · MAX\nесть &lt;идея&gt;")
    assert "👤 Бирюкова" in sent["text"]
    assert sent["reply_parameters"].message_id == 321


async def test_tg_to_max_prefix_and_reply(tmp_path: Path):
    bridge, account, _ = _bridge(tmp_path)
    account.storage.add_mirror(TG, MAX, "Коллеги")
    account.storage.link_mirror_msg(MAX, "max-orig", TG, 55)
    calls = []

    async def mirror_send(chat_id, text, *, reply_to="", author="", bold=0):  # noqa: ANN001
        calls.append((chat_id, text, reply_to, author, bold))
        return "max-new"

    account.router.mirror_send = mirror_send
    assert bridge.is_mirror_chat(_tg_message("x", user_id=1, name="a"))

    await bridge._on_mirror_message(_tg_message("привет всем", user_id=222, name="Иван Петров", reply_to=55))
    await bridge._on_mirror_message(_tg_message("и от меня", user_id=111, name="Михаил"))  # владелец
    await bridge._on_mirror_message(_tg_message("/start", user_id=222, name="Иван Петров"))
    assert calls == [
        (MAX, "Иван Петров (TG)\nпривет всем", "max-orig", "Иван Петров", 11),
        (MAX, "и от меня", "", "", 0),
    ]
    assert account.storage.mirror_max_msg(TG, 77) == "max-new"


def _handler_names(dp) -> set[str]:
    return {h.callback.__name__ for h in dp.message.handlers}


def test_separate_mirror_bot(tmp_path: Path):
    from maxbridge.accounts import build_accounts
    from maxbridge.core.licensing import load_license
    from maxbridge.telegram.bridge import TelegramBridge

    def make(mirror_token: str):
        base = load_config(tmp_path / "нет.env")
        base.db_path = tmp_path / "d" / "m.db"
        base.max_mode, base.max_bot_token, base.owner_id = "botapi", "dummy", 111
        base.telegram_token = "123456:" + "A" * 35
        base.telegram_mirror_token = mirror_token
        base.__post_init__()
        accounts = build_accounts(base, AiAssistant(""), load_license(""))
        return TelegramBridge(base, accounts, AiAssistant(""), load_license(""))

    single = make("")
    assert single.mirror_bot is single.bot and single.mirror_dp is None
    assert "_on_mirror_message" in _handler_names(single.dp)

    split = make("654321:" + "B" * 35)
    assert split.mirror_bot is not split.bot and split.mirror_dp is not None
    assert "_on_mirror_message" not in _handler_names(split.dp), "личный бот зеркалом не занимается"
    assert {"_on_mirror_message", "_cmd_mirror_new", "_cmd_mirror_help"} <= _handler_names(split.mirror_dp)
    assert "_cmd_write" not in _handler_names(split.mirror_dp), "личные команды в групповом боте недоступны"


async def test_owner_message_signed_with_real_name(setup):
    router, _, sink = setup
    router.transport.my_name = lambda: "Михаил Гусев"
    m = msg("own-2", outgoing=True)
    m.sender_name = ""
    await router.handle_max_message(m)
    await asyncio.sleep(0.1)
    assert sink.mirror[0][0].sender_name == "Михаил Гусев"


async def test_inbox_copy_when_enabled(setup):
    router, storage, sink = setup
    await router.handle_max_message(msg("q1"))
    assert sink.forum == [], "по умолчанию в личный форум не дублируем"
    storage.set_mirror_inbox(TG, True)
    await router.handle_max_message(msg("q2"))
    assert [m.message_id for m in sink.forum] == ["q2"]
    # отправленное из TG — копией «как в MAX», а эхо не задваивает
    router.transport.my_name = lambda: "Михаил"
    sent_id = await router.mirror_send(MAX, "Иван (TG):\nпривет")
    await router.handle_max_message(msg(sent_id, outgoing=True, text="Иван (TG):\nпривет"))
    await asyncio.sleep(0.1)
    assert [m.text for m in sink.forum][-1] == "Иван (TG):\nпривет"
    assert len(sink.forum) == 2 and len(sink.mirror) == 2


async def test_inbox_copy_of_file_is_real_file(setup):
    router, storage, sink = setup
    storage.set_mirror_inbox(TG, True)
    await router.mirror_send_media(MAX, b"%PDF-1", filename="Лекция_1.pdf", kind="file", caption="")
    assert sink.files == [("Лекция_1.pdf", b"%PDF-1")]


async def test_owner_reply_from_inbox_goes_to_tg_group(setup):
    """Ответ владельца из темы личного MaxBridge -> в MAX и в TG-группу."""
    router, storage, sink = setup
    calls = []

    async def deliver_mirror(message, tg_chat_id, *, data=None, filename=""):  # noqa: ANN001
        calls.append((message.text, message.reply_to, tg_chat_id, data, filename))
        return 777

    sink.deliver_mirror = deliver_mirror
    router.transport.my_name = lambda: "Михаил"
    mid = await router.send_to_max(MAX, "Это не ошибка", reply_to="orig")
    assert calls == [("Это не ошибка", "orig", TG, None, "")]
    assert storage.mirror_tg_msg(MAX, mid) == 777
    # эхо (если MAX его пришлёт) не задвоит
    await router.handle_max_message(msg(mid, outgoing=True, text="Это не ошибка"))
    await asyncio.sleep(0.1)
    assert len(calls) == 1
    # файл из лички — файлом
    await router.send_media_to_max(MAX, b"img", filename="image.jpg", kind="photo", caption="см.")
    assert calls[-1][3:] == (b"img", "image.jpg")
    # обычный чат (не зеркало) — в TG-группу не дублируем
    await router.send_to_max(999, "личное")
    assert len(calls) == 2


async def test_mirror_send_is_not_echoed_back(setup):
    router, _, sink = setup
    calls = []

    async def deliver_mirror(message, tg_chat_id, *, data=None, filename=""):  # noqa: ANN001
        calls.append(message.text)
        return 1

    sink.deliver_mirror = deliver_mirror
    await router.mirror_send(MAX, "Иван (TG):\nпривет")
    assert calls == [], "пришло из TG — назад в TG не шлём"


async def test_inbox_copy_shows_real_author(setup):
    router, storage, sink = setup
    storage.set_mirror_inbox(TG, True)
    router.transport.my_name = lambda: "Михаил"
    await router.mirror_send(MAX, "Seva Tim (TG)\nНе смог создать группу", author="Seva Tim", bold=8)
    copy = sink.forum[-1]
    assert copy.sender_name == "Seva Tim (TG)" and copy.text == "Не смог создать группу"


async def test_mirror_errors_go_to_owner_not_group(tmp_path: Path):
    """Ошибки зеркала — лично владельцу; в общую группу ничего не пишем."""
    bridge, account, _ = _bridge(tmp_path)
    account.storage.add_mirror(TG, MAX, "Коллеги")
    notes = []

    async def notify(acc, text, **kw):  # noqa: ANN001
        notes.append(text)

    bridge.notify = notify
    big = _tg_message("", user_id=222, name="Иван Петров")
    big.caption = "seminar"
    big.document = SimpleNamespace(file_id="f", file_name="seminar.pdf", file_size=28_600_000)
    replies = []
    big.reply = lambda t: replies.append(t)
    await bridge._on_mirror_message(big)
    assert replies == [], "в группу коллег ошибку не пишем"
    assert len(notes) == 1 and "20 МБ" in notes[0] and "seminar.pdf" in notes[0]


def test_file_too_big_text():
    from maxbridge.telegram.mirror import file_too_big_text
    t = file_too_big_text("AI.pdf", 30_000_000)
    assert "28.6 МБ" in t and "20 МБ" in t
