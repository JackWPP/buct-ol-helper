"""缺失时长的视频：首次心跳异常回退后要从进度接口补全 video_length 再继续。

复现线上 leaf 260 的卡死路径：leaf_info 不返回 duration，新叶子在首次心跳
上报前 get_video_progress() 返回 None，worker 只能用 d=0.0 发心跳 → 平台判
"cp 10 seconds longer"（部分接受）。旧实现里回退对齐时拿不到 duration，
位置几乎不退、duration 也永远是 None，最终 6 次重试后 FAILED。
"""
from __future__ import annotations

import asyncio
import importlib

from app.db import db_session
from app.engine.worker import VideoWorker
from app.models import Account, Course, Leaf
from app.yuketang.client import AccountSession


class FastSettings:
    def get_float(self, key, default=0.0):
        return {
            "engine.heartbeat_tick": 2.0,
            "engine.flush_interval": 10.0,
            "engine.progress_check_interval": 30.0,
            "engine.speed": 1.0,
        }.get(key, default)

    def get_bool(self, key, default=False):
        return default

    def get(self, key, default=None):
        return default

    def get_int(self, key, default=0):
        return default


class FakeClock:
    """把 time.monotonic 变成可手动推进的假时钟，让观看循环瞬间跑完。"""

    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t


class DurationClient:
    """模拟平台：第一个心跳包因 d=0 返回 cp 异常，之后进度接口带 video_length。"""

    def __init__(self, video_length: float = 20.0):
        self.session = AccountSession(
            "https://example.invalid", cookies={"sessionid": "s"}, user_id="u1", uv_id="3179"
        )
        self.video_length = video_length
        self.progress: dict | None = None
        self.anomaly_batches = 0
        self.heartbeats = 0

    async def get_leaf_info(self, classroom_id, leaf_id):
        # 注意：media 里没有 duration，所以 extract_leaf_fields 得不出时长
        return {
            "leaf_type": 0,
            "content_info": {"leaf_type": 0, "media": {"ccid": "cc-1"}},
            "user_id": "u1",
            "course_id": "pc1",
            "sku_id": "sku1",
        }

    async def get_video_progress(self, cid, uid, classroom_id, leaf_id):
        return dict(self.progress) if self.progress else None

    async def post_heartbeat(self, batch, sku_id, classroom_id, leaf_id):
        self.heartbeats += 1
        if self.progress is None:
            # 第一个包（含 cp 0..10，d=0）部分被接受，平台留下了最后一次接受位置
            self.progress = {
                "completed": False,
                "rate": 5.0 / self.video_length,
                "last_point": 5.0,
                "watch_length": 7.0,
                "video_length": self.video_length,
            }
            self.anomaly_batches += 1
            return {
                "message": "Partial data anomaly",
                "code": 200,
                "data": [{"non_field_errors": ["cp 10 seconds longer"]}],
            }
        last = max(float(e["cp"]) for e in batch)
        self.progress["last_point"] = last
        self.progress["rate"] = last / self.video_length
        self.progress["completed"] = last >= self.video_length - 0.5
        return {}


class ClockManager:
    def __init__(self, client: DurationClient, clock: FakeClock):
        self.client = client
        self.settings = FastSettings()
        self.clock = clock
        self.running = True
        self._shutdown = False
        self.paused_courses: set[int] = set()
        self.notifier = None
        self.live: dict = {}

    def set_live(self, leaf_db_id, data=None, **kwargs):
        self.live[leaf_db_id] = data if data is not None else kwargs

    def drop_live(self, leaf_db_id=None):
        self.live.pop(leaf_db_id, None)

    async def interruptible_sleep(self, sleep_s, course_id=None):
        self.clock.t += sleep_s
        return sleep_s

    async def throttle(self, *args, **kwargs):
        return None

    def note_leaf_done(self, course_id):
        pass


def seed_durationless_leaf() -> tuple[int, int]:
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
            title="缺时长的视频",
            kind="video",
            raw_leaf_type="0",
            status="pending",
        )
        s.add(leaf)
        s.flush()
        return course.id, leaf.id


def test_worker_adopts_video_length_after_cp_anomaly(isolated_db, monkeypatch):
    course_id, leaf_id = seed_durationless_leaf()
    clock = FakeClock()
    client = DurationClient(video_length=20.0)
    manager = ClockManager(client, clock)
    monkeypatch.setattr(importlib.import_module("app.engine.worker").time, "monotonic", clock.monotonic)

    result = asyncio.run(VideoWorker(manager, course_id, leaf_id).run())

    assert result == "done"
    assert client.anomaly_batches == 1
    assert client.heartbeats >= 2
    with db_session() as s:
        leaf = s.get(Leaf, leaf_id)
        assert leaf.duration == 20.0
        assert leaf.status == "done"
        assert leaf.progress == 1.0
