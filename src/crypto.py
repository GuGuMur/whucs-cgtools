"""密码加密与哈希工具。"""

from __future__ import annotations

import base64
import hashlib
import json
import re

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

# 来自 /login/js/loginencode.js
SECRET_KEY = b"Client8Sess!06ID"


def encrypt_password(password: str) -> str:
    """AES-128-ECB + PKCS7，再 Base64；与平台登录页 JS 一致。"""
    if not isinstance(password, str):
        raise TypeError("password 必须是 str")
    cipher = AES.new(SECRET_KEY, AES.MODE_ECB)
    return base64.b64encode(cipher.encrypt(pad(password.encode("utf-8"), AES.block_size))).decode(
        "ascii"
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_notebook_bytes(nb: object) -> bytes:
    """notebook JSON 的规范化序列化，用作哈希与落盘基准。

    平台返回的 notebook 是 dict，格式差异（缩进/键顺序）不应造成假冲突。
    """
    text = json.dumps(nb, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.encode("utf-8")


def hash_notebook(nb: object) -> str:
    return sha256_bytes(canonical_notebook_bytes(nb))


def hash_file_bytes(data: bytes) -> str:
    return sha256_bytes(data)


_SAFE_SLUG = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")


def slugify(text: str, *, max_length: int = 40) -> str:
    """把实验标题变成安全的目录名，保留中文。"""
    slug = _SAFE_SLUG.sub("-", text.strip()).strip("-._")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) > max_length:
        slug = slug[:max_length].rstrip("-._")
    return slug or "guide"
