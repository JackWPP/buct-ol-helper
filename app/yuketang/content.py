"""非视频内容能力：作业 / 讨论 / 推荐阅读 / 考试。

被 ``/api/content/*`` 路由、``ykt content`` CLI 与 ``ykt_content_*`` MCP 工具共用。

所有写操作都以平台状态为准，重复调用是幂等的：
- 作业：``user.my_count > 0`` 视为已提交，不再重复提交（每题只有一次机会）；
- 讨论：带 ``xtbz: ykt`` + ``classroom-id`` 头请求
  ``/v/discussion/v2/student/comment/status/``，返回 ``data: true`` 视为已完成。
  该头也决定评论归属的账号身份（云身份 vs mooc 身份），缺了它评论会记到错误
  身份下、``leaf_info.finish`` 始终为 false；``user_comment_num`` 在
  ``/v/discussion/v2/unit/discussion/`` 里恒为 0，不能用来判断；
- 阅读：``finish == 1`` 视为已完成；
- 考试：开卷会话（考试站 cookie / 试卷题目 / 交卷结果）持久化在
  ``data/content_state.json``；任何开卷前先看 cover，``status == 4`` 视为已交卷，
  不会重复开卷或重复交卷。

作业提交走滚动窗口限速（默认 61 秒内最多 18 次），遇到平台“限速 / in N seconds”
会自动等待后重试。
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import random
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from ..config import data_dir
from ..db import db_session
from ..models import Course, Leaf
from . import constants as C
from .client import ApiError, SessionExpired, YktClient

__all__ = [
    "ContentError",
    "LEAF_TYPE_NAMES",
    "export_content",
    "submit_homework",
    "reply_discussions",
    "mark_readings",
    "probe_exam",
    "exam_status",
    "start_exam",
    "submit_exam",
]


class ContentError(Exception):
    """面向调用方的可读错误（参数不对 / 前置条件不满足等）。"""


# 平台叶子类型：3 阅读 / 4 讨论 / 5 考试 / 6 作业
LEAF_TYPE_NAMES = {"3": "reading", "4": "discussion", "5": "exam", "6": "homework"}
TYPE_ALIASES = {
    "reading": "reading", "read": "reading", "阅读": "reading",
    "discussion": "discussion", "discuss": "discussion", "讨论": "discussion",
    "exam": "exam", "考试": "exam",
    "homework": "homework", "hw": "homework", "作业": "homework",
}

STATE_FILE = "content_state.json"
FONT_CACHE_DIRNAME = "fontcache"
EXAM_FONT_CACHE_DIRNAME = "figure_fontcache"

# 作业提交限速：滚动窗口内最多 18 次（上一轮实测的安全节奏）
HOMEWORK_RATE_LIMIT = 18
HOMEWORK_RATE_WINDOW = 61.0

_RATE_RE = re.compile(r"in\s+(\d+(?:\.\d+)?)\s*seconds", re.I)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _exc_text(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def _int(v: Any, default: int = 0) -> int:
    try:
        if v is None or v == "":
            return default
        if isinstance(v, bool):
            return int(v)
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _num(v: Any) -> int | float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return int(f) if f.is_integer() else round(f, 3)


def _json_obj(v: Any) -> Any:
    """把平台偶尔以字符串形式返回的 JSON 解析成 dict / list。"""
    if isinstance(v, (dict, list)):
        return v
    if isinstance(v, str) and v.strip():
        try:
            return json.loads(v)
        except Exception:
            return None
    return None


def _short_resp(payload: Any, limit: int = 400) -> str:
    try:
        return json.dumps(payload, ensure_ascii=False)[:limit]
    except Exception:
        return str(payload)[:limit]


def _ok_errcode(v: Any) -> bool:
    return v in (0, "0", None, False)


# ---------------------------------------------------------------------------
# 状态文件 / 锁
# ---------------------------------------------------------------------------

def _state_path() -> Path:
    return data_dir() / STATE_FILE


def load_state() -> dict:
    p = _state_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            if not isinstance(d.get("exams"), dict):
                d["exams"] = {}
            if not isinstance(d.get("homework_index"), dict):
                d["homework_index"] = {}
            return d
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return {"exams": {}, "homework_index": {}}


def save_state(state: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


_LOOP_LOCKS: dict[str, tuple[Any, asyncio.Lock]] = {}


def _lock(name: str) -> asyncio.Lock:
    """按事件循环懒创建 asyncio.Lock（测试里每个用例可能在不同 loop 中运行）。"""
    loop = asyncio.get_running_loop()
    ent = _LOOP_LOCKS.get(name)
    if ent is None or ent[0] is not loop:
        ent = (loop, asyncio.Lock())
        _LOOP_LOCKS[name] = ent
    return ent[1]


class _RollingLimiter:
    """滑动窗口限速器：窗口内最多 limit 次 acquire。"""

    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self.stamps: collections.deque[float] = collections.deque()

    def reset(self) -> None:
        self.stamps.clear()

    async def acquire(self) -> None:
        while True:
            now = time.monotonic()
            while self.stamps and now - self.stamps[0] > self.window:
                self.stamps.popleft()
            if len(self.stamps) < self.limit:
                self.stamps.append(now)
                return
            wait = self.window - (now - self.stamps[0]) + 0.05
            await asyncio.sleep(max(0.1, min(wait, self.window)))


_homework_limiter = _RollingLimiter(HOMEWORK_RATE_LIMIT, HOMEWORK_RATE_WINDOW)


def _reset_rate_limiters() -> None:
    _homework_limiter.reset()


# ---------------------------------------------------------------------------
# 本地课程 / 叶子读取
# ---------------------------------------------------------------------------

def _normalize_types(types: Any) -> set[str] | None:
    if types is None:
        return None
    if isinstance(types, str):
        parts = [p.strip() for p in types.replace("，", ",").split(",")]
    else:
        parts = [str(p).strip() for p in types]
    out = set()
    for p in parts:
        if not p:
            continue
        key = TYPE_ALIASES.get(p.lower()) or TYPE_ALIASES.get(p)
        if key is None:
            raise ContentError(f"未知的内容类型：{p}（可选 homework,discussion,reading,exam）")
        out.add(key)
    return out or None


def content_leaf_rows(*, course_id: int | None = None, types: Any = None) -> list[dict]:
    """本地数据库中启用的网络课程的非视频叶子（阅读/讨论/考试/作业）。"""
    wanted = _normalize_types(types)
    with db_session() as s:
        courses = list(
            s.scalars(
                select(Course)
                .where(Course.enabled == True)  # noqa: E712
                .order_by(Course.order_index, Course.id)
            )
        )
        if course_id is not None:
            try:
                cid_int = int(course_id)
            except (TypeError, ValueError):
                cid_int = -1
            courses = [c for c in courses if c.id == cid_int]
        if not courses:
            return []
        course_ids = [c.id for c in courses]
        leaves = list(
            s.scalars(
                select(Leaf)
                .where(Leaf.course_id.in_(course_ids))
                .order_by(Leaf.course_id, Leaf.order_index, Leaf.id)
            )
        )
        by_course: dict[int, list[Leaf]] = {}
        for l in leaves:
            by_course.setdefault(l.course_id, []).append(l)
        out: list[dict] = []
        for c in courses:
            for l in by_course.get(c.id, []):
                raw = str(l.raw_leaf_type or "")
                if raw not in LEAF_TYPE_NAMES:
                    continue
                name = LEAF_TYPE_NAMES[raw]
                if wanted is not None and name not in wanted:
                    continue
                out.append(
                    {
                        "course_pk": c.id,
                        "course_name": c.name or "",
                        "classroom_id": str(c.classroom_id or ""),
                        "sku_id": str(c.sku_id or l.sku_id or ""),
                        "leaf_pk": l.id,
                        "leaf_id": str(l.leaf_id or ""),
                        "title": l.title or "",
                        "raw_leaf_type": raw,
                        "type": name,
                        "order_index": l.order_index,
                    }
                )
        return out


def _base_public(row: dict) -> dict:
    return {
        k: row[k]
        for k in (
            "course_pk", "course_name", "classroom_id", "sku_id",
            "leaf_pk", "leaf_id", "title", "raw_leaf_type", "order_index",
        )
    }


# ---------------------------------------------------------------------------
# 字体解码
# ---------------------------------------------------------------------------

def _fontdecode():
    from . import fontdecode  # 延迟导入：只有真正解码时才需要 numpy / fonttools / pillow

    return fontdecode


async def _font_mapping(font_url: str, cache_dir: Path) -> tuple[dict[str, str], str | None]:
    if not font_url:
        return {}, None
    try:
        mapping = await _fontdecode().get_font_map(font_url, cache_dir)
        return mapping if isinstance(mapping, dict) else {}, None
    except Exception as e:  # noqa: BLE001
        return {}, f"字体解码失败: {_exc_text(e)}"


def _plain(html: Any) -> str:
    if not html:
        return ""
    return _fontdecode().html_to_text(str(html))


def _decode_plain(html: Any, mapping: dict[str, str]) -> str:
    if not html:
        return ""
    if not mapping:
        return _fontdecode().html_to_text(str(html))
    return _fontdecode().decode_plain(str(html), mapping)


# ---------------------------------------------------------------------------
# 答案归一化
# ---------------------------------------------------------------------------

_JUDGE_TRUE = {"true", "t", "对", "正确", "是", "√", "✓"}
_JUDGE_FALSE = {"false", "f", "错", "错误", "否", "×", "✗"}


def _option_key_map(keys: list[Any]) -> dict[str, str]:
    return {str(k).strip().upper(): str(k).strip() for k in keys if str(k).strip()}


def _judge_value(v: Any) -> str | None:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple)):
        if len(v) == 1:
            return _judge_value(v[0])
        return None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _JUDGE_TRUE:
            return "true"
        if s in _JUDGE_FALSE:
            return "false"
    return None


def normalize_answer(qtype: Any, answer: Any, option_keys: list[Any]) -> tuple[list[str] | None, str | None]:
    """把 agent 给的答案归一化为平台 ``answer`` 数组。

    返回 ``(normalized, None)`` 或 ``(None, 可读错误)``。
    支持的题型：判断题、单选题、多选题；其他题型显式报不支持。
    """
    qt = str(qtype or "").strip()
    keys = [str(k).strip() for k in option_keys if str(k).strip()]

    if qt == "判断题":
        v = _judge_value(answer)
        if v is None:
            return None, f"判断题答案需为 true/false，收到 {answer!r}"
        return [v], None

    if qt == "单选题":
        v = answer
        if isinstance(v, (list, tuple)):
            if len(v) != 1:
                return None, f"单选题只能有一个选项，收到 {answer!r}"
            v = v[0]
        if isinstance(v, bool) or v is None:
            return None, f"单选题答案需为选项键（如 \"A\"），收到 {answer!r}"
        s = str(v).strip().upper()
        km = _option_key_map(keys)
        if s in km:
            return [km[s]], None
        return None, f"单选题选项键 {v!r} 不在可选键 {keys} 中"

    if qt == "多选题":
        if isinstance(answer, str):
            s = answer.strip().upper()
            if not s:
                return None, "多选题答案不能为空"
            if re.search(r"[,，\s|;；]", s):
                parts = [p for p in re.split(r"[,，\s|;；]+", s) if p]
            else:
                letters = _option_key_map(keys)
                if len(s) > 1 and all(ch in letters for ch in s):
                    parts = list(s)
                else:
                    parts = [s]
        elif isinstance(answer, (list, tuple, set)):
            parts = [str(x).strip().upper() for x in answer if str(x).strip()]
        else:
            return None, f"多选题答案需为选项键字符串或列表（如 [\"A\",\"B\"]），收到 {answer!r}"
        if not parts:
            return None, "多选题答案不能为空"
        km = _option_key_map(keys)
        bad = [p for p in parts if p not in km]
        if bad:
            return None, f"多选题选项键 {bad} 不在可选键 {keys} 中"
        return sorted({km[p] for p in parts}), None

    return None, f"暂不支持的题型：{qt or '未知'}（当前仅支持 判断/单选/多选题）"


# ---------------------------------------------------------------------------
# 作业
# ---------------------------------------------------------------------------

def _user_state(u: dict) -> dict:
    my_count = _int(u.get("my_count"), 0)
    return {
        "submitted": my_count > 0,
        "my_count": my_count,
        "count": _int(u.get("count"), 0),
        "is_right": u.get("is_right"),
        "my_score": _num(u.get("my_score")),
    }


def _parse_exercise_problems(problems: list[dict]) -> list[dict]:
    """把平台作业题目结构解析为内部格式（未解码）。"""
    out: list[dict] = []
    for q in problems or []:
        if not isinstance(q, dict):
            continue
        c = _json_obj(q.get("content")) or {}
        if not isinstance(c, dict):
            c = {}
        u = _json_obj(q.get("user")) or {}
        if not isinstance(u, dict):
            u = {}
        opts = []
        for o in c.get("Options") or q.get("Options") or []:
            if not isinstance(o, dict):
                continue
            opts.append({"key": str(o.get("key", "")), "value_html": o.get("value") or ""})
        out.append(
            {
                "problem_id": str(q.get("problem_id") if q.get("problem_id") is not None else ""),
                "index": _int(q.get("index"), 0),
                "type": str(c.get("TypeText") or q.get("type") or q.get("TypeText") or ""),
                "problem_type": c.get("ProblemType"),
                "score": _num(q.get("score") if q.get("score") is not None else (q.get("Score") if q.get("Score") is not None else c.get("score"))),
                "body_html": c.get("Body") or q.get("Body") or "",
                "options": opts,
                "user": _user_state(u),
            }
        )
    return out


def _public_problem(pr: dict, mapping: dict[str, str], *, raw: bool = False) -> dict:
    p = {
        "problem_id": pr["problem_id"],
        "index": pr["index"],
        "type": pr["type"],
        "score": pr["score"],
        "body": _decode_plain(pr["body_html"], mapping),
        "options": [
            {"key": o["key"], "text": _decode_plain(o["value_html"], mapping)} for o in pr["options"]
        ],
        "user": pr["user"],
    }
    if raw:
        p["raw"] = {
            "body_html": pr["body_html"],
            "options": pr["options"],
            "problem_type": pr.get("problem_type"),
        }
    return p


async def _get_exercise_data(client: YktClient, classroom_id: str, leaf_type_id: Any) -> dict:
    payload = await client._request(
        "GET",
        f"/mooc-api/v1/lms/exercise/get_exercise_list/{leaf_type_id}/",
        params={"term": "latest", "uv_id": str(client.session.uv_id or "")},
        extra_headers=client._video_headers(classroom_id),
    )
    if not isinstance(payload, dict):
        raise ApiError(f"作业接口返回异常: {str(payload)[:200]}")
    data = payload.get("data")
    if isinstance(data, str):
        data = _json_obj(data)
    if not isinstance(data, dict):
        msg = payload.get("errmsg") or payload.get("msg") or "data 为空"
        raise ApiError(f"获取作业失败: {msg}", code=payload.get("errcode"), payload=payload)
    return data


async def _rebuild_homework_index(client: YktClient, rows: list[dict]) -> tuple[dict, list[str]]:
    """扫描所有作业叶子，建立 problem_id -> 叶子/题型 索引。"""
    index: dict[str, dict] = {}
    errs: list[str] = []
    for row in rows:
        try:
            info = await client.get_leaf_info(row["classroom_id"], row["leaf_id"])
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            errs.append(f"leaf_info 失败 {row['title']}: {_exc_text(e)}")
            continue
        ci = (info or {}).get("content_info") if isinstance(info, dict) else None
        ltid = ci.get("leaf_type_id") if isinstance(ci, dict) else None
        if ltid is None:
            errs.append(f"缺少 leaf_type_id: {row['title']}")
            continue
        try:
            d = await _get_exercise_data(client, row["classroom_id"], ltid)
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            errs.append(f"获取作业失败 {row['title']}: {_exc_text(e)}")
            continue
        for pr in _parse_exercise_problems(d.get("problems") or []):
            if pr["problem_id"]:
                index[pr["problem_id"]] = {
                    "leaf_pk": row["leaf_pk"],
                    "leaf_type_id": ltid,
                    "classroom_id": row["classroom_id"],
                    "type": pr["type"],
                }
    return index, errs


def _rate_wait_seconds(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    text = str(
        payload.get("errmsg")
        or payload.get("msg")
        or payload.get("message")
        or payload.get("detail")
        or ""
    )
    if not text:
        text = _short_resp(payload, 800)
    m = _RATE_RE.search(text)
    if m:
        return max(0.5, float(m.group(1)))
    low = text.lower()
    if "限速" in text or "频繁" in text or "rate limit" in low or "too many" in low:
        return 20.0
    return None


async def _apply_homework_answer(
    client: YktClient, classroom_id: str, problem_id: str, normalized: list[str]
) -> dict:
    """提交单个作业答案（带限速与限速自动重试）。"""
    last: Any = None
    for _attempt in range(8):
        await _homework_limiter.acquire()
        await asyncio.sleep(random.uniform(0.25, 0.55))
        try:
            try:
                pid_val: Any = int(problem_id)
            except (TypeError, ValueError):
                pid_val = problem_id
            resp = await client._request(
                "POST",
                "/mooc-api/v1/lms/exercise/problem_apply/",
                json_body={
                    "classroom_id": int(classroom_id),
                    "problem_id": pid_val,
                    "answer": normalized,
                },
                extra_headers=client._video_headers(classroom_id),
                retries=1,
            )
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "error": f"请求失败: {_exc_text(e)}"}
        last = resp
        wait = _rate_wait_seconds(resp)
        if wait is not None:
            await asyncio.sleep(wait + 1.5)
            continue
        data = resp.get("data") if isinstance(resp, dict) else None
        if isinstance(data, str):
            data = _json_obj(data)
        if isinstance(data, dict) and data.get("my_count") is not None:
            return {
                "status": "ok",
                "is_right": data.get("is_right"),
                "my_score": _num(data.get("my_score")),
                "my_count": _int(data.get("my_count"), 0),
            }
        msg = ""
        if isinstance(resp, dict):
            msg = str(resp.get("errmsg") or resp.get("msg") or resp.get("message") or "")
        if not msg:
            msg = _short_resp(resp)
        return {"status": "error", "error": f"提交未获确认: {msg}", "response": resp}
    return {"status": "error", "error": "多次遇到平台限速仍未成功，请稍后再试", "response": last}


async def submit_homework(client: YktClient, answers: dict, *, dry_run: bool = False) -> dict:
    """批量提交作业答案。

    ``answers``: ``{problem_id: "A" | ["A","B"] | "true" | "false"}``。
    已提交的题（平台 my_count>0）返回 already，不会再次提交。
    """
    if not isinstance(answers, dict) or not answers:
        raise ContentError('answers 不能为空，形如 {"36309475": "A"}')
    clean: dict[str, Any] = {}
    for k, v in answers.items():
        ks = str(k).strip()
        if ks:
            clean[ks] = v
    if not clean:
        raise ContentError("answers 不能为空")

    results: dict[str, dict] = {
        pid: {"problem_id": pid, "status": "pending"} for pid in clean
    }

    async with _lock("content-write"):
        st = load_state()
        hi = st.get("homework_index") if isinstance(st.get("homework_index"), dict) else {}
        hindex = hi.get("problems") if isinstance(hi.get("problems"), dict) else {}
        rows = content_leaf_rows(types=["homework"])
        if not rows:
            raise ContentError("本地没有作业叶子，请先 sync 课程")

        unknown = [pid for pid in clean if pid not in hindex]
        if unknown or not hindex:
            rebuilt, errs = await _rebuild_homework_index(client, rows)
            hindex.update(rebuilt)
            st["homework_index"] = {"updated_at": _now(), "problems": hindex}
            save_state(st)

        groups: dict[int, list[str]] = {}
        for pid in clean:
            ent = hindex.get(pid)
            if not isinstance(ent, dict) or not ent.get("leaf_pk"):
                results[pid] = {
                    "problem_id": pid,
                    "status": "missing",
                    "error": "未在任何作业中找到该题号（请先 export 核对题号）",
                }
                continue
            groups.setdefault(_int(ent.get("leaf_pk"), -1), []).append(pid)

        rowmap = {r["leaf_pk"]: r for r in rows}
        for leaf_pk, pids in groups.items():
            row = rowmap.get(leaf_pk)
            ent0 = hindex.get(pids[0]) or {}
            ltid = ent0.get("leaf_type_id")
            if row is None or not ltid:
                for pid in pids:
                    results[pid] = {
                        "problem_id": pid,
                        "leaf_pk": leaf_pk,
                        "status": "missing",
                        "error": "本地课程数据已变化，请重新 export 后再试",
                    }
                continue
            classroom = row["classroom_id"]
            try:
                d = await _get_exercise_data(client, classroom, ltid)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                for pid in pids:
                    results[pid] = {
                        "problem_id": pid,
                        "leaf_pk": leaf_pk,
                        "status": "error",
                        "error": f"获取作业失败: {_exc_text(e)}",
                    }
                continue
            rawmap = {
                pr["problem_id"]: pr
                for pr in _parse_exercise_problems(d.get("problems") or [])
            }
            for pid in pids:
                pr = rawmap.get(pid)
                if pr is None:
                    results[pid] = {
                        "problem_id": pid,
                        "leaf_pk": leaf_pk,
                        "status": "missing",
                        "error": "该作业中不存在此题（平台作业可能已更新，请重新 export）",
                    }
                    continue
                base = {
                    "problem_id": pid,
                    "leaf_pk": leaf_pk,
                    "leaf_type_id": ltid,
                    "type": pr["type"],
                }
                if pr["user"]["submitted"]:
                    results[pid] = {
                        **base,
                        "status": "already",
                        "is_right": pr["user"]["is_right"],
                        "my_score": pr["user"]["my_score"],
                        "my_count": pr["user"]["my_count"],
                    }
                    continue
                norm, err = normalize_answer(pr["type"], clean[pid], [o["key"] for o in pr["options"]])
                if err is not None or norm is None:
                    results[pid] = {**base, "status": "invalid", "error": err or "答案格式不正确"}
                    continue
                if dry_run:
                    results[pid] = {**base, "status": "dry_run", "answer": norm}
                    continue
                res = await _apply_homework_answer(client, classroom, pid, norm)
                results[pid] = {**base, **res}

    counts = collections.Counter(r.get("status") for r in results.values())
    summary = {
        "requested": len(results),
        "ok": counts.get("ok", 0),
        "already": counts.get("already", 0),
        "invalid": counts.get("invalid", 0),
        "missing": counts.get("missing", 0),
        "error": counts.get("error", 0),
        "pending": counts.get("pending", 0),
    }
    if dry_run:
        summary["dry_run"] = counts.get("dry_run", 0)
    return {"summary": summary, "results": results, "dry_run": bool(dry_run)}


# ---------------------------------------------------------------------------
# 讨论
# ---------------------------------------------------------------------------

async def _get_discussion(client: YktClient, row: dict) -> dict | None:
    payload = await client._request(
        "GET",
        "/v/discussion/v2/unit/discussion/",
        params={
            "classroom_id": row["classroom_id"],
            "sku_id": row["sku_id"],
            "leaf_id": row["leaf_id"],
            "topic_type": 4,
            "channel": "xt",
        },
        extra_headers=client._video_headers(row["classroom_id"]),
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, list):
        data = data[0] if data else None
    return data if isinstance(data, dict) else None


async def _discussion_finished(client: YktClient, row: dict) -> bool:
    """该讨论在 mooc（xtbz=ykt）身份下是否已计为完成。

    关键：同一账号在雨课堂有两个身份——默认 ``xtbz=cloud`` 头是云账号
    （例如 user_id 42187229），加上 ``xtbz: ykt`` + ``classroom-id`` 后是
    mooc 身份（例如 user_id 60995264）。``leaf_info.finish`` 与
    ``student/comment/status`` 都按 mooc 身份统计；不带 ykt 头时 status
    会对本账号之前用云身份发的评论返回 true，但 ``leaf_info.finish`` 仍是
    false，学习进度也就没有完成。所以这里必须带 ykt 头查询。
    """
    payload = await client._request(
        "GET",
        "/v/discussion/v2/student/comment/status/",
        params={
            "classroom_id": row["classroom_id"],
            "sku_id": row["sku_id"],
            "leaf_id": row["leaf_id"],
        },
        extra_headers=client._video_headers(row["classroom_id"]),
    )
    if not isinstance(payload, dict):
        raise ApiError(f"讨论完成状态返回异常: {str(payload)[:200]}")
    return payload.get("data") is True


async def reply_discussions(client: YktClient, items: list[dict]) -> dict:
    """给讨论区回帖（每条讨论只回一次；已回复的不再重复）。

    ``items``: ``[{"leaf_pk": 54, "text": "回复内容"}]``。
    回复前先查 ``student/comment/status`` 判断是否已回复，回复后再查一次确认
    平台把这条讨论计为完成（``unit/discussion`` 的 ``user_comment_num`` 恒为 0）。
    查询和发帖都必须带 ``xtbz: ykt`` + ``classroom-id`` 头（见
    ``_discussion_finished``），否则评论会记到云身份下，学习进度不记完成。
    """
    if not isinstance(items, list) or not items:
        raise ContentError('items 不能为空，形如 [{"leaf_pk": 54, "text": "回复内容"}]')
    rows = content_leaf_rows(types=["discussion"])
    rowmap = {r["leaf_pk"]: r for r in rows}
    results: dict[str, dict] = {}

    async with _lock("content-write"):
        for i, it in enumerate(items):
            if not isinstance(it, dict):
                results[f"#{i}"] = {"status": "invalid", "error": "item 必须是对象"}
                continue
            leaf_pk_raw = it.get("leaf_pk")
            try:
                leaf_pk = int(leaf_pk_raw)
            except (TypeError, ValueError):
                results[str(leaf_pk_raw if leaf_pk_raw is not None else f"#{i}")] = {
                    "status": "invalid",
                    "error": "leaf_pk 必须是整数",
                }
                continue
            key = str(leaf_pk)
            row = rowmap.get(leaf_pk)
            if row is None:
                results[key] = {
                    "leaf_pk": leaf_pk,
                    "status": "invalid",
                    "error": "leaf_pk 不在讨论叶子列表中（先 export 确认 leaf_pk）",
                }
                continue
            text = it.get("text")
            if not isinstance(text, str) or not text.strip():
                results[key] = {"leaf_pk": leaf_pk, "status": "invalid", "error": "text 不能为空"}
                continue
            text = text.strip()
            if len(text) > 2000:
                results[key] = {
                    "leaf_pk": leaf_pk,
                    "status": "invalid",
                    "error": f"text 过长（{len(text)} 字，上限 2000）",
                }
                continue
            base = {"leaf_pk": leaf_pk, "leaf_id": row["leaf_id"], "title": row["title"]}
            try:
                already = await _discussion_finished(client, row)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                results[key] = {**base, "status": "error", "error": f"查询讨论完成状态失败: {_exc_text(e)}"}
                continue
            if already:
                results[key] = {**base, "status": "already", "finished": True}
                continue
            try:
                data = await _get_discussion(client, row)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                results[key] = {**base, "status": "error", "error": f"获取讨论失败: {_exc_text(e)}"}
                continue
            if data is None:
                results[key] = {**base, "status": "error", "error": "讨论接口未返回数据"}
                continue
            body = {
                "to_user": data.get("user_id"),
                "topic_id": data.get("id"),
                "content": {"text": text, "upload_images": [], "accessory_list": []},
            }
            try:
                resp = await client._request(
                    "POST",
                    "/v/discussion/v2/comment/",
                    json_body=body,
                    referer=f"{client.session.base_url}/pro/courselist",
                    extra_headers=client._video_headers(row["classroom_id"]),
                    retries=0,
                )
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                results[key] = {**base, "status": "error", "error": f"提交失败: {_exc_text(e)}"}
                continue
            if isinstance(resp, dict):
                ok = resp.get("code") == 0 or resp.get("success") is True
                if not ok and resp.get("success") is None and "code" not in resp:
                    ok = False
                did = None
                try:
                    did = (((resp.get("data") or {}).get("data")) or {}).get("id")
                except Exception:  # noqa: BLE001
                    did = None
                if ok:
                    # 提交成功后复核平台完成态（平台可能略有延迟，最多查 3 次）
                    finished = False
                    verify_error = ""
                    for attempt in range(3):
                        try:
                            finished = await _discussion_finished(client, row)
                            verify_error = ""
                        except SessionExpired:
                            raise
                        except Exception as e:  # noqa: BLE001
                            verify_error = _exc_text(e)
                            finished = False
                        if finished:
                            break
                        if attempt < 2:
                            await asyncio.sleep(0.5 * (attempt + 1))
                    if finished:
                        results[key] = {**base, "status": "ok", "comment_id": did, "finished": True}
                    elif verify_error:
                        results[key] = {
                            **base, "status": "ok", "comment_id": did, "finished": False,
                            "warning": f"评论已提交，但完成状态复核失败: {verify_error}",
                        }
                    else:
                        results[key] = {
                            **base, "status": "error", "comment_id": did, "finished": False,
                            "error": "评论已提交，但平台完成状态仍为未完成",
                        }
                    await asyncio.sleep(random.uniform(0.8, 1.6))
                else:
                    msg = str(resp.get("msg") or resp.get("errmsg") or _short_resp(resp))
                    results[key] = {**base, "status": "error", "error": msg, "code": resp.get("code")}
            else:
                results[key] = {**base, "status": "error", "error": f"返回异常: {str(resp)[:200]}"}

    counts = collections.Counter(r.get("status") for r in results.values())
    summary = {
        "requested": len(results),
        "ok": counts.get("ok", 0),
        "already": counts.get("already", 0),
        "invalid": counts.get("invalid", 0),
        "error": counts.get("error", 0),
    }
    return {"summary": summary, "results": results}


# ---------------------------------------------------------------------------
# 推荐阅读
# ---------------------------------------------------------------------------

async def _reading_status(client: YktClient, row: dict) -> int:
    st = await client._request(
        "GET",
        f"/mooc-api/v1/lms/learn/user_article_finish_status/{row['leaf_id']}/",
        extra_headers=client._video_headers(row["classroom_id"]),
    )
    data = st.get("data") if isinstance(st, dict) else None
    if not isinstance(data, dict):
        raise ApiError("阅读状态接口返回异常")
    return _int(data.get("finish"), 0)


async def mark_readings(client: YktClient, leaf_pks: list[int] | None = None) -> dict:
    """把推荐阅读标记为已完成（幂等）。默认处理所有未完成的阅读。"""
    rows = content_leaf_rows(types=["reading"])
    if leaf_pks:
        wanted = {int(x) for x in leaf_pks}
        rows = [r for r in rows if r["leaf_pk"] in wanted]
    results: dict[str, dict] = {}
    async with _lock("content-write"):
        for row in rows:
            key = str(row["leaf_pk"])
            base = {"leaf_pk": row["leaf_pk"], "leaf_id": row["leaf_id"], "title": row["title"]}
            try:
                finish = await _reading_status(client, row)
                if finish == 1:
                    results[key] = {**base, "status": "already", "finish": 1}
                    continue
                await client._request(
                    "GET",
                    f"/mooc-api/v1/lms/learn/user_article_finish/{row['leaf_id']}/",
                    params={"cid": row["classroom_id"], "sid": row["sku_id"]},
                    extra_headers=client._video_headers(row["classroom_id"]),
                )
                finish2 = await _reading_status(client, row)
                if finish2 == 1:
                    results[key] = {**base, "status": "ok", "finish": 1}
                else:
                    results[key] = {**base, "status": "error", "finish": finish2, "error": "标记后状态仍为未完成"}
                await asyncio.sleep(0.4)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                results[key] = {**base, "status": "error", "error": _exc_text(e)}
    counts = collections.Counter(r.get("status") for r in results.values())
    return {
        "summary": {
            "requested": len(results),
            "ok": counts.get("ok", 0),
            "already": counts.get("already", 0),
            "error": counts.get("error", 0),
        },
        "results": results,
    }


# ---------------------------------------------------------------------------
# 考试
# ---------------------------------------------------------------------------

class _ExamHttp:
    """考试站（changjiang-exam.yuketang.cn 等）的请求封装。"""

    def __init__(self, host: str, exam_id: str, cookies: dict[str, str] | None = None) -> None:
        self.host = (host or "").rstrip("/")
        self.exam_id = str(exam_id)
        self.cookies = dict(cookies or {})
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "_ExamHttp":
        self._client = httpx.AsyncClient(timeout=30.0, follow_redirects=True, trust_env=False)
        for k, v in self.cookies.items():
            if v:
                self._client.cookies.set(str(k), str(v), domain=".yuketang.cn")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            finally:
                self._client = None

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": C.UA,
            "Accept": "application/json, text/plain, */*",
            "xtbz": "cloud",
            "x-client": "web",
            "Referer": f"{self.host}/start/{self.exam_id}?isFrom=2",
        }

    async def request(
        self, method: str, path: str, *, params: dict | None = None, json_body: Any = None
    ) -> dict:
        assert self._client is not None
        try:
            r = await self._client.request(
                method, self.host + path, params=params, json=json_body, headers=self._headers()
            )
        except (httpx.TransportError, httpx.TimeoutException) as e:
            return {"errcode": -1, "errmsg": f"网络错误: {e}", "_transport": True}
        try:
            data = r.json()
            return data if isinstance(data, dict) else {"data": data, "errcode": 0}
        except Exception:  # noqa: BLE001
            return {"errcode": r.status_code, "errmsg": f"HTTP {r.status_code}", "_raw": r.text[:400]}

    async def get(self, path: str, params: dict | None = None) -> dict:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, json_body: Any = None) -> dict:
        return await self.request("POST", path, json_body=json_body)

    def jar(self) -> dict[str, str]:
        if self._client is None:
            return {}
        return {ck.name: ck.value for ck in self._client.cookies.jar if ck.value is not None}


async def _exam_login(token_data: dict, exam_id: str) -> tuple[str, dict[str, str], str]:
    """用 gen_token 的 token 登入考试站，返回 (host, cookies, next_url)。"""
    host = str(token_data.get("exam_host") or "").rstrip("/")
    if not host:
        raise ContentError("gen_token 未返回 exam_host")
    next_url = f"{host}/start/{exam_id}?isFrom=2"
    q = urllib.parse.urlencode(
        {
            "exam_id": exam_id,
            "user_id": str(token_data.get("user_id") or ""),
            "crypt": str(token_data.get("token") or ""),
            "next": next_url,
            "language": "zh",
        }
    )
    login_url = f"{host}/login?{q}"
    async with httpx.AsyncClient(follow_redirects=False, timeout=30.0, trust_env=False) as cl:
        r = await cl.get(login_url, headers={"User-Agent": C.UA, "Referer": "https://changjiang.yuketang.cn/"})
        loc = r.headers.get("location")
        if loc:
            try:
                await cl.get(urllib.parse.urljoin(login_url, loc), headers={"User-Agent": C.UA})
            except (httpx.TransportError, httpx.TimeoutException):
                pass
        cookies = {ck.name: ck.value for ck in cl.cookies.jar if ck.value is not None}
    return host, cookies, next_url


async def _exam_cover(http: _ExamHttp) -> dict:
    return await http.get("/exam_room/cover", params={"exam_id": http.exam_id})


def _parse_cover(cover: Any) -> dict:
    if not isinstance(cover, dict):
        return {
            "ok": False, "errcode": -1, "errmsg": "cover 返回异常", "data": {},
            "title": "", "limit": 0, "deadline": 0, "total_score": None,
            "problem_count": 0, "status_code": 0, "result": {},
        }
    data = cover.get("data") if isinstance(cover.get("data"), dict) else {}
    res = _json_obj(data.get("result"))
    res = res if isinstance(res, dict) else {}
    err = cover.get("errcode")
    ok = err in (0, "0", None) and "_transport" not in cover and not cover.get("_raw")
    return {
        "ok": ok,
        "errcode": _int(err, 0),
        "errmsg": str(cover.get("errmsg") or cover.get("msg") or ""),
        "data": data,
        "title": data.get("title") or "",
        "limit": _int(data.get("limit"), 0),
        "deadline": _int(data.get("deadline"), 0),
        "total_score": _num(data.get("total_score")),
        "problem_count": _int(data.get("problem_count"), 0),
        "status_code": _int(res.get("status"), 0),
        "result": res,
    }


def _apply_cover(sess: dict, cov: dict) -> None:
    if cov.get("title"):
        sess["title"] = cov["title"]
    sess["limit"] = cov.get("limit", 0)
    sess["deadline"] = cov.get("deadline", 0)
    sess["total_score"] = cov.get("total_score")
    sess["problem_count"] = cov.get("problem_count", 0)
    sess["status_code"] = cov.get("status_code", 0)
    sess["result"] = cov.get("result") or {}
    sess["submitted"] = cov.get("status_code") == 4


def _parse_problem_results(pr: Any) -> dict:
    data = pr.get("data") if isinstance(pr, dict) else None
    data = data if isinstance(data, dict) else {}
    items = data.get("problem_results") if isinstance(data.get("problem_results"), list) else []

    def _truthy(v: Any) -> bool:
        return v in (True, 1, "1", "true", "True")

    return {
        "grade": _num(data.get("grade")),
        "submit_time": data.get("submit_time") or "",
        "start_time": data.get("start_time") or "",
        "create_time": data.get("create_time") or "",
        "duration": _num(data.get("duration")),
        "auto_submit": data.get("auto_submit"),
        "problem_count": len(items),
        "correct_count": sum(1 for x in items if isinstance(x, dict) and _truthy(x.get("correct"))),
        "finished_count": sum(1 for x in items if isinstance(x, dict) and _truthy(x.get("finished"))),
        "problem_results": items,
    }


async def _refresh_exam_results(http: _ExamHttp, sess: dict) -> None:
    try:
        raw = await http.get("/exam_room/problem_results", params={"exam_id": http.exam_id})
    except Exception:  # noqa: BLE001
        return
    if isinstance(raw, dict) and _ok_errcode(raw.get("errcode")) and isinstance(raw.get("data"), dict):
        sess["results"] = _parse_problem_results(raw)


def _exam_public(sess: dict, *, include_results: bool = False) -> dict:
    res = sess.get("result") if isinstance(sess.get("result"), dict) else {}
    grade = res.get("score")
    if grade is None:
        grade = res.get("objective_grade")
    out = {
        "exam_id": str(sess.get("exam_id") or ""),
        "status": "submitted" if sess.get("submitted") else "not_submitted",
        "status_code": _int(sess.get("status_code"), 0),
        "grade": _num(grade),
        "score_finish": bool(res.get("score_finish")),
        "result": res,
        "submitted_at": (sess.get("results") or {}).get("submit_time") or sess.get("submitted_at") or "",
        "deadline": _int(sess.get("deadline"), 0),
        "limit": _int(sess.get("limit"), 0),
        "total_score": _num(sess.get("total_score")),
        "problem_count": _int(sess.get("problem_count"), 0),
        "title": sess.get("title") or "",
        "course_name": sess.get("course_name") or "",
        "message": sess.get("message") or "",
    }
    if include_results and isinstance(sess.get("results"), dict):
        rr = sess["results"]
        out["problem_results"] = rr.get("problem_results") or []
        out["results_summary"] = {
            k: rr.get(k)
            for k in (
                "grade", "duration", "auto_submit", "submit_time",
                "correct_count", "finished_count", "problem_count",
            )
        }
    return out


async def probe_exam(
    client: YktClient,
    exam_id: str,
    classroom_id: str,
    *,
    state: dict | None = None,
    save: bool = True,
) -> dict:
    """探测考试状态（开卷前先看 cover；不会调用 start_paper）。

    无本地会话时用 gen_token + login + cover 也能拿到状态（已交卷后 gen_token
    仍然可用）。返回值中 ``status`` ∈ submitted / not_submitted / unpublished / error。
    """
    exam_id = str(exam_id)
    st = state if state is not None else load_state()
    exams = st.setdefault("exams", {})
    sess = exams.get(exam_id) if isinstance(exams.get(exam_id), dict) else None

    if sess and sess.get("host") and sess.get("cookies"):
        try:
            async with _ExamHttp(sess["host"], exam_id, sess.get("cookies")) as h:
                cov = _parse_cover(await _exam_cover(h))
                if cov["ok"]:
                    _apply_cover(sess, cov)
                    sess["error"] = ""
                    if sess.get("submitted"):
                        await _refresh_exam_results(h, sess)
                    sess["updated_at"] = time.time()
                    if save:
                        save_state(st)
                    return _exam_public(sess)
        except (httpx.TransportError, httpx.TimeoutException):
            pass

    # 会话不可用或尚未登录考试站：gen_token → login → cover
    base_err = {
        "exam_id": exam_id, "status": "error", "status_code": 0, "grade": None,
        "score_finish": False, "result": {}, "submitted_at": "", "deadline": 0,
        "limit": 0, "total_score": None, "problem_count": 0, "title": "",
        "course_name": "", "message": "",
    }
    try:
        tok = await client._request(
            "POST",
            "/v/exam/gen_token",
            json_body={"exam_id": exam_id, "classroom_id": classroom_id},
            extra_headers={"xtbz": "ykt"},
        )
    except SessionExpired:
        raise
    except Exception as e:  # noqa: BLE001
        return {**base_err, "status": "error", "message": f"gen_token 请求失败: {_exc_text(e)}"}
    tok = tok if isinstance(tok, dict) else {}
    td = tok.get("data") if isinstance(tok.get("data"), dict) else {}
    if not td.get("token"):
        msg = str(tok.get("errmsg") or tok.get("msg") or "gen_token 未返回 token")
        status = "unpublished" if "ExamPublishInfo" in msg else "error"
        return {**base_err, "status": status, "message": msg}

    try:
        host, cookies, _ = await _exam_login(td, exam_id)
    except ContentError as e:
        return {**base_err, "status": "error", "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {**base_err, "status": "error", "message": f"考试站登录失败: {_exc_text(e)}"}

    if not cookies:
        return {**base_err, "status": "error", "message": "考试站登录未获取到 cookie"}

    try:
        async with _ExamHttp(host, exam_id, cookies) as h:
            cov = _parse_cover(await _exam_cover(h))
            if not cov["ok"]:
                return {
                    **base_err,
                    "status": "error",
                    "message": cov["errmsg"] or "cover 返回错误（可能考试站登录失效）",
                }
            if sess is None:
                sess = {"exam_id": exam_id}
                exams[exam_id] = sess
            sess.update(
                {
                    "exam_id": exam_id,
                    "classroom_id": str(classroom_id),
                    "host": host,
                    "cookies": cookies,
                    "error": "",
                }
            )
            _apply_cover(sess, cov)
            if sess.get("submitted"):
                await _refresh_exam_results(h, sess)
            sess["updated_at"] = time.time()
    except Exception as e:  # noqa: BLE001
        return {**base_err, "status": "error", "message": f"考试站请求失败: {_exc_text(e)}"}

    if save:
        save_state(st)
    return _exam_public(sess)


async def _find_exam_row(client: YktClient, exam_id: str) -> dict | None:
    for r in content_leaf_rows(types=["exam"]):
        try:
            info = await client.get_leaf_info(r["classroom_id"], r["leaf_id"])
        except SessionExpired:
            raise
        except Exception:  # noqa: BLE001
            continue
        ci = (info or {}).get("content_info") if isinstance(info, dict) else None
        if isinstance(ci, dict) and str(ci.get("leaf_type_id") or "") == str(exam_id):
            return {**r, "leaf_type_id": ci.get("leaf_type_id")}
    return None


def _exam_error_text(payload: Any, default: str = "") -> str:
    if not isinstance(payload, dict):
        return default or "返回异常"
    code = payload.get("errcode")
    if code in (0, "0", None) and payload.get("success") is not False:
        return ""
    msg = payload.get("errmsg") or payload.get("msg") or payload.get("message") or ""
    return str(msg or f"errcode={code}")


def _paper_data(payload: Any) -> dict | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("problems"), list):
        return data
    return None


def _start_payload(row: dict, sess: dict, *, status: str, questions: list[dict], message: str = "") -> dict:
    pub = _exam_public(sess)
    return {
        "exam_id": str(sess.get("exam_id") or row.get("leaf_type_id") or ""),
        "title": pub.get("title") or row.get("title") or "",
        "course_name": row.get("course_name") or "",
        "classroom_id": row.get("classroom_id") or "",
        "leaf_pk": row.get("leaf_pk"),
        "status": status,
        "status_code": pub.get("status_code"),
        "limit": pub.get("limit"),
        "deadline": pub.get("deadline"),
        "total_score": pub.get("total_score"),
        "problem_count": len(questions) if questions else pub.get("problem_count", 0),
        "questions": questions,
        "grade": pub.get("grade"),
        "score_finish": pub.get("score_finish"),
        "result": pub.get("result"),
        "submitted_at": pub.get("submitted_at"),
        "message": message or pub.get("message") or "",
    }


async def _normalize_paper(paper: dict) -> tuple[list[dict], dict]:
    data = paper.get("data") if isinstance(paper.get("data"), dict) else {}
    font_url = data.get("font") or ""
    mapping: dict[str, str] = {}
    if font_url:
        mapping, _ = await _font_mapping(font_url, data_dir() / EXAM_FONT_CACHE_DIRNAME)
    qs: list[dict] = []
    for p in data.get("problems") or []:
        if not isinstance(p, dict):
            continue
        opts = []
        for o in p.get("Options") or []:
            if isinstance(o, dict):
                opts.append({"key": str(o.get("key", "")), "text": _decode_plain(o.get("value") or "", mapping)})
        qs.append(
            {
                "problem_id": str(p.get("problem_id") if p.get("problem_id") is not None else ""),
                "index": _int(p.get("index"), 0),
                "type": str(p.get("TypeText") or p.get("type") or ""),
                "score": _num(p.get("Score") if p.get("Score") is not None else p.get("score")),
                "body": _decode_plain(p.get("Body") or "", mapping),
                "options": opts,
            }
        )
    meta = {
        "paper_title": data.get("title") or "",
        "limit": _int(data.get("limit"), 0),
        "deadline": _int(data.get("deadline"), 0),
        "total_score": _num(data.get("total_score")),
        "problem_count": len(qs),
    }
    return qs, meta


async def start_exam(client: YktClient, exam_id: str) -> dict:
    """开始考试并返回试题（若已交卷则返回 submitted，不会重新开卷）。

    会先检查本地会话与 cover；如果之前已经 start 过（本地有题目缓存）直接返回
    缓存试题。试卷查看接口（show_paper）在交卷后会被平台拒绝（10007），这属于
    正常状态。
    """
    exam_id = str(exam_id).strip()
    if not exam_id:
        raise ContentError("exam_id 不能为空")
    async with _lock("content-write"):
        row = await _find_exam_row(client, exam_id)
        if row is None:
            raise ContentError(f"未找到考试 {exam_id}（先 sync 课程，并确认 exam_id 正确）")
        st = load_state()
        exams = st.setdefault("exams", {})
        sess = exams.get(exam_id) if isinstance(exams.get(exam_id), dict) else None

        # 1) 已有会话：先看 cover（幂等保护，同时刷新状态）
        if sess and sess.get("host") and sess.get("cookies"):
            try:
                async with _ExamHttp(sess["host"], exam_id, sess.get("cookies")) as h:
                    cov = _parse_cover(await _exam_cover(h))
                    if cov["ok"]:
                        _apply_cover(sess, cov)
                        sess.setdefault("title", row["title"])
                        sess["course_name"] = row["course_name"]
                        if sess.get("submitted"):
                            await _refresh_exam_results(h, sess)
                            sess["updated_at"] = time.time()
                            save_state(st)
                            return _start_payload(
                                row, sess, status="submitted",
                                questions=sess.get("questions") or [],
                            )
                        qs = sess.get("questions") or []
                        if qs:
                            sess["updated_at"] = time.time()
                            save_state(st)
                            return _start_payload(row, sess, status="in_progress", questions=qs)
                        # 有会话但没有题目缓存：尝试 show_paper
                        sp = await h.get("/exam_room/show_paper", params={"exam_id": exam_id})
                        if _paper_data(sp):
                            qs2, meta = await _normalize_paper(sp)
                            sess["questions"] = qs2
                            sess.update(meta)
                            sess["updated_at"] = time.time()
                            save_state(st)
                            return _start_payload(row, sess, status="in_progress", questions=qs2)
            except (httpx.TransportError, httpx.TimeoutException):
                pass
            except SessionExpired:
                raise

        # 2) 重新拿考试站 token → 登录 → cover
        try:
            tok = await client._request(
                "POST",
                "/v/exam/gen_token",
                json_body={"exam_id": exam_id, "classroom_id": row["classroom_id"]},
                extra_headers={"xtbz": "ykt"},
            )
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            return {
                **_start_payload(row, {"exam_id": exam_id, "title": row["title"]}, status="error", questions=[]),
                "message": f"gen_token 请求失败: {_exc_text(e)}",
            }
        tok = tok if isinstance(tok, dict) else {}
        td = tok.get("data") if isinstance(tok.get("data"), dict) else {}
        if not td.get("token"):
            msg = str(tok.get("errmsg") or tok.get("msg") or "gen_token 未返回 token")
            status = "unpublished" if "ExamPublishInfo" in msg else "error"
            return {
                **_start_payload(row, {"exam_id": exam_id, "title": row["title"]}, status=status, questions=[]),
                "message": msg,
            }
        try:
            host, cookies, _ = await _exam_login(td, exam_id)
        except Exception as e:  # noqa: BLE001
            return {
                **_start_payload(row, {"exam_id": exam_id, "title": row["title"]}, status="error", questions=[]),
                "message": f"考试站登录失败: {_exc_text(e)}",
            }
        if not cookies:
            return {
                **_start_payload(row, {"exam_id": exam_id, "title": row["title"]}, status="error", questions=[]),
                "message": "考试站登录未获取到 cookie",
            }

        try:
            async with _ExamHttp(host, exam_id, cookies) as h:
                cov = _parse_cover(await _exam_cover(h))
                if not cov["ok"]:
                    return {
                        **_start_payload(row, {"exam_id": exam_id, "title": row["title"]}, status="error", questions=[]),
                        "message": cov["errmsg"] or "cover 返回错误",
                    }
                if sess is None:
                    sess = {"exam_id": exam_id}
                    exams[exam_id] = sess
                sess.update(
                    {
                        "exam_id": exam_id,
                        "leaf_pk": row["leaf_pk"],
                        "classroom_id": row["classroom_id"],
                        "course_name": row["course_name"],
                        "title": cov.get("title") or row["title"],
                        "host": host,
                        "cookies": cookies,
                        "error": "",
                    }
                )
                _apply_cover(sess, cov)
                if sess.get("submitted"):
                    await _refresh_exam_results(h, sess)
                    sess["updated_at"] = time.time()
                    save_state(st)
                    return _start_payload(
                        row, sess, status="submitted", questions=sess.get("questions") or []
                    )

                # 未交卷：开卷（或补拉试题）
                err = ""
                sp_raw = None
                qs = sess.get("questions") or []
                if not qs:
                    started = await h.post("/exam_room/start_paper", json_body={"exam_id": exam_id})
                    err = _exam_error_text(started)
                    if not err:
                        await h.get("/exam_room/refresh_time", params={"exam_id": exam_id})
                    sp_raw = await h.get("/exam_room/show_paper", params={"exam_id": exam_id})
                    pd = _paper_data(sp_raw)
                    if pd is None:
                        msg = _exam_error_text(sp_raw) or err or "show_paper 未返回试题"
                        sess["message"] = msg
                        sess["updated_at"] = time.time()
                        save_state(st)
                        return _start_payload(row, sess, status="error", questions=[], message=msg)
                    qs, meta = await _normalize_paper(sp_raw)
                    sess["questions"] = qs
                    sess.update(meta)
                    sess["message"] = ""
                    if meta.get("limit"):
                        sess["limit"] = meta["limit"]
                    if meta.get("deadline"):
                        sess["deadline"] = meta["deadline"]
                    if meta.get("total_score") is not None:
                        sess["total_score"] = meta["total_score"]
                sess["updated_at"] = time.time()
                save_state(st)
                return _start_payload(row, sess, status="in_progress", questions=qs)
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            return {
                **_start_payload(row, {"exam_id": exam_id, "title": row["title"]}, status="error", questions=[]),
                "message": f"考试站请求失败: {_exc_text(e)}",
            }


async def submit_exam(client: YktClient, exam_id: str, answers: dict) -> dict:
    """交卷：逐题提交 answer_problem（每批 10 题）→ submit_paper → 回查 cover。

    若 cover 显示已交卷（status==4），直接返回 already_submitted，不会重复提交。
    若题目未答全或格式不对，返回 status=invalid（不会提交半套答案）。
    """
    exam_id = str(exam_id).strip()
    if not exam_id:
        raise ContentError("exam_id 不能为空")
    if not isinstance(answers, dict) or not answers:
        raise ContentError("answers 不能为空（problem_id -> 答案）")

    async with _lock("content-write"):
        st = load_state()
        exams = st.setdefault("exams", {})
        sess = exams.get(exam_id) if isinstance(exams.get(exam_id), dict) else None
        if not sess or not sess.get("questions") or not sess.get("host") or not sess.get("cookies"):
            row = await _find_exam_row(client, exam_id)
            if row is None:
                raise ContentError(f"未找到考试 {exam_id}")
            pr = await probe_exam(client, exam_id, row["classroom_id"], state=st)
            if pr.get("status") == "submitted":
                return {"exam_id": exam_id, **pr, "status": "already_submitted", "submitted_count": 0}
            raise ContentError("尚未开卷或缺少本地试题缓存：请先调用 exam start <exam_id>")

        async with _ExamHttp(sess["host"], exam_id, sess.get("cookies")) as h:
            cov = _parse_cover(await _exam_cover(h))
            if cov["ok"]:
                _apply_cover(sess, cov)
            if sess.get("submitted"):
                await _refresh_exam_results(h, sess)
                save_state(st)
                return {
                    "exam_id": exam_id,
                    **_exam_public(sess),
                    "status": "already_submitted",
                    "submitted_count": 0,
                }

            qs = sess.get("questions") or []
            qmap = {str(q.get("problem_id")): q for q in qs if isinstance(q, dict)}
            clean: dict[str, Any] = {}
            for k, v in answers.items():
                clean[str(k).strip()] = v
            missing: list[str] = []
            invalid: list[dict] = []
            from_answers: list[str] = []
            for pid in qmap:
                if pid not in clean:
                    missing.append(pid)

            normalized: dict[str, list[str]] = {}
            for pid, q in qmap.items():
                if pid not in clean:
                    continue
                ans = clean[pid]
                norm, err = normalize_answer(
                    q.get("type"), ans, [o.get("key") for o in (q.get("options") or [])]
                )
                if err is not None or norm is None:
                    invalid.append({"problem_id": pid, "error": err or "答案格式不正确"})
                    continue
                normalized[pid] = norm
                from_answers.append(pid)
            extra = [pid for pid in clean if pid not in qmap]
            if missing or invalid or extra:
                return {
                    "exam_id": exam_id,
                    "status": "invalid",
                    "missing": missing,
                    "invalid": invalid,
                    "unknown": extra,
                    "message": "答案不完整或格式不正确，未提交任何内容",
                    "answers": {k: normalized.get(k) for k in qmap if k in normalized},
                }

            results: list[dict] = []
            now_ms = int(time.time() * 1000)
            for q in qs:
                pid = str(q.get("problem_id"))
                results.append(
                    {
                        "problem_id": q.get("problem_id"),
                        "result": normalized[pid],
                        "time": now_ms,
                    }
                )

            batch_size = 10
            for i in range(0, len(results), batch_size):
                batch = results[i : i + batch_size]
                resp = await h.post(
                    "/exam_room/answer_problem",
                    json_body={"results": batch, "exam_id": exam_id, "record": []},
                )
                err = _exam_error_text(resp)
                if err:
                    save_state(st)
                    return {
                        "exam_id": exam_id,
                        "status": "failed",
                        "errcode": resp.get("errcode"),
                        "errmsg": err,
                        "message": f"answer_problem 失败: {err}",
                        "submitted_count": 0,
                        "answers": {k: normalized[k] for k in qmap},
                    }
                await asyncio.sleep(0.6)

            sp = await h.post(
                "/exam_room/submit_paper",
                json_body={"results": results, "exam_id": exam_id},
            )
            err = _exam_error_text(sp)
            if err:
                save_state(st)
                return {
                    "exam_id": exam_id,
                    "status": "failed",
                    "errcode": sp.get("errcode"),
                    "errmsg": err,
                    "message": f"submit_paper 失败: {err}",
                    "submitted_count": 0,
                    "answers": {k: normalized[k] for k in qmap},
                }
            await asyncio.sleep(1.5)
            cov2 = _parse_cover(await _exam_cover(h))
            if cov2["ok"]:
                _apply_cover(sess, cov2)
            if sess.get("submitted"):
                await _refresh_exam_results(h, sess)
                sess["updated_at"] = time.time()
                sess["message"] = ""
                save_state(st)
                return {
                    "exam_id": exam_id,
                    **_exam_public(sess),
                    "status": "submitted",
                    "submitted_count": len(results),
                    "answers": {k: normalized[k] for k in qmap},
                }
            sess["updated_at"] = time.time()
            save_state(st)
            return {
                "exam_id": exam_id,
                **_exam_public(sess),
                "status": "failed",
                "message": "submit_paper 已返回，但 cover 未显示已交卷；请调用 exam status 复核，如仍未交卷可重新 submit",
                "submitted_count": len(results),
                "answers": {k: normalized[k] for k in qmap},
            }


async def exam_status(client: YktClient, exam_id: str | None = None) -> dict:
    """列出考试状态（含已交卷的成绩汇总与逐题结果）。默认全部考试。"""
    rows = content_leaf_rows(types=["exam"])
    st = load_state()
    out: list[dict] = []
    want = str(exam_id).strip() if exam_id else ""
    for row in rows:
        try:
            info = await client.get_leaf_info(row["classroom_id"], row["leaf_id"])
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            out.append(
                {
                    "exam_id": "", "leaf_pk": row["leaf_pk"], "title": row["title"],
                    "course_name": row["course_name"], "status": "error",
                    "message": f"leaf_info 失败: {_exc_text(e)}",
                }
            )
            continue
        ci = (info or {}).get("content_info") if isinstance(info, dict) else None
        ltid = ci.get("leaf_type_id") if isinstance(ci, dict) else None
        if ltid is None:
            out.append(
                {
                    "exam_id": "", "leaf_pk": row["leaf_pk"], "title": row["title"],
                    "course_name": row["course_name"], "status": "error",
                    "message": "缺少 leaf_type_id（考试可能未发布）",
                }
            )
            continue
        eid = str(ltid)
        if want and eid != want:
            continue
        try:
            pr = await probe_exam(client, eid, row["classroom_id"], state=st, save=False)
        except SessionExpired:
            raise
        except Exception as e:  # noqa: BLE001
            pr = {"exam_id": eid, "status": "error", "message": _exc_text(e)}
        sess = st.get("exams", {}).get(eid) if isinstance(st.get("exams"), dict) else None
        item = {
            "exam_id": eid,
            "leaf_pk": row["leaf_pk"],
            "leaf_type_id": ltid,
            "title": pr.get("title") or row["title"],
            "course_name": row["course_name"],
            **{k: pr.get(k) for k in (
                "status", "status_code", "grade", "score_finish", "result",
                "submitted_at", "deadline", "limit", "total_score", "problem_count", "message",
            )},
        }
        if sess and isinstance(sess.get("results"), dict):
            item["results_summary"] = {
                k: sess["results"].get(k)
                for k in (
                    "grade", "duration", "auto_submit", "submit_time", "start_time",
                    "correct_count", "finished_count", "problem_count",
                )
            }
            item["problem_results"] = sess["results"].get("problem_results") or []
        out.append(item)
    save_state(st)
    return {"exams": out}


# ---------------------------------------------------------------------------
# 导出（完整 / 概览）
# ---------------------------------------------------------------------------

def _new_summary() -> dict:
    return {
        "homework": {
            "leaves": 0, "problems": 0, "submitted": 0, "remaining": 0,
            "score": 0.0, "max_score": 0.0, "unfinished_leaves": [],
        },
        "discussions": {"leaves": 0, "replied": 0, "unreplied": []},
        "readings": {"leaves": 0, "finished": 0, "unfinished": []},
        "exams": {"leaves": 0, "submitted": 0, "not_submitted": [], "unpublished": [], "error": []},
        "courses": [],
        "errors": [],
    }


def _new_course_acc(row: dict) -> dict:
    return {
        "course_pk": row["course_pk"],
        "course_name": row["course_name"],
        "homework": {"leaves": 0, "problems": 0, "submitted": 0, "remaining": 0},
        "discussions": {"leaves": 0, "replied": 0},
        "readings": {"leaves": 0, "finished": 0},
        "exams": {"leaves": 0, "submitted": 0},
    }


async def export_content(
    client: YktClient,
    *,
    raw: bool = False,
    summary_only: bool = False,
    course_id: int | None = None,
    types: Any = None,
    probe_exams: bool = True,
) -> dict:
    """导出所有（或筛选的）非视频内容及完成状态。

    - ``summary_only=True`` 时仍会访问平台核对状态，但只返回 summary（不返回逐题内容）。
    - 作业题面先按 ``data.font`` 取字体映射再解码；``raw=True`` 附带平台原始字段。
    - 考试默认探测状态（cover），7 场已交卷会显示 submitted，2 场未发布显示 unpublished。
    """
    rows = content_leaf_rows(course_id=course_id, types=types)
    wanted = _normalize_types(types)
    out: dict[str, Any] = {
        "generated_at": _now(),
        "summary": None,
        "homework": [],
        "discussions": [],
        "readings": [],
        "exams": [],
    }
    summary = _new_summary()
    errors: list[dict] = summary["errors"]
    state = load_state()
    state.setdefault("exams", {})
    index_updated: dict[str, dict] | None = {} if not summary_only else None
    cache_dir = data_dir() / FONT_CACHE_DIRNAME
    course_accs: dict[int, dict] = {}

    def acc(row: dict) -> dict:
        pk = row["course_pk"]
        if pk not in course_accs:
            course_accs[pk] = _new_course_acc(row)
        return course_accs[pk]

    def add_error(kind: str, base: dict, msg: str) -> None:
        errors.append(
            {
                "type": kind,
                "course_pk": base["course_pk"],
                "course_name": base["course_name"],
                "leaf_pk": base["leaf_pk"],
                "leaf_id": base["leaf_id"],
                "title": base["title"],
                "error": msg,
            }
        )

    for row in rows:
        base = _base_public(row)
        kind = row["type"]
        ca = acc(row)
        need_info = (not summary_only) or kind in ("homework", "exam")
        info: Any = None
        if need_info:
            try:
                info = await client.get_leaf_info(row["classroom_id"], row["leaf_id"])
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                add_error(kind, base, f"leaf_info 失败: {_exc_text(e)}")
                info = None
        ci = info.get("content_info") if isinstance(info, dict) else None
        ci = ci if isinstance(ci, dict) else {}
        ltid = ci.get("leaf_type_id")

        if kind == "homework":
            h = summary["homework"]
            ch = ca["homework"]
            h["leaves"] += 1
            ch["leaves"] += 1
            item = dict(base)
            if ltid is None:
                msg = "缺少 leaf_type_id（leaf_info 失败或为空）"
                add_error(kind, base, msg)
                if not summary_only:
                    item.update({"error": msg, "problems": [], "problem_count": 0})
                    out["homework"].append(item)
                continue
            item["leaf_type_id"] = ltid
            item["score_evaluation"] = ci.get("score_evaluation")
            try:
                d = await _get_exercise_data(client, row["classroom_id"], ltid)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                msg = f"获取作业失败: {_exc_text(e)}"
                add_error(kind, base, msg)
                if not summary_only:
                    item.update({"error": msg, "problems": [], "problem_count": 0})
                    out["homework"].append(item)
                continue
            raw_probs = _parse_exercise_problems(d.get("problems") or [])
            n = len(raw_probs)
            submitted = sum(1 for p in raw_probs if p["user"]["submitted"])
            rem = n - submitted
            total_score = sum(float(p["user"]["my_score"] or 0) for p in raw_probs if p["user"]["submitted"])
            total_max = sum(float(p["score"] or 0) for p in raw_probs)
            h["problems"] += n
            h["submitted"] += submitted
            h["remaining"] += rem
            h["score"] = _num(float(h["score"]) + total_score) or 0
            h["max_score"] = _num(float(h["max_score"]) + total_max) or 0
            ch["problems"] += n
            ch["submitted"] += submitted
            ch["remaining"] += rem
            if rem > 0:
                h["unfinished_leaves"].append(
                    {
                        "leaf_pk": base["leaf_pk"], "leaf_id": base["leaf_id"],
                        "title": base["title"], "course_name": base["course_name"],
                        "remaining": rem,
                    }
                )
            if index_updated is not None:
                for pr in raw_probs:
                    if pr["problem_id"]:
                        index_updated[pr["problem_id"]] = {
                            "leaf_pk": base["leaf_pk"],
                            "leaf_type_id": ltid,
                            "classroom_id": row["classroom_id"],
                            "type": pr["type"],
                        }
            if not summary_only:
                font_url = d.get("font") or ""
                mapping: dict[str, str] = {}
                if font_url:
                    mapping, derr = await _font_mapping(font_url, cache_dir)
                    if derr:
                        add_error(kind, base, derr)
                        item["decode_error"] = derr
                item.update(
                    {
                        "description": _decode_plain(d.get("description") or "", mapping),
                        "show_answer": d.get("show_answer"),
                        "exercise_id": d.get("exercise_id"),
                        "problem_count": n,
                        "submitted": submitted,
                        "remaining": rem,
                        "score": _num(total_score),
                        "max_score": _num(total_max),
                        "problems": [_public_problem(pr, mapping, raw=raw) for pr in raw_probs],
                    }
                )
                if raw:
                    item["raw"] = {"data": d}
                out["homework"].append(item)

        elif kind == "discussion":
            dsum = summary["discussions"]
            cd = ca["discussions"]
            dsum["leaves"] += 1
            cd["leaves"] += 1
            item = dict(base)
            finished: bool | None = None
            ferr = None
            try:
                finished = await _discussion_finished(client, row)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                ferr = f"获取讨论完成状态失败: {_exc_text(e)}"
            try:
                data = await _get_discussion(client, row)
                derr = None
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                data = None
                derr = f"获取讨论失败: {_exc_text(e)}"
            if data is None:
                add_error(kind, base, derr or "讨论接口未返回数据")
                if not summary_only:
                    item["error"] = derr or "讨论接口未返回数据"
                    out["discussions"].append(item)
                continue
            if ferr:
                add_error(kind, base, ferr)
            ucn = _int(data.get("user_comment_num"), 0)
            replied = finished is True
            if replied:
                dsum["replied"] += 1
                cd["replied"] += 1
            else:
                dsum["unreplied"].append(
                    {
                        "leaf_pk": base["leaf_pk"], "leaf_id": base["leaf_id"],
                        "title": base["title"], "course_name": base["course_name"],
                    }
                )
            if not summary_only:
                content = data.get("content") if isinstance(data.get("content"), dict) else {}
                item.update(
                    {
                        "topic_id": data.get("id"),
                        "topic_user_id": data.get("user_id"),
                        "user_comment_num": ucn,
                        "commented": _int(data.get("commented"), 0),
                        "finished": replied,
                        "replied": replied,
                        "prompt": _plain(ci.get("context") or ""),
                        "topic_text": _plain(content.get("text") or ""),
                    }
                )
                if raw:
                    item["raw"] = {"leaf_info": info, "discussion": data}
                out["discussions"].append(item)

        elif kind == "reading":
            rsum = summary["readings"]
            cr = ca["readings"]
            rsum["leaves"] += 1
            cr["leaves"] += 1
            item = dict(base)
            try:
                finish = await _reading_status(client, row)
                rerr = None
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                finish = -1
                rerr = f"获取阅读状态失败: {_exc_text(e)}"
            if rerr:
                add_error(kind, base, rerr)
                if not summary_only:
                    item["error"] = rerr
                    out["readings"].append(item)
                continue
            if finish == 1:
                rsum["finished"] += 1
                cr["finished"] += 1
            else:
                rsum["unfinished"].append(
                    {
                        "leaf_pk": base["leaf_pk"], "leaf_id": base["leaf_id"],
                        "title": base["title"], "course_name": base["course_name"],
                    }
                )
            if not summary_only:
                item.update(
                    {
                        "finish": finish,
                        "finished": finish == 1,
                        "prompt": _plain(ci.get("context") or ""),
                    }
                )
                if raw:
                    item["raw"] = {"leaf_info": info}
                out["readings"].append(item)

        elif kind == "exam":
            esum = summary["exams"]
            ce = ca["exams"]
            esum["leaves"] += 1
            ce["leaves"] += 1
            item = dict(base)
            if ltid is None:
                msg = "缺少 exam_id（leaf_info 失败或为空）"
                add_error(kind, base, msg)
                esum["error"].append({**{k: base[k] for k in ("leaf_pk", "title", "course_name")}, "error": msg})
                if not summary_only:
                    item.update({"error": msg, "status": "error", "exam_id": ""})
                    out["exams"].append(item)
                continue
            eid = str(ltid)
            item["leaf_type_id"] = ltid
            item["exam_id"] = eid
            if not probe_exams:
                if not summary_only:
                    item.update({"status": "unknown"})
                    out["exams"].append(item)
                continue
            try:
                pr = await probe_exam(client, eid, row["classroom_id"], state=state, save=False)
            except SessionExpired:
                raise
            except Exception as e:  # noqa: BLE001
                pr = {"exam_id": eid, "status": "error", "message": _exc_text(e)}
            pstatus = pr.get("status") or "error"
            if pstatus == "submitted":
                esum["submitted"] += 1
                ce["submitted"] += 1
            elif pstatus == "unpublished":
                esum["unpublished"].append(
                    {"exam_id": eid, "leaf_pk": base["leaf_pk"], "title": base["title"], "message": pr.get("message", "")}
                )
            elif pstatus == "error":
                esum["error"].append(
                    {"exam_id": eid, "leaf_pk": base["leaf_pk"], "title": base["title"], "message": pr.get("message", "")}
                )
                add_error(kind, base, pr.get("message") or "考试状态探测失败")
            else:
                esum["not_submitted"].append(
                    {"exam_id": eid, "leaf_pk": base["leaf_pk"], "title": base["title"], "status": pstatus}
                )
            if not summary_only:
                item.update(
                    {
                        k: pr.get(k)
                        for k in (
                            "status", "status_code", "grade", "score_finish", "result",
                            "submitted_at", "deadline", "limit", "total_score", "problem_count", "message",
                        )
                    }
                )
                sess = state.get("exams", {}).get(eid) if isinstance(state.get("exams"), dict) else None
                if sess and isinstance(sess.get("results"), dict):
                    rr = sess["results"]
                    item["results_summary"] = {
                        k: rr.get(k)
                        for k in ("grade", "correct_count", "finished_count", "problem_count", "submit_time")
                    }
                out["exams"].append(item)

    summary["score"] = _num(summary["homework"]["score"]) or 0
    summary["max_score"] = _num(summary["homework"]["max_score"]) or 0
    summary["homework"]["score"] = summary["score"]
    summary["homework"]["max_score"] = summary["max_score"]
    # 顶层摘要（方便一眼看全貌）
    summary["total_leaves"] = {
        "homework": summary["homework"]["leaves"],
        "discussions": summary["discussions"]["leaves"],
        "readings": summary["readings"]["leaves"],
        "exams": summary["exams"]["leaves"],
    }
    summary["homework"]["completed_leaves"] = (
        summary["homework"]["leaves"] - len(summary["homework"]["unfinished_leaves"])
    )
    summary["courses"] = [course_accs[k] for k in course_accs]

    if index_updated is not None:
        state["homework_index"] = {"updated_at": _now(), "problems": index_updated}
    save_state(state)
    out["summary"] = summary
    return out


async def overview_content(client: YktClient) -> dict:
    """只返回状态概览（不会返回逐题内容）。"""
    res = await export_content(client, summary_only=True)
    return {"generated_at": res["generated_at"], "summary": res["summary"]}
