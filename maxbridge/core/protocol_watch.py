"""Ежедневная сверка с web.max.ru: не сменил ли MAX протокол.

MAX уже дважды ломал мост молча: адрес WebSocket (ws-api -> api.oneme.ru)
и формат кадров (JSON -> бинарный msgpack, 19.11.2026). Раз в сутки качаем
веб-клиент MAX, достаём из его JS адрес WebSocket, версию клиента и версию
бинарного кадра и сравниваем с тем, что использует мост. Расхождение —
предупреждение владельцу в Telegram ДО того, как всё сломается (или сразу
после — тогда хотя бы понятно, что чинить).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Awaitable, Callable

import aiohttp

from ..maxproto import codec, ws

log = logging.getLogger("maxbridge.protocol_watch")

WEB_URL = "https://web.max.ru/"
CHECK_EVERY = 24 * 3600
FIRST_CHECK_DELAY = 120
_UA = ws.USER_AGENT

_SCRIPT_RE = re.compile(r"/_app/immutable/[\w./-]+?\.js")
_WS_RE = re.compile(r"`(wss://[\w.-]+/websocket)`")
_VERSION_RE = re.compile(r"`(\d{2}\.\d{1,2}\.\d{1,3})`")
_FRAME_RE = re.compile(r"setUint8\(0,(\d+)\),\w+\.setUint8\(1,\w+\.cmd\)")


@dataclass(frozen=True)
class WebClientInfo:
    ws_url: str = ""
    app_version: str = ""
    frame_version: int | None = None


def parse_bundle(js: str) -> WebClientInfo:
    """Достаёт адрес WS, версию клиента и версию кадра из JS веб-клиента."""
    ws_url, app_version, frame = "", "", None
    match = _WS_RE.search(js)
    if match:
        ws_url = match.group(1)
        # версия объявлена рядом: var ld=`wss://…`,ud=`26.11.9`
        near = _VERSION_RE.search(js, match.end(), match.end() + 200)
        if near:
            app_version = near.group(1)
    frame_match = _FRAME_RE.search(js)
    if frame_match:
        frame = int(frame_match.group(1))
    return WebClientInfo(ws_url, app_version, frame)


async def fetch_web_client(session: aiohttp.ClientSession) -> WebClientInfo:
    async with session.get(WEB_URL) as resp:
        resp.raise_for_status()
        html = await resp.text()
    found = WebClientInfo()
    for path in dict.fromkeys(_SCRIPT_RE.findall(html)):
        async with session.get("https://web.max.ru" + path) as resp:
            if resp.status != 200:
                continue
            info = parse_bundle(await resp.text())
        found = WebClientInfo(
            found.ws_url or info.ws_url,
            found.app_version or info.app_version,
            found.frame_version if found.frame_version is not None else info.frame_version,
        )
        if found.ws_url and found.app_version and found.frame_version is not None:
            break
    return found


def compare(info: WebClientInfo) -> list[str]:
    """Список расхождений между web.max.ru и мостом (пусто — всё совпадает)."""
    ours_version = os.getenv("MAX_APP_VERSION", "").strip() or ws.APP_VERSION
    problems: list[str] = []
    if not info.ws_url:
        problems.append("не нашёл адрес WebSocket в веб-клиенте — возможно, сменилась сборка")
    elif info.ws_url != ws.WS_URL:
        problems.append(f"адрес WebSocket: у MAX <code>{info.ws_url}</code>, у моста <code>{ws.WS_URL}</code>")
    if info.app_version and info.app_version != ours_version:
        problems.append(f"версия клиента: у MAX {info.app_version}, у моста {ours_version}")
    if info.frame_version is not None and info.frame_version != codec.FRAME_VERSION:
        problems.append(
            f"версия бинарного кадра: у MAX {info.frame_version}, у моста {codec.FRAME_VERSION}"
        )
    return problems


def adopt_version(info: WebClientInfo) -> str:
    """Если у MAX сменилась только версия клиента — представляемся новой.

    Адрес и формат кадра те же, значит протокол совместим, а со старой версией
    сервер со временем начинает урезать функции. Новая версия применяется со
    следующего HELLO (переподключения). Возвращает принятую версию или "".
    """
    ours = os.getenv("MAX_APP_VERSION", "").strip() or ws.APP_VERSION
    same_protocol = info.ws_url == ws.WS_URL and info.frame_version in (None, codec.FRAME_VERSION)
    if info.app_version and info.app_version != ours and same_protocol:
        os.environ["MAX_APP_VERSION"] = info.app_version
        log.info("MAX обновил веб-клиент %s -> %s: представляемся новой версией", ours, info.app_version)
        return info.app_version
    return ""


async def protocol_watcher(notify: Callable[[str], Awaitable[None]]) -> None:
    """Фоновая задача: сверка через 2 минуты после старта, дальше раз в сутки."""
    await asyncio.sleep(FIRST_CHECK_DELAY)
    last_reported: tuple[str, ...] = ()
    timeout = aiohttp.ClientTimeout(total=60)
    while True:
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": _UA}) as session:
                info = await fetch_web_client(session)
            adopt_version(info)
            problems = compare(info)
            if problems:
                log.warning("веб-клиент MAX отличается от моста: %s", "; ".join(problems))
                if tuple(problems) != last_reported:
                    await notify(
                        "⚠️ <b>MAX обновил веб-клиент</b> — мост может перестать работать.\n\n• "
                        + "\n• ".join(problems)
                    )
                    last_reported = tuple(problems)
            else:
                log.info(
                    "протокол MAX без изменений (%s, версия %s)", info.ws_url, info.app_version
                )
                last_reported = ()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - проверка не должна ронять мост
            log.warning("не смог сверить протокол с web.max.ru: %s", exc)
        await asyncio.sleep(CHECK_EVERY)
