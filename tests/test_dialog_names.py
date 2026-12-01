"""Темы «MAX 123…» получают имя собеседника: id диалога = мой_id XOR id собеседника."""
import asyncio

from maxbridge.maxproto.opcodes import Op
from maxbridge.transports.userbot import UserbotTransport

ME = 33624636
PEER = 145088998
DIALOG = ME ^ PEER  # 178582490 — реальная пара из логов


def make(names_for=None):
    transport = UserbotTransport("не-важно.json")
    transport.client.me_id = ME
    asked = []

    async def fake_invoke(opcode, payload):  # noqa: ANN001
        asked.append((int(opcode), payload))
        if int(opcode) == int(Op.RESOLVE_USERS) and names_for in payload.get("contactIds", []):
            return {"payload": {"contacts": [{"id": names_for, "names": [{"name": "Никита"}]}]}}
        return {"payload": {}}

    transport.client.invoke = fake_invoke  # type: ignore[assignment]
    return transport, asked


def test_dialog_id_is_xor():
    assert DIALOG == 178582490
    transport, _ = make()
    assert transport._peer_from_dialog_id(DIALOG) == PEER


def test_resolve_title_asks_max_for_peer():
    transport, asked = make(names_for=PEER)
    assert asyncio.run(transport.resolve_title(DIALOG, "dialog")) == "Никита"
    assert asked and asked[0][1] == {"contactIds": [PEER]}


def test_group_is_not_guessed():
    transport, asked = make(names_for=PEER)
    assert asyncio.run(transport.resolve_title(DIALOG, "chat")) == ""
    assert asked == [], "для групп XOR не применяем — иначе назовём группу чужим именем"


def test_unknown_name_retried_on_explicit_request():
    transport, _ = make(names_for=None)
    assert asyncio.run(transport.resolve_title(DIALOG, "dialog")) == ""
    transport2, asked = make(names_for=PEER)
    transport2._unresolvable.add(PEER)
    assert asyncio.run(transport2.resolve_title(DIALOG, "dialog")) == "Никита"
