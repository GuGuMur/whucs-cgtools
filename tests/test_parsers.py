from __future__ import annotations

from pathlib import Path

from src.platform import (
    Environment,
    Material,
    PlatformClient,
    parse_assignments,
    parse_courses,
    parse_environment,
    parse_guide_page,
    parse_guides,
    parse_notebook_link,
)

FIXTURES = Path(__file__).parent / "fixtures"


def read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_courses():
    courses = parse_courses(read("courselist.html"))
    ids = [c.course_id for c in courses]
    assert ids[0] == 6
    assert 21 in ids
    assert len(ids) == len(set(ids))
    names = {c.course_id: c.name for c in courses}
    assert names[21] == "机器学习"


def test_parse_assignments():
    assignments = parse_assignments(read("ml_exp.html"))
    assert [(a.assign_id, a.title) for a in assignments] == [(902, "实验一熟悉希冀平台（KNN）")]


def test_parse_guides_prefers_sidebar_titles():
    guides = parse_guides(read("ml_exp.html"), 902)
    by_id = {g.guide_id: g.title for g in guides}
    assert len(guides) == 9
    assert by_id[2211] == "KNN-介绍"
    assert by_id[313] == "验证01-KNN算法及实现"
    assert "开始实验" not in by_id.values()


def test_parse_guides_falls_back_to_buttons():
    page = """
    <a href="doexpJupyter.jsp?guideID=7&assignID=1">开始实验</a>
    <a href="doexpJupyter.jsp?guideID=8&assignID=1">某个实验</a>
    """
    guides = parse_guides(page, 1)
    assert [(g.guide_id, g.title) for g in guides] == [(8, "某个实验")]


def test_parse_guide_page():
    page = parse_guide_page(read("jupyter_entry.html"))
    assert page.title == "KNN-介绍"
    assert page.env_param == "demo-env-param"
    assert page.materials == (Material(name="kNN_basic.tgz", remote_filename="demo-material"),)


def test_parse_environment():
    env = parse_environment(read("env.html"))
    assert isinstance(env, Environment)
    assert env.ready
    assert env.container == "11112222333344445555666677778888"
    assert env.notebook == "work/kNN__.ipynb"
    assert env.load_params == "demo-load-params"
    assert env.ssh_params == "demo-ssh-params"


def test_parse_environment_loading_page_is_not_ready():
    env = parse_environment("<html><body>加载中，请稍候...</body></html>")
    assert not env.ready
    assert env.container is None


def test_parse_environment_infers_container_from_iframe():
    page = '<iframe src="https://host/0123456789abcdef0123456789abcdef/notebooks/a.ipynb"></iframe>'
    env = parse_environment(page)
    assert env.container == "0123456789abcdef0123456789abcdef"
    assert env.notebook == "a.ipynb"


def test_notebook_link_and_url():
    assert parse_notebook_link(read("env.html")) == "work/kNN__.ipynb"
    url = PlatformClient.notebook_url("https://host", "cid", "work/a b.ipynb")
    assert url == "https://host/cid/notebooks/work/a%20b.ipynb"


def test_html_escaped_ampersand_in_links():
    page = (
        '<a href="index.jsp?assignID=9&amp;guideID=10">1 实验 A</a>'
        '<a href="/downloadFile?filename=abc&amp;name=x.tgz">x</a>'
    )
    guides = parse_guides(page, 9)
    assert [(g.guide_id, g.title) for g in guides] == [(10, "实验 A")]
    materials = parse_guide_page(page).materials
    assert materials == (Material(name="x.tgz", remote_filename="abc"),)
