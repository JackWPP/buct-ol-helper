"""CLI/MCP 的 ServiceClient 在带方括号 IPv6 的 NO_PROXY 环境下不能崩。

DSH / Clash 之类的环境会把 ``NO_PROXY=...,[::1]`` 注入进程；httpx 0.28 在
解析这个条目时抛 InvalidURL，导致 ``ykt status`` 等所有服务端请求直接失败。
"""
from __future__ import annotations

import os

from app.client_api import _sanitize_proxy_env


def test_sanitize_proxy_env_strips_bracketed_ipv6(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("no_proxy", "localhost,[::1]")

    _sanitize_proxy_env()

    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert os.environ["no_proxy"] == "localhost"


def test_sanitize_proxy_env_keeps_plain_value(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.delenv("no_proxy", raising=False)

    _sanitize_proxy_env()

    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"
    assert "no_proxy" not in os.environ
