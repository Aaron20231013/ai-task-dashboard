#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上报客户端测试：定价匹配、费用计算、Claude 拆行回复去重（只用标准库）"""
import datetime
import gzip
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import report_client as rc  # noqa: E402

# 隔离宿主机本地缓存，保证测试离线可重复且不受真实配置污染
_TEST_TMP = Path(tempfile.mkdtemp())
rc.PRICING_CACHE_FILE = _TEST_TMP / "pricing_cache.json"
rc.CUSTOM_PRICING_FILE = _TEST_TMP / "custom_pricing.json"
rc.TOKSCALE_MODELS_DEV_CACHE = _TEST_TMP / "tokscale-models-dev.json"
rc.TOKSCALE_LITELLM_CACHE = _TEST_TMP / "tokscale-litellm.json"
rc.HOOK_CONFIG_FILE = _TEST_TMP / "hook_config.json"
rc.HOOK_LOG_FILE = _TEST_TMP / "hook_sync.log"
rc.HOOK_TMP_DIR = _TEST_TMP / "tmp"
rc._DYNAMIC_PRICING = {}
rc._AUTO_REFRESH_TRIED = True


class PricingTest(unittest.TestCase):
    def setUp(self):
        rc._DYNAMIC_PRICING = {}
        rc._PRICING_CACHE_UPDATED_AT = 0.0
        rc._AUTO_REFRESH_TRIED = True
        rc._CUSTOM_PRICING_CACHE = None
        rc._unknown_models.clear()
        for p in (rc.PRICING_CACHE_FILE, rc.CUSTOM_PRICING_FILE, rc.TOKSCALE_MODELS_DEV_CACHE, rc.TOKSCALE_LITELLM_CACHE):
            if p.exists():
                p.unlink()

    def test_lookup_prefers_longest_prefix(self):
        self.assertEqual(rc.lookup_model("claude-opus-5-5")[0], "Claude Opus 5.5")
        self.assertEqual(rc.lookup_model("claude-opus-5.5")[0], "Claude Opus 5.5")
        self.assertEqual(rc.lookup_model("claude-opus-5-20260101")[0], "Claude Opus 5")
        self.assertEqual(rc.lookup_model("gemini-4-carbon")[0], "Gemini 4 Carbon")
        self.assertEqual(rc.lookup_model("gemini-4-argon")[0], "Gemini 4 Argon")
        self.assertEqual(rc.lookup_model("deepseek-v4-flash")[0], "DeepSeek V4 Flash")
        self.assertEqual(rc.lookup_model("deepseek/deepseek-v4-flash")[0], "DeepSeek V4 Flash")
        self.assertIsNone(rc.lookup_model("gpt-x")[1])
        for i, (p1, *_) in enumerate(rc.MODEL_PRICING):
            for p2, *_ in rc.MODEL_PRICING[i + 1:]:
                self.assertFalse(p2.startswith(p1), f"{p1!r} 排在 {p2!r} 前面会吞掉后者")

    def test_calc_cost(self):
        # Opus 5.5: 1M 输入 $4 + 1M 1h 写缓存 $8 + 1M 读缓存 $0.2 + 1M 输出 $20
        cost = rc.calc_cost("claude-opus-5-5", 10**6, 10**6, 10**6, 0, 10**6)
        self.assertAlmostEqual(cost, 32.2)
        # 长上下文档：GPT-6.1 Sol 提示总量 ≥ 272001 时整次请求按 $4 / $0.2 / $15 计
        self.assertAlmostEqual(rc.calc_cost("gpt-6.1-sol", 100_000, 1000, 100_000), 0.2 + 0.01 + 0.01)
        self.assertAlmostEqual(rc.calc_cost("gpt-6.1-sol", 200_000, 1000, 100_000), 0.8 + 0.015 + 0.02)
        self.assertEqual(rc.fmt_cost(0.00005), "<$0.0001")
        d1 = datetime.datetime(2026, 10, 9, 15, 29, tzinfo=rc.CST)
        self.assertEqual(rc.end_label(d1, d1.replace(hour=16)), "16:29")
        self.assertEqual(rc.end_label(d1, datetime.datetime(2026, 10, 10, 11, 57, tzinfo=rc.CST)), "10-10 11:57")
        self.assertEqual(rc.fmt_cost(1.234), "$1.23")

    def test_parse_models_dev_and_litellm(self):
        # 1. 验证 models.dev 官方优先级不被后列 vertex / 第三方覆盖，且解析 tiers 与清理第三方前缀
        sample_dev = {
            "google": {
                "models": {
                    "gemini-4-flash": {
                        "name": "Gemini 4 Flash",
                        "cost": {
                            "input": 0.5, "output": 2.0, "cache_read": 0.05,
                            "tiers": [{"input": 1.0, "output": 4.0, "cache_read": 0.1, "tier": {"type": "context", "size": 200000}}],
                            "context_over_200k": {"input": 9.9, "output": 9.9}
                        }
                    }
                }
            },
            "google-vertex": {
                "models": {
                    "gemini-4-flash": {
                        "name": "Vertex Flash Override",
                        "cost": {"input": 99.0, "output": 99.0}
                    }
                }
            },
            "anthropic": {
                "models": {
                    "claude-4-sonnet": {
                        "name": "Claude 4 Sonnet",
                        "cost": {"input": 3.0, "output": 15.0, "cache_read": 0.3}
                    }
                }
            },
            "kilo": {
                "models": {
                    "future-model-x": {
                        "name": "FutureVendor: Future Model X",
                        "cost": {"input": 1.2, "output": 6.0, "cache_read": 0.12}
                    }
                }
            },
        }
        res_dev = rc.parse_models_dev(sample_dev)
        self.assertEqual(res_dev["gemini-4-flash"]["provider"], "google")
        self.assertEqual(res_dev["gemini-4-flash"]["pricing"], [0.5, 0.5, 0.5, 0.05, 2.0])
        self.assertEqual(res_dev["gemini-4-flash"]["long_tier"], [200001, [1.0, 1.0, 1.0, 0.1, 4.0]])
        self.assertEqual(res_dev["future-model-x"]["name"], "Future Model X")
        self.assertIn("claude-4-sonnet", res_dev)
        # Claude 缓存写入自动按 1.25x 与 2.0x 换算
        self.assertEqual(res_dev["claude-4-sonnet"]["pricing"], [3.0, 3.75, 6.0, 0.3, 15.0])

        # 2. 验证 tokscale 扁平缓存格式兼容
        sample_tokscale_dev = {
            "timestamp": 1794551672814,
            "data": {
                "google/gemini-4-hydrogen": {
                    "input_cost_per_token": 1.5e-6,
                    "output_cost_per_token": 7.5e-6,
                    "cache_read_input_token_cost": 7.5e-8,
                }
            }
        }
        res_tk = rc.parse_models_dev(sample_tokscale_dev)
        self.assertIn("gemini-4-hydrogen", res_tk)
        self.assertEqual(res_tk["gemini-4-hydrogen"]["pricing"], [1.5, 1.5, 1.5, 0.075, 7.5])
        self.assertFalse(res_tk["gemini-4-hydrogen"]["has_name"])

        # 3. 验证 litellm 格式解析且不覆盖静态表友好展示名
        sample_litellm = {
            "google/gemini-4-flash": {
                "input_cost_per_token": 0.0000005,
                "output_cost_per_token": 0.000002,
                "cache_read_input_token_cost": 0.00000005
            },
            "anthropic/claude-opus-5-5": {
                "input_cost_per_token": 4e-6,
                "output_cost_per_token": 20e-6,
                "cache_read_input_token_cost": 2e-7,
            },
        }
        res_lite = rc.parse_litellm(sample_litellm)
        self.assertIn("gemini-4-flash", res_lite)
        self.assertEqual(res_lite["gemini-4-flash"]["pricing"], [0.5, 0.5, 0.5, 0.05, 2.0])
        with mock.patch("report_client.get_dynamic_pricing", return_value=res_lite):
            self.assertEqual(rc.lookup_model("claude-opus-5-5")[0], "Claude Opus 5.5")

    def test_dynamic_pricing_lookup_and_unknown_fallback(self):
        # 模拟动态价格库中注入未来新模型（本地静态 MODEL_PRICING 绝无此模型）
        mock_dynamic = {
            "gemini-4-flash": {
                "name": "Gemini 4 Flash",
                "has_name": True,
                "pricing": [0.5, 0.5, 0.5, 0.05, 2.5],
                "long_tier": [200001, [1.0, 1.0, 1.0, 0.1, 5.0]],
                "provider": "google"
            },
            "gpt-5": {
                "name": "GPT-5",
                "has_name": True,
                "pricing": [1.25, 1.25, 1.25, 0.125, 10.0],
                "provider": "openai"
            },
        }
        with mock.patch("report_client.get_dynamic_pricing", return_value=mock_dynamic):
            # 精确匹配与展示名
            name, price, tier = rc.lookup_model("gemini-4-flash")
            self.assertEqual(name, "Gemini 4 Flash")
            self.assertEqual(price, (0.5, 0.5, 0.5, 0.05, 2.5))
            self.assertEqual(tier, (200001, (1.0, 1.0, 1.0, 0.1, 5.0)))

            # 前缀变体（带日期后缀 / 推理档位 / 实验后缀）也能匹配
            name_p, price_p, _ = rc.lookup_model("gemini-4-flash-20261028")
            self.assertEqual(name_p, "Gemini 4 Flash")
            self.assertEqual(price_p, (0.5, 0.5, 0.5, 0.05, 2.5))
            self.assertEqual(rc.lookup_model("gemini-4-flash-n")[0], "Gemini 4 Flash")
            self.assertEqual(rc.lookup_model("gemini-4-flash-high")[0], "Gemini 4 Flash")

            # 严格词边界：gpt-5 不能误匹配 gpt-50
            self.assertIsNone(rc.lookup_model("gpt-50")[1])

            # 计算费用正常计费，包含长上下文档位
            cost = rc.calc_cost("gemini-4-flash", in_tok=100_000, out_tok=10_000)
            self.assertAlmostEqual(cost, 0.075)
            long_cost = rc.calc_cost("gemini-4-flash", in_tok=250_000, out_tok=10_000)
            self.assertAlmostEqual(long_cost, 0.30)

            # 完全未知的模型查不到价格且返回 None
            unk_name, unk_price, _ = rc.lookup_model("completely-unknown-model-xyz")
            self.assertEqual(unk_name, "completely-unknown-model-xyz")
            self.assertIsNone(unk_price)
            self.assertEqual(rc.calc_cost("completely-unknown-model-xyz", 1000, 1000), 0.0)

    def test_custom_pricing_and_auto_refresh_on_unknown(self):
        # 1. 本地自定义覆盖与 alias_of 复用已有模型定价
        rc.CUSTOM_PRICING_FILE.write_text(json.dumps({
            "gemini-pro-orchestrator-g1-pro": {
                "name": "Orchestrator (Argon)",
                "alias_of": "gemini-3.1-pro"
            },
            "internal-model-z": {
                "name": "Internal Z",
                "input": 3.0,
                "output": 15.0,
                "cache_read": 0.3
            }
        }), encoding="utf-8")

        name, price, _ = rc.lookup_model("gemini-pro-orchestrator-g1-pro")
        self.assertEqual(name, "Orchestrator (Argon)")
        self.assertEqual(price, (2.0, 2.0, 2.0, 0.2, 12.0))
        self.assertEqual(rc.lookup_model("internal-model-z")[1], (3.0, 3.0, 3.0, 0.3, 15.0))

        # 2. 旧版缓存（非 models.dev 或低 schema_version）自动升级，遇未知新模型触发自动刷新
        rc._DYNAMIC_PRICING = None
        rc._AUTO_REFRESH_TRIED = False
        rc.PRICING_CACHE_FILE.write_text(json.dumps({
            "updated_at": 1000,
            "source": "https://raw.githubusercontent.com/BerriAI/litellm/main",
            "models": {"old-m": {"name": "old-m", "pricing": [1, 1, 1, 0, 2]}},
        }), encoding="utf-8")

        gz_payload = gzip.compress(json.dumps({
            "google": {
                "models": {
                    "gemini-5-nova": {
                        "name": "Gemini 5 Nova",
                        "cost": {"input": 1.0, "output": 5.0, "cache_read": 0.1}
                    }
                }
            }
        }).encode("utf-8"))
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = gz_payload
        fake_resp.headers = {"Content-Encoding": "gzip"}
        fake_resp.__enter__.return_value = fake_resp

        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            name2, price2, _ = rc.lookup_model("gemini-5-nova")
        self.assertEqual(name2, "Gemini 5 Nova")
        self.assertEqual(price2, (1.0, 1.0, 1.0, 0.1, 5.0))
        saved = json.loads(rc.PRICING_CACHE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], rc.PRICING_CACHE_SCHEMA_VERSION)
        self.assertEqual(saved["source"], "https://models.dev/api.json")

    def test_fetch_remote_pricing_failure_fallback(self):
        # 模拟网络不可达时优雅回退
        with mock.patch("urllib.request.urlopen", side_effect=OSError("Network unreachable")):
            models, src = rc.fetch_remote_pricing(timeout=1)
            self.assertIsNone(models)
            self.assertIsNone(src)


class ClaudeCollectTest(unittest.TestCase):
    def test_split_assistant_lines_counted_once(self):
        home = tempfile.mkdtemp()
        proj = os.path.join(home, ".claude", "projects", "-Users-x-demo")
        os.makedirs(proj)
        usage = {"input_tokens": 10, "output_tokens": 100, "cache_read_input_tokens": 1000,
                 "cache_creation_input_tokens": 500,
                 "cache_creation": {"ephemeral_1h_input_tokens": 500, "ephemeral_5m_input_tokens": 0}}
        lines = [
            {"type": "user", "timestamp": "2026-10-11T02:00:00Z", "cwd": "/Users/x/demo",
             "message": {"role": "user", "content": "帮我看下这个问题"}},
            {"type": "user", "isMeta": True, "timestamp": "2026-10-11T02:00:00Z",
             "message": {"role": "user", "content": "<command-name>/clear</command-name>"}},
            {"type": "assistant", "timestamp": "2026-10-11T02:00:05Z",
             "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage,
                         "content": [{"type": "thinking", "thinking": "..."}]}},
            {"type": "assistant", "timestamp": "2026-10-11T02:00:06Z",
             "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": usage,
                         "content": [{"type": "text", "text": "好的"}]}},
        ]
        with open(os.path.join(proj, "abcdef12-0000.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_claude_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual((t["rounds"], t["output_tokens"], t["cache_write_tokens"]), (1, 100, 500))
        self.assertEqual(t["model_name"], "Claude Opus 5.5")
        self.assertEqual(t["start_time"], "10:00")
        self.assertEqual([m["content"] for m in t["messages"]], ["帮我看下这个问题", "好的"])
        self.assertAlmostEqual(t["cost"], round(rc.calc_cost("claude-opus-5-5", 10, 100, 1000, 0, 500), 4))

    def test_injected_prefixes_pasted_content_and_cross_day(self):
        home = tempfile.mkdtemp()
        proj = os.path.join(home, ".claude", "projects", "-Users-x-pay-channel")
        os.makedirs(proj)
        usage = {"input_tokens": 100, "output_tokens": 50}
        lines = [
            {"type": "user", "timestamp": "2026-10-10T15:50:00Z", "cwd": "/Users/x/pay-channel",
             "message": {"role": "user", "content": "<pasted_content id=\"1\">yaml: 1</pasted_content>\n真实提问内容"}},
            {"type": "user", "timestamp": "2026-10-10T15:51:00Z",
             "message": {"role": "user", "content": "<task-notification>done</task-notification>"}},
            {"type": "user", "timestamp": "2026-10-10T15:52:00Z",
             "message": {"role": "user", "content": "<bash-input>ls</bash-input>"}},
            {"type": "assistant", "timestamp": "2026-10-10T16:05:00Z",
             "message": {"id": "m1", "model": "claude-opus-5-5", "usage": usage,
                         "content": [{"type": "text", "text": "跨天回复"}]}},
        ]
        with open(os.path.join(proj, "11112222-3333.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            # 会话开始于 10-10 23:50 CST，结束于 10-11 00:05 CST；按 10-11 采集也能命中更新
            tasks = rc.collect_claude_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t["rounds"], 1)
        self.assertEqual(t["task_name"], "[pay-channel] 真实提问内容 (11112222) (续 10-11)")
        self.assertEqual(t["task_date"], "2026-10-11")
        self.assertEqual(t["end_time"], "00:05")

    def test_subagents_merged_into_parent(self):
        home = tempfile.mkdtemp()
        proj = os.path.join(home, ".claude", "projects", "-Users-x-demo")
        sub_dir = os.path.join(proj, "sess0001-aaaa", "subagents")
        os.makedirs(sub_dir)

        def write(path, lines):
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))

        usage = {"input_tokens": 10, "output_tokens": 100}
        write(os.path.join(proj, "sess0001-aaaa.jsonl"), [
            {"type": "user", "timestamp": "2026-10-11T02:00:00Z", "cwd": "/Users/x/demo",
             "message": {"role": "user", "content": "派子代理查日志"}},
            {"type": "assistant", "timestamp": "2026-10-11T02:00:05Z",
             "message": {"id": "m1", "model": "claude-opus-5-5", "usage": usage,
                         "content": [{"type": "text", "text": "好的"}]}},
            # 早期版本：子代理记录写在主会话文件里
            {"type": "assistant", "isSidechain": True, "agentId": "side1234abcd", "timestamp": "2026-10-11T02:00:20Z",
             "message": {"id": "s1", "model": "claude-haiku-5-5", "usage": usage,
                         "content": [{"type": "text", "text": "旧格式子代理"}]}},
        ])
        write(os.path.join(sub_dir, "agent-abc123.jsonl"), [
            {"type": "user", "timestamp": "2026-10-11T02:01:00Z",
             "message": {"role": "user", "content": "读日志"}},
            {"type": "assistant", "timestamp": "2026-10-11T02:01:05Z",
             "message": {"id": "a1", "model": "claude-haiku-5-5", "usage": usage,
                         "content": [{"type": "thinking", "thinking": "..."}]}},
            {"type": "assistant", "timestamp": "2026-10-11T02:01:06Z",
             "message": {"id": "a1", "model": "claude-haiku-5-5", "usage": usage,
                         "content": [{"type": "text", "text": "拆行"}]}},
            {"type": "assistant", "timestamp": "2026-10-11T02:30:00Z",
             "message": {"id": "a2", "model": "claude-haiku-5-5", "usage": usage,
                         "content": [{"type": "text", "text": "查完了"}]}},
        ])
        with open(os.path.join(sub_dir, "agent-abc123.meta.json"), "w", encoding="utf-8") as f:
            json.dump({"agentType": "haiku-helper", "description": "读日志"}, f, ensure_ascii=False)

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_claude_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        haiku = rc.lookup_model("claude-haiku-5-5")[0]
        self.assertEqual([m["content"] for m in t["messages"]], [
            "派子代理查日志", "好的",
            f"[子代理] side1234 · 1 次请求 · {haiku}",
            f"[子代理] haiku-helper：读日志 · 2 次请求 · {haiku}",
        ])
        self.assertTrue(all(not k.startswith("_") for m in t["messages"] for k in m))
        self.assertEqual((t["rounds"], t["output_tokens"], t["end_time"]), (1, 400, "10:30"))
        expected = rc.calc_cost("claude-opus-5-5", 10, 100) + 3 * rc.calc_cost("claude-haiku-5-5", 10, 100)
        self.assertAlmostEqual(t["cost"], round(expected, 4))


class AntigravityCollectTest(unittest.TestCase):
    def test_subagents_merged_into_parent(self):
        home = tempfile.mkdtemp()
        brain = os.path.join(home, ".gemini", "antigravity", "brain")

        def write(conv_id, lines, subagents=()):
            sg = os.path.join(brain, conv_id, ".system_generated")
            os.makedirs(os.path.join(sg, "logs"))
            with open(os.path.join(sg, "logs", "transcript_full.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))
            if subagents:
                os.makedirs(os.path.join(sg, "subagents"))
            for info in subagents:
                with open(os.path.join(sg, "subagents", info["conversationId"] + ".json"), "w", encoding="utf-8") as f:
                    json.dump(info, f)

        def planner(step, ts, inp, outp, cr=0):
            return {"step_index": step, "type": "PLANNER_RESPONSE", "created_at": ts, "content": "ok",
                    "input_tokens": inp, "output_tokens": outp, "cache_read_tokens": cr}

        def spawn(conv_id, role, step):
            return {"conversationId": conv_id, "spawnStepIndex": step,
                    "subagentDescriptor": {"typeName": "self", "role": role}}

        change = ("<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` "
                  "from Gemini 3.8 Flash to Gemini 4 Argon.</USER_SETTINGS_CHANGE>\n换模型继续")
        write("parent00-0001", [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-10-11T02:00:00Z", "content": "审校译文"},
            planner(1, "2026-10-11T02:00:05Z", 100, 10),
            {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-10-11T02:01:00Z", "content": change},
            planner(3, "2026-10-11T02:01:05Z", 200, 20, 1000),
        ], [spawn("childc00-0003", "Reviewer C", 1), spawn("childa00-0002", "Reviewer A", 3)])
        # 子代理日志没有 USER_INPUT，也不记模型
        write("childc00-0003", [planner(0, "2026-10-11T02:00:30Z", 10, 1)])
        write("childa00-0002", [planner(0, "2026-10-11T02:02:00Z", 300, 30),
                                planner(1, "2026-10-11T02:03:00Z", 50, 5)],
              [spawn("childb00-0004", "Nested", 1)])
        write("childb00-0004", [planner(0, "2026-10-11T02:10:00Z", 40, 4)])

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_antigravity_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        # 子代理的 brain 目录不单独成任务
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        flash, argon = rc.lookup_model("gemini-3.8-flash")[0], rc.lookup_model("gemini-4-argon")[0]
        subs = [m["content"] for m in t["messages"] if m["content"].startswith("[子代理]")]
        # 按开始时间插入；模型取父会话在派生那一步用的模型，嵌套子代理沿用
        self.assertEqual(subs, [
            f"[子代理] Reviewer C · 1 次请求 · {flash}",
            f"[子代理] Reviewer A · 2 次请求 · {argon}",
            f"[子代理] Nested · 1 次请求 · {argon}",
        ])
        self.assertEqual(t["messages"][2]["content"], subs[0])
        self.assertEqual((t["rounds"], t["model_name"], t["end_time"]), (2, flash, "10:10"))
        self.assertEqual(t["output_tokens"], 10 + 20 + 1 + 30 + 5 + 4)
        expected = (rc.calc_cost("gemini-3.8-flash", 100, 10) + rc.calc_cost("gemini-4-argon", 200, 20, 1000)
                    + rc.calc_cost("gemini-3.8-flash", 10, 1) + rc.calc_cost("gemini-4-argon", 300, 30)
                    + rc.calc_cost("gemini-4-argon", 50, 5) + rc.calc_cost("gemini-4-argon", 40, 4))
        self.assertAlmostEqual(t["cost"], round(expected, 4))

    def test_legacy_tokens_fallback_from_db(self):
        home = tempfile.mkdtemp()
        brain = os.path.join(home, ".gemini", "antigravity", "brain")
        conv = os.path.join(home, ".gemini", "antigravity", "conversations")
        os.makedirs(conv)

        cid = "legacy-0001"
        sg = os.path.join(brain, cid, ".system_generated")
        os.makedirs(os.path.join(sg, "logs"))

        # 模拟 2026-10-08 之前：transcript_full.jsonl 缺失 token 字段
        transcript_lines = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-08-20T02:00:00Z",
             "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from None to Gemini 3.7 Flash.</USER_SETTINGS_CHANGE>\n测试历史数据"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-08-20T02:00:05Z", "content": "收到"},
        ]
        with open(os.path.join(sg, "logs", "transcript_full.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in transcript_lines))

        # 构造对应的 conversations/legacy-0001.db
        import sqlite3

        def encode_varint(n):
            res = bytearray()
            while n > 0x7f:
                res.append((n & 0x7f) | 0x80)
                n >>= 7
            res.append(n & 0x7f)
            return bytes(res)

        f9 = bytearray()
        f9.extend(encode_varint((2 << 3) | 0) + encode_varint(15000))  # input: 15000
        f9.extend(encode_varint((3 << 3) | 0) + encode_varint(500))    # output: 500
        f9.extend(encode_varint((5 << 3) | 0) + encode_varint(8000))   # cache_read: 8000
        meta = encode_varint((9 << 3) | 2) + encode_varint(len(f9)) + f9

        conn = sqlite3.connect(os.path.join(conv, f"{cid}.db"))
        conn.execute("CREATE TABLE steps (idx integer, step_type integer, metadata blob)")
        conn.execute("INSERT INTO steps VALUES (1, 15, ?)", (meta,))
        conn.commit()
        conn.close()

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_antigravity_tasks(datetime.date(2026, 8, 20), datetime.date(2026, 8, 20), "7900X")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t["model_name"], "Gemini 3.7 Flash")
        self.assertEqual((t["input_tokens"], t["output_tokens"], t["cache_read_tokens"]), (15000, 500, 8000))
        self.assertEqual(t["total_tokens"], 15000 + 500 + 8000)
        expected_cost = rc.calc_cost("gemini-3.7-flash", 15000, 500, 8000)
        self.assertAlmostEqual(t["cost"], round(expected_cost, 4))
        self.assertGreater(t["cost"], 0)

    def test_cli_root_collected_with_title(self):
        # 命令行 agy 的数据在 ~/.gemini/antigravity-cli，目录结构与 IDE 相同
        home = tempfile.mkdtemp()
        for root, cid, title in (("antigravity", "ide00000-0001", "IDE 会话"),
                                 ("antigravity-cli", "cli00000-0001", "CLI 会话")):
            base = os.path.join(home, ".gemini", root)
            logs = os.path.join(base, "brain", cid, ".system_generated", "logs")
            os.makedirs(logs)
            with open(os.path.join(logs, "transcript_full.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-10-31T02:00:00Z", "content": "你好"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-10-31T02:00:05Z",
                     "content": "ok", "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0},
                ]))
            import sqlite3
            conn = sqlite3.connect(os.path.join(base, "conversation_summaries.db"))
            conn.execute("CREATE TABLE conversation_summaries (conversation_id text, title text)")
            conn.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (cid, title))
            conn.commit()
            conn.close()

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_antigravity_tasks(datetime.date(2026, 10, 31), datetime.date(2026, 10, 31), "M4")

        titles = sorted(t["task_name"] for t in tasks)
        self.assertEqual(titles, ["CLI 会话 [你好] (cli00000)", "IDE 会话 [你好] (ide00000)"])

    def test_db_gen_metadata_identifies_new_models_without_settings_change(self):
        # 即使 transcript 没有 <USER_SETTINGS_CHANGE>（或开篇是空值），也能从 conversations/*.db 精准识别新模型
        home = tempfile.mkdtemp()
        brain = os.path.join(home, ".gemini", "antigravity", "brain")
        conv = os.path.join(home, ".gemini", "antigravity", "conversations")
        os.makedirs(conv)

        def encode_varint(n):
            res = bytearray()
            while n > 0x7f:
                res.append((n & 0x7f) | 0x80)
                n >>= 7
            res.append(n & 0x7f)
            return bytes(res)

        def pb_bytes(field, data):
            return encode_varint((field << 3) | 2) + encode_varint(len(data)) + data

        def pb_varint(field, val):
            return encode_varint((field << 3) | 0) + encode_varint(val)

        # 会话1: DB 里是 gemini-4-hydrogen，动态价格库已收录
        cid1 = "hydro000-0001"
        logs1 = os.path.join(brain, cid1, ".system_generated", "logs")
        os.makedirs(logs1)
        with open(os.path.join(logs1, "transcript_full.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-13T02:00:00Z",
                 "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from None to .</USER_SETTINGS_CHANGE>\n新模型测试"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-13T02:00:05Z",
                 "content": "ok", "input_tokens": 100000, "output_tokens": 1000, "cache_read_tokens": 0},
            ]))

        bot1 = b"bot-11111111-1111-1111-1111-111111111111"
        gen1 = pb_bytes(1, pb_bytes(4, pb_bytes(7, bot1)) + pb_bytes(19, b"gemini-4-hydrogen") + pb_bytes(21, b"Gemini 4 Hydrogen (High)"))
        step1 = pb_bytes(9, pb_varint(2, 100000) + pb_varint(3, 1000) + pb_bytes(7, bot1))
        conn = sqlite3.connect(os.path.join(conv, f"{cid1}.db"))
        conn.execute("CREATE TABLE steps (idx integer, step_type integer, metadata blob)")
        conn.execute("CREATE TABLE gen_metadata (idx integer, data blob)")
        conn.execute("INSERT INTO gen_metadata VALUES (0, ?)", (gen1,))
        conn.execute("INSERT INTO steps VALUES (1, 15, ?)", (step1,))
        conn.commit()
        conn.close()

        # 会话2: 没有 DB，仅靠 <USER_SETTINGS_CHANGE> 切到一个未收录新模型，绝不静默回退到 gemini-3.8-flash
        cid2 = "newmod00-0002"
        logs2 = os.path.join(brain, cid2, ".system_generated", "logs")
        os.makedirs(logs2)
        with open(os.path.join(logs2, "transcript_full.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-13T02:05:00Z",
                 "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from None to Gemini 9 Quantum (XHigh).</USER_SETTINGS_CHANGE>\n未来模型"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-13T02:05:05Z",
                 "content": "ok", "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0},
            ]))

        mock_dyn = {
            "gemini-4-hydrogen": {
                "name": "Gemini 4 Hydrogen",
                "has_name": True,
                "pricing": [1.5, 1.5, 1.5, 0.075, 7.5],
                "provider": "google",
            }
        }
        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)), \
             mock.patch("report_client.get_dynamic_pricing", return_value=mock_dyn):
            tasks = rc.collect_antigravity_tasks(datetime.date(2026, 11, 13), datetime.date(2026, 11, 13), "M4")

        by_id = {t["session_id"]: t for t in tasks}
        self.assertEqual(by_id[cid1]["model_name"], "Gemini 4 Hydrogen")
        self.assertAlmostEqual(by_id[cid1]["cost"], round(100000 * 1.5 / 1e6 + 1000 * 7.5 / 1e6, 4))
        self.assertEqual(by_id[cid2]["model_name"], "gemini-9-quantum")

    def test_forked_conversations_skip_inherited_steps_and_subagents(self):
        # 模拟多级分叉：root(12-15) -> child_b(12-15/12-16, 含自身回滚) -> child_c(仅12-16新增)，
        # 以及父会话已删除的孤儿分叉 orphan（应回退为全量统计避免漏算）。
        import sqlite3

        home = tempfile.mkdtemp()
        brain = os.path.join(home, ".gemini", "antigravity", "brain")
        conv = os.path.join(home, ".gemini", "antigravity", "conversations")
        os.makedirs(conv)

        def encode_varint(n):
            res = bytearray()
            while n > 0x7f:
                res.append((n & 0x7f) | 0x80)
                n >>= 7
            res.append(n & 0x7f)
            return bytes(res)

        def pb_bytes(field, data):
            return encode_varint((field << 3) | 2) + encode_varint(len(data)) + data

        def pb_varint(field, val):
            return encode_varint((field << 3) | 0) + encode_varint(val)

        def write_conv(cid, lines, parent_refs=(), subagents=()):
            sg = os.path.join(brain, cid, ".system_generated")
            os.makedirs(os.path.join(sg, "logs"))
            with open(os.path.join(sg, "logs", "transcript_full.jsonl"), "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))
            if subagents:
                os.makedirs(os.path.join(sg, "subagents"))
            for info in subagents:
                with open(os.path.join(sg, "subagents", info["conversationId"] + ".json"), "w", encoding="utf-8") as f:
                    json.dump(info, f)
            if parent_refs:
                conn = sqlite3.connect(os.path.join(conv, f"{cid}.db"))
                conn.execute("CREATE TABLE parent_references (idx integer, data blob)")
                for i, (parent_cid, fork_step) in enumerate(parent_refs):
                    blob = pb_varint(2, fork_step) + pb_bytes(6, parent_cid.encode("utf-8"))
                    conn.execute("INSERT INTO parent_references VALUES (?, ?)", (i, blob))
                conn.commit()
                conn.close()

        def planner(step, ts, inp, outp, cr=0):
            return {"step_index": step, "type": "PLANNER_RESPONSE", "created_at": ts, "content": f"reply-{step}",
                    "input_tokens": inp, "output_tokens": outp, "cache_read_tokens": cr}

        def user(step, ts, text):
            return {"step_index": step, "type": "USER_INPUT", "created_at": ts, "content": text}

        def spawn(cid, role, step):
            return {"conversationId": cid, "spawnStepIndex": step,
                    "subagentDescriptor": {"typeName": "self", "role": role}}

        change_argon = ("<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` "
                        "from None to Gemini 4 Argon.</USER_SETTINGS_CHANGE>\n根问题")
        shared_0_1 = [
            user(0, "2026-12-15T03:00:00Z", change_argon),
            planner(1, "2026-12-15T03:00:05Z", 1000, 100, 5000),
        ]
        # root: step 0..3（12-15）
        write_conv("root0000-0001", shared_0_1 + [
            user(2, "2026-12-15T04:00:00Z", "根继续"),
            planner(3, "2026-12-15T04:00:05Z", 2000, 200, 6000),
        ], subagents=[spawn("subroot0-0001", "RootSub", 1)])
        write_conv("subroot0-0001", [planner(0, "2026-12-15T03:01:00Z", 50, 5)])

        # child_b: 从 root 的 step 1 分叉；同时含一条自身回滚（field6=child_b, step=3 不应跳过），
        # 并携带一个继承自 step 1 的旧 subagent 和一个 step 3 的新 subagent
        shared_b = shared_0_1 + [
            user(2, "2026-12-15T05:00:00Z", "B首问"),
            planner(3, "2026-12-15T05:00:05Z", 3000, 300, 7000),
            user(4, "2026-12-16T02:00:00Z", "B次日继续"),
            planner(5, "2026-12-16T02:00:05Z", 4000, 400, 8000),
        ]
        write_conv("childb00-0002", shared_b,
                   parent_refs=[("root0000-0001", 1), ("childb00-0002", 3)],
                   subagents=[spawn("subroot0-0001", "RootSub", 1), spawn("subb0000-0002", "BSub", 3)])
        write_conv("subb0000-0002", [planner(0, "2026-12-15T05:01:00Z", 60, 6)])

        # child_c: 链式从 child_b 的 step 5 分叉，只在 12-16 新增 step 6..7（应继承 Argon 模型且不产生 12-15 拆天记录）
        write_conv("childc00-0003", shared_b + [
            user(6, "2026-12-16T06:00:00Z", "C新主题"),
            planner(7, "2026-12-16T06:00:05Z", 500, 50, 1000),
        ], parent_refs=[("root0000-0001", 1), ("childb00-0002", 5)])

        # orphan: 父会话已不在本地，应保留全量步骤不漏算
        write_conv("orphan00-0004", [
            user(0, "2026-12-16T07:00:00Z", "孤儿问题"),
            planner(1, "2026-12-16T07:00:05Z", 700, 70, 0),
        ], parent_refs=[("deleted0-9999", 1)])

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_antigravity_tasks(datetime.date(2026, 12, 15), datetime.date(2026, 12, 16), "M4")

        by_id = {t["session_id"]: t for t in tasks}
        # root(12-15), child_b(12-15 + 12-16), child_c(仅12-16，不拆天), orphan(12-16)
        self.assertEqual(set(by_id.keys()), {
            "root0000-0001",
            "childb00-0002",
            "childb00-0002_20261216",
            "childc00-0003",
            "orphan00-0004",
        })
        argon = rc.lookup_model("gemini-4-argon")[0]

        # root 含自身 step 1,3 及 RootSub
        self.assertEqual(by_id["root0000-0001"]["input_tokens"], 1000 + 2000 + 50)
        self.assertEqual(by_id["root0000-0001"]["output_tokens"], 100 + 200 + 5)

        # child_b 12-15 只含 step 3 与 BSub（不含 root 的 step 1 与 RootSub，也不被自身回滚 step 3 误跳过）
        self.assertEqual(by_id["childb00-0002"]["task_date"], "2026-12-15")
        self.assertEqual(by_id["childb00-0002"]["input_tokens"], 3000 + 60)
        self.assertEqual(by_id["childb00-0002"]["output_tokens"], 300 + 6)
        self.assertEqual(by_id["childb00-0002"]["model_name"], argon)
        self.assertEqual(by_id["childb00-0002_20261216"]["input_tokens"], 4000)

        # child_c 仅含 step 7，首日直接是 2026-12-16，模型仍正确继承自根会话的 Argon
        self.assertEqual(by_id["childc00-0003"]["task_date"], "2026-12-16")
        self.assertEqual(by_id["childc00-0003"]["input_tokens"], 500)
        self.assertEqual(by_id["childc00-0003"]["output_tokens"], 50)
        self.assertEqual(by_id["childc00-0003"]["rounds"], 1)
        self.assertEqual(by_id["childc00-0003"]["model_name"], argon)
        self.assertIn("C新主题", by_id["childc00-0003"]["task_name"])

        # orphan 父会话不存在，保留全量
        self.assertEqual(by_id["orphan00-0004"]["input_tokens"], 700)


class CodexCollectTest(unittest.TestCase):
    def test_usage_split_and_subagent_skipped(self):
        home = tempfile.mkdtemp()
        day = os.path.join(home, ".codex", "sessions", "2026", "10", "11")
        os.makedirs(day)

        def write(name, lines):
            with open(os.path.join(day, name), "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))

        usage = {"input_tokens": 1000, "cached_input_tokens": 600, "cache_write_input_tokens": 0,
                 "output_tokens": 50, "reasoning_output_tokens": 20, "total_tokens": 1050}
        write("rollout-2026-10-11T10-00-00-aaaaaaaa-1111.jsonl", [
            {"timestamp": "2026-10-11T02:00:00Z", "type": "session_meta",
             "payload": {"id": "aaaaaaaa-1111", "cwd": "/Users/x/demo", "thread_source": "user"}},
            {"timestamp": "2026-10-11T02:00:00Z", "type": "turn_context",
             "payload": {"turn_id": "t1", "model": "gpt-6.1-sol"}},
            {"timestamp": "2026-10-11T02:00:00Z", "type": "response_item",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<注入的上下文>"}]}},
            {"timestamp": "2026-10-11T02:00:01Z", "type": "event_msg",
             "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "看下磁盘"}]}}},
            {"timestamp": "2026-10-11T02:00:05Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "我先查一下"}]}},
            {"timestamp": "2026-10-11T02:00:05Z", "type": "response_item",
             "payload": {"type": "custom_tool_call", "name": "exec"}},
            {"timestamp": "2026-10-11T02:00:06Z", "type": "token_usage_record",
             "payload": {"turn_id": "t1", "response_id": "r1", "usage": usage}},
            {"timestamp": "2026-10-11T02:00:06Z", "type": "token_usage_record",
             "payload": {"turn_id": "t1", "response_id": "r1", "usage": usage}},
        ])
        write("rollout-2026-10-11T10-05-00-bbbbbbbb-2222.jsonl", [
            {"timestamp": "2026-10-11T02:05:00Z", "type": "session_meta",
             "payload": {"id": "bbbbbbbb-2222", "cwd": "/Users/x/demo", "thread_source": "subagent"}},
        ])

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_codex_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual((t["source"], t["model_name"], t["rounds"]), ("codex", "GPT-6.1 Sol", 1))
        self.assertEqual((t["input_tokens"], t["cache_read_tokens"], t["output_tokens"]), (400, 600, 50))
        self.assertEqual(t["messages"][1]["content"], "我先查一下\n[工具调用: exec]")
        self.assertAlmostEqual(t["cost"], round(rc.calc_cost("gpt-6.1-sol", 400, 50, 600), 4))

    def test_legacy_token_count_collected(self):
        home = tempfile.mkdtemp()
        arch = os.path.join(home, ".codex", "archived_sessions")
        os.makedirs(arch)

        tc_info = {
            "last_token_usage": {"input_tokens": 5000, "cached_input_tokens": 3000,
                                 "cache_write_input_tokens": 0, "output_tokens": 200, "total_tokens": 5200},
            "total_token_usage": {"total_tokens": 5200},
        }
        lines = [
            {"timestamp": "2026-07-06T02:00:00Z", "type": "session_meta",
             "payload": {"id": "cccccccc-3333", "cwd": "/Users/x/pay", "thread_source": "user"}},
            {"timestamp": "2026-07-06T02:00:00Z", "type": "turn_context",
             "payload": {"turn_id": "t1", "model": "gpt-5.6-sol"}},
            {"timestamp": "2026-07-06T02:00:01Z", "type": "event_msg",
             "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "分析下项目"}]}}},
            {"timestamp": "2026-07-06T02:00:05Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已分析完毕"}]}},
            {"timestamp": "2026-07-06T02:00:06Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": tc_info}},
            {"timestamp": "2026-07-06T02:00:07Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": tc_info}},
        ]
        with open(os.path.join(arch, "rollout-2026-07-06T10-00-00-cccccccc-3333.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_codex_tasks(datetime.date(2026, 7, 6), datetime.date(2026, 7, 6), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual((t["source"], t["model_name"], t["rounds"]), ("codex", "GPT-5.6 Sol", 1))
        self.assertEqual((t["input_tokens"], t["cache_read_tokens"], t["output_tokens"]), (2000, 3000, 200))
        self.assertEqual(t["messages"][1]["content"], "已分析完毕")
        self.assertAlmostEqual(t["cost"], round(rc.calc_cost("gpt-5.6-sol", 2000, 200, 3000), 4))

    def test_subagents_merged_into_parent(self):
        home = tempfile.mkdtemp()
        day = os.path.join(home, ".codex", "sessions", "2026", "10", "11")
        os.makedirs(day)
        usage = {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50}

        def write(name, meta, requests, user_text=None):
            lines = [{"timestamp": requests[0][1], "type": "session_meta", "payload": meta},
                     {"timestamp": requests[0][1], "type": "turn_context",
                      "payload": {"turn_id": "t1", "model": "gpt-6.1-sol"}}]
            if user_text:
                lines.append({"timestamp": requests[0][1], "type": "event_msg",
                              "payload": {"type": "item_completed",
                                          "item": {"type": "UserMessage", "content": [{"type": "text", "text": user_text}]}}})
            for rid, ts in requests:
                lines.append({"timestamp": ts, "type": "token_usage_record",
                              "payload": {"turn_id": "t1", "response_id": rid, "usage": usage}})
            path = os.path.join(day, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))
            return path

        write("rollout-2026-10-11T10-00-00-uuuuuuuu-0001.jsonl",
              {"id": "uuuuuuuu-0001", "cwd": "/Users/x/demo", "thread_source": "user"},
              [("r1", "2026-10-11T02:00:00Z")], "派子代理")
        write("rollout-2026-10-11T10-00-30-gggggggg-0001.jsonl",
              {"id": "gggggggg-0001", "session_id": "uuuuuuuu-0001", "thread_source": "guardian"},
              [("r2", "2026-10-11T02:00:30Z")])
        s1 = write("rollout-2026-10-11T10-01-00-ssssssss-0001.jsonl",
                   {"id": "ssssssss-0001", "session_id": "uuuuuuuu-0001", "thread_source": "subagent",
                    "agent_role": "explorer", "agent_nickname": "Ada"},
                   [("r3", "2026-10-11T02:01:00Z"), ("r4", "2026-10-11T02:02:00Z")])
        # 子代理早于起始日就不再写入，也要并进父会话
        old = datetime.datetime(2026, 10, 1).timestamp()
        os.utime(s1, (old, old))
        # 嵌套子代理只有 thread_spawn.parent_thread_id，顺着父会话找到用户会话
        write("rollout-2026-10-11T10-20-00-ssssssss-0002.jsonl",
              {"id": "ssssssss-0002", "thread_source": "subagent",
               "source": {"subagent": {"thread_spawn": {"parent_thread_id": "ssssssss-0001", "agent_role": "worker"}}}},
              [("r5", "2026-10-11T02:20:00Z")])

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_codex_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        sol = rc.lookup_model("gpt-6.1-sol")[0]
        self.assertEqual([m["content"] for m in t["messages"]], [
            "派子代理", "模型已回复",
            f"[子代理] guardian · 1 次请求 · {sol}",
            f"[子代理] explorer（Ada） · 2 次请求 · {sol}",
            f"[子代理] worker · 1 次请求 · {sol}",
        ])
        self.assertEqual((t["session_id"], t["rounds"], t["end_time"]), ("uuuuuuuu-0001", 1, "10:20"))
        self.assertEqual((t["input_tokens"], t["cache_read_tokens"], t["output_tokens"]), (2000, 3000, 250))
        self.assertAlmostEqual(t["cost"], round(5 * rc.calc_cost("gpt-6.1-sol", 400, 50, 600), 4))


class GrokCollectTest(unittest.TestCase):
    def test_grok_session_collected_and_cost_calculated(self):
        home = tempfile.mkdtemp()
        s_dir = os.path.join(home, ".grok", "sessions", "%2FUsers%2Fx%2Fdemo", "11111111-2222-3333-4444-555555555555")
        os.makedirs(s_dir)

        summary = {
            "info": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/Users/x/demo"},
            "session_summary": "测试Grok任务",
            "current_model_id": "grok-4.7",
            "session_kind": None,
        }
        with open(os.path.join(s_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f)

        # 构造 updates.jsonl: 1000 input (含 600 cache read) -> 400 net input, 50 output
        usage = {
            "inputTokens": 1000, "cachedReadTokens": 600, "cacheCreationTokens": 0,
            "outputTokens": 50, "totalTokens": 1050,
            "modelUsage": {"grok-4.7-build": {"inputTokens": 1000, "outputTokens": 50}}
        }
        updates = [
            {"timestamp": 1791684000, "method": "session/update",  # 2026-10-11 02:00:00 UTC
             "params": {"update": {"sessionUpdate": "user_message_chunk",
                                   "content": {"type": "text", "text": "<user_query>\n帮我看看 paste-server\n</user_query>"}}}},
            {"timestamp": 1791684002, "method": "session/update",
             "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                   "content": {"type": "text", "text": "马上帮你看"}}}},
            {"timestamp": 1791684003, "method": "session/update",
             "params": {"update": {"sessionUpdate": "tool_call",
                                   "name": "list_dir"}}},
            {"timestamp": 1791684005, "method": "_x.ai/session/update",
             "params": {"update": {"sessionUpdate": "turn_completed",
                                   "usage": usage}}},
        ]
        with open(os.path.join(s_dir, "updates.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(u, ensure_ascii=False) for u in updates))

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_grok_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual((t["source"], t["model_name"], t["rounds"]), ("grok", "Grok 4.7", 1))
        self.assertEqual(t["task_name"], "[demo] 测试Grok任务 (11111111)")
        self.assertEqual((t["input_tokens"], t["cache_read_tokens"], t["output_tokens"]), (400, 600, 50))
        self.assertEqual(t["messages"][0]["content"], "帮我看看 paste-server")
        self.assertEqual(t["messages"][1]["content"], "马上帮你看\n[工具调用: list_dir]")
        self.assertAlmostEqual(t["cost"], round(rc.calc_cost("grok-4.7", 400, 50, 600), 4))

    def test_grok_subagents_merged_into_parent(self):
        home = tempfile.mkdtemp()
        parent_id = "aaaaaaaa-1111-1111-1111-111111111111"
        child_id = "bbbbbbbb-2222-2222-2222-222222222222"
        cwd_dir = os.path.join(home, ".grok", "sessions", "%2FUsers%2Fx%2Fdemo")
        p_dir = os.path.join(cwd_dir, parent_id)
        c_dir = os.path.join(cwd_dir, child_id)
        os.makedirs(p_dir)
        os.makedirs(c_dir)

        with open(os.path.join(p_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump({"info": {"id": parent_id, "cwd": "/Users/x/demo"}, "session_summary": "父会话",
                       "current_model_id": "grok-4.7"}, f)

        p_usage = {"inputTokens": 1000, "cachedReadTokens": 600, "cacheCreationTokens": 0, "outputTokens": 50,
                   "modelUsage": {"grok-4.7-build": {}}}
        p_updates = [
            {"timestamp": 1791684000, "method": "session/update",
             "params": {"update": {"sessionUpdate": "user_message_chunk",
                                   "content": {"type": "text", "text": "派个子代理写文档"}}}},
            {"timestamp": 1791684005, "method": "_x.ai/session/update",
             "params": {"update": {"sessionUpdate": "turn_completed", "usage": p_usage}}},
        ]
        with open(os.path.join(p_dir, "updates.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(u, ensure_ascii=False) for u in p_updates))

        # 子代理 meta.json 登记
        sub_meta_dir = os.path.join(p_dir, "subagents", child_id)
        os.makedirs(sub_meta_dir)
        with open(os.path.join(sub_meta_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({
                "subagent_id": child_id,
                "child_session_id": child_id,
                "parent_session_id": parent_id,
                "description": "writer: 写文档",
                "effective_model_id": "grok-4.7",
                "started_at": "2026-10-11T02:01:00Z",
                "completed_at": "2026-10-11T02:05:00Z"
            }, f)

        # 子代理目录 summary 与 usage.json
        with open(os.path.join(c_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump({"info": {"id": child_id, "cwd": "/Users/x/demo"}, "session_kind": "subagent"}, f)

        c_usage = {
            "turns": [
                {"turnNumber": 1, "endedAt": "2026-10-11T02:05:00Z",
                 "inputTokens": 2000, "cachedReadTokens": 1000, "cacheCreationTokens": 0, "outputTokens": 100,
                 "primaryModelId": "grok-4.7-build"}
            ]
        }
        with open(os.path.join(c_dir, "usage.json"), "w", encoding="utf-8") as f:
            json.dump(c_usage, f)

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_grok_tasks(datetime.date(2026, 10, 11), datetime.date(2026, 10, 11), "M4")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t["session_id"], parent_id)
        self.assertEqual(len(t["messages"]), 3)
        self.assertEqual(t["messages"][0]["content"], "派个子代理写文档")
        self.assertEqual(t["messages"][1]["content"], "模型已回复")
        self.assertEqual(t["messages"][2]["content"], "[子代理] writer: 写文档 · 1 次请求 · Grok 4.7")
        # Token 与费用并入父会话
        self.assertEqual(t["input_tokens"], 400 + 1000)
        self.assertEqual(t["cache_read_tokens"], 600 + 1000)
        self.assertEqual(t["output_tokens"], 50 + 100)
        expected_cost = rc.calc_cost("grok-4.7", 400, 50, 600) + rc.calc_cost("grok-4.7", 1000, 100, 1000)
        self.assertAlmostEqual(t["cost"], round(expected_cost, 4))


class MediaPlaceholderTest(unittest.TestCase):
    def test_format_media_tags_grouping_and_filenames(self):
        self.assertEqual(rc.format_media_tags([("image/png", "media_1795227595080_60f70e15.jpg")]), ["[图片]"])
        self.assertEqual(
            rc.format_media_tags([
                ("image/png", "media_1.jpg"),
                ("image/jpeg", "media_2.jpg"),
                ("audio/wav", "uploaded_media_0_123.wav"),
                ("audio/wav", "uploaded_media_1_123.wav"),
                ("application/pdf", "file:///C:/Users/demo/docs/spec%20v1.pdf"),
            ]),
            ["[图片×2]", "[音频×2]", "[文件: spec v1.pdf]"],
        )

    def test_antigravity_user_media_placeholders(self):
        home = tempfile.mkdtemp()
        sg = os.path.join(home, ".gemini", "antigravity", "brain", "media001-aaaa", ".system_generated", "logs")
        os.makedirs(sg)
        lines = [
            {
                "step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-21T02:00:00Z",
                "content": "<USER_REQUEST>\n看下这张图\n</USER_REQUEST>\n<ADDITIONAL_METADATA>...</ADDITIONAL_METADATA>",
                "media": [
                    {"mime_type": "image/png", "uri": "C:/x/.user_uploaded/media_1_aa.jpg"},
                    {"mime_type": "image/png", "uri": "C:/x/.user_uploaded/media_2_bb.jpg"},
                ],
            },
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-21T02:00:05Z",
                "content": "好的", "input_tokens": 100, "output_tokens": 50,
            },
            {
                "step_index": 2, "type": "USER_INPUT", "created_at": "2026-11-21T02:01:00Z",
                "content": "<USER_REQUEST>\n\n</USER_REQUEST>",
                "media": [{"mime_type": "application/pdf", "uri": "C:/docs/需求文档.pdf"}],
            },
        ]
        with open(os.path.join(sg, "transcript_full.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            tasks = rc.collect_antigravity_tasks(datetime.date(2026, 11, 21), datetime.date(2026, 11, 21), "7900X")

        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual(t["rounds"], 2)
        self.assertEqual(t["messages"][0]["content"], "看下这张图\n[图片×2]")
        self.assertEqual(t["messages"][2]["content"], "[文件: 需求文档.pdf]")
        # 标题仍以文字提问开头，不被 [图片] 占字数
        self.assertIn("看下这张图", t["task_name"])
        self.assertNotIn("[图片", t["task_name"])

    def test_claude_codex_grok_media_placeholders(self):
        home = tempfile.mkdtemp()
        # 1. Claude Code（文字+图片，以及纯图片轮次）
        proj = os.path.join(home, ".claude", "projects", "-Users-x-demo")
        os.makedirs(proj)
        c_lines = [
            {"type": "user", "timestamp": "2026-11-21T02:00:00Z", "cwd": "/Users/x/demo",
             "message": {"role": "user", "content": [
                 {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
                 {"type": "document", "title": "api.pdf", "source": {"type": "base64", "media_type": "application/pdf", "data": "BBB"}},
                 {"type": "text", "text": "核对接口"},
             ]}},
            {"type": "user", "timestamp": "2026-11-21T02:00:10Z",
             "message": {"role": "user", "content": [
                 {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "CCC"}},
             ]}},
            {"type": "assistant", "timestamp": "2026-11-21T02:00:20Z",
             "message": {"id": "cm1", "model": "claude-opus-5-5",
                         "usage": {"input_tokens": 100, "output_tokens": 20},
                         "content": [{"type": "text", "text": "已核对"}]}},
        ]
        with open(os.path.join(proj, "cmedia01-0000.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in c_lines))

        # 2. Codex（UserMessage 含 local_image 与 file）
        codex_dir = os.path.join(home, ".codex", "sessions", "2026", "11", "21")
        os.makedirs(codex_dir)
        x_lines = [
            {"timestamp": "2026-11-21T02:00:00Z", "type": "session_meta",
             "payload": {"id": "xmedia01", "cwd": "/Users/x/demo", "thread_source": "user"}},
            {"timestamp": "2026-11-21T02:00:00Z", "type": "turn_context",
             "payload": {"turn_id": "t1", "model": "gpt-6.1-sol"}},
            {"timestamp": "2026-11-21T02:00:01Z", "type": "event_msg",
             "payload": {"type": "item_completed", "item": {
                 "type": "UserMessage",
                 "content": [
                     {"type": "text", "text": "看报错"},
                     {"type": "local_image", "path": "C:/tmp/media_123.png"},
                     {"type": "file", "filename": "error.log"},
                 ],
             }}},
            {"timestamp": "2026-11-21T02:00:05Z", "type": "token_usage_record",
             "payload": {"response_id": "r1", "turn_id": "t1",
                         "usage": {"input_tokens": 100, "output_tokens": 20}}},
        ]
        with open(os.path.join(codex_dir, "rollout-xmedia01.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in x_lines))

        # 3. Grok（[Image #1] 文本块 + image 块应合并为同一轮，不重复标记）
        g_dir = os.path.join(home, ".grok", "sessions", "demo", "gmedia01")
        os.makedirs(g_dir)
        with open(os.path.join(g_dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump({"info": {"id": "gmedia01", "cwd": "/Users/x/demo"}, "current_model_id": "grok-4.7"}, f)
        g_lines = [
            {"timestamp": "2026-11-21T02:00:01Z", "params": {"update": {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": "[Image #1] ng配置多少合适"},
            }}},
            {"timestamp": "2026-11-21T02:00:01Z", "params": {"update": {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "image", "mimeType": "image/png", "data": "AAA"},
            }}},
            {"timestamp": "2026-11-21T02:00:05Z", "params": {"update": {
                "sessionUpdate": "turn_completed",
                "usage": {"inputTokens": 100, "outputTokens": 20, "modelUsage": {"grok-4.7": {}}},
            }}},
        ]
        with open(os.path.join(g_dir, "updates.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(x, ensure_ascii=False) for x in g_lines))

        d = datetime.date(2026, 11, 21)
        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", home)):
            c_tasks = rc.collect_claude_tasks(d, d, "7900X")
            x_tasks = rc.collect_codex_tasks(d, d, "7900X")
            g_tasks = rc.collect_grok_tasks(d, d, "7900X")

        self.assertEqual([m["content"] for m in c_tasks[0]["messages"][:2]], ["核对接口\n[图片] [文件: api.pdf]", "[图片]"])
        self.assertEqual(x_tasks[0]["messages"][0]["content"], "看报错\n[图片] [文件: error.log]")
        self.assertEqual(g_tasks[0]["rounds"], 1)
        self.assertEqual(g_tasks[0]["messages"][0]["content"], "ng配置多少合适\n[图片]")


class HookSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _make_agy_transcript(self, conv_id, lines):
        log_dir = os.path.join(self.tmp, ".gemini", "antigravity", "brain", conv_id, ".system_generated", "logs")
        os.makedirs(log_dir, exist_ok=True)
        tp = os.path.join(log_dir, "transcript_full.jsonl")
        with open(tp, "w", encoding="utf-8") as f:
            for item in lines:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        return tp

    def test_start_placeholder_cancel_and_finish_antigravity(self):
        conv_id = "hook-agy-0001"
        tp = self._make_agy_transcript(conv_id, [
            {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-19T06:00:00Z", "content": "分析同步架构"},
        ])
        calls = []

        def fake_api_post(server_url, path, body, token=None, timeout=30):
            calls.append((path, body))
            if path == "/tasks/cancel-placeholder":
                return {"success": True, "deleted": 1, "completed": 0}
            return {"success": True, "inserted": 1, "updated": 0, "skipped": 0}

        cfg = {"enabled": True, "sync_on_start": True, "sync_on_finish": True, "finish_delay_sec": 0,
               "tools": {"antigravity": True, "claude": True, "codex": True, "grok": True}}
        payload = {
            "conversationId": conv_id,
            "transcriptPath": tp.replace("transcript_full.jsonl", "transcript.jsonl"),
            "cwd": "/repo/ai-task-dashboard",
            "lastUserInput": "分析同步架构",
            "modelName": "auto",
            "_event_time": "2026-12-19T06:00:01+00:00",
        }

        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", self.tmp)), \
             mock.patch.object(rc, "api_post", side_effect=fake_api_post), \
             mock.patch.object(rc, "get_dynamic_pricing", return_value={}), \
             mock.patch.object(rc, "log_hook_event"):
            # 1. 首轮开始（尚无模型回复）-> 推 0 Token 进行中占位
            r1 = rc.execute_hook_sync("antigravity", "start", payload, server_url="http://mock",
                                      device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r1["action"], "reported_start")
            self.assertEqual(calls[-1][0], "/tasks/report")
            t_start = calls[-1][1]["tasks"][0]
            self.assertEqual(t_start["status"], "running")
            self.assertEqual(t_start["total_tokens"], 0)
            self.assertTrue(t_start["is_placeholder"])
            # 带具体 modelName 提示时能解析出标准显示名且不抛参错
            self.assertEqual(
                rc._resolve_placeholder_model_name("antigravity", "Gemini 3.8 Flash (High)", conv_id),
                "Gemini 3.8 Flash",
            )

            # 2. 若此刻无模型回复直接结束（首轮取消）-> 调用 cancel-placeholder 删除占位
            r2 = rc.execute_hook_sync("antigravity", "finish", payload, server_url="http://mock",
                                      device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r2["action"], "cancelled_placeholder")
            self.assertEqual(calls[-1][0], "/tasks/cancel-placeholder")
            self.assertEqual(calls[-1][1]["session_id"], conv_id)

            # 3. 写入模型回复后再触发 finish -> 上报完整 completed 任务
            self._make_agy_transcript(conv_id, [
                {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-19T06:00:00Z", "content": "分析同步架构"},
                {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-19T06:00:15Z",
                 "content": "完成分析", "input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 500},
            ])
            r3 = rc.execute_hook_sync("antigravity", "finish", payload, server_url="http://mock",
                                      device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r3["action"], "reported_finish")
            t_done = calls[-1][1]["tasks"][0]
            self.assertEqual(t_done["status"], "completed")
            self.assertFalse(t_done["is_placeholder"])
            self.assertEqual(t_done["total_tokens"], 2000)

    def test_foreground_gates_and_grok_compat_dedup(self):
        cfg = {"enabled": True, "sync_on_start": True, "sync_on_finish": True, "finish_delay_sec": 0,
               "tools": {"antigravity": True, "claude": True, "codex": True, "grok": True}}
        # Antigravity PreInvocation invocationNum > 0 应跳过，== 0 放行
        self.assertEqual(
            rc._should_skip_hook_foreground("antigravity", "start", {"conversationId": "c1", "invocationNum": 2}, cfg),
            "invocation_2",
        )
        self.assertIsNone(
            rc._should_skip_hook_foreground("antigravity", "start", {"conversationId": "c1", "invocationNum": 0}, cfg),
        )
        # Grok 兼容层运行 ~/.claude/settings.json 时自动跳过 claude hook，避免重复上报
        with mock.patch.dict(os.environ, {"GROK_SESSION_ID": "g-123"}, clear=False):
            self.assertEqual(
                rc._should_skip_hook_foreground("claude", "start", {"session_id": "g-123"}, cfg),
                "grok_compat_dup",
            )
        # 配置开关关闭 start 时应跳过
        cfg_no_start = {**cfg, "sync_on_start": False}
        self.assertEqual(
            rc._should_skip_hook_foreground("antigravity", "start", {"conversationId": "c1", "invocationNum": 0}, cfg_no_start),
            "start_disabled",
        )

    def test_install_and_uninstall_antigravity_hooks_preserves_existing(self):
        fake_home = Path(self.tmp)
        agy_hooks = fake_home / ".gemini" / "config" / "hooks.json"
        agy_hooks.parent.mkdir(parents=True, exist_ok=True)
        agy_hooks.write_text(json.dumps({"bark-notifier": {"enabled": False, "Stop": []}}), encoding="utf-8")

        with mock.patch.object(Path, "home", return_value=fake_home), \
             mock.patch.object(rc, "HOOK_CONFIG_FILE", fake_home / ".config" / "ai-task-dashboard" / "hook_config.json"):
            rc.install_tool_hooks(["antigravity"], py_exe="C:/Python315/python.exe")
            installed = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn("bark-notifier", installed)
            self.assertIn("ai-task-dashboard", installed)
            self.assertIn("PreInvocation", installed["ai-task-dashboard"])
            self.assertIn("Stop", installed["ai-task-dashboard"])
            self.assertTrue(rc._is_tool_hook_installed("antigravity"))
            # 验证自动生成了备份文件
            baks = list(agy_hooks.parent.glob("hooks.json.bak.*"))
            self.assertGreaterEqual(len(baks), 1)

            rc.uninstall_tool_hooks(["antigravity"])
            after = json.loads(agy_hooks.read_text(encoding="utf-8"))
            self.assertIn("bark-notifier", after)
            self.assertNotIn("ai-task-dashboard", after)
            self.assertFalse(rc._is_tool_hook_installed("antigravity"))

    def test_followup_and_cross_day_start(self):
        # 1. 同日已有历史回复 -> 追问 start 应沿用历史统计、标 running + is_placeholder=True
        today = datetime.datetime.now(rc.CST).date()
        yesterday = today - datetime.timedelta(days=1)
        conv_same = "hook-same-0001"
        tp_same = self._make_agy_transcript(conv_same, [
            {"type": "USER_INPUT", "step_index": 0, "created_at": f"{today.isoformat()}T01:00:00Z", "content": "首轮问题"},
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": f"{today.isoformat()}T01:01:00Z",
             "content": "首轮回答", "input_tokens": 500, "output_tokens": 100, "cache_read_tokens": 0},
        ])
        # 2. 昨日会话今日追问 -> 仅把今天的新拆天子记录 {sid}_{YYYYMMDD} 标 running
        conv_cross = "hook-cross-0002"
        tp_cross = self._make_agy_transcript(conv_cross, [
            {"type": "USER_INPUT", "step_index": 0, "created_at": f"{yesterday.isoformat()}T01:00:00Z", "content": "昨日问题"},
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": f"{yesterday.isoformat()}T01:01:00Z",
             "content": "昨日回答", "input_tokens": 800, "output_tokens": 200, "cache_read_tokens": 0},
        ])
        calls = []

        def fake_api_post(server_url, path, body, token=None, timeout=30):
            calls.append((path, body))
            return {"success": True, "inserted": 0, "updated": 1, "skipped": 0}

        cfg = {"enabled": True, "sync_on_start": True, "sync_on_finish": True, "finish_delay_sec": 0,
               "tools": {"antigravity": True, "claude": True, "codex": True, "grok": True}}
        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", self.tmp)), \
             mock.patch.object(rc, "api_post", side_effect=fake_api_post), \
             mock.patch.object(rc, "get_dynamic_pricing", return_value={}), \
             mock.patch.object(rc, "log_hook_event"):
            rc.execute_hook_sync("antigravity", "start", {
                "conversationId": conv_same, "transcriptPath": tp_same, "lastUserInput": "继续追问",
            }, server_url="http://mock", device="7900X", cfg=cfg, token="tok")
            t1 = calls[-1][1]["tasks"][0]
            self.assertEqual(t1["session_id"], conv_same)
            self.assertEqual(t1["status"], "running")
            self.assertEqual(t1["total_tokens"], 600)
            self.assertTrue(t1["is_placeholder"])

            rc.execute_hook_sync("antigravity", "start", {
                "conversationId": conv_cross, "transcriptPath": tp_cross, "lastUserInput": "第二天续问",
            }, server_url="http://mock", device="7900X", cfg=cfg, token="tok")
            t2 = calls[-1][1]["tasks"][0]
            self.assertEqual(t2["session_id"], f"{conv_cross}_{today.strftime('%Y%m%d')}")
            self.assertEqual(t2["task_date"], today.isoformat())
            self.assertEqual(t2["status"], "running")
            self.assertEqual(t2["total_tokens"], 0)

    def test_fully_idle_gate_placeholder_model_and_rollback_reconcile(self):
        cfg = {"enabled": True, "sync_on_start": True, "sync_on_finish": True, "finish_delay_sec": 0,
               "tools": {"antigravity": True, "claude": True, "codex": True, "grok": True}}
        # 1. Antigravity 子代理状态机：
        #    (a) 子代理运行中时父会话 Stop(fullyIdle=False) 应保持进行中（subagent_running）
        #    (b) 子代理结束后自动代为将此前挂起等待的父会话收敛为 completed
        #    (c) 父会话带空闲子代理（无 running_subagents）收到 Stop(fullyIdle=False) 仍应正常 completed
        parent_id = "parent-sub-001"
        sub_id = "child-sub-002"
        tp_parent = self._make_agy_transcript(parent_id, [
            {"type": "USER_INPUT", "step_index": 0, "created_at": "2026-12-19T01:00:00Z", "content": "派发子代理"},
            {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-12-19T01:01:00Z",
             "content": "子代理已返回结论", "input_tokens": 600, "output_tokens": 120, "cache_read_tokens": 0},
        ])
        sub_meta_dir = Path(self.tmp) / ".gemini" / "antigravity" / "brain" / parent_id / ".system_generated" / "subagents"
        sub_meta_dir.mkdir(parents=True, exist_ok=True)
        (sub_meta_dir / f"{sub_id}.json").write_text(json.dumps({"conversationId": sub_id, "spawnStepIndex": 1}), encoding="utf-8")
        tp_sub = self._make_agy_transcript(sub_id, [
            {"type": "PLANNER_RESPONSE", "step_index": 0, "created_at": "2026-12-19T01:00:30Z",
             "content": "子代理调研完毕", "input_tokens": 200, "output_tokens": 50, "cache_read_tokens": 0},
        ])

        post_calls = []
        with mock.patch.object(os.path, "expanduser", lambda p: p.replace("~", self.tmp)), \
             mock.patch.object(rc, "api_post", side_effect=lambda u, p, b, t=None, timeout=20: (post_calls.append((p, b)), {"success": True, "inserted": 0, "updated": 1, "skipped": 0})[1]), \
             mock.patch.object(rc, "get_dynamic_pricing", return_value={}), \
             mock.patch.object(rc, "log_hook_event"):
            # 子代理启动登记
            r_sub_start = rc.execute_hook_sync("antigravity", "start", {"conversationId": sub_id, "transcriptPath": tp_sub},
                                               server_url="http://mock", device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r_sub_start["reason"], "subagent")
            # 父会话在子代理运行期间 Stop(fullyIdle=False) -> 保持进行中不提前完成
            r_defer = rc.execute_hook_sync("antigravity", "finish", {
                "conversationId": parent_id, "transcriptPath": tp_parent, "fullyIdle": False, "terminationReason": "NO_TOOL_CALL"
            }, server_url="http://mock", device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r_defer["reason"], "subagent_running")
            self.assertEqual(len(post_calls), 0)
            # 子代理 finish -> 自动收敛挂起的父会话为 completed
            r_sub_end = rc.execute_hook_sync("antigravity", "finish", {"conversationId": sub_id, "transcriptPath": tp_sub},
                                             server_url="http://mock", device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r_sub_end["action"], "reported_finish")
            self.assertEqual(len(post_calls), 1)
            self.assertEqual(post_calls[0][1]["tasks"][0]["status"], "completed")
            # 子代理已空闲时父会话再次 Stop(fullyIdle=False) -> 直接正常 completed（不会卡住进行中）
            # 即使 start 后台 worker 稍晚执行，因使用原始 _event_ts 也不会被误判为已续跑
            t0 = rc.time.time()
            rc._record_agy_session_start(parent_id, now_ts=t0)
            r_idle_done = rc.execute_hook_sync("antigravity", "finish", {
                "conversationId": parent_id, "transcriptPath": tp_parent, "fullyIdle": False,
                "terminationReason": "NO_TOOL_CALL", "_event_ts": t0 + 0.5,
            }, server_url="http://mock", device="7900X", cfg=cfg, token="tok")
            self.assertEqual(r_idle_done["action"], "reported_finish")
            self.assertEqual(len(post_calls), 2)

        # 2. 占位阶段解析 gemini-4-neon-xhigh 应读取本地缓存返回友好模型名且不联网
        cache_p = Path(self.tmp) / "pricing_cache.json"
        cache_p.write_text(json.dumps({
            "schema_version": rc.PRICING_CACHE_SCHEMA_VERSION,
            "updated_at": 1000,
            "source": "models.dev",
            "models": {"gemini-4-neon": {"name": "Gemini 4 Neon", "pricing": [3, 3, 3, 0.15, 15]}},
        }), encoding="utf-8")
        old_dyn = rc._DYNAMIC_PRICING
        try:
            rc._DYNAMIC_PRICING = None
            with mock.patch.object(rc, "PRICING_CACHE_FILE", cache_p), \
                 mock.patch.object(rc, "fetch_remote_pricing", side_effect=AssertionError("不应在 start 阶段联网")):
                self.assertEqual(
                    rc._resolve_placeholder_model_name("antigravity", "gemini-4-neon-xhigh", "sid-x"),
                    "Gemini 4 Neon",
                )
        finally:
            rc._DYNAMIC_PRICING = old_dyn

        # 3. 回滚为空的 Antigravity 会话（steps 表 0 行）或已被删除的会话应被自动对账清理
        conv_root = os.path.join(self.tmp, ".gemini", "antigravity", "conversations")
        os.makedirs(conv_root, exist_ok=True)
        import sqlite3
        dbp = os.path.join(conv_root, "rolled-back-001.db")
        conn = sqlite3.connect(dbp)
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
        conn.commit()
        conn.close()

        rc._save_hook_active({"placeholders": {
            "rolled-back-001": {"ts": rc.time.time() - 30},
            "deleted-conv-002": {"ts": rc.time.time() - 30},
        }, "sessions": {}})
        cancel_calls = []
        with mock.patch.object(rc, "api_post", side_effect=lambda u, p, b, t=None, timeout=10: (cancel_calls.append((p, b)), {"deleted": 1, "completed": 0})[1]), \
             mock.patch.object(rc, "log_hook_event"):
            rc._reconcile_agy_placeholders("other-sid", "http://mock", "tok", "2026-12-19T08:00:00Z", conv_root=conv_root)
        self.assertEqual({c[1]["session_id"] for c in cancel_calls}, {"rolled-back-001", "deleted-conv-002"})
        self.assertNotIn("rolled-back-001", rc._load_hook_active()["placeholders"])
        self.assertNotIn("deleted-conv-002", rc._load_hook_active()["placeholders"])

    def test_idle_session_reconcile_via_conversation_summaries(self):
        import sqlite3

        ide_base = os.path.join(self.tmp, "ide-agy")
        cli_base = os.path.join(self.tmp, "cli-agy")
        for base in (ide_base, cli_base):
            os.makedirs(os.path.join(base, "conversations"), exist_ok=True)
            os.makedirs(os.path.join(base, "brain"), exist_ok=True)
            conn = sqlite3.connect(os.path.join(base, "conversation_summaries.db"))
            conn.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT PRIMARY KEY, title TEXT DEFAULT '', status TEXT DEFAULT '', not_fully_idle INTEGER DEFAULT 0)"
            )
            conn.commit()
            conn.close()

        def set_summary(base, cid, status, not_idle):
            conn = sqlite3.connect(os.path.join(base, "conversation_summaries.db"))
            conn.execute(
                "INSERT OR REPLACE INTO conversation_summaries (conversation_id, status, not_fully_idle) VALUES (?, ?, ?)",
                (cid, status, not_idle),
            )
            conn.commit()
            conn.close()

        # 构造各种边界会话
        set_summary(cli_base, "idle-with-reply", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(ide_base, "idle-with-reply", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(cli_base, "idle-empty", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(cli_base, "still-running", "CASCADE_RUN_STATUS_RUNNING", 1)
        set_summary(ide_base, "conflict-running", "CASCADE_RUN_STATUS_RUNNING", 1)
        set_summary(cli_base, "conflict-running", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(cli_base, "legacy-empty-status", "", 0)
        set_summary(ide_base, "too-fresh", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(ide_base, "with-subagent", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(ide_base, "already-settled", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(ide_base, "old-no-flag", "CASCADE_RUN_STATUS_IDLE", 0)
        set_summary(ide_base, "fail-retry", "CASCADE_RUN_STATUS_IDLE", 0)

        now_ts = rc.time.time()
        rc._save_hook_active({
            "placeholders": {"idle-empty": {"ts": now_ts - 60}},
            "sessions": {
                "idle-with-reply": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": True},
                "idle-empty": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": True},
                "still-running": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": True},
                "conflict-running": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": True},
                "legacy-empty-status": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": True},
                "too-fresh": {"last_start": now_ts - 3, "running_subagents": {}, "need_reconcile": True},
                "with-subagent": {"last_start": now_ts - 60, "running_subagents": {"sub-1": now_ts - 30}, "need_reconcile": True},
                "already-settled": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": False},
                "old-no-flag": {"last_start": now_ts - 60, "running_subagents": {}},
                "fail-retry": {"last_start": now_ts - 60, "running_subagents": {}, "need_reconcile": True},
            },
        })

        # 为 idle-empty 留一个非空 brain 目录防止被当成“已删除空占位”，验证其走 IDLE 空占位清理且不重复上报
        os.makedirs(os.path.join(cli_base, "brain", "idle-empty"), exist_ok=True)
        calls = []

        def fake_collect(source, sid, device, tp=None):
            if sid == "idle-with-reply":
                return [{"source": "antigravity", "session_id": sid, "task_date": "2026-12-19", "total_tokens": 100}]
            if sid == "fail-retry":
                return [{"source": "antigravity", "session_id": sid, "task_date": "2026-12-19", "total_tokens": 50}]
            return []

        def fake_post(url, path, body, tok=None, timeout=10):
            calls.append((path, body))
            if path == "/tasks/report" and body["tasks"][0]["session_id"] == "fail-retry":
                raise RuntimeError("HTTP 500")
            return {"inserted": 0, "updated": 1, "skipped": 0, "deleted": 1, "completed": 0}

        with mock.patch.object(rc, "AGY_ROOTS", (ide_base, cli_base)), \
             mock.patch.object(rc, "collect_single_session_tasks", side_effect=fake_collect), \
             mock.patch.object(rc, "api_post", side_effect=fake_post), \
             mock.patch.object(rc, "log_hook_event"):
            rc._reconcile_agy_placeholders(
                "current-sid", "http://mock", "tok", "2026-12-19T09:30:00Z",
                conv_root=os.path.join(ide_base, "conversations"),
                brain_root=os.path.join(ide_base, "brain"),
                device="7900X",
                scan_all_roots=True,
            )

        reported = [b["tasks"][0] for p, b in calls if p == "/tasks/report"]
        cancelled = [b["session_id"] for p, b in calls if p == "/tasks/cancel-placeholder"]
        self.assertEqual([t["session_id"] for t in reported], ["idle-with-reply", "fail-retry"])
        self.assertEqual(reported[0]["status"], "completed")
        self.assertFalse(reported[0]["is_placeholder"])
        self.assertEqual(cancelled, ["idle-empty"])

        st = rc._load_hook_active()
        self.assertFalse(st["sessions"]["idle-with-reply"]["need_reconcile"])
        self.assertFalse(st["sessions"]["idle-empty"]["need_reconcile"])
        self.assertNotIn("idle-empty", st["placeholders"])
        # 应保留待对账状态的会话
        for sid in ("still-running", "conflict-running", "legacy-empty-status", "too-fresh", "with-subagent", "fail-retry"):
            self.assertTrue(st["sessions"][sid]["need_reconcile"], f"{sid} should remain need_reconcile")

    def test_need_reconcile_lifecycle_and_start_race(self):
        t0 = rc.time.time()
        rc._record_agy_session_start("sid-life", now_ts=t0)
        self.assertTrue(rc._load_hook_active()["sessions"]["sid-life"]["need_reconcile"])
        # 旧的 stop_ts 不得清掉更新一轮 start 置上的标记
        rc._mark_agy_session_settled("sid-life", max_start_ts=t0 - 1.0)
        self.assertTrue(rc._load_hook_active()["sessions"]["sid-life"]["need_reconcile"])
        # 等于/晚于 last_start 时才清除标记，且保留 last_start
        rc._mark_agy_session_settled("sid-life", max_start_ts=t0)
        rec = rc._load_hook_active()["sessions"]["sid-life"]
        self.assertFalse(rec["need_reconcile"])
        self.assertEqual(rec["last_start"], t0)

    def test_version_helium_name_and_worker_error_sid(self):
        import io
        import urllib.error
        expected = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(rc.APP_VERSION, expected)

        # 动态价格表名为 "Gemini Helium" 时，因 static_hit 命中 gemini-4-helium，应稳定展示为 "Gemini 4 Helium"
        with mock.patch.object(rc, "get_dynamic_pricing", return_value={
            "gemini-4-helium": {"name": "Gemini Helium", "has_name": True, "pricing": [1.5, 1.5, 1.5, 0.075, 7.5]},
        }), mock.patch.object(rc, "load_custom_pricing", return_value={}):
            name, price, _ = rc.lookup_model("gemini-4-helium")
            self.assertEqual(name, "Gemini 4 Helium")
            self.assertEqual(price, (1.5, 1.5, 1.5, 0.075, 7.5))

        # Hook worker HTTP 错误日志应携带 session_id 前 8 位
        pf = Path(self.tmp) / "hook_err.json"
        pf.write_text(json.dumps({"conversationId": "1c98e805-709c-42b7-8f17-795c05da0328"}), encoding="utf-8")
        logged = []
        http_err = urllib.error.HTTPError("http://mock", 500, "Internal Server Error", {}, io.BytesIO(b"boom"))
        with mock.patch.object(rc, "execute_hook_sync", side_effect=http_err), \
             mock.patch.object(rc, "log_hook_event", side_effect=logged.append):
            rc.run_hook_worker_cli("antigravity", "finish", str(pf))
        self.assertEqual(len(logged), 1)
        self.assertIn("1c98e805", logged[0])
        self.assertIn("HTTP 500", logged[0])

        # gemini-helium（Google 官方短 ID）也应统一映射为 "Gemini 4 Helium"
        with mock.patch.object(rc, "get_dynamic_pricing", return_value={
            "gemini-helium": {"name": "Gemini Helium", "has_name": True, "pricing": [1.5, 1.5, 1.5, 0.075, 7.5]},
        }), mock.patch.object(rc, "load_custom_pricing", return_value={}):
            self.assertEqual(rc.lookup_model("gemini-helium")[0], "Gemini 4 Helium")

    def test_reconcile_own_event_time_resume_guard_and_cross_root_brain(self):
        import sqlite3

        ide_base = os.path.join(self.tmp, "r-ide")
        cli_base = os.path.join(self.tmp, "r-cli")
        for base in (ide_base, cli_base):
            os.makedirs(os.path.join(base, "conversations"), exist_ok=True)
            os.makedirs(os.path.join(base, "brain"), exist_ok=True)
            conn = sqlite3.connect(os.path.join(base, "conversation_summaries.db"))
            conn.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT PRIMARY KEY, status TEXT DEFAULT '', not_fully_idle INTEGER DEFAULT 0, "
                "last_modified_time TEXT DEFAULT '')"
            )
            conn.commit()
            conn.close()

        # 1. 跨根目录边界：A 根目录有 0 行空 db，B 根目录存在 brain 目录但无 .db -> 保守返回 False；
        #    仅同根目录既有空 db 又有 brain 目录（回滚） -> 仍返回 True
        empty_db = os.path.join(ide_base, "conversations", "cross-001.db")
        conn = sqlite3.connect(empty_db)
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()
        os.makedirs(os.path.join(cli_base, "brain", "cross-001"), exist_ok=True)
        with mock.patch.object(rc, "AGY_ROOTS", (ide_base, cli_base)):
            roots = rc._collect_agy_reconcile_roots(
                conv_root=os.path.join(ide_base, "conversations"),
                brain_root=os.path.join(ide_base, "brain"),
                scan_all_roots=True,
            )
            self.assertFalse(rc._is_agy_rolled_back_empty_in_roots("cross-001", roots, age_sec=30))
            os.rmdir(os.path.join(cli_base, "brain", "cross-001"))
            os.makedirs(os.path.join(ide_base, "brain", "cross-001"), exist_ok=True)
            self.assertTrue(rc._is_agy_rolled_back_empty_in_roots("cross-001", roots, age_sec=30))

        # 2. 对账补报应使用目标会话自身时间戳（max(last_modified_time, last_start)），而非触发会话 event_iso；
        #    且采集期间若目标会话 last_start 变大（续跑），POST 前复查应跳过上报
        now_ts = rc.time.time()
        mod_ts = int(now_ts - 100)
        mod_iso = rc.datetime.datetime.fromtimestamp(mod_ts, tz=rc.datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.1234567+00:00")
        for sid in ("own-time-sid", "resumed-mid-sid"):
            conn = sqlite3.connect(os.path.join(cli_base, "conversation_summaries.db"))
            conn.execute(
                "INSERT OR REPLACE INTO conversation_summaries VALUES (?, 'CASCADE_RUN_STATUS_IDLE', 0, ?)",
                (sid, mod_iso),
            )
            conn.commit()
            conn.close()

        rc._save_hook_active({
            "placeholders": {},
            "sessions": {
                "own-time-sid": {"last_start": now_ts - 120, "running_subagents": {}, "need_reconcile": True},
                "resumed-mid-sid": {"last_start": now_ts - 120, "running_subagents": {}, "need_reconcile": True},
            },
        })
        trigger_iso = "2026-12-19T23:59:59+00:00"
        calls = []

        def fake_collect(source, sid, device, tp=None):
            if sid == "resumed-mid-sid":
                # 模拟采集期间会话被用户续跑
                rc._record_agy_session_start("resumed-mid-sid", now_ts=now_ts - 5)
            return [{"source": "antigravity", "session_id": sid, "task_date": "2026-12-19", "total_tokens": 100}]

        with mock.patch.object(rc, "AGY_ROOTS", (ide_base, cli_base)), \
             mock.patch.object(rc, "collect_single_session_tasks", side_effect=fake_collect), \
             mock.patch.object(rc, "api_post", side_effect=lambda u, p, b, t=None, timeout=10: (calls.append((p, b)), {"inserted": 0, "updated": 1, "skipped": 0})[1]), \
             mock.patch.object(rc, "log_hook_event"):
            rc._reconcile_agy_placeholders(
                "trigger-sid", "http://mock", "tok", trigger_iso,
                conv_root=os.path.join(ide_base, "conversations"),
                brain_root=os.path.join(ide_base, "brain"),
                device="7900X",
                scan_all_roots=True,
            )

        self.assertEqual(len(calls), 1)
        reported = calls[0][1]["tasks"][0]
        self.assertEqual(reported["session_id"], "own-time-sid")
        self.assertNotEqual(reported["event_time"], trigger_iso)
        self.assertAlmostEqual(rc._parse_utc_ts(reported["event_time"]), mod_ts + 0.123456, places=3)
        st = rc._load_hook_active()
        self.assertFalse(st["sessions"]["own-time-sid"]["need_reconcile"])
        self.assertTrue(st["sessions"]["resumed-mid-sid"]["need_reconcile"])

    def test_last_model_and_reasoning_effort_across_sources(self):
        self.assertEqual(rc._split_model_and_effort("gemini-4-neon-xhigh"), ("gemini-4-neon", "xhigh"))
        self.assertEqual(rc._split_model_and_effort("gemini-4-helium", "high"), ("gemini-helium", "high"))
        self.assertEqual(rc._split_model_and_effort("Gemini Helium (XHigh)"), ("gemini-helium", "xhigh"))
        self.assertEqual(rc._split_model_and_effort("Claude Opus 5.5 (Max)"), ("claude-opus-5-5", "max"))
        self.assertEqual(rc._split_model_and_effort("Gemini 4 Neon (Extra High)"), ("gemini-4-neon", "xhigh"))
        self.assertEqual(rc._split_model_and_effort("qwen3.8-max"), ("qwen3.8-max", ""))
        self.assertEqual(rc._split_model_and_effort("claude-sonnet-5-5-high"), ("claude-sonnet-5-5", "high"))

        # Antigravity：前两轮 neon-high，最后一轮切到 helium-xhigh；model_name 保持多数投票，last_model/effort 取最后一次
        agy_dir = os.path.join(self.tmp, "agy_eff")
        conv_id = "agy-eff-conv-0001"
        log_dir = os.path.join(agy_dir, "brain", conv_id, ".system_generated", "logs")
        os.makedirs(log_dir, exist_ok=True)
        os.makedirs(os.path.join(agy_dir, "conversations"), exist_ok=True)
        tp = os.path.join(log_dir, "transcript_full.jsonl")
        rows = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-21T02:00:00Z", "content": "问题1"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T02:00:05Z", "model": "gemini-4-neon-high", "content": "答1", "input_tokens": 100, "output_tokens": 20},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T02:01:05Z", "model": "gemini-4-neon-high", "content": "答2", "input_tokens": 100, "output_tokens": 20},
            {"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-21T02:02:00Z", "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from Gemini 4 Neon (High) to Gemini Helium (XHigh).</USER_SETTINGS_CHANGE>继续"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T02:02:05Z", "model": "gemini-4-helium-xhigh", "content": "答3", "input_tokens": 120, "output_tokens": 30},
        ]
        with open(tp, "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        agy_tasks = rc._parse_agy_conversation(tp, os.path.join(agy_dir, "brain"), os.path.join(agy_dir, "conversations"), conv_id, "M4", {})
        self.assertEqual(len(agy_tasks), 1)
        self.assertEqual(agy_tasks[0]["model_name"], "Gemini 4 Neon")
        self.assertEqual(agy_tasks[0]["last_model"], "gemini-helium")
        self.assertEqual(agy_tasks[0]["reasoning_effort"], "xhigh")

        # Claude：读取 assistant 顶层 effort 与 message.model
        claude_path = os.path.join(self.tmp, "proj-claude", "claude-eff-0001.jsonl")
        os.makedirs(os.path.dirname(claude_path), exist_ok=True)
        c_rows = [
            {"type": "user", "timestamp": "2026-12-21T03:00:00Z", "cwd": "/tmp/demo", "message": {"role": "user", "content": "修 bug"}},
            {"type": "assistant", "effort": "medium", "timestamp": "2026-12-21T03:00:05Z", "message": {"id": "m1", "model": "claude-fable-5-2", "role": "assistant", "content": [{"type": "text", "text": "好了"}], "usage": {"input_tokens": 50, "output_tokens": 20}}},
            {"type": "assistant", "effort": "max", "timestamp": "2026-12-21T03:01:05Z", "message": {"id": "m2", "model": "claude-opus-5-5", "role": "assistant", "content": [{"type": "text", "text": "复核好了"}], "usage": {"input_tokens": 60, "output_tokens": 25}}},
        ]
        with open(claude_path, "w", encoding="utf-8") as f:
            for row in c_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        claude_tasks = rc._parse_claude_file(claude_path, "M4", set())
        self.assertEqual(len(claude_tasks), 1)
        self.assertEqual(claude_tasks[0]["last_model"], "claude-opus-5-5")
        self.assertEqual(claude_tasks[0]["reasoning_effort"], "max")

        # Codex：从 turn_context 读取最后的 model 与 effort
        codex_path = os.path.join(self.tmp, "rollout-2026-12-21T10-00-00-codex-eff-0001.jsonl")
        x_rows = [
            {"timestamp": "2026-12-21T02:00:00Z", "type": "session_meta", "payload": {"id": "codex-eff-0001", "cwd": "/tmp/cx", "thread_source": "user"}},
            {"timestamp": "2026-12-21T02:00:01Z", "type": "turn_context", "payload": {"turn_id": "t1", "model": "gpt-6.3-astra", "effort": "high"}},
            {"timestamp": "2026-12-21T02:00:02Z", "type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "写单测"}]}}},
            {"timestamp": "2026-12-21T02:00:05Z", "type": "token_usage_record", "payload": {"response_id": "r1", "turn_id": "t1", "usage": {"input_tokens": 100, "output_tokens": 20}}},
            {"timestamp": "2026-12-21T02:01:01Z", "type": "turn_context", "payload": {"turn_id": "t2", "model": "gpt-6.2-sol", "effort": "xhigh"}},
            {"timestamp": "2026-12-21T02:01:05Z", "type": "token_usage_record", "payload": {"response_id": "r2", "turn_id": "t2", "usage": {"input_tokens": 100, "output_tokens": 20}}},
        ]
        with open(codex_path, "w", encoding="utf-8") as f:
            for row in x_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        meta, ft, lt, uq, msgs, mcnt, lm, le = rc._parse_codex_rollout(codex_path, return_last_state=True)
        self.assertEqual(lm, "gpt-6.2-sol")
        self.assertEqual(le, "xhigh")

        # 切到无档位模型（如 Orchestrator）时应清空旧模型残留 cur_effort / last_effort
        conv_orch = "agy-orch-conv-0002"
        orch_log_dir = os.path.join(agy_dir, "brain", conv_orch, ".system_generated", "logs")
        os.makedirs(orch_log_dir, exist_ok=True)
        tp_orch = os.path.join(orch_log_dir, "transcript_full.jsonl")
        orch_rows = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-21T04:00:00Z", "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from None to Gemini 4 Neon (XHigh).</USER_SETTINGS_CHANGE>第一问"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T04:00:05Z", "model": "gemini-4-neon-xhigh", "content": "答1", "input_tokens": 100, "output_tokens": 20},
            {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-21T04:01:00Z", "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from Gemini 4 Neon (XHigh) to Orchestrator (Neon).</USER_SETTINGS_CHANGE>第二问"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T04:01:05Z", "model": "gemini-pro-orchestrator-neon", "content": "答2", "input_tokens": 100, "output_tokens": 20},
        ]
        with open(tp_orch, "w", encoding="utf-8") as f:
            for row in orch_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        orch_tasks = rc._parse_agy_conversation(tp_orch, os.path.join(agy_dir, "brain"), os.path.join(agy_dir, "conversations"), conv_orch, "M4", {})
        self.assertEqual(orch_tasks[0]["last_model"], "gemini-pro-orchestrator-neon")
        self.assertIsNone(orch_tasks[0]["reasoning_effort"])

        # Antigravity CLI 切无档位模型（不写 <USER_SETTINGS_CHANGE>）不应泄漏前序 cur_effort
        conv_cli_sw = "agy-cli-sw-0003"
        sw_log_dir = os.path.join(agy_dir, "brain", conv_cli_sw, ".system_generated", "logs")
        os.makedirs(sw_log_dir, exist_ok=True)
        tp_sw = os.path.join(sw_log_dir, "transcript_full.jsonl")
        sw_rows = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-21T05:00:00Z", "content": "<USER_SETTINGS_CHANGE>The user changed setting `Model Selection` from None to Gemini 4 Neon (XHigh).</USER_SETTINGS_CHANGE>第一问"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T05:00:05Z", "model": "gemini-4-neon", "content": "答1", "input_tokens": 100, "output_tokens": 20},
            {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-21T05:01:00Z", "content": "CLI 直接切无档位模型"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T05:01:05Z", "model": "gemini-pro-orchestrator-neon", "content": "答2", "input_tokens": 100, "output_tokens": 20},
        ]
        with open(tp_sw, "w", encoding="utf-8") as f:
            for row in sw_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        sw_tasks = rc._parse_agy_conversation(tp_sw, os.path.join(agy_dir, "brain"), os.path.join(agy_dir, "conversations"), conv_cli_sw, "M4", {})
        self.assertEqual(sw_tasks[0]["last_model"], "gemini-pro-orchestrator-neon")
        self.assertIsNone(sw_tasks[0]["reasoning_effort"])

        # Codex turn_context 切到无 effort 字段的新模型时清空旧 last_ctx_effort
        codex_sw = os.path.join(self.tmp, "rollout-2026-12-21T11-00-00-codex-sw-0002.jsonl")
        x_sw_rows = [
            {"timestamp": "2026-12-21T03:00:00Z", "type": "session_meta", "payload": {"id": "codex-sw-0002", "cwd": "/tmp/cx", "thread_source": "user"}},
            {"timestamp": "2026-12-21T03:00:01Z", "type": "turn_context", "payload": {"turn_id": "t1", "model": "gpt-6.3-astra", "effort": "high"}},
            {"timestamp": "2026-12-21T03:00:05Z", "type": "token_usage_record", "payload": {"response_id": "r1", "turn_id": "t1", "usage": {"input_tokens": 100, "output_tokens": 20}}},
            {"timestamp": "2026-12-21T03:01:01Z", "type": "turn_context", "payload": {"turn_id": "t2", "model": "gpt-6-luna"}},
            {"timestamp": "2026-12-21T03:01:05Z", "type": "token_usage_record", "payload": {"response_id": "r2", "turn_id": "t2", "usage": {"input_tokens": 100, "output_tokens": 20}}},
        ]
        with open(codex_sw, "w", encoding="utf-8") as f:
            for row in x_sw_rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        _, _, _, _, _, _, lm_sw, le_sw = rc._parse_codex_rollout(codex_sw, return_last_state=True)
        self.assertEqual(lm_sw, "gpt-6-luna")
        self.assertEqual(le_sw, "")
        self.assertEqual(rc._split_model_and_effort("Orchestrator (Neon)"), ("gemini-pro-orchestrator-neon", ""))
        self.assertEqual(rc._split_model_and_effort("Claude Opus 5.5 (High)"), ("claude-opus-5-5", "high"))


if __name__ == "__main__":
    unittest.main()

