from maxbridge.core import protocol_watch as pw
from maxbridge.maxproto import codec, ws

JS = (
    'var ld=`' + ws.WS_URL + '`,ud=`26.11.9`,dd=`22367`;'
    'return i.setUint8(0,10),i.setUint8(1,e.cmd),i.setInt16(2,e.seq)'
)


def test_parse_bundle():
    info = pw.parse_bundle(JS)
    assert info.ws_url == ws.WS_URL
    assert info.app_version == "26.11.9"
    assert info.frame_version == 10


def test_compare_same(monkeypatch):
    monkeypatch.setenv("MAX_APP_VERSION", "26.11.9")
    assert pw.compare(pw.WebClientInfo(ws.WS_URL, "26.11.9", codec.FRAME_VERSION)) == []


def test_compare_changed(monkeypatch):
    monkeypatch.setenv("MAX_APP_VERSION", "26.11.9")
    problems = pw.compare(pw.WebClientInfo("wss://new.oneme.ru/websocket", "26.12.1", 11))
    assert len(problems) == 3


def test_compare_missing_url():
    assert pw.compare(pw.WebClientInfo()) != []


def test_adopt_version_only_when_protocol_same(monkeypatch):
    monkeypatch.setenv("MAX_APP_VERSION", "26.11.9")
    assert pw.adopt_version(pw.WebClientInfo(ws.WS_URL, "26.11.12", codec.FRAME_VERSION)) == "26.11.12"
    assert pw.compare(pw.WebClientInfo(ws.WS_URL, "26.11.12", codec.FRAME_VERSION)) == []
    # сменился адрес — версию сами не трогаем, зовём человека
    monkeypatch.setenv("MAX_APP_VERSION", "26.11.9")
    assert pw.adopt_version(pw.WebClientInfo("wss://new/websocket", "26.12.1", codec.FRAME_VERSION)) == ""
