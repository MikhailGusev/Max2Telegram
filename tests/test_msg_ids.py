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
