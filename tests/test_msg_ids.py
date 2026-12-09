"""В бинарном протоколе MAX id сообщений — числа, иначе proto.payload."""
import asyncio

from maxbridge.maxproto.ws import MaxWSClient, msg_id


def test_msg_id():
    assert msg_id("117739445068446728") == 117739445068446728
    assert msg_id(42) == 42
    assert msg_id("local-x") == "local-x"


def test_payloads_use_int_ids(tmp_path):
    client = MaxWSClient(tmp_path / "s.json")
    sent = []

    async def fake_invoke(opcode, payload):  # noqa: ANN001
        sent.append((int(opcode), payload))
        return {"payload": {}}

    client.invoke = fake_invoke  # type: ignore[assignment]

    async def run():
        await client.send_message(-82076311764284, "привет", reply_to="117739445068446728")
        await client.mark_read(-1, "117739445068446728")
        await client.react(-1, "5")
        await client.delete_message(-1, "6")

    asyncio.run(run())
    send, mark, react, delete = (p for _, p in sent)
    assert send["message"]["link"]["messageId"] == 117739445068446728
    assert mark["messageId"] == 117739445068446728 and isinstance(mark["mark"], int)
    assert react["messageId"] == 5 and delete["messageIds"] == [6]


def test_bold_author_element(tmp_path):
    from maxbridge.transports.userbot import UserbotTransport

    transport = UserbotTransport(tmp_path / "s.json")
    sent = []

    async def send_message(chat_id, text, *, reply_to=None, attaches=None, elements=None):  # noqa: ANN001
        sent.append(elements)
        return {"payload": {"message": {"id": 1}}}

    transport.client.send_message = send_message
    transport.client._conn = object()
    transport.client._logged_in = True
    asyncio.run(transport.send(5, "Seva Tim (TG)\nтекст", bold=8))
    asyncio.run(transport.send(5, "просто"))
    assert sent == [[{"type": "STRONG", "from": 0, "length": 8}], None]


def test_bold_rejected_falls_back_to_plain(tmp_path):
    from maxbridge.maxproto import MaxProtocolError
    from maxbridge.transports.userbot import UserbotTransport

    transport = UserbotTransport(tmp_path / "s.json")
    sent = []

    async def send_message(chat_id, text, *, reply_to=None, attaches=None, elements=None):  # noqa: ANN001
        sent.append(elements)
        if elements:
            raise MaxProtocolError("MAX вернул ошибку на opcode 64: proto.payload")
        return {"payload": {"message": {"id": 7}}}

    transport.client.send_message = send_message
    transport.client._conn = object()
    transport.client._logged_in = True
    assert asyncio.run(transport.send(5, "Seva (TG)\nтекст", bold=4)) == "7"
    assert sent == [[{"type": "STRONG", "from": 0, "length": 4}], None]
