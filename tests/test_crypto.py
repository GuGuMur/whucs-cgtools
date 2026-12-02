from __future__ import annotations

import base64

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from src.crypto import (
    SECRET_KEY,
    canonical_notebook_bytes,
    encrypt_password,
    hash_notebook,
    slugify,
)


def test_encrypt_password_known_vector():
    # 由 openssl enc -aes-128-ecb 独立生成
    assert encrypt_password("hunter2") == "pbUJD4xW5EcbXNi7+sbm0g=="


def test_encrypt_password_roundtrip():
    for password in ["", "a", "密码123", "x" * 16, "y" * 17]:
        raw = base64.b64decode(encrypt_password(password))
        assert len(raw) % 16 == 0
        cipher = AES.new(SECRET_KEY, AES.MODE_ECB)
        assert unpad(cipher.decrypt(raw), 16).decode("utf-8") == password


def test_canonical_notebook_hash_ignores_key_order():
    left = {"nbformat": 4, "cells": [{"source": ["a"], "cell_type": "markdown"}]}
    right = {"cells": [{"cell_type": "markdown", "source": ["a"]}], "nbformat": 4}
    assert canonical_notebook_bytes(left) == canonical_notebook_bytes(right)
    assert hash_notebook(left) == hash_notebook(right)
    assert hash_notebook(left) != hash_notebook({"nbformat": 4, "cells": []})


def test_slugify_keeps_chinese_and_sanitizes():
    assert slugify("KNN-介绍") == "KNN-介绍"
    assert slugify("验证01/KNN 算法") == "验证01-KNN-算法"
    assert slugify("  ") == "guide"
    assert len(slugify("x" * 100)) == 40
