#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
远程执行全链路测试：
  - 元数据采集（raw_session_id / workspace_path / client_kind）与公开分享脱敏
  - 服务端 WebSocket 鉴权、多账号隔离、原地续跑、桌面 App 派生 CLI、新建任务、并发锁、权限拦截、中止与重启对账
  - Worker 安全白名单、环境变量清理、四工具 CLI 命令构造与流解析、事件缓冲重放、子进程执行与终止、RFC 6455 客户端实测
"""
import base64
import hashlib
import json
import os
import plistlib
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TMP}/test_remote.db")
os.environ.setdefault("SECRET_PATH", "sec_test")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from app.main import app  # noqa: E402
from app.remote import remote_hub  # noqa: E402
import report_client  # noqa: E402
import remote_worker  # noqa: E402

API = f"/{os.environ['SECRET_PATH']}/api/v1" if os.environ.get("SECRET_PATH") else "/api/v1"
TODAY = datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _make_task(session_id, **kw):
    base = {
        "task_date": TODAY,
        "source": "codex",
        "session_id": session_id,
        "raw_session_id": kw.pop("raw_session_id", session_id),
        "model_name": "GPT-6.1 Sol",
        "task_name": f"远程测试任务 {session_id}",
        "start_time": "10:00",
        "end_time": "10:15",
        "rounds": 2,
        "total_tokens": 2000,
        "cost": 0.25,
        "cost_str": "$0.25",
        "device_name": "7900X",
        "workspace_path": r"C:\Users\demo\IdeaProjects\ai-task-dashboard",
        "client_kind": "codex",
        "messages": [
            {"role": "user", "content": "先帮我检查一下后端结构"},
            {"role": "assistant", "content": "已检查完成，核心路由在 backend/app/main.py。"},
        ],
    }
    base.update(kw)
    return base


class RemoteBackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.database import engine
        cls.addClassCleanup(engine.dispose)
        from app.auth import login_limiter
        login_limiter.reset()
        cls.client = TestClient(app)
        cls.addClassCleanup(cls.client.close)
        cls.u1_token = cls._ensure_user("remote_u1", "secret123")
        cls.u2_token = cls._ensure_user("remote_u2", "secret123")
        cls.u1_headers = {"Authorization": f"Bearer {cls.u1_token}"}
        cls.u2_headers = {"Authorization": f"Bearer {cls.u2_token}"}

    @classmethod
    def _ensure_user(cls, username, password):
        r = cls.client.post(f"{API}/auth/register", json={"username": username, "password": password})
        if r.status_code == 200:
            return r.json()["token"]
        r = cls.client.post(f"{API}/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    def setUp(self):
        remote_hub.reset()

    def tearDown(self):
        remote_hub.reset()

    def _report_u1(self, *tasks):
        r = self.client.post(f"{API}/tasks/report", json={"tasks": list(tasks)}, headers=self.u1_headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _find_task_id(self, session_id):
        items = self.client.get(f"{API}/tasks", params={"page_size": 100}, headers=self.u1_headers).json()["items"]
        return next(t["id"] for t in items if t["session_id"] == session_id)

    def _hello_payload(self, device="7900X", **extra):
        base = {
            "type": "hello",
            "device_name": device,
            "os_name": "Windows 11",
            "hostname": "7900X",
            "worker_version": "1.0.1",
            "tools": [
                {"source": "antigravity", "available": True, "version": "1.6.1", "supports_continue": True},
                {"source": "codex", "available": True, "version": "0.179.0", "supports_continue": True},
            ],
            "workspace_roots": [r"C:\Users\demo\IdeaProjects"],
            "allow_bypass_permissions": False,
            "active_runs": [],
            "buffered_runs": [],
            "reconcile": True,
        }
        base.update(extra)
        return base

    def test_01_metadata_storage_and_share_hides_workspace(self):
        self._report_u1(
            _make_task(
                "codex-split-1_20261220",
                raw_session_id="codex-split-1",
                workspace_path="/Users/alice/IdeaProjects/demo",
                client_kind="codex",
            )
        )
        tid = self._find_task_id("codex-split-1_20261220")
        detail = self.client.get(f"{API}/tasks/{tid}", headers=self.u1_headers).json()
        self.assertEqual(detail["raw_session_id"], "codex-split-1")
        self.assertEqual(detail["workspace_path"], "/Users/alice/IdeaProjects/demo")
        self.assertEqual(detail["client_kind"], "codex")

        # 公开分享页不得泄露本地 workspace_path
        share_tok = self.client.post(f"{API}/tasks/{tid}/share", headers=self.u1_headers).json()["share_token"]
        shared = self.client.get(f"/s/api/{share_tok}").json()
        self.assertNotIn("workspace_path", shared)

    def test_02_ws_auth_and_multi_user_isolation(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(f"{API}/worker/ws") as ws:
                ws.send_json({"type": "hello", "device_name": "7900X"})
                ws.receive_json()

        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(f"{API}/remote/ws") as ws:
                ws.send_json({"type": "auth", "token": "bad-token"})
                ws.receive_json()

        with self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws:
            wws.send_json(self._hello_payload("7900X"))
            ack = wws.receive_json()
            self.assertEqual(ack["type"], "hello_ack")

            u1_devs = self.client.get(f"{API}/remote/devices", headers=self.u1_headers).json()["devices"]
            u2_devs = self.client.get(f"{API}/remote/devices", headers=self.u2_headers).json()["devices"]
            self.assertEqual([d["device_name"] for d in u1_devs], ["7900X"])
            self.assertEqual(u2_devs, [])

            # u2 不能往 u1 的设备下发任务
            r = self.client.post(
                f"{API}/remote/runs",
                json={
                    "device_name": "7900X",
                    "source": "codex",
                    "workspace_path": r"C:\Users\demo\IdeaProjects",
                    "prompt": "hi",
                },
                headers=self.u2_headers,
            )
            self.assertEqual(r.status_code, 503)

    def test_03_codex_continue_stream_dedup_and_concurrency_lock(self):
        self._report_u1(
            _make_task(
                "codex-sess-01_20261220",
                raw_session_id="codex-sess-01",
                device_name="7900X",
                source="codex",
                client_kind="codex",
            )
        )
        tid = self._find_task_id("codex-sess-01_20261220")

        with self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws:
            wws.send_json(self._hello_payload("7900X"))
            self.assertEqual(wws.receive_json()["type"], "hello_ack")

            with self.client.websocket_connect(f"{API}/remote/ws") as bws:
                bws.send_json({"type": "auth", "token": self.u1_token})
                hello = bws.receive_json()
                self.assertEqual(hello["type"], "hello")
                self.assertEqual(len(hello["devices"]), 1)

                # 免确认权限默认禁止
                r_forbid = self.client.post(
                    f"{API}/tasks/{tid}/remote/continue",
                    json={"prompt": "继续修 bug", "permission_mode": "bypass"},
                    headers=self.u1_headers,
                )
                self.assertEqual(r_forbid.status_code, 403)

                # 正常续聊
                r = self.client.post(
                    f"{API}/tasks/{tid}/remote/continue",
                    json={"prompt": "继续完善单元测试"},
                    headers=self.u1_headers,
                )
                self.assertEqual(r.status_code, 200, r.text)
                run = r.json()
                run_id = run["id"]
                self.assertEqual(run["action"], "continue")
                self.assertEqual(run["target_session_id"], "codex-sess-01")

                # Worker 收到精准原始 session_id 指令
                cmd = wws.receive_json()
                self.assertEqual(cmd["type"], "run")
                self.assertEqual(cmd["run_id"], run_id)
                self.assertEqual(cmd["session_id"], "codex-sess-01")

                # 同会话并发锁拦截第二次请求
                r_dup = self.client.post(
                    f"{API}/tasks/{tid}/remote/continue",
                    json={"prompt": "并发重复发"},
                    headers=self.u1_headers,
                )
                self.assertEqual(r_dup.status_code, 409)

                # Worker 上报流式事件（含重复 seq=2 去重、同 step_id 原地更新、以及更长完整正文覆盖）
                for seq, ev in [
                    (1, {"event": "started"}),
                    (2, {"event": "text_delta", "text": "正在修改"}),
                    (2, {"event": "text_delta", "text": "正在修改"}),  # 重复序号，应去重
                    (3, {"event": "tool_step", "step_id": "codex-c1", "kind": "command", "title": "执行命令", "detail": "pytest", "step_status": "running"}),
                    (4, {"event": "tool_step", "step_id": "codex-c1", "kind": "command", "title": "执行命令", "detail": "", "step_status": "done"}),
                    (5, {"event": "completed", "session_id": "codex-sess-01", "text": "正在修改，已完成。"}),
                ]:
                    wws.send_json({"type": "run_event", "run_id": run_id, "seq": seq, **ev})
                    ack = wws.receive_json()
                    self.assertEqual((ack["type"], ack["seq"]), ("ack", seq))

                snap = self.client.get(f"{API}/remote/runs/{run_id}", headers=self.u1_headers).json()
                self.assertEqual(snap["status"], "completed")
                self.assertEqual(snap["output_text"], "正在修改，已完成。")
                self.assertEqual(len(snap["steps"]), 1)
                self.assertEqual(snap["steps"][0]["status"], "done")
                self.assertEqual(snap["steps"][0]["detail"], "pytest")

                # 浏览器通道收到了 run_created + 去重后的流事件
                seen_events = []
                while True:
                    m = bws.receive_json()
                    if m.get("type") == "run_event" and m.get("run_id") == run_id:
                        seen_events.append((m["seq"], m["event"]))
                        if m["event"] == "completed":
                            break
                self.assertEqual(seen_events, [(1, "started"), (2, "text_delta"), (3, "tool_step"), (4, "tool_step"), (5, "completed")])

    def test_04_antigravity_app_auto_derives_cli_and_cli_continues_inplace(self):
        self._report_u1(
            _make_task(
                "agy-app-01",
                source="antigravity",
                client_kind="antigravity-app",
                workspace_path=r"C:\Users\demo\IdeaProjects\ai-task-dashboard",
            ),
            _make_task(
                "agy-cli-01",
                source="antigravity",
                client_kind="antigravity-cli",
                workspace_path=r"C:\Users\demo\IdeaProjects\ai-task-dashboard",
            ),
        )
        app_tid = self._find_task_id("agy-app-01")
        cli_tid = self._find_task_id("agy-cli-01")

        with self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws:
            wws.send_json(self._hello_payload("7900X"))
            self.assertEqual(wws.receive_json()["type"], "hello_ack")

            # 1) 桌面 App 任务自动走 derive_cli，下发带历史摘要的新 CLI 会话；同步新任务后保留原 task_id 并写入 result_task_id
            r1 = self.client.post(
                f"{API}/tasks/{app_tid}/remote/continue",
                json={"prompt": "接着把接口测试补上", "model": "gemini-4-neon", "effort": "high"},
                headers=self.u1_headers,
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            derive_run_id = r1.json()["id"]
            self.assertEqual(r1.json()["action"], "derive_cli")
            self.assertEqual(r1.json()["permission_mode"], "auto")
            self.assertIsNone(r1.json()["target_session_id"])
            cmd1 = wws.receive_json()
            self.assertEqual(cmd1["action"], "derive_cli")
            self.assertEqual(cmd1["session_id"], "")
            self.assertEqual(cmd1["source_session_id"], "agy-app-01")
            self.assertEqual(cmd1["raw_user_prompt"], "接着把接口测试补上")
            self.assertEqual(cmd1["model"], "gemini-4-neon")
            self.assertEqual(cmd1["effort"], "high")
            self.assertEqual(cmd1["permission_mode"], "auto")
            self.assertIn("Antigravity 桌面端", cmd1["prompt"])
            self.assertIn("接着把接口测试补上", cmd1["prompt"])

            # 非法前导 '-' 模型名与 Antigravity 不支持的 effort 应在服务端被拒绝 (400)
            r_bad_model = self.client.post(
                f"{API}/tasks/{app_tid}/remote/continue",
                json={"prompt": "test", "model": "--bad-flag"},
                headers=self.u1_headers,
            )
            self.assertEqual(r_bad_model.status_code, 400)
            r_bad_eff = self.client.post(
                f"{API}/tasks/{app_tid}/remote/continue",
                json={"prompt": "test", "effort": "ultra"},
                headers=self.u1_headers,
            )
            self.assertEqual(r_bad_eff.status_code, 400)

            # 模拟派生的新 CLI 会话落库并上报 task_synced
            self._report_u1(
                _make_task(
                    "agy-derived-99",
                    source="antigravity",
                    client_kind="antigravity-cli",
                    workspace_path=r"C:\Users\demo\IdeaProjects\ai-task-dashboard",
                )
            )
            derived_tid = self._find_task_id("agy-derived-99")
            wws.send_json({"type": "run_event", "run_id": derive_run_id, "seq": 1, "event": "completed", "session_id": "agy-derived-99", "text": "已派生完成"})
            self.assertEqual(wws.receive_json()["type"], "ack")
            wws.send_json({"type": "run_event", "run_id": derive_run_id, "seq": 2, "event": "task_synced", "session_id": "agy-derived-99"})
            self.assertEqual(wws.receive_json()["type"], "ack")
            derive_snap = self.client.get(f"{API}/remote/runs/{derive_run_id}", headers=self.u1_headers).json()
            self.assertEqual(derive_snap["task_id"], app_tid)
            self.assertEqual(derive_snap["result_task_id"], derived_tid)

            # 2) CLI 任务走原地 continue，直接带原 session_id
            r2 = self.client.post(
                f"{API}/tasks/{cli_tid}/remote/continue",
                json={"prompt": "跑一遍单测"},
                headers=self.u1_headers,
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertEqual(r2.json()["action"], "continue")
            cmd2 = wws.receive_json()
            self.assertEqual(cmd2["action"], "continue")
            self.assertEqual(cmd2["session_id"], "agy-cli-01")
            self.assertEqual(cmd2["slash_command"], "")
            wws.send_json({"type": "run_event", "run_id": r2.json()["id"], "seq": 1, "event": "completed", "session_id": "agy-cli-01", "text": "ok"})
            self.assertEqual(wws.receive_json()["type"], "ack")

            # 3) CLI 任务支持空 prompt 发送 /compact；桌面派生任务与非 antigravity 任务拒绝 /compact
            r_bad_app = self.client.post(
                f"{API}/tasks/{app_tid}/remote/continue",
                json={"prompt": "", "slash_command": "compact"},
                headers=self.u1_headers,
            )
            self.assertEqual(r_bad_app.status_code, 400)

            r3 = self.client.post(
                f"{API}/tasks/{cli_tid}/remote/continue",
                json={"prompt": "", "slash_command": "compact"},
                headers=self.u1_headers,
            )
            self.assertEqual(r3.status_code, 200, r3.text)
            cmd3 = wws.receive_json()
            self.assertEqual(cmd3["slash_command"], "compact")
            self.assertEqual(cmd3["prompt"], "/compact")
            wws.send_json({"type": "run_event", "run_id": r3.json()["id"], "seq": 1, "event": "completed", "session_id": "agy-cli-01", "text": ""})
            self.assertEqual(wws.receive_json()["type"], "ack")

            # 4) /goal 续聊与新建自动加 /goal 前缀并放行白名单
            r4 = self.client.post(
                f"{API}/tasks/{cli_tid}/remote/continue",
                json={"prompt": "修完所有单测并验证通过", "slash_command": "goal"},
                headers=self.u1_headers,
            )
            self.assertEqual(r4.status_code, 200, r4.text)
            cmd4 = wws.receive_json()
            self.assertEqual(cmd4["slash_command"], "goal")
            self.assertEqual(cmd4["prompt"], "/goal 修完所有单测并验证通过")

            r5 = self.client.post(
                f"{API}/remote/runs",
                json={
                    "device_name": "7900X",
                    "source": "antigravity",
                    "workspace_path": r"C:\Users\demo\IdeaProjects",
                    "prompt": "重构模块并跑通测试",
                    "slash_command": "goal",
                },
                headers=self.u1_headers,
            )
            self.assertEqual(r5.status_code, 200, r5.text)
            cmd5 = wws.receive_json()
            self.assertEqual(cmd5["slash_command"], "goal")
            self.assertEqual(cmd5["prompt"], "/goal 重构模块并跑通测试")

            # 非 antigravity 拒绝 slash_command
            r_bad_cdx = self.client.post(
                f"{API}/remote/runs",
                json={
                    "device_name": "7900X",
                    "source": "codex",
                    "workspace_path": r"C:\Users\demo\IdeaProjects",
                    "prompt": "hi",
                    "slash_command": "goal",
                },
                headers=self.u1_headers,
            )
            self.assertEqual(r_bad_cdx.status_code, 400)

    def test_05_abort_and_worker_crash_reconciliation(self):
        self._report_u1(_make_task("codex-abort-1", source="codex", client_kind="codex"))
        tid = self._find_task_id("codex-abort-1")

        with self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws:
            wws.send_json(self._hello_payload("7900X"))
            self.assertEqual(wws.receive_json()["type"], "hello_ack")

            run_id = self.client.post(
                f"{API}/tasks/{tid}/remote/continue",
                json={"prompt": "长任务测试"},
                headers=self.u1_headers,
            ).json()["id"]
            self.assertEqual(wws.receive_json()["type"], "run")

            # 发起中止，Worker 收到 abort 指令
            r_abort = self.client.post(f"{API}/remote/runs/{run_id}/abort", headers=self.u1_headers)
            self.assertEqual(r_abort.status_code, 200)
            self.assertEqual(wws.receive_json(), {"type": "abort", "run_id": run_id})

            wws.send_json({"type": "run_event", "run_id": run_id, "seq": 1, "event": "aborted", "error": "已手动停止"})
            self.assertEqual(wws.receive_json()["type"], "ack")
            self.assertEqual(self.client.get(f"{API}/remote/runs/{run_id}", headers=self.u1_headers).json()["status"], "aborted")

            # 再起一条任务后模拟 Worker 崩溃（未上报完成即断连）
            run_orphan = self.client.post(
                f"{API}/tasks/{tid}/remote/continue",
                json={"prompt": "重启恢复测试"},
                headers=self.u1_headers,
            ).json()["id"]
            self.assertEqual(wws.receive_json()["type"], "run")
            wws.send_json({"type": "run_event", "run_id": run_orphan, "seq": 1, "event": "started"})
            self.assertEqual(wws.receive_json()["type"], "ack")

        # Worker 重启后重新连上来（reconcile=True 且 active_runs=[]），服务端自动把孤儿任务收敛为 failed
        with self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws2:
            wws2.send_json(self._hello_payload("7900X", active_runs=[], reconcile=True))
            self.assertEqual(wws2.receive_json()["type"], "hello_ack")
            snap = self.client.get(f"{API}/remote/runs/{run_orphan}", headers=self.u1_headers).json()
            self.assertEqual(snap["status"], "failed")
            self.assertIn("重启", snap["error_message"])
            # 关联的任务也不再卡在 running
            detail = self.client.get(f"{API}/tasks/{tid}", headers=self.u1_headers).json()
            self.assertEqual(detail["status"], "completed")

    def test_06_synced_to_task_lifecycle_and_subscribe_db_fallback(self):
        """校验 synced_to_task 判定边界（等待同步/已同步/同步失败/未同步/纯 compact/冷库读取）与 WS subscribe 落库兜底"""
        self._report_u1(_make_task("agy-sync-cli", source="antigravity", client_kind="antigravity-cli"))
        cli_tid = self._find_task_id("agy-sync-cli")

        with self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws:
            wws.send_json(self._hello_payload("7900X"))
            self.assertEqual(wws.receive_json()["type"], "hello_ack")

            # 1) continue 完成但 syncing=True 阶段：尚未收到 task_synced，synced_to_task 必须为 False
            r1 = self.client.post(
                f"{API}/tasks/{cli_tid}/remote/continue",
                json={"prompt": "继续排查"},
                headers=self.u1_headers,
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            run1_id = r1.json()["id"]
            wws.receive_json()  # run_start
            wws.send_json({
                "type": "run_event", "run_id": run1_id, "seq": 1,
                "event": "completed", "session_id": "agy-sync-cli", "text": "最终结论", "syncing": True,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            snap_wait = self.client.get(f"{API}/remote/runs/{run1_id}", headers=self.u1_headers).json()
            self.assertEqual(snap_wait["status"], "completed")
            self.assertFalse(snap_wait["synced_to_task"])

            # 模拟 Worker 上报最新对话后发送 task_synced(synced=True) -> synced_to_task 变为 True
            self._report_u1(
                _make_task(
                    "agy-sync-cli",
                    source="antigravity",
                    client_kind="antigravity-cli",
                    rounds=3,
                    total_tokens=3200,
                    event_time=datetime.now(timezone.utc).isoformat(),
                    messages=[
                        {"role": "user", "content": "继续排查"},
                        {"role": "assistant", "content": "最终结论"},
                    ],
                )
            )
            wws.send_json({
                "type": "run_event", "run_id": run1_id, "seq": 2,
                "event": "task_synced", "session_id": "agy-sync-cli", "synced": True,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            snap_done = self.client.get(f"{API}/remote/runs/{run1_id}", headers=self.u1_headers).json()
            self.assertTrue(snap_done["synced_to_task"])

            # 2) 纯 /compact（output_text=""）完成后收到 task_synced -> synced_to_task 为 True
            r2 = self.client.post(
                f"{API}/tasks/{cli_tid}/remote/continue",
                json={"prompt": "", "slash_command": "compact"},
                headers=self.u1_headers,
            )
            self.assertEqual(r2.status_code, 200, r2.text)
            run2_id = r2.json()["id"]
            wws.receive_json()  # run_start
            wws.send_json({
                "type": "run_event", "run_id": run2_id, "seq": 1,
                "event": "completed", "session_id": "agy-sync-cli", "text": "", "syncing": True,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            wws.send_json({
                "type": "run_event", "run_id": run2_id, "seq": 2,
                "event": "task_synced", "session_id": "agy-sync-cli", "synced": True,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            snap_compact = self.client.get(f"{API}/remote/runs/{run2_id}", headers=self.u1_headers).json()
            self.assertTrue(snap_compact["synced_to_task"])

            # 3) continue 在未等待回写（syncing=False）且没有 Hook 同步时：不应误判已同步
            r3 = self.client.post(
                f"{API}/tasks/{cli_tid}/remote/continue",
                json={"prompt": "关闭同步测试"},
                headers=self.u1_headers,
            )
            self.assertEqual(r3.status_code, 200, r3.text)
            run3_id = r3.json()["id"]
            wws.receive_json()  # run_start
            wws.send_json({
                "type": "run_event", "run_id": run3_id, "seq": 1,
                "event": "completed", "session_id": "agy-sync-cli", "text": "未同步正文", "syncing": False,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            snap_unsynced = self.client.get(f"{API}/remote/runs/{run3_id}", headers=self.u1_headers).json()
            self.assertFalse(snap_unsynced["synced_to_task"])

            # 4) new 任务完成但只剩纯占位（未真正同步）-> synced_to_task 为 False；同步失败时也保持 False
            r4 = self.client.post(
                f"{API}/remote/runs",
                json={
                    "device_name": "7900X",
                    "source": "antigravity",
                    "workspace_path": r"C:\Users\demo\IdeaProjects",
                    "prompt": "新建会话同步测试",
                },
                headers=self.u1_headers,
            )
            self.assertEqual(r4.status_code, 200, r4.text)
            run4_id = r4.json()["id"]
            wws.receive_json()  # run_start
            wws.send_json({"type": "run_event", "run_id": run4_id, "seq": 1, "event": "session", "session_id": "agy-new-sync-1"})
            self.assertEqual(wws.receive_json()["type"], "ack")
            wws.send_json({
                "type": "run_event", "run_id": run4_id, "seq": 2,
                "event": "completed", "session_id": "agy-new-sync-1", "text": "新建输出", "syncing": True,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            wws.send_json({
                "type": "run_event", "run_id": run4_id, "seq": 3,
                "event": "task_synced", "session_id": "agy-new-sync-1", "synced": False,
            })
            self.assertEqual(wws.receive_json()["type"], "ack")
            snap_new_fail = self.client.get(f"{API}/remote/runs/{run4_id}", headers=self.u1_headers).json()
            self.assertFalse(snap_new_fail["synced_to_task"])
            self.assertIn("同步失败", snap_new_fail["error_message"])

        # 5) 模拟服务重启（清空内存态）后：list_runs 冷读历史记录与浏览器 WS subscribe 均能正确返回 synced_to_task
        remote_hub.reset()
        runs = self.client.get(f"{API}/remote/runs?task_id={cli_tid}&limit=10", headers=self.u1_headers).json()["runs"]
        by_id = {x["id"]: x for x in runs}
        self.assertTrue(by_id[run1_id]["synced_to_task"])
        self.assertTrue(by_id[run2_id]["synced_to_task"])
        self.assertFalse(by_id[run3_id]["synced_to_task"])

        with self.client.websocket_connect(f"{API}/remote/ws") as bws:
            bws.send_json({"type": "auth", "token": self.u1_token})
            hello = bws.receive_json()
            self.assertEqual(hello["type"], "hello")
            self.assertEqual(hello["active_runs"], [])
            bws.send_json({"type": "subscribe", "run_id": run1_id, "after_seq": 0})
            snap_msg = bws.receive_json()
            self.assertEqual(snap_msg["type"], "run_snapshot")
            self.assertEqual(snap_msg["run"]["id"], run1_id)
            self.assertTrue(snap_msg["run"]["synced_to_task"])

    def test_07_codex_continue_auto_fork_rebinds_task_and_releases_origin_lock(self):
        """Codex 原地续聊撞锁收到 forked 事件后，应释放原会话锁、复原原任务并动态转为 derive_cli 绑定新分叉会话"""
        from unittest import mock

        self._report_u1(
            _make_task(
                "codex-locked-01",
                raw_session_id="codex-locked-01",
                device_name="7900X",
                source="codex",
                client_kind="codex",
            )
        )
        orig_tid = self._find_task_id("codex-locked-01")

        with mock.patch("app.notifier.bark_enabled", return_value=True), \
             mock.patch("app.notifier.notify_task_completed_async") as mock_notify, \
             self.client.websocket_connect(f"{API}/worker/ws", headers=self.u1_headers) as wws:
            wws.send_json(self._hello_payload("7900X"))
            self.assertEqual(wws.receive_json()["type"], "hello_ack")

            with self.client.websocket_connect(f"{API}/remote/ws") as bws:
                bws.send_json({"type": "auth", "token": self.u1_token})
                self.assertEqual(bws.receive_json()["type"], "hello")

                r = self.client.post(
                    f"{API}/tasks/{orig_tid}/remote/continue",
                    json={"prompt": "继续查问题", "notify_on_complete": True},
                    headers=self.u1_headers,
                )
                self.assertEqual(r.status_code, 200, r.text)
                run_id = r.json()["id"]
                self.assertEqual(r.json()["action"], "continue")

                cmd = wws.receive_json()
                self.assertEqual(cmd["run_id"], run_id)

                # 原任务此时为 running 且开启了通知，且同会话并发锁生效
                orig_before = self.client.get(f"{API}/tasks/{orig_tid}", headers=self.u1_headers).json()
                self.assertEqual(orig_before["status"], "running")
                self.assertTrue(orig_before["notify_on_complete"])
                r_locked = self.client.post(
                    f"{API}/tasks/{orig_tid}/remote/continue",
                    json={"prompt": "并发检查"},
                    headers=self.u1_headers,
                )
                self.assertEqual(r_locked.status_code, 409)

                # Worker 上报 started -> forked -> session(新分叉ID) -> text_delta -> completed
                for seq, ev in [
                    (1, {"event": "started"}),
                    (2, {"event": "forked", "source_session_id": "codex-locked-01", "reason": "原会话被桌面端占用，已自动分叉"}),
                    (3, {"event": "session", "session_id": "codex-forked-02"}),
                    (4, {"event": "text_delta", "text": "已从分叉新会话继续回答"}),
                ]:
                    wws.send_json({"type": "run_event", "run_id": run_id, "seq": seq, **ev})
                    ack = wws.receive_json()
                    self.assertEqual((ack["type"], ack["seq"]), ("ack", seq))

                # 校验原任务 A 已复原为 completed 且清空通知，不再与分叉任务共享会话锁
                orig_after = self.client.get(f"{API}/tasks/{orig_tid}", headers=self.u1_headers).json()
                self.assertEqual(orig_after["status"], "completed")
                self.assertFalse(orig_after["notify_on_complete"])

                snap = self.client.get(f"{API}/remote/runs/{run_id}", headers=self.u1_headers).json()
                self.assertEqual(snap["action"], "derive_cli")
                self.assertIsNone(snap["target_session_id"])
                self.assertEqual(snap["result_session_id"], "codex-forked-02")
                self.assertIsNotNone(snap["result_task_id"])
                self.assertNotEqual(snap["result_task_id"], orig_tid)
                self.assertTrue(any(s.get("step_id") == "codex-auto-fork" for s in snap["steps"]))

                forked_tid = snap["result_task_id"]
                forked_task = self.client.get(f"{API}/tasks/{forked_tid}", headers=self.u1_headers).json()
                self.assertEqual(forked_task["source"], "codex")
                self.assertEqual(forked_task["status"], "running")
                self.assertTrue(forked_task["notify_on_complete"])

                # 校验浏览器收到了 forked（带更新后的 derive_cli 快照）与 session（带新 result_task_id）
                browser_msgs = {}
                while "session" not in browser_msgs:
                    m = bws.receive_json()
                    if m.get("type") == "run_event" and m.get("run_id") == run_id:
                        browser_msgs[m["event"]] = m
                self.assertEqual(browser_msgs["forked"]["run"]["action"], "derive_cli")
                self.assertIsNone(browser_msgs["forked"]["run"]["target_session_id"])
                self.assertEqual(browser_msgs["session"]["result_task_id"], forked_tid)

                # 完成并上报真实分叉会话，验证 synced_to_task 收敛到新会话且 Bark 通知指向新会话
                wws.send_json({
                    "type": "run_event", "run_id": run_id, "seq": 5,
                    "event": "completed", "session_id": "codex-forked-02",
                    "text": "已从分叉新会话继续回答", "syncing": True,
                })
                self.assertEqual(wws.receive_json()["type"], "ack")
                self._report_u1(
                    _make_task(
                        "codex-forked-02",
                        raw_session_id="codex-forked-02",
                        device_name="7900X",
                        source="codex",
                        client_kind="codex",
                        messages=[{"role": "user", "content": "继续查问题"}, {"role": "assistant", "content": "已从分叉新会话继续回答"}],
                    )
                )
                wws.send_json({
                    "type": "run_event", "run_id": run_id, "seq": 6,
                    "event": "task_synced", "session_id": "codex-forked-02", "synced": True,
                })
                self.assertEqual(wws.receive_json()["type"], "ack")
                final_snap = self.client.get(f"{API}/remote/runs/{run_id}", headers=self.u1_headers).json()
                self.assertTrue(final_snap["synced_to_task"])
                self.assertEqual(final_snap["result_task_id"], forked_tid)
                self.assertEqual(mock_notify.call_count, 1)
                self.assertEqual(mock_notify.call_args.args[0]["task_id"], forked_tid)


class WorkerUnitTest(unittest.TestCase):
    def test_01_workspace_whitelist_security(self):
        with tempfile.TemporaryDirectory() as td:
            allowed = os.path.join(td, "IdeaProjects")
            sub = os.path.join(allowed, "my-app")
            sibling_spoof = os.path.join(td, "IdeaProjects2")
            outside = os.path.join(td, "Secret")
            for p in (allowed, sub, sibling_spoof, outside):
                os.makedirs(p, exist_ok=True)

            ok, resolved = remote_worker.validate_workspace_path(sub, [allowed])
            self.assertTrue(ok)
            self.assertEqual(os.path.realpath(sub), resolved)

            ok2, _ = remote_worker.validate_workspace_path(sibling_spoof, [allowed])
            self.assertFalse(ok2)

            ok3, _ = remote_worker.validate_workspace_path(os.path.join(sub, "..", "..", "Secret"), [allowed])
            self.assertFalse(ok3)

            ok4, _ = remote_worker.validate_workspace_path(os.path.join(allowed, "not-exist"), [allowed])
            self.assertFalse(ok4)

    def test_02_clean_env_strips_ssh_vars(self):
        old = {k: os.environ.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")}
        try:
            os.environ["SSH_CONNECTION"] = "1.2.3.4 1111 5.6.7.8 22"
            os.environ["SSH_CLIENT"] = "1.2.3.4 1111 22"
            os.environ["SSH_TTY"] = "/dev/pts/0"
            cleaned = remote_worker.build_clean_env()
            self.assertNotIn("SSH_CONNECTION", cleaned)
            self.assertNotIn("SSH_CLIENT", cleaned)
            self.assertNotIn("SSH_TTY", cleaned)
            self.assertEqual(cleaned.get("AGY_CLI_DISABLE_AUTO_UPDATE"), "1")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_03_build_cli_invocation_and_bypass_guard(self):
        # bypass 未授权时拒绝
        with self.assertRaises(PermissionError):
            remote_worker.build_cli_invocation(
                source="antigravity", bin_path="agy", action="continue",
                session_id="abc", workspace_path="/ws", prompt="hi",
                permission_mode="bypass", allow_bypass=False,
            )

        # agy continue（默认禁斜杠，支持 extra_dirs -> --add-dir）
        argv, stdin_txt, temps = remote_worker.build_cli_invocation(
            source="antigravity", bin_path="agy", action="continue",
            session_id="conv-123", workspace_path="/ws", prompt="继续测试",
            model="gemini-4-neon", effort="high", permission_mode="accept_edits",
            extra_dirs=["/extra/brain/abc"],
        )
        self.assertIn("--conversation", argv)
        self.assertIn("conv-123", argv)
        self.assertIn("--add-dir", argv)
        self.assertIn("/extra/brain/abc", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--mode", argv)
        self.assertEqual(json.loads(stdin_txt)["message"]["content"], "继续测试")
        self.assertEqual(temps, [])

        # agy /compact 与 /goal 白名单放行斜杠
        argv_cp, stdin_cp, _ = remote_worker.build_cli_invocation(
            source="antigravity", bin_path="agy", action="continue",
            session_id="conv-123", workspace_path="/ws", prompt="",
            slash_command="compact",
        )
        self.assertNotIn("--disable-slash-commands", argv_cp)
        self.assertEqual(json.loads(stdin_cp)["message"]["content"], "/compact")

        argv_g, stdin_goal, _ = remote_worker.build_cli_invocation(
            source="antigravity", bin_path="agy", action="new",
            session_id="", workspace_path="/ws", prompt="跑完所有测试",
            slash_command="goal",
        )
        self.assertNotIn("--disable-slash-commands", argv_g)
        self.assertEqual(json.loads(stdin_goal)["message"]["content"], "/goal 跑完所有测试")

        # 非白名单 slash_command 依然保持禁斜杠
        argv_other, _, _ = remote_worker.build_cli_invocation(
            source="antigravity", bin_path="agy", action="new",
            session_id="", workspace_path="/ws", prompt="/unknown",
            slash_command="unknown",
        )
        self.assertIn("--disable-slash-commands", argv_other)

        # codex continue & new（含 -c model_reasoning_effort 透传与非法值校验）
        argv_c, stdin_c, _ = remote_worker.build_cli_invocation(
            source="codex", bin_path="codex", action="continue",
            session_id="01a28e00", workspace_path="/ws", prompt="补测",
            model="gpt-6.3-astra", effort="xhigh",
        )
        self.assertEqual(argv_c[:4], ["codex", "exec", "resume", "01a28e00"])
        self.assertIn("--json", argv_c)
        self.assertIn("--all", argv_c)
        self.assertIn("-m", argv_c)
        self.assertIn("gpt-6.3-astra", argv_c)
        self.assertIn("-c", argv_c)
        self.assertIn("model_reasoning_effort=xhigh", argv_c)
        self.assertEqual(argv_c[-1], "-")
        self.assertEqual(stdin_c, "补测")

        argv_n, _, _ = remote_worker.build_cli_invocation(
            source="codex", bin_path="codex", action="new",
            session_id="", workspace_path="/ws", prompt="新任务", permission_mode="plan",
            model="gpt-6.3-astra", effort="xhigh",
        )
        self.assertEqual(argv_n[:2], ["codex", "exec"])
        self.assertIn("-s", argv_n)
        self.assertIn("read-only", argv_n)
        self.assertIn("-m", argv_n)
        self.assertIn("gpt-6.3-astra", argv_n)
        self.assertIn("-c", argv_n)
        self.assertIn("model_reasoning_effort=xhigh", argv_n)

        with self.assertRaises(ValueError):
            remote_worker.build_cli_invocation(
                source="codex", bin_path="codex", action="new",
                session_id="", workspace_path="/ws", prompt="bad",
                effort="xhigh;rm",
            )
        with self.assertRaises(ValueError):
            remote_worker.build_cli_invocation(
                source="antigravity", bin_path="agy", action="new",
                session_id="", workspace_path="/ws", prompt="bad",
                model="--inject",
            )
        with self.assertRaises(ValueError):
            remote_worker.build_cli_invocation(
                source="antigravity", bin_path="agy", action="new",
                session_id="", workspace_path="/ws", prompt="bad",
                effort="ultra",
            )
        # /goals 不应被当作 /goal 前缀而漏补 "/goal "
        _, stdin_goals, _ = remote_worker.build_cli_invocation(
            source="antigravity", bin_path="agy", action="new",
            session_id="", workspace_path="/ws", prompt="/goals 整理清单",
            slash_command="goal",
        )
        self.assertEqual(json.loads(stdin_goals)["message"]["content"], "/goal /goals 整理清单")

        # grok temp prompt file cleanup
        argv_g, stdin_g, temps_g = remote_worker.build_cli_invocation(
            source="grok", bin_path="grok", action="continue",
            session_id="g1", workspace_path="/ws", prompt="grok 指令",
        )
        self.assertIsNone(stdin_g)
        self.assertEqual(len(temps_g), 1)
        self.assertTrue(os.path.isfile(temps_g[0]))
        os.unlink(temps_g[0])

    def test_04_stream_parsers_for_agy_and_codex(self):
        p_agy = remote_worker.StreamParser("antigravity")
        evs = p_agy.feed_line(json.dumps({"event": "init", "conversation_id": "cid-1"}))
        self.assertEqual(evs, [{"event": "session", "session_id": "cid-1"}])
        # 非正文 thinking 步骤不得混入 text_delta
        self.assertEqual(
            p_agy.feed_line(json.dumps({"event": "step_update", "step_update": {"step_index": 0, "step_type": "thinking", "text_delta": "内部思考"}})),
            [],
        )
        # 跨 step_index 的 agent_response 自动补段落空行
        evs1 = p_agy.feed_line(json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response", "text_delta": "第一段"}}))
        self.assertEqual(evs1, [{"event": "text_delta", "text": "第一段"}])
        evs2 = p_agy.feed_line(json.dumps({"event": "step_update", "step_update": {"step_index": 3, "step_type": "agent_response", "text_delta": "第二段"}}))
        self.assertEqual(evs2, [{"event": "text_delta", "text": "\n\n第二段"}])
        # 对齐知微真实 tool step_update（tool_info.parameters 与 state=ACTIVE/DONE）
        tool_ev1 = p_agy.feed_line(json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "git status"}},
            },
        }))
        self.assertEqual(tool_ev1[0]["step_id"], "agy-2")
        self.assertEqual(tool_ev1[0]["detail"], "git status")
        self.assertEqual(tool_ev1[0]["step_status"], "running")
        tool_ev2 = p_agy.feed_line(json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 2, "step_type": "tool", "state": "DONE", "tool_name": "run_command"},
        }))
        self.assertEqual((tool_ev2[0]["step_id"], tool_ev2[0]["step_status"]), ("agy-2", "done"))
        cp_ev = p_agy.feed_line(json.dumps({
            "event": "step_update",
            "step_update": {"step_index": 5, "step_type": "checkpoint", "state": "DONE"},
        }))
        self.assertEqual(cp_ev[0]["kind"], "checkpoint")
        self.assertEqual(cp_ev[0]["step_status"], "done")
        p_agy.feed_line(json.dumps({"event": "result", "result": {"conversation_id": "cid-1", "status": "SUCCESS", "response": "你好世界"}}))
        self.assertTrue(p_agy.saw_result)
        self.assertEqual(p_agy.final_text, "你好世界")
        self.assertEqual(p_agy.error_text, "")

        p_cdx = remote_worker.StreamParser("codex")
        self.assertEqual(
            p_cdx.feed_line(json.dumps({"type": "thread.started", "thread_id": "th-9"})),
            [{"event": "session", "session_id": "th-9"}],
        )
        # 累计更新自动做增量差，不重复发前文
        self.assertEqual(
            p_cdx.feed_line(json.dumps({"type": "item.updated", "item": {"id": "m1", "type": "agent_message", "text": "第一段"}})),
            [{"event": "text_delta", "text": "第一段"}],
        )
        self.assertEqual(
            p_cdx.feed_line(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "第一段第二段"}})),
            [{"event": "text_delta", "text": "第二段"}],
        )
        cmd_ev = p_cdx.feed_line(json.dumps({"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "git status"}}))
        self.assertEqual(cmd_ev[0]["event"], "tool_step")
        self.assertEqual(cmd_ev[0]["detail"], "git status")

    def test_05_report_client_uri_and_agy_meta(self):
        self.assertEqual(
            report_client._parse_file_uri_to_path("file:///c%3A/Users/demo/IdeaProjects/ai-task-dashboard"),
            "C:/Users/demo/IdeaProjects/ai-task-dashboard",
        )
        self.assertEqual(
            report_client._parse_file_uri_to_path("file:///Users/alice/IdeaProjects/demo"),
            "/Users/alice/IdeaProjects/demo",
        )
        self.assertEqual(report_client._infer_agy_client_kind(r"C:\Users\demo\.gemini\antigravity-cli\brain"), "antigravity-cli")
        self.assertEqual(report_client._infer_agy_client_kind(r"C:\Users\demo\.gemini\antigravity\brain"), "antigravity-app")

        with tempfile.TemporaryDirectory() as td:
            dbp = os.path.join(td, "conversation_summaries.db")
            con = sqlite3.connect(dbp)
            con.execute(
                "CREATE TABLE conversation_summaries (conversation_id text, title text, workspace_uris text, app_data_dir text)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                ("cid-99", "标题", '["file:///c%3A/Users/demo/IdeaProjects/demo"]', "antigravity-cli"),
            )
            con.commit()
            con.close()
            meta = report_client._load_agy_meta_from(dbp)
            self.assertEqual(meta["cid-99"]["workspace_path"], "C:/Users/demo/IdeaProjects/demo")
            self.assertEqual(meta["cid-99"]["app_data_dir"], "antigravity-cli")

    def test_06_stdlib_websocket_rfc6455_roundtrip(self):
        """实测纯标准库 WebSocket 客户端握手、长消息（>126 与 >65536 字节）、Ping/Pong 与关闭"""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        received_by_server = []

        def _read_exact(conn, n):
            buf = bytearray()
            while len(buf) < n:
                ch = conn.recv(n - len(buf))
                if not ch:
                    raise EOFError()
                buf.extend(ch)
            return bytes(buf)

        def _send_srv_frame(conn, opcode, payload):
            length = len(payload)
            hdr = bytearray([0x80 | opcode])
            if length < 126:
                hdr.append(length)
            elif length < 65536:
                hdr.append(126)
                hdr.extend(struct.pack("!H", length))
            else:
                hdr.append(127)
                hdr.extend(struct.pack("!Q", length))
            conn.sendall(bytes(hdr) + payload)

        def _server_worker():
            conn, _ = srv.accept()
            try:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                key = ""
                for ln in req.decode("ascii").split("\r\n"):
                    if ln.lower().startswith("sec-websocket-key:"):
                        key = ln.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((key + remote_worker.WS_GUID).encode()).digest()).decode()
                conn.sendall(
                    f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
                )
                # 先发一个服务端 Ping，测试客户端自动回 Pong
                _send_srv_frame(conn, 0x9, b"ping1")
                for _ in range(3):
                    h = _read_exact(conn, 2)
                    op = h[0] & 0x0F
                    ln = h[1] & 0x7F
                    if ln == 126:
                        ln = struct.unpack("!H", _read_exact(conn, 2))[0]
                    elif ln == 127:
                        ln = struct.unpack("!Q", _read_exact(conn, 8))[0]
                    mask = _read_exact(conn, 4)
                    raw = bytes(b ^ mask[i & 3] for i, b in enumerate(_read_exact(conn, ln)))
                    if op == 0xA:
                        continue  # Pong
                    obj = json.loads(raw.decode("utf-8"))
                    received_by_server.append(obj)
                    _send_srv_frame(conn, 0x1, json.dumps({"echo_len": len(obj["data"])}).encode("utf-8"))
            finally:
                conn.close()
                srv.close()

        th = threading.Thread(target=_server_worker, daemon=True)
        th.start()

        ws = remote_worker.StdlibWebSocket(f"ws://127.0.0.1:{port}/test", headers={"Authorization": "Bearer tok"})
        ws.connect()
        try:
            ws.send_json({"data": "hello"})
            self.assertEqual(ws.recv_json(), {"echo_len": 5})
            # >65536 字节 64-bit 长度帧
            big = "x" * 70000
            ws.send_json({"data": big})
            self.assertEqual(ws.recv_json(), {"echo_len": 70000})
        finally:
            ws.close()
        th.join(timeout=5)
        self.assertEqual(len(received_by_server), 2)

    def test_07_worker_job_offline_buffer_and_macos_plist(self):
        job = remote_worker.WorkerJob("run-1", {"source": "codex"})
        m1 = job.next_event({"event": "started"})
        m2 = job.next_event({"event": "text_delta", "text": "abc"})
        m3 = job.next_event({"event": "completed", "text": "abc"})
        self.assertEqual([m["seq"] for m in job.pending_events()], [1, 2, 3])
        job.ack(2)
        self.assertEqual([m["seq"] for m in job.pending_events()], [3])
        self.assertEqual(m1["run_id"], "run-1")
        self.assertEqual(m2["text"], "abc")
        self.assertEqual(m3["event"], "completed")

        plist_bytes = remote_worker.render_macos_plist("/usr/bin/python3", "/opt/remote_worker.py", "https://example.com")
        parsed = plistlib.loads(plist_bytes)
        self.assertEqual(parsed["LimitLoadToSessionType"], "Aqua")
        self.assertTrue(parsed["RunAtLoad"])
        self.assertTrue(parsed["KeepAlive"])
        self.assertEqual(parsed["StandardOutPath"], str(remote_worker.WORKER_LAUNCHD_LOG_FILE))
        self.assertEqual(parsed["StandardErrorPath"], str(remote_worker.WORKER_LAUNCHD_LOG_FILE))
        self.assertNotEqual(parsed["StandardOutPath"], str(remote_worker.WORKER_LOG_FILE))

        self.assertEqual(
            remote_worker.redact_url_secret("wss://1.2.3.4/sec_abc123/api/v1/worker/ws"),
            "wss://1.2.3.4/<redacted>/api/v1/worker/ws",
        )
        self.assertEqual(
            remote_worker.redact_url_secret("wss://example.com/api/v1/worker/ws"),
            "wss://example.com/api/v1/worker/ws",
        )
        self.assertEqual(
            remote_worker.redact_url_secret("https://user:pass@example.com/sec_xyz?token=123"),
            "https://***@example.com/<redacted>?<redacted>",
        )
        with tempfile.TemporaryDirectory() as td:
            lf = Path(td) / "worker.log"
            remote_worker.log_worker("hello-secret-test", log_file=lf)
            self.assertIn("hello-secret-test", lf.read_text(encoding="utf-8"))
            if os.name != "nt":
                self.assertEqual(lf.stat().st_mode & 0o777, 0o600)

    def test_08_live_uvicorn_real_worker_e2e(self):
        """端到端实测：真实 uvicorn + FastAPI + 纯标准库 StdlibWebSocket Worker + 真实子进程流式输出"""
        import urllib.request
        import uvicorn
        from app.database import engine

        self.addCleanup(engine.dispose)
        # 找一个空闲本地端口
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None
        srv_thread = threading.Thread(target=server.run, daemon=True)
        srv_thread.start()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base_url = f"http://127.0.0.1:{port}/{os.environ['SECRET_PATH']}" if os.environ.get("SECRET_PATH") else f"http://127.0.0.1:{port}"
        api_url = f"{base_url}/api/v1"

        # 等待 uvicorn 启动就绪
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with opener.open(f"{api_url}/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        # 登录获取令牌
        login_req = urllib.request.Request(
            f"{api_url}/auth/register",
            data=json.dumps({"username": "e2e_worker_u", "password": "secret123", "kind": "client", "name": "E2E-PC"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(login_req, timeout=5) as resp:
                token = json.loads(resp.read().decode())["token"]
        except Exception:
            login_req2 = urllib.request.Request(
                f"{api_url}/auth/login",
                data=json.dumps({"username": "e2e_worker_u", "password": "secret123", "kind": "client", "name": "E2E-PC"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(login_req2, timeout=5) as resp:
                token = json.loads(resp.read().decode())["token"]

        synced = []
        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, "proj")
            os.makedirs(ws_dir, exist_ok=True)
            # 写一个模拟 codex CLI 的可执行包装脚本
            mock_py = os.path.join(td, "mock_codex.py")
            Path(mock_py).write_text(
                "import json, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('codex-cli 0.179.0-mock', flush=True)\n"
                "    raise SystemExit(0)\n"
                "prompt = sys.stdin.read().strip()\n"
                "print(json.dumps({'type':'thread.started','thread_id':'e2e-th-1'}), flush=True)\n"
                "print(json.dumps({'type':'item.started','item':{'id':'c1','type':'command_execution','command':'echo ok'}}), flush=True)\n"
                "print(json.dumps({'type':'item.completed','item':{'id':'m1','type':'agent_message','text':'收到指令：'+prompt}}), flush=True)\n"
                "print(json.dumps({'type':'turn.completed'}), flush=True)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                mock_bin = os.path.join(td, "mock_codex.cmd")
                Path(mock_bin).write_text(f'@"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")
            else:
                mock_bin = os.path.join(td, "mock_codex.sh")
                Path(mock_bin).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{mock_py}" "$@"\n', encoding="utf-8")
                os.chmod(mock_bin, 0o755)

            cfg = remote_worker.default_worker_config()
            cfg["allowed_workspace_roots"] = [td]
            cfg["heartbeat_sec"] = 10
            cfg["sync_delay_sec"] = 0
            cfg["tools"] = {
                "antigravity": {"enabled": False, "bin": ""},
                "codex": {"enabled": True, "bin": mock_bin},
                "claude": {"enabled": False, "bin": ""},
                "grok": {"enabled": False, "bin": ""},
            }

            worker = remote_worker.RemoteWorker(
                server_url=base_url,
                token=token,
                cfg=cfg,
                device_name="E2E-PC",
                sync_fn=lambda src, sid, dev: (synced.append((src, sid, dev)) or True),
            )
            w_thread = threading.Thread(target=worker.run_forever, daemon=True)
            w_thread.start()

            try:
                # 等待 Worker 通过真实 WebSocket 注册上线
                online = []
                t_end = time.time() + 8
                while time.time() < t_end:
                    req = urllib.request.Request(f"{api_url}/remote/devices", headers={"Authorization": f"Bearer {token}"})
                    with opener.open(req, timeout=3) as resp:
                        online = json.loads(resp.read().decode())["devices"]
                    if any(d["device_name"] == "E2E-PC" for d in online):
                        break
                    time.sleep(0.15)
                self.assertTrue(any(d["device_name"] == "E2E-PC" for d in online), f"Worker 未上线: {online}")

                # 发起真实远程新任务
                run_req = urllib.request.Request(
                    f"{api_url}/remote/runs",
                    data=json.dumps({
                        "device_name": "E2E-PC",
                        "source": "codex",
                        "workspace_path": ws_dir,
                        "prompt": "跑一遍端到端检查",
                    }).encode("utf-8"),
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(run_req, timeout=5) as resp:
                    run_id = json.loads(resp.read().decode())["id"]

                # 轮询至任务完成并检查输出、步骤与同步回调
                snap = None
                t_end = time.time() + 10
                while time.time() < t_end:
                    q_req = urllib.request.Request(f"{api_url}/remote/runs/{run_id}", headers={"Authorization": f"Bearer {token}"})
                    with opener.open(q_req, timeout=3) as resp:
                        snap = json.loads(resp.read().decode())
                    if snap["status"] in ("completed", "failed", "aborted"):
                        break
                    time.sleep(0.15)

                self.assertIsNotNone(snap)
                self.assertEqual(snap["status"], "completed", snap)
                self.assertEqual(snap["result_session_id"], "e2e-th-1")
                self.assertEqual(snap["output_text"], "收到指令：跑一遍端到端检查")
                self.assertEqual(len(snap["steps"]), 1)
                self.assertEqual(snap["steps"][0]["detail"], "echo ok")
                # 等一小会确保 task_synced 回调跑完
                t_end = time.time() + 3
                while not synced and time.time() < t_end:
                    time.sleep(0.1)
                self.assertEqual(synced, [("codex", "e2e-th-1", "E2E-PC")])
            finally:
                worker.stop()
                w_thread.join(timeout=5)
                server.should_exit = True
                srv_thread.join(timeout=5)

    def test_09_turn_timeout_kills_hanging_process(self):
        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, "proj")
            os.makedirs(ws_dir, exist_ok=True)
            hang_py = os.path.join(td, "hang_cli.py")
            Path(hang_py).write_text(
                "import sys, time\n"
                "if '--version' in sys.argv:\n"
                "    print('mock 1.0'); raise SystemExit(0)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                hang_bin = os.path.join(td, "hang_cli.cmd")
                Path(hang_bin).write_text(f'@"{sys.executable}" "{hang_py}" %*\r\n', encoding="utf-8")
            else:
                hang_bin = os.path.join(td, "hang_cli.sh")
                Path(hang_bin).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{hang_py}" "$@"\n', encoding="utf-8")
                os.chmod(hang_bin, 0o755)

            cfg = remote_worker.default_worker_config()
            cfg["allowed_workspace_roots"] = [td]
            cfg["turn_timeout_sec"] = 1
            cfg["tools"] = {
                "antigravity": {"enabled": False, "bin": ""},
                "codex": {"enabled": True, "bin": hang_bin},
                "claude": {"enabled": False, "bin": ""},
                "grok": {"enabled": False, "bin": ""},
            }
            worker = remote_worker.RemoteWorker("http://127.0.0.1:1", "tok", cfg, device_name="T-PC")
            job = remote_worker.WorkerJob("run-timeout-1", {
                "source": "codex",
                "action": "new",
                "workspace_path": ws_dir,
                "prompt": "hang",
            })
            worker._execute_job(job)
            events = job.pending_events()
            self.assertTrue(job.finished)
            self.assertEqual(events[-1]["event"], "failed")
            self.assertIn("超时", events[-1]["error"])

    def test_10_bare_compact_aborts_when_treated_as_plain_text(self):
        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, "proj")
            os.makedirs(ws_dir, exist_ok=True)
            mock_py = os.path.join(td, "mock_agy_plain.py")
            Path(mock_py).write_text(
                "import json, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('1.6.1'); raise SystemExit(0)\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'event':'init','conversation_id':'cid-cp'}), flush=True)\n"
                "print(json.dumps({'event':'step_update','step_update':{'step_index':1,'step_type':'agent_response','text_delta':'未拦截'}}), flush=True)\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'cid-cp','status':'SUCCESS','response':'未拦截'}}), flush=True)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                mock_bin = os.path.join(td, "mock_agy_plain.cmd")
                Path(mock_bin).write_text(f'@"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")
            else:
                mock_bin = os.path.join(td, "mock_agy_plain.sh")
                Path(mock_bin).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{mock_py}" "$@"\n', encoding="utf-8")
                os.chmod(mock_bin, 0o755)

            cfg = remote_worker.default_worker_config()
            cfg["allowed_workspace_roots"] = [td]
            cfg["tools"] = {
                "antigravity": {"enabled": True, "bin": mock_bin},
                "codex": {"enabled": False, "bin": ""},
                "claude": {"enabled": False, "bin": ""},
                "grok": {"enabled": False, "bin": ""},
            }
            worker = remote_worker.RemoteWorker("http://127.0.0.1:1", "tok", cfg, device_name="T-PC")
            job = remote_worker.WorkerJob("run-cp-miss", {
                "source": "antigravity",
                "action": "continue",
                "session_id": "cid-cp",
                "workspace_path": ws_dir,
                "slash_command": "compact",
                "prompt": "/compact",
            })
            worker._execute_job(job)
            events = job.pending_events()
            self.assertEqual(events[-1]["event"], "failed")
            self.assertIn("checkpoint", events[-1]["error"])

    def test_11_desktop_handoff_prefers_local_transcript_and_falls_back(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, "proj")
            os.makedirs(ws_dir, exist_ok=True)
            desk_root = os.path.join(td, "desktop_agy")
            good_sid = "2906e159-0fe2-4be6-8086-b33d7ce4e863"
            good_brain = os.path.join(desk_root, "brain", good_sid)
            good_logs = os.path.join(good_brain, ".system_generated", "logs")
            os.makedirs(good_logs, exist_ok=True)
            good_tr = os.path.join(good_logs, "transcript.jsonl")
            Path(good_tr).write_text('{"step_index":0,"content":"hello"}\n', encoding="utf-8")

            # 空文件会话目录应被视为无效
            empty_sid = "empty-sid-01"
            empty_logs = os.path.join(desk_root, "brain", empty_sid, ".system_generated", "logs")
            os.makedirs(empty_logs, exist_ok=True)
            Path(os.path.join(empty_logs, "transcript.jsonl")).write_text("", encoding="utf-8")

            # 合法命中与边界防御
            resolved = remote_worker.resolve_local_desktop_handoff(good_sid, desktop_root=desk_root)
            self.assertIsNotNone(resolved)
            self.assertEqual(os.path.realpath(resolved[0]), os.path.realpath(good_brain))
            self.assertEqual(os.path.realpath(resolved[1]), os.path.realpath(good_tr))
            self.assertIsNone(remote_worker.resolve_local_desktop_handoff(empty_sid, desktop_root=desk_root))
            self.assertIsNone(remote_worker.resolve_local_desktop_handoff("missing-sid", desktop_root=desk_root))
            self.assertIsNone(remote_worker.resolve_local_desktop_handoff("../escape", desktop_root=desk_root))
            self.assertIsNone(remote_worker.resolve_local_desktop_handoff("a/b", desktop_root=desk_root))
            self.assertIsNone(remote_worker.resolve_local_desktop_handoff(r"a\b", desktop_root=desk_root))
            self.assertIsNone(remote_worker.resolve_local_desktop_handoff("..", desktop_root=desk_root))

            # 模拟 agy CLI，把收到的 argv 与 stdin 回显到 result.response
            mock_py = os.path.join(td, "mock_agy_echo.py")
            Path(mock_py).write_text(
                "import json, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('1.6.1'); raise SystemExit(0)\n"
                "msg = json.loads(sys.stdin.readline())\n"
                "payload = json.dumps({'argv': sys.argv[1:], 'content': msg['message']['content']}, ensure_ascii=False)\n"
                "print(json.dumps({'event':'init','conversation_id':'cid-new'}), flush=True)\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'cid-new','status':'SUCCESS','response':payload}}), flush=True)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                mock_bin = os.path.join(td, "mock_agy_echo.cmd")
                Path(mock_bin).write_text(f'@"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")
            else:
                mock_bin = os.path.join(td, "mock_agy_echo.sh")
                Path(mock_bin).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{mock_py}" "$@"\n', encoding="utf-8")
                os.chmod(mock_bin, 0o755)

            cfg = remote_worker.default_worker_config()
            cfg["allowed_workspace_roots"] = [td]
            cfg["sync_after_run"] = False
            cfg["tools"] = {
                "antigravity": {"enabled": True, "bin": mock_bin},
                "codex": {"enabled": False, "bin": ""},
                "claude": {"enabled": False, "bin": ""},
                "grok": {"enabled": False, "bin": ""},
            }
            worker = remote_worker.RemoteWorker("http://127.0.0.1:1", "tok", cfg, device_name="T-PC")

            orig_resolve = remote_worker.resolve_local_desktop_handoff
            with mock.patch.object(
                remote_worker,
                "resolve_local_desktop_handoff",
                side_effect=lambda sid: orig_resolve(sid, desktop_root=desk_root),
            ):
                # 1) 本机存在 transcript.jsonl：优先走本地指针 + --add-dir，且兼容 /goal 前缀
                job_local = remote_worker.WorkerJob("run-local-ptr", {
                    "source": "antigravity",
                    "action": "derive_cli",
                    "session_id": "",
                    "source_session_id": good_sid,
                    "source_task_title": "远程会话优化",
                    "raw_user_prompt": "把单测补齐",
                    "slash_command": "goal",
                    "workspace_path": ws_dir,
                    "prompt": "/goal FALLBACK_SUMMARY_DO_NOT_USE",
                })
                worker._execute_job(job_local)
                done1 = job_local.pending_events()[-1]
                self.assertEqual(done1["event"], "completed", done1)
                echoed1 = json.loads(done1["text"])
                self.assertIn("--add-dir", echoed1["argv"])
                self.assertIn(os.path.realpath(good_brain), [os.path.realpath(x) for x in echoed1["argv"] if os.path.exists(x)])
                self.assertNotIn("--conversation", echoed1["argv"])
                self.assertTrue(echoed1["content"].startswith("/goal "))
                self.assertIn(good_sid, echoed1["content"])
                self.assertIn("transcript.jsonl", echoed1["content"])
                self.assertIn("把单测补齐", echoed1["content"])
                self.assertNotIn("FALLBACK_SUMMARY_DO_NOT_USE", echoed1["content"])

                # 2) 本机不存在 transcript.jsonl（如跨设备）：自动回退到服务端摘要 prompt 且不加 --add-dir
                job_fb = remote_worker.WorkerJob("run-fallback", {
                    "source": "antigravity",
                    "action": "derive_cli",
                    "session_id": "",
                    "source_session_id": "other-machine-sid",
                    "source_task_title": "跨设备任务",
                    "raw_user_prompt": "继续查问题",
                    "workspace_path": ws_dir,
                    "prompt": "FALLBACK_SUMMARY_CONTENT\n继续查问题",
                })
                worker._execute_job(job_fb)
                done2 = job_fb.pending_events()[-1]
                self.assertEqual(done2["event"], "completed", done2)
                echoed2 = json.loads(done2["text"])
                self.assertNotIn("--add-dir", echoed2["argv"])
                self.assertEqual(echoed2["content"], "FALLBACK_SUMMARY_CONTENT\n继续查问题")

    def test_11_log_worker_thread_safe_utf8_truncation_and_syncing_event(self):
        """校验多线程写日志截断保持 UTF-8 完整，以及开启 sync_after_run 时 completed 携带 syncing=True 与 task_synced"""
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "worker.log"
            orig_max = remote_worker.MAX_LOG_BYTES
            try:
                remote_worker.MAX_LOG_BYTES = 512
                errs = []

                def _writer(tid: int):
                    try:
                        for i in range(25):
                            remote_worker.log_worker(f"线程{tid}-中文日志内容-{i}-测试截断边界", log_file=log_path)
                    except Exception as exc:
                        errs.append(exc)

                threads = [threading.Thread(target=_writer, args=(t,)) for t in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join()
                self.assertEqual(errs, [])
                # 严格 UTF-8 解码不应抛 UnicodeDecodeError
                decoded = log_path.read_bytes().decode("utf-8")
                self.assertTrue(decoded.strip())
            finally:
                remote_worker.MAX_LOG_BYTES = orig_max

            ws_dir = os.path.join(tmp, "proj")
            os.makedirs(ws_dir, exist_ok=True)
            fake_cli = os.path.join(tmp, "fake_agy_sync.py")
            Path(fake_cli).write_text(
                "import json, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('1.6.1'); raise SystemExit(0)\n"
                "sys.stdin.readline()\n"
                "print(json.dumps({'event': 'init', 'conversation_id': 'sync-sid-01'}), flush=True)\n"
                "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sync-sid-01', 'status': 'SUCCESS', 'response': 'done'}}), flush=True)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                mock_bin = os.path.join(tmp, "fake_agy_sync.cmd")
                Path(mock_bin).write_text(f'@"{sys.executable}" "{fake_cli}" %*\r\n', encoding="utf-8")
            else:
                mock_bin = os.path.join(tmp, "fake_agy_sync.sh")
                Path(mock_bin).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n', encoding="utf-8")
                os.chmod(mock_bin, 0o755)
            cfg = remote_worker.default_worker_config()
            cfg["allowed_workspace_roots"] = [tmp]
            cfg["sync_after_run"] = True
            cfg["tools"] = {
                "antigravity": {"enabled": True, "bin": mock_bin},
                "codex": {"enabled": False, "bin": ""},
                "claude": {"enabled": False, "bin": ""},
                "grok": {"enabled": False, "bin": ""},
            }
            synced_calls = []
            worker = remote_worker.RemoteWorker(
                "http://127.0.0.1:1",
                "tok",
                cfg,
                device_name="T-PC",
                sync_fn=lambda src, sid, dev: (synced_calls.append((src, sid, dev)) or True),
            )
            job = remote_worker.WorkerJob("run-sync-flag", {
                "source": "antigravity",
                "action": "new",
                "session_id": "",
                "workspace_path": ws_dir,
                "prompt": "hello",
            })
            worker._execute_job(job)
            events = job.pending_events()
            comp = next(ev for ev in events if ev["event"] == "completed")
            synced = next(ev for ev in events if ev["event"] == "task_synced")
            self.assertTrue(comp.get("syncing"))
            self.assertTrue(synced.get("synced"))
            self.assertEqual(synced_calls, [("antigravity", "sync-sid-01", "T-PC")])

    def test_12_codex_writer_lock_conflict_auto_forks_and_syncs_new_session(self):
        """校验 Codex exec fork 参数构造、撞写锁自动降级 fork 并同步新会话，以及已有输出后不误重试"""
        argv_f, stdin_f, _ = remote_worker.build_cli_invocation(
            source="codex", bin_path="codex", action="fork",
            session_id="01a29b38", workspace_path="/ws", prompt="接着分析",
            model="gpt-6.3-astra", effort="xhigh",
        )
        self.assertEqual(argv_f[:4], ["codex", "exec", "fork", "01a29b38"])
        self.assertIn("--json", argv_f)
        self.assertIn("--skip-git-repo-check", argv_f)
        self.assertNotIn("--all", argv_f)
        self.assertIn("-m", argv_f)
        self.assertIn("gpt-6.3-astra", argv_f)
        self.assertIn("-c", argv_f)
        self.assertIn("model_reasoning_effort=xhigh", argv_f)
        self.assertEqual(argv_f[-1], "-")
        self.assertEqual(stdin_f, "接着分析")

        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = os.path.join(tmp, "proj")
            os.makedirs(ws_dir, exist_ok=True)
            fake_cli = os.path.join(tmp, "fake_codex_lock.py")
            Path(fake_cli).write_text(
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if '--version' in args:\n"
                "    print('codex-cli 0.179.0'); raise SystemExit(0)\n"
                "prompt = sys.stdin.read()\n"
                "if len(args) >= 3 and args[0] == 'exec' and args[1] == 'resume':\n"
                "    if 'emit_then_fail' in prompt:\n"
                "        print(json.dumps({'type': 'thread.started', 'thread_id': args[2]}), flush=True)\n"
                "        print(json.dumps({'type': 'item.completed', 'item': {'id': 'm0', 'type': 'agent_message', 'text': '已输出部分正文'}}), flush=True)\n"
                "        sys.stderr.write('Error: thread/resume: thread already has an active writer (code -32600)\\n')\n"
                "        raise SystemExit(1)\n"
                "    sys.stderr.write('2026-12-22T01:17:35Z ERROR codex_core::session::session: failed to initialize thread persistence: thread-store conflict: thread ' + args[2] + ' already has an active writer\\n')\n"
                "    sys.stderr.write('Error: thread/resume: thread/resume failed: thread ' + args[2] + ' already has an active writer (code -32600)\\n')\n"
                "    raise SystemExit(1)\n"
                "if len(args) >= 3 and args[0] == 'exec' and args[1] == 'fork':\n"
                "    print(json.dumps({'type': 'thread.started', 'thread_id': '01a29f00-forked'}), flush=True)\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'fork_ok:' + prompt}}), flush=True)\n"
                "    print(json.dumps({'type': 'turn.completed'}), flush=True)\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(2)\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                mock_bin = os.path.join(tmp, "fake_codex_lock.cmd")
                Path(mock_bin).write_text(f'@"{sys.executable}" "{fake_cli}" %*\r\n', encoding="utf-8")
            else:
                mock_bin = os.path.join(tmp, "fake_codex_lock.sh")
                Path(mock_bin).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n', encoding="utf-8")
                os.chmod(mock_bin, 0o755)

            cfg = remote_worker.default_worker_config()
            cfg["allowed_workspace_roots"] = [tmp]
            cfg["sync_after_run"] = True
            cfg["tools"] = {
                "antigravity": {"enabled": False, "bin": ""},
                "codex": {"enabled": True, "bin": mock_bin},
                "claude": {"enabled": False, "bin": ""},
                "grok": {"enabled": False, "bin": ""},
            }
            synced_calls = []
            worker = remote_worker.RemoteWorker(
                "http://127.0.0.1:1",
                "tok",
                cfg,
                device_name="7900X",
                sync_fn=lambda src, sid, dev: (synced_calls.append((src, sid, dev)) or True),
            )

            # 1) 撞写锁且尚无输出时自动改走 exec fork 并回写新会话
            job = remote_worker.WorkerJob("run-codex-fork", {
                "source": "codex",
                "action": "continue",
                "session_id": "01a29b38-5fd2",
                "workspace_path": ws_dir,
                "prompt": "继续分析",
            })
            worker._execute_job(job)
            events = job.pending_events()
            ev_names = [ev["event"] for ev in events]
            self.assertIn("forked", ev_names)
            self.assertIn("session", ev_names)
            self.assertIn("completed", ev_names)
            fork_ev = next(ev for ev in events if ev["event"] == "forked")
            self.assertEqual(fork_ev["source_session_id"], "01a29b38-5fd2")
            comp_ev = next(ev for ev in events if ev["event"] == "completed")
            self.assertEqual(comp_ev["session_id"], "01a29f00-forked")
            self.assertEqual(comp_ev["text"], "fork_ok:继续分析")
            self.assertEqual(synced_calls, [("codex", "01a29f00-forked", "7900X")])

            # 2) 若已有正文输出后再遇异常，不得盲目自动 fork 重复执行
            job_no_retry = remote_worker.WorkerJob("run-codex-emitted", {
                "source": "codex",
                "action": "continue",
                "session_id": "01a29b38-5fd2",
                "workspace_path": ws_dir,
                "prompt": "emit_then_fail",
            })
            worker._execute_job(job_no_retry)
            ev2 = job_no_retry.pending_events()
            self.assertNotIn("forked", [e["event"] for e in ev2])
            fail_ev = next(e for e in ev2 if e["event"] == "failed")
            self.assertIn("桌面版 Codex", fail_ev["error"])


if __name__ == "__main__":
    unittest.main()
