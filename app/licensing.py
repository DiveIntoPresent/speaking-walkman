"""Offline Ed25519 signed-document verification for public release manifests.

This module never creates or stores private keys; it only verifies signed JSON
envelopes (such as updates.json) against embedded Ed25519 public keys.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PRODUCT = "speaking-audio-maker"
MAJOR = 1
SCHEMA = 1
SIGNING_DOMAIN = b"speaking-audio-maker:signed-document:v1\x00"
MAX_TOKEN_LENGTH = 8192
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+\Z")


class LicenseError(ValueError):
    """Safe user-facing verification error for malformed or untrusted signatures."""


SignatureError = LicenseError


def b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def b64decode(value: str, *, maximum: int = MAX_TOKEN_LENGTH) -> bytes:
    if not isinstance(value, str) or not value or len(value) > maximum or not _BASE64URL.fullmatch(value):
        raise LicenseError("签名资料编码格式不正确。")
    try:
        data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise LicenseError("签名资料编码格式不正确。") from None
    if b64encode(data) != value:
        raise LicenseError("签名资料编码不规范。")
    return data


def canonical_bytes(payload: dict) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise LicenseError("签名资料格式不正确。") from None


def signature_message(payload: dict) -> bytes:
    return SIGNING_DOMAIN + canonical_bytes(payload)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LicenseError("签名资料包含重复字段。")
        result[key] = value
    return result


def _keys(trusted_keys: Mapping[str, str]) -> dict[str, Ed25519PublicKey]:
    if not isinstance(trusted_keys, Mapping):
        raise ValueError("更新验签公钥配置不正确。")
    result = {}
    for key_id, encoded in trusted_keys.items():
        if not isinstance(key_id, str) or not _IDENTIFIER.fullmatch(key_id):
            raise ValueError("更新验签公钥标识不正确。")
        try:
            raw = b64decode(encoded, maximum=64)
            result[key_id] = Ed25519PublicKey.from_public_bytes(raw)
        except (LicenseError, ValueError, TypeError):
            raise ValueError("更新验签公钥配置不正确。") from None
    return result


def verify_signed_document(document: dict, trusted_keys: Mapping[str, str], *,
                           expected_purpose: str) -> dict:
    """Verify a signed envelope; callers also validate purpose-specific payload fields.

    Envelope: {key_id, payload, signature}; payload must bind schema, purpose,
    product and major.
    """
    keys = _keys(trusted_keys)
    if not isinstance(document, dict) or set(document) != {"key_id", "payload", "signature"}:
        raise LicenseError("签名资料格式不正确。")
    key_id, payload = document.get("key_id"), document.get("payload")
    if not isinstance(key_id, str) or key_id not in keys:
        raise LicenseError("此清单使用了当前软件不信任的签发密钥。")
    if not isinstance(payload, dict) or len(canonical_bytes(payload)) > 1_000_000:
        raise LicenseError("签名资料格式不正确。")
    try:
        signature = b64decode(document.get("signature"), maximum=128)
        keys[key_id].verify(signature, signature_message(payload))
    except (InvalidSignature, ValueError, TypeError, LicenseError):
        raise LicenseError("数字签名无效，文件可能被篡改。") from None
    if type(payload.get("schema")) is not int or payload["schema"] != SCHEMA:
        raise LicenseError("此签名清单格式版本不受支持。")
    if payload.get("purpose") != expected_purpose:
        raise LicenseError("签名资料用途不符。")
    if payload.get("product") != PRODUCT:
        raise LicenseError("此签名清单不属于口语随身听制作器。")
    if type(payload.get("major")) is not int or payload["major"] != MAJOR:
        raise LicenseError("此签名清单不适用于当前软件的大版本。")
    return dict(payload)
