"""内容工具（作业/讨论/阅读/考试）的离线单元测试：不访问网络、不碰真实数据。"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.db import db_session
from app.models import Course, Leaf
from app.yuketang import content as C


@pytest.fixture(autouse=True)
def _reset_limiter():
    C._reset_rate_limiters()
    yield
    C._reset_rate_limiters()


def _make_course(tmp_path, leaves):
    """在隔离数据库里建一门启用课程 + 若干叶子，返回 (course_id, leaf_pks)。"""
    with db_session() as s:
        c = Course(account_id=1, classroom_id="room-1", name="测试课程", enabled=True, is_network=True, sku_id="sku-1")
        s.add(c)
        s.flush()
        pks = []
        for i, (raw_type, title) in enumerate(leaves):
            l = Leaf(
                course_id=c.id, leaf_id=f"leaf-{i}", title=title, raw_leaf_type=raw_type,
                kind={ "6": "homework", "4": "discussion", "5": "exam", "3": "reading" }.get(raw_type, "unknown"),
                order_index=i,
            )
            s.add(l)
            s.flush()
            pks.append(l.id)
        return c.id, pks


# ---------------------------------------------------------------------------
# 纯函数：答案归一化 / 限速文本 / 类型
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "qtype, answer, keys, expected",
    [
        ("单选题", "a", ["A", "B"], ["A"]),
        ("单选题", ["B"], ["A", "B"], ["B"]),
        ("多选题", "ab", ["A", "B", "C"], ["A", "B"]),
        ("多选题", "A,C", ["A", "B", "C"], ["A", "C"]),
        ("多选题", ["C", "A"], ["A", "B", "C"], ["A", "C"]),
        ("判断题", "正确", [], ["true"]),
        ("判断题", "错误", [], ["false"]),
        ("判断题", True, [], ["true"]),
        ("判断题", "T", [], ["true"]),
    ],
)
def test_normalize_answer_ok(qtype, answer, keys, expected):
    norm, err = C.normalize_answer(qtype, answer, keys)
    assert err is None and norm == expected


@pytest.mark.parametrize(
    "qtype, answer, keys",
    [
        ("单选题", "Z", ["A", "B"]),
        ("单选题", ["A", "B"], ["A", "B"]),
        ("单选题", True, ["A"]),
        ("多选题", "", ["A", "B"]),
        ("多选题", "AZ", ["A", "B"]),
        ("判断题", "不确定", []),
        ("填空题", "abc", []),
    ],
)
def test_normalize_answer_invalid(qtype, answer, keys):
    norm, err = C.normalize_answer(qtype, answer, keys)
    assert norm is None and err


def test_rate_wait_seconds():
    assert C._rate_wait_seconds({"errmsg": "too fast, retry in 12 seconds"}) == 12.0
    assert C._rate_wait_seconds({"msg": "请求过于频繁，请稍后再试"}) == 20.0
    assert C._rate_wait_seconds({"success": True}) is None
    assert C._rate_wait_seconds("nope") is None


def test_normalize_types():
    assert C._normalize_types("homework, exam") == {"homework", "exam"}
    assert C._normalize_types("作业，讨论") == {"homework", "discussion"}
    assert C._normalize_types(None) is None
    with pytest.raises(C.ContentError):
        C._normalize_types("bogus")


def test_parse_exercise_problems_and_user_state():
    raw = [{
        "problem_id": 101, "index": 1, "score": 10,
        "content": {"TypeText": "单选题", "Body": "<p>x</p>", "Options": [{"key": "A", "value": "<p>a</p>"}]},
        "user": {"my_count": 1, "is_right": True, "my_score": 10},
    }]
    prs = C._parse_exercise_problems(raw)
    assert len(prs) == 1 and prs[0]["problem_id"] == "101" and prs[0]["type"] == "单选题"
    assert prs[0]["options"][0]["key"] == "A"
    assert prs[0]["user"] == {"submitted": True, "my_count": 1, "count": 0, "is_right": True, "my_score": 10}
    assert C._user_state({})["submitted"] is False


# ---------------------------------------------------------------------------
# 本地内容行 / 状态文件
# ---------------------------------------------------------------------------


def test_content_leaf_rows_filters(isolated_db):
    cid, pks = _make_course(isolated_db, [("6", "作业一"), ("4", "讨论一"), ("3", "阅读一"), ("5", "考试一"), ("1", "视频")])
    rows = C.content_leaf_rows()
    assert [r["type"] for r in rows] == ["homework", "discussion", "reading", "exam"]
    hw = C.content_leaf_rows(types="homework")
    assert len(hw) == 1 and hw[0]["leaf_pk"] == pks[0] and hw[0]["course_name"] == "测试课程"
    assert C.content_leaf_rows(course_id=cid, types="exam")[0]["leaf_id"] == "leaf-3"
    assert C.content_leaf_rows(course_id=99999) == []


def test_state_roundtrip(isolated_db):
    st = C.load_state()
    assert st == {"exams": {}, "homework_index": {}}
    st["exams"]["e1"] = {"status_code": 4}
    C.save_state(st)
    assert C.load_state()["exams"]["e1"]["status_code"] == 4
    assert C._state_path().parent == isolated_db


# ---------------------------------------------------------------------------
# 作业提交（mock 平台）
# ---------------------------------------------------------------------------


def _seed_homework(isolated_db, pids=("101", "102", "103")):
    cid, pks = _make_course(isolated_db, [("6", "作业一")])
    leaf_pk = pks[0]
    st = C.load_state()
    st["homework_index"] = {"updated_at": "x", "problems": {
        pid: {"problem_id": pid, "leaf_pk": leaf_pk, "leaf_type_id": "lt-1", "course_pk": cid}
        for pid in pids
    }}
    C.save_state(st)
    return cid, leaf_pk


def _fake_client():
    class FakeClient:
        async def _request(self, *a, **k):  # pragma: no cover - should not be hit in these tests
            raise AssertionError("unexpected network call")

    return FakeClient()


def test_submit_homework_dry_run_already_invalid(isolated_db, monkeypatch):
    _seed_homework(isolated_db)
    problem_rows = [
        {"problem_id": 101, "index": 1, "content": {"TypeText": "单选题", "Options": [{"key": "A"}, {"key": "B"}]},
         "user": {"my_count": 1, "is_right": True, "my_score": 10}},
        {"problem_id": 102, "index": 2, "content": {"TypeText": "判断题"}, "user": {}},
        {"problem_id": 103, "index": 3, "content": {"TypeText": "单选题", "Options": [{"key": "A"}]}, "user": {}},
    ]

    async def fake_exercise(client, classroom, ltid):
        assert ltid == "lt-1"
        return {"problems": problem_rows}

    monkeypatch.setattr(C, "_get_exercise_data", fake_exercise)
    answers = {"101": "B", "102": "正确", "103": "Z", "999": "A"}
    out = asyncio.run(C.submit_homework(_fake_client(), answers, dry_run=True))
    res = out["results"]
    assert res["101"]["status"] == "already" and res["101"]["is_right"] is True
    assert res["102"]["status"] == "dry_run" and res["102"]["answer"] == ["true"]
    assert res["103"]["status"] == "invalid"
    assert res["999"]["status"] == "missing"
    assert out["summary"] == {"requested": 4, "ok": 0, "already": 1, "invalid": 1, "missing": 1, "error": 0, "pending": 0, "dry_run": 1}


def test_submit_homework_applies_normalized_answer(isolated_db, monkeypatch):
    _seed_homework(isolated_db, pids=("101", "102"))
    problem_rows = [
        {"problem_id": 101, "index": 1, "content": {"TypeText": "多选题", "Options": [{"key": "A"}, {"key": "B"}, {"key": "C"}]}, "user": {}},
        {"problem_id": 102, "index": 2, "content": {"TypeText": "判断题"}, "user": {}},
    ]

    async def fake_exercise(client, classroom, ltid):
        return {"problems": problem_rows}

    calls = []

    async def fake_apply(client, classroom, pid, normalized):
        calls.append((classroom, pid, normalized))
        return {"status": "ok", "is_right": True, "my_score": 10, "my_count": 1}

    monkeypatch.setattr(C, "_get_exercise_data", fake_exercise)
    monkeypatch.setattr(C, "_apply_homework_answer", fake_apply)
    out = asyncio.run(C.submit_homework(_fake_client(), {"101": "ac", "102": "false"}))
    assert sorted(calls) == [("room-1", "101", ["A", "C"]), ("room-1", "102", ["false"])]
    assert out["summary"]["ok"] == 2 and out["results"]["101"]["is_right"] is True


def test_submit_homework_requires_answers():
    with pytest.raises(C.ContentError):
        asyncio.run(C.submit_homework(_fake_client(), {}))


def test_rolling_limiter_waits(monkeypatch):
    limiter = C._RollingLimiter(2, 0.01)
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(C.asyncio, "sleep", fake_sleep)
    async def go():
        await limiter.acquire(); await limiter.acquire(); await limiter.acquire()

    asyncio.run(go())
    assert sleeps and sleeps[0] > 0


# ---------------------------------------------------------------------------
# 考试：cover / 结果解析 / 对外结构
# ---------------------------------------------------------------------------


def test_parse_cover_and_apply():
    cov = C._parse_cover({"errcode": 0, "data": {
        "title": "期末考试", "limit": 3600, "deadline": 1790000000, "total_score": 100,
        "problem_count": 50, "result": {"status": 4, "score": 88, "score_finish": True},
    }})
    assert cov["ok"] and cov["title"] == "期末考试" and cov["status_code"] == 4
    sess = {"exam_id": "e1", "course_name": "课程A"}
    C._apply_cover(sess, cov)
    assert sess["submitted"] is True and sess["title"] == "期末考试"
    pub = C._exam_public(sess)
    assert pub["status"] == "submitted" and pub["grade"] == 88 and pub["course_name"] == "课程A"


def test_parse_cover_error():
    cov = C._parse_cover({"errcode": 5, "errmsg": "未发布"})
    assert cov["ok"] is False and cov["errmsg"] == "未发布"
    sess = {}
    C._apply_cover(sess, cov)
    assert sess["submitted"] is False
    assert C._exam_public(sess)["status"] == "not_submitted"


def test_parse_problem_results():
    rr = C._parse_problem_results({"data": {
        "grade": 40, "duration": 600, "auto_submit": False,
        "problem_results": [
            {"correct": 1, "finished": True}, {"correct": "true", "finished": 1}, {"correct": False, "finished": True},
        ],
    }})
    assert rr["correct_count"] == 2 and rr["finished_count"] == 3 and rr["problem_count"] == 3 and rr["grade"] == 40
    pub = C._exam_public({"exam_id": "e1", "submitted": True, "results": rr}, include_results=True)
    assert pub["results_summary"]["correct_count"] == 2 and len(pub["problem_results"]) == 3


def test_exam_error_text():
    assert "ExamPublishInfo" in C._exam_error_text(
        {"errcode": 5, "errmsg": "ExamPublishInfo matching query does not exist"}, "默认"
    )
    assert C._exam_error_text("bad", "默认") == "默认"
    assert C._exam_error_text({"errcode": 0, "data": {}}) == ""


# ---------------------------------------------------------------------------
# 概览
# ---------------------------------------------------------------------------


def test_overview_content_passthrough(monkeypatch):
    async def fake_export(client, **kwargs):
        assert kwargs.get("summary_only") is True
        return {"generated_at": "2026-12-15T00:00:00", "summary": {"homework": {"problems": 1}}}

    monkeypatch.setattr(C, "export_content", fake_export)
    out = asyncio.run(C.overview_content(_fake_client()))
    assert out["generated_at"] == "2026-12-15T00:00:00"
    assert out["summary"]["homework"]["problems"] == 1


# ---------------------------------------------------------------------------
# 客户端 / CLI JSON 参数（不联网）
# ---------------------------------------------------------------------------


def test_answers_arg_inline_and_file(tmp_path):
    from app.cli import _as_answers, _load_json_arg

    assert _as_answers(_load_json_arg('{"a": "A"}')) == {"a": "A"}
    assert _as_answers(_load_json_arg('{"answers": {"a": "A"}}')) == {"a": "A"}
    f = tmp_path / "ans.json"
    f.write_text(json.dumps({"101": "A"}), encoding="utf-8")
    assert _as_answers(_load_json_arg(str(f))) == {"101": "A"}
    from app.client_api import ServiceError
    with pytest.raises(ServiceError):
        _as_answers(_load_json_arg("[1,2]"))


# ---------------------------------------------------------------------------
# 讨论完成态：student/comment/status 为准，user_comment_num 恒为 0 不可用
# ---------------------------------------------------------------------------


def _seed_discussions(isolated_db):
    cid, pks = _make_course(isolated_db, [("4", "讨论一"), ("4", "讨论二")])
    return cid, pks


class _DiscFakeClient:
    """极简 mock：status 由 done 集合决定；POST 后按 auto_finish 决定是否计入完成。"""

    session = type("S", (), {"base_url": "https://example.test"})()

    def __init__(self, done, *, auto_finish):
        self.done = set(done)
        self.auto_finish = auto_finish
        self.posts = []
        self.extra_headers_seen = []

    def _video_headers(self, classroom_id):
        return {"xtbz": "ykt", "classroom-id": str(classroom_id), "platform-id": "3"}

    async def _request(self, method, path, **kw):
        self.extra_headers_seen.append(kw.get("extra_headers"))
        if path.endswith("/student/comment/status/"):
            return {"code": 0, "data": kw["params"]["leaf_id"] in self.done}
        if path.endswith("/unit/discussion/"):
            i = int(kw["params"]["leaf_id"].split("-")[1])
            return {"code": 0, "data": {"id": 900 + i, "user_id": 7, "user_comment_num": 0, "commented": 0}}
        if method == "POST" and path.endswith("/v/discussion/v2/comment/"):
            body = kw["json_body"]
            self.posts.append(body)
            i = int(body["topic_id"]) - 900
            if self.auto_finish:
                self.done.add(f"leaf-{i}")
            return {"code": 0, "data": {"data": {"id": 555}}}
        raise AssertionError(f"unexpected {method} {path}")


def test_reply_discussions_already_via_comment_status(isolated_db, monkeypatch):
    cid, (pk0, pk1) = _seed_discussions(isolated_db)
    async def fake_sleep(_): return None
    monkeypatch.setattr(C.asyncio, "sleep", fake_sleep)
    client = _DiscFakeClient({"leaf-0"}, auto_finish=True)
    out = asyncio.run(C.reply_discussions(client, [
        {"leaf_pk": int(pk0), "text": "已经回复过了"},
        {"leaf_pk": int(pk1), "text": "新回复"},
    ]))
    r = out["results"]
    assert r[str(pk0)]["status"] == "already" and r[str(pk0)]["finished"] is True
    assert r[str(pk1)]["status"] == "ok", r[str(pk1)]
    assert r[str(pk1)]["finished"] is True
    assert len(client.posts) == 1 and client.posts[0]["topic_id"] == 901
    assert out["summary"]["ok"] == 1 and out["summary"]["already"] == 1


def test_reply_discussions_uses_ykt_identity_headers(isolated_db, monkeypatch):
    """评论和完成态查询都必须带 xtbz=ykt 头，否则会记到云身份、不完成学习进度。"""
    cid, (pk0, _pk1) = _seed_discussions(isolated_db)
    async def fake_sleep(_): return None
    monkeypatch.setattr(C.asyncio, "sleep", fake_sleep)
    client = _DiscFakeClient(set(), auto_finish=True)
    out = asyncio.run(C.reply_discussions(client, [{"leaf_pk": int(pk0), "text": "评论"}]))
    assert out["results"][str(pk0)]["status"] == "ok"
    assert client.extra_headers_seen, "没有发出任何请求"
    for h in client.extra_headers_seen:
        assert h is not None and h.get("xtbz") == "ykt" and h.get("classroom-id") == "room-1"


def test_reply_discussions_error_when_status_stays_false(isolated_db, monkeypatch):
    cid, (pk0, _pk1) = _seed_discussions(isolated_db)
    async def fake_sleep(_): return None
    monkeypatch.setattr(C.asyncio, "sleep", fake_sleep)
    client = _DiscFakeClient(set(), auto_finish=False)
    out = asyncio.run(C.reply_discussions(client, [{"leaf_pk": int(pk0), "text": "评论"}]))
    r = out["results"][str(pk0)]
    assert r["status"] == "error" and r["finished"] is False and r["comment_id"] == 555
    assert "平台完成状态仍为未完成" in r["error"]
    assert out["summary"]["ok"] == 0 and out["summary"]["error"] == 1
    assert len(client.posts) == 1


def test_export_discussion_replied_uses_status_not_comment_num(isolated_db, monkeypatch):
    cid, (pk0, pk1) = _seed_discussions(isolated_db)

    async def fake_get_discussion(client, row):
        return {"id": 1, "user_id": 2, "user_comment_num": 0, "commented": 0, "content": {"text": "题干"}}

    async def fake_finished(client, row):
        return row["leaf_pk"] == pk0

    monkeypatch.setattr(C, "_get_discussion", fake_get_discussion)
    monkeypatch.setattr(C, "_discussion_finished", fake_finished)
    out = asyncio.run(C.export_content(_fake_client(), summary_only=True, types=["discussion"], probe_exams=False))
    d = out["summary"]["discussions"]
    assert d["leaves"] == 2 and d["replied"] == 1
    assert [x["leaf_pk"] for x in d["unreplied"]] == [pk1]
