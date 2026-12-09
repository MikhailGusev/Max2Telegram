"""Ручка шлюза помощника для внешнего помощника (вызывается по SSH).

    python -m maxbridge.cli.assistant take            — новые вопросы (JSON), помечаются взятыми
    python -m maxbridge.cli.assistant send --chat ID --reply MSG [--file PATH] < текст
                                                      — поставить ответ в очередь на отправку в MAX
    python -m maxbridge.cli.assistant status          — сколько в очередях

Работает прямо с базой (DB_PATH, по умолчанию data/maxbridge.db): сам MaxBridge отправит ответ
в течение нескольких секунд (AssistantGateway.run).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

from ..core.assistant import SCHEMA


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(os.getenv("DB_PATH", "data/maxbridge.db"), timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def take(db: sqlite3.Connection) -> list[dict]:
    with db:
        rows = db.execute("SELECT * FROM assistant_in WHERE taken=0 ORDER BY id").fetchall()
        if rows:
            db.execute(f"UPDATE assistant_in SET taken=1 WHERE id IN ({','.join('?' * len(rows))})",
                       [r["id"] for r in rows])
    return [
        {"id": r["id"], "chat": r["max_chat_id"], "msg": r["max_msg_id"], "title": r["chat_title"],
         "sender": r["sender_name"], "text": r["text"], "files": json.loads(r["files"] or "[]"),
         "context": r["context"], "ts": r["ts"]}
        for r in rows
    ]


def send(db: sqlite3.Connection, chat: int, reply: str, text: str, file: str = "") -> int:
    with db:
        cur = db.execute(
            "INSERT INTO assistant_out (max_chat_id, reply_to, text, file, created) VALUES (?,?,?,?,?)",
            (chat, reply, text, file, int(time.time())),
        )
    return int(cur.lastrowid)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="maxbridge.cli.assistant")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("take")
    s = sub.add_parser("send")
    s.add_argument("--chat", type=int, required=True)
    s.add_argument("--reply", default="")
    s.add_argument("--file", default="")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    db = connect()
    if args.cmd == "take":
        print(json.dumps(take(db), ensure_ascii=False))
    elif args.cmd == "send":
        text = sys.stdin.read().strip()
        if not text and not args.file:
            print(json.dumps({"error": "пустой ответ"}))
            return 1
        print(json.dumps({"id": send(db, args.chat, args.reply, text, args.file)}))
    else:
        q = lambda sql: db.execute(sql).fetchone()[0]  # noqa: E731
        print(json.dumps({
            "new": q("SELECT count(*) FROM assistant_in WHERE taken=0"),
            "out_waiting": q("SELECT count(*) FROM assistant_out WHERE sent=0"),
            "out_failed": q("SELECT count(*) FROM assistant_out WHERE sent=2"),
        }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
