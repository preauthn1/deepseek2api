"""CLI wrapper for DeepSeekClient."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .client import DeepSeekClient

DEFAULT_SESSION = Path.home() / ".deepseek_android_session.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="DeepSeek Android App (v2.8.0) Python CLI")
    parser.add_argument("--session", default=str(DEFAULT_SESSION), help="Path to session JSON file")
    parser.add_argument("--proxy", default=None, help="HTTP/SOCKS proxy URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ip", help="Check ip_to_country_code")

    p_login = sub.add_parser("login", help="Login with email + password and save token")
    p_login.add_argument("--email", required=True)
    p_login.add_argument("--password", required=True)

    sub.add_parser("me", help="Get current user info")
    sub.add_parser("sessions", help="List chat sessions")

    p_chat = sub.add_parser("chat", help="Create session (or use --id) and send a prompt")
    p_chat.add_argument("prompt")
    p_chat.add_argument("--id", dest="session_id", default=None)
    p_chat.add_argument("--think", action="store_true")
    p_chat.add_argument("--search", action="store_true")

    args = parser.parse_args()
    sess_path = Path(args.session)

    if sess_path.exists() and args.cmd == "login":
        # reuse the persisted device_id, otherwise every login looks like a new device
        try:
            data = json.loads(sess_path.read_text())
            if data.get("device_id"):
                client = DeepSeekClient.from_session(sess_path, proxy=args.proxy)
            else:
                client = DeepSeekClient(proxy=args.proxy)
        except Exception:
            client = DeepSeekClient(proxy=args.proxy)
    elif sess_path.exists() and args.cmd not in ("ip",):
        client = DeepSeekClient.from_session(sess_path, proxy=args.proxy)
    else:
        client = DeepSeekClient(proxy=args.proxy)

    with client:
        if args.cmd == "ip":
            print(json.dumps(client.ip_to_country_code(), indent=2, ensure_ascii=False))
        elif args.cmd == "login":
            res = client.login_email(args.email, args.password)
            client.save_session(sess_path)
            user = res.get("user") or {}
            print(json.dumps({"saved_to": str(sess_path), "user_id": user.get("id"), "email": user.get("email"), "has_token": bool(client.token)}, indent=2, ensure_ascii=False))
        elif args.cmd == "me":
            print(json.dumps(client.current_user(), indent=2, ensure_ascii=False))
        elif args.cmd == "sessions":
            print(json.dumps(client.fetch_sessions(), indent=2, ensure_ascii=False))
        elif args.cmd == "chat":
            sid = args.session_id or client.create_session()["chat_session"]["id"]
            out = client.completion(sid, args.prompt, thinking_enabled=args.think, search_enabled=args.search)
            if out["thinking"]:
                print(f"[THINK]\n{out['thinking']}\n")
            print(out["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
