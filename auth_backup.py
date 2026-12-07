"""Password-encrypted, app-only authentication backups."""

import base64
import json
import os
import re
from datetime import datetime
from types import SimpleNamespace

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .exam_contract import cookie_jar
from .official_qr import AuthFlowError, verified_state_from


MAGIC = b"IMAU ExamSync authentication backup v1\x00"
MAX_UPLOAD = 90_000
IDENTITY = re.compile(r"[0-9a-f]{64}")


def application_state(source):
    """Keep matching cookies and rebuild all request headers from the fixed contract."""
    try:
        captured = source["captured_at"]
        if not datetime.fromisoformat(captured).tzinfo:
            raise ValueError
        state = verified_state_from(SimpleNamespace(cookies=SimpleNamespace(jar=cookie_jar(source["storage"]))))
        state["captured_at"] = captured
        identity = source.get("account_fingerprint")
        if identity:
            if not IDENTITY.fullmatch(identity):
                raise ValueError
            state["account_fingerprint"] = identity
        return state
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
        raise AuthFlowError("认证备份中的应用会话格式无效。") from None


def cipher(password, salt):
    if not isinstance(password, str) or not 12 <= len(password) <= 256:
        raise AuthFlowError("备份口令须为 12 至 256 个字符。")
    key = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())
    return AESGCM(key)


def seal(state, password):
    state = application_state(state)
    if not state.get("account_fingerprint"):
        raise AuthFlowError("当前会话尚未确认账号身份，无法导出。")
    salt, nonce = os.urandom(16), os.urandom(12)
    body = json.dumps(state, separators=(",", ":")).encode()
    packet = MAGIC + salt + nonce + cipher(password, salt).encrypt(nonce, body, MAGIC)
    if len(packet) > MAX_UPLOAD * 3 // 4:
        raise AuthFlowError("认证备份过大。")
    return base64.b64encode(packet).decode("ascii")


def unseal(encoded, password):
    try:
        if not isinstance(encoded, str) or len(encoded) > MAX_UPLOAD:
            raise ValueError
        packet = base64.b64decode(encoded, validate=True)
        if not packet.startswith(MAGIC) or len(packet) < len(MAGIC) + 44:
            raise ValueError
        salt, nonce, body = packet[len(MAGIC):][:16], packet[len(MAGIC)+16:][:12], packet[len(MAGIC)+28:]
        state = application_state(json.loads(cipher(password, salt).decrypt(nonce, body, MAGIC)))
        if not state.get("account_fingerprint"):
            raise ValueError
        return state
    except (InvalidTag, UnicodeError, ValueError, TypeError):
        raise AuthFlowError("备份格式错误、已损坏或口令不正确。") from None
