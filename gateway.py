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
import re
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
import auth as tg_auth  # noqa: E402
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


def _flatten(content: Any) -> str:
    if isinstance(content, list):
        return "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return content or ""


def _render_tools(tools: list[dict[str, Any]]) -> str:
    """Describe tools in the prompt: the App protocol only carries plain text."""
    lines = [
        "[available tools]",
        "You can call tools. To call one or more tools, output ONLY this JSON object and nothing else:",
        '{"tool_calls":[{"name":"<tool_name>","arguments":{<args>}}]}',
        "Never use DSML, antml, XML tags, or any other tool syntax — plain JSON only.",
        "If no tool is required, reply normally in plain text without JSON.",
        "",
    ]
    for t in tools:
        fn = (t.get("function") if isinstance(t, dict) else None) or (t if isinstance(t, dict) else {})
        if not isinstance(fn, dict):
            fn = {}
        name = fn.get("name") or ""
        if not name:
            continue
        desc = (fn.get("description") or "").strip()
        params = fn.get("parameters") or {}
        lines.append(f"- {name}: {desc}")
        lines.append(f"  parameters: {json.dumps(params, ensure_ascii=False)}")
    return "\n".join(lines)


def _render_conversation(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """Return (system_text, dialogue_text) keeping every turn, including tool results."""
    sys_parts: list[str] = []
    turns: list[str] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = _flatten(m.get("content"))
        if role == "system":
            if content:
                sys_parts.append(content)
            continue
        if role == "user":
            turns.append("user: " + content)
        elif role == "assistant":
            for tc in (m.get("tool_calls") or []):
                fn = tc.get("function") or {}
                turns.append(f"assistant (tool call {fn.get('name')}): {fn.get('arguments')}")
            if content:
                turns.append("assistant: " + content)
        elif role in ("tool", "function"):
            label = m.get("name") or m.get("tool_call_id") or "tool"
            turns.append(f"tool result ({label}): {content}")
    return "\n\n".join(sys_parts), "\n".join(turns)


def _render_prompt(body: dict[str, Any], tools: list[dict[str, Any]] | None) -> str:
    system_text, dialogue = _render_conversation(body.get("messages", []))
    parts: list[str] = []
    if system_text:
        parts.append(system_text)
    if tools:
        parts.append(_render_tools(tools))
    if dialogue:
        parts.append(dialogue)
    parts.append("assistant:")
    return "\n\n".join(parts)


_DECODER = json.JSONDecoder()

# DeepSeek 会在纯文本里吐自己的 DSML 工具语法（全角竖线包住 DSML），Claude 风格则是
# <function_calls><invoke name=...><parameter name=...>。两种都要能认，否则工具调用会
# 被当普通文本返回给客户端。
_DSML_INVOKE = re.compile(r'<[^<>a-zA-Z0-9]*DSML[^<>a-zA-Z0-9]*invoke\s+name="([^"]+)"[^>]*>(.*?)</[^<>a-zA-Z0-9]*DSML[^<>a-zA-Z0-9]*invoke>', re.S)
_DSML_PARAM = re.compile(r'<[^<>a-zA-Z0-9]*DSML[^<>a-zA-Z0-9]*parameter\s+name="([^"]+)"[^>]*>(.*?)</[^<>a-zA-Z0-9]*DSML[^<>a-zA-Z0-9]*parameter>', re.S)
_XML_INVOKE = re.compile(r'<invoke\s+name="([^"]+)"[^>]*>(.*?)</invoke>', re.S)
_XML_PARAM = re.compile(r'<parameter\s+name="([^"]+)"[^>]*>(.*?)</parameter>', re.S)


def _coerce(v: str) -> Any:
    s = (v or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low == "null":
        return None
    try:
        return json.loads(s)
    except Exception:
        return s


def _calls_from_markup(text: str) -> list[dict[str, str]] | None:
    for invoke_re, param_re in ((_DSML_INVOKE, _DSML_PARAM), (_XML_INVOKE, _XML_PARAM)):
        blocks = invoke_re.findall(text or "")
        if not blocks:
            continue
        calls: list[dict[str, str]] = []
        for name, body in blocks:
            args = {k: _coerce(v) for k, v in param_re.findall(body or "")}
            calls.append({"name": name.strip(), "arguments": json.dumps(args, ensure_ascii=False)})
        if calls:
            return calls
    return None


def _extract_tool_calls(text: str) -> list[dict[str, str]] | None:
    """Pull tool calls out of model output: JSON object first, then DSML / XML markup."""
    if not text:
        return None
    if "tool_calls" in text:
        cleaned = text.replace("```json", "```")
        for idx, ch in enumerate(cleaned):
            if ch != "{":
                continue
            try:
                obj, _ = _DECODER.raw_decode(cleaned[idx:])
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            raw = obj.get("tool_calls")
            if not isinstance(raw, list):
                continue
            calls: list[dict[str, str]] = []
            for c in raw:
                if not isinstance(c, dict):
                    continue
                fn = c.get("function")
                if not isinstance(fn, dict):
                    fn = c
                name = fn.get("name")
                args = fn.get("arguments")
                if isinstance(args, (dict, list)):
                    args = json.dumps(args, ensure_ascii=False)
                if name:
                    calls.append({"name": str(name),
                                  "arguments": args if isinstance(args, str) and args.strip() else "{}"})
            if calls:
                return calls
    return _calls_from_markup(text)


def _tool_calls_payload(calls: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [{"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
             "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]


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
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    tool_choice = body.get("tool_choice")
    if tool_choice == "none":
        tools = []
    use_tools = bool(tools)
    prompt = _render_prompt(body, tools if use_tools else None)
    if not prompt.strip():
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
        calls = _extract_tool_calls(out["text"]) if use_tools else None
        if calls:
            msg: dict[str, Any] = {"role": "assistant", "content": None,
                                   "tool_calls": _tool_calls_payload(calls)}
            finish = "tool_calls"
        else:
            msg = {"role": "assistant", "content": out["text"]}
            finish = "stop"
        if think:
            msg["reasoning_content"] = out["thinking"]
        return JSONResponse({
            "id": cid, "object": "chat.completion", "created": created, "model": model_id,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish, "logprobs": None}],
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
        buffer_mode = use_tools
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
                    if buffer_mode:
                        continue
                    delta = {"reasoning_content": txt}
                else:
                    acc_text.append(txt)
                    if buffer_mode:
                        continue
                    delta = {"content": txt}
                if first:
                    delta["role"] = "assistant"
                    first = False
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                         "model": model_id, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

        full_text = "".join(acc_text)
        finish_reason = "stop"
        if buffer_mode:
            calls = _extract_tool_calls(full_text)
            if calls:
                for i, tc in enumerate(_tool_calls_payload(calls)):
                    delta: dict[str, Any] = {"tool_calls": [{"index": i, **tc}]}
                    if i == 0:
                        delta["role"] = "assistant"
                    chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                             "model": model_id,
                             "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                finish_reason = "tool_calls"
            elif full_text:
                delta = {"role": "assistant", "content": full_text}
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                         "model": model_id,
                         "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

        final = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model_id,
                 "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                 "usage": _usage(prompt, full_text, "".join(acc_think))}
        yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---------------------------------------------------------- Anthropic Messages
def _anthropic_to_openai(body: dict[str, Any]) -> dict[str, Any]:
    """Map an Anthropic Messages request onto the OpenAI shape this gateway speaks."""
    msgs: list[dict[str, Any]] = []
    system = body.get("system")
    if isinstance(system, list):
        system = "".join(b.get("text", "") for b in system if isinstance(b, dict))
    if system:
        msgs.append({"role": "system", "content": system})
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, str):
            msgs.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue
        texts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for blk in content:
            if not isinstance(blk, dict):
                continue
            bt = blk.get("type")
            if bt == "text":
                texts.append(blk.get("text") or "")
            elif bt == "tool_use":
                tool_calls.append({
                    "id": blk.get("id") or "call_" + uuid.uuid4().hex[:16],
                    "type": "function",
                    "function": {"name": blk.get("name"),
                                 "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False)}})
            elif bt == "tool_result":
                inner = blk.get("content")
                if isinstance(inner, list):
                    inner = "".join(x.get("text", "") for x in inner if isinstance(x, dict))
                msgs.append({"role": "tool", "tool_call_id": blk.get("tool_use_id"),
                             "content": inner or ""})
        if role == "assistant":
            m2: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
            if tool_calls:
                m2["tool_calls"] = tool_calls
            msgs.append(m2)
        elif texts:
            msgs.append({"role": "user", "content": "".join(texts)})

    tools: list[dict[str, Any]] = []
    for t in (body.get("tools") or []):
        if not isinstance(t, dict) or not t.get("name"):
            continue
        tools.append({"type": "function", "function": {
            "name": t["name"],
            "description": t.get("description") or "",
            "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
        }})
    out: dict[str, Any] = {"model": body.get("model") or "deepseek-flash", "messages": msgs}
    if tools:
        out["tools"] = tools
    tc = body.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") == "none":
        out.pop("tools", None)
    return out


def _complete_text(oai: dict[str, Any], conv: str | None = None) -> dict[str, Any]:
    """Run one completion with account failover; shared by the Anthropic route."""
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
            if c is None:
                raise RuntimeError("no client for completion")
            return c.completion(sid, oai["__prompt__"], thinking_enabled=oai["__think__"],
                                search_enabled=False)
        except Exception as e:  # noqa: BLE001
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
    raise last_error or RuntimeError("all accounts failed")


@app.post("/v1/messages")
async def anthropic_messages(request: Request,
                             x_api_key: str | None = Header(default=None),
                             authorization: str | None = Header(default=None)):
    _check(x_api_key or authorization)
    _STATS["requests"] += 1
    body = await request.json()
    oai = _anthropic_to_openai(body)
    model_id, _meta = _resolve(oai.get("model", "deepseek-flash"))
    think = _thinking_on(oai, model_id)
    tools = oai.get("tools") if isinstance(oai.get("tools"), list) else []
    prompt = _render_prompt(oai, tools or None)
    oai["__prompt__"] = prompt
    oai["__think__"] = think
    conv = request.headers.get("x-conversation-id") or None

    try:
        out = await asyncio.to_thread(_complete_text, oai, conv)
    except DeepSeekAPIError as e:
        _STATS["errors"] += 1
        raise HTTPException(e.status_code or 502, str(e))
    except Exception as e:  # noqa: BLE001
        _STATS["errors"] += 1
        raise HTTPException(502, str(e))

    text = out.get("text") or ""
    calls = _extract_tool_calls(text) if tools else None
    content: list[dict[str, Any]] = []
    stop_reason = "end_turn"
    if calls:
        for c in calls:
            try:
                inp = json.loads(c["arguments"])
            except Exception:
                inp = {"raw": c["arguments"]}
            content.append({"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:24],
                            "name": c["name"], "input": inp})
        stop_reason = "tool_use"
    else:
        content.append({"type": "text", "text": text})

    msg = {"id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant",
           "model": body.get("model") or model_id, "content": content,
           "stop_reason": stop_reason, "stop_sequence": None,
           "usage": {"input_tokens": max(1, len(prompt) // 2),
                     "output_tokens": max(1, len(text) // 2)}}

    if not body.get("stream"):
        return JSONResponse(msg)

    async def agen():
        head = dict(msg)
        head.update({"content": [], "stop_reason": None,
                     "usage": {"input_tokens": msg["usage"]["input_tokens"], "output_tokens": 0}})
        yield "event: message_start\ndata: " + json.dumps(
            {"type": "message_start", "message": head}, ensure_ascii=False) + "\n\n"
        yield "event: ping\ndata: " + json.dumps({"type": "ping"}) + "\n\n"
        for i, blk in enumerate(content):
            if blk["type"] == "text":
                yield "event: content_block_start\ndata: " + json.dumps(
                    {"type": "content_block_start", "index": i,
                     "content_block": {"type": "text", "text": ""}}) + "\n\n"
                yield "event: content_block_delta\ndata: " + json.dumps(
                    {"type": "content_block_delta", "index": i,
                     "delta": {"type": "text_delta", "text": blk["text"]}}, ensure_ascii=False) + "\n\n"
            else:
                yield "event: content_block_start\ndata: " + json.dumps(
                    {"type": "content_block_start", "index": i,
                     "content_block": {"type": "tool_use", "id": blk["id"],
                                       "name": blk["name"], "input": {}}}, ensure_ascii=False) + "\n\n"
                yield "event: content_block_delta\ndata: " + json.dumps(
                    {"type": "content_block_delta", "index": i,
                     "delta": {"type": "input_json_delta",
                               "partial_json": json.dumps(blk["input"], ensure_ascii=False)}},
                    ensure_ascii=False) + "\n\n"
            yield "event: content_block_stop\ndata: " + json.dumps(
                {"type": "content_block_stop", "index": i}) + "\n\n"
        yield "event: message_delta\ndata: " + json.dumps(
            {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
             "usage": {"output_tokens": msg["usage"]["output_tokens"]}}, ensure_ascii=False) + "\n\n"
        yield "event: message_stop\ndata: " + json.dumps({"type": "message_stop"}) + "\n\n"

    return StreamingResponse(agen(), media_type="text/event-stream")


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request,
                                 x_api_key: str | None = Header(default=None),
                                 authorization: str | None = Header(default=None)):
    _check(x_api_key or authorization)
    body = await request.json()
    oai = _anthropic_to_openai(body)
    prompt = _render_prompt(oai, oai.get("tools") or None)
    return {"input_tokens": max(1, len(prompt) // 2)}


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


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ADMIN_HTML = os.path.join(BASE_DIR, "admin.html")
LOGIN_HTML = os.path.join(BASE_DIR, "login.html")


def _page(path: str) -> Response:
    return Response(content=open(path, encoding="utf-8").read(), media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


@app.get("/admin/api/key")
def admin_key(request: Request, authorization: str | None = Header(default=None)):
    if not tg_auth.check(request.cookies.get("ds_sess")):
        _check(authorization)
    ks = _keys()
    return JSONResponse({"key": ks[0] if ks else ""}, headers={"Cache-Control": "no-store"})


@app.get("/login")
def login_page(request: Request, e: str = "", id: str = ""):
    if tg_auth.check(request.cookies.get("ds_sess")):
        return RedirectResponse("/", status_code=302)
    state = tg_auth.new_state()
    err = ""
    if e == "denied":
        err = '<p class="err">该 Telegram 账号不在授权名单内。你的 ID：<b>' + (id or "?") + "</b></p>"
    elif e == "state":
        err = '<p class="err">登录状态已失效，请重新发起。</p>'
    elif e == "failed":
        err = '<p class="err">校验失败，请重试。</p>'
    html = open(LOGIN_HTML, encoding="utf-8").read().replace("{{AUTH_URL}}", tg_auth.authorize_url(state)).replace("{{ERROR}}", err)
    resp = Response(content=html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})
    resp.set_cookie("ds_state", state, max_age=900, httponly=True, secure=True, samesite="lax", path="/")
    return resp


@app.get("/auth/callback")
def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error:
        return RedirectResponse(f"/login?e={error}", status_code=302)
    if not code or not state or state != request.cookies.get("ds_state"):
        return RedirectResponse("/login?e=state", status_code=302)
    try:
        claims = tg_auth.exchange_code(code)
    except Exception:
        return RedirectResponse("/login?e=failed", status_code=302)
    sub = str(claims["sub"])
    if sub not in tg_auth.ADMIN_IDS:
        try:
            with open("/opt/deepseek2api/denied.log", "a") as f:
                f.write(json.dumps({"ts": int(time.time()), "sub": sub,
                                    "username": claims.get("preferred_username"),
                                    "name": claims.get("name")}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return RedirectResponse(f"/login?e=denied&id={sub}", status_code=302)
    name = claims.get("preferred_username") or claims.get("name") or sub
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie("ds_sess", tg_auth.mint(sub, str(name)), max_age=7 * 86400, httponly=True,
                    secure=True, samesite="lax", path="/")
    resp.delete_cookie("ds_state", path="/")
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie("ds_sess", path="/")
    return resp


def _uptime() -> str:
    sec = int(time.time() - _STARTED)
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h{sec % 3600 // 60:02d}"
    return f"{sec // 86400}d{sec % 86400 // 3600:02d}"


@app.get("/admin/api/state")
def admin_state(request: Request, authorization: str | None = Header(default=None)):
    sess = tg_auth.check(request.cookies.get("ds_sess"))
    if not sess:
        _check(authorization)
    cfg = {}
    try:
        cfg = json.load(open(CONFIG_PATH))
    except Exception:
        pass
    active_email = ""
    sess_token = ""
    try:
        _s = json.load(open(SESSION_PATH))
        active_email = _s.get("email") or ""
        sess_token = _s.get("token") or ""
    except Exception:
        pass
    voices = 0
    try:
        c = _client()
        try:
            v = c.tts_voices()
            biz = (v.get("data") or {}).get("biz_data") or v.get("biz_data") or (v if isinstance(v, dict) else {})
            voices = len(biz.get("voices") or [])
        finally:
            c.close()
    except Exception:
        pass
    accs = _pool_snapshot()
    if not active_email:
        for a in cfg.get("accounts", []):
            if sess_token and a.get("token") == sess_token:
                active_email = a.get("email", "")
    return JSONResponse({"accounts": accs, "stats": _STATS, "uptime": _uptime(),
                         "voices": voices, "session_email": active_email,
                         "user": (sess or {}).get("name", "")},
                        headers={"Cache-Control": "no-store"})


@app.get("/admin")
@app.get("/")
def admin_page(request: Request):
    if not tg_auth.check(request.cookies.get("ds_sess")):
        return RedirectResponse("/login", status_code=302)
    try:
        return _page(ADMIN_HTML)
    except Exception as e:
        raise HTTPException(500, f"admin.html missing: {e}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("DS_PORT", "5001")))
