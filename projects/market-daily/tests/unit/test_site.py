"""检查发布内容：索引里的每一期都能打开，信息前后一致。"""
import html
import json
import re
from pathlib import Path
from urllib.parse import unquote

import pytest
from tools import render_article

ROOT = Path(render_article.__file__).parents[1]
REPORTS = json.loads((ROOT / "reports.json").read_text(encoding="utf-8"))


def test_index_has_reports_with_unique_ids():
    ids = [r["id"] for r in REPORTS]
    assert ids and len(ids) == len(set(ids))


@pytest.mark.parametrize("field", ["url", "thumbnail"])
def test_every_linked_file_exists(field):
    missing = [r["id"] for r in REPORTS if not r.get(field) or not (ROOT / unquote(r[field].split("?")[0])).is_file()]
    assert missing == []


def test_links_point_to_their_own_report():
    """链接指向另一篇现存的文章也算错误。"""
    wrong = [r["id"] for r in REPORTS if unquote(r["url"]) != "reports/" + r["path"]]
    assert wrong == []
    assert len({r["url"] for r in REPORTS}) == len(REPORTS)


def test_page_shows_the_indexed_headline():
    wrong = [r["id"] for r in REPORTS
             if r["headline"] not in html.unescape((ROOT / unquote(r["url"])).read_text(encoding="utf-8"))]
    assert wrong == []


def test_thumbnail_belongs_to_report():
    wrong = [r["id"] for r in REPORTS if r["thumbnail"].split("?")[0] != f"thumbnails/{r['id']}.jpg"]
    assert wrong == []


def test_dates_match_paths():
    wrong = []
    for r in REPORTS:
        found = re.match(r"(\d{4})年/(\d{1,2})月/(\d{1,2})日/", r["path"])
        if found and "{}-{:02}-{:02}".format(*map(int, found.groups())) != r["date"]:
            wrong.append((r["id"], r["date"], r["path"]))
    assert wrong == []


def test_pages_are_complete_html():
    broken = [r["id"] for r in REPORTS if not (ROOT / unquote(r["url"])).read_text(encoding="utf-8").rstrip().lower().endswith("</html>")]
    assert broken == []
