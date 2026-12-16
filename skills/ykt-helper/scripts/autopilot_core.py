"""Shared primitives for the ykt-helper Agent Autopilot scripts.

Only Python's standard library is used so the scripts keep working after the
skill directory is copied into another agent's skill folder.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any


class ServiceError(RuntimeError):
    """The ykt dashboard service was unreachable or returned an error."""


def _load_ykt_config() -> dict[str, Any]:
    try:
        return json.loads((Path.home() / ".ykt-helper" / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def resolve_endpoint(url: str | None = None, token: str | None = None) -> tuple[str, str]:
    """Same precedence as the ykt CLI: flag > env > ~/.ykt-helper/config.json > default."""
    cfg = _load_ykt_config()
    final_url = (
        url
        or os.environ.get("YKT_URL")
        or os.environ.get("YKT_BASE_URL")
        or cfg.get("url")
        or "http://127.0.0.1:8765"
    ).rstrip("/")
    final_token = token or os.environ.get("YKT_TOKEN") or cfg.get("token") or ""
    return final_url, str(final_token)


class Service:
    """Small stdlib HTTP client for the local/remote ykt dashboard service."""

    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 60.0) -> None:
        self.url, self.token = resolve_endpoint(url, token)
        self.timeout = float(timeout)
        host = (urllib.parse.urlsplit(self.url).hostname or "").lower()
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if host in {"127.0.0.1", "localhost", "::1"}
            else urllib.request.build_opener()
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.url}{path}"
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean, doseq=True)
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self.token:
            headers["X-Access-Token"] = self.token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            detail = raw.decode("utf-8", "replace")[:400]
            try:
                payload = json.loads(raw.decode("utf-8"))
                detail = str(payload.get("detail") or payload.get("message") or detail)
            except Exception:
                pass
            if exc.code == 401:
                raise ServiceError(
                    "HTTP 401：访问口令不正确/未提供，或平台登录已过期；"
                    "先看 ykt auth-check / ykt status 区分"
                ) from exc
            raise ServiceError(f"HTTP {exc.code}：{detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ServiceError(f"无法连接服务 {self.url}：{exc}") from exc
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {"_raw": raw.decode("utf-8", "replace")[:2000]}

    def get(self, path: str, *, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        return self.request("GET", path, params=params, timeout=timeout)

    def post(self, path: str, body: Any = None, *, timeout: float | None = None) -> Any:
        return self.request("POST", path, body=body if body is not None else {}, timeout=timeout)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def compact_problem(problem: dict[str, Any]) -> dict[str, Any]:
    return {
        "problem_id": str(problem["problem_id"]),
        "index": problem.get("index"),
        "type": problem.get("type"),
        "score": problem.get("score"),
        "body": problem.get("body", ""),
        "options": [
            {"key": o.get("key"), "text": o.get("text", "")}
            for o in problem.get("options", [])
            if o.get("key") is not None
        ],
    }


def partition_leaves(leaves: list[dict[str, Any]], max_questions: int) -> list[list[dict[str, Any]]]:
    """Greedy contiguous partition; never splits a homework leaf."""
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_count = 0
    for leaf in leaves:
        count = len(leaf.get("problems", []))
        if current and current_count + count > max_questions:
            groups.append(current)
            current = []
            current_count = 0
        current.append(leaf)
        current_count += count
    if current:
        groups.append(current)
    return groups or [[]]


class AnswerError(ValueError):
    pass


def parse_bool(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list) and len(value) == 1:
        return parse_bool(value[0])
    text = str(value).strip().lower()
    if text in {"true", "t", "对", "正确", "是", "√", "✓", "1"}:
        return "true"
    if text in {"false", "f", "错", "错误", "否", "×", "✗", "0"}:
        return "false"
    raise AnswerError(f"无法识别的判断题答案: {value!r}")


def normalize_answer(problem: dict[str, Any], value: Any) -> Any:
    """Normalize to the strict format documented for ykt content submit APIs."""
    typ = str(problem.get("type", "")).strip()
    keys = [str(o.get("key")) for o in (problem.get("options") or [])]
    upper_keys = [k.upper() for k in keys]
    if typ == "判断题" or (typ not in ("单选题", "多选题") and {k.lower() for k in keys} == {"true", "false"}):
        return parse_bool(value)
    if typ not in ("单选题", "多选题"):
        raise AnswerError(f"暂不支持的题型：{typ}（仅支持判断/单选/多选）")
    if isinstance(value, list):
        parts = [str(x).strip().upper() for x in value]
    elif isinstance(value, str):
        raw = value.strip().upper()
        if typ == "多选题":
            if raw and len(raw) > 1 and all(ch in upper_keys for ch in raw) and not re.search(r"[,，;；\s|]", raw):
                parts = list(raw)
            else:
                parts = [x for x in re.split(r"[,，;；\s|]+", raw) if x]
        else:
            parts = [raw]
    else:
        raise AnswerError(f"不支持的答案值类型: {type(value).__name__}")
    if not parts or any(not p for p in parts):
        raise AnswerError("答案为空")
    if typ == "单选题" and len(parts) != 1:
        raise AnswerError(f"单选题只能有一个选项，收到 {parts}")
    bad = [p for p in parts if p not in upper_keys]
    if bad:
        raise AnswerError(f"答案 {bad} 不在本题选项键 {keys} 中")
    if typ == "单选题":
        return parts[0]
    return sorted(set(parts))


def validate_answer_file(part_id: str, task: dict[str, Any], answer_path: Path) -> dict[str, Any]:
    if task.get("assignment") == "exam":
        problems = task.get("questions", [])
    else:
        problems = [p for leaf in task.get("homework", []) for p in leaf.get("problems", [])]
    report: dict[str, Any] = {
        "part_id": part_id,
        "answer_path": str(answer_path),
        "exists": answer_path.exists(),
        "expected": len(problems),
        "valid": False,
    }
    if not answer_path.exists():
        report["error"] = "答案文件尚未生成"
        return report
    try:
        raw = read_json(answer_path)
    except Exception as exc:
        report["error"] = f"JSON 解析失败: {exc}"
        return report
    if isinstance(raw, dict) and set(raw) == {"answers"} and isinstance(raw["answers"], dict):
        raw = raw["answers"]
    if not isinstance(raw, dict):
        report["error"] = "顶层必须是 {problem_id: answer} 对象"
        return report
    expected_ids = [str(p["problem_id"]) for p in problems]
    got = {str(k) for k in raw}
    missing = [pid for pid in expected_ids if pid not in got]
    extra = sorted(got - set(expected_ids))
    invalid: list[dict[str, str]] = []
    normalized: dict[str, Any] = {}
    for problem in problems:
        pid = str(problem["problem_id"])
        if pid not in got:
            continue
        try:
            normalized[pid] = normalize_answer(problem, raw[pid])
        except Exception as exc:
            invalid.append({"problem_id": pid, "error": str(exc)})
    report.update({"received": len(got), "missing": missing, "extra": extra, "invalid": invalid})
    report["valid"] = not missing and not extra and not invalid
    if report["valid"]:
        report["_normalized"] = normalized
    return report


def chunks(items: list[str], size: int = 40):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def eprint(*args: Any, **kwargs: Any) -> None:
    print(*args, file=sys.stderr, **kwargs)
