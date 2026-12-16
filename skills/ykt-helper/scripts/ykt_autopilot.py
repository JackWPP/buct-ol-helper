#!/usr/bin/env python3
"""Agent Autopilot companion CLI for the ykt-helper skill.

Examples:
    python3 ykt_autopilot.py prepare --workdir ./run
    python3 ykt_autopilot.py validate --workdir ./run --available
    python3 ykt_autopilot.py homework --workdir ./run course-2-hw-1
    python3 ykt_autopilot.py qr-create --workdir ./run
    python3 ykt_autopilot.py watch --workdir ./run
    python3 ykt_autopilot.py verify --workdir ./run --refresh
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
import urllib.parse
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from autopilot_core import (
    AnswerError,
    Service,
    ServiceError,
    chunks,
    compact_problem,
    eprint,
    now_iso,
    partition_leaves,
    read_json,
    stamp,
    validate_answer_file,
    write_json,
)


def ensure_dirs(root: Path) -> None:
    for rel in (
        "tasks",
        "answers/homework",
        "answers/discussions",
        "answers/exams",
        "notes",
        "normalized",
        "state",
        "receipts/homework",
        "receipts/discussions",
        "receipts/exams",
        "snapshots",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)


def load_manifest(root: Path) -> dict[str, Any]:
    path = root / "manifest.json"
    if not path.exists():
        raise SystemExit(f"缺少 {path}，请先执行 prepare")
    return read_json(path)


def find_entry(manifest: dict[str, Any], part_id: str) -> dict[str, Any]:
    for entry in manifest.get("homework", []) + manifest.get("discussions", []) + manifest.get("exams", []):
        if entry.get("part_id") == part_id:
            return entry
    raise SystemExit(f"manifest 中没有任务 {part_id}")


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# prepare / start-exam
# ---------------------------------------------------------------------------


def cmd_prepare(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    params: dict[str, Any] = {}
    if args.course_id is not None:
        params["course_id"] = args.course_id
    if args.types:
        params["types"] = args.types
    if args.no_probe_exams:
        params["probe_exams"] = "false"
    print("调用 /api/content/export（耗时操作，最多等待 900 秒）…", flush=True)
    data = svc.get("/api/content/export", params=params, timeout=900.0)
    write_json(root / "content-export.json", data)
    manifest: dict[str, Any] = {
        "generated_at": data.get("generated_at") or now_iso(),
        "prepared_at": now_iso(),
        "max_questions_per_homework_part": args.max_questions,
        "homework": [],
        "discussions": [],
        "readings": [],
        "exams": [],
    }
    by_course: dict[int, dict[str, Any]] = {}
    for hw in data.get("homework", []):
        pk = int(hw["course_pk"])
        by_course.setdefault(pk, {"course_pk": pk, "course_name": hw["course_name"], "homework": []})["homework"].append(
            {
                "leaf_pk": hw["leaf_pk"],
                "leaf_id": hw.get("leaf_id"),
                "title": hw.get("title", ""),
                "description": hw.get("description", ""),
                "problems": [compact_problem(p) for p in hw.get("problems", [])],
            }
        )
    for pk, course in sorted(by_course.items()):
        groups = partition_leaves(course["homework"], args.max_questions)
        for index, group in enumerate(groups, 1):
            part_id = f"course-{pk}-hw-{index}"
            problems = [p for leaf in group for p in leaf["problems"]]
            payload = {
                "assignment": "homework",
                "part_id": part_id,
                "course_pk": pk,
                "course_name": course["course_name"],
                "problem_count": len(problems),
                "homework": group,
            }
            task_rel = f"tasks/{part_id}.json"
            answer_rel = f"answers/homework/{part_id}.json"
            write_json(root / task_rel, payload)
            manifest["homework"].append(
                {
                    "kind": "homework",
                    "part_id": part_id,
                    "task_file": task_rel,
                    "answer_file": answer_rel,
                    "notes_file": f"notes/{part_id}.md",
                    "course_pk": pk,
                    "course_name": course["course_name"],
                    "homework_leaves": [leaf["leaf_pk"] for leaf in group],
                    "homework_titles": [leaf["title"] for leaf in group],
                    "problem_count": len(problems),
                    "types": dict(Counter(str(p.get("type")) for p in problems)),
                }
            )
    discussions_by_course: dict[int, list[dict[str, Any]]] = {}
    for item in data.get("discussions", []):
        discussions_by_course.setdefault(int(item["course_pk"]), []).append(
            {
                "leaf_pk": item["leaf_pk"],
                "leaf_id": item.get("leaf_id"),
                "title": item.get("title", ""),
                "prompt": item.get("prompt", ""),
                "topic_text": item.get("topic_text", ""),
            }
        )
    for pk, items in sorted(discussions_by_course.items()):
        part_id = f"course-{pk}-discussions"
        source_name = next(
            (d.get("course_name", "") for d in data.get("discussions", []) if int(d["course_pk"]) == pk),
            "",
        )
        payload = {
            "assignment": "discussions",
            "part_id": part_id,
            "course_pk": pk,
            "course_name": source_name,
            "count": len(items),
            "discussions": items,
        }
        task_rel = f"tasks/{part_id}.json"
        answer_rel = f"answers/discussions/{part_id}.json"
        write_json(root / task_rel, payload)
        manifest["discussions"].append(
            {
                "kind": "discussions",
                "part_id": part_id,
                "task_file": task_rel,
                "answer_file": answer_rel,
                "notes_file": f"notes/{part_id}.md",
                "course_pk": pk,
                "course_name": source_name,
                "count": len(items),
            }
        )
    for item in data.get("readings", []):
        manifest["readings"].append(
            {
                "leaf_pk": item["leaf_pk"],
                "title": item.get("title", ""),
                "course_pk": item.get("course_pk"),
                "course_name": item.get("course_name", ""),
            }
        )
    for item in data.get("exams", []):
        exam_id = str(item.get("exam_id", ""))
        part_id = f"exam-{exam_id}"
        manifest["exams"].append(
            {
                "kind": "exam",
                "part_id": part_id,
                "exam_id": exam_id,
                "title": item.get("title", ""),
                "course_pk": item.get("course_pk"),
                "course_name": item.get("course_name", ""),
                "status": item.get("status", "unknown"),
                "problem_count": item.get("problem_count"),
                "total_score": item.get("total_score"),
                "limit": item.get("limit"),
                "task_file": f"tasks/{part_id}.json",
                "answer_file": f"answers/exams/{part_id}.json",
                "notes_file": f"notes/{part_id}.md",
            }
        )
    write_json(root / "manifest.json", manifest)
    print(
        f"已导出到 {root}：作业 {len(manifest['homework'])} 个分片/"
        f"{sum(x['problem_count'] for x in manifest['homework'])} 题，讨论 {len(manifest['discussions'])} 组/"
        f"{sum(x['count'] for x in manifest['discussions'])} 条，阅读 {len(manifest['readings'])} 项，"
        f"考试 {len(manifest['exams'])} 场"
    )
    for entry in manifest["homework"]:
        print(f"  {entry['part_id']}: {entry['problem_count']} 题 {entry['types']} ← {entry['homework_leaves']}")
    for entry in manifest["discussions"]:
        print(f"  {entry['part_id']}: {entry['count']} 条讨论")
    for entry in manifest["exams"]:
        print(f"  {entry['part_id']}: {entry['course_name']} / {entry['title']} status={entry['status']}")
    errors = data.get("summary", {}).get("errors") or []
    if errors:
        print(f"注意：导出 summary.errors 有 {len(errors)} 项，请查看 content-export.json")
    return 0


def compact_exam(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "assignment": "exam",
        "exam_id": str(raw.get("exam_id", "")),
        "title": raw.get("title", ""),
        "course_name": raw.get("course_name", ""),
        "status": raw.get("status", ""),
        "limit": raw.get("limit"),
        "deadline": raw.get("deadline"),
        "total_score": raw.get("total_score"),
        "problem_count": raw.get("problem_count"),
        "questions": [compact_problem(q) for q in raw.get("questions", [])],
    }


def cmd_start_exam(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    exam_id = str(args.exam_id)
    raw = svc.post("/api/content/exam/start", {"exam_id": exam_id}, timeout=300.0)
    write_json(root / "receipts" / "exams" / f"exam-{exam_id}-start-{stamp()}.json", raw)
    write_json(root / "tasks" / f"exam-{exam_id}.json", compact_exam(raw))
    print_json(
        {
            "exam_id": exam_id,
            "title": raw.get("title"),
            "course_name": raw.get("course_name"),
            "status": raw.get("status"),
            "problem_count": raw.get("problem_count"),
            "questions_returned": len(raw.get("questions", [])),
            "types": dict(Counter(str(q.get("type")) for q in raw.get("questions", []))),
            "task_file": str(root / "tasks" / f"exam-{exam_id}.json"),
            "message": raw.get("message", ""),
        }
    )
    return 0 if raw.get("status") in ("in_progress", "submitted") else 1


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def validate_part(root: Path, manifest: dict[str, Any], part_id: str) -> dict[str, Any]:
    entry = find_entry(manifest, part_id)
    if entry["kind"] not in ("homework", "exam"):
        raise SystemExit(f"{part_id} 不是作业/考试题分片")
    task_path = root / entry["task_file"]
    if not task_path.exists():
        return {"part_id": part_id, "valid": False, "exists": False, "error": f"缺少任务文件 {task_path}"}
    report = validate_answer_file(part_id, read_json(task_path), root / entry["answer_file"])
    normalized = report.pop("_normalized", None)
    if report.get("valid") and normalized is not None:
        write_json(root / "normalized" / f"{part_id}.json", normalized)
        report["normalized_file"] = f"normalized/{part_id}.json"
    return report


def cmd_validate(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    manifest = load_manifest(root)
    parts = list(args.parts)
    if not parts:
        parts = [x["part_id"] for x in manifest.get("homework", []) + manifest.get("exams", [])]
    if args.available:
        parts = [p for p in parts if (root / find_entry(manifest, p)["answer_file"]).exists()]
    bad = False
    for part_id in parts:
        report = validate_part(root, manifest, part_id)
        if report.get("valid"):
            print(f"OK   {part_id}: {report.get('received')}/{report.get('expected')}，normalized/{part_id}.json")
        else:
            bad = True
            print_json({"FAIL " + part_id: report})
    return 1 if bad else 0


# ---------------------------------------------------------------------------
# homework
# ---------------------------------------------------------------------------


def cmd_homework(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    manifest = load_manifest(root)
    parts = list(args.parts)
    if not parts or parts == ["all"]:
        parts = [x["part_id"] for x in manifest.get("homework", [])]
    for part_id in parts:
        entry = find_entry(manifest, part_id)
        if entry.get("kind") != "homework":
            raise SystemExit(f"{part_id} 不是 homewrok 分片")
        if not (root / entry["answer_file"]).exists():
            print(f"SKIP {part_id}: 尚未生成 {entry['answer_file']}", flush=True)
            continue
        report = validate_part(root, manifest, part_id)
        if not report.get("valid"):
            print(f"ABORT {part_id}: 校验失败 {json.dumps(report, ensure_ascii=False)[:1800]}", flush=True)
            return 1
        normalized = read_json(root / "normalized" / f"{part_id}.json")
        state_path = root / "state" / f"homework-{part_id}.json"
        state = read_json(state_path) if state_path.exists() else {"submitted": {}, "issues": []}
        submitted: dict[str, Any] = state["submitted"]
        pending = [pid for pid in normalized if pid not in submitted]
        print(f"=== {part_id}: {len(normalized)} 题，已记录 {len(normalized) - len(pending)}，待处理 {len(pending)} ===", flush=True)
        if not pending:
            continue
        dry_valid: list[str] = []
        dry_issues: list[dict[str, Any]] = []
        for bi, batch in enumerate(chunks(pending, 40), 1):
            payload = {pid: normalized[pid] for pid in batch}
            resp = svc.post("/api/content/homework/submit", {"answers": payload, "dry_run": True}, timeout=2400.0)
            write_json(root / "receipts" / "homework" / f"{part_id}-dryrun-{bi:02d}-{stamp()}.json", resp)
            print(f"  dry-run {bi}: {json.dumps(resp.get('summary', {}), ensure_ascii=False)}", flush=True)
            for pid, res in (resp.get("results") or {}).items():
                status = res.get("status")
                if status == "dry_run":
                    dry_valid.append(pid)
                elif status == "already":
                    submitted[pid] = {"status": "already", "is_right": res.get("is_right"), "my_score": res.get("my_score"), "recorded_at": now_iso()}
                else:
                    dry_issues.append({"problem_id": pid, "status": status, "error": res.get("error")})
            write_json(state_path, state)
        if dry_issues:
            print(f"ABORT {part_id}: dry-run 问题 {json.dumps(dry_issues, ensure_ascii=False)[:1800]}", flush=True)
            return 1
        if args.dry_run_only:
            print(f"DRY-RUN-ONLY {part_id}: {len(dry_valid)} 题通过格式与状态校验（未提交）", flush=True)
            continue
        for bi, batch in enumerate(chunks(dry_valid, 40), 1):
            payload = {pid: normalized[pid] for pid in batch}
            resp = svc.post("/api/content/homework/submit", {"answers": payload, "dry_run": False}, timeout=2400.0)
            write_json(root / "receipts" / "homework" / f"{part_id}-submit-{bi:02d}-{stamp()}.json", resp)
            issues: list[dict[str, Any]] = []
            ok_now = wrong_now = 0
            for pid, res in (resp.get("results") or {}).items():
                status = res.get("status")
                if status in ("ok", "already"):
                    submitted[pid] = {"status": status, "is_right": res.get("is_right"), "my_score": res.get("my_score"), "recorded_at": now_iso()}
                    ok_now += status == "ok"
                    wrong_now += res.get("is_right") is False
                else:
                    issues.append({"problem_id": pid, "status": status, "error": res.get("error"), "at": now_iso()})
            if issues:
                state.setdefault("issues", []).extend(issues)
            write_json(state_path, state)
            done = sum(1 for pid in normalized if pid in submitted)
            print(
                f"  submit {bi}: {json.dumps(resp.get('summary', {}), ensure_ascii=False)} "
                f"ok_now={ok_now} wrong_now={wrong_now} errors={len(issues)} part_done={done}/{len(normalized)}",
                flush=True,
            )
            if issues:
                print(f"ERROR {part_id}: 未解决结果 {json.dumps(issues, ensure_ascii=False)[:1200]}", flush=True)
                return 1
        print(f"DONE {part_id}: {sum(1 for pid in normalized if pid in submitted)}/{len(normalized)} 已记录", flush=True)
    return 0


# ---------------------------------------------------------------------------
# discussions / readings / exams
# ---------------------------------------------------------------------------


def cmd_discussions(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    manifest = load_manifest(root)
    entries = manifest.get("discussions", [])
    if args.courses:
        wanted = {f"course-{c}-discussions" for c in args.courses}
        entries = [e for e in entries if e["part_id"] in wanted]
    bad = False
    for entry in entries:
        part_id = entry["part_id"]
        task = read_json(root / entry["task_file"])
        expected = [int(d["leaf_pk"]) for d in task.get("discussions", [])]
        answer_path = root / entry["answer_file"]
        if not answer_path.exists():
            print(f"SKIP {part_id}: 尚未生成 {entry['answer_file']}", flush=True)
            continue
        try:
            raw = read_json(answer_path)
        except Exception as exc:
            print(f"FAIL {part_id}: JSON 解析失败 {exc}", flush=True)
            bad = True
            continue
        if isinstance(raw, dict) and set(raw) == {"items"}:
            raw = raw["items"]
        if not isinstance(raw, list):
            print(f"FAIL {part_id}: 顶层必须是回复数组或 {{'items': [...]}}", flush=True)
            bad = True
            continue
        by_leaf: dict[int, str] = {}
        invalid: list[str] = []
        for item in raw:
            if not isinstance(item, dict):
                invalid.append("非对象条目")
                continue
            try:
                leaf_pk = int(item.get("leaf_pk"))
            except Exception:
                invalid.append(f"leaf_pk 非整数: {item.get('leaf_pk')!r}")
                continue
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                invalid.append(f"{leaf_pk}: text 为空")
                continue
            if len(text) > 2000:
                invalid.append(f"{leaf_pk}: text 超过 2000 字")
                continue
            if leaf_pk in by_leaf:
                invalid.append(f"{leaf_pk}: 重复")
                continue
            by_leaf[leaf_pk] = text.strip()
        missing = [x for x in expected if x not in by_leaf]
        extra = sorted(set(by_leaf) - set(expected))
        if invalid or missing or extra:
            print(f"FAIL {part_id}: invalid={invalid[:8]} missing={missing} extra={extra}", flush=True)
            bad = True
            continue
        items = [{"leaf_pk": leaf_pk, "text": by_leaf[leaf_pk]} for leaf_pk in expected]
        print(f"SUBMIT {part_id}: {len(items)} 条回复", flush=True)
        resp = svc.post("/api/content/discussion/reply", {"items": items}, timeout=900.0)
        write_json(root / "receipts" / "discussions" / f"{part_id}-{stamp()}.json", resp)
        print(f"  result: {json.dumps(resp.get('summary', {}), ensure_ascii=False)}", flush=True)
        issues = {
            k: {"status": v.get("status"), "error": v.get("error"), "warning": v.get("warning")}
            for k, v in (resp.get("results") or {}).items()
            if v.get("status") not in ("ok", "already") or v.get("warning")
        }
        if issues or resp.get("summary", {}).get("error") or resp.get("summary", {}).get("invalid"):
            bad = True
            print(f"  issues: {json.dumps(issues, ensure_ascii=False)[:1500]}", flush=True)
        else:
            print(f"DONE {part_id}: 平台已确认全部完成", flush=True)
    return 1 if bad else 0


def cmd_readings(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    leaf_pks = [int(x) for x in args.leaf_pks.split(",") if x.strip()] if args.leaf_pks else None
    resp = svc.post("/api/content/reading/mark", {"leaf_pks": leaf_pks}, timeout=300.0)
    write_json(root / "receipts" / f"readings-{stamp()}.json", resp)
    print_json(resp)
    return 1 if resp.get("summary", {}).get("error") else 0


def cmd_exam(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    manifest = load_manifest(root)
    failed = False
    for raw_id in args.exam_ids:
        exam_id = str(raw_id)
        part_id = f"exam-{exam_id}"
        try:
            entry = find_entry(manifest, part_id)
        except SystemExit:
            entry = {"answer_file": f"answers/exams/{part_id}.json"}
        if not (root / entry["answer_file"]).exists():
            print(f"SKIP {part_id}: 尚未生成答案", flush=True)
            continue
        report = validate_part(root, manifest, part_id)
        if not report.get("valid"):
            print(f"ABORT {part_id}: 校验失败 {json.dumps(report, ensure_ascii=False)[:1800]}", flush=True)
            failed = True
            continue
        answers = read_json(root / "normalized" / f"{part_id}.json")
        pre = svc.get("/api/content/exam/status", params={"exam_id": exam_id}, timeout=300.0)
        write_json(root / "receipts" / "exams" / f"{part_id}-precheck-{stamp()}.json", pre)
        item = (pre.get("exams") or [{}])[0]
        status = item.get("status")
        print(f"PRECHECK {part_id}: status={status}", flush=True)
        if status == "submitted":
            print(f"DONE {part_id}: 平台已显示已交卷，跳过", flush=True)
            continue
        if status != "not_submitted":
            print(f"ABORT {part_id}: 非预期状态 {status} / {item.get('message', '')}", flush=True)
            failed = True
            continue
        try:
            resp = svc.post("/api/content/exam/submit", {"exam_id": exam_id, "answers": answers}, timeout=600.0)
        except ServiceError as exc:
            print(f"ERROR {part_id}: {exc}", flush=True)
            failed = True
            continue
        write_json(root / "receipts" / "exams" / f"{part_id}-submit-{stamp()}.json", resp)
        status = resp.get("status")
        print(f"  result: status={status} submitted_count={resp.get('submitted_count')} grade={resp.get('grade')}", flush=True)
        if status not in ("submitted", "already_submitted"):
            print(f"ERROR {part_id}: 交卷未确认成功 {json.dumps(resp, ensure_ascii=False)[:1200]}", flush=True)
            failed = True
            continue
        post = svc.get("/api/content/exam/status", params={"exam_id": exam_id}, timeout=300.0)
        write_json(root / "receipts" / "exams" / f"{part_id}-postcheck-{stamp()}.json", post)
        post_item = (post.get("exams") or [{}])[0]
        if post_item.get("status") != "submitted":
            print(f"ERROR {part_id}: 交卷后回查状态为 {post_item.get('status')}", flush=True)
            failed = True
        else:
            print(f"DONE {part_id}: postcheck=submitted grade={post_item.get('grade')} results={json.dumps(post_item.get('results_summary') or {}, ensure_ascii=False)}", flush=True)
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# QR login helpers
# ---------------------------------------------------------------------------


def cmd_qr_create(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    data = svc.post("/api/auth/qr", timeout=45.0)
    match = re.match(r"data:image/(\w+);base64,(.*)", data.get("qr_image", ""))
    if not match:
        raise SystemExit("二维码图片数据格式异常")
    ext = "png" if match.group(1) == "png" else "jpg"
    path = root / f"login-qr-{stamp()}.{ext}"
    path.write_bytes(base64.b64decode(match.group(2)))
    (root / "qr-key.txt").write_text(str(data.get("key", "")), encoding="ascii")
    status = {"status": "waiting", "message": "等待扫码", "created_at": now_iso(), "expires_in": data.get("expires_in", 300)}
    write_json(root / "qr-status.json", status)
    print_json({"qr_path": str(path), "expires_in": data.get("expires_in", 300), "status": "waiting"})
    return 0


def cmd_qr_poll(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    key_path = root / "qr-key.txt"
    if not key_path.exists():
        raise SystemExit("缺少 qr-key.txt，请先 qr-create")
    key = key_path.read_text(encoding="ascii").strip()
    last: str | None = None
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        try:
            data = svc.get(f"/api/auth/qr/{urllib.parse.quote(key, safe='')}", timeout=45.0)
            status = str(data.get("status", "unknown"))
            if status != last:
                payload = dict(data)
                payload["checked_at"] = now_iso()
                write_json(root / "qr-status.json", payload)
                print(f"{datetime.now().strftime('%H:%M:%S')} {status} {data.get('message', '')}", flush=True)
                last = status
            if status in ("confirmed", "expired", "error"):
                return 0 if status == "confirmed" else 2
        except Exception as exc:
            print(f"{datetime.now().strftime('%H:%M:%S')} poll_error {type(exc).__name__}: {exc}", flush=True)
        time.sleep(2.0)
    write_json(root / "qr-status.json", {"status": "timeout", "message": "本次轮询超时", "checked_at": now_iso()})
    print("poll_timeout", flush=True)
    return 3


def cmd_qr_status(args: argparse.Namespace, svc: Service) -> int:
    data = svc.get("/api/auth/status")
    print_json(data)
    return 0 if data.get("logged_in") else 1


# ---------------------------------------------------------------------------
# monitoring / final verification
# ---------------------------------------------------------------------------


def cmd_watch(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    deadline = time.time() + args.timeout
    last_line = None
    polls = 0
    final: dict[str, Any] | None = None
    while True:
        data = svc.get("/api/system/overview")
        polls += 1
        final = data
        account = data.get("account", {})
        engine = data.get("engine", {})
        stats = data.get("stats", {})
        done = int(stats.get("done_videos", 0))
        total = int(stats.get("videos", 0))
        unfinished = int(stats.get("unfinished_videos", 0))
        line = (
            f"{datetime.now().strftime('%H:%M:%S')} logged_in={bool(account.get('logged_in'))} "
            f"engine={bool(engine.get('running'))} active={engine.get('active_videos', 0)} "
            f"speed={engine.get('speed')} videos={done}/{total} unfinished={unfinished} "
            f"watched={float(stats.get('watched_seconds', 0))/3600:.2f}h eta={float(stats.get('eta_seconds', 0))/3600:.2f}h"
        )
        if line[9:] != last_line or polls % args.report_every == 0:
            print(line, flush=True)
            last_line = line[9:]
        if total > 0 and unfinished == 0 and done == total:
            write_json(root / "snapshots" / f"watch-done-{stamp()}.json", data)
            write_json(root / "snapshots" / "latest-overview.json", data)
            print("VIDEOS_DONE", flush=True)
            return 0
        if not account.get("logged_in"):
            print("LOGIN_EXPIRED: 需要用户本人重新扫码；实例不会在未登录状态产生进度", flush=True)
            return 2
        if time.time() >= deadline:
            write_json(root / "snapshots" / f"watch-timeout-{stamp()}.json", data)
            print("WATCH_TIMEOUT", flush=True)
            return 3
        time.sleep(max(1.0, args.interval))


def cmd_snapshot(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    ts = stamp()
    overview = svc.get("/api/system/overview")
    live = svc.get("/api/system/live")
    logs = svc.get("/api/system/logs", params={"limit": args.logs})
    write_json(root / "snapshots" / f"overview-{ts}.json", overview)
    write_json(root / "snapshots" / f"live-{ts}.json", live)
    write_json(root / "snapshots" / f"logs-{ts}.json", logs)
    write_json(root / "snapshots" / "latest-overview.json", overview)
    account = overview.get("account", {})
    engine = overview.get("engine", {})
    stats = overview.get("stats", {})
    print(
        f"logged_in={account.get('logged_in')} engine={engine.get('running')} active={engine.get('active_videos', 0)} "
        f"speed={engine.get('speed')} videos={stats.get('done_videos')}/{stats.get('videos')} "
        f"unfinished={stats.get('unfinished_videos')} watched={float(stats.get('watched_seconds', 0))/3600:.2f}h"
    )
    courses = svc.get("/api/courses").get("courses", [])
    for course in courses:
        if course.get("enabled"):
            print(
                f"  #{course['id']} {course['name']}: {course.get('status')} "
                f"{course.get('done_videos')}/{course.get('total_videos')} "
                f"progress={float(course.get('progress', 0))*100:.1f}% "
                f"time={float(course.get('time_progress', 0))*100:.1f}%"
            )
    print("live:")
    for item in live.get("active", []):
        print(
            f"  #{item.get('course_id')} {item.get('title')} {item.get('position')}/{item.get('duration')}s "
            f"speed={item.get('speed')} flushes={item.get('flushes')} idle={item.get('idle_sec')}"
        )
    return 0


def cmd_verify(args: argparse.Namespace, svc: Service) -> int:
    root = Path(args.workdir).expanduser().resolve()
    ensure_dirs(root)
    if args.refresh:
        svc.post("/api/courses/refresh-all", timeout=60.0)
        print("已触发平台进度刷新，等待后台任务完成…", flush=True)
        deadline = time.time() + 240
        while time.time() < deadline:
            time.sleep(3.0)
            overview = svc.get("/api/system/overview")
            if not overview.get("jobs", {}).get("progress", {}).get("running"):
                break
        else:
            print("刷新任务 240 秒内未结束；仍执行只读快照，请稍后重跑 verify", flush=True)
    ts = stamp()
    overview = svc.get("/api/system/overview")
    content = svc.get("/api/content/overview", timeout=1800.0)
    exams = svc.get("/api/content/exam/status", timeout=300.0)
    write_json(root / "snapshots" / f"overview-{ts}.json", overview)
    write_json(root / "snapshots" / f"content-overview-{ts}.json", content)
    write_json(root / "snapshots" / f"exam-status-{ts}.json", exams)
    write_json(root / "snapshots" / "latest-overview.json", overview)
    stats = overview.get("stats", {})
    account = overview.get("account", {})
    engine = overview.get("engine", {})
    summary = content.get("summary", {})
    hw = summary.get("homework", {})
    ds = summary.get("discussions", {})
    rd = summary.get("readings", {})
    ex = summary.get("exams", {})
    print(
        f"账号登录={account.get('logged_in')} 引擎运行={engine.get('running')} "
        f"视频={stats.get('done_videos')}/{stats.get('videos')} 未完成={stats.get('unfinished_videos')} "
        f"已看={float(stats.get('watched_seconds', 0))/3600:.2f}h/{float(stats.get('total_seconds', 0))/3600:.2f}h"
    )
    for course in sorted(overview.get("courses", []), key=lambda c: c.get("id", 0)):
        if course.get("enabled"):
            print(
                f"  #{course['id']} {course['name']}: {course.get('status')} "
                f"videos={course.get('done_videos')}/{course.get('total_videos')} "
                f"progress={float(course.get('progress', 0))*100:.1f}% time={float(course.get('time_progress', 0))*100:.1f}%"
            )
    print(
        f"作业={hw.get('submitted')}/{hw.get('problems')} 得分={hw.get('score')}/{hw.get('max_score')} "
        f"完成份数={hw.get('completed_leaves')}/{hw.get('leaves')}"
    )
    print(f"讨论已回复={ds.get('replied')}/{ds.get('leaves')} 阅读已完成={rd.get('finished')}/{rd.get('leaves')}")
    print(
        f"考试可交={ex.get('submitted', 0)+len(ex.get('not_submitted', []))}/{ex.get('leaves')} "
        f"已交={ex.get('submitted')} 未交={len(ex.get('not_submitted', []))} "
        f"未发布={len(ex.get('unpublished', []))} 错误={len(ex.get('error', []))}"
    )
    for item in sorted(exams.get("exams", []), key=lambda e: str(e.get("exam_id", ""))):
        print(
            f"  exam {item.get('exam_id')} {item.get('course_name')} / {item.get('title')}: "
            f"{item.get('status')} grade={item.get('grade')}"
        )
    failures: list[str] = []
    if int(stats.get("videos", 0)) <= 0 or int(stats.get("unfinished_videos", -1)) != 0 or int(stats.get("done_videos", 0)) != int(stats.get("videos", -1)):
        failures.append("视频未全部完成")
    if int(hw.get("remaining", -1)) != 0 or summary.get("errors"):
        failures.append("作业或内容汇总存在未完成/错误")
    if ds.get("unreplied") or int(ds.get("replied", 0)) != int(ds.get("leaves", 0)):
        failures.append("讨论未全部回复")
    if rd.get("unfinished") or int(rd.get("finished", 0)) != int(rd.get("leaves", 0)):
        failures.append("阅读未全部完成")
    if ex.get("not_submitted") or ex.get("error"):
        failures.append("存在未交或错误考试")
    if not account.get("logged_in"):
        failures.append("登录态无效")
    if failures:
        print("RESULT: INCOMPLETE — " + "；".join(failures))
        return 1
    print("RESULT: ALL_DONE — 视频/作业/讨论/阅读/可交考试均已完成；unpublished 考试按平台规则跳过")
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ykt-helper Agent Autopilot companion CLI")
    parser.add_argument("--url", help="ykt dashboard URL；默认读取 YKT_URL / ~/.ykt-helper/config.json")
    parser.add_argument("--token", help="访问口令；建议用环境变量或 ykt config 保存")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("prepare", help="导出内容并拆分为作业/讨论/考试任务")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--max-questions", type=int, default=180, help="每个作业分片的最大题数（不拆叶）")
    p.add_argument("--course-id", type=int)
    p.add_argument("--types")
    p.add_argument("--no-probe-exams", action="store_true")
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("start-exam", help="开卷并取题（开始计时；必须先获用户确认）")
    p.add_argument("exam_id")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.set_defaults(func=cmd_start_exam)

    p = sub.add_parser("validate", help="校验作业/考试答案文件并写 normalized/")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--parts", nargs="*", default=[])
    p.add_argument("--available", action="store_true", help="只校验答案文件已生成的分片")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("homework", help="顺序演练并提交作业分片（内置限速等待）")
    p.add_argument("parts", nargs="*", help="分片 id；省略或 all 表示全部分片")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--dry-run-only", action="store_true")
    p.set_defaults(func=cmd_homework)

    p = sub.add_parser("discussions", help="校验并提交课程讨论回复")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--courses", nargs="*", type=int, help="课程 course_pk；省略=全部")
    p.set_defaults(func=cmd_discussions)

    p = sub.add_parser("readings", help="幂等标记推荐阅读完成")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--leaf-pks", help="逗号分隔 leaf_pk；省略=全部未完成")
    p.set_defaults(func=cmd_readings)

    p = sub.add_parser("exam", help="交卷并前后回查（答案必须完整）")
    p.add_argument("exam_ids", nargs="+")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.set_defaults(func=cmd_exam)

    p = sub.add_parser("qr-create", help="生成微信登录二维码并保存到 workdir")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.set_defaults(func=cmd_qr_create)

    p = sub.add_parser("qr-poll", help="轮询扫码状态直到 confirmed/expired/timeout")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--timeout", type=int, default=290)
    p.set_defaults(func=cmd_qr_poll)

    p = sub.add_parser("qr-status", help="查询当前服务登录态（不打印任何密钥）")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.set_defaults(func=cmd_qr_status)

    p = sub.add_parser("watch", help="轮询视频进度直到全部完成/登录过期/超时")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--interval", type=float, default=60.0, help="轮询间隔秒")
    p.add_argument("--timeout", type=float, default=21600.0, help="最长监控秒数，默认 6 小时")
    p.add_argument("--report-every", type=int, default=5, help="即使状态未变也每 N 轮打印一次")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("snapshot", help="保存 overview/live/logs 快照并打印摘要")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--logs", type=int, default=30)
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("verify", help="最终平台回查：视频+内容+考试，并保存证据快照")
    p.add_argument("--workdir", default="ykt-autopilot-run")
    p.add_argument("--refresh", action="store_true", help="先触发并等待视频进度刷新")
    p.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    svc = Service(args.url, args.token)
    try:
        return int(args.func(args, svc) or 0)
    except ServiceError as exc:
        eprint(f"错误：{exc}")
        return 4
    except AnswerError as exc:
        eprint(f"错误：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
