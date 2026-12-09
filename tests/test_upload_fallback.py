"""Файлы, которые MAX не принимает (415, например .html), уходят zip-архивом."""
import asyncio
import io
import zipfile

from maxbridge.maxproto import MaxProtocolError
from maxbridge.transports.userbot import UserbotTransport, _zip_one


def test_zip_one_keeps_name_and_content():
    data, name = _zip_one(b"<html>hi</html>", "06_kto_uvidit.html")
    assert name == "06_kto_uvidit.zip"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.namelist() == ["06_kto_uvidit.html"]
        assert z.read("06_kto_uvidit.html") == b"<html>hi</html>"


def _transport(blocked=(".html", ".xyz")):
    transport = UserbotTransport("не-важно.json")
    uploads, sent = [], []

    async def upload_file(chat_id, data, filename):  # noqa: ANN001
        uploads.append(filename)
        if filename.endswith(blocked):
            raise MaxProtocolError("загрузка не удалась: HTTP 415")
        return {"_type": "FILE", "fileId": 1}

    async def send_message(chat_id, text, *, reply_to=None, attaches=None, elements=None):  # noqa: ANN001
        sent.append((text, attaches))
        return {"payload": {"message": {"id": 99}}}

    transport.client.upload_file = upload_file
    transport.client.send_message = send_message
    transport.client._conn = object()
    transport.client._logged_in = True
    return transport, uploads, sent


def test_html_goes_straight_to_zip():
    transport, uploads, sent = _transport()
    mid = asyncio.run(transport.send_media(5, b"<html/>", filename="11_ДСП спектр.html", kind="file", caption="Иван (TG):"))
    assert mid == "99"
    assert uploads == ["11_ДСП спектр.zip"], "html даже не пробуем — MAX его не берёт"
    assert sent[0][0].startswith("Иван (TG):") and "11_ДСП спектр.html внутри архива" in sent[0][0]


def test_unknown_415_falls_back_to_zip():
    transport, uploads, sent = _transport()
    asyncio.run(transport.send_media(5, b"x", filename="a.xyz", kind="file"))
    assert uploads == ["a.xyz", "a.zip"]


def test_pdf_goes_as_is():
    transport, uploads, sent = _transport()
    asyncio.run(transport.send_media(5, b"%PDF", filename="Лекция.pdf", kind="file"))
    assert uploads == ["Лекция.pdf"] and sent[0][0] == ""
