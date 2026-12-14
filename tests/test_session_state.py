"""会话状态回归测试：cookie 还在但会话已失效时 logged_in 必须为 False。"""
from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.db import db_session
from app.models import Account
from app.runtime import Runtime
from app.yuketang.client import AccountSession, SessionExpired


class FakeClient:
    def __init__(self, session: AccountSession):
        self.session = session
        self.ok = True

    async def get_basic_info(self):
        if self.ok:
            return {"code": 0}
        raise SessionExpired("UNAUTHENTICATED")


class FakeManager:
    def __init__(self):
        self.running = False
        self.course_tasks: dict = {}
        self.stopped = 0

    async def stop(self):
        self.stopped += 1
        self.running = False


class FakeNotifier:
    def __init__(self):
        self.calls: list[str] = []

    async def notify(self, kind, title, body="", dedup_key=None, force=False):
        self.calls.append(kind)


def make_runtime(session: AccountSession) -> Runtime:
    with db_session() as s:
        s.add(Account(id=1, name="t", base_url="https://example.invalid"))
    rt = Runtime.__new__(Runtime)
    rt.client = FakeClient(session)
    rt.manager = FakeManager()
    rt.notifier = FakeNotifier()
    rt.account_id = 1
    rt.base_url = "https://example.invalid"
    rt._session_invalid = False
    rt._had_session = True
    rt._expired_marked_at = 0.0
    rt._engine_was_running = False
    return rt


def test_expired_session_flips_logged_in_and_keeps_status(isolated_db):
    rt = make_runtime(AccountSession("https://example.invalid", cookies={"sessionid": "s"}))
    rt.client.ok = False
    assert rt.logged_in is True

    assert asyncio.run(rt.check_session()) is False
    assert rt.logged_in is False
    with db_session() as s:
        assert s.get(Account, 1).status == "expired"
    assert rt.notifier.calls == ["login_expired"]

    # 重复回调：状态保持 expired，不能退回 logged_out，也不能重复通知
    assert asyncio.run(rt.check_session()) is False
    asyncio.run(rt._on_session_expired())
    assert rt.logged_in is False
    with db_session() as s:
        assert s.get(Account, 1).status == "expired"
    assert rt.notifier.calls == ["login_expired"]


def test_session_recovers_after_relogin(isolated_db):
    rt = make_runtime(AccountSession("https://example.invalid", cookies={"sessionid": "s"}))
    rt.client.ok = False
    asyncio.run(rt.check_session())
    assert rt.logged_in is False

    rt.client.ok = True
    assert asyncio.run(rt.check_session()) is True
    assert rt.logged_in is True
    with db_session() as s:
        assert s.get(Account, 1).status == "active"


def test_no_cookie_means_logged_out(isolated_db):
    rt = make_runtime(AccountSession("https://example.invalid"))
    assert rt.logged_in is False
    assert asyncio.run(rt.check_session()) is False
    with db_session() as s:
        assert s.get(Account, 1).status == "logged_out"
    assert rt.notifier.calls == []


def test_logout_clears_session_state(isolated_db):
    rt = make_runtime(AccountSession("https://example.invalid", cookies={"sessionid": "s"}))
    rt.client.ok = False
    asyncio.run(rt.check_session())
    assert rt.logged_in is False

    asyncio.run(rt.logout())
    with db_session() as s:
        acct = s.get(Account, 1)
        assert acct.status == "logged_out"
        assert acct.session_json is None
    assert rt.logged_in is False
