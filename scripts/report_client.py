#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 任务与对话流批量上报客户端
自动解析 Antigravity (Gemini)、Claude Code、Codex 与 Grok Build 的本地完整会话轨迹，
提取单条系统出参的精确 Token 组成与价格，一键幂等上报到云端看板服务。

服务地址从环境变量或仓库根目录 .env 读取（见 .env.example），不写进代码。
上报需要登录看板账号，登录后的令牌存在 ~/.config/ai-task-dashboard/auth.json。
"""

import os
import sys
import json
import gzip
import zlib
import glob
import re
import time
import shlex
import shutil
import subprocess
import uuid
import contextlib
import argparse
import datetime
import getpass
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from collections import defaultdict

CST = datetime.timezone(datetime.timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_app_version():
    """读取仓库根目录 VERSION 文件，保持服务端与客户端版本一致"""
    ver_file = REPO_ROOT / 'VERSION'
    if ver_file.is_file():
        ver = ver_file.read_text(encoding='utf-8').strip()
        if ver:
            return ver
    return "0.0.0"


APP_VERSION = _load_app_version()

AUTH_FILE = Path.home() / '.config' / 'ai-task-dashboard' / 'auth.json'
PRICING_CACHE_FILE = Path.home() / '.config' / 'ai-task-dashboard' / 'pricing_cache.json'
CUSTOM_PRICING_FILE = Path.home() / '.config' / 'ai-task-dashboard' / 'custom_pricing.json'
HOOK_CONFIG_FILE = Path.home() / '.config' / 'ai-task-dashboard' / 'hook_config.json'
HOOK_LOG_FILE = Path.home() / '.config' / 'ai-task-dashboard' / 'hook_sync.log'
HOOK_TMP_DIR = Path.home() / '.config' / 'ai-task-dashboard' / 'tmp'
HOOK_LOG_MAX_BYTES = 256 * 1024
HOOK_TOOLS = ("antigravity", "claude", "codex", "grok")
HOOK_MARKER = "report_client.py"
DEFAULT_HOOK_CONFIG = {
    "enabled": True,
    "sync_on_start": True,
    "sync_on_finish": True,
    "finish_delay_sec": 1.5,
    "tools": {
        "antigravity": True,
        "claude": True,
        "codex": True,
        "grok": True,
    },
}
TOKSCALE_MODELS_DEV_CACHE = Path.home() / '.config' / 'tokscale' / 'cache' / 'pricing-models-dev.json'
TOKSCALE_LITELLM_CACHE = Path.home() / '.config' / 'tokscale' / 'cache' / 'pricing-litellm.json'
PRICING_CACHE_TTL_SECONDS = 86400  # 24 小时
PRICING_CACHE_SCHEMA_VERSION = 2
AUTO_REFRESH_COOLDOWN_SECONDS = 300  # 遇到未知模型时，距离上次缓存超过 5 分钟则静默刷新一次 models.dev

# 注入型 user 消息（斜杠命令回显、本地命令输出、后台任务通知等），不算用户提问
INJECTED_PREFIXES = ('<command-', '<local-command-', '<task-notification', '<bash-input', 'Caveat:')

# 定价表：每百万 Tokens 美元价（官方标准价，2026-10-12 核对）
#   Claude: https://platform.claude.com/docs/en/about-claude/pricing
#   Gemini: https://ai.google.dev/gemini-api/docs/pricing （3.8 Flash 为 2026-12-31 前的优惠价）
#   OpenAI: https://developers.openai.com/api/docs/pricing （GPT-5.6 Sol 为促销价，至少到 2026-11-21）
#   xAI:    https://docs.x.ai/docs/models
# 价格元组：input / cache_write_5m / cache_write_1h / cache_read / output
#   OpenAI、xAI、Gemini 不单独收缓存写入费，写入部分按普通输入价计
# 长上下文档 (long_from, 价格元组)：单次请求的提示 Token（含缓存）≥ long_from 时整次请求按该档计价
# 按模型 ID 前缀匹配，长前缀写在前面
MODEL_PRICING = [
    # Claude (Anthropic)
    ("claude-fable-5-1",       "Claude Fable 5.1",       (10.00, 12.50, 20.00, 0.25, 50.00), None),
    ("claude-fable-5",         "Claude Fable 5",         (10.00, 12.50, 20.00, 1.00, 50.00), None),
    ("claude-opus-5-5",        "Claude Opus 5.5",        (4.00, 5.00, 8.00, 0.20, 20.00), None),
    ("claude-opus-5",          "Claude Opus 5",          (5.00, 6.25, 10.00, 0.50, 25.00), None),
    ("claude-opus-4",          "Claude Opus 4.x",        (5.00, 6.25, 10.00, 0.50, 25.00), None),  # 4.5~4.8；4/4.1 已退役
    ("claude-sonnet-5-5",      "Claude Sonnet 5.5",      (2.00, 2.50, 4.00, 0.10, 10.00), None),
    ("claude-sonnet-5",        "Claude Sonnet 5",        (2.00, 2.50, 4.00, 0.20, 10.00), None),
    ("claude-sonnet-4",        "Claude Sonnet 4.x",      (3.00, 3.75, 6.00, 0.30, 15.00), None),
    ("claude-haiku-5-5",       "Claude Haiku 5.5",       (0.10, 0.125, 0.20, 0.01, 0.50),
     (100_001, (0.50, 0.625, 1.00, 0.05, 2.50))),
    ("claude-haiku-4",         "Claude Haiku 4.5",       (1.00, 1.25, 2.00, 0.10, 5.00), None),

    # Gemini (Google)
    ("gemini-4-neon",          "Gemini 4 Neon",          (3.00, 3.00, 3.00, 0.15, 15.00), None),
    ("gemini-4-hydrogen",      "Gemini 4 Hydrogen",      (1.50, 1.50, 1.50, 0.075, 7.50), None),
    ("gemini-4-helium",        "Gemini 4 Helium",        (1.50, 1.50, 1.50, 0.075, 7.50), None),
    ("gemini-helium",          "Gemini 4 Helium",        (1.50, 1.50, 1.50, 0.075, 7.50), None),
    ("gemini-4-carbon",        "Gemini 4 Carbon",        (4.00, 4.00, 4.00, 0.20, 20.00), None),
    ("gemini-4-argon",         "Gemini 4 Argon",         (4.00, 4.00, 4.00, 0.20, 20.00), None),
    ("gemini-3.8-flash-cyber", "Gemini 3.8 Flash Cyber", (1.50, 1.50, 1.50, 0.15, 7.50), None),
    ("gemini-3.8-flash",       "Gemini 3.8 Flash",       (0.75, 0.75, 0.75, 0.075, 3.75), None),
    ("gemini-3.7-flash",       "Gemini 3.7 Flash",       (0.75, 0.75, 0.75, 0.075, 3.75), None),
    ("gemini-3.6-flash",       "Gemini 3.6 Flash",       (0.75, 0.75, 0.75, 0.075, 3.75), None),
    ("gemini-3.5-flash-lite",  "Gemini 3.5 Flash Lite",  (0.30, 0.30, 0.30, 0.03, 2.50), None),
    ("gemini-3.5-flash",       "Gemini 3.5 Flash",       (1.50, 1.50, 1.50, 0.15, 9.00), None),
    ("gemini-3.1-pro",         "Gemini 3.1 Pro",         (2.00, 2.00, 2.00, 0.20, 12.00), None),
    ("gemini-3.1-flash-lite",  "Gemini 3.1 Flash Lite",  (0.25, 0.25, 0.25, 0.025, 1.50), None),
    ("gemini-3-pro",           "Gemini 3 Pro",           (2.00, 2.00, 2.00, 0.20, 12.00), None),
    ("gemini-3-flash",         "Gemini 3 Flash",         (0.50, 0.50, 0.50, 0.05, 3.00), None),
    ("gemini-2.5-pro",         "Gemini 2.5 Pro",         (1.25, 1.25, 1.25, 0.125, 10.00), None),
    ("gemini-2.5-flash-lite",  "Gemini 2.5 Flash Lite",  (0.10, 0.10, 0.10, 0.01, 0.40), None),
    ("gemini-2.5-flash",       "Gemini 2.5 Flash",       (0.30, 0.30, 0.30, 0.03, 2.50), None),

    # OpenAI (GPT / o 系列)
    ("gpt-6.1-sol",            "GPT-6.1 Sol",            (2.00, 2.00, 2.00, 0.10, 10.00),
     (272_001, (4.00, 4.00, 4.00, 0.20, 15.00))),
    ("gpt-6-astra",            "GPT-6 Astra",            (10.00, 10.00, 10.00, 1.00, 50.00),
     (272_001, (20.00, 20.00, 20.00, 2.00, 75.00))),
    ("gpt-6-sol",              "GPT-6 Sol",              (2.00, 2.00, 2.00, 0.20, 10.00),
     (272_001, (4.00, 4.00, 4.00, 0.40, 15.00))),
    ("gpt-6-luna",             "GPT-6 Luna",             (0.10, 0.10, 0.10, 0.01, 0.50),
     (272_001, (0.20, 0.20, 0.20, 0.02, 0.75))),
    ("gpt-5.6-cyber",          "GPT-5.6 Cyber",          (12.50, 15.625, 15.625, 1.25, 75.00), None),
    ("gpt-5.6-sol",            "GPT-5.6 Sol",            (4.00, 4.00, 4.00, 0.40, 20.00),
     (272_001, (8.00, 8.00, 8.00, 0.80, 30.00))),
    ("gpt-5.6-terra",          "GPT-5.6 Terra",          (2.00, 2.50, 2.50, 0.20, 12.00), None),
    ("gpt-5.6-luna",           "GPT-5.6 Luna",           (0.20, 0.25, 0.25, 0.02, 1.20), None),
    ("gpt-5.6",                "GPT-5.6",                (4.00, 5.00, 5.00, 0.40, 20.00), None),
    ("gpt-5.5-pro",            "GPT-5.5 Pro",            (30.00, 30.00, 30.00, 0.00, 180.00), None),
    ("gpt-5.5-cyber",          "GPT-5.5 Cyber",          (12.50, 12.50, 12.50, 1.25, 75.00), None),
    ("gpt-5.5",                "GPT-5.5",                (5.00, 5.00, 5.00, 0.50, 30.00), None),
    ("gpt-5.4-pro",            "GPT-5.4 Pro",            (30.00, 30.00, 30.00, 0.00, 180.00), None),
    ("gpt-5.4-mini",           "GPT-5.4 Mini",           (0.75, 0.75, 0.75, 0.075, 4.50), None),
    ("gpt-5.4-nano",           "GPT-5.4 Nano",           (0.20, 0.20, 0.20, 0.02, 1.25), None),
    ("gpt-5.4",                "GPT-5.4",                (2.50, 2.50, 2.50, 0.25, 15.00), None),
    ("gpt-5.3",                "GPT-5.3",                (1.75, 1.75, 1.75, 0.175, 14.00), None),
    ("gpt-5.2-pro",            "GPT-5.2 Pro",            (21.00, 21.00, 21.00, 0.00, 168.00), None),
    ("gpt-5.2",                "GPT-5.2",                (1.75, 1.75, 1.75, 0.175, 14.00), None),
    ("gpt-5.1-codex-mini",     "GPT-5.1 Codex Mini",     (0.25, 0.25, 0.25, 0.025, 2.00), None),
    ("gpt-5.1",                "GPT-5.1",                (1.25, 1.25, 1.25, 0.125, 10.00), None),
    ("gpt-5-pro",              "GPT-5 Pro",              (15.00, 15.00, 15.00, 0.00, 120.00), None),
    ("gpt-5-mini",             "GPT-5 Mini",             (0.25, 0.25, 0.25, 0.025, 2.00), None),
    ("gpt-5-nano",             "GPT-5 Nano",             (0.05, 0.05, 0.05, 0.005, 0.40), None),
    ("gpt-5",                  "GPT-5",                  (1.25, 1.25, 1.25, 0.125, 10.00), None),
    ("gpt-4.1-mini",           "GPT-4.1 Mini",           (0.40, 0.40, 0.40, 0.10, 1.60), None),
    ("gpt-4.1-nano",           "GPT-4.1 Nano",           (0.10, 0.10, 0.10, 0.025, 0.40), None),
    ("gpt-4.1",                "GPT-4.1",                (2.00, 2.00, 2.00, 0.50, 8.00), None),
    ("gpt-4o-mini",            "GPT-4o Mini",            (0.15, 0.15, 0.15, 0.075, 0.60), None),
    ("gpt-4o",                 "GPT-4o",                 (2.50, 2.50, 2.50, 1.25, 10.00), None),
    ("gpt-oss-120b",           "GPT-OSS 120B",           (0.15, 0.15, 0.15, 0.075, 0.60), None),
    ("o4-mini",                "o4-mini",                (1.10, 1.10, 1.10, 0.275, 4.40), None),
    ("o3-pro",                 "o3-pro",                 (20.00, 20.00, 20.00, 0.00, 80.00), None),
    ("o3-mini",                "o3-mini",                (1.10, 1.10, 1.10, 0.55, 4.40), None),
    ("o3",                     "o3",                     (2.00, 2.00, 2.00, 0.50, 8.00), None),
    ("o1-pro",                 "o1-pro",                 (150.00, 150.00, 150.00, 0.00, 600.00), None),
    ("o1",                     "o1",                     (15.00, 15.00, 15.00, 7.50, 60.00), None),

    # xAI (Grok)
    ("grok-4.7",               "Grok 4.7",               (2.00, 2.00, 2.00, 0.50, 6.00), None),
    ("grok-4.6",               "Grok 4.6",               (2.00, 2.00, 2.00, 0.50, 6.00), None),
    ("grok-4.5",               "Grok 4.5",               (2.00, 2.00, 2.00, 0.30, 6.00), None),
    ("grok-4.3",               "Grok 4.3",               (1.25, 1.25, 1.25, 0.20, 2.50), None),
    ("grok-4.20",              "Grok 4.20",              (1.25, 1.25, 1.25, 0.20, 2.50), None),
    ("grok-4",                 "Grok 4",                 (3.00, 3.00, 3.00, 0.75, 15.00), None),
    ("grok-3",                 "Grok 3",                 (3.00, 3.00, 3.00, 0.75, 15.00), None),
    ("grok-code-fast",         "Grok Code Fast",         (0.20, 0.20, 0.20, 0.02, 1.50), None),

    # DeepSeek
    ("deepseek-v4.1-flash",    "DeepSeek V4.1 Flash",    (0.15, 0.15, 0.15, 0.003, 0.60), None),
    ("deepseek-v4-pro",        "DeepSeek V4 Pro",        (1.32, 1.32, 1.32, 0.044, 3.96), None),
    ("deepseek-v4-flash",      "DeepSeek V4 Flash",      (0.30, 0.30, 0.30, 0.006, 1.20), None),
    ("deepseek-flash",         "DeepSeek V4 Flash",      (0.30, 0.30, 0.30, 0.006, 1.20), None),
    ("deepseek-v3.2",          "DeepSeek V3.2",          (0.259, 0.259, 0.259, 0.14, 0.80), None),
    ("deepseek-r1",            "DeepSeek R1",            (0.70, 0.70, 0.70, 0.00, 2.50), None),
    ("deepseek-reasoner",      "DeepSeek Reasoner",      (0.28, 0.28, 0.28, 0.028, 0.42), None),
    ("deepseek-chat",          "DeepSeek Chat",          (0.28, 0.28, 0.28, 0.028, 0.42), None),

    # GLM / Kimi / Qwen / MiniMax
    ("glm-5.3-prime",          "GLM-5.3 Prime",          (2.80, 2.80, 2.80, 0.56, 8.80), None),
    ("glm-5.3-flashx",         "GLM-5.3 FlashX",         (0.37, 0.37, 0.37, 0.09, 1.25), None),
    ("glm-5.3-flash",          "GLM-5.3 Flash",          (0.15, 0.15, 0.15, 0.03, 0.50), None),
    ("glm-5.3",                "GLM-5.3",                (1.40, 1.40, 1.40, 0.26, 4.40), None),
    ("glm-5.2",                "GLM-5.2",                (1.40, 1.40, 1.40, 0.26, 4.40), None),
    ("glm-5.1",                "GLM-5.1",                (1.40, 1.40, 1.40, 0.26, 4.40), None),
    ("glm-5-turbo",            "GLM-5 Turbo",            (1.20, 1.20, 1.20, 0.24, 4.00), None),
    ("glm-5",                  "GLM-5",                  (1.00, 1.00, 1.00, 0.20, 3.20), None),
    ("glm-4.7",                "GLM-4.7",                (0.60, 0.60, 0.60, 0.11, 2.20), None),
    ("glm-4.6",                "GLM-4.6",                (0.60, 0.60, 0.60, 0.11, 2.20), None),
    ("glm-4.5",                "GLM-4.5",                (0.60, 0.60, 0.60, 0.11, 2.20), None),
    ("kimi-k3",                "Kimi K3",                (3.00, 3.00, 3.00, 0.30, 15.00), None),
    ("kimi-k2.7",              "Kimi K2.7",              (0.95, 0.95, 0.95, 0.19, 4.00), None),
    ("kimi-k2.6",              "Kimi K2.6",              (0.95, 0.95, 0.95, 0.16, 4.00), None),
    ("kimi-k2.5",              "Kimi K2.5",              (0.50, 0.50, 0.50, 0.15, 2.50), None),
    ("kimi-k2",                "Kimi K2",                (0.57, 0.57, 0.57, 0.00, 2.30), None),
    ("qwen3.8-max-prime",      "Qwen 3.8 Max Prime",     (4.00, 4.00, 4.00, 0.50, 12.00), None),
    ("qwen3.8-max",            "Qwen 3.8 Max",           (2.00, 2.50, 2.50, 0.25, 6.00), None),
    ("qwen3.8-flash",          "Qwen 3.8 Flash",         (0.15, 0.20, 0.20, 0.016, 0.47), None),
    ("qwen3.7-max",            "Qwen 3.7 Max",           (1.475, 1.8438, 1.8438, 0.295, 4.425), None),
    ("qwen3.7-plus",           "Qwen 3.7 Plus",          (0.32, 0.40, 0.40, 0.064, 1.28), None),
    ("qwen3.7-flash",          "Qwen 3.7 Flash",         (0.03, 0.038, 0.038, 0.006, 0.13), None),
    ("qwen3.6-plus",           "Qwen 3.6 Plus",          (0.325, 0.4062, 0.4062, 0.00, 1.95), None),
    ("qwen3.6-flash",          "Qwen 3.6 Flash",         (0.1875, 0.2344, 0.2344, 0.00, 1.125), None),
    ("qwen3.5-plus",           "Qwen 3.5 Plus",          (0.30, 0.375, 0.375, 0.00, 1.80), None),
    ("qwen3-coder-plus",       "Qwen3 Coder Plus",       (1.00, 1.00, 1.00, 0.00, 5.00), None),
    ("qwen3-coder-flash",      "Qwen3 Coder Flash",      (0.195, 0.2437, 0.2437, 0.039, 0.975), None),
    ("qwen3-coder",            "Qwen3 Coder",            (0.30, 0.30, 0.30, 0.10, 1.00), None),
    ("minimax-m2.5",           "MiniMax M2.5",           (0.30, 0.375, 0.375, 0.03, 1.20), None),
    ("minimax-m2.1",           "MiniMax M2.1",           (0.30, 0.375, 0.375, 0.03, 1.20), None),
]
AGY_MODEL_ID = "gemini-3.8-flash"

_unknown_models = set()
_DYNAMIC_PRICING = None
_PRICING_CACHE_UPDATED_AT = 0.0
_AUTO_REFRESH_TRIED = False
_CUSTOM_PRICING_CACHE = None  # (path_str, mtime_ns, data)

# 已知常见变体后缀（剥离后尝试匹配基础模型定价）
_VARIANT_SUFFIX_RE = re.compile(
    r"(?:-(?:xhigh|high|medium|low|minimal|none|thinking|build|fast|preview|latest|exp|trial|n|c|\d{8}))+$"
)


def _match_model_key(mid, keys):
    """按精确匹配 -> 剥离变体后缀精确匹配 -> 严格词边界最长前缀匹配查找模型键"""
    if mid in keys:
        return mid
    stripped = _VARIANT_SUFFIX_RE.sub("", mid)
    if stripped and stripped != mid and stripped in keys:
        return stripped
    for k in sorted(keys, key=len, reverse=True):
        if mid == k or (mid.startswith(k) and len(mid) > len(k) and mid[len(k)] in "-._@:"):
            return k
    return None


def _build_pricing_tuple(clean_id, p_in, p_out, p_cr=0.0, p_cw=None):
    """构造标准 5 元价格列表 [in, cw5m, cw1h, cr, out]"""
    p_cr = float(p_cr or 0.0)
    p_in = float(p_in)
    p_out = float(p_out)
    if 'claude' in clean_id:
        p_cw5m = float(p_cw) if p_cw is not None else round(p_in * 1.25, 4)
        p_cw1h = round(p_in * 2.0, 4)
    else:
        cw = float(p_cw) if p_cw is not None else p_in
        p_cw5m = cw
        p_cw1h = cw
    return [p_in, p_cw5m, p_cw1h, p_cr, p_out]


def _extract_models_dev_long_tier(clean_id, cost):
    """解析 models.dev cost.tiers（优先）或 cost.context_over_200k 长上下文档"""
    tiers = cost.get('tiers')
    best = None  # (size, tier_cost_dict)
    if isinstance(tiers, list):
        for t in tiers:
            if not isinstance(t, dict):
                continue
            meta = t.get('tier')
            if not isinstance(meta, dict) or meta.get('type') != 'context':
                continue
            size = meta.get('size')
            if isinstance(size, (int, float)) and size > 0 and t.get('input') is not None and t.get('output') is not None:
                if best is None or size < best[0]:
                    best = (int(size), t)
    if best is None and isinstance(cost.get('context_over_200k'), dict):
        c200 = cost['context_over_200k']
        if c200.get('input') is not None and c200.get('output') is not None:
            best = (200_000, c200)
    if best is None:
        return None
    size, tc = best
    t_pricing = _build_pricing_tuple(
        clean_id,
        tc['input'],
        tc['output'],
        tc.get('cache_read') or 0.0,
        tc.get('cache_write'),
    )
    return [size + 1, t_pricing]


def _clean_provider_display_name(name, prov, priority_provs):
    """清理第三方聚合商在展示名中附加的 'Vendor: ' 前缀"""
    if prov not in priority_provs and ': ' in name:
        return name.split(': ', 1)[1].strip() or name
    return name


def _parse_flat_token_pricing(data, priority_provs, source_label):
    """解析 $/token 扁平格式（LiteLLM 及 tokscale 转存的 pricing-models-dev.json）"""
    def _prov_rank(raw_key):
        prov = raw_key.split('/', 1)[0].lower() if '/' in raw_key else ''
        if prov in priority_provs:
            return (0, priority_provs.index(prov), raw_key)
        return (1, 0, raw_key)

    models = {}
    for k in sorted(data.keys(), key=_prov_rank):
        v = data[k]
        if not isinstance(v, dict):
            continue
        p_in = v.get('input_cost_per_token')
        p_out = v.get('output_cost_per_token')
        if p_in is None or p_out is None:
            continue
        p_cr = v.get('cache_read_input_token_cost') or 0.0
        p_cw = v.get('cache_creation_input_token_cost')

        p_in_m = round(p_in * 1e6, 4)
        p_out_m = round(p_out * 1e6, 4)
        p_cr_m = round(p_cr * 1e6, 4)
        p_cw_m = round(p_cw * 1e6, 4) if p_cw is not None else None

        prov = k.split('/', 1)[0].lower() if '/' in k else source_label
        clean_id = k.split('/')[-1].split('@')[0].split(':')[0].lower()
        pricing = _build_pricing_tuple(clean_id, p_in_m, p_out_m, p_cr_m, p_cw_m)

        long_tier = None
        for thresh, suffix in ((100_000, 'above_100k_tokens'), (200_000, 'above_200k_tokens'), (272_000, 'above_272k_tokens')):
            t_in = v.get(f'input_cost_per_token_{suffix}')
            t_out = v.get(f'output_cost_per_token_{suffix}')
            if t_in is not None and t_out is not None:
                t_cr = v.get(f'cache_read_input_token_cost_{suffix}') or 0.0
                t_cw = v.get(f'cache_creation_input_token_cost_{suffix}')
                long_tier = [
                    thresh + 1,
                    _build_pricing_tuple(
                        clean_id,
                        round(t_in * 1e6, 4),
                        round(t_out * 1e6, 4),
                        round(t_cr * 1e6, 4),
                        round(t_cw * 1e6, 4) if t_cw is not None else None,
                    ),
                ]
                break

        display = v.get('display_name') or v.get('name')
        entry = {
            'name': display or clean_id,
            'has_name': bool(display),
            'pricing': pricing,
            'provider': prov,
        }
        if long_tier is not None:
            entry['long_tier'] = long_tier

        keys = [clean_id]
        if 'claude' in clean_id and '.' in clean_id:
            keys.append(clean_id.replace('.', '-'))
        for key in keys:
            if key not in models:
                models[key] = entry
    return models


def parse_models_dev(raw_data):
    """从 models.dev/api.json（及 tokscale 扁平缓存）解析模型定价映射表，单位统一为 $/1M tokens"""
    if not isinstance(raw_data, dict):
        return {}
    data = raw_data.get('data', raw_data)
    if not isinstance(data, dict) or not data:
        return {}

    priority_provs = [
        'google', 'anthropic', 'openai', 'xai', 'deepseek',
        'moonshotai', 'zhipuai', 'zai', 'alibaba', 'minimax',
        'google-vertex', 'google-vertex-anthropic', 'azure',
    ]

    # 兼容 tokscale 本地转存的 pricing-models-dev.json 扁平结构
    sample_val = next(iter(data.values()), None)
    if isinstance(sample_val, dict) and 'models' not in sample_val and 'input_cost_per_token' in sample_val:
        return _parse_flat_token_pricing(data, priority_provs, 'models.dev')

    prov_order = [p for p in priority_provs if p in data] + [p for p in data.keys() if p not in priority_provs]

    # 同一优先序列内先到先得；非官方 provider 里零价壳（如 free/subscription wrapper）排在非零价之后
    models = {}
    zero_fallback = {}
    for prov in prov_order:
        pdata = data.get(prov)
        if not isinstance(pdata, dict) or not isinstance(pdata.get('models'), dict):
            continue
        is_official = prov in priority_provs
        for mid, m in pdata['models'].items():
            if not isinstance(m, dict):
                continue
            cost = m.get('cost')
            if not cost or not isinstance(cost, dict):
                continue
            p_in = cost.get('input')
            p_out = cost.get('output')
            if p_in is None or p_out is None:
                continue

            clean_id = mid.split('/')[-1].split('@')[0].split(':')[0].lower()
            raw_name = m.get('name') or ''
            name = _clean_provider_display_name(raw_name, prov, priority_provs) if raw_name else clean_id
            pricing = _build_pricing_tuple(clean_id, p_in, p_out, cost.get('cache_read') or 0.0, cost.get('cache_write'))
            long_tier = _extract_models_dev_long_tier(clean_id, cost)

            entry = {
                'name': name,
                'has_name': bool(raw_name),
                'pricing': pricing,
                'provider': prov,
            }
            if long_tier is not None:
                entry['long_tier'] = long_tier

            keys = [clean_id]
            if 'claude' in clean_id and '.' in clean_id:
                keys.append(clean_id.replace('.', '-'))

            target = zero_fallback if (not is_official and float(p_in) == 0.0 and float(p_out) == 0.0) else models
            for k in keys:
                if k not in target:
                    target[k] = entry

    for k, entry in zero_fallback.items():
        if k not in models:
            models[k] = entry
    return models


def parse_litellm(raw_data):
    """从 LiteLLM model_prices_and_context_window.json 格式解析，单价统一转为 $/1M tokens"""
    if not isinstance(raw_data, dict):
        return {}
    data = raw_data.get('data', raw_data)
    if not isinstance(data, dict) or not data:
        return {}
    priority_provs = ['google', 'anthropic', 'openai', 'xai', 'deepseek', 'moonshotai', 'zhipuai', 'zai', 'alibaba', 'minimax', 'vertex_ai', 'azure']
    return _parse_flat_token_pricing(data, priority_provs, 'litellm')


def _read_json_url(url, timeout=12):
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'ai-task-dashboard',
            'Accept-Encoding': 'gzip, deflate',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        enc = (resp.headers.get('Content-Encoding') or '').lower()
        if enc == 'gzip' or raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        elif enc == 'deflate':
            raw = zlib.decompress(raw)
        return json.loads(raw.decode('utf-8'))


def fetch_remote_pricing(timeout=12):
    """从在线聚合价格源拉取最新定价（优先 models.dev，备选 litellm）"""
    try:
        data = _read_json_url('https://models.dev/api.json', timeout=timeout)
        models = parse_models_dev(data)
        if models:
            return models, 'https://models.dev/api.json'
    except Exception:
        pass

    try:
        data = _read_json_url(
            'https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json',
            timeout=timeout,
        )
        models = parse_litellm(data)
        if models:
            return models, 'https://raw.githubusercontent.com/BerriAI/litellm/main'
    except Exception:
        pass

    return None, None


def get_dynamic_pricing(force_refresh=False, allow_remote=True):
    """
    获取动态模型定价字典。
    懒加载：优先读本地未过期且已升级到 schema v2（models.dev）的 pricing_cache.json；
    过期、旧版缓存或强制刷新时联网拉取并更新（allow_remote=False 时仅读本地缓存不阻塞联网）；
    网络不通时静默 fallback 至已有缓存或 tokscale 本地缓存。
    """
    global _DYNAMIC_PRICING, _PRICING_CACHE_UPDATED_AT
    if _DYNAMIC_PRICING is not None and not force_refresh:
        return _DYNAMIC_PRICING

    now = time.time()
    cached_models = None
    cache_is_fresh = False

    if PRICING_CACHE_FILE.is_file():
        try:
            with open(PRICING_CACHE_FILE, 'r', encoding='utf-8') as f:
                cdata = json.load(f)
                updated_at = float(cdata.get('updated_at', 0) or 0)
                _PRICING_CACHE_UPDATED_AT = updated_at
                cached_models = cdata.get('models') or {}
                schema_ver = int(cdata.get('schema_version', 1) or 1)
                source = str(cdata.get('source') or '')
                age = now - updated_at
                # 老版本 schema 自动立即升迁；非 models.dev 源超过 1 小时尝试切回 models.dev
                is_legacy_or_fallback = (schema_ver < PRICING_CACHE_SCHEMA_VERSION) or ('models.dev' not in source and age > 3600)
                if age < PRICING_CACHE_TTL_SECONDS and not is_legacy_or_fallback:
                    cache_is_fresh = True
        except (OSError, ValueError, TypeError):
            pass

    if allow_remote and (not cache_is_fresh or force_refresh):
        remote_models, source = fetch_remote_pricing()
        if remote_models:
            _DYNAMIC_PRICING = remote_models
            _PRICING_CACHE_UPDATED_AT = now
            try:
                PRICING_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                with open(PRICING_CACHE_FILE, 'w', encoding='utf-8') as f:
                    json.dump({
                        'schema_version': PRICING_CACHE_SCHEMA_VERSION,
                        'updated_at': now,
                        'source': source,
                        'count': len(remote_models),
                        'models': remote_models,
                    }, f, ensure_ascii=False, indent=2)
            except OSError:
                pass
            return _DYNAMIC_PRICING

    if cached_models:
        _DYNAMIC_PRICING = cached_models
        return _DYNAMIC_PRICING

    for tk_path, parser_func in [(TOKSCALE_MODELS_DEV_CACHE, parse_models_dev), (TOKSCALE_LITELLM_CACHE, parse_litellm)]:
        if tk_path.is_file():
            try:
                with open(tk_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    models = parser_func(data)
                    if models:
                        _DYNAMIC_PRICING = models
                        return _DYNAMIC_PRICING
            except (OSError, ValueError):
                pass

    _DYNAMIC_PRICING = {}
    return _DYNAMIC_PRICING


def _custom_pricing_path():
    env_p = os.getenv('AI_TASK_CUSTOM_PRICING', '').strip()
    return Path(env_p).expanduser() if env_p else CUSTOM_PRICING_FILE


def load_custom_pricing():
    """读取用户本地自定义模型定价与别名配置，新模型无需修改项目代码"""
    global _CUSTOM_PRICING_CACHE
    path = _custom_pricing_path()
    if not path.is_file():
        return {}
    try:
        mtime_ns = path.stat().st_mtime_ns
        if _CUSTOM_PRICING_CACHE and _CUSTOM_PRICING_CACHE[:2] == (str(path), mtime_ns):
            return _CUSTOM_PRICING_CACHE[2]
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}

    raw_models = raw.get('models', raw) if isinstance(raw, dict) else {}
    if not isinstance(raw_models, dict):
        return {}

    parsed = {}
    for k, v in raw_models.items():
        clean_k = str(k).strip().lower()
        if not clean_k:
            continue
        if isinstance(v, str):
            parsed[clean_k] = {'alias_of': v.strip()}
        elif isinstance(v, dict):
            parsed[clean_k] = v
    _CUSTOM_PRICING_CACHE = (str(path), mtime_ns, parsed)
    return parsed


def _get_static_entry(mid):
    for prefix, name, price, long_tier in MODEL_PRICING:
        if mid == prefix or (mid.startswith(prefix) and (len(mid) == len(prefix) or mid[len(prefix)] in '-._@:')):
            return prefix, name, price, long_tier
    return None


def _resolve_custom_entry(mid, custom_map, dynamic_prices):
    key = _match_model_key(mid, custom_map)
    if not key:
        return None
    item = custom_map[key]
    alias = item.get('alias_of')
    if alias:
        name, price, long_tier = _lookup_base(alias, dynamic_prices)
        return item.get('name') or name, price, item.get('long_tier') or long_tier

    pricing = item.get('pricing')
    if isinstance(pricing, (list, tuple)) and len(pricing) == 5:
        p = tuple(float(x) for x in pricing)
    elif item.get('input') is not None and item.get('output') is not None:
        p = tuple(_build_pricing_tuple(key, item['input'], item['output'], item.get('cache_read') or 0.0, item.get('cache_write')))
    else:
        return None

    lt = item.get('long_tier')
    long_tier = (int(lt[0]), tuple(float(x) for x in lt[1])) if isinstance(lt, (list, tuple)) and len(lt) == 2 else None
    return item.get('name') or mid, p, long_tier


def _lookup_base(model_id, dynamic_prices):
    raw = (model_id or "").strip()
    if not raw:
        return "unknown", None, None

    mid = raw.lower().rsplit("/", 1)[-1].split("@")[0].split(":")[0]
    if mid.startswith("claude-"):
        mid = mid.replace(".", "-")

    static_hit = _get_static_entry(mid)

    # 1. 查动态价格库（在线官方最新定价）
    if dynamic_prices:
        hit_key = _match_model_key(mid, dynamic_prices)
        if hit_key:
            entry = dynamic_prices[hit_key]
            # 静态表已有明确标准展示名且匹配为同一基准型号时，保留稳定展示名以免图表分裂；
            # 若动态源缺展示名（如 litellm）也回退使用静态展示名
            name = entry.get("name") or hit_key
            if static_hit and (not entry.get("has_name", True) or static_hit[0] == hit_key):
                name = static_hit[1]
            long_tier = entry.get("long_tier")
            if long_tier is not None:
                long_tier = (int(long_tier[0]), tuple(float(x) for x in long_tier[1]))
            elif static_hit is not None:
                long_tier = static_hit[3]
            return name, tuple(float(x) for x in entry["pricing"]), long_tier

    # 2. 查静态 MODEL_PRICING 兜底
    if static_hit:
        return static_hit[1], static_hit[2], static_hit[3]

    return raw, None, None


def lookup_model(model_id):
    """返回 (展示名, 价格元组, 长上下文档)；未知模型价格为 None"""
    global _AUTO_REFRESH_TRIED
    raw = (model_id or "").strip()
    if not raw:
        return "unknown", None, None

    mid = raw.lower().rsplit("/", 1)[-1].split("@")[0].split(":")[0]
    if mid.startswith("claude-"):
        mid = mid.replace(".", "-")

    dynamic_prices = get_dynamic_pricing()
    custom_map = load_custom_pricing()
    if custom_map:
        custom_hit = _resolve_custom_entry(mid, custom_map, dynamic_prices)
        if custom_hit is not None:
            return custom_hit

    name, price, long_tier = _lookup_base(raw, dynamic_prices)
    if price is not None:
        return name, price, long_tier

    # 遇到未知新模型时，若缓存非刚拉取（> 5 分钟）且本轮还没重试过，自动去 models.dev 刷新一次
    if not _AUTO_REFRESH_TRIED and (time.time() - _PRICING_CACHE_UPDATED_AT) > AUTO_REFRESH_COOLDOWN_SECONDS:
        _AUTO_REFRESH_TRIED = True
        refreshed = get_dynamic_pricing(force_refresh=True)
        if refreshed:
            name, price, long_tier = _lookup_base(raw, refreshed)
            if price is not None:
                return name, price, long_tier

    return raw, None, None


def calc_cost(model_id, in_tok=0, out_tok=0, cr_tok=0, cw5m_tok=0, cw1h_tok=0):
    """单次请求费用；in_tok 是未命中缓存的输入，提示总量 = 输入 + 缓存读 + 缓存写"""
    return _cost_with_pricing(model_id, in_tok, out_tok, cr_tok, cw5m_tok, cw1h_tok)[0]


def _cost_with_pricing(model_id, in_tok, out_tok, cr_tok, cw5m_tok, cw1h_tok):
    """费用和缺价标记来自同一次查询，已配置的免费模型不触发缺价提醒。"""
    _, price, long_tier = lookup_model(model_id)
    if price is None:
        if model_id not in _unknown_models:
            _unknown_models.add(model_id)
            print(
                f"  ⚠️ 未知模型 {model_id!r}，费用记 0（可运行 --update-pricing 同步 models.dev，"
                f"或在 {CUSTOM_PRICING_FILE} 添加配置）",
                file=sys.stderr,
            )
        return 0.0, bool(in_tok + out_tok + cr_tok + cw5m_tok + cw1h_tok)
    if long_tier and in_tok + cr_tok + cw5m_tok + cw1h_tok >= long_tier[0]:
        price = long_tier[1]
    p_in, p_cw5m, p_cw1h, p_cr, p_out = price
    cost = in_tok * p_in + cw5m_tok * p_cw5m + cw1h_tok * p_cw1h + cr_tok * p_cr + out_tok * p_out
    return round(cost / 1_000_000, 6), False


def fmt_cost(cost):
    if cost <= 0:
        return "$0.00"
    if cost < 0.0001:
        return "<$0.0001"
    if cost < 0.01:
        return f"${cost:.4f}"
    return f"${cost:.2f}"


def load_env_file(path):
    """读取简单的 KEY=VALUE 文件，不覆盖已有环境变量"""
    if not path.is_file():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, val = line.split('=', 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"\''))


def parse_iso_cst(iso_str):
    if not iso_str:
        return None
    try:
        return datetime.datetime.fromisoformat(iso_str.replace('Z', '+00:00')).astimezone(CST)
    except ValueError:
        return None


def parse_ts_cst(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        # 兼容毫秒级时间戳 (如 1793164867781)
        if val > 1e11:
            val = val / 1000.0
        return datetime.datetime.fromtimestamp(val, CST)
    return parse_iso_cst(str(val))


MODEL_CHANGE_RE = re.compile(r"changed setting `Model Selection` from [^\n]*? to ([^\s.][^\n]*?)\.(?:\s|$)")
_EFFORT_SUFFIX_RE = re.compile(
    r'\s*\((?:High|Medium|Low|XHigh|Extra[_ -]?High|Minimal|None|Max|Ultra|Persistent|Fast|Thinking)\)\s*$',
    re.I,
)
_USER_SETTINGS_EFFORT_RE = re.compile(
    r'\((None|Minimal|Low|Medium|High|XHigh|Extra[_ -]?High|Max|Ultra|Persistent)\)\s*$',
    re.I,
)
_MODEL_EFFORT_TAIL_RE = re.compile(
    r'-(none|minimal|low|medium|high|xhigh|extra[_-]?high|max|ultra|persistent)$',
    re.I,
)
_CANONICAL_LAST_MODEL_MAP = {
    "gemini-4-helium": "gemini-helium",
    "orchestrator-(neon)": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator-(carbon)": "gemini-pro-orchestrator",
    "orchestrator-carbon": "gemini-pro-orchestrator",
    "claude-opus-5.5": "claude-opus-5-5",
    "claude-sonnet-5.5": "claude-sonnet-5-5",
    "claude-haiku-5.5": "claude-haiku-5-5",
}
_EFFORT_ALIAS_MAP = {
    "extra_high": "xhigh",
    "extra-high": "xhigh",
    "extra high": "xhigh",
}
_KNOWN_LITERAL_MODELS = frozenset(entry[0].lower() for entry in MODEL_PRICING)


def _normalize_effort_value(raw_effort):
    eff = str(raw_effort or "").strip().lower()
    if not eff:
        return ""
    return _EFFORT_ALIAS_MAP.get(eff, eff)


def _split_model_and_effort(raw_model, explicit_effort=""):
    """将原始模型 ID（可能含 -xhigh / (XHigh) 档位）拆为 (标准模型 ID, 小写推理档位)"""
    raw = str(raw_model or "").strip()
    effort = _normalize_effort_value(explicit_effort)
    if raw.lower().startswith("models/"):
        raw = raw[len("models/"):]
    if raw:
        m_paren = _USER_SETTINGS_EFFORT_RE.search(raw)
        if m_paren and not effort:
            effort = _normalize_effort_value(m_paren.group(1))
        raw = _EFFORT_SUFFIX_RE.sub('', raw).strip()
        # 避免误切本就以 -max 等结尾的真实模型名（如 MODEL_PRICING 中的 qwen3.8-max / qwen3.7-max）
        raw_lower = raw.lower()
        is_known_literal_model = (
            raw_lower in _KNOWN_LITERAL_MODELS
            or (isinstance(_DYNAMIC_PRICING, dict) and raw_lower in _DYNAMIC_PRICING)
        )
        m_tail = None if is_known_literal_model else _MODEL_EFFORT_TAIL_RE.search(raw)
        if m_tail:
            if not effort:
                effort = _normalize_effort_value(m_tail.group(1))
            raw = raw[:m_tail.start()].strip()
    model_id = raw.lower().replace(' ', '-') if ' ' in raw else raw
    model_id = _CANONICAL_LAST_MODEL_MAP.get(model_id.lower(), model_id)
    if model_id.lower() in ("", "unknown", "<synthetic>", "auto", "待定"):
        model_id = ""
    return model_id, effort


def _update_last_model_state(last_model_id, last_effort, new_model_id, new_effort, fallback_effort=""):
    """按最新一步更新 (last_model_id, last_effort)；模型明确切换且新步无显式档位时清空旧模型残留 effort"""
    switched = bool(new_model_id and last_model_id and new_model_id != last_model_id)
    if new_model_id:
        last_model_id = new_model_id
    if new_effort:
        last_effort = new_effort
    elif fallback_effort:
        last_effort = fallback_effort
    elif switched:
        last_effort = ""
    return last_model_id, last_effort


_AUTO_MEDIA_NAME_RE = re.compile(
    r'^(?:(?:uploaded_)?media_[0-9a-z_-]+|step_\d+_media_\d+|image(?:\s*\d+)?|pasted_image.*|clipboard.*|[0-9a-f]{24,})(?:\.[^.]+)?$',
    re.I,
)
_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg', '.heic', '.heif', '.avif'}
_AUDIO_EXTS = {'.wav', '.mp3', '.m4a', '.ogg', '.flac', '.aac', '.opus'}
_VIDEO_EXTS = {'.mp4', '.mov', '.webm', '.mkv', '.avi'}


def _extract_media_filename(name_or_uri):
    if not name_or_uri:
        return ''
    raw = str(name_or_uri).strip()
    if not raw or raw.startswith('data:'):
        return ''
    if raw.startswith('file://'):
        raw = raw[len('file://'):]
    try:
        raw = urllib.parse.unquote(raw)
    except Exception:
        pass
    raw = raw.rstrip('/\\')
    if not raw:
        return ''
    base = re.split(r'[/\\]', raw)[-1].strip()
    if not base or _AUTO_MEDIA_NAME_RE.match(base):
        return ''
    return base


def _classify_media(mime_type, name_or_uri=''):
    mt = (mime_type or '').strip().lower()
    ext = os.path.splitext(str(name_or_uri or '').split('?', 1)[0])[1].lower()
    if mt.startswith('image/') or ext in _IMAGE_EXTS:
        return '图片', ''
    if mt.startswith('audio/') or ext in _AUDIO_EXTS:
        return '音频', _extract_media_filename(name_or_uri)
    if mt.startswith('video/') or ext in _VIDEO_EXTS:
        return '视频', _extract_media_filename(name_or_uri)
    return '文件', _extract_media_filename(name_or_uri)


def format_media_tags(media_items):
    """把附件列表 [(mime_type, name_or_uri), ...] 转成简明占位标记（如 [图片]、[图片×2]、[文件: a.pdf]）"""
    if not media_items:
        return []
    grouped = []  # [(label, count)]，保持出现顺序，同类无名标记合并计数
    idx_by_plain = {}
    for item in media_items:
        if not item:
            continue
        mime_type, name_or_uri = item if isinstance(item, tuple) else (item, '')
        kind, fname = _classify_media(mime_type, name_or_uri)
        if fname:
            grouped.append((f"[{kind}: {fname}]", 1))
        else:
            if kind in idx_by_plain:
                i = idx_by_plain[kind]
                grouped[i] = (kind, grouped[i][1] + 1)
            else:
                idx_by_plain[kind] = len(grouped)
                grouped.append((kind, 1))
    tags = []
    for label, count in grouped:
        if label.startswith('['):
            tags.append(label)
        elif count > 1:
            tags.append(f"[{label}×{count}]")
        else:
            tags.append(f"[{label}]")
    return tags


def attach_media_tags(text, tags):
    """将附件占位标记拼到消息文本末尾；纯附件消息只返回标记"""
    text = (text or '').strip()
    tag_str = ' '.join(tags or [])
    if text and tag_str:
        return f"{text}\n{tag_str}"
    return text or tag_str


def _extract_image_files_tag_media(s):
    """提取 <image_files>...</image_files> 中引用的图片项"""
    if not s or '<image_files>' not in s:
        return []
    items = []
    for block in re.findall(r'<image_files>(.*?)</image_files>', s, flags=re.S):
        paths = [ln.strip().lstrip('-').strip() for ln in block.splitlines() if ln.strip()]
        if paths:
            items.extend(('image/png', p) for p in paths)
        else:
            items.append(('image/png', ''))
    return items


def _extract_agy_metadata_media(s):
    """兜底：当 AGY 某条 USER_INPUT 缺少 media 字段时，从 <ADDITIONAL_METADATA> 里的上传提示恢复附件计数"""
    if not s or '<ADDITIONAL_METADATA>' not in s:
        return []
    meta = s.split('<ADDITIONAL_METADATA>', 1)[1].split('</ADDITIONAL_METADATA>', 1)[0]
    items = []
    m_img = re.search(r'The user has uploaded (\d+) image\(s\)', meta)
    if m_img:
        items.extend([('image/png', '')] * int(m_img.group(1)))
    m_aud = re.search(r'The user has uploaded (\d+) audio file\(s\)', meta)
    if m_aud:
        items.extend([('audio/wav', '')] * int(m_aud.group(1)))
    m_vid = re.search(r'The user has uploaded (\d+) video file\(s\)', meta)
    if m_vid:
        items.extend([('video/mp4', '')] * int(m_vid.group(1)))
    m_file = re.search(r'The user has uploaded (\d+) file\(s\)', meta)
    if m_file:
        items.extend([('application/octet-stream', '')] * int(m_file.group(1)))
    return items


def strip_user_wrappers(s):
    if not s:
        return ''
    s = re.sub(r'</?USER_REQUEST>', '', s)
    s = s.split('<ADDITIONAL_METADATA>')[0]
    s = s.split('<USER_SETTINGS_CHANGE>')[0]
    s = re.sub(r'</?user_query>', '', s)
    s = re.sub(r'<image_files>.*?</image_files>', '', s, flags=re.S)
    return re.sub(r'</?pasted_content[^>]*>', '', s).strip()


def clean_text(s, max_len=120):
    if not s:
        return ''
    if '<pasted_content' in s:
        outside = re.sub(r'<pasted_content[^>]*>.*?</pasted_content[^>]*>', ' ', s, flags=re.S)
        if strip_user_wrappers(outside):
            s = outside
    s = strip_user_wrappers(s)
    s = re.sub(r'\b(?:\d{1,3}\.){3}\d{1,3}\b', '<IP>', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:max_len] + '...' if len(s) > max_len else s


def in_date_range(first_time, last_time, start_date, end_date):
    """会话活跃区间与查询区间有交集即采集，确保跨天继续对话的会话在次日能刷新"""
    if not first_time:
        return False
    return first_time.date() <= end_date and (last_time or first_time).date() >= start_date


# Antigravity 数据目录：IDE / 桌面版用 antigravity，命令行 agy 用 antigravity-cli，目录结构相同
AGY_ROOTS = ('~/.gemini/antigravity', '~/.gemini/antigravity-cli')


def _parse_file_uri_to_path(uri):
    """把 Antigravity workspace_uris 里的 file:// URI 解码为本地目录路径"""
    if not uri or not isinstance(uri, str):
        return None
    s = uri.strip()
    if not s:
        return None
    if s.startswith('file://'):
        parsed = urllib.parse.urlparse(s)
        path = urllib.parse.unquote(parsed.path or '')
        if parsed.netloc and parsed.netloc not in ('localhost', ''):
            path = f"//{parsed.netloc}{path}"
        # Windows URI 形如 file:///c%3A/Users/... -> 去掉前导斜杠并大写盘符
        if len(path) >= 3 and path[0] == '/' and path[2] == ':':
            path = path[1].upper() + path[2:]
        return path or None
    return s


def _load_agy_meta_from(db_path):
    """读取 Antigravity conversation_summaries.db 的标题、工作目录与 app_data_dir"""
    meta = {}
    if os.path.exists(db_path):
        try:
            import sqlite3
            with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)")}
                sel_ws = "workspace_uris" if "workspace_uris" in cols else "''"
                sel_dir = "app_data_dir" if "app_data_dir" in cols else "''"
                for cid, title, ws_raw, app_dir in conn.execute(
                    f"SELECT conversation_id, title, {sel_ws}, {sel_dir} FROM conversation_summaries"
                ):
                    if not cid:
                        continue
                    ws_path = None
                    if ws_raw:
                        try:
                            uris = json.loads(ws_raw)
                            if isinstance(uris, list) and uris:
                                ws_path = _parse_file_uri_to_path(uris[0])
                        except ValueError:
                            ws_path = _parse_file_uri_to_path(ws_raw)
                    meta[cid] = {
                        "title": (title or "").strip(),
                        "workspace_path": ws_path,
                        "app_data_dir": (app_dir or "").strip(),
                    }
        except Exception as e:
            print(f"  ⚠️ 读取 Antigravity 元数据失败: {e}", file=sys.stderr)
    return meta


def load_agy_meta():
    meta = {}
    for root in AGY_ROOTS:
        meta.update(_load_agy_meta_from(os.path.expanduser(os.path.join(root, 'conversation_summaries.db'))))
    return meta


def _infer_agy_client_kind(brain_root, app_data_dir=""):
    if (app_data_dir or "").strip().lower() == "antigravity-cli":
        return "antigravity-cli"
    norm = str(brain_root or "").replace("\\", "/").lower()
    if "/antigravity-cli/" in norm or norm.endswith("/antigravity-cli"):
        return "antigravity-cli"
    return "antigravity-app"


def load_agy_titles():
    titles = {}
    for root in AGY_ROOTS:
        titles.update(_load_agy_titles_from(os.path.expanduser(os.path.join(root, 'conversation_summaries.db'))))
    return titles


def _load_agy_titles_from(db_path):
    titles = {}
    if os.path.exists(db_path):
        try:
            import sqlite3
            with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
                for cid, title in conn.execute(
                        "SELECT conversation_id, title FROM conversation_summaries WHERE title != ''"):
                    if cid and title:
                        titles[cid] = title.strip()
        except Exception as e:
            print(f"  ⚠️ 读取 Antigravity 标题失败: {e}", file=sys.stderr)
    return titles


def normalize_device(name):
    return str(name or "").strip()


def get_device_name():
    """获取当前设备标识：优先取环境变量 AI_STATS_DEVICE_NAME / AGY_DEVICE_NAME，否则回退短主机名"""
    # 1. 环境变量（也可写在仓库根目录 .env）
    dev = (os.getenv("AI_STATS_DEVICE_NAME") or os.getenv("AGY_DEVICE_NAME") or "").strip()
    if dev:
        return normalize_device(dev)

    # 2. 本机短主机名（去掉 .local 等后缀）
    import socket
    hname = (socket.gethostname() or "").strip()
    if hname:
        return hname.split(".")[0] or hname
    return "local"


def make_message(role, content, t_cst, model_id=None, inp=0, outp=0, cr=0, cw5m=0, cw1h=0):
    cost, missing = _cost_with_pricing(model_id, inp, outp, cr, cw5m, cw1h) if role == "assistant" else (0.0, False)
    cw = cw5m + cw1h
    return {
        "role": role,
        "content": content,
        "created_at": t_cst.strftime('%H:%M:%S') if t_cst else '',
        "input_tokens": inp,
        "output_tokens": outp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "total_tokens": inp + outp + cr + cw,
        "cost": cost,
        "cost_str": "未配置价格" if missing else fmt_cost(cost),
        "_pricing_missing": missing,
        "_ts": t_cst,  # 内部用：子代理按时间插入父会话，build_task 里去掉
    }


USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens")


def subagent_message(label, requests, model_ids):
    """
    一个子代理的全部请求并成父会话里的一条消息。
    requests 是逐次请求的 make_message 结果，费用先逐次计价再相加（长上下文档按单次请求判定）。
    """
    if not requests:
        return None
    times = [r["_ts"] for r in requests if r.get("_ts")]
    names = sorted({lookup_model(m)[0] for m in model_ids if m})
    cost = sum(r["cost"] for r in requests)
    missing = any(r.get("_pricing_missing") for r in requests)
    return {
        "role": "assistant",
        "content": f"[子代理] {label} · {len(requests)} 次请求" + (f" · {', '.join(names)}" if names else ""),
        "created_at": times[0].strftime('%H:%M:%S') if times else '',
        **{k: sum(r[k] for r in requests) for k in USAGE_KEYS},
        "cost": cost,
        "cost_str": ("含未定价" if cost else "未配置价格") if missing else fmt_cost(cost),
        "_pricing_missing": missing,
        "_ts": times[0] if times else None,
        "_end": times[-1] if times else None,
    }


def end_label(first_time, last_time):
    if last_time.date() != first_time.date():
        return last_time.strftime('%m-%d %H:%M')
    return last_time.strftime('%H:%M')


def build_tasks(source, session_id, model_name, task_name, first_time, last_time,
                user_questions, messages, device, subagents=(),
                workspace_path=None, client_kind=None, last_model=None, reasoning_effort=None):
    """
    把一次会话汇总成上报结构，如果跨越多个自然日，按自然日（北京时间）切分成独立任务上报。
    首个自然日保持原 session_id，后续自然日使用 {session_id}_{YYYYMMDD}。
    """
    messages = list(messages)
    for sub in subagents:
        if not sub:
            continue
        ts = sub.get("_ts")
        pos = next((i for i, m in enumerate(messages) if ts and m.get("_ts") and m["_ts"] > ts), len(messages))
        messages.insert(pos, sub)
        if sub.get("_end") and (not last_time or sub["_end"] > last_time):
            last_time = sub["_end"]

    # 按消息发生日期分组（北京时间）
    day_groups = defaultdict(list)
    for m in messages:
        t = m.get('_ts') or first_time
        day_groups[t.date()].append(m)

    sorted_dates = sorted(day_groups.keys())
    if len(sorted_dates) <= 1:
        clean_msgs = [{k: v for k, v in m.items() if not k.startswith('_')} for m in messages]
        sums = {k: sum(m[k] for m in clean_msgs) for k in USAGE_KEYS}
        tot_cost = sum(m["cost"] for m in clean_msgs)
        token_detail = (f"总计: {sums['total_tokens']:,}\n"
                        f"输入: {sums['input_tokens']:,} | 输出: {sums['output_tokens']:,}\n"
                        f"读缓存: {sums['cache_read_tokens']:,} | 写缓存: {sums['cache_write_tokens']:,}")
        return [{
            "task_date": first_time.date().isoformat(),
            "source": source,
            "session_id": session_id,
            "raw_session_id": session_id,
            "short_id": session_id[:8],
            "model_name": model_name,
            "last_model": (last_model or None),
            "reasoning_effort": (reasoning_effort or "").strip().lower() or None,
            "task_name": task_name,
            "start_time": first_time.strftime('%H:%M'),
            "end_time": end_label(first_time, last_time or first_time),
            "sort_time": first_time.isoformat(),
            "questions": "\n".join(f"{i + 1}、{q}" for i, q in enumerate(user_questions[:5])),
            "q_count": len(user_questions),
            "rounds_summary": f"共 {len(user_questions)} 轮交互",
            "rounds": len(user_questions),
            **sums,
            "token_detail": token_detail,
            "cost": round(tot_cost, 4),
            "pricing_missing": any(m.get("_pricing_missing") for m in messages),
            "cost_str": fmt_cost(tot_cost),
            "device_name": device,
            "workspace_path": workspace_path,
            "client_kind": client_kind,
            "messages": clean_msgs,
        }]

    # 跨天会话：按自然日切分
    split_tasks = []
    for d in sorted_dates:
        cur_msgs = day_groups[d]
        cur_first = min((m.get("_ts") for m in cur_msgs if m.get("_ts")), default=first_time)
        cur_last = max((m.get("_ts") for m in cur_msgs if m.get("_ts")), default=cur_first)

        d_questions = []
        for m in cur_msgs:
            if m.get("role") == "user" and m.get("content"):
                q = clean_text(m["content"], max_len=80)
                if q and (not d_questions or d_questions[-1] != q):
                    d_questions.append(q)
        if not d_questions:
            d_questions = [f"[续] {task_name}"]

        is_first_day = (d == sorted_dates[0])
        cur_sid = session_id if is_first_day else f"{session_id}_{d.strftime('%Y%m%d')}"
        cur_short = session_id[:8] if is_first_day else f"{session_id[:8]}_{d.strftime('%m%d')}"
        cur_title = task_name if is_first_day else f"{task_name} (续 {d.strftime('%m-%d')})"

        clean_msgs = [{k: v for k, v in m.items() if not k.startswith('_')} for m in cur_msgs]
        sums = {k: sum(m[k] for m in clean_msgs) for k in USAGE_KEYS}
        tot_cost = sum(m["cost"] for m in clean_msgs)
        token_detail = (f"总计: {sums['total_tokens']:,}\n"
                        f"输入: {sums['input_tokens']:,} | 输出: {sums['output_tokens']:,}\n"
                        f"读缓存: {sums['cache_read_tokens']:,} | 写缓存: {sums['cache_write_tokens']:,}")

        split_tasks.append({
            "task_date": d.isoformat(),
            "source": source,
            "session_id": cur_sid,
            "raw_session_id": session_id,
            "short_id": cur_short,
            "model_name": model_name,
            "last_model": (last_model or None),
            "reasoning_effort": (reasoning_effort or "").strip().lower() or None,
            "task_name": cur_title,
            "start_time": cur_first.strftime('%H:%M'),
            "end_time": cur_last.strftime('%H:%M'),
            "sort_time": cur_first.isoformat(),
            "questions": "\n".join(f"{i + 1}、{q}" for i, q in enumerate(d_questions[:5])),
            "q_count": len(d_questions),
            "rounds_summary": f"共 {len(d_questions)} 轮交互",
            "rounds": len(d_questions),
            **sums,
            "token_detail": token_detail,
            "cost": round(tot_cost, 4),
            "pricing_missing": any(m.get("_pricing_missing") for m in cur_msgs),
            "cost_str": fmt_cost(tot_cost),
            "device_name": device,
            "workspace_path": workspace_path,
            "client_kind": client_kind,
            "messages": clean_msgs,
        })
    return split_tasks


def modified_since(path, start_date):
    """文件最后修改早于起始日的会话不可能落在区间内，直接跳过"""
    mtime = datetime.datetime.fromtimestamp(os.path.getmtime(path), CST).date()
    return mtime >= start_date


def iter_jsonl(path):
    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def _parse_proto_varint(buf, pos):
    res = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        res |= (b & 0x7f) << shift
        if not (b & 0x80):
            return res, pos
        shift += 7
    return res, pos


def _iter_proto_fields(buf):
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _parse_proto_varint(buf, pos)
        field = tag >> 3
        wtype = tag & 7
        if wtype == 0:
            val, pos = _parse_proto_varint(buf, pos)
            yield field, wtype, val
        elif wtype == 2:
            ln, pos = _parse_proto_varint(buf, pos)
            if pos + ln > n:
                break
            yield field, wtype, buf[pos:pos + ln]
            pos += ln
        elif wtype == 1:
            pos += 8
        elif wtype == 5:
            pos += 4
        else:
            break


def _load_agy_db_all(conv_id, conv_root=None):
    """
    从 ~/.gemini/antigravity/conversations/{conv_id}.db 提取：
    - step_tokens: {step_idx: (inp, outp, cr)}
    - step_models: {step_idx: model_id}（来自 gen_metadata 与 steps.metadata 的 bot_id 关联）
    - parent_refs: [(parent_conv_id, fork_step), ...]（来自 parent_references，用于识别跨会话分叉点）
    """
    if conv_root is None:
        conv_root = os.path.expanduser('~/.gemini/antigravity/conversations')
    dbp = os.path.join(conv_root, f"{conv_id}.db")
    if not os.path.isfile(dbp):
        return {}, {}, []

    step_tokens = {}
    step_models = {}
    bot_models = {}
    parent_refs = []
    conn = None
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=1.0)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        if "gen_metadata" in tables:
            for (blob,) in conn.execute("SELECT data FROM gen_metadata"):
                if not blob:
                    continue
                for f, wt, val in _iter_proto_fields(blob):
                    if f == 1 and wt == 2:
                        bot_id = model_id = None
                        for f2, wt2, v2 in _iter_proto_fields(val):
                            if f2 == 4 and wt2 == 2:
                                for f3, wt3, v3 in _iter_proto_fields(v2):
                                    if f3 == 7 and wt3 == 2:
                                        bot_id = v3.decode('utf-8', 'ignore').strip()
                            elif f2 == 19 and wt2 == 2:
                                model_id = v2.decode('utf-8', 'ignore').strip()
                        if bot_id and model_id:
                            bot_models[bot_id] = model_id

        if "steps" in tables:
            for idx, meta in conn.execute("SELECT idx, metadata FROM steps WHERE step_type=15"):
                if not meta:
                    continue
                for f, wt, val in _iter_proto_fields(meta):
                    if f == 9 and wt == 2:
                        inp = outp = cr = 0
                        bot_id = None
                        for f2, wt2, v2 in _iter_proto_fields(val):
                            if wt2 == 0:
                                if f2 == 2:
                                    inp = v2
                                elif f2 == 3:
                                    outp = v2
                                elif f2 == 5:
                                    cr = v2
                            elif f2 == 7 and wt2 == 2:
                                bot_id = v2.decode('utf-8', 'ignore').strip()
                        if inp or outp or cr:
                            step_tokens[idx] = (inp, outp, cr)
                        if bot_id and bot_id in bot_models:
                            step_models[idx] = bot_models[bot_id]
                        break

        if "parent_references" in tables:
            for (blob,) in conn.execute("SELECT data FROM parent_references ORDER BY idx"):
                if not blob:
                    continue
                ref_step = None
                parent_cid = None
                for f, wt, val in _iter_proto_fields(blob):
                    if f == 2 and wt == 0:
                        ref_step = val
                    elif f == 6 and wt == 2:
                        parent_cid = val.decode('utf-8', 'ignore').strip()
                if parent_cid and ref_step is not None:
                    parent_refs.append((parent_cid, ref_step))
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return step_tokens, step_models, parent_refs


def load_agy_db_info(conv_id, conv_root=None):
    """
    从 ~/.gemini/antigravity/conversations/{conv_id}.db 提取：
    - step_tokens: {step_idx: (inp, outp, cr)}
    - step_models: {step_idx: model_id}（来自 gen_metadata 与 steps.metadata 的 bot_id 关联）
    """
    step_tokens, step_models, _ = _load_agy_db_all(conv_id, conv_root)
    return step_tokens, step_models


def agy_subagent_infos(brain_root, conv_id):
    """父会话 .system_generated/subagents/*.json 登记的子代理，每个子代理另有一个 brain 目录"""
    infos = []
    for p in sorted(glob.glob(os.path.join(brain_root, conv_id, '.system_generated', 'subagents', '*.json'))):
        try:
            with open(p, 'r', encoding='utf-8') as f:
                info = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(info, dict) and info.get('conversationId'):
            infos.append(info)
    return infos


def collect_agy_subagents(brain_root, conv_id, model_at, seen, conv_root=None, min_step=-1):
    """
    子代理日志没有 USER_INPUT，优先读其自身 conversations/<sid>.db 里的真实模型，
    未记时按父会话在 spawnStepIndex 那一步用的模型继承；嵌套子代理同理。
    分叉会话通过 min_step 跳过在分叉点之前由父会话派生的子代理，避免重复计费。
    """
    if conv_root is None:
        conv_root = os.path.join(os.path.dirname(brain_root), 'conversations')
    subs = []
    for info in agy_subagent_infos(brain_root, conv_id):
        sid = info['conversationId']
        if sid in seen:
            continue
        if min_step >= 0:
            try:
                if int(info.get('spawnStepIndex')) <= min_step:
                    continue
            except (TypeError, ValueError):
                pass
        seen.add(sid)
        fallback_model = model_at(info.get('spawnStepIndex'))
        path = os.path.join(brain_root, sid, '.system_generated', 'logs', 'transcript_full.jsonl')
        requests = []
        sub_models = []
        db_info = None
        if os.path.exists(path):
            for d in iter_jsonl(path):
                if d.get('type') == 'PLANNER_RESPONSE':
                    step = None
                    try:
                        step = int(d.get('step_index'))
                    except (TypeError, ValueError):
                        pass
                    if db_info is None:
                        db_info = load_agy_db_info(sid, conv_root)
                    db_tokens, db_models = db_info
                    step_model = (db_models.get(step) if step is not None else None) or fallback_model
                    inp = d.get('input_tokens')
                    outp = d.get('output_tokens')
                    cr = d.get('cache_read_tokens')
                    if (inp is None or (inp == 0 and outp in (None, 0))) and step is not None:
                        tok = db_tokens.get(step)
                        if tok:
                            inp, outp, cr = tok
                    requests.append(make_message(
                        "assistant", "", parse_iso_cst(d.get('created_at')), step_model,
                        inp=inp or 0, outp=outp or 0, cr=cr or 0))
                    sub_models.append(step_model)
        label = (info.get('subagentDescriptor') or {}).get('role') or sid[:8]
        subs.append(subagent_message(label, requests, sub_models or [fallback_model]))
        last_model = sub_models[-1] if sub_models else fallback_model
        subs += collect_agy_subagents(brain_root, sid, lambda _step, m=last_model: m, seen, conv_root)
    return subs


def collect_antigravity_tasks(start_date, end_date, device):
    agy_meta = load_agy_meta()
    gui_titles = {cid: info["title"] for cid, info in agy_meta.items() if info.get("title")}
    tasks = []
    for root in AGY_ROOTS:
        root = os.path.expanduser(root)
        tasks.extend(_collect_agy_root(os.path.join(root, 'brain'), os.path.join(root, 'conversations'),
                                       start_date, end_date, device, gui_titles, agy_meta=agy_meta))
    return [t for t in tasks if start_date <= datetime.date.fromisoformat(t["task_date"]) <= end_date]


def _parse_agy_conversation(transcript_path, brain_root, conv_root, conv_id, device, gui_titles,
                            all_conv_ids=None, start_date=None, end_date=None, agy_meta=None):
    """解析单个 Antigravity 会话；start_date/end_date 均传时校验日期区间，否则不做日期过滤"""
    first_time = last_time = None
    messages = []
    user_questions = []
    inherited_first_q = ''
    cur_model = AGY_MODEL_ID
    saw_real_model = False
    cur_effort = ""
    cur_effort_model = ""
    last_model_id = ""
    last_effort = ""
    model_counts = {}
    model_steps = [(-1, cur_model)]  # (step_index, 从这一步起用的模型)
    db_tokens, db_models, parent_refs = _load_agy_db_all(conv_id, conv_root)
    if all_conv_ids is None:
        all_conv_ids = {
            os.path.basename(p) for p in glob.glob(os.path.join(brain_root, '*'))
            if os.path.isdir(p)
        }
    # 跨会话分叉（Fork/Branch）会把父会话 step 0..fork_step 完整拷贝到新会话；
    # 仅当源父会话仍在本地（会被单独采集）时跳过已继承前缀，同会话内部编辑重发（parent_cid == conv_id）保留。
    fork_step = max(
        (ref_step for parent_cid, ref_step in parent_refs
         if parent_cid != conv_id and parent_cid in all_conv_ids),
        default=-1,
    )

    seen_post_fork = fork_step < 0
    for d in iter_jsonl(transcript_path):
        t_cst = parse_iso_cst(d.get('created_at'))
        try:
            step = int(d.get('step_index'))
        except (TypeError, ValueError):
            step = None
        if step is not None and step > fork_step:
            seen_post_fork = True
        inherited = fork_step >= 0 and (
            (step is not None and step <= fork_step)
            or (step is None and not seen_post_fork)
        )
        if not inherited and t_cst:
            first_time = first_time or t_cst
            last_time = t_cst
        if step is not None and model_steps[-1][1] != cur_model:
            model_steps.append((step, cur_model))

        t_type = d.get('type')
        if t_type == 'USER_INPUT':
            raw_c = d.get('content', '')
            for seg in raw_c.split('<USER_SETTINGS_CHANGE>')[1:]:
                m = MODEL_CHANGE_RE.search(seg.split('</USER_SETTINGS_CHANGE>')[0])
                if m:
                    m_eff = _USER_SETTINGS_EFFORT_RE.search(m.group(1))
                    cur_effort = _normalize_effort_value(m_eff.group(1)) if m_eff else ""
                    cand, _ = _split_model_and_effort(m.group(1))
                    if cand:
                        cur_model = cand
                        cur_effort_model = cand if cur_effort else ""
                        saw_real_model = True
            if inherited:
                if not inherited_first_q:
                    inherited_first_q = clean_text(raw_c, max_len=80)
                continue
            media_items = [
                (m.get('mime_type', ''), m.get('uri', ''))
                for m in (d.get('media') or []) if isinstance(m, dict)
            ] or _extract_image_files_tag_media(raw_c) or _extract_agy_metadata_media(raw_c)
            media_tags = format_media_tags(media_items)
            q = clean_text(raw_c, max_len=80) or ' '.join(media_tags)
            msg_text = attach_media_tags(strip_user_wrappers(raw_c), media_tags) or raw_c
            user_questions.append(q)
            messages.append(make_message("user", msg_text, t_cst))
        elif t_type == 'PLANNER_RESPONSE':
            raw_step_model = str(d.get('model') or '').strip()
            db_step_model = (db_models.get(step) if step is not None else None)
            if raw_step_model or db_step_model:
                saw_real_model = True
            step_model = raw_step_model or db_step_model or cur_model
            if step_model != cur_model:
                cur_model = step_model
                if step is not None and model_steps[-1][1] != cur_model:
                    model_steps.append((step, cur_model))
            if inherited:
                continue
            real_cand = raw_step_model or db_step_model or (cur_model if saw_real_model else "")
            lm, le = _split_model_and_effort(real_cand, d.get('effort') or '')
            if cur_effort_model and lm and lm != cur_effort_model:
                cur_effort = ""
                cur_effort_model = ""
            eff_fallback = cur_effort if (not lm or not cur_effort_model or lm == cur_effort_model) else ""
            last_model_id, last_effort = _update_last_model_state(
                last_model_id, last_effort, lm, le, fallback_effort=eff_fallback
            )
            content = d.get('content', '')
            if not content and d.get('tool_calls'):
                names = [c.get('name', 'tool') for c in d['tool_calls'] if isinstance(c, dict)]
                content = f"执行工具调用: {', '.join(names)}"
            elif not content and d.get('thinking'):
                content = "思考完成 (模型已输出)"
            inp = d.get('input_tokens')
            outp = d.get('output_tokens')
            cr = d.get('cache_read_tokens')
            # 兼容早期版本（2026-10-08 前 transcript 无 token）：从 conversations/<id>.db 补齐
            if (inp is None or (inp == 0 and outp in (None, 0))) and step is not None:
                tok = db_tokens.get(step)
                if tok:
                    inp, outp, cr = tok
            # Antigravity 的 input_tokens 不含缓存命中部分，且没有写缓存字段
            messages.append(make_message(
                "assistant", content or "系统已输出", t_cst, step_model,
                inp=inp or 0, outp=outp or 0, cr=cr or 0))
            model_counts[step_model] = model_counts.get(step_model, 0) + 1

    if fork_step >= 0 and model_counts and not user_questions:
        fallback_q = gui_titles.get(conv_id) or inherited_first_q or conv_id[:8]
        user_questions.append(fallback_q)

    if not (model_counts and user_questions):
        return []
    if start_date is not None and end_date is not None:
        if not in_date_range(first_time, last_time, start_date, end_date):
            return []
    if not first_time:
        first_time = datetime.datetime.now(CST)
        last_time = last_time or first_time

    model_name = lookup_model(max(model_counts, key=model_counts.get))[0]
    short_id = conv_id[:8]
    gui_title = gui_titles.get(conv_id, '')
    first_sent = user_questions[0][:18]
    if gui_title and gui_title != first_sent:
        task_title = f"{gui_title} [{first_sent}] ({short_id})"
    else:
        task_title = f"{gui_title or first_sent} ({short_id})"

    def model_at(spawn_step):
        try:
            spawn_step = int(spawn_step)
        except (TypeError, ValueError):
            return cur_model
        return [m for s, m in model_steps if s <= spawn_step][-1]

    subs = collect_agy_subagents(brain_root, conv_id, model_at, {conv_id}, conv_root, min_step=fork_step)
    meta_info = (agy_meta or {}).get(conv_id) or {}
    ws_path = meta_info.get("workspace_path")
    c_kind = _infer_agy_client_kind(brain_root, meta_info.get("app_data_dir", ""))
    return build_tasks("antigravity", conv_id, model_name, task_title,
                       first_time, last_time, user_questions, messages, device, subs,
                       workspace_path=ws_path, client_kind=c_kind,
                       last_model=last_model_id, reasoning_effort=last_effort)


def _collect_agy_root(brain_root, conv_root, start_date, end_date, device, gui_titles, agy_meta=None):
    pattern = os.path.join(brain_root, '*', '.system_generated', 'logs', 'transcript_full.jsonl')
    tasks = []
    all_paths = glob.glob(pattern)
    all_conv_ids = {p.split(os.sep)[-4] for p in all_paths}
    # 子代理的 brain 目录不单独成任务，费用并进父会话
    child_ids = {info['conversationId']
                 for p in glob.glob(os.path.join(brain_root, '*'))
                 for info in agy_subagent_infos(brain_root, os.path.basename(p))}

    for b in all_paths:
        if not modified_since(b, start_date):
            continue
        conv_id = b.split(os.sep)[-4]
        if conv_id in child_ids:
            continue
        tasks.extend(_parse_agy_conversation(
            b, brain_root, conv_root, conv_id, device, gui_titles,
            all_conv_ids=all_conv_ids, start_date=start_date, end_date=end_date, agy_meta=agy_meta,
        ))
    return tasks


def extract_text(content, with_tools=False):
    """从 Claude 消息 content（字符串或块列表）里取文字"""
    if isinstance(content, str):
        return content
    parts = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        if p.get('type') == 'text':
            parts.append(p.get('text', ''))
        elif with_tools and p.get('type') == 'tool_use':
            parts.append(f"\n[工具调用: {p.get('name')}]")
    return ''.join(parts)


def extract_claude_user_media(content):
    """从 Claude 用户消息 content 里提取图片/文档附件列表"""
    if isinstance(content, str):
        return _extract_image_files_tag_media(content)
    items = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        pt = p.get('type')
        if pt == 'image':
            src = p.get('source') if isinstance(p.get('source'), dict) else {}
            items.append((src.get('media_type') or 'image/png', ''))
        elif pt in ('document', 'file', 'audio', 'video'):
            src = p.get('source') if isinstance(p.get('source'), dict) else {}
            fname = p.get('title') or p.get('filename') or src.get('filename') or src.get('uri') or ''
            default_mt = f'{pt}/' if pt in ('audio', 'video') else ''
            items.append((src.get('media_type') or default_mt, fname))
        elif pt == 'text':
            items.extend(_extract_image_files_tag_media(p.get('text', '')))
    return items


def claude_assistant(msg, t_cst, assistant_by_id):
    """
    一行 assistant 记录：新请求返回 (消息, 模型)；
    一条 API 回复会按内容块拆成多行、每行带同一份 usage，同一 message.id 的后续行只并文字，返回 None
    """
    model_id = msg.get('model', '')
    if model_id == '<synthetic>':
        return None
    out_text = extract_text(msg.get('content', []), with_tools=True)
    msg_id = msg.get('id')
    if msg_id and msg_id in assistant_by_id:
        prev = assistant_by_id[msg_id]
        if out_text:
            prev["content"] = out_text if prev["content"] == "模型已回复" else prev["content"] + out_text
        return None

    usage = msg.get('usage') or {}
    split = usage.get('cache_creation') or {}
    cw_total = usage.get('cache_creation_input_tokens', 0)
    cw1h = split.get('ephemeral_1h_input_tokens', 0)
    cw5m = split.get('ephemeral_5m_input_tokens', cw_total - cw1h)
    item = make_message(
        "assistant", out_text or "模型已回复", t_cst, model_id,
        inp=usage.get('input_tokens', 0), outp=usage.get('output_tokens', 0),
        cr=usage.get('cache_read_input_tokens', 0), cw5m=cw5m, cw1h=cw1h)
    if msg_id:
        assistant_by_id[msg_id] = item
    return item, model_id


def collect_claude_subagents(session_path, global_seen_ids=None):
    """子代理日志在 <会话ID>/subagents/agent-*.jsonl，旁边的 .meta.json 记着 agentType 和任务描述"""
    subs = []
    for p in sorted(glob.glob(os.path.join(session_path[:-len('.jsonl')], 'subagents', 'agent-*.jsonl'))):
        meta = {}
        try:
            with open(p[:-len('.jsonl')] + '.meta.json', 'r', encoding='utf-8') as f:
                meta = json.load(f)
        except (OSError, ValueError):
            pass
        requests, models, by_id = [], [], {}
        for d in iter_jsonl(p):
            msg = d.get('message')
            if d.get('type') == 'assistant' and isinstance(msg, dict):
                mid = msg.get('id')
                if mid and global_seen_ids is not None:
                    if mid in global_seen_ids:
                        continue
                    global_seen_ids.add(mid)
                r = claude_assistant(msg, parse_iso_cst(d.get('timestamp')), by_id)
                if r:
                    requests.append(r[0])
                    models.append(r[1])
        name = os.path.basename(p)[len('agent-'):-len('.jsonl')]
        label = '：'.join(x for x in (meta.get('agentType'), meta.get('description')) if x) or name[:8]
        subs.append(subagent_message(label, requests, models))
    return subs


def _parse_claude_file(fpath, device, global_seen_msg_ids, start_date=None, end_date=None):
    proj_dir = fpath.split(os.sep)[-2]
    first_time = last_time = None
    cwd = None
    messages = []
    user_questions = []
    model_counts = {}
    last_model_id = ""
    last_effort = ""
    # 一条 API 回复会按内容块拆成多行，每行带同一份 usage；按 message.id 合并，避免重复计费
    assistant_by_id = {}
    # 早期版本把子代理（sidechain）记录写在主会话文件里，按 agentId 分组并进父会话
    side_requests, side_by_id = {}, {}

    for d in iter_jsonl(fpath):
        if d.get('isSidechain'):
            msg = d.get('message')
            if d.get('type') == 'assistant' and isinstance(msg, dict):
                mid = msg.get('id')
                if mid and mid in global_seen_msg_ids:
                    continue
                if mid:
                    global_seen_msg_ids.add(mid)
                r = claude_assistant(msg, parse_iso_cst(d.get('timestamp')), side_by_id)
                if r:
                    side_requests.setdefault(d.get('agentId') or 'sidechain', []).append(r)
            continue
        if not cwd and d.get('cwd'):
            cwd = d['cwd']

        t_cst = parse_iso_cst(d.get('timestamp') or d.get('created_at'))
        if t_cst:
            first_time = first_time or t_cst
            last_time = t_cst

        m_type = d.get('type')
        msg = d.get('message')
        if m_type == 'user' and not d.get('isMeta'):
            raw_content = msg.get('content') if isinstance(msg, dict) else msg
            text = extract_text(raw_content)
            media_tags = format_media_tags(extract_claude_user_media(raw_content))
            if (text or media_tags) and not (text and not media_tags and text.lstrip().startswith(INJECTED_PREFIXES)):
                q = clean_text(text, max_len=80) or ' '.join(media_tags)
                if q:
                    msg_text = attach_media_tags(strip_user_wrappers(text), media_tags) or text
                    user_questions.append(q)
                    messages.append(make_message("user", msg_text, t_cst))
        elif m_type == 'assistant' and isinstance(msg, dict):
            mid = msg.get('id')
            is_dup = False
            if mid:
                if mid in global_seen_msg_ids:
                    is_dup = True
                else:
                    global_seen_msg_ids.add(mid)
            if is_dup:
                # 分支或克隆副本中已计费的消息不重复计算 Token 和费用，仅保留文本
                fake_msg = dict(msg)
                fake_msg['usage'] = {'input_tokens': 0, 'output_tokens': 0, 'cache_read_input_tokens': 0}
                r = claude_assistant(fake_msg, t_cst, assistant_by_id)
            else:
                r = claude_assistant(msg, t_cst, assistant_by_id)
            if r:
                messages.append(r[0])
                model_counts[r[1]] = model_counts.get(r[1], 0) + 1
            if msg.get('model') and msg.get('model') != '<synthetic>':
                lm, le = _split_model_and_effort(msg.get('model'), d.get('effort') or '')
                last_model_id, last_effort = _update_last_model_state(last_model_id, last_effort, lm, le)

    # 没有模型回复的会话（中断、空跑）不算任务
    if not model_counts or not user_questions:
        return []
    if start_date is not None and end_date is not None:
        if not in_date_range(first_time, last_time, start_date, end_date):
            return []
    if not first_time:
        first_time = datetime.datetime.now(CST)
        last_time = last_time or first_time

    sid = os.path.basename(fpath)[:-len('.jsonl')]
    model_name = lookup_model(max(model_counts, key=model_counts.get))[0]
    proj_short = os.path.basename((cwd or '').rstrip('/\\')) or proj_dir.split('-')[-1]
    task_title = f"[{proj_short}] {user_questions[0][:18]} ({sid[:8]})"

    subs = [subagent_message(aid[:8], [r[0] for r in rs], [r[1] for r in rs])
            for aid, rs in side_requests.items()]
    subs += collect_claude_subagents(fpath, global_seen_msg_ids)
    return build_tasks("claude", sid, model_name, task_title,
                       first_time, last_time, user_questions, messages, device, subs,
                       workspace_path=cwd, client_kind="claude-cli",
                       last_model=last_model_id, reasoning_effort=last_effort)


def collect_claude_tasks(start_date, end_date, device):
    pattern = os.path.expanduser('~/.claude/projects/*/*.jsonl')
    tasks = []
    global_seen_msg_ids = set()

    for fpath in sorted(glob.glob(pattern)):
        if not modified_since(fpath, start_date):
            continue
        tasks.extend(_parse_claude_file(fpath, device, global_seen_msg_ids, start_date, end_date))
    return [t for t in tasks if start_date <= datetime.date.fromisoformat(t["task_date"]) <= end_date]


def load_codex_titles():
    """Codex 桌面版的会话标题：session_index.jsonl 里同一 id 可能有多行，取最后一行"""
    titles = {}
    path = os.path.expanduser('~/.codex/session_index.jsonl')
    if os.path.exists(path):
        for d in iter_jsonl(path):
            if d.get('id') and d.get('thread_name'):
                titles[d['id']] = d['thread_name'].strip()
    return titles


def codex_meta(fpath):
    """会话文件开头的 session_meta"""
    for i, d in enumerate(iter_jsonl(fpath)):
        if d.get('type') == 'session_meta':
            return d.get('payload') or {}
        if i >= 5:
            break
    return None


def codex_spawn(meta):
    """source 为 {"subagent": {"thread_spawn": {...}}} 时取 thread_spawn；review、compact 等是纯字符串，没有父会话字段"""
    src = meta.get('source')
    sub = src.get('subagent') if isinstance(src, dict) else None
    spawn = sub.get('thread_spawn') if isinstance(sub, dict) else None
    return spawn if isinstance(spawn, dict) else {}


def codex_parent_id(meta):
    """session_id 按官方定义等于根线程 ID；缺省时退回 parent_thread_id"""
    root = meta.get('session_id')
    if root and root != meta.get('id'):
        return root
    return meta.get('parent_thread_id') or codex_spawn(meta).get('parent_thread_id')


def codex_subagent_label(meta):
    spawn = codex_spawn(meta)
    role = meta.get('agent_role') or spawn.get('agent_role')
    nick = meta.get('agent_nickname') or spawn.get('agent_nickname')
    if role and nick:
        return f"{role}（{nick}）"
    return role or nick or meta.get('thread_source') or 'subagent'


def _parse_codex_rollout(fpath, return_last_state=False):
    """解析单个 Codex rollout-*.jsonl，默认返回 6 元组；return_last_state=True 时追加 (last_model, last_effort)"""
    has_tur = False
    meta = None
    first_time = last_time = None
    messages = []
    user_questions = []
    turn_model = {}
    turn_effort = {}
    last_ctx_model = ""
    last_ctx_effort = ""
    last_model_id = ""
    last_effort = ""
    model_counts = {}
    seen_responses = set()
    seen_totals = set()
    pending_text, pending_tools = [], []

    for d in iter_jsonl(fpath):
        t_cst = parse_iso_cst(d.get('timestamp'))
        p = d.get('payload') or {}
        d_type = d.get('type')

        if d_type == 'session_meta':
            if meta is None:
                meta = p
            continue
        if d_type == 'event_msg' and p.get('type') == 'thread_settings_applied':
            continue
        if t_cst:
            first_time = first_time or t_cst
            last_time = t_cst

        if d_type == 'turn_context':
            turn_id = p.get('turn_id')
            ctx_model = str(p.get('model') or '').strip()
            ctx_effort = _normalize_effort_value(p.get('effort') or p.get('reasoning_effort') or '')
            prev_ctx_model = last_ctx_model
            turn_model[turn_id] = ctx_model
            if ctx_effort:
                turn_effort[turn_id] = ctx_effort
                last_ctx_effort = ctx_effort
            elif ctx_model and prev_ctx_model and ctx_model != prev_ctx_model:
                turn_effort[turn_id] = ""
                last_ctx_effort = ""
            if ctx_model:
                last_ctx_model = ctx_model
        elif d_type == 'event_msg' and p.get('type') == 'item_completed' \
                and (p.get('item') or {}).get('type') == 'UserMessage':
            text_parts = []
            media_items = []
            for c in p['item'].get('content', []) or []:
                if not isinstance(c, dict):
                    continue
                ct = c.get('type')
                if ct in ('image', 'input_image', 'local_image'):
                    media_items.append(('image/png', c.get('path') or c.get('image_url') or ''))
                elif ct in ('file', 'input_file', 'document', 'audio', 'video'):
                    default_mt = f'{ct}/' if ct in ('audio', 'video') else ''
                    media_items.append((c.get('mime_type') or default_mt, c.get('filename') or c.get('path') or ''))
                elif c.get('text'):
                    text_parts.append(c.get('text', ''))
            for img_p in (p['item'].get('local_images') or p['item'].get('images') or []):
                media_items.append(('image/png', img_p if isinstance(img_p, str) else ''))
            text = ''.join(text_parts)
            media_tags = format_media_tags(media_items)
            q = clean_text(text, max_len=80) or ' '.join(media_tags)
            if q:
                user_questions.append(q)
                messages.append(make_message("user", attach_media_tags(text, media_tags), t_cst))
        elif d_type == 'response_item':
            r_type = p.get('type')
            if r_type == 'message' and p.get('role') == 'assistant':
                pending_text.append(''.join(
                    c.get('text', '') for c in p.get('content', []) if isinstance(c, dict)))
            elif r_type in ('custom_tool_call', 'function_call'):
                pending_tools.append(p.get('name') or 'tool')
            elif r_type == 'web_search_call':
                pending_tools.append('web_search')
        elif d_type == 'token_usage_record':
            has_tur = True
            rid = p.get('response_id')
            if rid in seen_responses:
                continue
            seen_responses.add(rid)
            u = p.get('usage') or {}
            model_id = turn_model.get(p.get('turn_id')) or next(reversed(turn_model.values()), '')
            cached = u.get('cached_input_tokens', 0)
            cw = u.get('cache_write_input_tokens', 0)
            text = '\n\n'.join(x for x in pending_text if x.strip())
            text += ''.join(f"\n[工具调用: {name}]" for name in pending_tools)
            messages.append(make_message(
                "assistant", text.strip() or "模型已回复", t_cst, model_id,
                inp=max(u.get('input_tokens', 0) - cached - cw, 0), outp=u.get('output_tokens', 0),
                cr=cached, cw5m=cw))
            model_counts[model_id] = model_counts.get(model_id, 0) + 1
            tid = p.get('turn_id')
            eff_hint = turn_effort[tid] if tid in turn_effort else last_ctx_effort
            lm, le = _split_model_and_effort(model_id or last_ctx_model, eff_hint)
            last_model_id, last_effort = _update_last_model_state(last_model_id, last_effort, lm, le)
            pending_text, pending_tools = [], []
        elif not has_tur and d_type == 'event_msg' and p.get('type') == 'token_count':
            info = p.get('info') or {}
            u = info.get('last_token_usage') or {}
            if not u or (not u.get('input_tokens') and not u.get('output_tokens')):
                continue
            tot_tok = (info.get('total_token_usage') or {}).get('total_tokens')
            if tot_tok and tot_tok in seen_totals:
                continue
            if tot_tok:
                seen_totals.add(tot_tok)
            model_id = turn_model.get(p.get('turn_id')) or next(reversed(turn_model.values()), '')
            cached = u.get('cached_input_tokens', 0)
            cw = u.get('cache_write_input_tokens', 0)
            text = '\n\n'.join(x for x in pending_text if x.strip())
            text += ''.join(f"\n[工具调用: {name}]" for name in pending_tools)
            messages.append(make_message(
                "assistant", text.strip() or "模型已回复", t_cst, model_id,
                inp=max(u.get('input_tokens', 0) - cached - cw, 0), outp=u.get('output_tokens', 0),
                cr=cached, cw5m=cw))
            model_counts[model_id] = model_counts.get(model_id, 0) + 1
            tid = p.get('turn_id')
            eff_hint = turn_effort[tid] if tid in turn_effort else last_ctx_effort
            lm, le = _split_model_and_effort(model_id or last_ctx_model, eff_hint)
            last_model_id, last_effort = _update_last_model_state(last_model_id, last_effort, lm, le)
            pending_text, pending_tools = [], []

    if return_last_state:
        return meta, first_time, last_time, user_questions, messages, model_counts, last_model_id, last_effort
    return meta, first_time, last_time, user_questions, messages, model_counts


def collect_codex_tasks(start_date, end_date, device):
    """
    读 ~/.codex/sessions/**/rollout-*.jsonl 与 archived_sessions/*.jsonl：
    - 用户提问取 item_completed 里的 UserMessage（response_item 的 user 消息混有注入的上下文）
    - 每条 token_usage_record 是一次模型请求（无该记录的早期会话兼容 event_msg:token_count），按 response_id 或累计 total_tokens 去重；模型取所在 turn 的 turn_context
    - usage.input_tokens 含缓存命中与缓存写入，拆开后再计价
    - 只有用户发起的会话成任务；子代理、自动审批（guardian）等非用户线程按根会话 ID 把费用并进父会话
    """
    root = os.path.expanduser('~/.codex')
    files = glob.glob(os.path.join(root, 'sessions', '**', 'rollout-*.jsonl'), recursive=True) \
        + glob.glob(os.path.join(root, 'archived_sessions', 'rollout-*.jsonl'))
    titles = load_codex_titles()
    by_session = {}
    subs_by_id = {}

    for fpath in files:
        head_meta = codex_meta(fpath)
        if not head_meta:
            continue
        # 子代理可能早于起始日就结束、父会话还在继续，非用户线程不按修改时间跳过
        if head_meta.get('thread_source') == 'user' and not modified_since(fpath, start_date):
            continue
        meta, first_time, last_time, user_questions, messages, model_counts, last_model_id, last_effort = _parse_codex_rollout(
            fpath, return_last_state=True
        )

        if not meta:
            continue
        sid = meta.get('id') or meta.get('session_id')
        # 同一会话可能同时在 sessions 与 archived_sessions 里，保留轮数（子代理按请求数）多的那份
        if meta.get('thread_source') != 'user':
            requests = [m for m in messages if m["role"] == "assistant"]
            if requests and (sid not in subs_by_id or len(requests) >= len(subs_by_id[sid][1])):
                subs_by_id[sid] = (meta, requests, list(model_counts))
            continue
        if not (model_counts and user_questions and in_date_range(first_time, last_time, start_date, end_date)):
            continue

        proj_short = os.path.basename((meta.get('cwd') or '').rstrip('/\\')) or 'codex'
        task_title = f"[{proj_short}] {titles.get(sid) or user_questions[0][:18]} ({sid[:8]})"
        args = (lookup_model(max(model_counts, key=model_counts.get))[0], task_title,
                first_time, last_time, user_questions, messages, meta.get('cwd'), last_model_id, last_effort)
        if sid not in by_session or len(user_questions) >= len(by_session[sid][4]):
            by_session[sid] = args

    # 子代理再派的子代理顺着父会话往上找，直到用户会话
    subs_for = {}
    for cid, (meta, requests, models) in subs_by_id.items():
        parent, hops = codex_parent_id(meta), 0
        while parent in subs_by_id and hops < 10:
            parent, hops = codex_parent_id(subs_by_id[parent][0]), hops + 1
        if parent in by_session:
            subs_for.setdefault(parent, []).append(subagent_message(codex_subagent_label(meta), requests, models))

    tasks = []
    for sid, args in by_session.items():
        ws_cwd, last_model_id, last_effort = args[6], args[7], args[8]
        tasks.extend(build_tasks("codex", sid, *args[:6], device, subs_for.get(sid, ()),
                                 workspace_path=ws_cwd, client_kind="codex",
                                 last_model=last_model_id, reasoning_effort=last_effort))
    return [t for t in tasks if start_date <= datetime.date.fromisoformat(t["task_date"]) <= end_date]


def collect_grok_subagents(session_dir, cwd_parent_dir):
    """
    读取父会话 subagents/*/meta.json 登记的 Grok 子代理，
    子代理会话目录在同级 cwd_parent_dir/<child_id> 下，读取其 usage.json 或 updates.jsonl 汇总请求
    """
    subs = []
    meta_files = glob.glob(os.path.join(session_dir, 'subagents', '*', 'meta.json'))
    for mf in sorted(meta_files):
        try:
            with open(mf, 'r', encoding='utf-8') as f:
                meta = json.load(f)
        except (OSError, ValueError):
            continue
        cid = meta.get('child_session_id') or meta.get('subagent_id')
        desc = meta.get('description') or 'subagent'
        model_id = meta.get('effective_model_id') or 'grok-4.7'
        child_dir = os.path.join(cwd_parent_dir, cid) if cid else None

        requests = []
        model_ids = [model_id]
        meta_start = meta.get('started_at')

        if child_dir and os.path.exists(os.path.join(child_dir, 'usage.json')):
            try:
                with open(os.path.join(child_dir, 'usage.json'), 'r', encoding='utf-8') as uf:
                    ud = json.load(uf)
                for turn in ud.get('turns') or []:
                    t_end = turn.get('endedAt')
                    if meta_start and t_end and t_end < meta_start:
                        # 过滤掉前序继承子代理的历史快照轮次，防止重复累加
                        continue
                    t_cst = parse_ts_cst(t_end)
                    m_id = turn.get('primaryModelId') or model_id
                    model_ids.append(m_id)
                    inp_total = turn.get('inputTokens', 0)
                    outp = turn.get('outputTokens', 0)
                    cr = turn.get('cachedReadTokens', 0)
                    cw = turn.get('cacheCreationTokens', 0)
                    inp = max(inp_total - cr - cw, 0)
                    requests.append(make_message('assistant', '子代理执行', t_cst, m_id, inp=inp, outp=outp, cr=cr, cw5m=cw))
            except (OSError, ValueError):
                pass

        if not requests and child_dir and os.path.exists(os.path.join(child_dir, 'updates.jsonl')):
            seen_child_prompts = {}
            for d in iter_jsonl(os.path.join(child_dir, 'updates.jsonl')):
                u = d.get('params', {}).get('update', {})
                if u.get('sessionUpdate') == 'turn_completed':
                    t_cst = parse_ts_cst(d.get('timestamp'))
                    if meta_start and t_cst:
                        t_start_cst = parse_ts_cst(meta_start)
                        if t_start_cst and t_cst < t_start_cst:
                            continue
                    pid = u.get('prompt_id') or u.get('promptId') or d.get('params', {}).get('_meta', {}).get('promptId')
                    usage = u.get('usage') or {}
                    m_usage = usage.get('modelUsage') or {}
                    m_id = next(iter(m_usage.keys()), model_id)
                    inp_total = usage.get('inputTokens', 0)
                    outp = usage.get('outputTokens', 0)
                    cr = usage.get('cachedReadTokens', 0)
                    cw = usage.get('cacheCreationTokens', 0)
                    inp = max(inp_total - cr - cw, 0)
                    msg = make_message('assistant', '子代理执行', t_cst, m_id, inp=inp, outp=outp, cr=cr, cw5m=cw)
                    if pid and pid in seen_child_prompts:
                        idx = seen_child_prompts[pid]
                        if msg['total_tokens'] >= requests[idx]['total_tokens']:
                            requests[idx] = msg
                    else:
                        if pid:
                            seen_child_prompts[pid] = len(requests)
                        model_ids.append(m_id)
                        requests.append(msg)

        if not requests:
            t_start = parse_ts_cst(meta.get('started_at'))
            requests.append(make_message('assistant', '子代理执行', t_start, model_id, inp=0, outp=0))

        sub_msg = subagent_message(desc, requests, model_ids)
        if sub_msg:
            t_start = parse_ts_cst(meta.get('started_at'))
            t_end = parse_ts_cst(meta.get('completed_at'))
            if t_start:
                sub_msg['_ts'] = t_start
            if t_end:
                sub_msg['_end'] = t_end
            subs.append(sub_msg)
    return subs


def _parse_grok_session_dir(s_dir, device, start_date=None, end_date=None):
    """解析单个 Grok 会话目录；子代理返回 'subagent'，无模型回复返回 []"""
    s_path = os.path.join(s_dir, 'summary.json')
    if not os.path.isfile(s_path):
        return []
    try:
        with open(s_path, 'r', encoding='utf-8') as f:
            summary = json.load(f)
    except (OSError, ValueError):
        return []
    if summary.get('session_kind') in ('subagent', 'subagent_resume'):
        return "subagent"

    updates_path = os.path.join(s_dir, 'updates.jsonl')
    if not os.path.exists(updates_path):
        return []

    sid = os.path.basename(s_dir)
    cwd = summary.get('info', {}).get('cwd') or urllib.parse.unquote(os.path.basename(os.path.dirname(s_dir)))
    cur_model = summary.get('current_model_id') or 'grok-4.7'

    first_time = None
    last_time = None
    messages = []
    user_questions = []
    model_counts = {}
    last_model_id = ""
    last_effort = ""

    pending_text = []
    pending_tools = []
    pending_user_text = []
    pending_user_media = []
    pending_user_ts = None
    seen_prompts = {}

    def _flush_grok_user():
        nonlocal pending_user_text, pending_user_media, pending_user_ts
        if not pending_user_text and not pending_user_media:
            return
        raw_txt = '\n'.join(pending_user_text).strip()
        inline_img_cnt = len(re.findall(r'\[Image #\d+\]', raw_txt))
        cleaned_txt = re.sub(r'\[Image #\d+\]\s*', '', raw_txt).strip()
        media_all = list(pending_user_media)
        # 若 Grok 文本带有 [Image #N] 但未伴随独立 image chunk，补足对应的图片标记
        has_img_cnt = sum(1 for mt, uri in media_all if _classify_media(mt, uri)[0] == '图片')
        if inline_img_cnt > has_img_cnt:
            media_all.extend([('image/png', '')] * (inline_img_cnt - has_img_cnt))
        tags = format_media_tags(media_all)
        q = clean_text(cleaned_txt, max_len=80) or ' '.join(tags)
        if q:
            msg_text = attach_media_tags(strip_user_wrappers(cleaned_txt), tags) or raw_txt
            if not user_questions or user_questions[-1] != q or (messages and messages[-1]["role"] != "user"):
                user_questions.append(q)
                messages.append(make_message('user', msg_text, pending_user_ts))
        pending_user_text = []
        pending_user_media = []
        pending_user_ts = None

    for d in iter_jsonl(updates_path):
        t_raw = d.get('timestamp')
        t_cst = parse_ts_cst(t_raw)
        if t_cst:
            first_time = first_time or t_cst
            last_time = t_cst

        u = d.get('params', {}).get('update', {})
        su = u.get('sessionUpdate')

        if su == 'user_message_chunk':
            content = u.get('content', {})
            if isinstance(content, dict):
                ct = content.get('type')
                if ct == 'text':
                    txt = content.get('text', '').strip()
                    if txt and not any(txt.startswith(p) for p in ('<user_info>', '<system-reminder>', 'This session is')):
                        pending_user_ts = pending_user_ts or t_cst
                        pending_user_text.append(txt)
                elif ct == 'image':
                    pending_user_ts = pending_user_ts or t_cst
                    pending_user_media.append((content.get('mimeType') or 'image/png', content.get('uri') or ''))
                elif ct in ('resource', 'resource_link', 'file', 'audio', 'video', 'document'):
                    pending_user_ts = pending_user_ts or t_cst
                    res = content.get('resource') if isinstance(content.get('resource'), dict) else {}
                    mt = content.get('mimeType') or res.get('mimeType') or (f'{ct}/' if ct in ('audio', 'video') else '')
                    uri = content.get('name') or content.get('uri') or res.get('uri') or ''
                    pending_user_media.append((mt, uri))
        elif su == 'agent_message_chunk':
            _flush_grok_user()
            content = u.get('content', {})
            if isinstance(content, dict) and content.get('type') == 'text':
                t = content.get('text', '')
                if t:
                    pending_text.append(t)
        elif su == 'tool_call':
            _flush_grok_user()
            t_name = u.get('name') or u.get('tool') or u.get('_meta', {}).get('x.ai/tool', {}).get('name') or 'tool'
            pending_tools.append(t_name)
        elif su == 'turn_completed':
            _flush_grok_user()
            pid = u.get('prompt_id') or u.get('promptId') or d.get('params', {}).get('_meta', {}).get('promptId')
            usage = u.get('usage') or {}
            m_usage = usage.get('modelUsage') or {}
            model_id = next(iter(m_usage.keys()), cur_model)
            inp_total = usage.get('inputTokens', 0)
            outp = usage.get('outputTokens', 0)
            cr = usage.get('cachedReadTokens', 0)
            cw = usage.get('cacheCreationTokens', 0)
            inp = max(inp_total - cr - cw, 0)

            text = ''.join(pending_text).strip()
            if pending_tools:
                text += ''.join(f'\n[工具调用: {name}]' for name in pending_tools)
            msg = make_message('assistant', text or '模型已回复', t_cst, model_id, inp=inp, outp=outp, cr=cr, cw5m=cw)
            if pid and pid in seen_prompts:
                idx = seen_prompts[pid]
                if msg['total_tokens'] >= messages[idx]['total_tokens']:
                    messages[idx] = msg
            else:
                if pid:
                    seen_prompts[pid] = len(messages)
                messages.append(msg)
                model_counts[model_id] = model_counts.get(model_id, 0) + 1
            lm, le = _split_model_and_effort(model_id, u.get('effort') or u.get('reasoning_effort') or '')
            last_model_id, last_effort = _update_last_model_state(last_model_id, last_effort, lm, le)
            pending_text = []
            pending_tools = []

    _flush_grok_user()

    if not (model_counts and user_questions):
        return []
    if start_date is not None and end_date is not None:
        if not in_date_range(first_time, last_time, start_date, end_date):
            return []
    if not first_time:
        first_time = datetime.datetime.now(CST)
        last_time = last_time or first_time

    model_name = lookup_model(max(model_counts, key=model_counts.get))[0]
    title = summary.get('session_summary') or summary.get('generated_title')
    proj_short = os.path.basename((cwd or '').rstrip('/\\')) or 'grok'
    task_title = f'[{proj_short}] {title or user_questions[0][:18]} ({sid[:8]})'

    cwd_parent_dir = os.path.dirname(s_dir)
    subs = collect_grok_subagents(s_dir, cwd_parent_dir)
    fallback_grok_lm, fallback_grok_le = _split_model_and_effort(cur_model)
    return build_tasks('grok', sid, model_name, task_title, first_time, last_time, user_questions, messages, device, subs,
                       workspace_path=cwd, client_kind="grok-cli",
                       last_model=last_model_id or fallback_grok_lm,
                       reasoning_effort=last_effort or (fallback_grok_le if not last_model_id else ""))


def collect_grok_tasks(start_date, end_date, device):
    """
    读 ~/.grok/sessions/*/*/summary.json 与 updates.jsonl：
    - 主会话为 session_kind 不为 subagent / subagent_resume 的目录
    - 用户提问取 user_message_chunk（排除注入的系统提醒与提示词）
    - 每条 turn_completed 是一次模型请求响应，提取 usage 中的 inputTokens、outputTokens 与 cachedReadTokens
    - 子代理通过 subagents/*/meta.json 挂到父会话，Token 和费用并入父会话，不单独成任务
    """
    root = os.path.expanduser('~/.grok/sessions')
    if not os.path.exists(root):
        return []
    summaries = glob.glob(os.path.join(root, '*', '*', 'summary.json'))
    tasks = []

    child_ids = set()
    for s_path in summaries:
        s_dir = os.path.dirname(s_path)
        for sub_meta in glob.glob(os.path.join(s_dir, 'subagents', '*', 'meta.json')):
            try:
                with open(sub_meta, 'r', encoding='utf-8') as f:
                    sm = json.load(f)
                    cid = sm.get('child_session_id') or sm.get('subagent_id')
                    if cid:
                        child_ids.add(cid)
            except (OSError, ValueError):
                pass

    for s_path in summaries:
        s_dir = os.path.dirname(s_path)
        sid = os.path.basename(s_dir)
        if sid in child_ids:
            continue
        if not modified_since(s_path, start_date):
            continue
        res = _parse_grok_session_dir(s_dir, device, start_date, end_date)
        if isinstance(res, list):
            tasks.extend(res)

    return [t for t in tasks if start_date <= datetime.date.fromisoformat(t["task_date"]) <= end_date]


class AuthError(Exception):
    """令牌无效或过期，需要重新登录"""


def api_post(server_url, path, body, token=None, timeout=30):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{server_url.rstrip('/')}/api/v1{path}",
                                 data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def http_error_detail(e):
    try:
        return json.loads(e.read().decode('utf-8')).get('detail') or f"HTTP {e.code}"
    except (ValueError, AttributeError):
        return f"HTTP {e.code}"


def load_auth_store():
    try:
        with open(AUTH_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_auth(server_url, entry):
    """按服务地址保存令牌；entry 为 None 时删除"""
    store = load_auth_store()
    key = server_url.rstrip('/')
    if entry:
        store[key] = entry
    else:
        store.pop(key, None)
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(AUTH_FILE, 'w', encoding='utf-8') as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.chmod(AUTH_FILE, 0o600)


def saved_auth(server_url):
    return load_auth_store().get(server_url.rstrip('/'))


def prompt_auth(server_url, device, register=False):
    """交互登录或注册，成功后保存令牌并返回 {username, token}"""
    page = f"{server_url.rstrip('/')}/"
    if not sys.stdin.isatty():
        sys.exit(f"❌ 未登录看板账号，无法上报。先在终端运行：python3 {Path(__file__).name} --login\n"
                 f"   还没有账号：运行 python3 {Path(__file__).name} --register，或打开 {page} 注册")
    if not register:
        print(f"🔐 上报需要登录看板账号（{page}）")
        register = input("   还没有账号输入 r 注册，有账号直接回车登录: ").strip().lower() == 'r'

    username = input("账号: ").strip()
    password = getpass.getpass("密码: ")
    if register and password != getpass.getpass("再输一次: "):
        sys.exit("❌ 两次密码不一致")

    path = "/auth/register" if register else "/auth/login"
    try:
        data = api_post(server_url, path, {"username": username, "password": password,
                                           "kind": "client", "name": device})
    except urllib.error.HTTPError as e:
        hint = "" if register else f"\n   还没有账号：运行 python3 {Path(__file__).name} --register，或打开 {page} 注册"
        sys.exit(f"❌ {'注册' if register else '登录'}失败：{http_error_detail(e)}{hint}")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"❌ 连接服务器失败: {e}")

    entry = {"username": data["username"], "token": data["token"]}
    save_auth(server_url, entry)
    print(f"✅ 已{'注册并' if register else ''}登录 {data['username']}，令牌保存在 {AUTH_FILE}")
    return entry


def logout(server_url):
    entry = saved_auth(server_url)
    if not entry:
        print("当前未登录")
        return
    try:
        api_post(server_url, "/auth/logout", {}, entry["token"])
    except (urllib.error.URLError, OSError):
        pass  # 令牌已失效或连不上服务器，本地照样删除
    save_auth(server_url, None)
    print(f"已退出 {entry.get('username')}")


def report_in_chunks(server_url, token, all_tasks, chunk_size=20):
    """分批上报，返回 (新增, 更新, 跳过, 失败批次数)；令牌失效时抛 AuthError"""
    tot_inserted = tot_updated = tot_skipped = failed = 0
    n_chunks = (len(all_tasks) - 1) // chunk_size + 1

    for i in range(0, len(all_tasks), chunk_size):
        chunk = all_tasks[i:i + chunk_size]
        try:
            data = api_post(server_url, "/tasks/report", {"tasks": chunk}, token)
            tot_inserted += data.get('inserted', 0)
            tot_updated += data.get('updated', 0)
            tot_skipped += data.get('skipped', 0)
            skipped = f", 过期或已属其他账号跳过 {data['skipped']}" if data.get('skipped') else ""
            print(f"  📦 批次 {i // chunk_size + 1}/{n_chunks}: 上报 {len(chunk)} 条 "
                  f"(新增 {data.get('inserted')}, 更新 {data.get('updated')}{skipped})")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise AuthError(http_error_detail(e))
            failed += 1
            print(f"  ❌ 批次上报失败 (HTTP {e.code}): {e.read().decode('utf-8', errors='ignore')}", file=sys.stderr)
        except (urllib.error.URLError, OSError) as e:
            failed += 1
            print(f"  ❌ 连接服务器失败: {e}", file=sys.stderr)

    return tot_inserted, tot_updated, tot_skipped, failed


# ==================== 实时 Hook 单会话同步与配置管理 ====================

def load_hook_config():
    """读取 ~/.config/ai-task-dashboard/hook_config.json，并与默认配置合并"""
    cfg = {
        "enabled": DEFAULT_HOOK_CONFIG["enabled"],
        "sync_on_start": DEFAULT_HOOK_CONFIG["sync_on_start"],
        "sync_on_finish": DEFAULT_HOOK_CONFIG["sync_on_finish"],
        "finish_delay_sec": DEFAULT_HOOK_CONFIG["finish_delay_sec"],
        "tools": dict(DEFAULT_HOOK_CONFIG["tools"]),
    }
    try:
        with open(HOOK_CONFIG_FILE, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for k in ("enabled", "sync_on_start", "sync_on_finish"):
                if isinstance(raw.get(k), bool):
                    cfg[k] = raw[k]
            if isinstance(raw.get("finish_delay_sec"), (int, float)) and raw["finish_delay_sec"] >= 0:
                cfg["finish_delay_sec"] = float(raw["finish_delay_sec"])
            if isinstance(raw.get("tools"), dict):
                for tool in HOOK_TOOLS:
                    if isinstance(raw["tools"].get(tool), bool):
                        cfg["tools"][tool] = raw["tools"][tool]
    except (OSError, ValueError):
        pass
    return cfg


def save_hook_config(cfg):
    HOOK_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(HOOK_CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def log_hook_event(message):
    """写入轻量滚动日志到 ~/.config/ai-task-dashboard/hook_sync.log，绝不向外抛异常"""
    try:
        HOOK_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        if HOOK_LOG_FILE.exists() and HOOK_LOG_FILE.stat().st_size > HOOK_LOG_MAX_BYTES:
            data = HOOK_LOG_FILE.read_bytes()
            HOOK_LOG_FILE.write_bytes(data[-(HOOK_LOG_MAX_BYTES // 2):])
        ts = datetime.datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')
        with open(HOOK_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def _infer_agy_paths(session_id, transcript_path=None):
    """定位单个 Antigravity 会话的 (transcript_full_path, brain_root, conv_root, summaries_db)"""
    candidates = []
    if transcript_path:
        tp = Path(os.path.expanduser(str(transcript_path)))
        # Hook 传入的可能是 transcript.jsonl，优先定位同目录的 transcript_full.jsonl
        full_tp = tp.parent / 'transcript_full.jsonl'
        resolved_tp = full_tp if full_tp.is_file() else (tp if tp.is_file() else full_tp)
        # 向上寻找 brain 目录
        brain_root = None
        for parent in resolved_tp.parents:
            if parent.name == 'brain':
                brain_root = parent
                break
        if brain_root is not None:
            agy_base = brain_root.parent
            candidates.append((str(resolved_tp), str(brain_root), str(agy_base / 'conversations'),
                               str(agy_base / 'conversation_summaries.db')))

    for root in AGY_ROOTS:
        agy_base = Path(os.path.expanduser(root))
        brain_root = agy_base / 'brain'
        full_tp = brain_root / session_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        candidates.append((str(full_tp), str(brain_root), str(agy_base / 'conversations'),
                           str(agy_base / 'conversation_summaries.db')))

    for item in candidates:
        if os.path.isfile(item[0]):
            return item
    return candidates[0] if candidates else (None, None, None, None)


def _find_agy_parent_session(brain_root, session_id):
    """查找子代理所属的父会话 ID；不是子代理则返回 None"""
    if not brain_root or not os.path.isdir(brain_root):
        return None
    for p in glob.glob(os.path.join(brain_root, '*')):
        cid = os.path.basename(p)
        if cid == session_id:
            continue
        for info in agy_subagent_infos(brain_root, cid):
            if info.get('conversationId') == session_id:
                return cid
    return None


def _is_agy_subagent(brain_root, session_id):
    return _find_agy_parent_session(brain_root, session_id) is not None


def _collect_single_antigravity_task(session_id, device, transcript_path=None):
    tp, brain_root, conv_root, summaries_db = _infer_agy_paths(session_id, transcript_path)
    if brain_root and _is_agy_subagent(brain_root, session_id):
        return "subagent"
    if not tp or not os.path.isfile(tp):
        return []
    agy_meta = load_agy_meta()
    if summaries_db and os.path.isfile(summaries_db):
        agy_meta.update(_load_agy_meta_from(summaries_db))
    gui_titles = {cid: info["title"] for cid, info in agy_meta.items() if info.get("title")}
    return _parse_agy_conversation(tp, brain_root, conv_root, session_id, device, gui_titles, agy_meta=agy_meta)


def _collect_single_claude_task(session_id, device, transcript_path=None):
    fpath = None
    if transcript_path:
        cand = os.path.expanduser(str(transcript_path))
        if os.path.isfile(cand):
            fpath = cand
    if not fpath:
        matches = sorted(glob.glob(os.path.expanduser(f'~/.claude/projects/*/{session_id}.jsonl')))
        if matches:
            fpath = matches[-1]
    if not fpath:
        return []
    return _parse_claude_file(fpath, device, set())


def _collect_single_codex_task(session_id, device, transcript_path=None):
    root = os.path.expanduser('~/.codex')
    target_path = None
    if transcript_path:
        cand = os.path.expanduser(str(transcript_path))
        if os.path.isfile(cand):
            target_path = cand
    all_files = glob.glob(os.path.join(root, 'sessions', '**', 'rollout-*.jsonl'), recursive=True) \
        + glob.glob(os.path.join(root, 'archived_sessions', 'rollout-*.jsonl'))
    if not target_path:
        for fp in sorted(all_files, key=lambda p: os.path.getmtime(p), reverse=True):
            if session_id in os.path.basename(fp):
                target_path = fp
                break
        if not target_path:
            for fp in sorted(all_files, key=lambda p: os.path.getmtime(p), reverse=True):
                m = codex_meta(fp)
                if m and (m.get('id') == session_id or m.get('session_id') == session_id):
                    target_path = fp
                    break
    if not target_path:
        return []

    meta, first_time, last_time, user_questions, messages, model_counts, last_model_id, last_effort = _parse_codex_rollout(
        target_path, return_last_state=True
    )
    if not meta:
        return []
    if meta.get('thread_source') != 'user':
        return "subagent"
    if not (model_counts and user_questions):
        return []

    sid = meta.get('id') or meta.get('session_id') or session_id
    titles = load_codex_titles()
    # 收集挂载到该会话的非用户子代理线程（限制为最近 3 天修改，保持单会话速度）
    cutoff_date = (datetime.datetime.now(CST) - datetime.timedelta(days=3)).date()
    subs_by_id = {}
    for fp in all_files:
        if fp == target_path or not modified_since(fp, cutoff_date):
            continue
        hm = codex_meta(fp)
        if not hm or hm.get('thread_source') == 'user':
            continue
        sm, _, _, _, s_msgs, s_models = _parse_codex_rollout(fp)
        if not sm:
            continue
        csid = sm.get('id') or sm.get('session_id')
        reqs = [m for m in s_msgs if m["role"] == "assistant"]
        if reqs and (csid not in subs_by_id or len(reqs) >= len(subs_by_id[csid][1])):
            subs_by_id[csid] = (sm, reqs, list(s_models))

    subs = []
    for cid, (sm, reqs, s_models) in subs_by_id.items():
        parent, hops = codex_parent_id(sm), 0
        while parent in subs_by_id and hops < 10:
            parent, hops = codex_parent_id(subs_by_id[parent][0]), hops + 1
        if parent == sid:
            subs.append(subagent_message(codex_subagent_label(sm), reqs, s_models))

    if not first_time:
        first_time = datetime.datetime.now(CST)
        last_time = last_time or first_time
    proj_short = os.path.basename((meta.get('cwd') or '').rstrip('/\\')) or 'codex'
    task_title = f"[{proj_short}] {titles.get(sid) or user_questions[0][:18]} ({sid[:8]})"
    model_name = lookup_model(max(model_counts, key=model_counts.get))[0]
    return build_tasks("codex", sid, model_name, task_title, first_time, last_time, user_questions, messages, device, subs,
                       workspace_path=meta.get('cwd'), client_kind="codex",
                       last_model=last_model_id, reasoning_effort=last_effort)


def _collect_single_grok_task(session_id, device, transcript_path=None):
    root = os.path.expanduser('~/.grok/sessions')
    s_dir = None
    if transcript_path:
        p = Path(os.path.expanduser(str(transcript_path)))
        if p.is_file():
            s_dir = str(p.parent)
        elif p.is_dir():
            s_dir = str(p)
    if not s_dir and os.path.isdir(root):
        matches = glob.glob(os.path.join(root, '*', session_id, 'summary.json'))
        if matches:
            s_dir = os.path.dirname(matches[-1])
    if not s_dir:
        return []
    return _parse_grok_session_dir(s_dir, device)


def collect_single_session_tasks(source, session_id, device, transcript_path=None):
    """按 (source, session_id) 精准解析单个会话，返回任务列表；若为子代理返回 'subagent'"""
    if source == "antigravity":
        return _collect_single_antigravity_task(session_id, device, transcript_path)
    if source == "claude":
        return _collect_single_claude_task(session_id, device, transcript_path)
    if source == "codex":
        return _collect_single_codex_task(session_id, device, transcript_path)
    if source == "grok":
        return _collect_single_grok_task(session_id, device, transcript_path)
    return []


def _lookup_model_name_offline(raw_model):
    """仅查本地静态/自定义/磁盘缓存表解析友好模型名，绝不联网或输出未知告警"""
    raw = str(raw_model or '').strip()
    if not raw or raw.lower() in ('auto', 'default', 'unknown'):
        return None
    cand = _EFFORT_SUFFIX_RE.sub('', raw).strip()
    norm = cand.lower().replace(' ', '-')
    dynamic_prices = get_dynamic_pricing(allow_remote=False) or {}
    custom_map = load_custom_pricing()
    custom = _resolve_custom_entry(norm, custom_map, dynamic_prices)
    if custom:
        return custom[0]
    base_name, base_price, _ = _lookup_base(norm, dynamic_prices)
    if base_price is not None:
        return base_name
    return cand


def _resolve_placeholder_model_name(source, model_hint, session_id, transcript_path=None):
    """开始同步占位阶段尽力解析友好模型名，仅读本地缓存不触发联网拉取或未知模型警告"""
    hit = _lookup_model_name_offline(model_hint)
    if hit:
        return hit

    if source == "antigravity":
        tp, _, conv_root, _ = _infer_agy_paths(session_id, transcript_path)
        if conv_root:
            _, db_models, _ = _load_agy_db_all(session_id, conv_root)
            if db_models:
                last_mid = db_models[max(db_models.keys())]
                return _lookup_model_name_offline(last_mid) or last_mid
        if tp and os.path.isfile(tp):
            last_cand = None
            for d in iter_jsonl(tp):
                if d.get('type') == 'USER_INPUT':
                    for seg in d.get('content', '').split('<USER_SETTINGS_CHANGE>')[1:]:
                        m = MODEL_CHANGE_RE.search(seg.split('</USER_SETTINGS_CHANGE>')[0])
                        if m:
                            c = _EFFORT_SUFFIX_RE.sub('', m.group(1)).strip().lower().replace(' ', '-')
                            if c:
                                last_cand = c
            if last_cand:
                return _lookup_model_name_offline(last_cand) or last_cand
    return "待定"


def _extract_hook_fields(source, payload):
    """从四工具异构 hook stdin JSON 中统一提取 (session_id, transcript_path, cwd, prompt, model_hint)"""
    session_id = (
        payload.get("conversationId")
        or payload.get("session_id")
        or payload.get("sessionId")
        or os.getenv("GROK_SESSION_ID")
        or ""
    ).strip()
    transcript_path = payload.get("transcriptPath") or payload.get("transcript_path") or None
    ws_paths = payload.get("workspacePaths")
    cwd = (
        payload.get("cwd")
        or payload.get("workspaceRoot")
        or (ws_paths[0] if isinstance(ws_paths, list) and ws_paths else "")
        or os.getenv("GROK_WORKSPACE_ROOT")
        or ""
    )
    prompt = payload.get("lastUserInput") or payload.get("prompt") or ""
    if isinstance(prompt, dict):
        prompt = prompt.get("text") or ""
    prompt = str(prompt or "").strip()
    model_hint = payload.get("modelName") or payload.get("model") or ""
    return session_id, transcript_path, cwd, prompt, model_hint


def _build_running_placeholder_task(source, session_id, device, cwd, prompt, model_hint, now_cst, event_iso,
                                    transcript_path=None, split_from_task=None):
    """构造开始同步阶段的 0 Token 进行中占位任务（新会话首轮或跨天追问新自然日）"""
    q = clean_text(prompt, max_len=80) if prompt else ""
    short_id = session_id[:8]
    proj_short = os.path.basename((cwd or '').rstrip('/\\')) or source
    model_name = _resolve_placeholder_model_name(source, model_hint, session_id, transcript_path)

    if split_from_task is not None:
        d = now_cst.date()
        cur_sid = f"{session_id}_{d.strftime('%Y%m%d')}"
        cur_short = f"{short_id}_{d.strftime('%m%d')}"
        base_title = re.sub(r'\s*\(续 \d{2}-\d{2}\)$', '', split_from_task.get("task_name") or "")
        task_title = f"{base_title} (续 {d.strftime('%m-%d')})" if base_title else f"[{proj_short}] {q[:18] or short_id} ({cur_short})"
        if model_name == "待定" and split_from_task.get("model_name"):
            model_name = split_from_task["model_name"]
    else:
        cur_sid = session_id
        cur_short = short_id
        if source == "antigravity":
            gui_title = load_agy_titles().get(session_id, '')
            first_sent = (q or proj_short)[:18]
            if gui_title and gui_title != first_sent:
                task_title = f"{gui_title} [{first_sent}] ({short_id})"
            else:
                task_title = f"{gui_title or first_sent} ({short_id})"
        else:
            task_title = f"[{proj_short}] {(q or '新任务')[:18]} ({short_id})"

    msg_text = strip_user_wrappers(prompt) if prompt else ""
    msgs = []
    if msg_text:
        m = make_message("user", msg_text, now_cst)
        msgs.append({k: v for k, v in m.items() if not k.startswith('_')})

    ph_client_kind = None
    if source == "antigravity":
        tp_hint = transcript_path or (_infer_agy_paths(session_id)[0] or "")
        ph_client_kind = _infer_agy_client_kind(tp_hint)
    elif source == "codex":
        ph_client_kind = "codex"
    elif source == "claude":
        ph_client_kind = "claude-cli"
    elif source == "grok":
        ph_client_kind = "grok-cli"

    time_str = now_cst.strftime('%H:%M')
    return {
        "task_date": now_cst.date().isoformat(),
        "source": source,
        "session_id": cur_sid,
        "raw_session_id": session_id,
        "short_id": cur_short,
        "model_name": model_name,
        "last_model": (split_from_task.get("last_model") if split_from_task else None),
        "reasoning_effort": (split_from_task.get("reasoning_effort") if split_from_task else None),
        "task_name": task_title,
        "start_time": time_str,
        "end_time": time_str,
        "sort_time": now_cst.isoformat(),
        "questions": f"1、{q}" if q else "",
        "q_count": 1 if q else 0,
        "rounds_summary": "进行中",
        "rounds": 1,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_tokens": 0,
        "token_detail": "总计: 0\n输入: 0 | 输出: 0\n读缓存: 0 | 写缓存: 0",
        "cost": 0.0,
        "cost_str": "$0.00",
        "device_name": device,
        "workspace_path": cwd or None,
        "client_kind": ph_client_kind,
        "messages": msgs,
        "status": "running",
        "running_since": event_iso,
        "event_time": event_iso,
        "is_placeholder": True,
    }


def _hook_active_file():
    return HOOK_CONFIG_FILE.parent / 'hook_active.json'


def _normalize_hook_active(data):
    """兼容旧版扁平 {sid: {ts}} 结构，统一规范为 {placeholders: {...}, sessions: {...}}"""
    if not isinstance(data, dict):
        return {"placeholders": {}, "sessions": {}}
    if "placeholders" in data or "sessions" in data:
        ph = data.get("placeholders") if isinstance(data.get("placeholders"), dict) else {}
        ss = data.get("sessions") if isinstance(data.get("sessions"), dict) else {}
        return {"placeholders": dict(ph), "sessions": dict(ss)}
    # 迁移旧版扁平结构
    ph = {k: v for k, v in data.items() if isinstance(v, dict) and "ts" in v}
    return {"placeholders": ph, "sessions": {}}


def _load_hook_active():
    p = _hook_active_file()
    if not p.is_file():
        return {"placeholders": {}, "sessions": {}}
    try:
        return _normalize_hook_active(json.loads(p.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return {"placeholders": {}, "sessions": {}}


def _save_hook_active(data):
    p = _hook_active_file()
    norm = _normalize_hook_active(data)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(norm, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(tmp, p)
    except OSError:
        pass


@contextlib.contextmanager
def _hook_active_lock(timeout=1.5):
    """跨平台轻量文件锁，避免父子代理并发读写 hook_active.json 相互覆盖"""
    lock_path = _hook_active_file().with_suffix('.lock')
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield
        return
    fd = None
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 5.0:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.01)
        except OSError:
            break
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _mutate_hook_active(mutator):
    """加锁读-改-原子写 hook_active.json，避免父子代理并发写入相互覆盖"""
    with _hook_active_lock():
        state = _load_hook_active()
        res = mutator(state)
        _save_hook_active(state)
        return res


def _prune_session_state(sess, now_ts):
    subs = sess.get("running_subagents")
    if isinstance(subs, dict):
        sess["running_subagents"] = {k: v for k, v in subs.items() if now_ts - float(v or 0) <= 1800}
    else:
        sess["running_subagents"] = {}
    return sess


def _record_agy_session_start(session_id, now_ts=None):
    now_ts = time.time() if now_ts is None else float(now_ts)
    def _m(st):
        s = _prune_session_state(st["sessions"].setdefault(session_id, {}), now_ts)
        s["last_start"] = max(float(s.get("last_start") or 0), now_ts)
        s["pending_finish"] = None
        s["need_reconcile"] = True
    _mutate_hook_active(_m)


def _mark_agy_session_settled(session_id, max_start_ts=None):
    """会话完成或被对账收敛后清除待对账标记，保留 last_start 防止并发乱序"""
    def _m(st):
        s = st["sessions"].get(session_id)
        if not isinstance(s, dict):
            return
        if max_start_ts is None or float(s.get("last_start") or 0) <= float(max_start_ts):
            s["need_reconcile"] = False
    _mutate_hook_active(_m)


def _record_agy_subagent_state(parent_sid, sub_sid, running=True, now_ts=None):
    """登记/清理父会话下正在运行的子代理，返回更新后的父会话快照"""
    now_ts = time.time() if now_ts is None else float(now_ts)
    def _m(st):
        s = _prune_session_state(st["sessions"].setdefault(parent_sid, {}), now_ts)
        if running:
            s["running_subagents"][sub_sid] = now_ts
        else:
            s["running_subagents"].pop(sub_sid, None)
        return dict(s)
    return _mutate_hook_active(_m)


def _record_agy_pending_finish(session_id, stop_ts):
    now_ts = time.time()
    def _m(st):
        s = _prune_session_state(st["sessions"].setdefault(session_id, {}), now_ts)
        s["pending_finish"] = float(stop_ts) if stop_ts is not None else None
    _mutate_hook_active(_m)


def _get_agy_session_state(session_id):
    now_ts = time.time()
    st = _load_hook_active()
    s = st["sessions"].get(session_id)
    if not isinstance(s, dict):
        return {"last_start": 0.0, "running_subagents": {}, "pending_finish": None}
    return _prune_session_state(dict(s), now_ts)


AGY_IDLE_RECONCILE_GRACE_SEC = 15.0  # start 后宽限期，防止 summaries DB 尚未翻为 RUNNING 时误收敛


def _collect_agy_reconcile_roots(conv_root=None, brain_root=None, scan_all_roots=False):
    """汇总待对账的 Antigravity 目录元组：(conv_root, brain_root, summaries_db)"""
    roots = []
    seen = set()

    def _add(cr, br, sdb=None):
        if cr is None and br is None:
            return
        if cr is None and br is not None:
            cr = os.path.join(os.path.dirname(br), 'conversations')
        if br is None and cr is not None:
            br = os.path.join(os.path.dirname(cr), 'brain')
        if sdb is None and cr is not None:
            sdb = os.path.join(os.path.dirname(cr), 'conversation_summaries.db')
        key = (os.path.normcase(os.path.abspath(cr)), os.path.normcase(os.path.abspath(br)))
        if key not in seen:
            seen.add(key)
            roots.append((cr, br, sdb))

    _add(conv_root, brain_root)
    if scan_all_roots or not roots:
        for root in AGY_ROOTS:
            base = os.path.expanduser(root)
            _add(os.path.join(base, 'conversations'),
                 os.path.join(base, 'brain'),
                 os.path.join(base, 'conversation_summaries.db'))
    return roots


def _parse_utc_ts(raw_val):
    """将 SQLite/Go 格式的时间戳字符串转为 epoch 秒（截断纳秒兼容低版本 Python），失败返回 None"""
    if not raw_val:
        return None
    s = str(raw_val).strip().replace(' ', 'T')
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    s = re.sub(r'(\.\d{6})\d+', r'\1', s)
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _get_agy_summary_info(session_id, roots):
    """
    跨指定 Antigravity 根目录主键点查 conversation_summaries.db 的运行状态与 last_modified_time。
    返回 (state, max_last_mod_ts)：
    - 任一库仍为运行中（RUNNING 或 not_fully_idle != 0）即保守返回 ('running', None)；
    - 仅当所有可读库均无运行态且至少一库明确为 ('CASCADE_RUN_STATUS_IDLE', 0) 时返回 ('idle', max_last_mod_ts)；
    - 本机未查到或读取失败返回 (None, None)。
    """
    import sqlite3
    saw_idle = False
    max_mod_ts = None
    for _, _, summaries_db in roots:
        if not summaries_db or not os.path.isfile(summaries_db):
            continue
        conn = None
        try:
            conn = sqlite3.connect(f"file:{summaries_db}?mode=ro", uri=True, timeout=0.5)
            try:
                row = conn.execute(
                    "SELECT status, not_fully_idle, last_modified_time FROM conversation_summaries WHERE conversation_id = ?",
                    (session_id,),
                ).fetchone()
                raw_mod = row[2] if row and len(row) > 2 else None
            except sqlite3.OperationalError:
                row = conn.execute(
                    "SELECT status, not_fully_idle FROM conversation_summaries WHERE conversation_id = ?",
                    (session_id,),
                ).fetchone()
                raw_mod = None
            if not row:
                continue
            status, not_fully_idle = row[0] or "", int(row[1] or 0)
            if status == "CASCADE_RUN_STATUS_RUNNING" or not_fully_idle != 0:
                return "running", None
            if status == "CASCADE_RUN_STATUS_IDLE" and not_fully_idle == 0:
                saw_idle = True
                mod_ts = _parse_utc_ts(raw_mod)
                if mod_ts is not None and (max_mod_ts is None or mod_ts > max_mod_ts):
                    max_mod_ts = mod_ts
        except Exception:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return ("idle", max_mod_ts) if saw_idle else (None, None)


def _is_agy_rolled_back_empty_in_roots(session_id, roots, age_sec=0.0):
    """在指定目录列表中按 root 独立核对：判断是否已回滚为空轨迹（steps 表 0 行）或已被彻底删除"""
    import sqlite3
    found_empty_db = False
    found_brain_dir = False
    for conv_root, brain_root, _ in roots:
        has_brain = bool(brain_root and os.path.isdir(os.path.join(brain_root, session_id)))
        if has_brain:
            found_brain_dir = True
        dbp = os.path.join(conv_root, f"{session_id}.db") if conv_root else None
        if not dbp or not os.path.isfile(dbp):
            # 若某目录下存在 brain/<sid> 但尚无 .db（可能是另一根目录刚新建尚未落盘），保守不判空
            if has_brain:
                return False
            continue
        conn = None
        try:
            conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=0.5)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "steps" not in tables:
                return False
            step_cnt = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
            if step_cnt > 0:
                return False
            found_empty_db = True
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    if found_empty_db:
        return True
    # 会话被删除后各目录下均无 conversations/<sid>.db 与 brain/<sid>（留 5s 缓冲避免新建落盘竞态）
    if age_sec >= 5.0 and not found_brain_dir:
        return True
    return False


def _is_agy_rolled_back_empty(session_id, conv_root=None, brain_root=None, age_sec=0.0):
    """判断 Antigravity 会话是否已回滚为空轨迹（steps 表 0 行）或已被彻底删除"""
    roots = _collect_agy_reconcile_roots(conv_root=conv_root, brain_root=brain_root, scan_all_roots=False)
    return _is_agy_rolled_back_empty_in_roots(session_id, roots, age_sec=age_sec)


def _post_report_items_batched(server_url, token, report_items, timeout=20):
    """上报任务列表；超过 10 条时自动分片上传并汇总计数"""
    if len(report_items) <= 10:
        return api_post(server_url, "/tasks/report", {"tasks": report_items}, token, timeout=timeout)
    total_ins = total_upd = total_skip = 0
    for i in range(0, len(report_items), 10):
        part = api_post(
            server_url,
            "/tasks/report",
            {"tasks": report_items[i:i + 10]},
            token,
            timeout=timeout,
        )
        total_ins += int(part.get("inserted") or 0)
        total_upd += int(part.get("updated") or 0)
        total_skip += int(part.get("skipped") or 0)
    return {"success": True, "total": len(report_items), "inserted": total_ins, "updated": total_upd, "skipped": total_skip}


def _reconcile_agy_placeholders(current_sid, server_url, token, event_iso,
                                conv_root=None, brain_root=None, device=None, scan_all_roots=False):
    """清理滞留的 0 Token 回滚/已删占位，并借助 conversation_summaries.db 自动收敛漏触发 Stop 的空闲会话"""
    state = _load_hook_active()
    placeholders = state["placeholders"]
    sessions = state["sessions"]
    roots = _collect_agy_reconcile_roots(conv_root=conv_root, brain_root=brain_root, scan_all_roots=scan_all_roots)
    now_ts = time.time()
    removed_sids = set()
    settled_sessions = {}

    for sid, rec in list(placeholders.items()):
        if sid == current_sid:
            continue
        ts = float((rec or {}).get("ts") or 0) if isinstance(rec, dict) else 0.0
        age = now_ts - ts
        if age > 7200:
            removed_sids.add(sid)
            continue
        if age < 5:
            continue
        if _is_agy_rolled_back_empty_in_roots(sid, roots, age_sec=age):
            ph_event_iso = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat() if ts > 0 else event_iso
            try:
                resp = api_post(
                    server_url,
                    "/tasks/cancel-placeholder",
                    {"source": "antigravity", "session_id": sid, "event_time": ph_event_iso},
                    token,
                    timeout=10,
                )
                log_hook_event(
                    f"[antigravity/reconcile] 清理回滚/已删空占位 {sid[:8]} "
                    f"(deleted={resp.get('deleted')}, completed={resp.get('completed')})"
                )
                removed_sids.add(sid)
                s_rec = sessions.get(sid)
                if isinstance(s_rec, dict) and s_rec.get("need_reconcile"):
                    settled_sessions[sid] = float(s_rec.get("last_start") or 0)
            except Exception as e:
                log_hook_event(f"[antigravity/reconcile] 清理 {sid[:8]} 失败: {e}")

    for sid, rec in list(sessions.items()):
        if sid == current_sid or sid in removed_sids or not isinstance(rec, dict):
            continue
        if not rec.get("need_reconcile"):
            continue
        pruned = _prune_session_state(dict(rec), now_ts)
        if pruned.get("running_subagents"):
            continue
        last_start = float(rec.get("last_start") or 0)
        age = now_ts - last_start
        if age < AGY_IDLE_RECONCILE_GRACE_SEC or age > 21600:
            continue
        summary_state, mod_ts = _get_agy_summary_info(sid, roots)
        if summary_state != "idle":
            continue
        # 使用目标会话自身的时间戳（不借用触发会话的 event_iso），避免抬高 last_event_at 误丢其后续启动事件
        target_ts = max(last_start, mod_ts) if mod_ts is not None else last_start
        target_event_iso = (
            datetime.datetime.fromtimestamp(target_ts, tz=datetime.timezone.utc).isoformat()
            if target_ts > 0 else event_iso
        )
        tp_hint = None
        if not scan_all_roots:
            for _, br, _ in roots:
                cand = os.path.join(br, sid, '.system_generated', 'logs', 'transcript_full.jsonl')
                if os.path.isfile(cand):
                    tp_hint = cand
                    break
            if tp_hint is None and roots:
                tp_hint = os.path.join(roots[0][1], sid, '.system_generated', 'logs', 'transcript_full.jsonl')
        try:
            collected = collect_single_session_tasks("antigravity", sid, device or get_device_name(), tp_hint)
            if collected == "subagent":
                settled_sessions[sid] = last_start
                continue
            # 上报前复查本地最新启动时间戳，防止采集期间会话已续跑造成并发误收敛
            latest_rec = _get_agy_session_state(sid)
            if float(latest_rec.get("last_start") or 0) > last_start or latest_rec.get("running_subagents"):
                continue
            if collected:
                report_items = []
                for t in collected:
                    item = dict(t)
                    item["status"] = "completed"
                    item["event_time"] = target_event_iso
                    item["is_placeholder"] = False
                    report_items.append(item)
                resp = _post_report_items_batched(server_url, token, report_items, timeout=20)
                log_hook_event(
                    f"[antigravity/reconcile] 空闲会话补报 {sid[:8]} -> completed ({len(report_items)} 条, "
                    f"inserted={resp.get('inserted')}, updated={resp.get('updated')}, skipped={resp.get('skipped')})"
                )
            else:
                resp = api_post(
                    server_url,
                    "/tasks/cancel-placeholder",
                    {"source": "antigravity", "session_id": sid, "event_time": target_event_iso},
                    token,
                    timeout=10,
                )
                log_hook_event(
                    f"[antigravity/reconcile] 清理空闲空占位 {sid[:8]} "
                    f"(deleted={resp.get('deleted')}, completed={resp.get('completed')})"
                )
            settled_sessions[sid] = last_start
            removed_sids.add(sid)
        except Exception as e:
            log_hook_event(f"[antigravity/reconcile] 收敛空闲会话 {sid[:8]} 失败: {e}")

    stale_sessions = [
        sid for sid, rec in sessions.items()
        if sid != current_sid
        and isinstance(rec, dict)
        and now_ts - float(rec.get("last_start") or 0) > 21600
        and not rec.get("running_subagents")
    ]
    if removed_sids or settled_sessions or stale_sessions:
        def _cleanup(st):
            for sid in removed_sids:
                if sid in settled_sessions:
                    cur = st["sessions"].get(sid)
                    if isinstance(cur, dict) and float(cur.get("last_start") or 0) > settled_sessions[sid]:
                        continue
                st["placeholders"].pop(sid, None)
            for sid, checked_last_start in settled_sessions.items():
                cur = st["sessions"].get(sid)
                if isinstance(cur, dict) and float(cur.get("last_start") or 0) <= checked_last_start:
                    cur["need_reconcile"] = False
            for sid in stale_sessions:
                rec = st["sessions"].get(sid)
                if isinstance(rec, dict) and now_ts - float(rec.get("last_start") or 0) > 21600 and not rec.get("running_subagents"):
                    st["sessions"].pop(sid, None)
        _mutate_hook_active(_cleanup)


def _track_agy_placeholder(session_id, add=True):
    def _m(st):
        if add:
            st["placeholders"][session_id] = {"ts": time.time()}
        else:
            st["placeholders"].pop(session_id, None)
    _mutate_hook_active(_m)


def execute_hook_sync(source, event, payload, server_url=None, device=None, cfg=None, token=None):
    """
    执行单会话 Hook 同步核心逻辑（纯标准库，可直接在单元测试中调用）：
    - start: 有历史记录则保留历史并标 running（跨天则新建当日占位），无回复则推 0 Token 占位；
    - finish: 等待落盘后采集完整会话并推 completed；若确认无模型回复则调用 cancel-placeholder 删除 0 Token 占位。
    返回结果字典便于日志记录与断言。
    """
    cfg = cfg or load_hook_config()
    if not cfg.get("enabled", True):
        return {"action": "skipped", "reason": "disabled"}
    if not cfg.get("tools", {}).get(source, True):
        return {"action": "skipped", "reason": "tool_disabled"}
    if event == "start" and not cfg.get("sync_on_start", True):
        return {"action": "skipped", "reason": "start_disabled"}
    if event == "finish" and not cfg.get("sync_on_finish", True):
        return {"action": "skipped", "reason": "finish_disabled"}

    session_id, transcript_path, cwd, prompt, model_hint = _extract_hook_fields(source, payload)
    if not session_id:
        return {"action": "skipped", "reason": "missing_session_id"}

    if not server_url:
        load_env_file(REPO_ROOT / '.env')
        server_url = os.getenv("AI_STATS_SERVER_URL")
    if not server_url:
        log_hook_event(f"[{source}/{event}] 跳过 {session_id[:8]}: 未配置 AI_STATS_SERVER_URL")
        return {"action": "error", "reason": "missing_server_url"}

    if not token:
        auth = saved_auth(server_url)
        if not auth or not auth.get("token"):
            log_hook_event(f"[{source}/{event}] 跳过 {session_id[:8]}: 未登录看板（请先运行 --login）")
            return {"action": "error", "reason": "not_logged_in"}
        token = auth["token"]

    device = device or get_device_name()
    event_iso = payload.get("_event_time") or datetime.datetime.now(datetime.timezone.utc).isoformat()
    now_cst = datetime.datetime.now(CST)

    # finish 阶段需要精确计费才加载在线/缓存价格表；start 阶段仅读本地缓存不阻塞联网
    if event == "finish":
        get_dynamic_pricing()

    if event == "start":
        collected = collect_single_session_tasks(source, session_id, device, transcript_path)
        if collected == "subagent":
            if source == "antigravity":
                _, brain_root, _, _ = _infer_agy_paths(session_id, transcript_path)
                parent_sid = _find_agy_parent_session(brain_root, session_id)
                if parent_sid:
                    _record_agy_subagent_state(parent_sid, session_id, running=True)
            log_hook_event(f"[{source}/start] 跳过子代理 {session_id[:8]}")
            return {"action": "skipped", "reason": "subagent"}
        if source == "antigravity":
            _record_agy_session_start(session_id, now_ts=payload.get("_event_ts"))

        today_str = now_cst.date().isoformat()
        if collected:
            last_task = collected[-1]
            if last_task.get("task_date") == today_str:
                item = dict(last_task)
                item["status"] = "running"
                item["running_since"] = event_iso
                item["event_time"] = event_iso
                # 追问时开启占位保护，避免服务端已有更新数据时被滞后的本地快照降级
                item["is_placeholder"] = True
                report_items = [item]
            else:
                # 老会话跨自然日追问：昨天保持 completed，仅把今天的新拆分日标为进行中
                report_items = [_build_running_placeholder_task(
                    source, session_id, device, cwd, prompt, model_hint, now_cst, event_iso,
                    transcript_path=transcript_path, split_from_task=last_task,
                )]
        else:
            report_items = [_build_running_placeholder_task(
                source, session_id, device, cwd, prompt, model_hint, now_cst, event_iso,
                transcript_path=transcript_path,
            )]

        resp = api_post(server_url, "/tasks/report", {"tasks": report_items}, token, timeout=15)
        log_hook_event(
            f"[{source}/start] {session_id[:8]} -> running "
            f"(inserted={resp.get('inserted')}, updated={resp.get('updated')}, skipped={resp.get('skipped')})"
        )
        if source == "antigravity":
            if report_items and (report_items[0].get("total_tokens") or 0) == 0:
                _track_agy_placeholder(session_id, add=True)
            _, brain_root, conv_root, _ = _infer_agy_paths(session_id, transcript_path)
            _reconcile_agy_placeholders(
                session_id, server_url, token, event_iso,
                conv_root=conv_root, brain_root=brain_root, device=device, scan_all_roots=True,
            )
        return {"action": "reported_start", "response": resp, "tasks": report_items}

    if event == "finish":
        delay = float(cfg.get("finish_delay_sec", 1.5))
        stop_ts = float(payload.get("_event_ts") or time.time())
        is_agy_non_idle = (
            source == "antigravity"
            and payload.get("fullyIdle") is False
            and payload.get("terminationReason") != "USER_CANCELED"
        )
        # 子代理先快检登记退出，不白等 2.5s；非完全空闲的父会话多等 1s 窗口以便子代理结束或父会话立刻续跑
        if source == "antigravity":
            _, brain_root, _, _ = _infer_agy_paths(session_id, transcript_path)
            parent_sid = _find_agy_parent_session(brain_root, session_id)
            if parent_sid:
                parent_state = _record_agy_subagent_state(parent_sid, session_id, running=False)
                log_hook_event(f"[{source}/finish] 跳过子代理 {session_id[:8]}")
                # 若父会话此前已 Stop 等待子代理收尾，且当前已无其他运行中子代理，短等 2s 后若父会话未续跑则代为收敛完成
                pending = parent_state.get("pending_finish")
                if pending and not parent_state.get("running_subagents"):
                    if delay > 0:
                        time.sleep(min(2.0, max(delay, 1.0)))
                    latest = _get_agy_session_state(parent_sid)
                    if latest.get("pending_finish") == pending and not latest.get("running_subagents") and float(latest.get("last_start") or 0) <= float(pending):
                        _record_agy_pending_finish(parent_sid, None)
                        return execute_hook_sync(
                            source, "finish",
                            {"conversationId": parent_sid, "fullyIdle": True, "_event_time": datetime.datetime.now(datetime.timezone.utc).isoformat()},
                            server_url=server_url, device=device, cfg={**cfg, "finish_delay_sec": 0}, token=token,
                        )
                return {"action": "skipped", "reason": "subagent"}

        wait_sec = max(delay, 2.5) if (is_agy_non_idle and delay > 0) else delay
        if wait_sec > 0:
            time.sleep(wait_sec)

        if is_agy_non_idle:
            sess = _get_agy_session_state(session_id)
            if float(sess.get("last_start") or 0) > stop_ts:
                log_hook_event(f"[{source}/finish] 保持进行中 {session_id[:8]} (已续跑)")
                return {"action": "skipped", "reason": "resumed"}
            if sess.get("running_subagents"):
                _record_agy_pending_finish(session_id, stop_ts)
                log_hook_event(
                    f"[{source}/finish] 保持进行中 {session_id[:8]} "
                    f"(等待 {len(sess['running_subagents'])} 个运行中子代理)"
                )
                return {"action": "skipped", "reason": "subagent_running"}
            _record_agy_pending_finish(session_id, None)

        collected = collect_single_session_tasks(source, session_id, device, transcript_path)
        if collected == [] and delay > 0:
            # 异步落盘兜底重试一次
            time.sleep(min(1.0, delay))
            collected = collect_single_session_tasks(source, session_id, device, transcript_path)

        if collected == "subagent":
            log_hook_event(f"[{source}/finish] 跳过子代理 {session_id[:8]}")
            return {"action": "skipped", "reason": "subagent"}

        if collected:
            report_items = []
            for t in collected:
                item = dict(t)
                item["status"] = "completed"
                item["event_time"] = event_iso
                item["is_placeholder"] = False
                report_items.append(item)
            resp = _post_report_items_batched(server_url, token, report_items, timeout=20)
            log_hook_event(
                f"[{source}/finish] {session_id[:8]} -> completed ({len(report_items)} 条, "
                f"inserted={resp.get('inserted')}, updated={resp.get('updated')}, skipped={resp.get('skipped')})"
            )
            if source == "antigravity":
                _track_agy_placeholder(session_id, add=False)
                _mark_agy_session_settled(session_id, max_start_ts=stop_ts)
                _, brain_root, conv_root, _ = _infer_agy_paths(session_id, transcript_path)
                _reconcile_agy_placeholders(
                    session_id, server_url, token, event_iso,
                    conv_root=conv_root, brain_root=brain_root, device=device, scan_all_roots=True,
                )
            return {"action": "reported_finish", "response": resp, "tasks": report_items}

        # 本地无模型回复（如首轮开始后被用户取消）：自动清理 0 Token 进行中占位
        resp = api_post(
            server_url,
            "/tasks/cancel-placeholder",
            {"source": source, "session_id": session_id, "event_time": event_iso},
            token,
            timeout=15,
        )
        log_hook_event(
            f"[{source}/finish] {session_id[:8]} 无模型回复 -> cancel-placeholder "
            f"(deleted={resp.get('deleted')}, completed={resp.get('completed')})"
        )
        if source == "antigravity":
            _track_agy_placeholder(session_id, add=False)
            _mark_agy_session_settled(session_id, max_start_ts=stop_ts)
        return {"action": "cancelled_placeholder", "response": resp}

    return {"action": "skipped", "reason": f"unknown_event:{event}"}


def _should_skip_hook_foreground(source, event, payload, cfg):
    """前台入口毫秒级快速门控，返回跳过原因字符串或 None"""
    if not cfg.get("enabled", True):
        return "disabled"
    if not cfg.get("tools", {}).get(source, True):
        return "tool_disabled"
    if event == "start" and not cfg.get("sync_on_start", True):
        return "start_disabled"
    if event == "finish" and not cfg.get("sync_on_finish", True):
        return "finish_disabled"
    # 防跨工具误触发：Grok 默认会兼容加载 ~/.claude/settings.json
    if source == "claude" and (os.getenv("GROK_SESSION_ID") or os.getenv("GROK_HOOK_EVENT")):
        return "grok_compat_dup"
    # Antigravity PreInvocation 在每轮每次模型调用前都会触发，仅在 invocationNum == 0 时同步开始
    if source == "antigravity" and event == "start":
        inv = payload.get("invocationNum")
        if inv is not None and inv != 0:
            return f"invocation_{inv}"
    # 子代理事件直接跳过（注：不带 subagentType 字段的子代理会在后台 worker 里通过 brain/subagents 登记运行状态）
    if payload.get("subagentType") or payload.get("subagent_type"):
        return "subagent_event"
    session_id, _, _, _, _ = _extract_hook_fields(source, payload)
    if not session_id:
        return "missing_session_id"
    return None


def _spawn_detached_hook_worker(source, event, payload, server_url=None):
    """将载荷写入临时文件并拉起完全脱离父进程的后台同步子进程"""
    HOOK_TMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = HOOK_TMP_DIR / f"hook_{source}_{event}_{uuid.uuid4().hex[:12]}.json"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--hook-worker", source,
        "--event", event,
        "--payload-file", str(tmp_path),
    ]
    if server_url:
        cmd.extend(["--server", server_url])

    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def handle_hook_cli(source, event, server_url=None):
    """前台 Hook 入口：极速读 stdin → 门控 → detach 后台 worker → 严格打印 {} 退出 0"""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw and raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        cfg = load_hook_config()
        skip_reason = _should_skip_hook_foreground(source, event, payload, cfg)
        if skip_reason is None:
            now_ts = time.time()
            payload["_event_ts"] = now_ts
            payload["_event_time"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            # Antigravity start 在前台立即登记 last_start，避免后台 finish 结算窗口误判
            if source == "antigravity" and event == "start":
                sid, _, _, _, _ = _extract_hook_fields(source, payload)
                if sid:
                    _record_agy_session_start(sid, now_ts=now_ts)
            _spawn_detached_hook_worker(source, event, payload, server_url=server_url)
    except Exception as e:
        log_hook_event(f"[{source}/{event}] 前台触发异常: {e}")

    sys.stdout.write("{}\n")
    sys.stdout.flush()


def run_hook_worker_cli(source, event, payload_file, server_url=None):
    """后台 worker 入口：消费临时载荷文件并执行云端同步"""
    payload = {}
    pf = Path(payload_file)
    try:
        if pf.is_file():
            with open(pf, 'r', encoding='utf-8') as f:
                payload = json.load(f)
    except Exception as e:
        log_hook_event(f"[{source}/{event}] 读取载荷文件失败: {e}")
    finally:
        try:
            if pf.exists():
                pf.unlink()
        except OSError:
            pass

    sid_hint = ""
    try:
        sid_hint = _extract_hook_fields(source, payload)[0][:8]
    except Exception:
        pass
    sid_prefix = f"{sid_hint} " if sid_hint else ""
    try:
        execute_hook_sync(source, event, payload, server_url=server_url)
    except AuthError as e:
        log_hook_event(f"[{source}/{event}] {sid_prefix}认证失效: {e}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', errors='ignore')
        log_hook_event(f"[{source}/{event}] {sid_prefix}HTTP {e.code}: {detail[:200]}")
    except Exception as e:
        log_hook_event(f"[{source}/{event}] {sid_prefix}同步失败: {e}")


def _resolve_hook_python(explicit=None):
    """选择写入 Hook 配置的 Python 可执行路径（Windows 避开 WindowsApps 存根）"""
    if explicit:
        return str(Path(explicit).expanduser())
    exe = sys.executable
    if os.name == "nt":
        # 如果当前是在项目 .venv 里安装，优先找系统真实 python.exe，避免清理 .venv 导致 hook 失效
        lower = exe.lower()
        if ".venv" in lower or "venv" in lower:
            cand = shutil.which("python")
            if cand and "windowsapps" not in cand.lower() and os.path.isfile(cand):
                return cand
    return exe


def _format_hook_command(py_exe, script_path, source, event, windows_cmd=False):
    """构造跨平台 Hook shell 命令字符串；兼容 Windows cmd /c 引号剥离规则"""
    args = [str(py_exe), str(script_path), "--hook", source, "--event", event]
    if os.name != "nt":
        return " ".join(shlex.quote(a) for a in args)

    def _quote_win(part):
        return f'"{part}"' if any(ch in part for ch in (' ', '\t', '&', '(', ')')) else part

    quoted = [_quote_win(a) for a in args]
    cmd = " ".join(quoted)
    # Windows cmd /c 若开头是双引号且命令中还含双引号，会剥离首尾双引号，需外层再套一层双引号
    if windows_cmd and quoted[0].startswith('"') and cmd.count('"') > 2:
        cmd = f'"{cmd}"'
    return cmd


def _backup_file_if_exists(path):
    """修改外部配置文件前自动备份一份带时间戳的副本，返回备份路径或 None"""
    p = Path(path)
    if not p.is_file():
        return None
    ts = datetime.datetime.now(CST).strftime('%Y%m%d_%H%M%S')
    bak = p.with_name(f"{p.name}.bak.{ts}")
    shutil.copy2(p, bak)
    return bak


def _load_json_dict(path):
    p = Path(path)
    if not p.is_file():
        return {}
    with open(p, 'r', encoding='utf-8') as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{p} 顶层不是 JSON 对象")
    return data


def _save_json_dict(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')


def _is_our_hook_command(cmd, source):
    if not isinstance(cmd, str):
        return False
    return HOOK_MARKER in cmd and f"--hook {source}" in cmd


def _merge_claude_style_hooks(root_obj, source, events_map):
    """合并 Claude / Codex / Grok 的 {hooks: {Event: [{hooks: [{type, command}]}]}} 结构"""
    hooks = root_obj.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        root_obj["hooks"] = hooks

    for ev_name, handler in events_map.items():
        groups = hooks.get(ev_name)
        if not isinstance(groups, list):
            groups = []
        # 先移除旧的同类条目，保持幂等
        cleaned = []
        for g in groups:
            if not isinstance(g, dict):
                cleaned.append(g)
                continue
            sub = g.get("hooks")
            if isinstance(sub, list):
                kept = [h for h in sub if not _is_our_hook_command(h.get("command") if isinstance(h, dict) else "", source)]
                if kept:
                    ng = dict(g)
                    ng["hooks"] = kept
                    cleaned.append(ng)
            else:
                cleaned.append(g)
        cleaned.append({"hooks": [handler]})
        hooks[ev_name] = cleaned
    return root_obj


def _remove_claude_style_hooks(root_obj, source):
    hooks = root_obj.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for ev_name in list(hooks.keys()):
        groups = hooks.get(ev_name)
        if not isinstance(groups, list):
            continue
        cleaned = []
        for g in groups:
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                cleaned.append(g)
                continue
            kept = [h for h in g["hooks"] if not _is_our_hook_command(h.get("command") if isinstance(h, dict) else "", source)]
            if len(kept) != len(g["hooks"]):
                changed = True
            if kept:
                ng = dict(g)
                ng["hooks"] = kept
                cleaned.append(ng)
        if cleaned:
            hooks[ev_name] = cleaned
        else:
            del hooks[ev_name]
    return changed


def _tool_hook_config_path(tool):
    if tool == "antigravity":
        return Path.home() / '.gemini' / 'config' / 'hooks.json'
    if tool == "claude":
        return Path.home() / '.claude' / 'settings.json'
    if tool == "codex":
        return Path.home() / '.codex' / 'hooks.json'
    if tool == "grok":
        return Path.home() / '.grok' / 'hooks' / 'ai-task-dashboard.json'
    raise ValueError(f"不支持的工具: {tool}")


def install_tool_hooks(tools, py_exe=None):
    """按指定工具列表安装同步 Hook（修改前自动备份原配置文件），并初始化 hook_config.json"""
    py_exe = _resolve_hook_python(py_exe)
    script_path = Path(__file__).resolve()

    if not HOOK_CONFIG_FILE.is_file():
        save_hook_config(load_hook_config())
        print(f"[INIT] 已初始化本地 Hook 配置: {HOOK_CONFIG_FILE}")

    for tool in tools:
        target = _tool_hook_config_path(tool)
        bak = _backup_file_if_exists(target)
        if bak:
            print(f"[BACKUP] 已备份原配置: {bak}")

        if tool == "antigravity":
            data = _load_json_dict(target)
            start_cmd = _format_hook_command(py_exe, script_path, "antigravity", "start", windows_cmd=True)
            finish_cmd = _format_hook_command(py_exe, script_path, "antigravity", "finish", windows_cmd=True)
            data["ai-task-dashboard"] = {
                "enabled": True,
                "PreInvocation": [
                    {"type": "command", "command": start_cmd, "timeout": 10},
                ],
                "Stop": [
                    {"type": "command", "command": finish_cmd, "timeout": 10},
                ],
            }
            _save_json_dict(target, data)
            print(f"[OK] 已安装 Antigravity Hook -> {target}")
            print("     修改字段: 新增/更新顶层键 ai-task-dashboard (PreInvocation, Stop)")
        elif tool == "claude":
            data = _load_json_dict(target)
            start_cmd = _format_hook_command(py_exe, script_path, "claude", "start")
            finish_cmd = _format_hook_command(py_exe, script_path, "claude", "finish")
            _merge_claude_style_hooks(data, "claude", {
                "UserPromptSubmit": {"type": "command", "command": start_cmd, "timeout": 10},
                "Stop": {"type": "command", "command": finish_cmd, "timeout": 10},
                "StopFailure": {"type": "command", "command": finish_cmd, "timeout": 10},
                "Interrupt": {"type": "command", "command": finish_cmd, "timeout": 10},
                "SessionEnd": {"type": "command", "command": finish_cmd, "timeout": 10},
            })
            _save_json_dict(target, data)
            print(f"[OK] 已安装 Claude Code Hook -> {target}")
        elif tool == "codex":
            data = _load_json_dict(target)
            start_cmd = _format_hook_command(py_exe, script_path, "codex", "start")
            finish_cmd = _format_hook_command(py_exe, script_path, "codex", "finish")
            _merge_claude_style_hooks(data, "codex", {
                "UserPromptSubmit": {"type": "command", "command": start_cmd, "timeout": 10},
                "Stop": {"type": "command", "command": finish_cmd, "timeout": 10},
                "Interrupt": {"type": "command", "command": finish_cmd, "timeout": 3},
                "SessionEnd": {"type": "command", "command": finish_cmd, "timeout": 3},
            })
            _save_json_dict(target, data)
            print(f"[OK] 已安装 Codex Hook -> {target}（首次使用请在 Codex CLI 中运行 /hooks 审核信任）")
        elif tool == "grok":
            data = _load_json_dict(target)
            start_cmd = _format_hook_command(py_exe, script_path, "grok", "start")
            finish_cmd = _format_hook_command(py_exe, script_path, "grok", "finish")
            _merge_claude_style_hooks(data, "grok", {
                "UserPromptSubmit": {"type": "command", "command": start_cmd, "timeout": 10},
                "Stop": {"type": "command", "command": finish_cmd, "timeout": 10},
                "StopFailure": {"type": "command", "command": finish_cmd, "timeout": 10},
                "StopCancelled": {"type": "command", "command": finish_cmd, "timeout": 10},
                "SessionEnd": {"type": "command", "command": finish_cmd, "timeout": 10},
            })
            _save_json_dict(target, data)
            print(f"[OK] 已安装 Grok Build Hook -> {target}（新项目目录需执行 /hooks-trust 后触发）")


def uninstall_tool_hooks(tools):
    """按指定工具列表移除本项目注册的 Hook（修改前自动备份）"""
    for tool in tools:
        target = _tool_hook_config_path(tool)
        if not target.is_file():
            print(f"[INFO] {tool}: 配置文件不存在 ({target})")
            continue
        if tool == "grok":
            bak = _backup_file_if_exists(target)
            target.unlink()
            print(f"[OK] 已卸载 Grok Build Hook（已备份到 {bak}）")
            continue
        data = _load_json_dict(target)
        if tool == "antigravity":
            if "ai-task-dashboard" not in data:
                print(f"[INFO] antigravity: 未安装 ({target})")
                continue
            bak = _backup_file_if_exists(target)
            del data["ai-task-dashboard"]
            _save_json_dict(target, data)
            print(f"[OK] 已卸载 Antigravity Hook（原配置备份: {bak}）")
        else:
            if not _remove_claude_style_hooks(data, tool):
                print(f"[INFO] {tool}: 未发现已安装的同步 Hook ({target})")
                continue
            bak = _backup_file_if_exists(target)
            _save_json_dict(target, data)
            print(f"[OK] 已卸载 {tool} Hook（原配置备份: {bak}）")


def _is_tool_hook_installed(tool):
    target = _tool_hook_config_path(tool)
    if not target.is_file():
        return False
    try:
        data = _load_json_dict(target)
    except Exception:
        return False
    if tool == "antigravity":
        entry = data.get("ai-task-dashboard")
        return isinstance(entry, dict) and entry.get("enabled", True) is not False
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for g in groups:
            if not isinstance(g, dict):
                continue
            for h in (g.get("hooks") or []):
                if isinstance(h, dict) and _is_our_hook_command(h.get("command"), tool):
                    return True
    return False


def print_hook_status():
    cfg = load_hook_config()
    print(f"配置文件: {HOOK_CONFIG_FILE} ({'已存在' if HOOK_CONFIG_FILE.is_file() else '使用默认值'})")
    print(f"  总开关 enabled        : {cfg['enabled']}")
    print(f"  开始同步 sync_on_start: {cfg['sync_on_start']}")
    print(f"  结束同步 sync_on_finish: {cfg['sync_on_finish']}")
    print(f"  结束落盘延迟 (秒)     : {cfg['finish_delay_sec']}")
    print("工具安装与开关状态:")
    for tool in HOOK_TOOLS:
        installed = _is_tool_hook_installed(tool)
        enabled = cfg["tools"].get(tool, True)
        print(f"  - {tool:<12} | 已安装: {'是' if installed else '否'} | 配置开关: {'开' if enabled else '关'} | {_tool_hook_config_path(tool)}")
    if HOOK_LOG_FILE.is_file():
        lines = HOOK_LOG_FILE.read_text(encoding='utf-8', errors='ignore').splitlines()
        if lines:
            print(f"最近同步日志 ({HOOK_LOG_FILE}):")
            for ln in lines[-8:]:
                print(f"  {ln}")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    load_env_file(REPO_ROOT / '.env')
    today = datetime.datetime.now(CST).date().isoformat()

    parser = argparse.ArgumentParser(description="AI 任务历史/当日批量上报与实时 Hook 同步客户端")
    parser.add_argument("--version", action="version", version=f"ai-task-dashboard {APP_VERSION}")
    parser.add_argument("--since", help="起始日期 (YYYY-MM-DD，北京时间)，默认今天", default=today)
    parser.add_argument("--until", help="截止日期 (YYYY-MM-DD，北京时间)，默认今天", default=today)
    parser.add_argument("--server", help="看板服务地址（含安全路径前缀），默认取 AI_STATS_SERVER_URL",
                        default=os.getenv("AI_STATS_SERVER_URL"))
    parser.add_argument("--dry-run", action="store_true", help="只采集并打印汇总，不上报（不需要登录）")
    parser.add_argument("--update-pricing", action="store_true", help="强制从聚合源拉取并更新最新模型价格缓存")
    parser.add_argument("--hook", choices=HOOK_TOOLS, help="Hook 前台触发入口（供 AI 工具回调，自动后台同步）")
    parser.add_argument("--hook-worker", choices=HOOK_TOOLS, help=argparse.SUPPRESS)
    parser.add_argument("--event", choices=("start", "finish"), help="配合 --hook / --hook-worker 指定事件阶段")
    parser.add_argument("--payload-file", help=argparse.SUPPRESS)
    parser.add_argument("--install-hooks", action="store_true", help="将实时同步 Hook 安装到指定工具配置（配合 --tool）")
    parser.add_argument("--uninstall-hooks", action="store_true", help="从指定工具配置移除实时同步 Hook（配合 --tool）")
    parser.add_argument("--hook-status", action="store_true", help="查看实时同步 Hook 配置与各工具安装状态")
    parser.add_argument("--tool", choices=(*HOOK_TOOLS, "all"),
                        help="配合 --install-hooks / --uninstall-hooks 指定目标工具（必须显式指定，避免误改其他终端）")
    parser.add_argument("--python", dest="hook_python", help="配合 --install-hooks 显式指定写入配置的 Python 可执行路径")
    auth_group = parser.add_mutually_exclusive_group()
    auth_group.add_argument("--login", action="store_true", help="登录看板账号（替换已保存的登录），不上报")
    auth_group.add_argument("--register", action="store_true", help="注册看板账号并登录，不上报")
    auth_group.add_argument("--logout", action="store_true", help="退出登录并删除本机保存的令牌")
    args = parser.parse_args()

    # 实时 Hook 入口优先分发（不走批量采集流程）
    if args.hook:
        if not args.event:
            parser.error("--hook 必须配合 --event start|finish 使用")
        handle_hook_cli(args.hook, args.event, server_url=args.server)
        return
    if args.hook_worker:
        if not args.event or not args.payload_file:
            parser.error("--hook-worker 缺少必要参数")
        run_hook_worker_cli(args.hook_worker, args.event, args.payload_file, server_url=args.server)
        return
    if args.hook_status:
        print_hook_status()
        return
    if args.install_hooks or args.uninstall_hooks:
        if not args.tool:
            parser.error("请显式指定 --tool antigravity|claude|codex|grok|all，避免误改其他终端配置")
        target_tools = list(HOOK_TOOLS) if args.tool == "all" else [args.tool]
        if args.install_hooks:
            install_tool_hooks(target_tools, py_exe=args.hook_python)
        else:
            uninstall_tool_hooks(target_tools)
        return

    start_date = datetime.date.fromisoformat(args.since)
    end_date = datetime.date.fromisoformat(args.until)
    if not args.dry_run and not args.server:
        parser.error("缺少服务地址：设置 AI_STATS_SERVER_URL（可写在仓库根目录 .env），或用 --server 传入")

    device = get_device_name()
    if args.logout:
        logout(args.server)
        return
    if args.login or args.register:
        prompt_auth(args.server, device, register=args.register)
        return

    # 先登录再采集，免得采集完才发现没账号
    auth = None
    if not args.dry_run:
        auth = saved_auth(args.server) or prompt_auth(args.server, device)
        print(f"👤 看板账号: {auth['username']}")

    # 初始化/刷新在线模型价格缓存
    if args.update_pricing:
        print("🌐 正在从在线聚合源强制更新最新模型价格...")
        p = get_dynamic_pricing(force_refresh=True)
        print(f"  ✓ 模型价格缓存已更新: 共 {len(p)} 个模型 ({PRICING_CACHE_FILE})")
    else:
        # 自动静默拉取或使用未过期缓存
        get_dynamic_pricing()

    print(f"🚀 开始采集 {start_date} ~ {end_date} 的 Antigravity、Claude Code、Codex、Grok 会话（设备: {device}）...")

    agy_tasks = collect_antigravity_tasks(start_date, end_date, device)
    print(f"  ✓ Antigravity 会话解析完成: 共 {len(agy_tasks)} 项任务")

    claude_tasks = collect_claude_tasks(start_date, end_date, device)
    print(f"  ✓ Claude Code 会话解析完成: 共 {len(claude_tasks)} 项任务")

    codex_tasks = collect_codex_tasks(start_date, end_date, device)
    print(f"  ✓ Codex 会话解析完成: 共 {len(codex_tasks)} 项任务")

    grok_tasks = collect_grok_tasks(start_date, end_date, device)
    print(f"  ✓ Grok Build 会话解析完成: 共 {len(grok_tasks)} 项任务")

    all_tasks = agy_tasks + claude_tasks + codex_tasks + grok_tasks
    total_cost = sum(t["cost"] for t in all_tasks)
    print(f"\n📊 汇总: {len(all_tasks)} 项 (Antigravity: {len(agy_tasks)}, Claude: {len(claude_tasks)}, "
          f"Codex: {len(codex_tasks)}, Grok: {len(grok_tasks)})，折合 {fmt_cost(total_cost)}")

    if not all_tasks:
        print("提示: 未匹配到任务数据")
        return
    if args.dry_run:
        for t in sorted(all_tasks, key=lambda t: t["sort_time"]):
            print(f"  {t['task_date']} {t['start_time']} {t['model_name']:<18} {t['cost_str']:>9}  {t['task_name']}")
        return

    print("🌐 正在向看板批量幂等上报...")
    try:
        ins, upd, skipped, failed = report_in_chunks(args.server, auth["token"], all_tasks, chunk_size=25)
    except AuthError as e:
        save_auth(args.server, None)
        sys.exit(f"❌ 登录已失效（{e}），已清除本机令牌。重新运行本命令登录后再上报")
    print(f"\n{'⚠️ 部分批次失败' if failed else '🎉 全部上报完成'}！"
          f"总上报: {len(all_tasks)} 项，新增: {ins} 项，更新: {upd} 项，"
          f"{f'已属其他账号跳过: {skipped} 项，' if skipped else ''}失败批次: {failed}")
    if failed:
        sys.exit(1)


if __name__ == '__main__':
    main()
