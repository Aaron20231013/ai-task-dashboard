"""上报乱序、评分并发、备份轮换与远程执行的回归用例。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{tempfile.mkdtemp()}/test_races.db")

from app import crud, scorer
from app.database import SessionLocal, init_db
from app.models import AITask, RemoteRun, User, utcnow
from app.remote import RemoteHub
from fastapi import HTTPException
import report_client as rc
from remote_worker import RemoteWorker
from app.schemas import AIScoreBatchRequest, TaskReportItem, TaskReviewRequest
from backup_db import backup


def sample(sid, minute=2, tokens=200, **extra):
    values = dict(
        task_date="2026-12-21", source="codex", session_id=sid, task_name="分页查询",
        model_name="test", start_time="10:00", end_time=f"10:{minute:02}",
        event_time=f"2026-12-21T10:{minute:02}:00+08:00", rounds=2, total_tokens=tokens,
        messages=[dict(role="user", content="请实现分页查询"), dict(role="assistant", content=f"已完成 {tokens}")],
    )
    values.update(extra)
    return TaskReportItem(**values)


def decision_response(questions, *, fixes=()):
    """按单条或合包实际提出的题目返回完整答案，fixes 指定会话标签。"""
    answers = {}
    for name in questions:
        tag, key = name.split("_", 1) if name.startswith(("S", "F")) else ("", name)
        values = {
            "user_satisfaction": {"score": 3.5}, "output_quality": {"score": 3.5},
            "has_user_feedback": {"noul": 0.9}, "rework_or_correction": {"noul": 0.0},
            "completion_status": {"choice": "completed"}, "is_followup_fix": {"noul": float(tag in fixes)},
            "followup_type": {"choice": "defect_fix"}, "origin_task": {"choice": f"{tag}_c1" if tag else "c1"},
            "fix_severity": {"score": 1.0},
        }
        answers[name] = dict(values[key], confidence=0.95)
    return {"answers": answers, "usage": {"total_input_tokens": 100}}


class RegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.database import engine
        cls.addClassCleanup(engine.dispose)
        init_db()
        with SessionLocal() as db:
            u = User(username="race_check", password_hash="unused")
            db.add(u)
            db.commit()
            cls.uid = u.id

    def report(self, *items):
        with SessionLocal() as db:
            return crud.upsert_tasks(db, self.uid, list(items))

    def find(self, sid):
        with SessionLocal() as db:
            return db.query(AITask).filter_by(user_id=self.uid, session_id=sid).first()

    def test_zero_token_history_survives_cancel(self):
        self.report(sample("real-zero", tokens=0))
        self.report(sample("real-zero", 5, 0, status="running", is_placeholder=True, messages=[]))
        self.report(sample("has-reply", 5, 0, status="running", is_placeholder=True))
        for sid in ("real-zero", "has-reply"):
            with SessionLocal() as db:
                self.assertEqual(crud.cancel_running_placeholder(db, self.uid, "codex", sid), (0, 1))
                self.assertEqual(len(crud.get_task_detail(db, self.uid, self.find(sid).id).messages), 2)

    def test_late_finish_preserves_content_and_score(self):
        self.report(sample("late-finish", 6, 600, score=8, score_source="auto"))
        self.assertEqual(self.report(sample("late-finish")), (0, 0, 1))
        self.report(sample("late-finish", 8, 0, status="running", is_placeholder=True, messages=[]))
        self.assertEqual(self.report(sample("late-finish")), (0, 0, 1))
        row = self.find("late-finish")
        self.assertEqual((row.total_tokens, row.score, row.status), (600, 8, "running"))
        self.report(sample("late-finish", 7, 700))
        row = self.find("late-finish")
        self.assertEqual((row.total_tokens, row.status), (700, "running"))

    def test_older_day_cannot_close_new_start(self):
        old = sample("split-event", task_date="2026-12-20", event_time="2026-12-20T23:59:00+08:00")
        self.report(old)
        today = "split-event_20261221"
        self.report(sample(today, 5, 0, status="running", is_placeholder=True, messages=[]))
        self.report(old)
        self.report(old.model_copy(update={"event_time": None}))
        self.assertEqual(self.find(today).status, "running")
        self.report(old.model_copy(update={"event_time": sample(today, 6).event_time}))
        self.assertIsNone(self.find(today))

    def test_two_first_reports(self):
        gate = threading.Barrier(2, timeout=5)

        def submit(minute):
            gate.wait()
            return self.report(sample("concurrent", minute, minute * 100))

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(submit, [1, 2]))
        self.assertEqual(sum(r[0] for r in results), 1)
        self.assertEqual(self.find("concurrent").total_tokens, 200)

    def test_scoring_cannot_overwrite_manual_or_new_content(self):
        for batch in (True, False):
            for manual in (True, False):
                sid = f"scoring-{batch}-{manual}"
                self.report(sample(sid))
                tid = self.find(sid).id

                def during_call(text, questions):
                    if manual:
                        with SessionLocal() as other:
                            crud.update_task_review(other, self.uid, tid, TaskReviewRequest(score=9.5))
                    else:
                        self.report(sample(sid, 7, 700))
                    return decision_response(questions)

                if batch:
                    job = scorer.BatchScoreManager().start_job(
                        self.uid, [tid], call_fn=during_call, concurrency=1, sync=True)
                    self.assertEqual(job["succeeded"], 0)
                    self.assertEqual(job["skipped_manual"] if manual else job["failed"], 1)
                else:
                    with SessionLocal() as db:
                        if manual:
                            with self.assertRaises(PermissionError) as caught:
                                scorer.score_single_task(db, self.uid, tid, call_fn=during_call)
                            self.assertNotIsInstance(caught.exception, scorer.ScoreChangedError)
                        else:
                            with self.assertRaises(scorer.ScoreChangedError):
                                scorer.score_single_task(db, self.uid, tid, call_fn=during_call)
                row = self.find(sid)
                self.assertEqual((row.score, row.score_source), (9.5, "manual") if manual else (None, None))

    def scoring_pair(self, prefix):
        def item(n):
            return sample(f"{prefix}-{n}", n, task_name=f"分页查询 {n}",
                          sort_time=f"2026-12-21T10:0{n}:00+08:00", workspace_path=f"/repo/{prefix}")
        self.report(item(1), item(2))
        return [self.find(item(n).session_id).id for n in (1, 2)]

    def test_packed_followup_rejects_other_case_candidate_and_retries_only_that_case(self):
        def case(i):
            details = {"c1": ("原文含 [c1]\n用户内容", f"备选 {i}")}
            summary = f"修复 {i}"
            body, choices = scorer._render_followup_candidates(summary, details)
            return {"tid": i, "ctx": {
                "summary": summary, "title": summary, "candidate_details": details, "context_text": body,
                "questions": {"origin_task": {"type": "choice", "criteria": choices, "instructions": "选择来源"}},
            }}

        calls = []
        def evaluate(text, questions, stats):
            calls.append(set(questions))
            if "origin_task" in questions:
                self.assertEqual(set(questions["origin_task"]["criteria"]), {"c1", "none"})
                return {"answers": {"origin_task": {"choice": "c1"}}}
            for tag in ("F01", "F02"):
                self.assertIn(f"[{tag}_c1]\n原文含 [c1]\n用户内容", text)
                self.assertEqual(set(questions[f"{tag}_origin_task"]["criteria"]), {f"{tag}_c1", "none"})
            return {"answers": {"F01_origin_task": {"choice": "F02_c1"}, "F02_origin_task": {"choice": "none"}}}

        results, blocked, errors, limit = scorer._evaluate_packed_answers(
            [case(1), case(2)], evaluate, None, followup=True)
        self.assertEqual((blocked, errors, limit), (set(), {}, None))
        self.assertEqual(calls, [{"F01_origin_task", "F02_origin_task"}, {"origin_task"}])
        self.assertEqual(results[1], ({"origin_task": {"choice": "c1"}}, 0, 1))
        self.assertEqual(results[2], ({"origin_task": {"choice": "none"}}, 0, 2))

    def test_default_batch_packs_both_stages(self):
        # 独立读取未覆盖的默认配置，避免开发机的环境变量掩盖分包上限回退。
        keys = ("GEMINI_DECISION_PACK_MAX_TASKS", "GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS")
        with patch.dict(os.environ):
            for key in keys:
                os.environ.pop(key, None)
            defaults = runpy.run_path(scorer.config.__file__)
        limits = {key: defaults[key] for key in keys}
        self.assertEqual(tuple(limits.values()), (10, 6))

        ids = self.scoring_pair("packed-a") + self.scoring_pair("packed-b")
        with patch.multiple(scorer.config, **limits):
            with SessionLocal() as db:
                _, preview = crud.select_ai_score_candidates(db, self.uid, AIScoreBatchRequest(task_ids=ids))
            self.assertEqual((preview.pack_max_tasks, preview.estimated_requests), (10, 1))
            job = scorer.BatchScoreManager().start_job(
                self.uid, ids, sync=True,
                call_fn=lambda text, questions: decision_response(questions, fixes=["S02", "S04"]),
            )
        self.assertEqual(job["errors"], [])
        self.assertEqual((job["succeeded"], job["api_requests"], job["penalties_applied"]), (4, 2, 2))
        for prefix in ("packed-a", "packed-b"):
            meta = scorer.parse_score_meta(self.find(prefix + "-2").score_meta_json)
            self.assertEqual((meta["pack_size"], meta["followup_pack_size"]), (4, 2))
            self.assertEqual(meta["fixed_origin"]["task_id"], self.find(prefix + "-1").id)

    @patch.object(scorer.config, "GEMINI_DECISION_PACK_MAX_TASKS", 1)
    @patch.object(scorer.config, "GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS", 6)
    def test_single_session_limit_also_isolates_followup_requests(self):
        # 只把旧配置的主评分上限改成 1 时，归因仍应逐条请求。
        ids = self.scoring_pair("isolated-a") + self.scoring_pair("isolated-b")

        def evaluate(text, questions):
            self.assertNotIn("<session id=", text)
            self.assertNotIn("<followup_case id=", text)
            return decision_response(questions, fixes=[""] if "Title: 分页查询 2" in text else [])

        job = scorer.BatchScoreManager().start_job(self.uid, ids, call_fn=evaluate, sync=True)
        self.assertEqual(job["errors"], [])
        self.assertEqual((job["pack_max_tasks"], job["api_requests"], job["penalties_applied"]), (1, 6, 2))
        for prefix in ("isolated-a", "isolated-b"):
            meta = scorer.parse_score_meta(self.find(prefix + "-2").score_meta_json)
            self.assertEqual((meta["pack_size"], meta["followup_pack_size"]), (1, 1))
            self.assertEqual(meta["fixed_origin"]["task_id"], self.find(prefix + "-1").id)

    def test_resume_followup_after_either_stage_hits_quota(self):
        for stage in (1, 2):
            prefix = f"resume-stage-{stage}"
            origin, fixer = self.scoring_pair(prefix)
            ids = [origin, fixer]
            if stage == 1:
                self.report(sample(prefix + "-extra"))
                ids.append(self.find(prefix + "-extra").id)

            def hit_quota(text, questions):
                if "S02_is_followup_fix" in questions:
                    return decision_response(questions, fixes=["S02"])
                raise scorer.DecisionRateLimitError("日配额耗尽", is_quota_exhausted=True)

            job = scorer.BatchScoreManager().start_job(
                self.uid, ids, call_fn=hit_quota, concurrency=1, pack_max_tasks=2, sync=True)
            self.assertEqual((job["status"], job["succeeded"], job["followup_total"], job["followup_done"]),
                             ("rate_limited", 2, 1, 0))
            self.assertEqual(self.find(prefix + "-1").penalty_score, 0)
            with SessionLocal() as db:
                def preview(**kwargs):
                    req = AIScoreBatchRequest(task_ids=ids, **kwargs)
                    return crud.select_ai_score_candidates(db, self.uid, req)
                retry, summary = preview()
                self.assertEqual(set(retry), set(ids[1:]))
                self.assertEqual(summary.pending_followup_count, 1)
                self.assertEqual(summary.estimated_requests, int(stage == 1))
                self.assertEqual(preview(score_source="unscored", rating="未评价")[0], retry)
                self.assertNotIn(fixer, preview(check_followup=False)[0])
                self.assertEqual(preview(include_auto=True)[1].pending_followup_count, 0)

            calls = []
            def recover(text, questions):
                calls.append("origin_task" in questions)
                return decision_response(questions)

            # 新建管理器模拟重启，依赖数据库标志恢复。
            result = scorer.BatchScoreManager().start_job(self.uid, retry, call_fn=recover, sync=True)
            self.assertEqual(result["errors"], [])
            self.assertEqual(calls, [False, True] if stage == 1 else [True])
            self.assertEqual(self.find(prefix + "-1").penalty_score, 1.5)
            meta = scorer.parse_score_meta(self.find(prefix + "-2").score_meta_json)
            self.assertEqual((meta["pack_size"], meta["followup_pack_size"]), (2, 1))
            with SessionLocal() as db:
                self.assertEqual(preview()[0], [])

    def test_followup_rejects_rereport_during_attribution(self):
        for n in (1, 2):
            prefix = f"attr-race-{n}"
            ids = self.scoring_pair(prefix)

            def changed(text, questions):
                if "origin_task" in questions:
                    self.report(sample(f"{prefix}-{n}", 9, 950, rounds=3))
                return decision_response(questions, fixes=["S02"])

            result = scorer.BatchScoreManager().start_job(self.uid, ids, call_fn=changed, pack_max_tasks=2, sync=True)
            self.assertEqual(result["penalties_applied"], 0)
            self.assertIn("变更", result["errors"][0])
            self.assertIsNone(self.find(f"{prefix}-{n}").score_source)
            self.assertEqual(self.find(prefix + "-1").penalty_score, 0)
            self.assertNotIn("fixed_origin", scorer.parse_score_meta(self.find(prefix + "-2").score_meta_json))

    def test_missing_answers_retry_only_incomplete_and_never_apply_defaults(self):
        ids = self.scoring_pair("missing")

        def partial(text, questions):
            resp = decision_response(questions)
            for key in ("S02_output_quality", "output_quality"):
                resp["answers"].pop(key, None)
            return resp

        job = scorer.BatchScoreManager().start_job(self.uid, ids, call_fn=partial, pack_max_tasks=2, sync=True)
        self.assertEqual((job["api_requests"], job["succeeded"], job["failed"]), (2, 1, 1))
        self.assertIn("output_quality", job["errors"][0])
        self.assertEqual(self.find("missing-1").score_source, "auto")
        self.assertIsNone(self.find("missing-2").score)
        with SessionLocal() as db, self.assertRaises(scorer.DecisionApiError):
            scorer.score_single_task(db, self.uid, ids[1], call_fn=partial)

        # 两个归因合包，第一条缺少严重度且补跑仍缺，第二条照常归因。
        more = self.scoring_pair("missing-other")
        def partial_attr(text, questions):
            resp = decision_response(questions, fixes=["S02", "S04"])
            for key in ("F01_fix_severity", "fix_severity"):
                resp["answers"].pop(key, None)
            return resp

        with patch.object(scorer.config, "GEMINI_DECISION_FOLLOWUP_PACK_MAX_TASKS", 2):
            job = scorer.BatchScoreManager().start_job(
                self.uid, ids + more, call_fn=partial_attr, pack_max_tasks=4, sync=True)
        self.assertEqual((job["api_requests"], job["penalties_applied"]), (3, 1))
        self.assertIn("fix_severity", job["errors"][0])
        self.assertEqual(self.find("missing-1").penalty_score, 0)
        self.assertEqual(self.find("missing-other-1").penalty_score, 1.5)
        with SessionLocal() as db:
            req = AIScoreBatchRequest(task_ids=ids + more)
            self.assertEqual(crud.select_ai_score_candidates(db, self.uid, req)[0], [ids[1]])

    def test_quota_drains_late_success_and_stops_backoff(self):
        ids = self.scoring_pair("drain")
        for i in (3, 4):
            self.report(sample(f"drain-{i}", task_name=f"分页查询 {i}"))
            ids.append(self.find(f"drain-{i}").id)
        entered = threading.Barrier(3, timeout=3)
        observed = threading.Event()
        attempts = []
        manager = scorer.BatchScoreManager()

        def respond(req, timeout):
            payload = json.loads(req.data)
            name = payload["input"].splitlines()[0][-1]
            attempts.append(name)
            entered.wait()
            if name == "1":
                raise urllib.error.HTTPError(req.full_url, 429, "quota", {}, io.BytesIO(b"Daily limit"))
            if name == "2":
                raise urllib.error.HTTPError(req.full_url, 429, "rpm", {"Retry-After": "90"}, io.BytesIO(b"RPM"))
            trip = next(iter(manager._jobs.values()))["_trip"]
            if trip.wait(2):
                observed.set()
            return io.BytesIO(json.dumps(decision_response(payload["questions"])).encode())

        with patch.object(scorer.config, "GEMINI_API_KEY", "test"), patch.object(
            scorer.urllib.request, "urlopen", side_effect=respond
        ):
            job = manager.start_job(self.uid, ids, pack_max_tasks=1, concurrency=3, sync=True)
        self.assertTrue(observed.is_set())
        self.assertEqual(sorted(attempts), ["1", "2", "3"])
        self.assertEqual((job["status"], job["api_requests"], job["succeeded"], job["failed"]),
                         ("rate_limited", 3, 1, 0))
        self.assertEqual(self.find("drain-3").score_source, "auto")
        self.assertIsNone(self.find("drain-4").score)

    def test_retry_after_and_actual_http_attempts(self):
        ids = self.scoring_pair("attempts")
        manager = scorer.BatchScoreManager()
        waits = []

        def respond(req, timeout):
            if mock.call_count <= 3:
                event = next(iter(manager._jobs.values()))["_trip"]
                event.wait = lambda delay: waits.append(delay)
                raise urllib.error.HTTPError(req.full_url, 429, "rpm", {"Retry-After": "90"}, io.BytesIO(b"RPM"))
            return io.BytesIO(json.dumps(decision_response(json.loads(req.data)["questions"])).encode())

        with patch.object(scorer.config, "GEMINI_API_KEY", "test"), patch.object(
            scorer.urllib.request, "urlopen", side_effect=respond
        ) as mock, self.assertLogs(scorer.logger, level="INFO") as logs:
            job = manager.start_job(self.uid, ids, concurrency=1, pack_max_tasks=2, sync=True)
        self.assertEqual(waits, [90, 90, 90])
        self.assertEqual((mock.call_count, job["api_requests"], job["succeeded"]), (4, 4, 2))
        packs = [line for line in logs.output if "批量 AI 分包" in line]
        self.assertEqual(len(packs), 1)
        self.assertRegex(packs[0], r"size=2 input_tokens=100 elapsed_ms=\d+ retries=3 status=ok")

    def test_pack_log_and_metadata_after_partial_retry(self):
        ids = self.scoring_pair("pack-trace")

        def incomplete_once(text, questions):
            result = decision_response(questions, fixes=[""])
            result["answers"].pop("S02_output_quality", None)
            return result

        with self.assertLogs(scorer.logger, level="INFO") as logs:
            job = scorer.BatchScoreManager().start_job(
                self.uid, ids, call_fn=incomplete_once, pack_max_tasks=2, sync=True)
        self.assertEqual((job["succeeded"], job["failed"], job["api_requests"]), (2, 0, 3))
        self.assertEqual(job["total_input_tokens"], 300)
        packs = [line for line in logs.output if "批量 AI 分包" in line]
        self.assertEqual(len(packs), 3)
        self.assertIn("split_reason=invalid_answers split_tasks=1", packs[0])
        self.assertIn("request=2 stage=scoring", packs[1])
        self.assertIn("request=3 stage=followup", packs[2])
        for line in packs:
            self.assertIn(job["job_id"], line)
            self.assertNotIn("分页查询", line)
            self.assertNotIn("pack-trace", line)
        origin = scorer.parse_score_meta(self.find("pack-trace-1").score_meta_json)
        fix = scorer.parse_score_meta(self.find("pack-trace-2").score_meta_json)
        self.assertEqual(origin["pack_size"], 2)
        self.assertEqual((fix["score_mode"], fix["pack_size"], fix["followup_pack_size"]), ("batch", 1, 1))

    def test_cancel_prevents_inflight_network_retry(self):
        ids = self.scoring_pair("stop-retry")
        manager = scorer.BatchScoreManager()

        def cancel(req, timeout):
            running = manager.get_active_job(self.uid)
            manager.cancel_job(self.uid, running["job_id"])
            raise urllib.error.HTTPError(req.full_url, 503, "unavailable", {}, io.BytesIO(b"busy"))

        with patch.object(scorer.config, "GEMINI_API_KEY", "test"), patch.object(
            scorer.urllib.request, "urlopen", side_effect=cancel
        ) as mock:
            job = manager.start_job(self.uid, ids, concurrency=1, sync=True)
        self.assertEqual((mock.call_count, job["api_requests"], job["status"]), (1, 1, "cancelled"))
        self.assertIsNone(self.find("stop-retry-1").score)

    def test_scoring_survives_idempotent_rereport_and_same_chunk_detach(self):
        # 1) 幂等重报（无内容变更）与收藏/改标题不应打断正在进行的单条 AI 打分
        self.report(sample("idem-1", 5, 200))
        tid = self.find("idem-1").id

        def during_idempotent(*_args):
            self.report(sample("idem-1", 6, 200))
            with SessionLocal() as other:
                t = other.get(AITask, tid)
                t.is_favorited = True
                t.updated_at = utcnow()
                other.commit()
            return {
                "answers": {
                    "user_satisfaction": {"score": 3.5, "confidence": 0.9},
                    "output_quality": {"score": 3.5, "confidence": 0.9},
                    "has_user_feedback": {"noul": 0.9, "confidence": 0.9},
                    "rework_or_correction": {"noul": 0.05, "confidence": 0.9},
                    "completion_status": {"choice": "completed", "confidence": 0.95},
                    "is_followup_fix": {"noul": 0.02, "confidence": 0.95},
                },
                "usage": {"total_input_tokens": 100},
            }

        with SessionLocal() as db:
            res = scorer.score_single_task(db, self.uid, tid, call_fn=during_idempotent)
        self.assertEqual(res["score_source"], "auto")
        self.assertEqual(self.find("idem-1").score_source, "auto")

        # 2) 批量重评同 chunk 内后续任务解绑前置任务旧返工时，不得自踩前置快照导致 ScoreChangedError
        self.report(sample("orig-chunk", 1, 300), sample("fix-chunk", 2, 300))
        orig_id = self.find("orig-chunk").id
        fix_id = self.find("fix-chunk").id
        with SessionLocal() as db:
            orig = db.get(AITask, orig_id)
            fix = db.get(AITask, fix_id)
            orig.score_source = "auto"
            orig.raw_score = 9.0
            orig.penalty_score = 1.5
            orig.score = 7.5
            orig.score_meta_json = scorer.dump_score_meta({
                "followup_fixes": [{"task_id": fix_id, "short_id": "fix", "penalty": 1.5}],
            })
            fix.score_source = "auto"
            fix.raw_score = 8.5
            fix.score = 8.5
            fix.score_meta_json = scorer.dump_score_meta({
                "fixed_origin": {"task_id": orig_id, "short_id": "orig", "penalty": 1.5},
            })
            db.commit()

        orig_gate = threading.Event()

        def chunk_call(input_text, _questions):
            # 让 fix-chunk 先返回并解绑 orig-chunk，再放行 orig-chunk
            if "orig-chunk" in input_text:
                orig_gate.wait(timeout=3)
            else:
                orig_gate.set()
            return {
                "answers": {
                    "user_satisfaction": {"score": 3.5, "confidence": 0.9},
                    "output_quality": {"score": 3.5, "confidence": 0.9},
                    "has_user_feedback": {"noul": 0.9, "confidence": 0.9},
                    "rework_or_correction": {"noul": 0.05, "confidence": 0.9},
                    "completion_status": {"choice": "completed", "confidence": 0.95},
                    "is_followup_fix": {"noul": 0.02, "confidence": 0.95},
                },
                "usage": {"total_input_tokens": 100},
            }

        job = scorer.BatchScoreManager().start_job(
            self.uid, [orig_id, fix_id], call_fn=chunk_call, concurrency=2, sync=True, pack_max_tasks=1
        )
        self.assertEqual(job["failed"], 0, job["errors"])
        self.assertEqual(job["succeeded"], 2)
        self.assertEqual(self.find("orig-chunk").penalty_score, 0.0)

        # 3) 若同 chunk 内前置任务内容在并发期间被外部上报改写，即使同批解绑刷新评分态段，也不得绕过 ScoreChangedError
        self.report(sample("orig-ext", 1, 300), sample("fix-ext", 2, 300))
        oe_id = self.find("orig-ext").id
        fe_id = self.find("fix-ext").id
        with SessionLocal() as db:
            oe = db.get(AITask, oe_id)
            fe = db.get(AITask, fe_id)
            oe.score_source = "auto"
            oe.raw_score = 9.0
            oe.penalty_score = 1.5
            oe.score = 7.5
            oe.score_meta_json = scorer.dump_score_meta({
                "followup_fixes": [{"task_id": fe_id, "short_id": "fe", "penalty": 1.5}],
            })
            fe.score_source = "auto"
            fe.raw_score = 8.5
            fe.score = 8.5
            fe.score_meta_json = scorer.dump_score_meta({
                "fixed_origin": {"task_id": oe_id, "short_id": "oe", "penalty": 1.5},
            })
            db.commit()

        ext_gate = threading.Event()

        def ext_chunk_call(input_text, _questions):
            if "orig-ext" in input_text:
                ext_gate.wait(timeout=3)
            else:
                # 在 fix-ext 返回前，外部上报更新了 orig-ext 的真实内容（tokens 300 -> 900）
                self.report(sample("orig-ext", 5, 900))
                ext_gate.set()
            return {
                "answers": {
                    "user_satisfaction": {"score": 3.5, "confidence": 0.9},
                    "output_quality": {"score": 3.5, "confidence": 0.9},
                    "has_user_feedback": {"noul": 0.9, "confidence": 0.9},
                    "rework_or_correction": {"noul": 0.05, "confidence": 0.9},
                    "completion_status": {"choice": "completed", "confidence": 0.95},
                    "is_followup_fix": {"noul": 0.02, "confidence": 0.95},
                },
                "usage": {"total_input_tokens": 100},
            }

        job_ext = scorer.BatchScoreManager().start_job(
            self.uid, [oe_id, fe_id], call_fn=ext_chunk_call, concurrency=2, sync=True, pack_max_tasks=1
        )
        self.assertEqual(job_ext["failed"], 1)
        self.assertIsNone(self.find("orig-ext").score_source)

    def test_duplicate_running_preserves_last_content_at_and_ref_lookup_hardening(self):
        # 1) running 心跳重复上报（内容未变）不得推进 last_content_at，避免误杀前一轮滞后 completed
        self.report(sample("hb-race", 1, 200, status="completed"))
        self.report(sample("hb-race", 4, 200, status="running"))
        self.report(sample("hb-race", 5, 200, status="running"))
        # 前一轮 10:03 的滞后带回复上报应仍可补入
        self.report(sample("hb-race", 3, 600, status="completed"))
        row = self.find("hb-race")
        self.assertEqual(row.total_tokens, 600)

        # 2) _extract_referenced_session_tokens 排除 0x / # 色值，且 SQL 召回兼容大写 UUID 与无 short_id 拆天行
        upper_uuid = "AB12CD34-5678-90AB-CDEF-1234567890AB"
        self.report(sample(f"{upper_uuid}_20261221", 2, 400, short_id=None, raw_session_id=None, status="completed"))
        self.report(sample(
            "rev-upper", 8, 400, status="completed",
            task_name="Review 会话",
            questions=f"1、忽略 0x1a2b3c4d 和 #2b3c4d5e，review {upper_uuid.lower()} 一遍",
            messages=[
                {"role": "user", "content": f"忽略 0x1a2b3c4d 和 #2b3c4d5e，review {upper_uuid.lower()} 一遍"},
                {"role": "assistant", "content": "已查出高危问题并修复"},
            ],
        ))
        with SessionLocal() as db:
            rev = db.query(AITask).filter_by(user_id=self.uid, session_id="rev-upper").first()
            full_refs, short_refs = scorer._extract_referenced_session_tokens(rev, scorer._parse_task_messages(rev))
            self.assertIn(upper_uuid.lower(), full_refs)
            self.assertNotIn("1a2b3c4d", short_refs)
            self.assertNotIn("2b3c4d5e", short_refs)
            cands = scorer._find_followup_candidates(db, self.uid, rev, scorer._parse_task_messages(rev))
            self.assertTrue(cands and cands[0].session_id == f"{upper_uuid}_20261221")

    def test_timed_out_running_converges_on_late_report(self):
        self.report(sample("zombie-run", 10, 0, status="running", is_placeholder=True))
        with SessionLocal() as db:
            row = db.query(AITask).filter_by(user_id=self.uid, session_id="zombie-run").first()
            stale_ts = utcnow() - timedelta(minutes=120)
            row.running_since = stale_ts
            row.status_updated_at = stale_ts
            row.last_event_at = datetime(2026, 12, 21, 10, 15, tzinfo=timezone.utc).replace(tzinfo=None)
            db.commit()
        # 滞后但带真实内容的补报到达已超时僵尸 running 行，应正常收敛为 completed
        self.report(sample("zombie-run", 12, 500, status="completed"))
        row = self.find("zombie-run")
        self.assertEqual(row.status, "completed")
        self.assertEqual(row.total_tokens, 500)

    def test_backup_retains_three_successful_dates_across_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, target = root / "live.db", root / "backups"
            live = sqlite3.connect(src)
            try:
                live.execute("PRAGMA journal_mode=WAL")
                live.execute("CREATE TABLE ai_tasks(id INTEGER PRIMARY KEY)")
                live.execute("INSERT INTO ai_tasks VALUES (42)")
                live.commit()
                today = date(2026, 12, 21)
                target.mkdir()
                manual = target / "before-release.sqlite3"
                manual.touch()
                unrelated = target / "daily-2026-02-31.sqlite3"
                unrelated.touch()
                for i in (40, 28, 8, 0, 0):
                    snapshot = backup(src, target, today - timedelta(days=i))
                self.assertEqual(set(target.iterdir()), {
                    manual, unrelated, target / "daily-2026-11-23.sqlite3",
                    target / "daily-2026-12-13.sqlite3", target / "daily-2026-12-21.sqlite3",
                })
                self.assertEqual(snapshot.stat().st_mode & 0o777, 0o600)
                copy = sqlite3.connect(snapshot)
                try:
                    self.assertEqual(copy.execute("SELECT id FROM ai_tasks").fetchone(), (42,))
                finally:
                    copy.close()
            finally:
                live.close()

    def test_failed_backup_keeps_previous_three_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, target = root / "tasks.db", root / "snapshots"
            today = date(2026, 12, 21)
            con = sqlite3.connect(db)
            try:
                con.execute("CREATE TABLE ai_tasks(id INTEGER PRIMARY KEY)")
                for i in (12, 8, 1):
                    con.execute("INSERT INTO ai_tasks VALUES (?)", (i,))
                    con.commit()
                    backup(db, target, today - timedelta(days=i))
            finally:
                con.close()

            def contents():
                return {p.name: p.read_bytes() for p in target.iterdir()}

            previous = contents()
            self.assertEqual(len(previous), 3)
            with self.assertRaises(sqlite3.Error):
                backup(root / "missing.db", target, today)
            self.assertEqual(contents(), previous)
            invalid = root / "no-tasks.db"
            sqlite3.connect(invalid).close()
            with self.assertRaises(sqlite3.Error):
                backup(invalid, target, today)
            self.assertEqual(contents(), previous)
            with patch("backup_db.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    backup(db, target, today - timedelta(days=1))
            self.assertEqual(contents(), previous)

    def test_pricing_distinguishes_missing_free_and_unverified(self):
        stamp = datetime(2026, 12, 21, 10, 0, tzinfo=rc.CST)
        with patch.object(rc, "lookup_model", return_value=("demo", None, None)):
            missing = rc.make_message("assistant", "no price", stamp, "new-model", inp=500)
        with patch.object(rc, "lookup_model", return_value=("demo", (0, 0, 0, 0, 0), None)):
            free = rc.make_message("assistant", "free", stamp + timedelta(days=1), "free", inp=500)
        parts = rc.build_tasks("codex", "price-split", "demo", "price-split", stamp, stamp + timedelta(days=1),
                               ["问"], [rc.subagent_message("test", [missing], []), free], "device")
        self.assertEqual([x["pricing_missing"] for x in parts], [True, False])
        self.report(*(TaskReportItem(**part) for part in parts), sample("price-split-legacy"))
        with SessionLocal() as db:
            f = crud.TaskFilter(self.uid, keyword="price-split")
            overview = crud.get_insights(db, f)
            self.assertEqual(overview.model_total.unpriced_count, 2)
            self.assertEqual(overview.model_total.model_dump(), crud.get_stats_summary(db, f).model_dump())
            pages = [crud.get_tasks(db, f, "total_tokens", "desc", page, 1)[2][0] for page in range(3)]
            self.assertEqual([item.total_tokens for item in pages], [500, 500, 200])
            self.assertEqual(len({item.id for item in pages}), 3)

    def test_worker_retries_until_transcript_ready_and_checks_response(self):
        worker = object.__new__(RemoteWorker)
        worker.cfg, worker.server_url, worker.token = {"sync_delay_sec": 0}, "local", "test"
        with patch("remote_worker.time.sleep"), patch.object(
            rc, "collect_single_session_tasks", side_effect=[
                [], [{"session_id": "one"}],
                [{"session_id": "one"}],
                [{"session_id": "one_y"}, {"session_id": "one"}],
                [{"session_id": "one"}],
                [{"session_id": "one"}],
            ]
        ), patch.object(
            rc, "api_post", side_effect=[
                {"success": True},
                {"success": True, "skipped": 1, "skipped_stale": 1, "skipped_foreign": 0},
                {"success": True, "updated": 1, "skipped": 1, "skipped_stale": 1, "skipped_foreign": 0},
                {"success": True, "skipped": 1, "skipped_stale": 0, "skipped_foreign": 1},
                {"success": True, "skipped": 1},
            ]
        ) as post:
            self.assertTrue(worker._default_sync_session("codex", "one", "pc"))
            self.assertIn("event_time", post.call_args.args[2]["tasks"][0])
            # Hook 抢先完成导致过时跳过 -> 视为已同步成功
            self.assertTrue(worker._default_sync_session("codex", "one", "pc"))
            # 跨天拆行部分过时跳过 + 今日行已更新 -> 视为成功
            self.assertTrue(worker._default_sync_session("codex", "one", "pc"))
            # 异主跳过或旧接口未知跳过 -> 判失败
            self.assertFalse(worker._default_sync_session("codex", "one", "pc"))
            self.assertFalse(worker._default_sync_session("codex", "one", "pc"))

    def test_worker_reconnect_and_failed_sync(self):
        class Socket:
            def __init__(self):
                self.messages = []

            async def send_json(self, payload):
                self.messages.append(payload)

        async def connect(hub, active=()):
            return await hub.register_worker(self.uid, Socket(), {
                "device_name": "remote-test", "tools": [{"source": "codex"}],
                "active_runs": list(active), "reconcile": False,
            })

        async def dispatch(hub, sid):
            with SessionLocal() as db:
                task = db.query(AITask).filter_by(user_id=self.uid, session_id=sid).first() if sid else None
                return await hub.dispatch_run(
                    db, self.uid, task=task, device_name="remote-test", action="continue" if sid else "new",
                    source="codex", client_kind="codex", target_session_id=sid, workspace_path="/tmp",
                    model=None, effort=None, permission_mode="auto", prompt="test",
                )

        async def run():
            hub = RemoteHub()
            conn = await connect(hub)
            self.report(sample("restart-race"))
            current = await dispatch(hub, "restart-race")

            async def emit(seq, event, **fields):
                await hub.handle_worker_message(conn, dict(type="run_event", run_id=current.id,
                                                          seq=seq, event=event, **fields))

            await emit(1, "started")
            await emit(2, "text_delta", text="part 1")
            await emit(3, "tool_step", title="build", step_id="step")
            await asyncio.wait_for(hub._stream_saves[current.id], timeout=2)
            self.assertEqual(conn.ws.messages[-1]["seq"], 3)
            hub.reset()
            conn = await connect(hub, [current.id])
            with self.assertRaises(HTTPException) as caught:
                await dispatch(hub, "restart-race")
            self.assertEqual(caught.exception.status_code, 409)
            await emit(2, "text_delta", text="replay")
            await emit(4, "text_delta", text=" part 2")
            await emit(5, "completed")
            with SessionLocal() as db:
                run = db.get(RemoteRun, current.id)
                self.assertEqual((run.last_seq, run.output_text), (5, "part 1 part 2"))
                self.assertIn("build", run.steps_json)
                before = crud.get_stats_summary(db, crud.TaskFilter(self.uid)).usage_count

            previous = current
            current = await dispatch(hub, "restart-race")
            await emit(1, "started")
            await hub.handle_worker_message(conn, {
                "type": "run_event", "run_id": previous.id, "seq": 6, "event": "task_synced", "synced": True,
            })
            self.assertEqual(self.find("restart-race").status, "running")
            await emit(2, "completed")

            current = await dispatch(hub, None)
            await emit(1, "started")
            await emit(2, "session", session_id="sync-failure")
            await emit(3, "completed", session_id="sync-failure", text="done", syncing=True)
            await emit(4, "task_synced", session_id="sync-failure", synced=False)
            with SessionLocal() as db:
                result = db.get(RemoteRun, current.id)
                self.assertIn("同步失败", result.error_message)
                self.assertEqual(result.output_text, "done")
                self.assertEqual(crud.get_stats_summary(db, crud.TaskFilter(self.uid)).usage_count, before)
                with self.assertRaises(ValueError):
                    scorer.score_single_task(db, self.uid, result.result_task_id, call_fn=lambda *_: {})
            self.report(sample("sync-failure"))
            self.assertFalse(self.find("sync-failure").is_placeholder)
            with SessionLocal() as db:
                self.assertEqual(crud.get_stats_summary(db, crud.TaskFilter(self.uid)).usage_count, before + 1)

            # 若本机实时 Hook 已先将真实会话同步完成，即使 Worker 上报 task_synced(synced=False) 也不误写同步失败
            current = await dispatch(hub, None)
            await emit(1, "started")
            await emit(2, "session", session_id="hook-already-synced")
            await emit(3, "completed", session_id="hook-already-synced", text="ok", syncing=True)
            self.report(TaskReportItem(**{
                **sample("hook-already-synced").model_dump(),
                "event_time": datetime.now(timezone.utc),
            }))
            await emit(4, "task_synced", session_id="hook-already-synced", synced=False)
            with SessionLocal() as db:
                run_ok = db.get(RemoteRun, current.id)
                self.assertFalse(run_ok.error_message)

            # 离线中止在重查写锁时若发现任务已进入 completed 终态，绝不篡改为 aborted
            current = await dispatch(hub, None)
            await emit(1, "started")
            with SessionLocal() as db:
                r_done = db.get(RemoteRun, current.id)
                r_done.status = "completed"
                r_done.finished_at = utcnow()
                db.commit()
            hub.reset()
            with SessionLocal() as db:
                # 模拟发送前已读到旧 running 状态，重查写锁时已是 completed
                stale_state = hub._runs.get(current.id)
                self.assertIsNone(stale_state)
                res_abort = await hub.abort_run(db, self.uid, current.id)
                self.assertEqual(res_abort.status, "completed")
                self.assertEqual(db.get(RemoteRun, current.id).status, "completed")

        asyncio.run(run())

    def test_decisions_fallback_triggers_after_3_consecutive_429_and_enters_cooldown(self):
        import time
        from app import gemini_fallback

        gemini_fallback.reset_fallback_state()
        self.addCleanup(gemini_fallback.reset_fallback_state)

        calls = []

        def ok_resp():
            return io.BytesIO(json.dumps({"answers": {"ok": {"type": "noul", "noul": 0.9}}, "usage": {"total_input_tokens": 10}}).encode())

        # 1) 中转偶发 2 次 429 后第 3 次成功：绝不触发官方降级，且连续计数清零
        primary_hits = {"n": 0}

        def recover_on_third(req, timeout):
            calls.append((req.full_url, req.get_header("X-goog-api-key")))
            if "relay.example" in req.full_url:
                primary_hits["n"] += 1
                if primary_hits["n"] <= 2:
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "quota", {},
                        io.BytesIO(b'{"error":{"code":429,"message":"Daily limit"}}'),
                    )
            return ok_resp()

        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(scorer.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8TestFallbackKey000000000000000000000000000001"),
            patch.object(scorer.config, "GEMINI_FALLBACK_PROXY", ""),
            patch.object(scorer.config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3),
            patch.object(scorer.config, "GEMINI_FALLBACK_COOLDOWN_SECONDS", 300),
            patch.object(scorer.time, "sleep", return_value=None),
            patch.object(scorer.urllib.request, "urlopen", side_effect=recover_on_third),
        ):
            data = scorer.call_decisions_api("hello", {"ok": {"type": "noul"}})
            self.assertIn("answers", data)
            self.assertEqual(len(calls), 3)
            self.assertTrue(all("relay.example" in u for u, _ in calls))
            self.assertFalse(gemini_fallback.is_primary_in_cooldown(scorer.config.GEMINI_DECISION_MODEL))

            # 2) 中转连续 3 次 429：第 3 次后立即切换官方 AI Studio 重试并激活冷却
            calls.clear()

            def relay_always_429(req, timeout):
                calls.append((req.full_url, req.get_header("X-goog-api-key")))
                if "relay.example" in req.full_url:
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "quota", {},
                        io.BytesIO(b'{"error":{"code":429,"message":"All available accounts for model gemini-decision-2 are cooling down; Daily limit"}}'),
                    )
                return ok_resp()

            with patch.object(scorer.urllib.request, "urlopen", side_effect=relay_always_429):
                data = scorer.call_decisions_api("hello", {"ok": {"type": "noul"}})
                self.assertIn("answers", data)
                self.assertEqual(len(calls), 4)
                self.assertEqual(sum(1 for u, _ in calls if "relay.example" in u), 3)
                self.assertEqual(calls[-1][0], "https://generativelanguage.googleapis.com/v1beta/decisions")
                self.assertEqual(calls[-1][1], "AQ.Ab8TestFallbackKey000000000000000000000000000001")
                self.assertTrue(gemini_fallback.is_primary_in_cooldown(scorer.config.GEMINI_DECISION_MODEL))

                # 3) 冷却期内直接走官方接口，不再白撞中转
                calls.clear()
                data2 = scorer.call_decisions_api("hello2", {"ok": {"type": "noul"}})
                self.assertIn("answers", data2)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], "https://generativelanguage.googleapis.com/v1beta/decisions")

                # 4) 冷却期满后自动恢复优先试探主中转
                future = time.monotonic() + 3600
                self.assertFalse(gemini_fallback.is_primary_in_cooldown(scorer.config.GEMINI_DECISION_MODEL, now=future))

        # 5) 批量打分触发中转连续 3 次 429 硬限流时自动切官方完成整批，不熔断
        gemini_fallback.reset_fallback_state()
        pair = self.scoring_pair("fb-batch")
        batch_calls = []

        def batch_respond(req, timeout):
            batch_calls.append(req.full_url)
            if "relay.example" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "quota", {},
                    io.BytesIO(b'{"error":{"code":429,"message":"Daily limit"}}'),
                )
            return io.BytesIO(json.dumps(decision_response(json.loads(req.data)["questions"])).encode())

        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(scorer.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8BatchKey000000000000000000000000000000000001"),
            patch.object(scorer.config, "GEMINI_FALLBACK_PROXY", ""),
            patch.object(scorer.config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3),
            patch.object(scorer.config, "GEMINI_FALLBACK_COOLDOWN_SECONDS", 300),
            patch.object(scorer.urllib.request, "urlopen", side_effect=batch_respond),
        ):
            job = scorer.BatchScoreManager().start_job(
                self.uid, pair, concurrency=1, pack_max_tasks=1, check_followup=False, sync=True
            )
        self.assertEqual((job["status"], job["succeeded"], job["failed"]), ("completed", 2, 0))
        # 第 1 条任务试探中转 3 次 429 后切官方成功；第 2 条任务在冷却期内直接走官方
        self.assertEqual(sum(1 for u in batch_calls if "relay.example" in u), 3)
        self.assertEqual(sum(1 for u in batch_calls if "generativelanguage.googleapis.com" in u), 2)

    def test_decisions_fallback_proxy_and_non_429_isolation(self):
        from app import gemini_fallback

        gemini_fallback.reset_fallback_state()
        self.addCleanup(gemini_fallback.reset_fallback_state)

        # 1) 同源同密钥自动去重不启用降级
        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"),
            patch.object(scorer.config, "GEMINI_API_KEY", "same-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "same-key-123456"),
        ):
            self.assertFalse(gemini_fallback.fallback_configured())

        # 2) HTTP 400 风控绝不切官方；配置 GEMINI_FALLBACK_PROXY 时仅官方请求走代理 opener
        proxy_calls = []
        direct_calls = []

        class _FakeProxyOpener:
            def open(self, req, timeout=None):
                proxy_calls.append((req.full_url, req.get_header("X-goog-api-key")))
                return io.BytesIO(json.dumps({"answers": {"ok": {"type": "noul", "noul": 0.9}}}).encode())

        def relay_400(req, timeout):
            direct_calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 400, "blocked", {}, io.BytesIO(b"SAFETY policy blocked"))

        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(scorer.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8ProxyTestKey00000000000000000000000000000001"),
            patch.object(scorer.config, "GEMINI_FALLBACK_PROXY", "http://172.19.0.1:7895"),
            patch.object(scorer.config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3),
            patch.object(scorer.time, "sleep", return_value=None),
            patch.object(gemini_fallback, "_get_proxy_opener", return_value=_FakeProxyOpener()),
            patch.object(scorer.urllib.request, "urlopen", side_effect=relay_400),
        ):
            with self.assertRaises(scorer.DecisionSafetyBlockedError):
                scorer.call_decisions_api("hello", {"ok": {"type": "noul"}})
            self.assertEqual(len(direct_calls), 1)
            self.assertEqual(proxy_calls, [])

            # 连续 3 次 429 后官方请求通过代理 opener 发出，主请求仍直连
            direct_calls.clear()

            def relay_429(req, timeout):
                direct_calls.append(req.full_url)
                raise urllib.error.HTTPError(req.full_url, 429, "quota", {}, io.BytesIO(b"Daily limit"))

            with patch.object(scorer.urllib.request, "urlopen", side_effect=relay_429):
                res = scorer.call_decisions_api("hello", {"ok": {"type": "noul"}})
            self.assertIn("answers", res)
            self.assertEqual(len(direct_calls), 3)
            self.assertEqual(len(proxy_calls), 1)
            self.assertEqual(proxy_calls[0][0], "https://generativelanguage.googleapis.com/v1beta/decisions")

        # 3) 历史偶发 429 超过连续判定窗口后应自动清零，不跨时段叠加误降级；代理缺 scheme 时自动补 http://
        gemini_fallback.reset_fallback_state()
        t0 = 1000.0
        self.assertEqual(gemini_fallback.record_primary_429("gemini-decision-2", now=t0)[0], 1)
        self.assertEqual(gemini_fallback.record_primary_429("gemini-decision-2", now=t0 + 2)[0], 2)
        c_stale, _, hit_stale, _ = gemini_fallback.record_primary_429("gemini-decision-2", now=t0 + 600)
        self.assertEqual((c_stale, hit_stale), (1, False))
        self.assertEqual(gemini_fallback._normalize_proxy_url("172.19.0.1:7895"), "http://172.19.0.1:7895")
        self.assertEqual(gemini_fallback._normalize_proxy_url("http://172.19.0.1:7895"), "http://172.19.0.1:7895")

        # 4) 主网关与官方同时 429 硬限流时正常报错，不回切死循环
        gemini_fallback.reset_fallback_state()
        seen_urls = []

        def both_429(req, timeout):
            seen_urls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "quota", {}, io.BytesIO(b"Daily limit"))

        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(scorer.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8Both429Key0000000000000000000000000000000001"),
            patch.object(scorer.config, "GEMINI_FALLBACK_PROXY", ""),
            patch.object(scorer.config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3),
            patch.object(scorer.time, "sleep", return_value=None),
            patch.object(scorer.urllib.request, "urlopen", side_effect=both_429),
        ):
            with self.assertRaises(scorer.DecisionRateLimitError) as ctx:
                scorer.call_decisions_api("hello", {"ok": {"type": "noul"}})
            self.assertIn("官方备用接口同样受限", str(ctx.exception))
            self.assertEqual(len(seen_urls), 4)
            self.assertEqual(seen_urls[-1], "https://generativelanguage.googleapis.com/v1beta/decisions")

    def test_voice_fallback_disabled_by_default_and_configurable(self):
        from app import gemini_fallback, voice

        gemini_fallback.reset_fallback_state()
        self.addCleanup(gemini_fallback.reset_fallback_state)
        self.assertFalse(voice.config.GEMINI_VOICE_FALLBACK_ENABLED)

        seen = []

        def relay_429(req, timeout):
            seen.append(req.full_url)
            if "relay.example" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 429, "rpm", {}, io.BytesIO(b"RPM exceeded"))
            return io.BytesIO(json.dumps({"candidates": [{"content": {"parts": [{"text": "转写成功"}]}}]}).encode())

        # 1) 默认关闭：即使配了 GEMINI_FALLBACK_API_KEY，语音遇 429 也直接报错不切官方
        with (
            patch.object(voice.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(voice.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(voice.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(voice.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8VoiceKey000000000000000000000000000000000001"),
            patch.object(voice.config, "GEMINI_FALLBACK_PROXY", ""),
            patch.object(voice.config, "GEMINI_VOICE_FALLBACK_ENABLED", False),
            patch.object(voice.time, "sleep", return_value=None),
            patch.object(voice.urllib.request, "urlopen", side_effect=relay_429),
        ):
            with self.assertRaises(voice.VoiceUpstreamError):
                voice.call_generate_content("gemini-transcribe-1", [{"role": "user", "parts": [{"text": "hi"}]}])
            self.assertTrue(all("relay.example" in u for u in seen))

        # 2) 手动开启：连续 3 次 429 后降级至官方接口成功，且不影响其他模型分桶
        seen.clear()
        gemini_fallback.reset_fallback_state()
        with (
            patch.object(voice.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(voice.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(voice.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(voice.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8VoiceKey000000000000000000000000000000000001"),
            patch.object(voice.config, "GEMINI_FALLBACK_PROXY", ""),
            patch.object(voice.config, "GEMINI_VOICE_FALLBACK_ENABLED", True),
            patch.object(voice.config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3),
            patch.object(voice.time, "sleep", return_value=None),
            patch.object(voice.urllib.request, "urlopen", side_effect=relay_429),
        ):
            data = voice.call_generate_content("gemini-transcribe-1", [{"role": "user", "parts": [{"text": "hi"}]}])
            self.assertEqual(voice._extract_candidate_text(data), "转写成功")
            self.assertEqual(len(seen), 4)
            self.assertEqual(sum(1 for u in seen if "relay.example" in u), 3)
            self.assertIn("generativelanguage.googleapis.com/v1beta/models/gemini-transcribe-1:generateContent", seen[-1])
            self.assertFalse(gemini_fallback.is_primary_in_cooldown("gemini-decision-2"))

    def test_aq_fallback_key_and_proxy_auth_redaction(self):
        from app import logging_setup

        fake_aq = "AQ." + "Ab8RN6L_" + "testSampleSecretKeyValue1234567890abcdefgh"
        raw = f"key={fake_aq} literal=my_custom_fb_secret proxy=http://alice:s3cr3t@172.19.0.1:7895"
        with patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "my_custom_fb_secret"):
            log_out = logging_setup.redact_log_text(raw)
            self.assertNotIn(fake_aq, log_out)
            self.assertNotIn("my_custom_fb_secret", log_out)
            self.assertNotIn("alice:s3cr3t", log_out)
            self.assertIn("http://***@172.19.0.1:7895", log_out)

            san_out = scorer.sanitize_text(raw)
            self.assertNotIn(fake_aq, san_out)
            self.assertNotIn("my_custom_fb_secret", san_out)

    def test_preview_and_batch_exclude_non_user_empty_fragment(self):
        # 1) 小体积、无有效 user 消息的残片（即便 questions 非 [续] 开头）在预览阶段就应计入 skipped_no_messages_count
        self.report(sample(
            "empty-no-user-small",
            task_name="无用户提问残片",
            questions="仅保留一段普通标题",
            messages=[{"role": "assistant", "content": "系统自动收尾输出"}],
        ))
        self.report(sample("empty-no-user-valid", task_name="正常可打分会话"))
        # 2) 大体积（>4096 字节）无 user 消息残片：预览阶段不载入大文本，运行时应扣减 total 而不虚增 done
        self.report(sample(
            "empty-no-user-large",
            task_name="大体积无用户残片",
            questions="大体积收尾标题",
            messages=[{"role": "assistant", "content": "x" * 5000}],
        ))
        small_id = self.find("empty-no-user-small").id
        valid_id = self.find("empty-no-user-valid").id
        large_id = self.find("empty-no-user-large").id

        with SessionLocal() as db:
            ids, preview = crud.select_ai_score_candidates(
                db, self.uid, AIScoreBatchRequest(task_ids=[small_id, valid_id, large_id])
            )
        self.assertNotIn(small_id, ids)
        self.assertIn(valid_id, ids)
        self.assertEqual(preview.skipped_no_messages_count, 1)

        # 运行时若大体积残片被过滤且剩余包 429 熔断：total 应实时扣减为 1，done 保持 0，避免出现 done=1/2 且 ok=0
        def hit_quota(text, questions):
            raise scorer.DecisionRateLimitError("配额耗尽", is_quota_exhausted=True)

        job = scorer.BatchScoreManager().start_job(
            self.uid, [large_id, valid_id], call_fn=hit_quota, concurrency=1, sync=True
        )
        self.assertEqual((job["status"], job["total"], job["done"], job["succeeded"], job["failed"]),
                         ("rate_limited", 1, 0, 0, 0))

    def test_global_observability_logs_and_uvicorn_file_capture(self):
        import logging
        from pathlib import Path
        from app import gemini_fallback, logging_setup, voice

        gemini_fallback.reset_fallback_state()
        self.addCleanup(gemini_fallback.reset_fallback_state)

        # 1) uvicorn.error 异常栈脱敏落盘进 app.log，且 uvicorn.access 不刷屏 app.log
        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "logs" / "app.log"
            uv_err = logging.getLogger("uvicorn.error")
            uv_acc = logging.getLogger("uvicorn.access")
            try:
                with patch.object(scorer.config, "LOG_FILE", str(log_file)), \
                     patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8UvicornLogSecret00000000000000000000000001"):
                    logging_setup.setup_logging(force=True)
                    uv_err.error("uvicorn 启动异常 key=%s", scorer.config.GEMINI_FALLBACK_API_KEY)
                    uv_acc.info("127.0.0.1 - GET /api/v1/tasks 200")
                    for h in logging.getLogger("ai_task_dashboard").handlers:
                        h.flush()
                    content = log_file.read_text(encoding="utf-8")
                    self.assertIn("uvicorn 启动异常", content)
                    self.assertNotIn("AQ.Ab8UvicornLogSecret", content)
                    self.assertNotIn("GET /api/v1/tasks 200", content)
            finally:
                logging_setup.setup_logging(force=True)

        # 2) gemini_fallback 状态迁移日志 + scorer 中间重试/非 JSON/分包 channel 与 fallback_reqs 日志
        with self.assertLogs(gemini_fallback.logger, level="INFO") as fb_logs:
            with patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://generativelanguage.googleapis.com"), \
                 patch.object(scorer.config, "GEMINI_API_KEY", "same-key-123"), \
                 patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"), \
                 patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "same-key-123"):
                self.assertFalse(gemini_fallback.fallback_configured())
            gemini_fallback.record_primary_429("gemini-decision-2", now=100.0)
            gemini_fallback.record_primary_success("gemini-decision-2")
            gemini_fallback.record_primary_429("gemini-decision-2", now=200.0)
            gemini_fallback.record_primary_429("gemini-decision-2", now=900.0)
        joined_fb = "\n".join(fb_logs.output)
        self.assertIn("同源且密钥相同", joined_fb)
        self.assertIn("清零连续 429 计数", joined_fb)
        self.assertIn("已过连续窗口", joined_fb)

        # 3) scorer 503 中间重试与非 JSON 响应日志 + 批量分包 channel=official 与 fallback_reqs 汇总日志
        gemini_fallback.reset_fallback_state()
        seq = {"n": 0}

        def flakey_503_then_bad_json(req, timeout):
            seq["n"] += 1
            if seq["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"upstream busy"))
            return io.BytesIO(b"<html>502 Bad Gateway</html>")

        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(scorer.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", ""),
            patch.object(scorer.time, "sleep", return_value=None),
            patch.object(scorer.urllib.request, "urlopen", side_effect=flakey_503_then_bad_json),
            self.assertLogs(scorer.logger, level="WARNING") as sc_logs,
        ):
            with self.assertRaises(scorer.DecisionApiError):
                scorer.call_decisions_api("hello", {"ok": {"type": "noul"}}, max_retries=1)
        joined_sc = "\n".join(sc_logs.output)
        self.assertIn("触发 HTTP 503", joined_sc)
        self.assertIn("JSON 解析失败", joined_sc)

        # 4) 语音 429 默认不降级日志包含 voice_fallback=False 与 elapsed_ms=
        def voice_429(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 429, "rpm", {}, io.BytesIO(b"RPM"))

        with (
            patch.object(voice.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(voice.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(voice.config, "GEMINI_VOICE_FALLBACK_ENABLED", False),
            patch.object(voice.time, "sleep", return_value=None),
            patch.object(voice.urllib.request, "urlopen", side_effect=voice_429),
            self.assertLogs(voice.logger, level="WARNING") as vc_logs,
        ):
            with self.assertRaises(voice.VoiceUpstreamError):
                voice.call_generate_content("gemini-transcribe-1", [{"role": "user", "parts": [{"text": "hi"}]}], max_retries=0)
        self.assertTrue(any("voice_fallback=False" in line and "elapsed_ms=" in line for line in vc_logs.output))

        # 5) 批量降级走官方时分包日志带 channel=official，结束汇总带 fallback_reqs=1
        gemini_fallback.reset_fallback_state()
        self.report(sample("obs-fb-1", task_name="日志验证会话"))
        obs_id = self.find("obs-fb-1").id

        def relay_429_official_ok(req, timeout):
            if "relay.example" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 429, "quota", {}, io.BytesIO(b"Daily limit"))
            return io.BytesIO(json.dumps(decision_response(json.loads(req.data)["questions"])).encode())

        with (
            patch.object(scorer.config, "GEMINI_API_BASE_URL", "https://relay.example"),
            patch.object(scorer.config, "GEMINI_API_KEY", "relay-key-123456"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_BASE_URL", "https://generativelanguage.googleapis.com"),
            patch.object(scorer.config, "GEMINI_FALLBACK_API_KEY", "AQ.Ab8ObsFallbackKey00000000000000000000000000001"),
            patch.object(scorer.config, "GEMINI_FALLBACK_PROXY", ""),
            patch.object(scorer.config, "GEMINI_FALLBACK_TRIGGER_429_COUNT", 3),
            patch.object(scorer.urllib.request, "urlopen", side_effect=relay_429_official_ok),
            self.assertLogs(scorer.logger, level="INFO") as batch_logs,
        ):
            job = scorer.BatchScoreManager().start_job(
                self.uid, [obs_id], concurrency=1, pack_max_tasks=1, check_followup=False, sync=True
            )
        self.assertEqual(job["status"], "completed")
        joined_batch = "\n".join(batch_logs.output)
        self.assertIn("channel=official", joined_batch)
        self.assertIn("fallback_reqs=1", joined_batch)
