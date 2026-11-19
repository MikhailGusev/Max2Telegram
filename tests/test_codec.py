"""Бинарные кадры MAX (api.oneme.ru, с ноября 2026)."""
import msgpack
import pytest

from maxbridge.maxproto.codec import (
    CodecError,
    decode_packet,
    encode_packet,
    lz4_block_decompress,
)


def test_roundtrip_and_header():
    frame = encode_packet(0, 7, 6, {"deviceId": "x", "n": [1, 2]})
    assert frame[0] == 10 and frame[1] == 0
    assert frame[2:4] == b"\x00\x07" and frame[4:6] == b"\x00\x06" and frame[6] == 0
    assert int.from_bytes(frame[7:10], "big") == len(frame) - 10
    packet = decode_packet(frame)
    assert packet["seq"] == 7 and packet["opcode"] == 6
    assert packet["payload"] == {"deviceId": "x", "n": [1, 2]}


def test_empty_payload():
    assert decode_packet(encode_packet(1, 3, 1, None))["payload"] is None


def test_bigint_extension():
    big = 2**60 + 5
    body = msgpack.packb({"id": msgpack.ExtType(1, msgpack.packb(big))})
    frame = bytes([10, 0, 0, 1, 0, 128, 0]) + len(body).to_bytes(3, "big") + body
    assert decode_packet(frame)["payload"] == {"id": big}


def test_lz4_with_overlapping_match():
    # литералы "abc" + совпадение со смещением 3 длиной 9 -> "abc" * 4
    block = bytes([0x35]) + b"abc" + bytes([3, 0])
    assert lz4_block_decompress(block, 64) == b"abc" * 4


def test_compressed_frame():
    raw = msgpack.packb({"t": "aaaaaaaaaaaaaaaaaaaa"})
    # литералы = весь raw одной последовательностью (валидный LZ4-блок)
    block = bytes([min(len(raw), 15) << 4]) + (bytes([len(raw) - 15]) if len(raw) >= 15 else b"") + raw
    frame = bytes([10, 1, 0, 2, 0, 6, 2]) + len(block).to_bytes(3, "big") + block
    assert decode_packet(frame)["payload"] == {"t": "a" * 20}


def test_truncated_frame():
    with pytest.raises(CodecError):
        decode_packet(b"\x0a\x00")
