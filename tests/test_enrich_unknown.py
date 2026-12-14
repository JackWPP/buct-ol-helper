"""unknown 类型叶子应通过 leaf_info 证据归类：非视频跳过、真视频识别出来。"""
from __future__ import annotations

import asyncio

from sqlalchemy import select

from app import jobs
from app.db import db_session
from app.models import Account, Course, Leaf
from app.yuketang.client import AccountSession


class FakeClient:
    def __init__(self, info: dict):
        self.session = AccountSession(
            "https://example.invalid", cookies={"sessionid": "s"}, user_id="u1", uv_id="uv1"
        )
        self.info = info
        self.calls: list[tuple[str, str]] = []

    async def get_leaf_info(self, classroom_id, leaf_id):
        self.calls.append((classroom_id, leaf_id))
        return self.info


class FakeRuntime:
    def __init__(self, client):
        self.client = client
        self.account_id = 1


def seed_unknown_leaf(leaf_id: str = "12337727") -> int:
    with db_session() as s:
        acct = Account(name="t", base_url="https://example.invalid")
        s.add(acct)
        s.flush()
        course = Course(
            account_id=acct.id,
            classroom_id="11088000",
            name="普通物理",
            is_network=False,
            enabled=False,
            status="idle",
        )
        s.add(course)
        s.flush()
        leaf = Leaf(
            course_id=course.id,
            leaf_id=leaf_id,
            title="第七章恒定磁场18",
            kind="unknown",
            raw_leaf_type="8",
            status="pending",
            duration=None,
        )
        s.add(leaf)
        s.flush()
        return leaf.id


def test_unknown_non_video_leaf_is_skipped(isolated_db):
    leaf_db_id = seed_unknown_leaf()
    client = FakeClient(
        {"leaf_type": 8, "content_info": {"media": {}, "is_score": True}, "is_score": True}
    )
    runtime = FakeRuntime(client)

    enriched = asyncio.run(jobs._enrich_durations(runtime))
    assert enriched == 0
    assert client.calls == [("11088000", "12337727")]
    with db_session() as s:
        leaf = s.get(Leaf, leaf_db_id)
        assert leaf.kind == "other"
        assert leaf.status == "skipped"
        assert leaf.error_msg == "非视频内容"
    # 下一轮不会重复请求同一个叶子
    asyncio.run(jobs._enrich_durations(runtime))
    assert len(client.calls) == 1


def test_unknown_video_leaf_is_promoted_to_video(isolated_db):
    leaf_db_id = seed_unknown_leaf()
    client = FakeClient(
        {
            "leaf_type": 8,
            "content_info": {"media": {"duration": 300, "ccid": "cc-1"}},
            "user_id": 42187229,
            "course_id": 445554,
        }
    )
    runtime = FakeRuntime(client)

    enriched = asyncio.run(jobs._enrich_durations(runtime))
    assert enriched == 1
    with db_session() as s:
        leaf = s.get(Leaf, leaf_db_id)
        assert leaf.kind == "video"
        assert leaf.duration == 300.0
        assert leaf.ccid == "cc-1"
        assert leaf.status == "pending"
        assert leaf.platform_user_id == "42187229"
        assert leaf.platform_course_id == "445554"
