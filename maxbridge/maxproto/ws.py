"""Асинхронный клиент внутреннего WebSocket-API MAX (кодовое имя OneMe).

Что умеет:
  * логин по номеру телефона + SMS-код, сохранение сессии (device_id + токен);
  * вход по сохранённому токену и синхронизация списка чатов;
  * приём ВСЕХ входящих сообщений (личные, группы, каналы) — событие opcode 128;
  * отправку/редактирование сообщений от имени владельца аккаунта;
  * keepalive и автопереподключение с экспоненциальной паузой.

ВНИМАНИЕ: это неофициальный API. Он может измениться в любой момент, а его
использование может нарушать условия сервиса MAX. См. docs/LEGAL.md.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import random
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

import websockets
from websockets.asyncio.client import ClientConnection

from .codec import CodecError, decode_packet, encode_packet
from .opcodes import Op

log = logging.getLogger("maxbridge.maxproto")

#: с ноября 2026 веб-клиент ходит сюда и говорит бинарными кадрами (codec.py);
#: старый ws-api.oneme.ru с JSON перестал отвечать 19.11.2026
WS_URL = "wss://api.oneme.ru/websocket"
WEB_ORIGIN = "https://web.max.ru"
#: seq запроса циклится в 1..SEQ_LIMIT-1 (сервер не принимает seq > 32767)
SEQ_LIMIT = 30000
#: версия веб-клиента в HELLO. С устаревшей (26.2.2) сервер урезал голосовые до
#: UNSUPPORTED без ссылки; 26.10.1 — как у живого web.max.ru. В .env можно
#: переопределить (MAX_APP_VERSION) без правки кода. 26.11.9 — web.max.ru на 19.11.2026.
APP_VERSION = "26.11.9"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36"
)

def msg_id(value: Any) -> Any:
    """id сообщения для MAX: число (int64), если похоже на число.

    В JSON-протоколе сервер принимал строку, в бинарном (msgpack, с 19.11.2026)
    схема строгая — строка даёт proto.payload, а на пометке прочитанным MAX
    ещё и рвёт соединение.
    """
    text = str(value).strip()
    return int(text) if text.lstrip("-").isdigit() else value


PacketHandler = Callable[[dict[str, Any]], Awaitable[None]]


class MaxProtocolError(RuntimeError):
    """Сервер вернул ошибку в payload или соединение недоступно."""


class MaxAuthError(MaxProtocolError):
    """Не удалось авторизоваться (неверный код, протухший токен)."""


class MaxWSClient:
    def __init__(
        self,
        session_path: str | Path,
        *,
        request_timeout: float = 30.0,
        keepalive_interval: float = 30.0,
    ) -> None:
        self.session_path = Path(session_path)
        self.request_timeout = request_timeout
        self.keepalive_interval = keepalive_interval

        self._conn: ClientConnection | None = None
        self._seq = self._new_seq()
        self._client_session_id = int(time.time() * 1000)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: list[PacketHandler] = []
        self._recv_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        # обработка серверных событий вынесена из цикла приёма в отдельный
        # воркер: иначе хендлер, который сам шлёт запрос к MAX (скачать файл,
        # получить участников), блокирует чтение ответа на этот же запрос —
        # дедлок до таймаута. Очередь держит порядок сообщений.
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        #: ожидание подтверждения загрузки файла/видео (событие opcode 136)
        self._upload_waiters: dict[str, asyncio.Future[None]] = {}
        #: ожидание расшифровки голосового (пуш opcode 293): (id-шники, future)
        self._transcribe_waiters: list[tuple[set[str], asyncio.Future[str]]] = []
        self._http: Any = None  # aiohttp.ClientSession, создаётся лениво

        self._device_id: str = ""
        self._token: str = ""
        self._logged_in = False
        self._closing = False
        self.profile: dict[str, Any] = {}
        self.me_id: int = 0

    # ------------------------------------------------------------- сессия
    @property
    def has_session(self) -> bool:
        return self.session_path.exists()

    @property
    def connected(self) -> bool:
        """Есть живое соединение и мы залогинены — можно слать запросы."""
        return self._conn is not None and self._logged_in

    def _load_session(self) -> bool:
        if not self.session_path.exists():
            return False
        try:
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("не смог прочитать сессию %s: %s", self.session_path, exc)
            return False
        self._device_id = data.get("device_id", "")
        self._token = data.get("token", "")
        return bool(self._device_id and self._token)

    def _save_session(self) -> None:
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.session_path.write_text(
            json.dumps({"device_id": self._device_id, "token": self._token}, ensure_ascii=False),
            encoding="utf-8",
        )
        try:  # на POSIX прячем токен от посторонних; на Windows просто игнор
            self.session_path.chmod(0o600)
        except OSError:
            pass
        log.info("сессия MAX сохранена: %s", self.session_path)

    # --------------------------------------------------------- соединение
    def on_packet(self, handler: PacketHandler) -> None:
        """Регистрирует обработчик серверных событий (opcode 128 и прочие)."""
        self._handlers.append(handler)

    @staticmethod
    def _new_seq() -> Iterator[int]:
        """Счётчик seq запросов: 1..SEQ_LIMIT-1 по кругу.

        MAX принимает seq только в пределах знакового int16 (<= 32767). Раньше
        счётчик рос бесконечно: keepalive раз в 30 с набирал 32767 за ~11 суток,
        после чего сервер закрывал соединение сразу после HELLO — на каждой
        попытке, пока процесс не перезапустят (так бот лёг 2.11.2026).
        """
        return itertools.cycle(range(1, SEQ_LIMIT))

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self._seq = self._new_seq()  # новое соединение — счёт с единицы
        self._client_session_id = int(time.time() * 1000)
        self._logged_in = False
        log.info("подключаюсь к %s", WS_URL)
        self._conn = await websockets.connect(
            WS_URL,
            origin=websockets.Origin(WEB_ORIGIN),
            user_agent_header=USER_AGENT,
            open_timeout=20,
            ping_interval=None,  # у протокола свой keepalive (opcode 1)
        )
        self._recv_task = asyncio.create_task(self._recv_loop(), name="max-recv")
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._event_worker(), name="max-worker")

    async def close(self) -> None:
        self._closing = True
        for task in (self._keepalive_task, self._recv_task, self._worker_task):
            if task and not task.done():
                task.cancel()
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
        if self._http is not None and not self._http.closed:
            await self._http.close()
            self._http = None

    async def _drop_connection(self) -> None:
        """Закрывает текущий сокет, чтобы следующая попытка начала с чистого листа.

        Без этого после ошибки на LOGIN (например, service.unavailable) сокет
        оставался открытым, следующая попытка слала второй HELLO в уже
        «поздоровавшуюся» сессию, и MAX бесконечно отвечал session.invalid.state
        (бот лежал 1.12.2026 больше 4 часов).
        """
        conn = self._conn
        for task in (self._keepalive_task, self._recv_task):
            if task and not task.done():
                task.cancel()
        self._keepalive_task = self._recv_task = None
        self._conn = None
        self._logged_in = False
        if conn is not None:
            try:
                await asyncio.wait_for(conn.close(), timeout=5)
            except Exception:  # noqa: BLE001 - сокет и так мёртв, нам не важно
                pass

    async def invoke(self, opcode: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Отправляет запрос и ждёт ответ с тем же seq."""
        if self._conn is None:
            raise MaxProtocolError("нет соединения с MAX: сначала connect()")

        seq = next(self._seq)
        frame = encode_packet(0, seq, int(opcode), payload)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[seq] = future

        try:
            await self._conn.send(frame)
            response = await asyncio.wait_for(future, timeout=self.request_timeout)
        except asyncio.TimeoutError as exc:
            raise MaxProtocolError(f"таймаут ответа на opcode {opcode}") from exc
        finally:
            self._pending.pop(seq, None)

        body = response.get("payload") or {}
        if isinstance(body, dict) and body.get("error"):
            raise MaxProtocolError(f"MAX вернул ошибку на opcode {opcode}: {body['error']}")
        return response

    async def _recv_loop(self) -> None:
        assert self._conn is not None
        try:
            async for raw in self._conn:
                try:
                    if isinstance(raw, (bytes, bytearray, memoryview)):
                        packet = decode_packet(bytes(raw))
                    else:  # старый текстовый протокол — на всякий случай
                        packet = json.loads(raw)
                except (CodecError, json.JSONDecodeError, ValueError) as exc:
                    log.warning("не смог разобрать пакет от MAX: %s", exc)
                    continue
                await self._dispatch(packet)
        except asyncio.CancelledError:
            raise
        except websockets.exceptions.ConnectionClosed:
            log.warning("соединение с MAX закрыто")
        finally:
            self._conn = None
            self._logged_in = False
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(MaxProtocolError("соединение закрыто"))
            self._pending.clear()

    async def _dispatch(self, packet: dict[str, Any]) -> None:
        seq = packet.get("seq")
        # ответ на наш запрос приходит с cmd=1; пакеты, которые сервер шлёт
        # сам, идут с cmd=0 и своей нумерацией seq — её совпадение с номером
        # нашего запроса не должно выдавать чужой пакет за ответ
        is_reply = packet.get("cmd", 1) != 0
        future = self._pending.get(seq) if isinstance(seq, int) and is_reply else None
        if future is not None and not future.done():
            future.set_result(packet)
            return

        # готовая расшифровка голосового — отдаём ожидающему transcribe()
        if packet.get("opcode") == Op.EVT_TRANSCRIPTION:
            self._on_transcription(packet.get("payload"))
            return

        # подтверждение того, что залитый файл обработан на стороне MAX
        if packet.get("opcode") == Op.EVT_UPLOAD_PROGRESS:
            payload = packet.get("payload") or {}
            for key in ("fileId", "videoId"):
                if key in payload:
                    waiter = self._upload_waiters.pop(str(payload[key]), None)
                    if waiter is not None and not waiter.done():
                        waiter.set_result(None)
            return

        # событие для хендлеров — в очередь, чтобы не блокировать цикл приёма
        # (хендлер может сам ждать ответ MAX, который читает этот же цикл)
        self._events.put_nowait(packet)

    async def _event_worker(self) -> None:
        """Последовательно обрабатывает серверные события хендлерами.

        Отдельно от цикла приёма: пока хендлер ждёт ответ MAX (скачивание файла,
        участники), цикл приёма свободен и может этот ответ прочитать.
        """
        while True:
            packet = await self._events.get()
            for handler in self._handlers:
                try:
                    await handler(packet)
                except Exception:  # noqa: BLE001 - обработчик не должен ронять цикл
                    log.exception("ошибка в обработчике пакета MAX")

    # ------------------------------------------------------------- keepalive
    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(self.keepalive_interval)
            try:
                await self.invoke(Op.PING, {"interactive": False})
            except asyncio.CancelledError:
                raise
            except MaxProtocolError as exc:
                log.warning("keepalive не прошёл: %s", exc)
                return

    def _start_keepalive(self) -> None:
        if self._keepalive_task and not self._keepalive_task.done():
            return
        self._keepalive_task = asyncio.create_task(self._keepalive_loop(), name="max-keepalive")

    # ----------------------------------------------------------- авторизация
    async def _hello(self, device_id: str | None = None) -> dict[str, Any]:
        self._device_id = device_id or self._device_id or str(uuid.uuid4())
        # версию можно переопределить в .env (MAX_APP_VERSION): со старой версией
        # сервер урезает голосовые до UNSUPPORTED без ссылки. Читаем при каждом
        # HELLO, а не при импорте — .env загружается позже импорта модуля.
        app_version = os.getenv("MAX_APP_VERSION", "").strip() or APP_VERSION
        log.info("MAX: представляемся веб-клиентом версии %s", app_version)
        return await self.invoke(
            Op.HELLO,
            {
                "userAgent": {
                    "deviceType": "WEB",
                    "pushDeviceType": "WEBPUSH",
                    "locale": "ru",
                    "deviceLocale": "ru",
                    "osVersion": "Linux",
                    "deviceName": "MaxBridge",
                    "headerUserAgent": USER_AGENT,
                    "isPwa": False,
                    "appVersion": app_version,
                    "screen": "1080x1920 1.0x",
                    "timezone": "Europe/Moscow",
                },
                "deviceId": self._device_id,
                "clientSessionId": self._client_session_id,
            },
        )

    async def request_code(self, phone: str) -> str:
        """Запрашивает SMS-код. Возвращает временный токен для check_code()."""
        await self._hello()
        response = await self.invoke(
            Op.START_AUTH, {"phone": phone, "type": "START_AUTH", "language": "ru"}
        )
        token = (response.get("payload") or {}).get("token")
        if not token:
            raise MaxAuthError("MAX не выдал токен подтверждения — проверь номер телефона")
        return str(token)

    async def check_code(self, sms_token: str, code: str) -> dict[str, Any]:
        """Подтверждает SMS-код и сохраняет постоянную сессию на диск."""
        response = await self.invoke(
            Op.CHECK_CODE,
            {"token": sms_token, "verifyCode": str(code).strip(), "authTokenType": "CHECK_CODE"},
        )
        payload = response.get("payload") or {}
        try:
            self._token = payload["tokenAttrs"]["LOGIN"]["token"]
        except (KeyError, TypeError) as exc:
            raise MaxAuthError("в ответе MAX нет LOGIN-токена — код неверный или истёк") from exc

        self._remember_profile(payload)
        self._logged_in = True
        self._save_session()
        self._start_keepalive()
        return payload

    # -------------------------------------------------------------- QR-вход
    async def request_qr(self) -> dict[str, Any]:
        """Запрашивает QR для входа в MAX (обходит SMS и капчу).

        Возвращает payload с полями `qrLink` (строка, которую надо превратить в
        QR-картинку), `trackId` (идентификатор попытки для опроса и финала),
        `pollingInterval` (мс между опросами) и `expiresAt` (когда QR протухнет).
        Требует свежее `_hello()` с deviceType=WEB — его и делаем здесь.
        """
        await self._hello()
        response = await self.invoke(Op.GET_QR, {})
        payload = response.get("payload") or {}
        if not payload.get("trackId") or not payload.get("qrLink"):
            raise MaxAuthError("MAX не выдал QR — попробуй ещё раз позже")
        return payload

    async def qr_status(self, track_id: str) -> dict[str, Any]:
        """Один опрос статуса QR. Возвращает {loginAvailable, expiresAt, ...}."""
        response = await self.invoke(Op.GET_QR_STATUS, {"trackId": str(track_id)})
        payload = response.get("payload") or {}
        return payload.get("status") or payload

    async def poll_qr(
        self,
        track_id: str,
        *,
        interval: float = 1.0,
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        """Ждёт, пока владелец отсканирует QR в приложении MAX.

        Опрашивает `qr_status` каждые `interval` секунд, пока не увидит
        `loginAvailable == true`. Бросает MaxAuthError по истечении `timeout`
        (QR протух — нужно запросить новый).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            status = await self.qr_status(track_id)
            if status.get("loginAvailable"):
                return status
            if loop.time() >= deadline:
                raise MaxAuthError("QR истёк — запроси новый код")
            await asyncio.sleep(max(0.5, interval))

    async def login_by_qr(self, track_id: str) -> dict[str, Any]:
        """Финализирует QR-вход: забирает LOGIN-токен и сохраняет сессию."""
        response = await self.invoke(Op.LOGIN_BY_QR, {"trackId": str(track_id)})
        payload = response.get("payload") or {}
        if payload.get("passwordChallenge") and not (
            payload.get("tokenAttrs") or {}
        ).get("LOGIN"):
            raise MaxAuthError(
                "на аккаунте включён пароль (2FA) — QR-вход требует его ввода, "
                "пока не поддерживается; войди токеном из браузера"
            )
        try:
            self._token = payload["tokenAttrs"]["LOGIN"]["token"]
        except (KeyError, TypeError) as exc:
            raise MaxAuthError(
                "в ответе MAX нет LOGIN-токена после сканирования QR"
            ) from exc

        self._remember_profile(payload)
        self._logged_in = True
        self._save_session()
        self._start_keepalive()
        return payload

    async def login(self) -> dict[str, Any]:
        """Вход по сохранённой сессии. Возвращает payload синхронизации (в нём чаты)."""
        if not self._load_session():
            raise MaxAuthError(
                "нет сохранённой сессии MAX. Выполни: python -m maxbridge login"
            )
        await self.connect()
        await self._hello(self._device_id)
        response = await self.invoke(
            Op.LOGIN_BY_TOKEN,
            {
                "interactive": True,
                "token": self._token,
                "chatsCount": 100,
                "chatsSync": 0,
                "contactsSync": 0,
                "presenceSync": -1,
                "draftsSync": 0,
            },
        )
        payload = response.get("payload") or {}
        self._remember_profile(payload)
        self._logged_in = True
        self._start_keepalive()
        log.info("вход в MAX выполнен (id=%s)", self.me_id or "?")
        return payload

    def _remember_profile(self, payload: dict[str, Any]) -> None:
        profile = payload.get("profile") or {}
        if profile:
            self.profile = profile
            contact = profile.get("contact") or {}
            self.me_id = int(contact.get("id") or profile.get("id") or 0)

    # ------------------------------------------------------- переподключение
    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        """Экспоненциальная пауза между переподключениями, потолок 10 минут.

        5, 10, 20, 40, 80, 160, 320, 600, 600… Раньше потолок был 60 с и мост
        долбил MAX каждые ~33 с бесконечно (накапливалось тысячи попыток), а
        такой шторм сам провоцирует MAX придержать устройство.
        """
        return min(600.0, 5.0 * 2.0 ** min(max(attempt, 1) - 1, 7))

    async def run_forever(self, *, on_ready: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> None:
        """Держит соединение живым: логин -> ожидание разрыва -> переподключение."""
        attempt = 0
        last_ok = asyncio.get_running_loop().time()
        while not self._closing:
            try:
                payload = await self.login()
                attempt = 0
                last_ok = asyncio.get_running_loop().time()
                if on_ready is not None:
                    await on_ready(payload)
                while self._conn is not None and not self._closing:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except MaxAuthError:
                raise  # чинить руками — переподключение не поможет
            except Exception as exc:  # noqa: BLE001
                log.warning("соединение с MAX потеряно: %s", exc)
            if self._closing:
                break
            # каждая новая попытка — новый сокет и новый HELLO
            await self._drop_connection()
            attempt += 1
            delay = self._backoff_delay(attempt) + random.uniform(0, 3)
            offline = asyncio.get_running_loop().time() - last_ok
            if offline > 300:  # связи нет дольше 5 минут — это уже не «блип»
                log.warning(
                    "давно нет связи с MAX: %.0f мин, попытка %d, следующая через %.0f с",
                    offline / 60,
                    attempt,
                    delay,
                )
            else:
                log.info("переподключение к MAX через %.0f с (попытка %d)", delay, attempt)
            await asyncio.sleep(delay)

    # --------------------------------------------------------------- методы
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: str | None = None,
        notify: bool = True,
        attaches: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        message: dict[str, Any] = {
            "text": text,
            "cid": random.randint(1_750_000_000_000, 2_000_000_000_000),
            "elements": [],
            "attaches": attaches or [],
        }
        if reply_to:
            message["link"] = {"type": "REPLY", "messageId": msg_id(reply_to)}
        return await self.invoke(
            Op.SEND_MESSAGE, {"chatId": int(chat_id), "message": message, "notify": notify}
        )

    async def create_chat(self, title: str, user_ids: list[int] | None = None) -> dict[str, Any]:
        """Создаёт группу (как кнопка «Новая группа» в web.max.ru). Возвращает chat."""
        response = await self.invoke(
            Op.SEND_MESSAGE,
            {
                "message": {
                    "cid": random.randint(1_750_000_000_000, 2_000_000_000_000),
                    "attaches": [
                        {
                            "_type": "CONTROL",
                            "event": "new",
                            "chatType": "CHAT",
                            "title": title,
                            "userIds": [int(u) for u in (user_ids or [])],
                        }
                    ],
                },
                "notify": True,
            },
        )
        chat = (response.get("payload") or {}).get("chat")
        if not isinstance(chat, dict) or not chat.get("id"):
            raise MaxProtocolError("MAX не вернул созданную группу")
        return chat

    async def invite_link(self, chat_id: int, *, new: bool = False) -> str:
        """Ссылка-приглашение в группу. new=True — выпустить новую (старая сгорит)."""
        payload: dict[str, Any] = {"chatId": int(chat_id)}
        if new:
            payload["revokePrivateLink"] = True
        response = await self.invoke(Op.CHAT_UPDATE, payload)
        chat = (response.get("payload") or {}).get("chat") or {}
        return str(chat.get("link") or "")

    async def edit_message(self, chat_id: int, message_id: str, text: str) -> dict[str, Any]:
        return await self.invoke(
            Op.EDIT_MESSAGE,
            {
                "chatId": int(chat_id),
                "messageId": msg_id(message_id),
                "text": text,
                "elements": [],
                "attachments": [],
            },
        )

    async def delete_message(self, chat_id: int, message_id: str, for_me: bool = False) -> dict[str, Any]:
        return await self.invoke(
            Op.DELETE_MESSAGE,
            {"chatId": int(chat_id), "messageIds": [msg_id(message_id)], "forMe": for_me},
        )

    async def mark_read(self, chat_id: int, message_id: str) -> dict[str, Any]:
        """Помечает сообщение прочитанным. В stealth-режиме мы это НЕ вызываем."""
        return await self.invoke(
            Op.CHAT_MARK,
            {
                "type": "READ_MESSAGE",
                "chatId": int(chat_id),
                "messageId": msg_id(message_id),
                # как web.max.ru: отметка — время (мс), до которого прочитано
                "mark": int(time.time() * 1000),
            },
        )

    async def fetch_history(self, chat_id: int, *, count: int = 30) -> dict[str, Any]:
        response = await self.invoke(
            Op.CHAT_HISTORY,
            {
                "chatId": int(chat_id),
                "from": random.randint(1_750_000_000_000, 2_000_000_000_000),
                "forward": 0,
                "backward": int(count),
                "getMessages": True,
            },
        )
        return response.get("payload") or {}

    # ----------------------------------------------------------- вложения
    async def _http_session(self) -> Any:
        import aiohttp

        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=180),
                headers={"User-Agent": USER_AGENT, "Referer": WEB_ORIGIN + "/"},
            )
        return self._http

    async def file_url(self, chat_id: int, message_id: str, file_id: int) -> str:
        """Прямая ссылка на файл из сообщения.

        DOWNLOAD_FILE (88) висел до таймаута, потому что messageId уходил СТРОКОЙ,
        а сервер MAX ждёт число (long) и строку молча отбрасывал. Шлём числом.
        """
        mid: Any = message_id
        if str(message_id).lstrip("-").isdigit():
            mid = int(message_id)
        response = await self.invoke(
            Op.DOWNLOAD_FILE,
            {"fileId": int(file_id), "chatId": int(chat_id), "messageId": mid},
        )
        payload = response.get("payload") or {}
        return str(payload.get("url") or "")

    async def video_url(self, chat_id: int, message_id: str, video_id: int) -> str:
        """Прямая ссылка на видео. MAX отдаёт несколько качеств — берём первое."""
        mid: Any = message_id
        if str(message_id).lstrip("-").isdigit():
            mid = int(message_id)
        response = await self.invoke(
            Op.DOWNLOAD_VIDEO,
            {"videoId": int(video_id), "chatId": int(chat_id), "messageId": mid},
        )
        formats = dict(response.get("payload") or {})
        for service_key in ("cache", "EXTERNAL", "failoverHost", "liveDvr"):
            formats.pop(service_key, None)
        for value in formats.values():
            if isinstance(value, str) and value.startswith("http"):
                return value
        return ""

    async def audio_candidates(
        self, chat_id: int, message_id: str, audio_id: int
    ) -> list[tuple[str, str]]:
        """Все ссылки-кандидаты на голосовое/аудио по audioId: [(метка, url)].

        Отдельного опкода скачивания аудио в реверс-доках нет, а во вложении
        ссылки не приходит. Аудио MAX лежит на OK-инфраструктуре, как и видео,
        поэтому собираем ВСЕ http-ссылки из ответа VIDEO_PLAY (83) с
        videoId=audioId и ссылку FILE_DOWNLOAD (88) с fileId=audioId. Первая
        попавшаяся из 83 оказалась битой (404), так что скачивающий перебирает
        кандидатов по очереди.
        """
        mid: Any = int(message_id) if str(message_id).lstrip("-").isdigit() else message_id
        found: list[tuple[str, str]] = []

        try:
            response = await asyncio.wait_for(
                self.invoke(
                    Op.DOWNLOAD_VIDEO,
                    {"videoId": int(audio_id), "chatId": int(chat_id), "messageId": mid},
                ),
                timeout=10,
            )
            payload = response.get("payload") or {}
            log.info("аудио %s: путь 83 вернул ключи=%s", audio_id, sorted(payload.keys()))
            service = ("cache", "EXTERNAL", "failoverHost", "liveDvr")
            # сначала «обычные» ключи качества, служебные — в конец
            for key in sorted(payload, key=lambda k: k in service):
                value = payload[key]
                if isinstance(value, str) and value.startswith("http"):
                    found.append((f"83/{key}", value))
        except Exception as exc:  # noqa: BLE001 - пробуем другой путь
            log.info("аудио %s: путь 83 не сработал: %s", audio_id, exc or type(exc).__name__)

        try:
            url = await asyncio.wait_for(self.file_url(chat_id, message_id, audio_id), timeout=10)
            if url:
                found.append(("88/url", url))
        except Exception as exc:  # noqa: BLE001
            log.info("аудио %s: путь 88 не сработал: %s", audio_id, exc or type(exc).__name__)

        return found

    async def transcribe(
        self, chat_id: int, message_id: str, media_id: int, *, timeout: float = 90.0
    ) -> str:
        """Расшифровка голосового встроенными средствами MAX (опкод 202).

        Текст может прийти сразу в ответе или позже отдельным пушем (опкод 293).
        Формат обоих в реверс-доках не описан, поэтому текст ищем по вероятным
        полям, а пуш сопоставляем по mediaId/messageId. Ключи ответа пишем в
        лог — по ним формат уточняется на живых данных.
        """
        mid: Any = int(message_id) if str(message_id).lstrip("-").isdigit() else message_id
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        waiter = ({str(media_id), str(message_id)}, future)
        self._transcribe_waiters.append(waiter)
        try:
            response = await self.invoke(
                Op.TRANSCRIBE_MEDIA,
                {"mediaId": int(media_id), "chatId": int(chat_id), "messageId": mid},
            )
            payload = response.get("payload")
            log.info(
                "расшифровка %s: ответ на запрос, ключи=%s",
                media_id,
                sorted(payload.keys()) if isinstance(payload, dict) else type(payload).__name__,
            )
            text = _find_text(payload)
            if text:
                return text
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            if waiter in self._transcribe_waiters:
                self._transcribe_waiters.remove(waiter)

    def _on_transcription(self, payload: Any) -> None:
        """Пуш 293: отдаём текст тому transcribe(), чьи id есть в пуше."""
        text = _find_text(payload)
        log.info(
            "расшифровка: пришёл пуш, ключи=%s, текст %s",
            sorted(payload.keys()) if isinstance(payload, dict) else type(payload).__name__,
            "есть" if text else "нет",
        )
        if not text:
            return  # промежуточный статус («в работе») — ждём следующий пуш
        matched = [w for w in self._transcribe_waiters if _contains_any(payload, w[0])]
        if not matched and len(self._transcribe_waiters) == 1:
            matched = list(self._transcribe_waiters)  # id в пуше нет, ждём одно — оно
        for _ids, future in matched:
            if not future.done():
                future.set_result(text)

    async def download(self, url: str, *, limit_bytes: int = 100 * 1024 * 1024) -> bytes:
        """Скачивает вложение ЦЕЛИКОМ. limit_bytes страхует от гигантских файлов.

        Важно: читаем по чанкам до конца. Раньше был `content.read(N)`, который у
        aiohttp возвращает лишь первый кусок буфера, а не весь файл, — из-за чего
        PDF/Word/аудио приходили обрезанными («файл повреждён»).
        """
        session = await self._http_session()
        async with session.get(url) as response:
            if response.status >= 400:
                raise MaxProtocolError(f"скачивание не удалось: HTTP {response.status}")
            size = int(response.headers.get("Content-Length") or 0)
            if size and size > limit_bytes:
                raise MaxProtocolError(f"файл слишком большой: {size} байт")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(64 * 1024):
                total += len(chunk)
                if total > limit_bytes:
                    raise MaxProtocolError(f"файл слишком большой: больше {limit_bytes} байт")
                chunks.append(chunk)
            return b"".join(chunks)

    async def _open_upload(self, chat_id: int, attach_type: str, opcode: int) -> dict[str, Any]:
        response = await self.invoke(opcode, {"count": 1})
        payload = response.get("payload") or {}
        await self.invoke(Op.UPLOAD_DONE, {"chatId": int(chat_id), "type": attach_type})
        return payload

    async def _post_file(
        self, url: str, data: bytes, filename: str, mimetype: str
    ) -> dict[str, Any]:
        import aiohttp

        session = await self._http_session()
        form = aiohttp.FormData()
        form.add_field("file", data, filename=filename, content_type=mimetype)
        async with session.post(url, data=form, headers={"Origin": WEB_ORIGIN}) as response:
            if response.status >= 400:
                raise MaxProtocolError(f"загрузка не удалась: HTTP {response.status}")
            try:
                return await response.json(content_type=None)
            except Exception:  # noqa: BLE001 - некоторые ответы приходят пустыми
                return {}

    async def _post_raw(self, url: str, data: bytes, filename: str, mimetype: str) -> None:
        """Загрузка файла «сырым» телом — как web.max.ru для FILE (режим raw):
        Content-Disposition с именем и Content-Range на весь файл."""
        from urllib.parse import quote

        session = await self._http_session()
        size = len(data)
        headers = {
            "Origin": WEB_ORIGIN,
            "Content-Type": mimetype,
            "Content-Disposition": f"attachment; filename={quote(filename)}",
            "Content-Range": f"bytes 0-{max(size - 1, 0)}/{size}",
        }
        async with session.post(url, data=data, headers=headers) as response:
            if response.status >= 400:
                raise MaxProtocolError(f"загрузка не удалась: HTTP {response.status}")

    async def upload_photo(self, chat_id: int, data: bytes, filename: str = "image.jpg") -> dict[str, Any]:
        payload = await self._open_upload(chat_id, "PHOTO", Op.UPLOAD_PHOTO)
        url = str(payload.get("url") or "")
        if not url:
            raise MaxProtocolError("MAX не выдал адрес для загрузки фото")
        result = await self._post_file(url, data, filename, "image/jpeg")
        photos = result.get("photos") or {}
        if not photos:
            raise MaxProtocolError("MAX не вернул токен загруженного фото")
        token = list(photos.values())[0].get("token")
        return {"_type": "PHOTO", "photoToken": token}

    async def upload_file(
        self, chat_id: int, data: bytes, filename: str = "file.bin"
    ) -> dict[str, Any]:
        payload = await self._open_upload(chat_id, "FILE", Op.UPLOAD_FILE)
        info = (payload.get("info") or [{}])[0]
        url, file_id = str(info.get("url") or ""), info.get("fileId")
        if not url or file_id is None:
            raise MaxProtocolError("MAX не выдал адрес для загрузки файла")

        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._upload_waiters[str(file_id)] = waiter
        try:
            try:
                await self._post_file(url, data, filename, "application/octet-stream")
            except MaxProtocolError as exc:
                if "HTTP 415" not in str(exc):
                    raise
                # форму с таким типом файла (например, .html) сервер не берёт —
                # пробуем как web.max.ru: «сырым» телом с Content-Disposition
                log.info("форма не прошла (%s) — пробую raw-загрузкой", exc)
                await self._post_raw(url, data, filename, "application/octet-stream")
            # MAX подтверждает обработку отдельным событием; без него вложение
            # уйдёт «битым», поэтому ждём, но не вечно
            await asyncio.wait_for(waiter, timeout=120)
        except asyncio.TimeoutError as exc:
            raise MaxProtocolError("MAX не подтвердил загрузку файла") from exc
        finally:
            self._upload_waiters.pop(str(file_id), None)
        return {"_type": "FILE", "fileId": file_id}

    async def upload_video(
        self, chat_id: int, data: bytes, filename: str = "video.mp4"
    ) -> dict[str, Any]:
        payload = await self._open_upload(chat_id, "VIDEO", Op.UPLOAD_VIDEO)
        info = (payload.get("info") or [{}])[0]
        url, video_id, token = str(info.get("url") or ""), info.get("videoId"), info.get("token")
        if not url or video_id is None:
            raise MaxProtocolError("MAX не выдал адрес для загрузки видео")

        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._upload_waiters[str(video_id)] = waiter
        try:
            await self._post_file(url, data, filename, "video/mp4")
            await asyncio.wait_for(waiter, timeout=300)
        except asyncio.TimeoutError as exc:
            raise MaxProtocolError("MAX не подтвердил загрузку видео") from exc
        finally:
            self._upload_waiters.pop(str(video_id), None)
        return {"_type": "VIDEO", "videoId": video_id, "token": token}

    async def react(self, chat_id: int, message_id: str, emoji: str = "👍") -> dict[str, Any]:
        return await self.invoke(
            Op.REACTION,
            {
                "chatId": int(chat_id),
                "messageId": msg_id(message_id),
                "reaction": {"reactionType": "EMOJI", "id": emoji},
            },
        )


#: поля, в которых MAX может отдать текст расшифровки (по убыванию уверенности)
_TEXT_KEYS = ("transcription", "transcript", "recognizedText", "text")


def _find_text(obj: Any) -> str:
    """Первый непустой текст расшифровки в ответе любой вложенности."""
    if isinstance(obj, dict):
        for key in _TEXT_KEYS:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in obj.values():
            found = _find_text(value)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_text(item)
            if found:
                return found
    return ""


def _contains_any(obj: Any, ids: set[str]) -> bool:
    """Есть ли где-то в структуре значение, совпадающее с одним из id."""
    if isinstance(obj, dict):
        return any(_contains_any(value, ids) for value in obj.values())
    if isinstance(obj, list):
        return any(_contains_any(item, ids) for item in obj)
    if isinstance(obj, (int, str)) and not isinstance(obj, bool):
        return str(obj) in ids
    return False
