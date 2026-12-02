"""课程 / 作业 / 实验（guide）/ 实验容器的发现与解析。

页面来自服务端 JSP，结构不稳定；解析集中在纯函数里，便于用
``tests/fixtures/*.html`` 做离线回归测试。
"""

from __future__ import annotations

import html as html_module
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlparse

from .errors import AuthError, EnvError, PlatformError
from .http import HttpClient

_TAG_RE = re.compile(r"<[^>]+>")
_ANCHOR_RE = re.compile(
    r"<a\b[^>]*?\bhref\s*=\s*([\"'])(.*?)\1[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_NUMBER_PREFIX = re.compile(r"^\s*\d+\s*")
_GENERIC_GUIDE_TEXTS = {"开始实验", "进入实验环境", "实验报告", "查看实验", ""}


@dataclass(frozen=True)
class Course:
    course_id: int
    name: str


@dataclass(frozen=True)
class Assignment:
    assign_id: int
    title: str


@dataclass(frozen=True)
class Guide:
    assign_id: int
    guide_id: int
    title: str


@dataclass(frozen=True)
class Material:
    name: str
    remote_filename: str


@dataclass(frozen=True)
class GuidePage:
    title: str | None
    env_param: str | None
    materials: tuple[Material, ...] = ()


@dataclass(frozen=True)
class Environment:
    container: str | None
    notebook: str | None
    jupyter_url: str | None
    load_params: str | None = None
    ssh_params: str | None = None

    @property
    def ready(self) -> bool:
        return bool(self.container and self.notebook)


def _strip_tags(fragment: str) -> str:
    text = _TAG_RE.sub(" ", fragment)
    text = html_module.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _anchors(page: str) -> Iterable[tuple[str, str]]:
    for match in _ANCHOR_RE.finditer(page):
        href = html_module.unescape(match.group(2)).strip()
        yield href, _strip_tags(match.group(3))


def _query_int(href: str, key: str) -> int | None:
    match = re.search(rf"[?&]{key}=(\d+)", href)
    return int(match.group(1)) if match else None


def _has_query(href: str, key: str) -> bool:
    return re.search(rf"[?&]{key}=", href) is not None


def _looks_like_login(page: str, final_url: str | None = None) -> bool:
    if final_url and ("loginproc" in final_url or "login.jsp" in final_url):
        return True
    return (
        "请输入学号" in page
        or "loginproc.jsp" in page
        and "验证码" in page
        and "courselist" not in page
    )


def parse_courses(page: str) -> list[Course]:
    seen: dict[int, Course] = {}
    for href, text in _anchors(page):
        course_id = _query_int(href, "courseID")
        if course_id is None or "courselist.jsp" not in href:
            continue
        name = text or f"course-{course_id}"
        seen.setdefault(course_id, Course(course_id=course_id, name=name))
    return list(seen.values())


def parse_assignments(page: str) -> list[Assignment]:
    seen: dict[int, Assignment] = {}
    for href, text in _anchors(page):
        assign_id = _query_int(href, "assignID")
        if assign_id is None or _has_query(href, "guideID"):
            continue
        title = _NUMBER_PREFIX.sub("", text).strip() or f"assignment-{assign_id}"
        seen.setdefault(assign_id, Assignment(assign_id=assign_id, title=title))
    return list(seen.values())


def parse_guides(page: str, assign_id: int) -> list[Guide]:
    """解析实验列表。

    同一页里 ``doexpJupyter.jsp?guideID=...`` 的按钮文字是“开始实验”，
    实验标题只出现在侧栏 ``index.jsp?assignID=...&guideID=...`` 链接里，
    因此优先解析后者，避免把按钮文案当成标题。
    """
    seen: dict[int, Guide] = {}
    fallback: dict[int, str] = {}
    for href, text in _anchors(page):
        if _query_int(href, "assignID") != assign_id:
            continue
        guide_id = _query_int(href, "guideID")
        if guide_id is None:
            continue
        title = _NUMBER_PREFIX.sub("", text).strip()
        if "index.jsp" in href:
            seen.setdefault(
                guide_id,
                Guide(
                    assign_id=assign_id,
                    guide_id=guide_id,
                    title=title or f"guide-{guide_id}",
                ),
            )
        elif title and title not in _GENERIC_GUIDE_TEXTS and guide_id not in fallback:
            fallback[guide_id] = title
    for guide_id, title in fallback.items():
        if guide_id not in seen:
            seen[guide_id] = Guide(assign_id=assign_id, guide_id=guide_id, title=title)
    return list(seen.values())


def parse_guide_page(page: str) -> GuidePage:
    title_match = re.search(r"document\.title\s*=\s*'([^']*)'", page)
    if not title_match:
        title_match = re.search(r"<title>(.*?)</title>", page, re.IGNORECASE | re.DOTALL)
    title = html_module.unescape(title_match.group(1)).strip() if title_match else None

    env_match = re.search(r"envParam\s*:\s*'([^']+)'", page)
    env_param = env_match.group(1) if env_match else None

    materials: list[Material] = []
    seen: set[str] = set()
    for match in re.finditer(r"/downloadFile\?filename=([^&\"']+)&(?:amp;)?name=([^\"&']+)", page):
        remote = html_module.unescape(match.group(1))
        name = unquote(html_module.unescape(match.group(2)))
        if name in seen:
            continue
        seen.add(name)
        materials.append(Material(name=name, remote_filename=remote))

    return GuidePage(title=title, env_param=env_param, materials=tuple(materials))


def parse_environment(page: str) -> Environment:
    hidden = re.search(r"name=[\"']containerName[\"'][^>]*value=[\"']([^\"']+)[\"']", page)
    if not hidden:
        hidden = re.search(r"value=[\"']([^\"']+)[\"'][^>]*name=[\"']containerName[\"']", page)
    container = hidden.group(1) if hidden else None

    if container is None:
        # 从 iframe 的 /<cid>/notebooks/... 推断
        inferred = re.search(r"/([0-9a-f]{16,})/notebooks/", page)
        if inferred:
            container = inferred.group(1)

    notebook = None
    jupyter_url = None
    url_match = re.search(r"jupyterURL\s*=\s*[^;]*?//[^/\"']+(/[^\"';]+)", page)
    if url_match:
        path = url_match.group(1)
        notebook_match = re.search(r"/notebooks/([^\"'?#]+)", path)
        if notebook_match:
            notebook = unquote(notebook_match.group(1))
            jupyter_url = path

    if notebook is None and container:
        iframe = re.search(rf"/{re.escape(container)}/notebooks/([^\"'?#]+)", page)
        if iframe:
            notebook = unquote(iframe.group(1))

    load_params_match = re.search(r"loadparams=([^&\"']+)", page)
    ssh_params_match = re.search(r"sshParams=([^&\"']+)", page)

    return Environment(
        container=container,
        notebook=notebook,
        jupyter_url=html_module.unescape(jupyter_url) if jupyter_url else None,
        load_params=html_module.unescape(load_params_match.group(1)) if load_params_match else None,
        ssh_params=html_module.unescape(ssh_params_match.group(1)) if ssh_params_match else None,
    )


class PlatformClient:
    """平台页面级 API（非 Jupyter）。"""

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    # -- 发现 ----------------------------------------------------
    def courses(self) -> list[Course]:
        response = self.http.get("/courselist.jsp")
        self._ensure_ok(response, "课程列表")
        return parse_courses(response.text)

    def assignments(self, course_id: int) -> list[Assignment]:
        response = self.http.get(f"/exp/index.jsp?courseID={course_id}")
        self._ensure_ok(response, f"课程 {course_id} 的作业列表")
        return parse_assignments(response.text)

    def guides(self, assign_id: int) -> list[tuple[Assignment, list[Guide]]]:
        response = self.http.get(f"/exp/index.jsp?assignID={assign_id}")
        self._ensure_ok(response, f"作业 {assign_id} 的实验列表")
        page = response.text
        assignment = Assignment(
            assign_id=assign_id, title=_assignment_title(page) or str(assign_id)
        )
        return [(assignment, parse_guides(page, assign_id))]

    def guide(self, assign_id: int, guide_id: int) -> GuidePage:
        response = self.http.get(
            f"/exp/doexpJupyter.jsp?guideID={guide_id}&assignID={assign_id}",
            timeout=60,
        )
        self._ensure_ok(response, f"实验 {guide_id} 的入口页")
        return parse_guide_page(response.text)

    def load_environment(
        self,
        env_param: str,
        *,
        tries: int = 12,
        interval: float = 2.0,
        referer_guide: tuple[int, int] | None = None,
    ) -> Environment:
        """POST loadJupyterEnv.jsp 并轮询，直到拿到 container + notebook。"""
        referer = self.http.base_url + "/exp/index.jsp"
        if referer_guide:
            assign_id, guide_id = referer_guide
            referer = (
                f"{self.http.base_url}/exp/doexpJupyter.jsp?guideID={guide_id}&assignID={assign_id}"
            )
        last: Environment | None = None
        for attempt in range(1, tries + 1):
            response = self.http.post(
                "/exp/loadJupyterEnv.jsp",
                data={"envParam": env_param, "fixenv": "true", "containerOp": "0"},
                headers={"Referer": referer},
                timeout=120,
            )
            self._ensure_ok(response, "启动实验容器")
            last = parse_environment(response.text)
            if last.ready:
                return last
            if attempt < tries:
                time.sleep(interval)
        raise EnvError(
            "实验容器未能在预期时间内启动（页面一直处于加载状态）。"
            "请稍后重试，或在浏览器里打开该实验确认平台状态。"
            f"最后一次解析结果：container={last.container if last else None}"
        )

    # -- 数据 ----------------------------------------------------
    def download_material(self, material: Material) -> bytes:
        path = (
            "/downloadFile?filename="
            + quote(material.remote_filename, safe="")
            + "&name="
            + quote(material.name, safe="")
        )
        response = self.http.get(path, timeout=180)
        if response.status_code != 200:
            raise PlatformError(f"下载 {material.name} 失败：HTTP {response.status_code}")
        content_type = (response.headers.get("content-type") or "").lower()
        if "text/html" in content_type:
            raise PlatformError(
                f"下载 {material.name} 得到的是 HTML 页面，可能是会话失效或链接过期"
            )
        if not response.content:
            raise PlatformError(f"下载 {material.name} 得到空文件")
        return response.content

    def load_data(self, load_params: str) -> str:
        # 页面先展示确认框，真正的载入是 POST 这个表单（doLoadData=true）。
        response = self.http.post(
            "/exp/doexpLoadData.jsp",
            data={
                "loadparams": load_params,
                "doLoadData": "true",
                "loadAnswer": "false",
            },
            timeout=180,
        )
        self._ensure_ok(response, "把课程数据载入容器")
        return response.text

    # -- 工具 ----------------------------------------------------
    @staticmethod
    def notebook_url(base_url: str, container: str, notebook: str) -> str:
        return f"{base_url.rstrip('/')}/{container}/notebooks/{quote(notebook, safe='/')}"

    @staticmethod
    def _ensure_ok(response, what: str) -> None:
        if _looks_like_login(response.text or "", str(response.url)):
            raise AuthError(f"访问{what}时被重定向到登录页，请先运行 whucs login")
        if response.status_code != 200:
            raise PlatformError(f"获取{what}失败：HTTP {response.status_code}")


def _assignment_title(page: str) -> str | None:
    match = re.search(r'<h5 class="panel-title">\s*(.*?)\s*</h5>', page, re.DOTALL)
    if match:
        title = _strip_tags(match.group(1))
        if title:
            return title
    match = re.search(r'<h4 class="modal-title"[^>]*>(.*?)</h4>', page, re.DOTALL)
    return _strip_tags(match.group(1)) if match else None


def parse_notebook_link(page: str) -> str | None:
    """从入口页/环境页提取 notebook 路径（供调试与测试使用）。"""
    match = re.search(r"/notebooks/([^\"'?#]+)", page)
    return unquote(match.group(1)) if match else None


def host_of(url: str) -> str:
    return urlparse(url).netloc
