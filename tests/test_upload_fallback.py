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


def test_send_media_falls_back_to_zip():
    transport = UserbotTransport("не-важно.json")
    uploads, sent = [], []

    async def upload_file(chat_id, data, filename):  # noqa: ANN001
        uploads.append(filename)
        if filename.endswith(".html"):
            raise MaxProtocolError("загрузка не удалась: HTTP 415")
        return {"_type": "FILE", "fileId": 1}

    async def send_message(chat_id, text, *, reply_to=None, attaches=None):  # noqa: ANN001
        sent.append((text, attaches))
        return {"payload": {"message": {"id": 99}}}

    transport.client.upload_file = upload_file
    transport.client.send_message = send_message
    transport.client._conn = object()
    transport.client._logged_in = True
    mid = asyncio.run(transport.send_media(5, b"<html/>", filename="a.html", kind="file", caption="Иван (TG):"))
    assert mid == "99"
    assert uploads == ["a.html", "a.zip"]
    assert "a.html внутри архива" in sent[0][0] and sent[0][0].startswith("Иван (TG):")
