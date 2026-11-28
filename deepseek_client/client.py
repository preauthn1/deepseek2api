"""DeepSeek Android App (com.deepseek.chat v2.8.0) full Python API client."""

from __future__ import annotations

import json
import mimetypes
import uuid
from pathlib import Path
from typing import Any, Iterator

import httpx

from .crypto import ENCRYPTED_ENDPOINTS, encrypt_request_body
from .pow_solver import build_guest_pow_response_header, build_pow_response_header

BASE_URL = "https://chat.deepseek.com"
FILES_BASE_URL = "https://files.deepseeksvc.com"

POW_ENDPOINTS = frozenset({
    "/api/v0/chat/completion",
    "/api/v0/chat/edit_message",
    "/api/v0/chat/regenerate",
    "/api/v0/chat/continue",
    "/api/v0/call/start",
})

GUEST_POW_ENDPOINTS = frozenset({
    "/api/v0/users/register",
    "/api/v0/users/register_by_mobile",
    "/api/v0/users/login_by_mobile_sms",
    "/api/v0/users/oauth/google/login",
    "/api/v0/users/create_sms_verification_code",
    "/api/v0/users/create_email_verification_code",
    "/api/v0/users/mfa/create_verification_code",
})


class DeepSeekAPIError(RuntimeError):
    """Raised when the DeepSeek API returns an HTTP or business error."""

    def __init__(self, message: str, *, status_code: int = 0, biz_code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.biz_code = biz_code
        self.payload = payload


class DeepSeekClient:
    """Python client emulating com.deepseek.chat v2.8.0 Android fingerprint & protocol."""

    def __init__(
        self,
        *,
        token: str | None = None,
        device_id: str | None = None,
        shumei_device_id: str | None = None,
        locale: str = "en_US",
        android_sdk: int = 34,
        app_version: str = "2.8.0",
        base_url: str = BASE_URL,
        proxy: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.device_id = device_id or str(uuid.uuid4())
        self.shumei_device_id = shumei_device_id or self.device_id
        self.locale = locale
        self.android_sdk = android_sdk
        self.app_version = app_version
        self.user_info: dict[str, Any] | None = None

        client_kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "http2": True,
            "timeout": timeout,
            "headers": self._base_headers(),
        }
        if proxy is not None:
            # httpx >= 0.28 renames `proxies` -> `proxy`
            _httpx_mod = httpx
            try:
                _ver = tuple(int(p) for p in _httpx_mod.__version__.split(".")[:2])
            except Exception:
                _ver = (0, 28)
            client_kwargs["proxy" if _ver >= (0, 28) else "proxies"] = proxy
        self._http = httpx.Client(**client_kwargs)

    def _base_headers(self) -> dict[str, str]:
        return {
            "User-Agent": f"DeepSeek/{self.app_version} Android/{self.android_sdk}",
            "Referer": "https://chat.deepseek.com",
            "x-client-platform": "android",
            "x-client-version": self.app_version,
            "x-client-locale": self.locale,
            "x-client-bundle-id": "com.deepseek.chat",
            "Accept": "application/json",
        }

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> DeepSeekClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # ── Session persistence ──────────────────────────────────────────────

    def save_session(self, path: str | Path) -> None:
        data = {
            "token": self.token,
            "device_id": self.device_id,
            "shumei_device_id": self.shumei_device_id,
            "locale": self.locale,
            "android_sdk": self.android_sdk,
            "app_version": self.app_version,
            "user_info": self.user_info,
        }
        Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def from_session(cls, path: str | Path, **kwargs: Any) -> DeepSeekClient:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        client = cls(
            token=data.get("token"),
            device_id=data.get("device_id"),
            shumei_device_id=data.get("shumei_device_id"),
            locale=data.get("locale", "en_US"),
            android_sdk=data.get("android_sdk", 34),
            app_version=data.get("app_version", "2.8.0"),
            **kwargs,
        )
        client.user_info = data.get("user_info")
        return client

    # ── Low-level transport ──────────────────────────────────────────────

    def _build_headers(self, extra: dict[str, str] | None = None, *, auth: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {}
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _unwrap_biz(resp: httpx.Response) -> Any:
        if resp.status_code >= 400:
            raise DeepSeekAPIError(
                f"HTTP {resp.status_code}: {resp.text[:500]}",
                status_code=resp.status_code,
                payload=resp.text,
            )
        body = resp.json()
        if isinstance(body, dict) and "code" in body:
            if body.get("code") != 0:
                raise DeepSeekAPIError(
                    f"API code={body.get('code')} msg={body.get('msg')}",
                    status_code=resp.status_code,
                    payload=body,
                )
            data = body.get("data")
            if isinstance(data, dict) and "biz_code" in data:
                if data.get("biz_code") != 0:
                    raise DeepSeekAPIError(
                        f"biz_code={data.get('biz_code')} biz_msg={data.get('biz_msg')}",
                        status_code=resp.status_code,
                        biz_code=data.get("biz_code"),
                        payload=body,
                    )
                return data.get("biz_data")
            return data
        return body

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
        auto_pow: bool = True,
    ) -> Any:
        extra_headers = dict(headers or {})

        if auto_pow and path in POW_ENDPOINTS and "X-DS-PoW-Response" not in extra_headers:
            challenge = self.create_pow_challenge(path)
            extra_headers["X-DS-PoW-Response"] = build_pow_response_header(challenge, target_path=path)

        req_headers = self._build_headers(extra_headers, auth=auth)

        if json_body is not None and path in ENCRYPTED_ENDPOINTS:
            enc_key_hdr, ct_body = encrypt_request_body(json_body)
            req_headers["Content-Type"] = "application/json"
            req_headers["x-request-encryption-key"] = enc_key_hdr
            resp = self._http.request(method, path, params=params, content=ct_body, headers=req_headers)
        else:
            resp = self._http.request(method, path, params=params, json=json_body, headers=req_headers)

        return self._unwrap_biz(resp)

    def _stream_sse(
        self,
        path: str,
        *,
        json_body: dict[str, Any],
        headers: dict[str, str] | None = None,
        auto_pow: bool = True,
    ) -> Iterator[dict[str, Any]]:
        extra_headers = dict(headers or {})
        extra_headers.setdefault("Accept", "text/event-stream")
        if auto_pow and path in POW_ENDPOINTS and "X-DS-PoW-Response" not in extra_headers:
            challenge = self.create_pow_challenge(path)
            extra_headers["X-DS-PoW-Response"] = build_pow_response_header(challenge, target_path=path)

        req_headers = self._build_headers(extra_headers, auth=True)
        with self._http.stream("POST", path, json=json_body, headers=req_headers) as resp:
            if resp.status_code >= 400:
                text = resp.read().decode("utf-8", errors="replace")
                raise DeepSeekAPIError(f"HTTP {resp.status_code}: {text[:500]}", status_code=resp.status_code, payload=text)
            event_name = "message"
            for line in resp.iter_lines():
                if not line:
                    event_name = "message"
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        data = {"raw": raw}
                    yield {"event": event_name, "data": data}

    # ── PoW & Guest / Client Meta ────────────────────────────────────────

    def ip_to_country_code(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/ip_to_country_code", auth=False)

    def client_settings(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/client/settings", auth=False)

    def check_client_update(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/check_client_update", auth=False)

    def report_client_settings(self, settings_ids: list[str], sso_id: str = "") -> Any:
        return self._request(
            "POST",
            "/api/v0/client/settings/report",
            json_body={"settings_ids": settings_ids, "did": self.device_id, "sso_id": sso_id},
        )

    def create_pow_challenge(self, target_path: str = "/api/v0/chat/completion") -> dict[str, Any]:
        biz = self._request("POST", "/api/v0/chat/create_pow_challenge", json_body={"target_path": target_path})
        return biz["challenge"]

    def create_guest_challenge(self, target_path: str) -> dict[str, Any]:
        biz = self._request(
            "POST",
            "/api/v0/users/create_guest_challenge",
            json_body={"target_path": target_path},
            auth=False,
        )
        return biz["guest_challenge"]

    # ── Auth & Account (/api/v0/users/*) ─────────────────────────────────

    def login_email(self, email: str, password: str, *, credential_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "email": email,
            "password": password,
            "device_id": self.device_id,
            "os": "android",
        }
        if credential_id is not None:
            payload["credential_id"] = credential_id
        biz = self._request("POST", "/api/v0/users/login", json_body=payload, auth=False)
        user = biz.get("user") if isinstance(biz, dict) else None
        if isinstance(user, dict) and user.get("token"):
            self.token = user["token"]
            self.user_info = user
        return biz

    def login_phone(
        self, mobile: str, password: str, *, area_code: str = "+86", credential_id: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mobile": mobile,
            "area_code": area_code,
            "password": password,
            "device_id": self.device_id,
            "os": "android",
        }
        if credential_id is not None:
            payload["credential_id"] = credential_id
        biz = self._request("POST", "/api/v0/users/login", json_body=payload, auth=False)
        user = biz.get("user") if isinstance(biz, dict) else None
        if isinstance(user, dict) and user.get("token"):
            self.token = user["token"]
            self.user_info = user
        return biz

    def login_by_mobile_sms(
        self, mobile_number: str, sms_verification_code: str, *, area_code: str = "+86", guest_pow_header: str | None = None
    ) -> dict[str, Any]:
        hdrs = {"X-DS-Guest-Pow-Response": guest_pow_header} if guest_pow_header else None
        biz = self._request(
            "POST",
            "/api/v0/users/login_by_mobile_sms",
            json_body={
                "mobile_number": mobile_number,
                "sms_verification_code": sms_verification_code,
                "area_code": area_code,
                "device_id": self.device_id,
                "os": "android",
            },
            headers=hdrs,
            auth=False,
        )
        user = biz.get("user") if isinstance(biz, dict) else None
        if isinstance(user, dict) and user.get("token"):
            self.token = user["token"]
            self.user_info = user
        return biz

    def create_email_verification_code(
        self,
        email: str,
        *,
        scenario: str = "register",
        hcaptcha_token: str = "",
        shumei_verification: dict[str, str] | None = None,
        turnstile_token: str | None = None,
        guest_pow_header: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "email": email,
            "locale": self.locale,
            "shumei_verification": shumei_verification or {"region": "US", "rid": ""},
            "hcaptcha_token": hcaptcha_token,
            "device_id": self.device_id,
            "scenario": scenario,
        }
        if turnstile_token is not None:
            payload["turnstile_token"] = turnstile_token
        hdrs = {"X-DS-Guest-Pow-Response": guest_pow_header} if guest_pow_header else None
        return self._request("POST", "/api/v0/users/create_email_verification_code", json_body=payload, headers=hdrs, auth=False)

    def check_email_code(self, email: str, email_verification_code: str) -> Any:
        return self._request(
            "POST",
            "/api/v0/users/check_email_code",
            json_body={"email": email, "email_verification_code": email_verification_code},
            auth=False,
        )

    def register_email(
        self, email: str, password: str, email_verification_code: str, *, region: str = "US", guest_pow_header: str | None = None
    ) -> dict[str, Any]:
        hdrs = {"X-DS-Guest-Pow-Response": guest_pow_header} if guest_pow_header else None
        biz = self._request(
            "POST",
            "/api/v0/users/register",
            json_body={
                "region": region,
                "locale": self.locale,
                "os": "android",
                "device_id": self.device_id,
                "payload": {
                    "email": email,
                    "email_verification_code": email_verification_code,
                    "password": password,
                },
            },
            headers=hdrs,
            auth=False,
        )
        user = biz.get("user") if isinstance(biz, dict) else None
        if isinstance(user, dict) and user.get("token"):
            self.token = user["token"]
            self.user_info = user
        return biz

    def register_email_web(
        self, email: str, password: str, email_verification_code: str, *, region: str = "US", guest_pow_header: str | None = None
    ) -> dict[str, Any]:
        """网页注册协议：与 register_email 相同，但绑定 os=web，适配网页发码产生的设备会话。"""
        hdrs = {"X-DS-Guest-Pow-Response": guest_pow_header} if guest_pow_header else {}
        hdrs.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
            "x-client-platform": "web",
            "x-client-version": "1.0.0",
            "x-app-version": "20241129.1",
            "Origin": "https://chat.deepseek.com",
            "Referer": "https://chat.deepseek.com/sign_up",
        })
        biz = self._request(
            "POST", "/api/v0/users/register",
            json_body={"region": region, "locale": self.locale, "os": "web", "device_id": self.device_id,
                       "payload": {"email": email, "email_verification_code": email_verification_code,
                                   "password": password}},
            headers=hdrs, auth=False,
        )
        user = biz.get("user") if isinstance(biz, dict) else None
        if isinstance(user, dict) and user.get("token"):
            self.token = user["token"]
            self.user_info = user
        return biz

    def email_reset_password(self, email: str, password: str, email_verification_code: str) -> Any:
        return self._request(
            "POST",
            "/api/v0/users/email_reset_password",
            json_body={
                "email": email,
                "password": password,
                "email_verification_code": email_verification_code,
            },
            auth=False,
        )

    def current_user(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/users/current")

    def user_settings(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/users/settings")

    def update_user_settings(self, *, training_allowed: bool) -> Any:
        return self._request("POST", "/api/v0/users/update_settings", json_body={"training_allowed": training_allowed})

    def list_auth_tokens(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/users/auth_token/list")

    def revoke_auth_token(self, token_id: str) -> Any:
        return self._request("POST", "/api/v0/users/auth_token/revoke", json_body={"token_id": token_id})

    def check_device(self, device_model: str = "Pixel 8") -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v0/users/auth_token/check_device",
            json_body={"device_model": device_model, "device_id": self.device_id},
        )

    def get_birthday(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/users/get_birthday")

    def set_birthday(self, year: int, month: int, *, gate_type: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"year": year, "month": month}
        if gate_type is not None:
            body["gate_type"] = gate_type
        return self._request("POST", "/api/v0/users/set_birthday", json_body=body)

    def logout(self) -> Any:
        res = self._request("POST", "/api/v0/users/logout", json_body={})
        self.token = None
        return res

    def logout_all_sessions(self) -> Any:
        res = self._request("POST", "/api/v0/users/logout_all_sessions", json_body={})
        self.token = None
        return res

    def unregister(self) -> Any:
        return self._request("POST", "/api/v0/users/unregister", json_body={})

    # ── MFA ──────────────────────────────────────────────────────────────

    def mfa_create_verification_code(self, mfa_session_id: str, **kwargs: Any) -> Any:
        body = {"mfa_session_id": mfa_session_id, "shumei_device_id": self.shumei_device_id, **kwargs}
        return self._request("POST", "/api/v0/users/mfa/create_verification_code", json_body=body, auth=False)

    def mfa_check_verification_code(self, mfa_session_id: str, verification_code: str) -> Any:
        return self._request(
            "POST",
            "/api/v0/users/mfa/check_verification_code",
            json_body={"mfa_session_id": mfa_session_id, "verification_code": verification_code},
            auth=False,
        )

    def mfa_verify_signature(self, mfa_session_id: str, mfa_signature: str) -> Any:
        return self._request(
            "POST",
            "/api/v0/users/mfa/verify_signature",
            json_body={"mfa_session_id": mfa_session_id, "mfa_signature": mfa_signature},
            auth=False,
        )

    def mfa_trusted_device_register(self, mfa_ticket: str, mfa_public_key: str, mfa_algorithm: str = "EC") -> Any:
        return self._request(
            "POST",
            "/api/v0/users/mfa/trusted_device/register",
            json_body={"mfa_ticket": mfa_ticket, "mfa_public_key": mfa_public_key, "mfa_algorithm": mfa_algorithm},
        )

    def mfa_trusted_device_verify(self, mfa_ticket: str, mfa_signature: str) -> Any:
        return self._request(
            "POST",
            "/api/v0/users/mfa/trusted_device/verify",
            json_body={"mfa_ticket": mfa_ticket, "mfa_signature": mfa_signature},
        )

    # ── Chat Sessions (/api/v0/chat_session/*) ───────────────────────────

    def create_session(self) -> dict[str, Any]:
        return self._request("POST", "/api/v0/chat_session/create", json_body={})

    def fetch_sessions(
        self, *, lte_cursor: str | None = None, count: int = 20, pinned_only: bool | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"count": count}
        if lte_cursor is not None:
            params["lte_cursor"] = lte_cursor
        if pinned_only is not None:
            params["pinned_only"] = str(pinned_only).lower()
        return self._request("GET", "/api/v0/chat_session/fetch_page", params=params)

    def update_session_title(self, chat_session_id: str, title: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v0/chat_session/update_title",
            json_body={"chat_session_id": chat_session_id, "title": title},
        )

    def update_session_pinned(self, chat_session_id: str, pinned: bool) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v0/chat_session/update_pinned",
            json_body={"chat_session_id": chat_session_id, "pinned": pinned},
        )

    def batch_update_pinned(self, chat_session_ids: list[str], pinned: bool) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v0/chat_session/batch_update_pinned",
            json_body={"chat_session_ids": chat_session_ids, "pinned": pinned},
        )

    def delete_session(self, chat_session_id: str) -> Any:
        return self._request(
            "POST",
            "/api/v0/chat_session/delete",
            json_body={"chat_session_id": chat_session_id},
        )

    def batch_delete_sessions(self, chat_session_ids: list[str]) -> Any:
        return self._request(
            "POST",
            "/api/v0/chat_session/delete",
            json_body={"chat_session_ids": chat_session_ids},
        )

    def delete_all_sessions(self) -> Any:
        return self._request("POST", "/api/v0/chat_session/delete_all", json_body={})

    # ── Chat & Streaming (/api/v0/chat/*) ────────────────────────────────

    def chat_status(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/chat/status")

    def history_messages(self, chat_session_id: str) -> dict[str, Any]:
        return self._request("GET", "/api/v0/chat/history_messages", params={"chat_session_id": chat_session_id})

    def completion_stream(
        self,
        chat_session_id: str,
        prompt: str,
        *,
        parent_message_id: int | None = None,
        thinking_enabled: bool = False,
        search_enabled: bool = False,
        ref_file_ids: list[str] | None = None,
        audio_id: str | None = None,
        preempt: bool = False,
        model_type: str | None = None,
        action: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        body: dict[str, Any] = {
            "chat_session_id": chat_session_id,
            "parent_message_id": parent_message_id,
            "prompt": prompt,
            "thinking_enabled": thinking_enabled,
            "search_enabled": search_enabled,
            "preempt": preempt,
            "shumei_device_id": self.shumei_device_id,
            "ref_file_ids": ref_file_ids or [],
        }
        if audio_id is not None:
            body["audio_id"] = audio_id
        if model_type is not None:
            body["model_type"] = model_type
        if action is not None:
            body["action"] = action
        yield from self._stream_sse("/api/v0/chat/completion", json_body=body)

    def completion(self, chat_session_id: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
        """Collect a full completion response (text + thinking + message_ids) from SSE."""
        text_parts: list[str] = []
        think_parts: list[str] = []
        meta: dict[str, Any] = {}
        current_frag = "RESPONSE"
        cur_type = "RESPONSE"

        for evt in self.completion_stream(chat_session_id, prompt, **kwargs):
            ev = evt["event"]
            d = evt["data"]
            if ev == "ready" and isinstance(d, dict):
                meta.update(d)
            elif isinstance(d, dict):
                v = d.get("v")
                p = d.get("p")
                if isinstance(v, dict) and isinstance(v.get("response"), dict):
                    # first "message" event declares the fragment(s) and their type
                    for fr in (v["response"].get("fragments") or []):
                        if not isinstance(fr, dict):
                            continue
                        if fr.get("type"):
                            cur_type = fr["type"]
                        if fr.get("content"):
                            (think_parts if cur_type == "THINK" else text_parts).append(fr["content"])
                    continue
                if p and "fragments" in str(p) and isinstance(v, list):
                    for item in v:
                        if isinstance(item, dict) and item.get("type"):
                            cur_type = item["type"]
                        if isinstance(item, dict) and item.get("content"):
                            (think_parts if cur_type == "THINK" else text_parts).append(item["content"])
                elif isinstance(v, str):
                    _mark = v.strip()
                    if _mark in ("FINISHED", "FINISH"):
                        continue
                    if _mark in ("THINK", "SEARCH", "RESPONSE", "TOOL"):
                        cur_type = _mark
                        continue
                    if p and "think" in str(p).lower():
                        think_parts.append(v)
                    else:
                        # plain chunks belong to the newest fragment -> its declared type
                        (think_parts if cur_type == "THINK" else text_parts).append(v)
        return {
            "text": "".join(text_parts),
            "thinking": "".join(think_parts),
            "meta": meta,
        }

    def edit_message_stream(
        self,
        chat_session_id: str,
        message_id: int,
        prompt: str,
        *,
        thinking_enabled: bool = False,
        search_enabled: bool = False,
        ref_file_ids: list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        body: dict[str, Any] = {
            "chat_session_id": chat_session_id,
            "message_id": message_id,
            "prompt": prompt,
            "thinking_enabled": thinking_enabled,
            "search_enabled": search_enabled,
            "shumei_device_id": self.shumei_device_id,
        }
        if ref_file_ids is not None:
            body["ref_file_ids"] = ref_file_ids
        yield from self._stream_sse("/api/v0/chat/edit_message", json_body=body)

    def regenerate_stream(
        self,
        chat_session_id: str,
        child_message_id: int,
        *,
        thinking_enabled: bool = False,
        search_enabled: bool = False,
        user_options: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        body = {
            "chat_session_id": chat_session_id,
            "child_message_id": child_message_id,
            "thinking_enabled": thinking_enabled,
            "search_enabled": search_enabled,
            "user_options": user_options or {},
            "shumei_device_id": self.shumei_device_id,
        }
        yield from self._stream_sse("/api/v0/chat/regenerate", json_body=body)

    def continue_stream(
        self, chat_session_id: str, message_id: int, *, fallback_to_resume: bool = True
    ) -> Iterator[dict[str, Any]]:
        body = {
            "chat_session_id": chat_session_id,
            "message_id": message_id,
            "fallback_to_resume": fallback_to_resume,
            "shumei_device_id": self.shumei_device_id,
        }
        yield from self._stream_sse("/api/v0/chat/continue", json_body=body)

    def stop_stream(self, chat_session_id: str, message_id: int) -> Any:
        return self._request(
            "POST",
            "/api/v0/chat/stop_stream",
            json_body={"chat_session_id": chat_session_id, "message_id": message_id},
        )

    def resume_stream(self, chat_session_id: str, message_id: int, interaction_type: str = "resume") -> Iterator[dict[str, Any]]:
        return self._stream_sse(
            "/api/v0/chat/resume_stream",
            json_body={"chat_session_id": chat_session_id, "message_id": message_id, "interaction_type": interaction_type},
            auto_pow=False,
        )

    def message_feedback(
        self,
        chat_session_id: str,
        message_id: int,
        feedback_type: str,
        *,
        feedback_tag: str | None = None,
        description: str | None = None,
    ) -> Any:
        body: dict[str, Any] = {
            "chat_session_id": chat_session_id,
            "message_id": message_id,
            "feedback_type": feedback_type,
        }
        if feedback_tag is not None:
            body["feedback_tag"] = feedback_tag
        if description is not None:
            body["description"] = description
        return self._request("POST", "/api/v0/chat/message_feedback", json_body=body)

    # ── Files (/api/v0/file/*) ───────────────────────────────────────────

    def upload_file(self, file_path: str | Path) -> dict[str, Any]:
        p = Path(file_path)
        mime, _ = mimetypes.guess_type(p.name)
        headers = self._build_headers(auth=True)
        with p.open("rb") as f:
            resp = self._http.post(
                "/api/v0/file/upload_file",
                headers=headers,
                files={"file": (p.name, f, mime or "application/octet-stream")},
            )
        return self._unwrap_biz(resp)

    def fetch_files(self, file_ids: list[str]) -> dict[str, Any]:
        return self._request("GET", "/api/v0/file/fetch_files", params={"file_ids": ",".join(file_ids)})

    def fork_file_task(self, file_id: str, from_model_type: str, to_model_type: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v0/file/fork_file_task",
            json_body={"file_id": file_id, "from_model_type": from_model_type, "to_model_type": to_model_type},
        )

    # ── Search Index (/api/v0/index/*) ───────────────────────────────────

    def index_prepare(self) -> Any:
        return self._request("GET", "/api/v0/index/prepare")

    def index_query(self, query: str, *, before_seq_id: int | None = None) -> Iterator[dict[str, Any]]:
        body: dict[str, Any] = {"query": query}
        if before_seq_id is not None:
            body["before_seq_id"] = before_seq_id
        return self._stream_sse("/api/v0/index/query", json_body=body, auto_pow=False)

    # ── Share (/api/v0/share/*) ──────────────────────────────────────────

    def share_create(self, chat_session_id: str, message_ids: list[int]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/v0/share/create",
            json_body={"chat_session_id": chat_session_id, "message_ids": message_ids},
        )

    def share_list(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/share/list")

    def share_content(self, share_id: str) -> dict[str, Any]:
        return self._request("GET", "/api/v0/share/content", params={"share_id": share_id})

    def share_fork(self, share_id: str) -> dict[str, Any]:
        return self._request("POST", "/api/v0/share/fork", json_body={"share_id": share_id})

    def share_delete(self, share_id: str) -> Any:
        return self._request("POST", "/api/v0/share/delete", json_body={"share_id": share_id})

    # ── Export (/api/v0/export_all, /api/v0/download_export_history) ─────

    def export_all(self) -> dict[str, Any]:
        return self._request("POST", "/api/v0/export_all", json_body={})

    def download_export_history(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/download_export_history")

    # ── TTS (/api/v0/chat/tts/*) ─────────────────────────────────────────

    def tts_voices(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/chat/tts/voices")

    def tts_set_voice(self, voice_id: str) -> Any:
        return self._request("POST", "/api/v0/chat/tts/voice", json_body={"voice_id": voice_id})

    def tts_synthesize(
        self, chat_session_id: str, message_id: int, *, mode: str = "stream", fmt: str = "mp3"
    ) -> bytes:
        req_headers = self._build_headers(auth=True)
        resp = self._http.post(
            "/api/v0/chat/tts/",
            json={"chat_session_id": chat_session_id, "message_id": message_id, "mode": mode, "format": fmt},
            headers=req_headers,
        )
        if resp.status_code >= 400:
            raise DeepSeekAPIError(f"HTTP {resp.status_code}: {resp.text[:300]}", status_code=resp.status_code)
        return resp.content

    # ── Voice Call (/api/v0/call/*) ──────────────────────────────────────

    def call_config(self) -> dict[str, Any]:
        return self._request("GET", "/api/v0/call/config")

    def call_start(self, chat_session_id: str, parent_message_id: int | None = None, stt_language: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "chat_session_id": chat_session_id,
            "parent_message_id": parent_message_id,
            "shumei_device_id": self.shumei_device_id,
        }
        if stt_language is not None:
            body["stt_language"] = stt_language
        return self._request("POST", "/api/v0/call/start", json_body=body)

    def call_update(
        self, session_id: str, *, voice_id: str | None = None, search_enabled: bool | None = None, provider: str | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"session_id": session_id}
        if voice_id is not None:
            body["voice_id"] = voice_id
        if search_enabled is not None:
            body["search_enabled"] = search_enabled
        if provider is not None:
            body["provider"] = provider
        return self._request("POST", "/api/v0/call/update", json_body=body)

    def call_stop(self, session_id: str) -> dict[str, Any]:
        return self._request("POST", "/api/v0/call/stop", json_body={"session_id": session_id})

    def call_rating(
        self,
        session_id: str,
        *,
        feedback_type: str | None = None,
        feedback_tag: str | None = None,
        description: str | None = None,
        dismissed: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"session_id": session_id}
        if feedback_type is not None:
            body["feedback_type"] = feedback_type
        if feedback_tag is not None:
            body["feedback_tag"] = feedback_tag
        if description is not None:
            body["description"] = description
        if dismissed is not None:
            body["dismissed"] = dismissed
        return self._request("POST", "/api/v0/call/rating", json_body=body)
