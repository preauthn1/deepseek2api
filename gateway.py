#!/usr/bin/env python3
"""OpenAI/DeepSeek-compatible gateway on the Android app protocol.

Naming and payloads follow the official docs (https://api-docs.deepseek.com/zh-cn/):
  GET  /v1/models                 -> deepseek-flash / deepseek-v4-pro with metadata
  POST /v1/chat/completions       -> messages, thinking{type}, reasoning_effort, stream
Response fields: choices[].message.{role,content,reasoning_content}, usage.{prompt_tokens,
completion_tokens,total_tokens,prompt_cache_hit_tokens,prompt_cache_miss_tokens,
completion_tokens_details.reasoning_tokens}.

Legacy ids stay callable and are aliased onto the current models, matching the docs:
  deepseek-v4-flash, deepseek-v4-flash-vision-exp, deepseek-chat       -> deepseek-flash
  deepseek-reasoner                                                   -> deepseek-flash + thinking
"""
from __future__ import annotations

import asyncio
import json
import os
import queue as _queue
import sys
import threading
import time
import uuid
from collections import deque
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ds_tts  # noqa: E402
from deepseek_client.client import DeepSeekAPIError, DeepSeekClient  # noqa: E402

CONFIG_PATH = os.environ.get("DS2API_CONFIG", os.path.join(os.path.dirname(__file__), "config.json"))
SESSION_PATH = os.environ.get("DS_APP_SESSION", os.path.expanduser("~/.deepseek_android_session.json"))
PROXY = os.environ.get("DS_PROXY")

CATALOG: dict[str, dict[str, Any]] = {
    "deepseek-flash": {
        "name": "DeepSeek-V4.1-Flash",
        "context_window": 1048576,
        "max_output_tokens": 393216,
        "input_modalities": ["text", "image"],
        "thinking_default": True,
    },
    "deepseek-v4-pro": {
        "name": "DeepSeek-V4-Pro",
        "context_window": 1048576,
        "max_output_tokens": 393216,
        "input_modalities": ["text"],
        "thinking_default": True,
    },
}
ALIASES = {
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
    "deepseek-chat": "deepseek-flash",
    "deepseek-reasoner": "deepseek-flash",
}
OFFICIAL_EFFORT = ["low", "high", "max"]

app = FastAPI(title="deepseek-app-gateway")
_convs: dict[str, str] = {}
_STARTED = time.time()
_STATS = {"requests": 0, "errors": 0, "failovers": 0}

# Pool state is deliberately memory-only: a panel restart clears a temporary
# upstream rate-limit cooldown instead of permanently retiring an account.
_POOL_LOCK = threading.Lock()
_POOL_CURSOR = 0
_POOL_STATE: dict[str, dict[str, Any]] = {}
# Account-scoped persistent clients/sessions avoid a fresh residential TLS tunnel
# and chat_session/create call for every stateless completion.
_CONNECTION_LOCK = threading.Lock()
_CONNECTIONS: dict[str, deque[dict[str, Any]]] = {}
_MAX_IDLE_PER_ACCOUNT = 2
_COOLDOWN_AUTH = 30 * 60
_COOLDOWN_RATE = 10 * 60
_COOLDOWN_TRANSIENT = 90


# ── helpers ────────────────────────────────────────────────────────────────
def _keys() -> list[str]:
    try:
        return json.load(open(CONFIG_PATH)).get("keys", [])
    except Exception:
        return []


def _check(auth: str | None) -> None:
    keys = _keys()
    if not keys:
        return
    if (auth or "").removeprefix("Bearer ").strip() not in keys:
        raise HTTPException(401, "invalid api key")


def _accounts() -> list[dict[str, Any]]:
    try:
        accounts = json.load(open(CONFIG_PATH)).get("accounts", [])
    except Exception:
        accounts = []
    valid = [a for a in accounts if isinstance(a, dict) and a.get("token")]
    if not valid:
        raise HTTPException(503, "no usable accounts in pool")
    return valid


def _client_for(account: dict[str, Any]) -> DeepSeekClient:
    # Accounts currently share the gateway's registered Android fingerprint;
    # each request still uses that account's own bearer token.
    if not os.path.exists(SESSION_PATH):
        raise HTTPException(500, "no app session; seed ~/.deepseek_android_session.json")
    session = json.load(open(SESSION_PATH))
    return DeepSeekClient(
        token=account["token"],
        device_id=session.get("device_id"),
        shumei_device_id=session.get("shumei_device_id"),
        locale=session.get("locale", "en_US"),
        android_sdk=session.get("android_sdk", 34),
        app_version=session.get("app_version", "2.8.0"),
        proxy=PROXY or None,
    )


def _select_account(exclude: set[str] | None = None) -> dict[str, Any]:
    """Round-robin an available account; skip accounts in temporary cooldown."""
    global _POOL_CURSOR
    exclude = exclude or set()
    accounts = _accounts()
    now = time.time()
    with _POOL_LOCK:
        for offset in range(len(accounts)):
            index = (_POOL_CURSOR + offset) % len(accounts)
            account = accounts[index]
            email = account.get("email", f"account-{index + 1}")
            state = _POOL_STATE.get(email, {})
            if email not in exclude and state.get("cooldown_until", 0) <= now:
                _POOL_CURSOR = (index + 1) % len(accounts)
                return account
    raise HTTPException(503, "all accounts are temporarily unavailable")


def _mark_failure(account: dict[str, Any], error: Exception) -> bool:
    """Record a pool failure. Return whether another account should be tried."""
    email = account.get("email", "unknown")
    status = error.status_code if isinstance(error, DeepSeekAPIError) else 0
    biz = error.biz_code if isinstance(error, DeepSeekAPIError) else None
    message = str(error).lower()
    # The Android backend sometimes wraps auth/rate failures in an HTTP 200
    # envelope (`API code=…` / `biz_msg=…`), so inspect its semantic message too.
    auth_failure = status in (401, 403) or any(word in message for word in (
        "token", "unauthorized", "authorization", "login", "credential",
    ))
    rate_failure = status == 429 or biz in (429, 1006) or any(word in message for word in (
        "rate limit", "too many", "frequency", "quota",
    ))
    if auth_failure:
        cooldown, reason = _COOLDOWN_AUTH, "upstream authentication rejected"
    elif rate_failure:
        cooldown, reason = _COOLDOWN_RATE, "upstream rate limit"
    elif status >= 500 or status == 0:
        cooldown, reason = _COOLDOWN_TRANSIENT, f"upstream {status or 'transport'} failure"
    else:
        return False
    with _POOL_LOCK:
        _POOL_STATE[email] = {
            "cooldown_until": time.time() + cooldown,
            "reason": reason,
            "last_failure": int(time.time()),
        }
    return True


def _borrow_connection(account: dict[str, Any]) -> dict[str, Any]:
    """Get an exclusive account-scoped client/session for root-message requests."""
    email = account.get("email", "unknown")
    with _CONNECTION_LOCK:
        idle = _CONNECTIONS.get(email)
        if idle:
            try:
                return idle.popleft()
            except IndexError:
                pass
    client = _client_for(account)
    try:
        # All completion calls below explicitly send parent_message_id=None.
        # That creates independent roots in this session, not a shared dialogue.
        session_id = client.create_session()["chat_session"]["id"]
    except Exception:
        client.close()
        raise
    return {"client": client, "session_id": session_id, "email": email}


def _return_connection(conn: dict[str, Any], *, discard: bool = False) -> None:
    """Return a healthy exclusive connection; dead/failed transports are closed."""
    client = conn["client"]
    if discard:
        client.close()
        return
    with _CONNECTION_LOCK:
        idle = _CONNECTIONS.setdefault(conn["email"], deque())
        if len(idle) < _MAX_IDLE_PER_ACCOUNT:
            idle.append(conn)
            return
    client.close()


def _close_account_connections(email: str) -> None:
    with _CONNECTION_LOCK:
        stale = list(_CONNECTIONS.pop(email, ()))
    for conn in stale:
        conn["client"].close()


def _is_transport_error(error: Exception) -> bool:
    # httpx/httpcore protocol failures mean the residential peer closed a kept
    # alive tunnel; rebuilding the local client is required before retrying.
    return error.__class__.__module__.startswith(("httpx", "httpcore"))
def _pool_snapshot() -> list[dict[str, Any]]:
    now = time.time()
    rows = []
    for account in _accounts():
        email = account.get("email", "unknown")
        state = _POOL_STATE.get(email, {})
        until = state.get("cooldown_until", 0)
        rows.append({
            "email": email,
            "token": bool(account.get("token")),
            "active": until <= now,
            "cooldown_until": int(until) if until > now else 0,
            "reason": state.get("reason", ""),
            "last_failure": state.get("last_failure", 0),
            "added": account.get("added", ""),
        })
    return rows


def _client() -> DeepSeekClient:
    # Legacy callers (voices/TTS) use the same round-robin pool as chat.
    return _client_for(_select_account())


def _resolve(model: str) -> tuple[str, dict[str, Any]]:
    m = (model or "deepseek-flash").strip()
    m = ALIASES.get(m, m)
    if m not in CATALOG:
        raise HTTPException(400, f"model not found: {model}")
    return m, CATALOG[m]


def _prompt_of(body: dict[str, Any]) -> str:
    parts: list[str] = []
    for msg in body.get("messages", []):
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        if not content:
            continue
        if msg.get("role") == "system":
            parts.append(f"[system] {content}")
        else:
            parts.append(content)
    return parts[-1] if parts else ""


def _thinking_on(body: dict[str, Any], model: str) -> bool:
    th = body.get("thinking")
    if isinstance(th, dict) and th.get("type"):
        return str(th["type"]).lower() == "enabled"
    if body.get("reasoning_effort") not in (None, "", "none"):
        return True
    return bool(CATALOG[model]["thinking_default"])


def _session_for(c: DeepSeekClient, conv: str | None, account_email: str) -> str:
    # A DeepSeek chat_session is account-scoped; never reuse it after failover.
    if conv and conv in _convs:
        saved_email, saved_sid = _convs[conv].split(":", 1)
        if saved_email == account_email:
            return saved_sid
    sid = c.create_session()["chat_session"]["id"]
    if conv:
        _convs[conv] = f"{account_email}:{sid}"
    return sid


def _usage(prompt: str, text: str, thinking: str) -> dict[str, Any]:
    pt = max(1, len(prompt) // 2)
    ct = max(1, len(text) // 2)
    rt = max(0, len(thinking) // 2)
    return {
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": pt + ct,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": pt,
        "completion_tokens_details": {"reasoning_tokens": rt},
    }


def _token(account: dict[str, Any] | None = None) -> str:
    if account and account.get("token"):
        return account["token"]
    try:
        return _select_account()["token"]
    except (KeyError, TypeError):
        raise HTTPException(500, "no token in account pool")


# ── routes ─────────────────────────────────────────────────────────────────
@app.get("/healthz")
def healthz():
    return {"ok": True, "session": os.path.exists(SESSION_PATH)}


@app.get("/v1/models")
def models():
    data = []
    for mid, meta in CATALOG.items():
        data.append({
            "id": mid,
            "object": "model",
            "owned_by": "deepseek",
            "name": meta["name"],
            "context_window": meta["context_window"],
            "max_output_tokens": meta["max_output_tokens"],
            "input_modalities": meta["input_modalities"],
            "output_modalities": ["text"],
            "effort": {"supported_levels": OFFICIAL_EFFORT, "default_level": "high"},
            "api_capabilities": {"anthropic_messages": {"system_prompt_update": "in-history"}},
        })
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def chat(request: Request, authorization: str | None = Header(default=None)):
    _check(authorization)
    _STATS["requests"] += 1
    body = await request.json()
    model_id, meta = _resolve(body.get("model", "deepseek-flash"))
    think = _thinking_on(body, model_id)
    prompt = _prompt_of(body)
    if not prompt:
        raise HTTPException(400, "messages is required")
    conv = request.headers.get("x-conversation-id") or body.get("conversation_id")
    stream = bool(body.get("stream"))
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    if not stream:
        def run():
            tried: set[str] = set()
            last_error: Exception | None = None
            for _ in range(len(_accounts())):
                account = _select_account(tried)
                email = account.get("email", "unknown")
                tried.add(email)
                conn: dict[str, Any] | None = None
                c: DeepSeekClient | None = None
                discard = False
                try:
                    if conv:
                        c = _client_for(account)
                        sid = _session_for(c, conv, email)
                    else:
                        conn = _borrow_connection(account)
                        c, sid = conn["client"], conn["session_id"]
                    return c.completion(sid, prompt, thinking_enabled=think, search_enabled=False)
                except Exception as e:  # retry transient retained-connection failures too
                    discard = _is_transport_error(e)
                    last_error = e
                    if isinstance(e, DeepSeekAPIError) and not _mark_failure(account, e):
                        raise
                    if not isinstance(e, DeepSeekAPIError) and not _is_transport_error(e):
                        raise
                    _close_account_connections(email)
                    _STATS["failovers"] += 1
                finally:
                    if conn:
                        _return_connection(conn, discard=discard)
                    elif c:
                        c.close()
            raise last_error or HTTPException(503, "all accounts failed")

        try:
            out = await asyncio.to_thread(run)
        except DeepSeekAPIError as e:
            _STATS["errors"] += 1
            raise HTTPException(e.status_code or 502, str(e))
        except HTTPException:
            _STATS["errors"] += 1
            raise
        msg: dict[str, Any] = {"role": "assistant", "content": out["text"]}
        if think:
            msg["reasoning_content"] = out["thinking"]
        return JSONResponse({
            "id": cid, "object": "chat.completion", "created": created, "model": model_id,
            "choices": [{"index": 0, "message": msg, "finish_reason": "stop", "logprobs": None}],
            "usage": _usage(prompt, out["text"], out["thinking"]),
            "system_fingerprint": "app-protocol",
        })

    async def gen():
        q: _queue.Queue = _queue.Queue(maxsize=500)

        def worker():
            tried: set[str] = set()
            emitted = False
            try:
                for _ in range(len(_accounts())):
                    account = _select_account(tried)
                    email = account.get("email", "unknown")
                    tried.add(email)
                    conn: dict[str, Any] | None = None
                    c: DeepSeekClient | None = None
                    discard = False
                    try:
                        if conv:
                            c = _client_for(account)
                            sid = _session_for(c, conv, email)
                        else:
                            conn = _borrow_connection(account)
                            c, sid = conn["client"], conn["session_id"]
                        for evt in c.completion_stream(sid, prompt, thinking_enabled=think, search_enabled=False):
                            emitted = True
                            q.put(("evt", evt))
                        return
                    except Exception as e:  # see non-stream path for retry policy
                        discard = _is_transport_error(e)
                        if emitted or (isinstance(e, DeepSeekAPIError) and not _mark_failure(account, e)):
                            raise
                        if not isinstance(e, DeepSeekAPIError) and not _is_transport_error(e):
                            raise
                        _close_account_connections(email)
                        _STATS["failovers"] += 1
                    finally:
                        if conn:
                            _return_connection(conn, discard=discard)
                        elif c:
                            c.close()
                raise RuntimeError("all accounts failed")
            except Exception as e:  # noqa: BLE001
                q.put(("err", str(e)))
            finally:
                q.put(("done", None))

        threading.Thread(target=worker, daemon=True).start()
        first = True
        cur_type = "RESPONSE"
        acc_text: list[str] = []
        acc_think: list[str] = []
        while True:
            kind, payload = await asyncio.to_thread(q.get)
            if kind == "done":
                break
            if kind == "err":
                yield f"data: {json.dumps({'error': {'message': payload, 'type': 'upstream_error'}}, ensure_ascii=False)}\n\n"
                break
            d = payload.get("data") or {}
            v = d.get("v") if isinstance(d, dict) else None
            p = d.get("p") if isinstance(d, dict) else None
            pieces: list[tuple[str, str]] = []
            if isinstance(v, dict) and isinstance(v.get("response"), dict):
                for fr in (v["response"].get("fragments") or []):
                    if isinstance(fr, dict) and fr.get("type"):
                        cur_type = fr["type"]
                    if isinstance(fr, dict) and fr.get("content"):
                        pieces.append((cur_type, fr["content"]))
            elif isinstance(v, list) and p and "fragments" in str(p):
                for item in v:
                    if isinstance(item, dict) and item.get("type"):
                        cur_type = item["type"]
                    if isinstance(item, dict) and item.get("content"):
                        pieces.append((cur_type, item["content"]))
            elif isinstance(v, str) and v:
                mark = v.strip()
                if mark in ("FINISHED", "FINISH"):
                    continue
                if mark in ("THINK", "SEARCH", "RESPONSE", "TOOL"):
                    cur_type = mark
                    continue
                pieces.append((cur_type, v))

            for typ, txt in pieces:
                if typ == "THINK":
                    if not think:
                        continue
                    acc_think.append(txt)
                    delta = {"reasoning_content": txt}
                else:
                    acc_text.append(txt)
                    delta = {"content": txt}
                if first:
                    delta["role"] = "assistant"
                    first = False
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                         "model": model_id, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

        final = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model_id,
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                 "usage": _usage(prompt, "".join(acc_text), "".join(acc_think))}
        yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/v1/audio/voices")
def audio_voices(authorization: str | None = Header(default=None)):
    _check(authorization)
    c = _client()
    try:
        data = c.tts_voices()
    finally:
        c.close()
    biz = (data.get("data") or {}).get("biz_data") or data.get("biz_data") or (data if isinstance(data, dict) else {})
    return {"object": "list",
            "default_voice_id": biz.get("default_voice_id"),
            "current_voice_id": biz.get("current_voice_id"),
            "data": biz.get("voices", [])}


@app.post("/v1/audio/speech")
async def audio_speech(request: Request, authorization: str | None = Header(default=None)):
    """Official-style endpoint: {"model","input","voice","response_format"}.

    DeepSeek's app TTS reads an existing assistant message, so `input` is spoken by
    asking the model to echo it verbatim, then synthesising that reply.
    """
    _check(authorization)
    body = await request.json()
    text = (body.get("input") or "").strip()
    if not text:
        raise HTTPException(400, "input is required")
    voice = body.get("voice")
    fmt = (body.get("response_format") or "mp3").lower()
    if fmt not in ("mp3", "opus"):
        raise HTTPException(400, "response_format must be mp3 or opus")
    proxy = PROXY

    def run() -> bytes:
        account = _select_account()
        tok = _token(account)
        c = _client_for(account)
        try:
            if voice:
                try:
                    c.tts_set_voice(voice)
                except Exception:
                    pass
            sid = c.create_session()["chat_session"]["id"]
            prompt = ("请原样输出下面这段文本，不要添加任何解释、引号或额外标点：\n" + text)
            out = c.completion(sid, prompt, thinking_enabled=False, search_enabled=False)
            mid = (out.get("meta") or {}).get("response_message_id")
            if not mid:
                raise HTTPException(502, "upstream did not return a message id")
            return ds_tts.synthesize(sid, mid, tok, proxy=proxy, fmt=fmt)
        finally:
            c.close()

    try:
        audio = await asyncio.to_thread(run)
    except DeepSeekAPIError as e:
        raise HTTPException(e.status_code or 502, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"tts failed: {e}")
    return Response(content=audio, media_type="audio/mpeg" if fmt == "mp3" else "audio/ogg")


@app.get("/")
def root():
    return {"name": "deepseek2api", "docs": "/docs", "health": "/healthz"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("DS_HOST", "0.0.0.0"), port=int(os.environ.get("DS_PORT", "5001")))
