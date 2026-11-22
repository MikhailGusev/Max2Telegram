"""Звонки, контакты и геопозиция из MAX — читаемым текстом, а не «📎 call»."""
from maxbridge.transports.userbot import _parse_attaches


def one(item, outgoing=False):
    [att] = _parse_attaches([item], outgoing=outgoing)
    return att


def test_incoming_call_with_duration():
    att = one({"_type": "CALL", "callType": "AUDIO", "hangupType": "HUNGUP", "duration": 192000, "conversationId": "x"})
    assert att.kind == "call" and att.name == "📞 Входящий звонок · 3:12"


def test_missed_and_outgoing_calls():
    assert one({"_type": "CALL", "hangupType": "MISSED", "duration": 0}).name == "📞 Пропущенный звонок"
    assert one({"_type": "CALL", "hangupType": "REJECTED", "duration": 0}).name == "📞 Пропущенный звонок"
    out = one({"_type": "CALL", "callType": "VIDEO", "hangupType": "MISSED", "duration": 0}, outgoing=True)
    assert out.name == "📞 Исходящий видеозвонок · без ответа"
    assert one({"_type": "CALL", "hangupType": "CANCELED"}, outgoing=True).name == "📞 Отменённый звонок"


def test_group_call_link():
    att = one({"_type": "CALL", "hangupType": "HUNGUP", "duration": 5000, "joinLink": "https://max.ru/call/abc"})
    assert att.url == "https://max.ru/call/abc"


def test_contact_fields_and_vcf():
    assert one({"_type": "CONTACT", "name": "Бирюкова", "phone": "79161234567"}).name == "👤 Бирюкова, +79161234567"
    vcf = "BEGIN:VCARD\nVERSION:3.0\nFN:Анна Бирюкова\nTEL;TYPE=CELL:+7 916 123-45-67\nEND:VCARD"
    assert one({"_type": "CONTACT", "vcfBody": vcf}).name == "👤 Анна Бирюкова, +7 916 123-45-67"
    assert one({"_type": "CONTACT", "firstName": "Виктор"}).name == "👤 Виктор"


def test_location():
    att = one({"_type": "LOCATION", "latitude": 55.75, "longitude": 37.61})
    assert att.kind == "location" and att.name == "📍 Геопозиция"
    assert "pt=37.61,55.75" in att.url
