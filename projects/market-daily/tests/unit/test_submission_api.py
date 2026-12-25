"""检查首页使用的投稿接口。收件箱在临时目录，不访问网络和正式数据。"""
import copy
import json
import secrets
import sqlite3

import pytest
from submissions.app import create_app

ARTICLE = {
    "kind": "article", "slug": "sample-note", "date": "2026-12-01", "session": "15:30", "headline": "示例标题", "summary": "示例摘要",
    "sources": [["示例来源", "https://example.com/a"]], "source_data": {"1": {"note": "示例口径"}}, "events": [["1", "小标题", "正文", 1]],
}
PAYLOAD = {"author": "示例作者", "email": "", "consent": True, "article": ARTICLE}


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"salt": secrets.token_hex(16), "verifier": secrets.token_hex(32), "signing_key": secrets.token_hex(32)}))
    monkeypatch.setenv("MARKET_SUBMISSIONS_ORIGIN", "http://localhost")
    monkeypatch.setenv("MARKET_SUBMISSIONS_DATA", str(tmp_path / "state"))
    monkeypatch.setenv("MARKET_SUBMISSIONS_AUTH", str(auth))
    monkeypatch.setenv("MARKET_REPORTS_INDEX", str(tmp_path / "reports.json"))
    client = create_app().test_client()

    class Inbox:
        def post(self, payload, key=None):
            return client.post("/api/submissions", json=payload, headers={"Idempotency-Key": key or secrets.token_hex(16)})

        def rows(self):
            with sqlite3.connect(tmp_path / "state" / "inbox.sqlite3") as db:
                return db.execute("SELECT title, author, body FROM submissions").fetchall()
    return Inbox()


def changed(article=None, **change):
    out = {**copy.deepcopy(PAYLOAD), **change}
    out["article"].update(article or {})
    return out


def test_valid_submission_is_saved(inbox):
    r = inbox.post(PAYLOAD)
    assert r.status_code == 201 and r.json["status"] == "received" and r.json["receipt"]
    [(title, author, body)] = inbox.rows()
    assert (title, author, json.loads(body)) == ("示例标题", "示例作者", ARTICLE)


@pytest.mark.parametrize(("payload", "reason"), [
    ({k: v for k, v in PAYLOAD.items() if k != "consent"}, "发表授权"),
    (changed(consent=False), "发表授权"),
    (changed(consent="true"), "发表授权"),
    (changed(author=""), "署名"),
    (changed(email="不是邮箱"), "邮箱"),
    (changed({"author_id": "gh-1"}), "未知字段"),
    (changed({"previous": 1}), "未知字段"),
    (changed({"kind": "daily"}), "仅接受研究文章"),
    (changed({"date": "2999-01-01"}), "早于或等于投稿时间"),
], ids=["没有授权", "拒绝授权", "授权不是布尔值", "没有署名", "邮箱错误", "自带作者编号", "自带上一版编号", "日报", "未来时间"])
def test_bad_submission_is_rejected_and_not_saved(inbox, payload, reason):
    r = inbox.post(payload)
    assert r.status_code == 400 and reason in r.json["error"]
    assert inbox.rows() == []


def test_retry_does_not_duplicate(inbox):
    key = secrets.token_hex(16)
    first, again = inbox.post(PAYLOAD, key), inbox.post(PAYLOAD, key)
    assert (first.status_code, again.status_code) == (201, 200) and first.json["receipt"] == again.json["receipt"]
    assert inbox.post(changed(author="另一位"), key).status_code == 409
    assert len(inbox.rows()) == 1
