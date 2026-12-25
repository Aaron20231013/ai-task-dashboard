import test from 'node:test';
import assert from 'node:assert/strict';
import { requestTracker, loadOverview, loadGroupReport, priceLabel, buildTasksSig } from '../frontend/static/dashboard-data.mjs';
import { avgCostPerUse, cacheHitRateText, costPerMText, costPerMOfTask, formatTaskScore, signalChipClass } from '../frontend/static/format.mjs';
import { applyInheritedRemoteModel, buildRemoteModelOptions } from '../frontend/static/remote-models.mjs';
import { useAnalytics } from '../frontend/static/analytics.mjs';
import { splitAssistant } from '../frontend/static/conversation.mjs';
import { useRemote, shouldShowDrawerRemoteRun, isPureCompactRun } from '../frontend/static/remote.mjs';
import { createSilenceDetector } from '../frontend/static/voice-input.mjs';
import { useScoring, buildBatchSummaryText } from '../frontend/static/scoring.mjs';

test('费用、命中率和评分区分零值与缺失值', () => {
  const row = { cost: 2, rounds: 4, usage_count: 1, input_tokens: 25, cache_read_tokens: 50, cache_write_tokens: 25, total_tokens: 500000 };
  assert.equal(avgCostPerUse(row), 0.5);
  assert.equal(cacheHitRateText(row), '50.0%');
  assert.equal(cacheHitRateText({}), '—');
  assert.equal(costPerMText(costPerMOfTask(row)), '$4.00');
  assert.equal(costPerMText(costPerMOfTask({ total_tokens: 1, cost: 0 })), '$0.00');
  assert.equal(costPerMText(costPerMOfTask({ total_tokens: 0 })), '—');
  assert.equal(formatTaskScore(0), '0');
  assert.equal(formatTaskScore(null), '—');
});

test('续聊继承自定义模型和推理强度，切换到不支持强度的工具时清空', () => {
  const form = {};
  applyInheritedRemoteModel(form, { source: 'codex', last_model: 'models/custom', reasoning_effort: 'extra_high' });
  assert.deepEqual(form, { model: 'custom', effort: 'xhigh' });
  assert.equal(buildRemoteModelOptions('codex', form.model).filter(m => m.value === 'custom').length, 1);
  applyInheritedRemoteModel(form, { source: 'claude', last_model: 'demo', reasoning_effort: 'high' });
  assert.deepEqual(form, { model: 'demo', effort: '' });
});

test('静默请求接替手动刷新，无论完成顺序都能释放加载状态', () => {
  for (const silentFirst of [true, false]) {
    const loading = { value: false };
    const start = requestTracker(loading);
    const first = start();
    const second = start(true);
    assert.equal(loading.value, true);
    assert.equal(first.isCurrent(), false);
    (silentFirst ? second : first).finish();
    assert.equal(loading.value, !silentFirst);
    (silentFirst ? first : second).finish();
    assert.equal(loading.value, false);
  }
});

test('相同筛选复用模型报表和总计，钻取或切换维度单独请求', async () => {
  const calls = [];
  const api = async url => {
    calls.push(url);
    if (url.includes('/insights')) return { models: [{ key: 'demo' }], model_total: { usage_count: 3 } };
    if (url.includes('/report')) return { rows: [{ key: 'all' }] };
    return { daily: [] };
  };
  const query = new URLSearchParams('source=codex');
  const [summary, , , , report] = await loadOverview(api, '/api', query, query, shared =>
    loadGroupReport(api, '/api', query, 'model', shared));
  assert.equal(calls.length, 2);
  assert.deepEqual(report.total, summary);
  assert.equal(report.rows[0].key, 'demo');
  const shared = { query: query.toString(), insights: Promise.resolve({ model_total: {} }) };
  for (const group of ['model', 'source']) {
    const separate = await loadGroupReport(api, '/api', new URLSearchParams(), group, shared);
    assert.equal(separate.rows[0].key, 'all');
  }
});

test('区分已配置的免费模型、历史零价、缺价与部分缺价', () => {
  const old = { cost: 0, total_tokens: 1 };
  assert.equal(priceLabel(old), '价格待核');
  assert.equal(priceLabel({ ...old, pricing_missing: false }), '');
  assert.equal(priceLabel({ ...old, pricing_missing: true }), '未配置价格');
  assert.equal(priceLabel({ ...old, pricing_missing: true, cost: 1 }), '含未定价');
  assert.notEqual(buildTasksSig([old], 0, 1), buildTasksSig([{ ...old, pricing_missing: false }], 0, 1));
});

test('模型评分排行支持切换常规+口径并提示极轻占比与小样本', () => {
  const prevVue = globalThis.Vue;
  globalThis.Vue = { computed: (fn) => ({ get value() { return fn(); } }) };
  try {
    const modelScoreScope = { value: 'all' };
    const { scoredModels } = useAnalytics({
      calendar: { daily: [] },
      chatDrawer: { task: {} },
      insights: {
        models: [
          {
            key: 'ModelA', source: 'antigravity', usage_count: 10, rounds: 30, cost: 10, total_tokens: 1000,
            rated_count: 10, weighted_score_sum: 85, score_weight_sum: 10, score_sum: 84,
            non_light_rated_count: 8, non_light_weighted_score_sum: 80, non_light_score_weight_sum: 9.5, non_light_score_sum: 69
          },
          {
            key: 'ModelB', source: 'antigravity', usage_count: 10, rounds: 10, cost: 0.5, total_tokens: 500,
            rated_count: 10, weighted_score_sum: 18.75, score_weight_sum: 2.5, score_sum: 75,
            non_light_rated_count: 0, non_light_weighted_score_sum: 0, non_light_score_weight_sum: 0, non_light_score_sum: 0
          }
        ],
        cost_buckets: []
      },
      modelRankMetric: { value: 'cost' },
      modelScoreScope,
      showAllModels: { value: false },
      stats: {},
      trend: { daily: [] },
      trendMetric: { value: 'cost' }
    });
    assert.equal(scoredModels.value.length, 2);
    assert.match(scoredModels.value[1].score_aux_hint, /极轻 100%/);
    modelScoreScope.value = 'non_light';
    assert.equal(scoredModels.value.length, 1);
    assert.equal(scoredModels.value[0].key, 'ModelA');
    assert.equal(scoredModels.value[0].display_rated_count, 8);
    assert.equal(signalChipClass('外部暂停/部分完成'), 'is-warn');
  } finally {
    globalThis.Vue = prevVue;
  }
});

test('conversation.mjs 在无 DOMPurify 的 Node 环境下可安全导入并拆解工具步骤', () => {
  const res = splitAssistant('开始检查\n[工具调用: exec]\n完成');
  assert.deepEqual(res.tools, ['exec']);
  assert.equal(res.text, '开始检查\n\n完成');
});

test('shouldShowDrawerRemoteRun 与 isPureCompactRun 准确控制同步后收起与异常保留', () => {
  const task = { id: 4402 };
  assert.equal(shouldShowDrawerRemoteRun(null, task), false);
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'queued' }, task), true);
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'running' }, task), true);
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'failed', error_message: 'boom' }, task), true);
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'aborted' }, task), true);
  // completed 但尚未同步完成，或带同步失败报错 -> 必须保留
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'completed', synced_to_task: false }, task), true);
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'completed', synced_to_task: true, error_message: '同步失败' }, task), true);
  // completed 且已同步，但抽屉正在静默刷新对话 -> 暂留避免闪烁
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'completed', synced_to_task: true }, task, 'r1'), true);
  // 刷新完成后自动收起
  assert.equal(shouldShowDrawerRemoteRun({ id: 'r1', status: 'completed', synced_to_task: true }, task, ''), false);
  // 原桌面会话查看已完成的 derive_cli（已有直达新会话横幅）-> 不再重复展示新会话输出
  assert.equal(
    shouldShowDrawerRemoteRun({ id: 'r2', action: 'derive_cli', task_id: 4401, result_task_id: 4402, status: 'completed', synced_to_task: false }, { id: 4401 }),
    false
  );
  // 同一 derive_cli 若在派生目标会话查看且尚未同步 -> 仍保留输出
  assert.equal(
    shouldShowDrawerRemoteRun({ id: 'r2', action: 'derive_cli', task_id: 4401, result_task_id: 4402, status: 'completed', synced_to_task: false }, { id: 4402 }),
    true
  );

  assert.equal(isPureCompactRun({ prompt: '/compact', output_text: '' }), true);
  assert.equal(isPureCompactRun({ prompt: '/compact 保留关键结论', output_text: '已压缩并继续' }), false);
  assert.equal(isPureCompactRun({ prompt: '普通续聊', output_text: '' }), false);
});

test('useRemote 支持 WS 重连自动跳转、新建会话自动打开抽屉及 task_synced 刷新后原子收起', async () => {
  const prevVue = globalThis.Vue;
  const prevEl = globalThis.ElementPlus;
  const prevWindow = globalThis.window;
  const prevWs = globalThis.WebSocket;

  const watchers = [];
  const toasts = [];
  const openedTasks = [];
  const wsInstances = [];
  let resolveDrawerRefresh = null;

  class FakeWebSocket {
    static OPEN = 1;
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.sent = [];
      wsInstances.push(this);
    }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    close() { this.readyState = 3; }
  }

  globalThis.Vue = {
    computed: (fn) => ({ get value() { return fn(); } }),
    reactive: (obj) => obj,
    watch: (getter, cb) => { watchers.push({ getter, cb }); },
  };
  globalThis.ElementPlus = {
    ElMessage: {
      success: (m) => toasts.push(['success', m]),
      info: (m) => toasts.push(['info', m]),
      error: (m) => toasts.push(['error', m]),
    },
  };
  globalThis.window = { location: { protocol: 'http:', host: '127.0.0.1:8000' } };
  globalThis.WebSocket = FakeWebSocket;

  let api = null;
  try {
    const chatDrawer = { visible: true, task: { id: 4401, source: 'antigravity', client_kind: 'antigravity-app', device_name: 'M4', workspace_path: '/ws' } };
    const tasks = { value: [] };
    const fetchTasksCalls = [];
    const openChatDrawer = (row, opts) => {
      openedTasks.push({ row, opts });
      if (opts && opts.silent) {
        return new Promise((resolve) => { resolveDrawerRefresh = resolve; });
      }
      chatDrawer.task = { ...row };
      return Promise.resolve(true);
    };

    api = useRemote({
      API_BASE: '/api/v1',
      auth: { user: { username: 'demo' } },
      chatDrawer,
      fetchTasks: (o) => fetchTasksCalls.push(o),
      getJson: async (url) => {
        if (url.endsWith('/remote/runs')) {
          return { id: 'new-run-1', action: 'new', status: 'queued', source: 'antigravity', device_name: 'M4', workspace_path: '/ws', model: 'gemini-4-neon', effort: 'high' };
        }
        return { runs: [] };
      },
      meta: { bark_enabled: false },
      openChatDrawer,
      tasks,
      getAuthToken: () => 'tok',
      getDrawerSeq: () => 1,
    });

    api.connectRemoteWs();
    const ws = wsInstances[0];
    ws.onopen();

    // 1) 派生任务等待中发生 WS 重连：hello 携带已绑定的 result_task_id 应自动跳转至新会话
    api.drawerContinue.pendingDeriveRunId = 'der-1';
    api.drawerContinue.activeRunId = 'der-1';
    ws.onmessage({
      data: JSON.stringify({
        type: 'hello',
        devices: [],
        active_runs: [{
          id: 'der-1', action: 'derive_cli', status: 'running', source: 'antigravity',
          device_name: 'M4', task_id: 4401, result_task_id: 4402, last_seq: 2,
        }],
      }),
    });
    assert.equal(api.drawerContinue.pendingDeriveRunId, '');
    assert.equal(openedTasks.length, 1);
    assert.equal(openedTasks[0].row.id, 4402);

    // 2) continue 任务在 task_synced 到达时：静默刷新未完成前先保留卡片，刷新完成后再收起；纯 /compact 给成功提示
    api.drawerContinue.activeRunId = 'cont-1';
    api.remote.runsById['cont-1'] = {
      id: 'cont-1', action: 'continue', status: 'completed', task_id: 4402, result_task_id: 4402,
      prompt: '/compact', output_text: '', last_seq: 3, synced_to_task: false,
    };
    assert.ok(api.visibleDrawerRemoteRun.value);
    ws.onmessage({
      data: JSON.stringify({
        type: 'run_event',
        run_id: 'cont-1',
        seq: 4,
        event: 'task_synced',
        status: 'completed',
        task_id: 4402,
        result_task_id: 4402,
        run: {
          id: 'cont-1', action: 'continue', status: 'completed', task_id: 4402, result_task_id: 4402,
          prompt: '/compact', output_text: '', last_seq: 4, synced_to_task: true,
        },
      }),
    });
    // 静默刷新完成前仍保持可见，防止闪白
    assert.ok(api.visibleDrawerRemoteRun.value);
    assert.equal(api.drawerContinue.syncRefreshingRunId, 'cont-1');
    assert.ok(toasts.some(([lvl, txt]) => lvl === 'success' && txt === '上下文压缩完成'));
    resolveDrawerRefresh(true);
    await Promise.resolve();
    await Promise.resolve();
    assert.equal(api.drawerContinue.syncRefreshingRunId, '');
    assert.equal(api.visibleDrawerRemoteRun.value, null);

    // 3) 新建远程任务弹窗：下发后进入等待态，拿到 result_task_id 后自动关闭弹窗并打开新会话抽屉
    api.remoteNew.visible = true;
    api.remoteNew.device_name = 'M4';
    api.remoteNew.workspace_path = '/ws';
    api.remoteNew.prompt = '帮我建个新任务';
    await api.submitRemoteNew();
    assert.equal(api.remoteNew.pendingNewRunId, 'new-run-1');
    assert.equal(api.isNewRunHandoffWaiting.value, true);
    ws.onmessage({
      data: JSON.stringify({
        type: 'run_event',
        run_id: 'new-run-1',
        seq: 1,
        event: 'session',
        status: 'running',
        result_task_id: 5001,
        run: {
          id: 'new-run-1', action: 'new', status: 'running', source: 'antigravity',
          device_name: 'M4', result_task_id: 5001, last_seq: 1,
        },
      }),
    });
    assert.equal(api.remoteNew.visible, false);
    assert.equal(api.remoteNew.pendingNewRunId, '');
    assert.equal(api.drawerContinue.activeRunId, 'new-run-1');
    assert.equal(openedTasks[openedTasks.length - 1].row.id, 5001);

    // 4) 断线期间任务结束不在 active_runs 时，hello 应自动补发 subscribe
    api.drawerContinue.activeRunId = 'missed-run-1';
    api.remote.runsById['missed-run-1'] = {
      id: 'missed-run-1', action: 'continue', status: 'running', task_id: 5001, last_seq: 7, synced_to_task: false,
    };
    ws.sent.length = 0;
    ws.onmessage({ data: JSON.stringify({ type: 'hello', devices: [], active_runs: [] }) });
    assert.ok(ws.sent.some((m) => m.type === 'subscribe' && m.run_id === 'missed-run-1' && m.after_seq === 7));

    // 5) Codex 原地续聊撞写锁收到 forked 后还原原任务状态，收到新 session 后自动跳转到分叉新会话
    chatDrawer.visible = true;
    chatDrawer.task = { id: 4417, source: 'codex', status: 'running', notify_on_complete: true };
    tasks.value = [{ id: 4417, source: 'codex', status: 'running', notify_on_complete: true }];
    api.drawerContinue.activeRunId = 'codex-fork-run';
    api.remote.runsById['codex-fork-run'] = {
      id: 'codex-fork-run', action: 'continue', status: 'running', source: 'codex',
      device_name: '7900X', task_id: 4417, target_session_id: '01a29b38', last_seq: 1,
    };
    ws.onmessage({
      data: JSON.stringify({
        type: 'run_event',
        run_id: 'codex-fork-run',
        seq: 2,
        event: 'forked',
        status: 'running',
        task_id: 4417,
        run: {
          id: 'codex-fork-run', action: 'derive_cli', status: 'running', source: 'codex',
          device_name: '7900X', task_id: 4417, target_session_id: null, last_seq: 2,
        },
      }),
    });
    assert.equal(api.drawerContinue.pendingDeriveRunId, 'codex-fork-run');
    assert.equal(chatDrawer.task.status, 'completed');
    assert.equal(chatDrawer.task.notify_on_complete, false);
    assert.equal(tasks.value[0].status, 'completed');

    ws.onmessage({
      data: JSON.stringify({
        type: 'run_event',
        run_id: 'codex-fork-run',
        seq: 3,
        event: 'session',
        status: 'running',
        task_id: 4417,
        result_task_id: 4499,
        session_id: '01a29f00',
        run: {
          id: 'codex-fork-run', action: 'derive_cli', status: 'running', source: 'codex',
          device_name: '7900X', task_id: 4417, result_task_id: 4499, result_session_id: '01a29f00', last_seq: 3,
        },
      }),
    });
    assert.equal(api.drawerContinue.pendingDeriveRunId, '');
    assert.equal(api.drawerContinue.activeRunId, 'codex-fork-run');
    assert.equal(openedTasks[openedTasks.length - 1].row.id, 4499);
    assert.ok(toasts.some(([lvl, txt]) => lvl === 'success' && txt.includes('自动分叉')));
  } finally {
    if (api) api.disconnectRemoteWs();
    globalThis.Vue = prevVue;
    globalThis.ElementPlus = prevEl;
    globalThis.window = prevWindow;
    globalThis.WebSocket = prevWs;
  }
});

test('语音静音停顿检测器自适应底噪并按停顿 1.8 秒自动触发停录', () => {
  // 1) 纯环境底噪与单次短点击声不应误触发自动停录
  const det1 = createSilenceDetector({ silenceMs: 1800, minSpeechMs: 260 });
  let t = 0;
  for (let i = 0; i < 40; i += 1) {
    const r = det1.feed(0.008, t);
    assert.equal(r.hasSpeech, false);
    assert.equal(r.shouldStop, false);
    t += 60;
  }
  // 短暂点击脉冲（120ms < 260ms）后回归静音，应衰减且不触发
  det1.feed(0.08, t); t += 60;
  det1.feed(0.08, t); t += 60;
  for (let i = 0; i < 35; i += 1) {
    const r = det1.feed(0.006, t);
    assert.equal(r.shouldStop, false);
    t += 60;
  }

  // 2) 开录即开口、句中短停顿不打断、说完停顿满 1800ms 自动触发一次
  const det2 = createSilenceDetector({ silenceMs: 1800, minSpeechMs: 260 });
  t = 0;
  for (let i = 0; i < 6; i += 1) {
    det2.feed(0.075, t);
    t += 60;
  }
  let mid = det2.feed(0.075, t);
  assert.equal(mid.hasSpeech, true);
  assert.equal(mid.shouldStop, false);
  // 句中停顿 900ms（< 1800ms）后继续说，静音计时清零
  for (let i = 0; i < 15; i += 1) {
    t += 60;
    mid = det2.feed(0.005, t);
    assert.equal(mid.shouldStop, false);
  }
  assert.ok(mid.silenceProgress > 0);
  t += 60;
  const resumed = det2.feed(0.07, t);
  assert.equal(resumed.silenceMs, 0);
  assert.equal(resumed.silenceProgress, 0);

  // 说完后连续静音满 1800ms 触发 shouldStop 且仅触发一次
  let stopCount = 0;
  for (let i = 0; i < 35; i += 1) {
    t += 60;
    const res = det2.feed(0.005, t);
    if (res.shouldStop) stopCount += 1;
  }
  assert.equal(stopCount, 1);
});

test('useScoring 批量打分全成功与中止自动关闭弹窗，429 熔断或失败保留弹窗展示详情', async () => {
  const prevVue = globalThis.Vue;
  const prevEl = globalThis.ElementPlus;
  const messages = [];
  globalThis.Vue = { reactive: (obj) => obj };
  globalThis.ElementPlus = {
    ElMessage: {
      success: (msg) => messages.push(['success', msg]),
      warning: (msg) => messages.push(['warning', msg]),
      info: (msg) => messages.push(['info', msg]),
      error: (msg) => messages.push(['error', msg])
    }
  };

  try {
    let fetchTasksCalls = [];
    let fetchStatsCount = 0;
    let pollResponses = [];
    let startResp = null;
    let cancelResp = null;

    const getJson = async (url, opts) => {
      if (url.endsWith('/ai-score/batch') && opts?.method === 'POST') return startResp;
      if (url.endsWith('/cancel') && opts?.method === 'POST') return cancelResp;
      if (url.includes('/ai-score/batch/')) return pollResponses.shift();
      return {};
    };

    const scoring = useScoring({
      API_BASE: '/api/v1',
      chatDrawer: { task: null },
      dateRange: { value: [] },
      fetchStats: async () => { fetchStatsCount += 1; },
      fetchTasks: async (opts) => { fetchTasksCalls.push(opts); },
      filters: {},
      getJson,
      meta: { ai_score_enabled: true },
      reload: () => {},
      tasks: { value: [] },
      autoCloseDelayMs: 0
    });

    // 1) 全成功：自动关闭弹窗并弹包含请求数与降分摘要的成功提示，且 fetchTasks 跳过统计联动防双发
    scoring.batchScore.visible = true;
    startResp = { job_id: 'j-ok', status: 'running', concurrency: 3, pack_max_tasks: 10, total: 12 };
    pollResponses = [{
      job_id: 'j-ok', status: 'completed', stage: 'done', total: 12, done: 12,
      succeeded: 12, failed: 0, api_requests: 2, penalties_applied: 1, skipped_sensitive: 1, errors: []
    }];
    await scoring.startBatchScore();
    assert.equal(scoring.batchScore.visible, false);
    assert.equal(fetchTasksCalls.length, 1);
    assert.deepEqual(fetchTasksCalls[0], { silent: true, skipStatsCascade: true });
    assert.equal(fetchStatsCount, 1);
    assert.equal(messages[messages.length - 1][0], 'success');
    assert.match(messages[messages.length - 1][1], /成功 12 条.*共 2 次请求.*跨会话降分 1 条.*敏感跳过 1 条/);

    // 2) 429 熔断：保留弹窗展示详情，并弹 warning
    scoring.batchScore.visible = true;
    startResp = { job_id: 'j-rl', status: 'running', concurrency: 3, pack_max_tasks: 10, total: 20 };
    pollResponses = [{
      job_id: 'j-rl', status: 'rate_limited', stage: 'done', total: 20, done: 10,
      succeeded: 10, failed: 0, api_requests: 2, rate_limited: true,
      rate_limit_message: 'Decisions API 配额已耗尽', errors: []
    }];
    await scoring.startBatchScore();
    assert.equal(scoring.batchScore.visible, true);
    assert.equal(scoring.batchScore.job.status, 'rate_limited');
    assert.equal(messages[messages.length - 1][0], 'warning');
    assert.match(messages[messages.length - 1][1], /429 限流已熔断.*已成功 10 条.*剩余 10 条/);

    // 3) 存在失败项：保留弹窗查看错误明细
    scoring.batchScore.visible = true;
    startResp = { job_id: 'j-part', status: 'running', concurrency: 1, pack_max_tasks: 10, total: 5 };
    pollResponses = [{
      job_id: 'j-part', status: 'completed', stage: 'done', total: 5, done: 5,
      succeeded: 3, failed: 2, api_requests: 1, errors: ['某任务失败']
    }];
    await scoring.startBatchScore();
    assert.equal(scoring.batchScore.visible, true);
    assert.equal(messages[messages.length - 1][0], 'warning');

    // 4) 阶段 2 归因存在 errors（即使 failed === 0）：保留弹窗不自动关闭
    scoring.batchScore.visible = true;
    startResp = { job_id: 'j-fup-err', status: 'running', concurrency: 1, pack_max_tasks: 10, total: 3 };
    pollResponses = [{
      job_id: 'j-fup-err', status: 'completed', stage: 'done', total: 3, done: 3,
      succeeded: 3, failed: 0, api_requests: 2, errors: ['[归因] 某条归因异常']
    }];
    await scoring.startBatchScore();
    assert.equal(scoring.batchScore.visible, true);
    assert.equal(messages[messages.length - 1][0], 'warning');
    assert.match(messages[messages.length - 1][1], /跨会话归因异常/);

    // 5) 阶段 2 触发 429 熔断（done === total 但 followup_done < followup_total）：提示跨会话归因剩余条数
    scoring.batchScore.visible = true;
    startResp = { job_id: 'j-rl-fup', status: 'running', concurrency: 1, pack_max_tasks: 10, total: 5 };
    pollResponses = [{
      job_id: 'j-rl-fup', status: 'rate_limited', stage: 'done', total: 5, done: 5,
      succeeded: 5, failed: 0, followup_total: 3, followup_done: 1, api_requests: 2,
      rate_limited: true, rate_limit_message: 'Decisions API 配额已耗尽', errors: []
    }];
    await scoring.startBatchScore();
    assert.equal(scoring.batchScore.visible, true);
    assert.match(messages[messages.length - 1][1], /跨会话归因剩余 2 条未执行/);

    // 6) 用户手动中止 + 同一 job_id 重复终态回报：自动关闭弹窗且仅触发一次提示
    scoring.batchScore.visible = true;
    scoring.batchScore.job.job_id = 'j-cancel';
    scoring.batchScore.job.status = 'running';
    cancelResp = { job_id: 'j-cancel', status: 'cancelled', stage: 'done', total: 10, done: 4, succeeded: 4, failed: 0 };
    const beforeCancelMsgs = messages.length;
    await scoring.cancelBatchScore();
    assert.equal(scoring.batchScore.visible, false);
    assert.equal(messages.length, beforeCancelMsgs + 1);
    assert.equal(messages[messages.length - 1][0], 'info');
    assert.match(messages[messages.length - 1][1], /已中止批量 AI 打分（已完成 4 条）/);
    // 模拟在途轮询延迟返回同一取消态，不得重复弹 Toast
    await scoring.cancelBatchScore();
    assert.equal(messages.length, beforeCancelMsgs + 1);

    assert.equal(buildBatchSummaryText({ succeeded: 5, api_requests: 1 }), '批量 AI 打分完成：成功 5 条（共 1 次请求）');
    scoring.stopBatchPoll();
  } finally {
    globalThis.Vue = prevVue;
    globalThis.ElementPlus = prevEl;
  }
});
