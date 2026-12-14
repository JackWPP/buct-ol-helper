"""进度刷新回归测试：轮转覆盖、空响应不算成功、平台未完成要回退。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import jobs
from app.db import db_session
from app.models import Account, Course, Leaf
from app.yuketang.client import AccountSession, SessionExpired


class FakeClient:
    def __init__(self, progress_by_leaf: dict[str, dict | None]):
        self.session = AccountSession(
            "https://example.invalid", cookies={"sessionid": "s"}, user_id="u1", uv_id="uv1"
        )
        self.progress = progress_by_leaf
        self.calls: list[str] = []

    async def get_video_progress(self, cid, uid, classroom_id, leaf_id):
        self.calls.append(leaf_id)
        return self.progress.get(
            leaf_id, {"completed": True, "rate": 1.0, "video_length": 10.0}
        )


class FakeRuntime:
    def __init__(self, client: FakeClient, session_ok: bool | None = True):
        self.client = client
        self.account_id = 1
        self.session_ok = session_ok

    async def check_session(self):
        return self.session_ok


def seed_leaves(n: int, status: str = "done") -> list[int]:
    now = datetime.now()
    with db_session() as s:
        acct = Account(name="t", base_url="https://example.invalid")
        s.add(acct)
        s.flush()
        course = Course(
            account_id=acct.id,
            classroom_id="room1",
            name="测试课",
            enabled=True,
            is_network=True,
            status="done" if status == "done" else "idle",
        )
        s.add(course)
        s.flush()
        for i in range(n):
            s.add(
                Leaf(
                    course_id=course.id,
                    leaf_id=f"leaf-{i}",
                    title=f"视频 {i}",
                    kind="video",
                    status=status,
                    duration=10.0,
                    progress=1.0 if status == "done" else 0.0,
                    watched_seconds=10.0 if status == "done" else 0.0,
                    platform_course_id="pc1",
                    platform_user_id="u1",
                    last_progress_at=now - timedelta(days=n - i),
                )
            )
        s.flush()
        return [leaf.id for leaf in s.scalars(select(Leaf).where(Leaf.course_id == course.id)).all()]


def test_refresh_rotates_through_all_candidates(isolated_db, monkeypatch):
    seed_leaves(5)
    monkeypatch.setattr(jobs, "PROGRESS_CHECK_LIMIT", 3)
    client = FakeClient({})
    runtime = FakeRuntime(client)

    first = asyncio.run(jobs.refresh_progress(runtime))
    assert first["checked"] == 3
    assert client.calls == ["leaf-0", "leaf-1", "leaf-2"]

    second = asyncio.run(jobs.refresh_progress(runtime))
    # 第二轮先补从未核对过的 2 个，再用剩下的名额核对最久没查的 leaf-0
    assert second["checked"] == 3
    assert client.calls[3:] == ["leaf-3", "leaf-4", "leaf-0"]
    assert set(client.calls) == {f"leaf-{i}" for i in range(5)}

    with db_session() as s:
        leaves = list(s.scalars(select(Leaf)).all())
        assert all(leaf.last_checked_at is not None for leaf in leaves)


def test_empty_progress_is_not_counted_as_verified(isolated_db):
    seed_leaves(1)
    client = FakeClient({"leaf-0": None})
    runtime = FakeRuntime(client)

    result = asyncio.run(jobs.refresh_progress(runtime))
    assert result["checked"] == 1
    assert result["no_data"] == 1
    assert result["completed"] == 0
    with db_session() as s:
        leaf = s.scalars(select(Leaf)).one()
        assert leaf.last_checked_at is not None
        # 空响应不能当成“已完成”，也不凭空把本地的完成状态改掉（留给登录后核验）
        assert leaf.status == "done"


def test_platform_incomplete_reverts_done(isolated_db):
    seed_leaves(1)
    client = FakeClient({"leaf-0": {"completed": False, "rate": 0.5, "video_length": 10.0}})
    runtime = FakeRuntime(client)

    result = asyncio.run(jobs.refresh_progress(runtime))
    assert result["checked"] == 1
    assert result["reverted"] == 1
    with db_session() as s:
        leaf = s.scalars(select(Leaf)).one()
        assert leaf.status == "pending"
        assert abs(leaf.progress - 0.5) < 1e-6
        course = s.get(Course, leaf.course_id)
        assert course.done_videos == 0
        assert course.status != "done"


def test_refresh_aborts_when_session_is_invalid(isolated_db):
    seed_leaves(1)
    client = FakeClient({})
    runtime = FakeRuntime(client, session_ok=False)
    with pytest.raises(SessionExpired):
        asyncio.run(jobs.refresh_progress(runtime))
    assert client.calls == []


def test_refresh_aborts_when_session_check_has_network_error(isolated_db):
    seed_leaves(1)
    client = FakeClient({})
    runtime = FakeRuntime(client, session_ok=None)
    with pytest.raises(Exception):
        asyncio.run(jobs.refresh_progress(runtime))
    assert client.calls == []
