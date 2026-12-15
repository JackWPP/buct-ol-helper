"""内容工具 API：作业 / 讨论 / 阅读 / 考试（挂载在 /api/content/*）。

路由统一把平台异常翻译成 HTTP 状态码：
- 登录过期 → 401（并触发 runtime 的过期处理）
- 参数 / 前置条件错误（ContentError）→ 400
- 其它平台错误 → 502
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..db import log_event
from ..yuketang import content as content_mod
from ..yuketang.client import SessionExpired

router = APIRouter(prefix="/content", tags=["content"])


def _client(request: Request):
    runtime = request.app.state.runtime
    if not runtime.logged_in:
        raise HTTPException(status_code=401, detail="尚未登录或登录已过期，请先扫码登录")
    return runtime, runtime.client


async def _expired(runtime: Any) -> None:
    try:
        await runtime._on_session_expired()  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass


def _ensure_dict(value: Any, name: str) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"{name} 不是合法 JSON 对象")
        if isinstance(parsed, dict):
            return parsed
    raise HTTPException(status_code=400, detail=f"{name} 必须是 JSON 对象（problem_id -> 答案）")


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------

class HomeworkSubmitBody(BaseModel):
    answers: Any
    dry_run: bool = False


class DiscussionReplyBody(BaseModel):
    items: Any


class ReadingMarkBody(BaseModel):
    leaf_pks: Any = None


class ExamStartBody(BaseModel):
    exam_id: str


class ExamSubmitBody(BaseModel):
    exam_id: str
    answers: Any


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@router.get("/export")
async def content_export(
    request: Request,
    raw: bool = False,
    summary_only: bool = False,
    course_id: int | None = None,
    types: str = "",
    probe_exams: bool = True,
):
    runtime, client = _client(request)
    try:
        return await content_mod.export_content(
            client,
            raw=raw,
            summary_only=summary_only,
            course_id=course_id,
            types=types or None,
            probe_exams=probe_exams,
        )
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"导出内容失败：{type(e).__name__}: {e}")


@router.get("/overview")
async def content_overview(request: Request):
    runtime, client = _client(request)
    try:
        return await content_mod.overview_content(client)
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"获取概览失败：{type(e).__name__}: {e}")


@router.post("/homework/submit")
async def content_homework_submit(body: HomeworkSubmitBody, request: Request):
    runtime, client = _client(request)
    answers = _ensure_dict(body.answers, "answers")
    try:
        res = await content_mod.submit_homework(client, answers, dry_run=bool(body.dry_run))
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"作业提交失败：{type(e).__name__}: {e}")
    s = res.get("summary") or {}
    try:
        log_event(
            "info",
            "content",
            (
                f"作业提交：请求 {s.get('requested', 0)}，成功 {s.get('ok', 0)}，"
                f"已提交 {s.get('already', 0)}，无效 {s.get('invalid', 0)}，"
                f"缺失 {s.get('missing', 0)}，错误 {s.get('error', 0)}"
                + ("（dry_run 演练）" if res.get("dry_run") else "")
            ),
            data={"summary": s},
        )
    except Exception:  # noqa: BLE001
        pass
    return res


@router.post("/discussion/reply")
async def content_discussion_reply(body: DiscussionReplyBody, request: Request):
    runtime, client = _client(request)
    items = body.items
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="items 不是合法 JSON")
    if isinstance(items, dict):
        items = items.get("items")
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail='items 必须是列表，形如 [{"leaf_pk": 54, "text": "..."}]')
    try:
        res = await content_mod.reply_discussions(client, items)
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"讨论回复失败：{type(e).__name__}: {e}")
    s = res.get("summary") or {}
    try:
        log_event(
            "info",
            "content",
            (
                f"讨论回复：请求 {s.get('requested', 0)}，成功 {s.get('ok', 0)}，"
                f"已回复 {s.get('already', 0)}，无效 {s.get('invalid', 0)}，错误 {s.get('error', 0)}"
            ),
            data={"summary": s},
        )
    except Exception:  # noqa: BLE001
        pass
    return res


@router.post("/reading/mark")
async def content_reading_mark(body: ReadingMarkBody, request: Request):
    runtime, client = _client(request)
    pks = body.leaf_pks
    if isinstance(pks, str):
        pks = [p.strip() for p in pks.replace("，", ",").split(",") if p.strip()]
    if pks is not None:
        if not isinstance(pks, list):
            raise HTTPException(status_code=400, detail="leaf_pks 必须是整数列表")
        try:
            pks = [int(x) for x in pks]
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="leaf_pks 必须是整数列表")
        if not pks:
            pks = None
    try:
        res = await content_mod.mark_readings(client, pks)
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"阅读标记失败：{type(e).__name__}: {e}")
    s = res.get("summary") or {}
    try:
        log_event(
            "info",
            "content",
            f"阅读标记：请求 {s.get('requested', 0)}，新完成 {s.get('ok', 0)}，已完成 {s.get('already', 0)}，错误 {s.get('error', 0)}",
            data={"summary": s},
        )
    except Exception:  # noqa: BLE001
        pass
    return res


@router.post("/exam/start")
async def content_exam_start(body: ExamStartBody, request: Request):
    runtime, client = _client(request)
    try:
        res = await content_mod.start_exam(client, body.exam_id)
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"开始考试失败：{type(e).__name__}: {e}")
    try:
        log_event(
            "info",
            "content",
            f"考试开卷/查题：{res.get('title') or res.get('exam_id')} → {res.get('status')}（{res.get('problem_count', 0)} 题）",
            data={"exam_id": res.get("exam_id"), "status": res.get("status")},
        )
    except Exception:  # noqa: BLE001
        pass
    return res


@router.post("/exam/submit")
async def content_exam_submit(body: ExamSubmitBody, request: Request):
    runtime, client = _client(request)
    answers = _ensure_dict(body.answers, "answers")
    try:
        res = await content_mod.submit_exam(client, body.exam_id, answers)
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"交卷失败：{type(e).__name__}: {e}")
    try:
        log_event(
            "info" if res.get("status") in ("submitted", "already_submitted") else "warning",
            "content",
            f"考试交卷：{body.exam_id} → {res.get('status')}（提交 {res.get('submitted_count', 0)} 题）",
            data={"exam_id": body.exam_id, "status": res.get("status"), "submitted_count": res.get("submitted_count")},
        )
    except Exception:  # noqa: BLE001
        pass
    return res


@router.get("/exam/status")
async def content_exam_status(request: Request, exam_id: str = ""):
    runtime, client = _client(request)
    try:
        return await content_mod.exam_status(client, exam_id or None)
    except SessionExpired:
        await _expired(runtime)
        raise HTTPException(status_code=401, detail="登录已过期，请重新扫码登录")
    except content_mod.ContentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"获取考试状态失败：{type(e).__name__}: {e}")
