"""Единый интерфейс транспорта MAX.

Роутер работает только с этим интерфейсом и не знает, читаем мы аккаунт
через внутренний WS-протокол (userbot) или через официальный Bot API.
"""

from __future__ import annotations

import abc
from typing import Awaitable, Callable

from ..models import MaxMessage

MessageHandler = Callable[[MaxMessage], Awaitable[None]]


class MaxTransport(abc.ABC):
    """Базовый транспорт: приносит входящие и умеет отправлять исходящие."""

    #: человекочитаемое имя режима — попадает в /status
    name: str = "base"

    #: видит ли транспорт вообще все сообщения аккаунта
    sees_everything: bool = False

    def __init__(self) -> None:
        self._handler: MessageHandler | None = None

    def on_message(self, handler: MessageHandler) -> None:
        self._handler = handler

    async def _emit(self, message: MaxMessage) -> None:
        if self._handler is not None:
            await self._handler(message)

    @abc.abstractmethod
    async def start(self) -> None:
        """Подключается и работает до отмены задачи."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Закрывает соединения."""

    @abc.abstractmethod
    async def send(self, chat_id: int, text: str, *, reply_to: str = "", bold: int = 0) -> str:
        """Отправляет текст в чат MAX. Возвращает id отправленного сообщения.
        bold — сколько первых символов выделить жирным (если транспорт умеет)."""

    #: умеет ли транспорт перекладывать файлы в обе стороны
    supports_media: bool = False

    async def fetch_attachment(self, message: MaxMessage, index: int = 0) -> tuple[bytes, str]:
        """Скачивает вложение сообщения. Возвращает (данные, имя файла)."""
        raise NotImplementedError("этот транспорт не умеет скачивать вложения")

    async def send_media(
        self,
        chat_id: int,
        data: bytes,
        *,
        filename: str,
        kind: str = "file",
        caption: str = "",
        reply_to: str = "",
        bold: int = 0,
    ) -> str:
        """Отправляет файл в чат MAX. kind: photo | video | file."""
        raise NotImplementedError("этот транспорт не умеет отправлять файлы")

    async def transcribe_voice(self, message: MaxMessage, index: int = 0) -> str:
        """Текст голосового средствами самого MAX. Пусто — расшифровки нет."""
        return ""

    async def mark_read(self, chat_id: int, message_id: str) -> None:
        """Помечает прочитанным. В стелс-режиме роутер это просто не вызывает."""
        return None

    async def react(self, chat_id: int, message_id: str, emoji: str) -> None:
        return None

    def chat_title(self, chat_id: int) -> str:
        """Известное имя чата (может быть пустым — тогда роутер возьмёт из БД)."""
        return ""

    def my_name(self) -> str:
        """Имя владельца аккаунта MAX (для подписи его сообщений)."""
        return ""

    def chat_kind(self, chat_id: int) -> str:
        """dialog | chat | channel, если известно; иначе пусто."""
        return ""

    async def create_group(self, title: str) -> tuple[int, str]:
        """Создать группу в MAX (умеет только userbot)."""
        raise NotImplementedError("этот транспорт MAX не умеет создавать группы")

    async def invite_link(self, chat_id: int, *, new: bool = False) -> str:
        raise NotImplementedError("этот транспорт MAX не умеет выдавать ссылки")

    async def resolve_title(self, chat_id: int, kind: str = "dialog") -> str:
        """Имя чата с попыткой спросить его у MAX, если локально неизвестно."""
        return self.chat_title(chat_id)

    def find_chats(self, query: str, limit: int = 10) -> list[tuple[int, str]]:
        """Ищет чаты MAX по подстроке имени — для команды /write.

        Возвращает список (chat_id, title). Транспорт, не знающий заранее
        список чатов (botapi), вернёт пусто — тогда /write работать не сможет.
        """
        return []
