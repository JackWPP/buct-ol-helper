"""同步自愈与缺失叶子信息的处理。

背景：历史版本的 worker 把 get_leaf_info 空返回当成"非视频"永久 skipped，
平台后来明确返回 leaf_type=0 时，sync 必须把这些叶子恢复成 pending 才能继续刷。
"""
from __future__ import annotations

import asyncio

from sqlalchemy import select

from app import jobs
from app.db import db_session
from app.engine.worker import VideoWorker
from app.models import Account, Course, Leaf
from app.yuketang.client import AccountSession


class FakeSettings:
    def __init__(self, auto_select: bool = False):
        self.auto_select = auto_select

    def get_bool(self, key, default=False):
        if key == "engine.auto_select_network_courses":
            return self.auto_select
        return default

    def get_float(self, key, default=0.0):
        return 1.0


class FakeClient:
    def __init__(self, leaves: list[dict] | None = None, info: dict | None = None):
        self.session = AccountSession(
            "https://example.invalid", cookies={"sessionid": "s"}, user_id="u1", uv_id="3179"
        )
        self.leaves = leaves or []
        self.info = info

    async def get_courses(self):
        return [
            {
                "classroom_id": "room1",
                "name": "课程A",
                "teacher": "网络课程",
                "cover": "",
                "term": "",
            }
        ]

    async def get_classroom(self, classroom_id):
        return {"sku_id": "sku1", "course_sign": "sign1"}

    async def get_leaf_level_infos(self, sku_id):
        return self.leaves

    async def get_leaf_info(self, classroom_id, leaf_id):
        return self.info


class FakeRuntime:
    def __init__(self, client: FakeClient):
        self.client = client
        self.account_id = 1
        self.settings = FakeSettings()


def seed_sync_leaves() -> tuple[int, int]:
    with db_session() as s:
        acct = Account(name="t", base_url="https://example.invalid")
        s.add(acct)
        s.flush()
        course = Course(
            account_id=acct.id,
            classroom_id="room1",
            name="旧课程名",
            enabled=True,
            is_network=True,
        )
        s.add(course)
        s.flush()
        broken = Leaf(
            course_id=course.id,
            leaf_id="l1",
            title="绪论",
            kind="other",
            raw_leaf_type="8",
            status="skipped",
            error_msg="非视频内容（无叶子信息）",
            order_index=0,
        )
        manual = Leaf(
            course_id=course.id,
            leaf_id="l2",
            title="手动跳过的视频",
            kind="video",
            raw_leaf_type="0",
            status="skipped",
            error_msg="手动跳过",
            order_index=1,
        )
        s.add_all([broken, manual])
        s.flush()
        return broken.id, manual.id


def test_sync_revives_auto_skipped_video_but_keeps_manual_skip(isolated_db):
    broken_id, manual_id = seed_sync_leaves()
    raw_leaves = [
        {"id": "l1", "leaf_level_title": "绪论", "leaf_chapter_title": "", "leaf_type": 0, "duration": 381},
        {"id": "l2", "leaf_level_title": "手动跳过的视频", "leaf_chapter_title": "", "leaf_type": 0, "duration": 60},
        {"id": "l3", "leaf_level_title": "新视频", "leaf_chapter_title": "", "leaf_type": 0, "duration": 30},
    ]
    client = FakeClient(leaves=raw_leaves)
    result = asyncio.run(jobs.sync_courses(FakeRuntime(client)))

    assert result["leaves"] == 1
    with db_session() as s:
        broken = s.get(Leaf, broken_id)
        assert broken.kind == "video"
        assert broken.status == "pending"
        assert broken.error_msg is None
        assert broken.duration == 381.0

        manual = s.get(Leaf, manual_id)
        assert manual.status == "skipped"
        assert manual.error_msg == "手动跳过"
        assert manual.kind == "video"

        new_leaf = s.scalars(select(Leaf).where(Leaf.leaf_id == "l3")).one()
        assert new_leaf.kind == "video"
        assert new_leaf.status == "pending"


class FakeManager:
    def __init__(self, client: FakeClient):
        self.settings = FakeSettings()
        self.client = client

    def set_live(self, *args, **kwargs):
        pass

    def drop_live(self, *args, **kwargs):
        pass


def seed_worker_leaf() -> tuple[int, int]:
    with db_session() as s:
        acct = Account(name="t", base_url="https://example.invalid")
        s.add(acct)
        s.flush()
        course = Course(
            account_id=acct.id,
            classroom_id="room1",
            name="课程A",
            enabled=True,
            is_network=True,
        )
        s.add(course)
        s.flush()
        leaf = Leaf(
            course_id=course.id,
            leaf_id="l1",
            title="绪论",
            kind="video",
            raw_leaf_type="0",
            status="pending",
        )
        s.add(leaf)
        s.flush()
        return course.id, leaf.id


def test_worker_missing_leaf_info_marks_failed_not_skipped(isolated_db):
    course_id, leaf_id = seed_worker_leaf()
    manager = FakeManager(FakeClient(info=None))

    result = asyncio.run(VideoWorker(manager, course_id, leaf_id).run())
    assert result == "failed"
    with db_session() as s:
        leaf = s.get(Leaf, leaf_id)
        assert leaf.status == "failed"
        assert leaf.kind == "video"
        assert "平台无返回" in (leaf.error_msg or "")


def test_worker_real_non_video_still_skipped(isolated_db):
    course_id, leaf_id = seed_worker_leaf()
    manager = FakeManager(FakeClient(info={"leaf_type": 8, "content_info": {"media": {}}}))

    result = asyncio.run(VideoWorker(manager, course_id, leaf_id).run())
    assert result == "skipped"
    with db_session() as s:
        leaf = s.get(Leaf, leaf_id)
        assert leaf.status == "skipped"
        assert leaf.kind == "other"
