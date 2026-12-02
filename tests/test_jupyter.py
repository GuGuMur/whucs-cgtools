from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, unquote

import httpx2
import pytest

from src.crypto import hash_notebook
from src.errors import AuthError, EnvError, RemotePermissionError
from src.jupyter import JupyterClient, RemoteNotFound, is_excluded

CID = "cid0123456789abcdef"
NOTEBOOK = {
    "cells": [{"cell_type": "markdown", "metadata": {}, "source": ["# hi"]}],
    "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3"}},
    "nbformat": 4,
    "nbformat_minor": 4,
}
XSRF = "tok-123"


class FakeJupyter:
    def __init__(self) -> None:
        self.dirs = {"", "work", "work/sub"}
        self.files: dict[str, dict] = {
            "work/nb.ipynb": {"type": "notebook", "content": NOTEBOOK},
            "work/sub/data.txt": {"type": "file", "format": "text", "content": "你好\n"},
            "work/bin.dat": {
                "type": "file",
                "format": "base64",
                "content": base64.b64encode(b"\x00\x01\x02").decode(),
            },
            "work/secret.txt": {"type": "file", "format": "text", "content": "secret"},
            "work/down.txt": {"type": "file", "format": "text", "content": "down"},
        }
        self.writes: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self.kernels: list[dict] = []
        self.terminals: list[str] = []
        self.deleted_terminals: list[str] = []
        self.put_count = 0
        self.reject_first_write = False
        self.unauthorized = False

    def listing(self, directory: str) -> list[dict]:
        prefix = directory + "/" if directory else ""
        entries = []
        for name in sorted(self.dirs):
            if (
                name
                and name.startswith(prefix)
                and "/" not in name[len(prefix) :]
                and name != directory
            ):
                entries.append({"name": name[len(prefix) :], "type": "directory", "size": 0})
        for path in sorted(self.files):
            if path.startswith(prefix) and "/" not in path[len(prefix) :]:
                entries.append(
                    {"name": path[len(prefix) :], "type": self.files[path]["type"], "size": 1}
                )
        entries.append({"name": ".ipynb_checkpoints", "type": "directory", "size": 0})
        entries.append({"name": "skipme.txt", "type": "file", "size": 1})
        return entries

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = unquote(request.url.path)
        if path == f"/{CID}/notebooks/work/nb.ipynb":
            return httpx2.Response(
                200,
                headers=[("set-cookie", f"_xsrf={XSRF}; Path=/")],
                text="<html>notebook</html>",
            )
        if path == f"/{CID}/":
            return httpx2.Response(200, text="<html>tree</html>")
        if path == f"/{CID}/api/kernels":
            if request.method == "POST":
                body = json.loads(request.content)
                self.kernels.append(
                    {"id": "kernel-1", "name": body["name"], "execution_state": "idle"}
                )
                return httpx2.Response(201, json=self.kernels[-1])
            return httpx2.Response(200, json=self.kernels)
        if path.startswith(f"/{CID}/api/kernels/"):
            if request.method == "DELETE":
                self.kernels.clear()
                return httpx2.Response(204)
            return httpx2.Response(404, text="not found")
        if path == f"/{CID}/api/terminals":
            if request.method == "POST":
                name = str(len(self.terminals) + 1)
                self.terminals.append(name)
                return httpx2.Response(201, json={"name": name})
            return httpx2.Response(200, json=[{"name": n} for n in self.terminals])
        if path.startswith(f"/{CID}/api/terminals/"):
            if request.method == "DELETE":
                # 模拟平台 WAF 对 DELETE terminal 的 403 HTML
                self.deleted_terminals.append(path.rsplit("/", 1)[-1])
                return httpx2.Response(403, text="<html>您的访问请求可能对网站造成安全威胁</html>")
            return httpx2.Response(404, text="not found")
        prefix = f"/{CID}/api/contents"
        if not path.startswith(prefix):
            return httpx2.Response(404, text="not found")
        if self.unauthorized:
            return httpx2.Response(401, text="unauthorized")
        rel = path[len(prefix) :].lstrip("/")
        method = request.method
        if method == "GET":
            if rel == "work/secret.txt":
                return httpx2.Response(403, text="Permission denied")
            if rel == "work/down.txt":
                return httpx2.Response(502, text="Bad Gateway")
            if rel and rel not in self.files and rel not in self.dirs:
                return httpx2.Response(404, text="not found")
            if not rel or rel in self.dirs:
                content = self.listing(rel)
                if parse_qs(request.url.query.decode()).get("content") == ["0"]:
                    content = None
                return httpx2.Response(
                    200, text=json.dumps({"type": "directory", "content": content})
                )
            item = self.files[rel]
            body = {
                "type": item["type"],
                "format": item.get("format"),
                "content": None,
                "size": 1,
            }
            if parse_qs(request.url.query.decode()).get("content") != ["0"]:
                body["content"] = item["content"]
            return httpx2.Response(200, text=json.dumps(body))
        if method == "PUT":
            self.put_count += 1
            if self.reject_first_write and self.put_count == 1:
                return httpx2.Response(403, text="XSRF cookie not found")
            body = json.loads(request.content)
            token = request.headers.get("x-xsrftoken")
            if token is None:
                return httpx2.Response(403, text="XSRF cookie not found")
            assert token == XSRF
            if body.get("type") == "directory":
                if rel in self.dirs:
                    return httpx2.Response(400, text="File already exists: " + rel)
                self.dirs.add(rel)
                return httpx2.Response(201, text="{}")
            self.files[rel] = {
                "type": body["type"],
                "format": body.get("format"),
                "content": body.get("content"),
            }
            self.writes.append((rel, body))
            return httpx2.Response(201, text="{}")
        if method == "DELETE":
            if request.headers.get("x-xsrftoken") != XSRF:
                return httpx2.Response(403, text="XSRF cookie not found")
            self.files.pop(rel, None)
            self.deleted.append(rel)
            return httpx2.Response(204)
        return httpx2.Response(405, text="method not allowed")


@pytest.fixture()
def jupyter(make_http):
    fake = FakeJupyter()
    http = make_http(fake.handler, base_url="https://cg.test")
    return fake, JupyterClient(http, CID, "work/nb.ipynb")


def test_list_tree_with_excludes(jupyter):
    _fake, client = jupyter
    tree = client.list_tree("work", excludes=[".ipynb_checkpoints/**", "skipme.txt"])
    assert set(tree) == {"nb.ipynb", "sub/data.txt", "bin.dat", "secret.txt", "down.txt"}
    assert tree["nb.ipynb"].kind == "notebook"
    assert is_excluded("sub/.ipynb_checkpoints/x", [".ipynb_checkpoints/**"]) is False
    assert is_excluded(".ipynb_checkpoints", [".ipynb_checkpoints/**"])


def test_read_notebook_text_and_binary(jupyter):
    _fake, client = jupyter
    nb = client.read("work/nb.ipynb")
    assert nb.kind == "notebook"
    assert nb.content_hash == hash_notebook(NOTEBOOK)

    text = client.read("work/sub/data.txt")
    assert text.payload == "你好\n"
    assert text.fmt == "text"

    binary = client.read("work/bin.dat")
    assert binary.payload == b"\x00\x01\x02"
    assert binary.fmt == "base64"


def test_permission_and_gateway_errors(jupyter):
    _fake, client = jupyter
    with pytest.raises(RemotePermissionError, match="不可读/不可写"):
        client.read("work/secret.txt")
    with pytest.raises(EnvError, match="过期"):
        client.read("work/down.txt")
    with pytest.raises(RemoteNotFound):
        client.read("work/nope.txt")


def test_write_sets_xsrf_and_body(jupyter):
    fake, client = jupyter
    client.write("work/new.txt", "file", "hello")
    rel, body = fake.writes[-1]
    assert rel == "work/new.txt"
    assert body == {"type": "file", "format": "text", "content": "hello"}

    client.write("work/new.bin", "file", b"\x00\xff")
    rel, body = fake.writes[-1]
    assert body["format"] == "base64"
    assert base64.b64decode(body["content"]) == b"\x00\xff"

    client.write("work/new.ipynb", "notebook", NOTEBOOK)
    rel, body = fake.writes[-1]
    assert body["type"] == "notebook"
    assert body["content"] == NOTEBOOK


def test_write_retries_after_xsrf_rejection(jupyter):
    fake, client = jupyter
    fake.reject_first_write = True
    client.write("work/a.txt", "file", "x")
    assert fake.put_count == 2
    assert fake.writes[-1][0] == "work/a.txt"


def test_ensure_dir_is_idempotent(jupyter):
    fake, client = jupyter
    client.ensure_dir("work/newdir/nested")
    assert "work/newdir" in fake.dirs
    assert "work/newdir/nested" in fake.dirs
    client.ensure_dir("work/newdir")


def test_delete_idempotent(jupyter):
    fake, client = jupyter
    client.delete("work/sub/data.txt")
    assert "work/sub/data.txt" in fake.deleted
    client.delete("work/sub/data.txt")


def test_notebook_url(jupyter):
    _fake, client = jupyter
    assert client.notebook_url() == f"https://cg.test/{CID}/notebooks/work/nb.ipynb"


def test_401_maps_to_auth_error(jupyter):
    fake, client = jupyter
    fake.unauthorized = True
    with pytest.raises(AuthError):
        client.list_dir("work")


def test_kernel_api(jupyter):
    fake, client = jupyter
    assert client.kernel_name() == "python3"
    payload = client.create_kernel("python3")
    assert payload["id"] == "kernel-1"
    assert fake.kernels[0]["name"] == "python3"
    assert [item["id"] for item in client.list_kernels()] == ["kernel-1"]
    url = client.channels_url("kernel-1", "sess")
    assert url.startswith(f"wss://cg.test/{CID}/api/kernels/kernel-1/channels?session_id=sess")
    client.delete_kernel("kernel-1")
    assert fake.kernels == []


def test_terminal_api_and_waf_403(jupyter):
    fake, client = jupyter
    payload = client.create_terminal()
    assert payload["name"] == "1"
    assert [item["name"] for item in client.list_terminals()] == ["1"]
    # 平台 WAF 会回 403 HTML，但实际已删除；客户端应容忍
    client.delete_terminal("1")
    assert fake.deleted_terminals == ["1"]
    assert client.terminal_url("1").startswith(f"wss://cg.test/{CID}/terminals/websocket/1")
