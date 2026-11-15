"""DeepSeek Android app request-body encryption (RSA-OAEP-SHA256 + AES-128-CBC)."""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from cryptography.hazmat.primitives import hashes, padding as sym_padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# Extracted from com.deepseek.chat v2.8.0 (defpackage/o0a.java:81)
APP_RSA_PUBLIC_KEY_B64 = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA0RLAhx1TOJhAQBHS1LHX"
    "lnkfOg86O+uhsmKWNNkmugVrRqO6cl13SnjBs2otRYZGJd50xpBG4We2i6/oCJCw"
    "xA/49YZfIwaeDmTx+WBIN7qrwhwP7vGCi6Osesmn/Ddgdye6mifYkRpRMonQjGY6"
    "VPaUMTw1jjOAIKph5YZn0bDVmGLvs5eH6CoQYHM5/Z1Nfhj36VL28eZi3elJHoz/"
    "L6Tzi2wY1rCYqYHfepq3Ysy8y5Y5BeFJXN60RYLlbs+MRC+2kyJqcfApUnn1O/W2"
    "om9dhxc6Rc5dqas1YB4X4CWCttrKk/suhpIx9zpQY9kqtotbe5zweYaKv0rCVeqx"
    "8wIDAQAB"
)

# Endpoints requiring x-request-encryption-key + AES-CBC body (defpackage/b99.java:9)
ENCRYPTED_ENDPOINTS = frozenset({
    "/api/v0/users/create_sms_verification_code",
    "/api/v0/users/create_email_verification_code",
    "/api/v0/users/login_by_mobile_sms",
    "/api/v0/users/login",
    "/api/v0/users/register_by_mobile",
    "/api/v0/users/register",
    "/api/v0/users/check_sms_code",
    "/api/v0/users/check_email_code",
    "/api/v0/users/mobile_reset_password",
    "/api/v0/users/email_reset_password",
    "/api/v0/users/rebind_mobile/finish",
    "/api/v0/users/oauth/wechat/mobile_verification",
})

_PUBLIC_KEY = serialization.load_der_public_key(base64.b64decode(APP_RSA_PUBLIC_KEY_B64))


def encrypt_request_body(payload: dict[str, Any] | bytes | str) -> tuple[str, bytes]:
    """Return (x-request-encryption-key header value, AES-128-CBC encrypted body)."""
    if isinstance(payload, dict):
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = payload

    key = os.urandom(16)
    iv = os.urandom(16)

    enc_key = _PUBLIC_KEY.encrypt(
        key + iv,
        asym_padding.OAEP(
            mgf=asym_padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    enc_key_b64 = base64.b64encode(enc_key).decode("ascii")

    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()

    return enc_key_b64, ciphertext
