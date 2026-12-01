"""После ошибки на входе следующая попытка — новый сокет (иначе session.invalid.state)."""
import asyncio

from maxbridge.maxproto.ws import MaxProtocolError, MaxWSClient


class FakeConn:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


def test_failed_login_drops_socket(monkeypatch, tmp_path):
    client = MaxWSClient(tmp_path / "s.json")
    conns = []
    calls = {"n": 0}

    async def fake_login():
        conn = FakeConn()
        conns.append(conn)
        client._conn = conn  # как будто connect() открыл сокет
        calls["n"] += 1
        if calls["n"] == 1:
            raise MaxProtocolError("MAX вернул ошибку на opcode 19: service.unavailable")
        client._closing = True  # вторая попытка «удалась» — выходим
        client._conn = None
        return {}

    monkeypatch.setattr(client, "login", fake_login)
    monkeypatch.setattr(MaxWSClient, "_backoff_delay", staticmethod(lambda attempt: 0))
    monkeypatch.setattr("maxbridge.maxproto.ws.random.uniform", lambda a, b: 0)
    asyncio.run(client.run_forever())
    assert calls["n"] == 2
    assert conns[0].closed, "сокет после неудачного входа должен закрываться"
