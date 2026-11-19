"""Бинарный формат пакетов MAX (с ноября 2026, wss://api.oneme.ru/websocket).

Веб-клиент перешёл с JSON на бинарные кадры. Формат снят с web.max.ru 26.11.9:

    байт 0      версия протокола кадра (10)
    байт 1      cmd: 0 — запрос/событие, 1 — ответ, 3 — ошибка
    байты 2-3   seq, int16 big-endian (поэтому seq <= 32767)
    байты 4-5   opcode, int16 big-endian
    байт 6      0 — тело не сжато; N>0 — сжато LZ4 block, распакованное <= длина*N
    байты 7-9   длина тела, uint24 big-endian
    далее       тело: msgpack

Большие целые (BigInt в JS) приходят msgpack-расширением типа 1: внутри него
обычное msgpack-число. Отправляем без сжатия — клиент MAX тоже шлёт так, если
сжатие не дало выигрыша.
"""

from __future__ import annotations

import struct
from typing import Any

import msgpack

FRAME_VERSION = 10
HEADER_SIZE = 10
_HEADER = struct.Struct(">BBhhB")  # версия, cmd, seq, opcode, сжатие (+3 байта длины)
EXT_BIGINT = 1
MAX_BODY = 0xFFFFFF


class CodecError(ValueError):
    """Не смогли собрать или разобрать кадр MAX."""


def _ext_hook(code: int, data: bytes) -> Any:
    if code == EXT_BIGINT:
        value = msgpack.unpackb(data)
        if isinstance(value, int):
            return value
        raise CodecError(f"BigInt-расширение MAX с неожиданным значением: {value!r}")
    return msgpack.ExtType(code, data)


def encode_packet(cmd: int, seq: int, opcode: int, payload: Any) -> bytes:
    body = b"" if payload is None else msgpack.packb(payload, use_bin_type=True)
    if len(body) > MAX_BODY:
        raise CodecError(f"тело пакета слишком большое: {len(body)} байт")
    header = _HEADER.pack(FRAME_VERSION, cmd, seq, opcode, 0) + len(body).to_bytes(3, "big")
    return header + body


def decode_packet(raw: bytes) -> dict[str, Any]:
    if len(raw) < HEADER_SIZE:
        raise CodecError(f"кадр короче заголовка: {len(raw)} байт")
    version, cmd, seq, opcode, factor = _HEADER.unpack_from(raw)
    length = int.from_bytes(raw[7:10], "big")
    packet: dict[str, Any] = {"ver": version, "cmd": cmd, "seq": seq, "opcode": opcode, "payload": None}
    if length <= 0:
        return packet
    body = raw[HEADER_SIZE : HEADER_SIZE + length]
    if len(body) != length:
        raise CodecError(f"длина тела {len(body)} != заявленной {length}")
    if factor > 0:
        body = lz4_block_decompress(body, length * factor)
    packet["payload"] = msgpack.unpackb(
        body, ext_hook=_ext_hook, strict_map_key=False, raw=False
    )
    return packet


def lz4_block_decompress(src: bytes, max_size: int) -> bytes:
    """Распаковка LZ4 block (без фрейма) — как gC() в веб-клиенте MAX."""
    out = bytearray()
    i, n = 0, len(src)
    try:
        while i < n:
            token = src[i]
            i += 1
            literal = token >> 4
            if literal == 15:
                while True:
                    b = src[i]
                    i += 1
                    literal += b
                    if b != 255:
                        break
            out += src[i : i + literal]
            i += literal
            if i >= n:  # последняя последовательность — только литералы
                break
            offset = src[i] | (src[i + 1] << 8)
            i += 2
            if offset == 0 or offset > len(out):
                raise CodecError("LZ4: неверное смещение")
            match = (token & 15) + 4
            if (token & 15) == 15:
                while True:
                    b = src[i]
                    i += 1
                    match += b
                    if b != 255:
                        break
            start = len(out) - offset
            if offset >= match:
                out += out[start : start + match]
            else:  # перекрывающееся копирование
                for k in range(match):
                    out.append(out[start + k])
            if len(out) > max_size:
                raise CodecError("LZ4: распакованное больше заявленного")
    except IndexError as exc:
        raise CodecError("LZ4: обрезанные данные") from exc
    return bytes(out)
