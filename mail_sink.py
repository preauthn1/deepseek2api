#!/usr/bin/env python3
"""Local mailbox store that replaces the D1-backed Cloud Mail read path.

Two jobs, neither touches D1:

* create mailboxes locally (the address only has to be syntactically valid;
  cloud-mail delivers anything under the domain)
* receive cloud-mail's webhook and keep the newest messages per address

The webhook JSON is `{toEmail, subject, text, content, code, sendEmail, createTime}`.
"""
import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB = "/opt/deepseek2api/mailsink.db"
TOKEN_FILE = "/opt/deepseek2api/mailsink.token"
HOST = "127.0.0.1"
PORT = 8791

_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def init() -> None:
    with _conn() as c:
        c.executescript(
            """
            create table if not exists box (
                email text primary key,
                created integer not null
            );
            create table if not exists msg (
                id integer primary key autoincrement,
                email text not null,
                sender text,
                subject text,
                body text,
                code text,
                ts integer not null
            );
            create index if not exists idx_msg_email on msg(email, id);
            """
        )


def _token() -> str:
    try:
        return open(TOKEN_FILE).read().strip()
    except OSError:
        return ""


def add_box(email: str) -> None:
    with _lock, _conn() as c:
        c.execute("insert or ignore into box(email, created) values (?, ?)", (email, int(time.time())))


def add_msg(email: str, sender: str, subject: str, body: str, code: str) -> int:
    with _lock, _conn() as c:
        cur = c.execute(
            "insert into msg(email, sender, subject, body, code, ts) values (?, ?, ?, ?, ?, ?)",
            (email.lower(), sender, subject, body, code, int(time.time())),
        )
        return int(cur.lastrowid or 0)


def newest(email: str, after_id: int = 0) -> dict | None:
    with _conn() as c:
        row = c.execute(
            "select id, sender, subject, body, code, ts from msg where email = ? and id > ? order by id desc limit 1",
            (email.lower(), after_id),
        ).fetchone()
    return dict(row) if row else None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _json(self, code: int, obj: dict) -> None:
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/healthz"):
            self._json(200, {"ok": True})
            return
        self._json(404, {"ok": False})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw.decode() or "{}")
        except Exception:
            self._json(400, {"ok": False, "err": "bad json"})
            return
        token = _token()
        if self.path.startswith("/api/box"):
            if token and self.headers.get("X-Key") != token:
                self._json(403, {"ok": False})
                return
            email = str(body.get("email", "")).strip().lower()
            if not re.match(r"^[a-z0-9._%+-]+@[a-z0-9.-]+$", email):
                self._json(400, {"ok": False, "err": "bad email"})
                return
            add_box(email)
            self._json(200, {"ok": True, "email": email})
            return
        if self.path.startswith("/api/ingest"):
            if token and self.headers.get("Authorization") != token:
                self._json(403, {"ok": False})
                return
            to_email = str(body.get("toEmail") or "").strip().lower()
            text = body.get("text") or ""
            content = body.get("content") or ""
            merged = text if len(text) >= len(content) else content
            mid = add_msg(
                to_email,
                str(body.get("sendEmail") or ""),
                str(body.get("subject") or ""),
                merged[:20000],
                str(body.get("code") or ""),
            )
            self._json(200, {"ok": True, "id": mid})
            return
        self._json(404, {"ok": False})


def main() -> None:
    init()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
