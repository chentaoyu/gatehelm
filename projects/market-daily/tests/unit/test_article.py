"""检查投稿校验：合格稿件能通过，常见错误会被拒绝。"""
import copy
import json

import pytest
from tools.render_article import Invalid, display_number, parse, render

GOOD = {
    "kind": "article", "author_id": "gh-1", "slug": "sample-note", "date": "2026-12-24", "session": "15:30",
    "headline": "示例标题", "summary": "示例摘要", "sources": [["示例来源", "https://example.com/a"]],
    "source_data": {"1": {"note": "示例口径"}}, "events": [["1", "小标题", "正文", 1]],
    "charts": [{"type": "bars", "title": "示例图", "unit": "%", "series": ["甲"], "rows": [["一", 1.5], ["二", None]], "refs": [1]}],
}


def check(**change):
    return parse(json.dumps({**copy.deepcopy(GOOD), **change}, ensure_ascii=False))


def test_valid_article_renders_every_layout():
    doc = check()
    for layout in ("feature", "dashboard", "brief", "evidence"):
        page = render(doc, "示例作者", layout)
        assert "示例标题" in page and "https://example.com/a" in page


@pytest.mark.parametrize(("change", "reason"), [
    ({"kind": "daily"}, "仅接受研究文章"),
    ({"kind": None}, "仅接受研究文章"),
    ({"author_id": "codex"}, "gh-申请编号"),
    ({"author_id": "gh-0"}, "gh-申请编号"),
    ({"author_id": None}, "gh-申请编号"),
    ({"slug": "Bad Slug"}, "slug"),
    ({"date": "2026/12/24"}, "资料截止日期"),
    ({"unknown": 1}, "未知字段"),
    ({"events": []}, "需要正文与引用"),
    ({"events": [["1", "小标题", "正文", 2]]}, "来源编号错误"),
    ({"sources": [["来源", "http://example.com"]]}, "公开 HTTPS 地址"),
    ({"sources": [["来源", "https://user:pw@example.com"]]}, "公开 HTTPS 地址"),
    ({"charts": [{**GOOD["charts"][0], "rows": [["一", None]]}]}, "至少需要一个有效数值"),
    ({"charts": [{**GOOD["charts"][0], "refs": [9]}]}, "来源编号"),
], ids=["日报", "没有类型", "作者不是编号", "作者编号为零", "没有作者", "slug", "日期格式", "未知字段", "没有正文", "引用越界", "非HTTPS", "地址含密码",
        "图表无数据", "图表引用越界"])
def test_invalid_article_is_rejected(change, reason):
    """核对拒绝原因，避免因为别的错误而误判为通过。"""
    with pytest.raises(Invalid, match=reason):
        check(**change)


def test_impossible_date_is_rejected():
    with pytest.raises(ValueError, match="month"):
        check(date="2026-13-01")


def test_text_is_escaped():
    page = render(check(headline="<script>alert(1)</script>"), "作者", "feature")
    assert "<script>alert(1)</script>" not in page


@pytest.mark.parametrize(("value", "digits", "expected"), [(None, 2, "—"), (0, 2, "0"), (1.50, 2, "1.5"), (100, 0, "100")])
def test_display_number(value, digits, expected):
    assert display_number(value, digits) == expected
