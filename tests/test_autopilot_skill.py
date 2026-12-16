from __future__ import annotations

import copy
import json
import shutil
import sys
import threading
import uuid
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ykt-helper" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import autopilot_core as core  # noqa: E402
import ykt_autopilot as cli  # noqa: E402


@pytest.fixture()
def case_dir():
    base = Path(__file__).resolve().parents[1] / ".workbuddy" / "pytest-autopilot-cases"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"case-{uuid.uuid4().hex[:12]}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _problems(count: int) -> list[dict[str, Any]]:
    problems = []
    for i in range(count):
        kind = i % 3
        if kind == 0:
            p = {"problem_id": f"p{i}", "index": i, "type": "单选题", "score": 1, "body": f"single {i}",
                 "options": [{"key": "A", "text": "a"}, {"key": "B", "text": "b"}, {"key": "C", "text": "c"}]}
        elif kind == 1:
            p = {"problem_id": f"p{i}", "index": i, "type": "多选题", "score": 2, "body": f"multi {i}",
                 "options": [{"key": "A", "text": "a"}, {"key": "B", "text": "b"}, {"key": "C", "text": "c"}, {"key": "D", "text": "d"}]}
        else:
            p = {"problem_id": f"p{i}", "index": i, "type": "判断题", "score": 1, "body": f"bool {i}",
                 "options": [{"key": "true", "text": "正确"}, {"key": "false", "text": "错误"}]}
        problems.append(p)
    return problems


def _answers(problems: list[dict[str, Any]]) -> dict[str, Any]:
    answers: dict[str, Any] = {}
    for i, p in enumerate(problems):
        if p["type"] == "单选题":
            answers[p["problem_id"]] = "b"
        elif p["type"] == "多选题":
            answers[p["problem_id"]] = "CA" if i % 2 else ["D", "A"]
        else:
            answers[p["problem_id"]] = True if i % 2 else "错"
    return answers


def _export() -> dict[str, Any]:
    problems = _problems(45)
    return {
        "generated_at": "2026-01-01 00:00:00",
        "homework": [{
            "course_pk": 1, "course_name": "测试课程", "leaf_pk": 11, "leaf_id": "1001",
            "title": "第一章作业", "description": "demo", "problems": problems,
        }],
        "discussions": [{
            "course_pk": 1, "course_name": "测试课程", "leaf_pk": 21, "leaf_id": "2001",
            "title": "讨论", "prompt": "谈谈你的理解", "topic_text": "谈谈你的理解",
        }],
        "readings": [{
            "course_pk": 1, "course_name": "测试课程", "leaf_pk": 31, "title": "推荐阅读",
        }],
        "exams": [{
            "course_pk": 1, "course_name": "测试课程", "leaf_pk": 41, "leaf_type_id": "9001",
            "exam_id": "9001", "title": "期末考试", "status": "not_submitted",
            "problem_count": 2, "total_score": 10, "limit": 3600,
        }],
        "summary": {"errors": []},
    }


class FakeService:
    def __init__(self, export: dict[str, Any] | None = None) -> None:
        self.export = copy.deepcopy(export or _export())
        self.posts: list[tuple[str, Any]] = []
        self.gets: list[tuple[str, Any]] = []
        self.exam_submitted = False
        self.fail_next_post = False

    def get(self, path: str, *, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        self.gets.append((path, params))
        if path == "/api/content/export":
            return copy.deepcopy(self.export)
        if path == "/api/content/exam/status":
            status = "submitted" if self.exam_submitted else "not_submitted"
            return {"exams": [{"exam_id": "9001", "title": "期末考试", "status": status, "grade": None}]}
        if path == "/api/auth/status":
            return {"logged_in": True, "status": "active", "user": {"user_id": "u1"}}
        raise AssertionError(f"unexpected GET {path}")

    def post(self, path: str, body: Any = None, *, timeout: float | None = None) -> Any:
        self.posts.append((path, copy.deepcopy(body)))
        if self.fail_next_post:
            self.fail_next_post = False
            raise core.ServiceError("HTTP 500：模拟失败")
        if path == "/api/content/homework/submit":
            answers = body["answers"]
            dry = bool(body.get("dry_run"))
            results = {}
            for pid in answers:
                results[pid] = ({"status": "dry_run"} if dry else
                                {"status": "ok", "is_right": True, "my_score": 1, "my_count": 1})
            return {"summary": {"requested": len(answers), "dry_run": len(answers) if dry else 0}, "results": results}
        if path == "/api/content/discussion/reply":
            return {
                "summary": {"requested": len(body["items"]), "ok": len(body["items"]), "already": 0, "invalid": 0, "error": 0},
                "results": {str(x["leaf_pk"]): {"status": "ok", "finished": True} for x in body["items"]},
            }
        if path == "/api/content/reading/mark":
            return {"summary": {"requested": 1, "ok": 1, "already": 0, "error": 0}, "results": {}}
        if path == "/api/content/exam/start":
            return {
                "exam_id": "9001", "title": "期末考试", "course_name": "测试课程",
                "status": "in_progress", "problem_count": 2, "total_score": 10, "limit": 3600,
                "questions": [
                    {"problem_id": "q1", "index": 0, "type": "单选题", "score": 5, "body": "?",
                     "options": [{"key": "A", "text": "a"}, {"key": "B", "text": "b"}]},
                    {"problem_id": "q2", "index": 1, "type": "判断题", "score": 5, "body": "?",
                     "options": [{"key": "true", "text": "正确"}, {"key": "false", "text": "错误"}]},
                ],
            }
        if path == "/api/content/exam/submit":
            self.exam_submitted = True
            return {"status": "submitted", "submitted_count": 2, "grade": None}
        raise AssertionError(f"unexpected POST {path}")


def _prepare(tmp_path: Path, svc: FakeService) -> Path:
    root = tmp_path / "run"
    rc = cli.cmd_prepare(
        Namespace(workdir=str(root), max_questions=20, course_id=None, types=None, no_probe_exams=False),
        svc,
    )
    assert rc == 0
    return root


def test_normalize_and_partition() -> None:
    single = {"type": "单选题", "options": [{"key": "A"}, {"key": "B"}]}
    multi = {"type": "多选题", "options": [{"key": "A"}, {"key": "B"}, {"key": "C"}]}
    judge = {"type": "判断题", "options": [{"key": "true"}, {"key": "false"}]}
    assert core.normalize_answer(single, "b") == "B"
    assert core.normalize_answer(multi, "CA") == ["A", "C"]
    assert core.normalize_answer(multi, "A,C") == ["A", "C"]
    assert core.normalize_answer(judge, True) == "true"
    assert core.normalize_answer(judge, "错误") == "false"
    with pytest.raises(core.AnswerError):
        core.normalize_answer(single, "Z")
    with pytest.raises(core.AnswerError):
        core.normalize_answer(single, ["A", "B"])
    with pytest.raises(core.AnswerError):
        core.normalize_answer({"type": "填空题", "options": []}, "x")
    leaves = [{"problems": [0] * n} for n in (10, 20, 5, 15)]
    groups = core.partition_leaves(leaves, 25)
    assert [sum(len(x["problems"]) for x in g) for g in groups] == [10, 25, 15]


def test_prepare_validate_homework_and_idempotent_state(case_dir: Path) -> None:
    svc = FakeService()
    root = _prepare(case_dir, svc)
    manifest = core.read_json(root / "manifest.json")
    assert len(manifest["homework"]) == 1
    hw = manifest["homework"][0]
    assert hw["part_id"] == "course-1-hw-1" and hw["problem_count"] == 45
    task = core.read_json(root / hw["task_file"])
    answers = _answers([p for leaf in task["homework"] for p in leaf["problems"]])
    core.write_json(root / hw["answer_file"], answers)
    rc = cli.cmd_validate(Namespace(workdir=str(root), parts=[hw["part_id"]], available=False), svc)
    assert rc == 0
    normalized = core.read_json(root / "normalized" / "course-1-hw-1.json")
    assert normalized["p1"] == ["A", "C"] and normalized["p0"] == "B"
    assert normalized["p2"] == "false" and normalized["p5"] == "true"

    rc = cli.cmd_homework(Namespace(workdir=str(root), parts=[], dry_run_only=False), svc)
    assert rc == 0
    posts = [(p, b) for p, b in svc.posts if p == "/api/content/homework/submit"]
    assert [len(b["answers"]) for _, b in posts] == [40, 5, 40, 5]
    assert [bool(b["dry_run"]) for _, b in posts] == [True, True, False, False]
    state = core.read_json(root / "state" / "homework-course-1-hw-1.json")
    assert len(state["submitted"]) == 45 and not state["issues"]

    before = len(svc.posts)
    rc = cli.cmd_homework(Namespace(workdir=str(root), parts=["course-1-hw-1"], dry_run_only=False), svc)
    assert rc == 0 and len(svc.posts) == before


def test_dry_run_only_does_not_submit_and_retry_keeps_state(case_dir: Path) -> None:
    svc = FakeService()
    root = _prepare(case_dir, svc)
    hw = core.read_json(root / "manifest.json")["homework"][0]
    task = core.read_json(root / hw["task_file"])
    core.write_json(root / hw["answer_file"], _answers([p for leaf in task["homework"] for p in leaf["problems"]]))
    assert cli.cmd_homework(Namespace(workdir=str(root), parts=[hw["part_id"]], dry_run_only=True), svc) == 0
    assert all(b["dry_run"] for _, b in svc.posts)
    assert not (root / "state" / f"homework-{hw['part_id']}.json").read_text(encoding="utf-8").count('"status": "ok"')


def test_discussions_readings_exam_pipeline_and_verify(case_dir: Path) -> None:
    svc = FakeService()
    root = _prepare(case_dir, svc)
    manifest = core.read_json(root / "manifest.json")
    disc = manifest["discussions"][0]
    core.write_json(root / disc["answer_file"], [{"leaf_pk": 21, "text": "这是切题且具体的一段讨论回复。"}])
    assert cli.cmd_discussions(Namespace(workdir=str(root), courses=[]), svc) == 0
    assert svc.posts[-1][0] == "/api/content/discussion/reply"

    assert cli.cmd_readings(Namespace(workdir=str(root), leaf_pks=None), svc) == 0
    assert svc.posts[-1] == ("/api/content/reading/mark", {"leaf_pks": None})

    assert cli.cmd_start_exam(Namespace(workdir=str(root), exam_id="9001"), svc) == 0
    core.write_json(root / "answers" / "exams" / "exam-9001.json", {"q1": "A", "q2": "false"})
    assert cli.cmd_exam(Namespace(workdir=str(root), exam_ids=["9001"]), svc) == 0
    assert any(p == "/api/content/exam/submit" for p, _ in svc.posts)
    assert list((root / "receipts" / "exams").glob("exam-9001-postcheck-*.json"))

    # A final verification fixture that satisfies every completion predicate.
    overview = {
        "account": {"logged_in": True},
        "engine": {"running": True, "active_videos": 0},
        "stats": {"done_videos": 2, "videos": 2, "unfinished_videos": 0,
                  "watched_seconds": 3600, "total_seconds": 3600},
        "courses": [{"id": 1, "name": "测试课程", "enabled": True, "status": "done",
                     "done_videos": 2, "total_videos": 2, "progress": 1.0, "time_progress": 1.0}],
    }
    content = {
        "summary": {
            "homework": {"leaves": 1, "problems": 2, "submitted": 2, "remaining": 0,
                         "score": 2, "max_score": 2, "completed_leaves": 1},
            "discussions": {"leaves": 1, "replied": 1, "unreplied": []},
            "readings": {"leaves": 1, "finished": 1, "unfinished": []},
            "exams": {"leaves": 1, "submitted": 1, "not_submitted": [], "unpublished": [], "error": []},
            "errors": [],
        }
    }
    status = {"exams": [{"exam_id": "9001", "course_name": "测试课程", "title": "期末考试", "status": "submitted", "grade": None}]}
    verify_svc = FakeService()
    verify_svc.get = lambda path, **kw: (copy.deepcopy(overview) if path == "/api/system/overview" else
                                        copy.deepcopy(content) if path == "/api/content/overview" else
                                        copy.deepcopy(status) if path == "/api/content/exam/status" else None)
    assert cli.cmd_verify(Namespace(workdir=str(root), refresh=False), verify_svc) == 0
    overview["stats"]["unfinished_videos"] = 1
    overview["stats"]["done_videos"] = 1
    assert cli.cmd_verify(Namespace(workdir=str(root), refresh=False), verify_svc) == 1


def test_qr_create_saves_image_and_never_prints_key(case_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    svc = FakeService()
    svc.post = lambda path, body=None, **kw: {
        "key": "TOP-SECRET-QR-KEY",
        "qr_image": "data:image/png;base64,iVBORw0KGgo=",
        "expires_in": 300,
    }
    root = case_dir / "run"
    assert cli.cmd_qr_create(Namespace(workdir=str(root)), svc) == 0
    out = capsys.readouterr().out
    assert "TOP-SECRET-QR-KEY" not in out
    assert list(root.glob("login-qr-*.png"))
    assert (root / "qr-key.txt").read_text(encoding="ascii") == "TOP-SECRET-QR-KEY"


def test_install_skill_ships_scripts_and_reference(case_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import integrations

    client_home = case_dir / "client-home"
    monkeypatch.setattr(integrations, "CLIENT_DIRS", {"codex": client_home})
    result = integrations.install_skill(["codex"])
    assert result.get("codex")
    installed = client_home / "skills" / "ykt-helper"
    assert (installed / "SKILL.md").is_file()
    assert (installed / "scripts" / "ykt_autopilot.py").is_file()
    assert (installed / "scripts" / "autopilot_core.py").is_file()
    assert (installed / "references" / "autopilot.md").is_file()
    text = (installed / "SKILL.md").read_text(encoding="utf-8")
    assert "ykt_autopilot.py" in text and "references/autopilot.md" in text


def test_stdlib_service_http_roundtrip_and_401() -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path.startswith("/err"):
                self._send(401, {"detail": "expired"})
            else:
                self._send(200, {
                    "path": self.path,
                    "token": self.headers.get("X-Access-Token"),
                })

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            self._send(200, {"echo": body, "token": self.headers.get("X-Access-Token")})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        svc = core.Service(f"http://127.0.0.1:{server.server_port}", "test-token", timeout=5)
        got = svc.get("/ping", params={"a": "x y"})
        assert got["path"] == "/ping?a=x+y" and got["token"] == "test-token"
        assert svc.post("/echo", {"x": 1}) == {"echo": {"x": 1}, "token": "test-token"}
        with pytest.raises(core.ServiceError, match="HTTP 401"):
            svc.get("/err")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
