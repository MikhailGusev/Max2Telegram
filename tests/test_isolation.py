"""Разные люди на одном сервере: чужим аккаунтом управлять нельзя, чужой сбой не роняет."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from maxbridge.app import Application
from maxbridge.clients import STATUS_ACTIVE, STATUS_DISABLED, client_name
from maxbridge.config import load_config
from maxbridge.maxproto import MaxAuthError

OWNER, CLIENT = 111, 2002
FORUM, MIRROR, FREE = -100500, -100777, -100999


@pytest.fixture()
def app(tmp_path: Path, monkeypatch) -> Application:
    monkeypatch.setenv("ASSISTANT_TAGS", "#Помощник")
    config = load_config(tmp_path / "нет.env")
    config.telegram_token = "123456:" + "A" * 35
    config.telegram_mirror_token = ""
    config.owner_id, config.max_mode = OWNER, "userbot"
    config.db_path = tmp_path / "data" / "maxbridge.db"
    config.session_file = str(tmp_path / "data" / "s.json")
    app = Application(config)
    app.clients.start_onboarding(CLIENT, "s.json")
    app.clients.set_status(CLIENT, STATUS_ACTIVE)
    app.spin_up_client(CLIENT)
    own = app.accounts.accounts[0]
    app.accounts.rebind(own, FORUM)
    own.storage.upsert_chat(42, "Чат", "dialog")
    own.storage.bind_topic(42, 7)
    own.storage.add_mirror(MIRROR, 555, "Курс")
    return app


def tg(text: str, user: int, chat: int, thread: int | None = None):
    said: list[str] = []

    async def say(value="", **_):  # noqa: ANN001
        said.append(value)

    return SimpleNamespace(
        chat=SimpleNamespace(id=chat, type="supergroup", title="Г"),
        from_user=SimpleNamespace(id=user, full_name="Клиент", username=None),
        sender_chat=None, text=text, caption=None, photo=None, document=None, video=None,
        voice=None, audio=None, reply_to_message=None, message_id=5, message_thread_id=thread,
        answer=say, reply=say, react=say, said=said,
    )


def capture(own, name: str) -> list:
    sent: list = []

    async def fake(chat_id, text, **kw):  # noqa: ANN001, ANN003
        sent.append((text, kw.get("author", "")))
        return "1"

    setattr(own.router, name, fake)
    return sent


async def test_client_cannot_bind_foreign_account(app) -> None:
    own, client = app.accounts.accounts
    message = tg("/bind default", CLIENT, FREE)
    await app.telegram._cmd_bind(message)
    assert own.forum_chat_id == FORUM and "нет" in message.said[0]
    # и забрать себе уже привязанную группу владельца тоже нельзя
    await app.telegram._cmd_bind(tg("/bind", CLIENT, FORUM))
    assert app.accounts.by_forum(FORUM) is own and client.forum_chat_id == 0
    # а свой аккаунт к своей группе — можно
    await app.telegram._cmd_bind(tg("/bind", CLIENT, FREE))
    assert app.accounts.by_forum(FREE) is client


async def test_client_cannot_write_from_owner_forum(app) -> None:
    sent = capture(app.accounts.accounts[0], "send_to_max")
    await app.telegram._on_topic_reply(tg("чужое", CLIENT, FORUM, 7))
    assert sent == []
    await app.telegram._on_topic_reply(tg("моё", OWNER, FORUM, 7))
    assert sent == [("моё", "")]


async def test_client_cannot_manage_owner_mirror(app) -> None:
    own = app.accounts.accounts[0]
    for handler in ("_cmd_unmirror", "_cmd_mirror_link", "_cmd_mirror_inbox", "_cmd_mirror"):
        message = tg("/x 999", CLIENT, MIRROR)
        await getattr(app.telegram, handler)(message)
        assert message.said == [], handler
    assert own.storage.mirror_by_tg(MIRROR)["max_chat_id"] == 555
    await app.telegram._cmd_unmirror(tg("/unmirror", OWNER, MIRROR))
    assert own.storage.mirror_by_tg(MIRROR) is None


async def test_client_is_signed_in_owner_mirror(app) -> None:
    sent = capture(app.accounts.accounts[0], "mirror_send")
    await app.telegram._on_mirror_message(tg("привет", CLIENT, MIRROR))
    await app.telegram._on_mirror_message(tg("привет", OWNER, MIRROR))
    assert sent == [("Клиент (TG)\nпривет", "Клиент"), ("привет", "")]


def test_owner_channels_not_shared_with_client(app) -> None:
    own, client = app.accounts.accounts
    assert own.router.assistant is not None and client.router.assistant is None
    assert own.escalator is not None and client.escalator is None


@pytest.mark.parametrize(
    ("error", "status"), [(MaxAuthError("сеанс завершён"), STATUS_DISABLED), (RuntimeError("сбой"), STATUS_ACTIVE)]
)
async def test_client_failure_stops_only_client(app, error, status) -> None:
    own, client = app.accounts.accounts
    notes: list = []

    async def notify(account, text, **_):  # noqa: ANN001
        notes.append((account.owner_id, text))

    async def boom() -> None:
        raise error

    app.telegram.notify = notify
    main = asyncio.create_task(asyncio.sleep(30))
    bad, other = asyncio.create_task(boom()), asyncio.create_task(asyncio.sleep(30))
    app._client_tasks = {bad: client, other: client}
    app._tasks = {main, bad, other}
    supervisor = asyncio.create_task(app._supervise())
    await asyncio.sleep(0.1)
    try:
        assert not supervisor.done() and not main.done(), "мост владельца работает дальше"
        assert other.cancelled() and app._client_tasks == {}
        assert app.accounts.accounts == [own] and not app.accounts.is_owner(CLIENT)
        assert [n[0] for n in notes] == [CLIENT]
        assert app.clients.get(CLIENT).status == status
        # человек может подключиться снова
        assert app.spin_up_client(CLIENT).name == client_name(CLIENT)
    finally:
        supervisor.cancel()
        main.cancel()


async def test_owner_failure_still_restarts_service(app) -> None:
    async def boom() -> None:
        raise MaxAuthError("нет сессии")

    app._tasks = {asyncio.create_task(boom())}
    with pytest.raises(MaxAuthError):
        await app._supervise()


async def test_client_tasks_are_tracked(app) -> None:
    own, client = app.accounts.accounts
    tasks = app._account_tasks(own) + app._account_tasks(client)
    try:
        assert set(app._client_tasks.values()) == {client}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_client_buttons_do_not_work_in_owner_forum(app) -> None:
    own = app.accounts.accounts[0]
    message = tg("", OWNER, FORUM)
    alerts: list = []

    async def answer(text="", **_):  # noqa: ANN001
        alerts.append(text)

    def press(user: int):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=user), message=message, data="mute:42", answer=answer
        )

    await app.telegram._on_callback(press(CLIENT))
    assert not own.storage.get_chat(42)["muted"]
    await app.telegram._on_callback(press(OWNER))
    assert own.storage.get_chat(42)["muted"]
