import { requestTracker, buildTasksSig, priceLabel, loadGroupReport, loadOverview } from './dashboard-data.mjs';
import {
  COST_BUCKET_META, SOURCE_COLOR, avgCostPerUse, byAvgCostPerUse, byCacheHitRate, byCostPerM, byScore,
  cacheHitRate, cacheHitRateText, costClass, costPerMOfTask, costPerMText, cstDate, formatInt,
  formatTaskScore, formatTokens, modelColor, promptTokensOf, rateText, scoreBadgeClass,
  scoreSummaryTooltip, scoreText, scoreTierLabel, signalChipClass, sliderStyle, sourceLabel,
  taskScoreTitle
} from './format.mjs';
import { useAnalytics } from './analytics.mjs';
import { SEQ_BLUE, useCharts } from './charts.mjs';
import { aggregateTools, renderMarkdown, splitAssistant, useConversation } from './conversation.mjs';
import { useScoring } from './scoring.mjs';
import { applyInheritedRemoteModel } from './remote-models.mjs';
import { useRemote } from './remote.mjs';

const { createApp, ref, reactive, computed, onMounted, onUnmounted, nextTick, watch } = Vue;

// 前端按 location.pathname 拼 API 地址，兼容安全路径前缀
const API_BASE = `${window.location.pathname.replace(/\/+$/, '')}/api/v1`;

// 登录令牌存本机浏览器；隐私模式等读不到时退化为只在本页有效
const TOKEN_KEY = 'ai_dashboard_token';
const tokenStore = {
  get() { try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; } },
  set(v) { try { v ? localStorage.setItem(TOKEN_KEY, v) : localStorage.removeItem(TOKEN_KEY); } catch (e) { /* 忽略 */ } }
};
let authToken = tokenStore.get();

createApp({
  setup() {
    const loading = ref(false);
    const tasks = ref([]);
    const meta = reactive({
      models: [], devices: [], version: '',
      ai_score_enabled: false, ai_score_model: '',
      bark_enabled: false,
      voice_enabled: false, voice_transcribe_model: '', voice_refine_model: '', voice_refine_thinking_level: '',
    });
    const notifyingIds = reactive({});
    let pendingDeepLinkTaskId = (() => {
      try {
        const v = Number(new URLSearchParams(window.location.search).get('task'));
        return Number.isInteger(v) && v > 0 ? v : 0;
      } catch (e) { return 0; }
    })();
    const emptyAgg = {
      usage_count: 0, rounds: 0,
      input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0,
      total_tokens: 0, cost: 0, avg_cost: 0, unpriced_count: 0,
      cache_hit_rate: null, cost_per_m_tokens: null,
      rated_count: 0, manual_rated_count: 0, auto_rated_count: 0,
      good_count: 0, medium_count: 0, poor_count: 0,
      avg_score: null, simple_avg_score: null,
      weighted_score_sum: 0, score_weight_sum: 0, score_sum: 0,
      non_light_rated_count: 0, non_light_avg_score: null,
      non_light_weighted_score_sum: 0, non_light_score_weight_sum: 0, non_light_score_sum: 0
    };
    const stats = reactive({ ...emptyAgg });
    const trend = reactive({ daily: [] });
    const insights = reactive({ models: [], cost_buckets: [] });
    const calendar = reactive({ daily: [] });
    const CALENDAR_DAYS = 91;
    const calendarEnd = computed(() => (dateRange.value && dateRange.value.length === 2 ? dateRange.value[1] : cstDate()));

    const trendMetric = ref('cost');
    const modelRankMetric = ref('cost');
    const modelScoreScope = ref('all');
    const showAllModels = ref(false);

    const report = reactive({ group_by: 'model', rows: [], total: { ...emptyAgg } });
    const reportLoading = ref(false);
    const groups = [
      { value: 'model', label: '按模型' },
      { value: 'source', label: '按工具' },
      { value: 'device', label: '按设备' },
      { value: 'date', label: '按日期' }
    ];
    const groupLabel = computed(() => ({ model: '模型', source: '工具', device: '设备', date: '日期' }[report.group_by]));

    const ranges = [
      { key: 'today', label: '今天' },
      { key: 'yesterday', label: '昨天' },
      { key: '7d', label: '近 7 天' },
      { key: '30d', label: '近 30 天' },
      { key: 'month', label: '本月' },
      { key: 'all', label: '全部' }
    ];
    const rangeDates = (key) => ({
      today: [cstDate(), cstDate()],
      yesterday: [cstDate(-1), cstDate(-1)],
      '7d': [cstDate(-6), cstDate()],
      '30d': [cstDate(-29), cstDate()],
      month: [cstDate().slice(0, 8) + '01', cstDate()],
      all: []
    }[key]);
    const dateRange = ref(rangeDates('7d'));
    const activeRange = computed(() => {
      const cur = (dateRange.value || []).join();
      const hit = ranges.find((r) => rangeDates(r.key).join() === cur);
      return hit ? hit.key : '';
    });
    const rangeLabel = computed(() => {
      const r = ranges.find((x) => x.key === activeRange.value);
      if (r) return r.label;
      return dateRange.value && dateRange.value.length ? `${dateRange.value[0]} 至 ${dateRange.value[1]}` : '全部';
    });

    const sourceOptions = [
      { value: 'antigravity', label: 'Antigravity' },
      { value: 'claude', label: 'Claude Code' },
      { value: 'codex', label: 'Codex' },
      { value: 'grok', label: 'Grok Build' }
    ];
    const costRangeOptions = COST_BUCKET_META.map((b) => ({ value: b.key, label: b.label, color: b.color }));
    const ratingOptions = [
      { value: '好', cls: 'on-good' },
      { value: '中', cls: 'on-mid' },
      { value: '差', cls: 'on-bad' }
    ];

    const filters = reactive({
      keyword: '', source: '', model_name: '', device_name: '', cost_range: '', rating: '', score_source: '',
      favorited: false, status: '', sort_by: 'sort_time', order: 'desc'
    });
    const pagination = reactive({ page: 1, pageSize: 20, total: 0 });
    const runningCount = ref(0);
    const nowTick = ref(Date.now());
    const chatDrawer = reactive({
      visible: false, loading: false, sharing: false, favoriting: false, cancelling: false,
      renaming: false, renameText: '', savingRename: false,
      editingNote: false, noteText: '', savingNote: false,
      task: {}, messages: [], hideTools: false
    });
    const expandedToolGroups = reactive({});
    const toggleToolGroup = (key) => { expandedToolGroups[key] = !expandedToolGroups[key]; };
    const renameInputEl = ref(null);
    const noteInputEl = ref(null);
    const reportTableRef = ref(null);
    const viewportWidth = ref(window.innerWidth);
    const isMobile = computed(() => viewportWidth.value <= 680);
    const isCompact = computed(() => viewportWidth.value <= 768);
    const drawerSize = computed(() => (viewportWidth.value < 900 ? '100%' : `${Math.min(1440, Math.round(viewportWidth.value * 0.84))}px`));

    // 汇总报表与移动端图表折叠：PC 端（>768px）默认展开，手机端（<=768px）默认折叠
    const isCompactViewport = () => window.innerWidth <= 768;
    const reportExpanded = ref(!isCompactViewport());
    let reportUserToggled = false;
    const toggleReportExpanded = () => {
      reportUserToggled = true;
      reportExpanded.value = !reportExpanded.value;
      if (reportExpanded.value) {
        nextTick(() => {
          if (reportTableRef.value && typeof reportTableRef.value.doLayout === 'function') {
            reportTableRef.value.doLayout();
          }
        });
      }
    };
    const reportBriefText = computed(() => {
      if (!report.rows.length) return '';
      const groupTitle = (groups.find((g) => g.value === report.group_by) || {}).label || '';
      const cost = report.total && typeof report.total.cost === 'number' ? `$${report.total.cost.toFixed(2)}` : '$0.00';
      return `${groupTitle} · ${report.rows.length} 项 · ${cost}`;
    });

    const analyticsExpanded = ref(!isCompactViewport());
    let analyticsUserToggled = false;
    const toggleAnalyticsExpanded = () => {
      analyticsUserToggled = true;
      analyticsExpanded.value = !analyticsExpanded.value;
      if (analyticsExpanded.value) {
        nextTick(() => {
          renderCharts();
          resizeCharts();
        });
      }
    };
    const analyticsBriefText = computed(() => {
      const parts = [];
      const n = trend.daily.length;
      if (n) {
        const sum = trend.daily.reduce((s, d) => s + (d.cost || 0), 0);
        parts.push(`日均 $${(sum / n).toFixed(2)}`);
      }
      if (calendarStats.value.activeDays) {
        parts.push(`活跃 ${calendarStats.value.activeDays} 天`);
      }
      return parts.join(' · ');
    });

    const {
      calendarStats, costDistItems, costDistTotal, drawerTokenSegments, kpiTokenBarTitle, kpiTokenSegments,
      rankedModels, scoreFillClass, scoredModels, sourceShareItems, sourceShareTotal, tokenBreakdown,
      trendSummaryText, visibleRankedModels
    } = useAnalytics({
      calendar, chatDrawer, insights, modelRankMetric, modelScoreScope, showAllModels, stats, trend, trendMetric
    });

    // 模型选项跟随所选工具
    const modelOptions = computed(() => {
      const names = meta.models.filter((m) => !filters.source || m.source === filters.source).map((m) => m.model_name);
      return [...new Set(names)];
    });

    const filterParams = () => {
      const p = new URLSearchParams();
      for (const k of ['keyword', 'source', 'model_name', 'device_name', 'cost_range', 'rating', 'score_source', 'status']) {
        if (filters[k]) p.append(k, filters[k]);
      }
      if (filters.favorited) p.append('favorited', 'true');
      if (dateRange.value && dateRange.value.length === 2) {
        p.append('date_from', dateRange.value[0]);
        p.append('date_to', dateRange.value[1]);
      }
      return p;
    };

    const runningElapsed = (iso) => {
      if (!iso) return '';
      const ts = Date.parse(iso);
      if (!Number.isFinite(ts)) return '';
      const sec = Math.max(0, Math.floor((nowTick.value - ts) / 1000));
      const h = Math.floor(sec / 3600);
      const m = Math.floor((sec % 3600) / 60);
      const s = sec % 60;
      const pad = (n) => String(n).padStart(2, '0');
      return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
    };

    const taskRowClass = ({ row }) => (row && row.status === 'running' ? 'row-running' : '');

    const auth = reactive({ ready: false, user: '', mode: 'login', username: '', password: '', password2: '', submitting: false, error: '', allowRegister: true });

    let keywordTimer = null;
    const setToken = (token) => {
      authToken = token;
      tokenStore.set(token);
    };
    const requireLogin = (message) => {
      clearTimeout(keywordTimer);
      keywordTimer = null;
      stopLiveTimers();
      stopBatchPoll();
      resetAllVoiceStates();
      batchScore.visible = false;
      disconnectRemoteWs();
      remote.devices = [];
      setToken('');
      auth.user = '';
      auth.password = auth.password2 = '';
      auth.error = message || '';
      auth.ready = true;
    };

    const getJson = async (url, init = {}) => {
      const headers = { ...(init.headers || {}) };
      if (authToken) headers.Authorization = `Bearer ${authToken}`;
      const res = await fetch(url, { ...init, headers });
      if (res.status === 401) {
        if (auth.user) requireLogin('登录已过期，请重新登录');
        const err = new Error(`401 ${url}`);
        err.status = 401;
        throw err;
      }
      if (!res.ok) {
        let detail = '';
        try {
          const payload = await res.json();
          if (payload && typeof payload.detail === 'string') {
            detail = payload.detail;
          } else if (payload && Array.isArray(payload.detail)) {
            detail = payload.detail.map((d) => (d && d.msg ? String(d.msg) : '')).filter(Boolean).join('；');
          }
        } catch (e) {}
        const err = new Error(detail || `${res.status} ${url}`);
        err.status = res.status;
        err.detail = detail;
        throw err;
      }
      return res.json();
    };

    const setAuthMode = (mode) => {
      auth.mode = mode;
      auth.error = '';
    };

    const onLoggedIn = (username) => {
      auth.user = username;
      auth.password = auth.password2 = '';
      auth.error = '';
      auth.ready = true;
      nextTick(() => {
        refreshAll();
        schedulePoll();
        connectRemoteWs();
        resizeCharts();
        if (pendingDeepLinkTaskId) {
          const targetId = pendingDeepLinkTaskId;
          pendingDeepLinkTaskId = 0;
          openTaskById(targetId);
          try {
            const u = new URL(window.location.href);
            u.searchParams.delete('task');
            history.replaceState(getFilterState(), '', u.pathname + u.search + u.hash);
          } catch (e) {}
        }
      });
    };

    const submitAuth = async () => {
      if (auth.submitting) return;
      const username = auth.username.trim();
      if (!/^[A-Za-z0-9_.-]{3,32}$/.test(username)) return (auth.error = '账号为 3-32 位字母、数字、_ . -');
      if (auth.password.length < 6) return (auth.error = '密码至少 6 位');
      if (auth.mode === 'register' && auth.password !== auth.password2) return (auth.error = '两次密码不一致');
      auth.submitting = true;
      auth.error = '';
      try {
        const res = await fetch(`${API_BASE}/auth/${auth.mode}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username, password: auth.password, kind: 'web' })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          if (typeof data.detail === 'string' && data.detail) {
            auth.error = data.detail;
          } else if (res.status === 429) {
            auth.error = '请求过于频繁，请稍后再试';
          } else {
            auth.error = auth.mode === 'login' ? '登录失败' : '注册失败，检查账号和密码格式';
          }
          return;
        }
        setToken(data.token);
        onLoggedIn(data.username);
      } catch (e) {
        auth.error = '连接服务器失败';
      } finally {
        auth.submitting = false;
      }
    };

    const logout = async () => {
      try {
        await getJson(`${API_BASE}/auth/logout`, { method: 'POST' });
      } catch (e) {
        console.error(e);
      }
      requireLogin('');
    };

    const initAuth = async () => {
      try {
        const opts = await fetch(`${API_BASE}/auth/options`).then((r) => r.json());
        auth.allowRegister = opts.allow_register !== false;
      } catch (e) { /* 拿不到就按开放注册显示 */ }
      if (!authToken) return requireLogin('');
      try {
        onLoggedIn((await getJson(`${API_BASE}/auth/me`)).username);
      } catch (e) {
        requireLogin('');
      }
    };

    const startTaskRequest = requestTracker(loading);
    const startReportRequest = requestTracker(reportLoading);
    let statsSeq = 0;
    let drawerSeq = 0;
    let pollTimer = null;
    let clockTimer = null;
    let lastSnapshotSig = '';

    const syncClockTimer = () => {
      const needClock = Boolean(auth.user && (runningCount.value > 0 || (chatDrawer.visible && chatDrawer.task.status === 'running')));
      if (needClock && !clockTimer) {
        nowTick.value = Date.now();
        clockTimer = setInterval(() => { nowTick.value = Date.now(); }, 1000);
      } else if (!needClock && clockTimer) {
        clearInterval(clockTimer);
        clockTimer = null;
      }
    };

    const stopLiveTimers = () => {
      clearTimeout(pollTimer);
      pollTimer = null;
      if (clockTimer) {
        clearInterval(clockTimer);
        clockTimer = null;
      }
    };

    const schedulePoll = () => {
      clearTimeout(pollTimer);
      pollTimer = null;
      if (!auth.user || document.visibilityState !== 'visible') return;
      const intervalMs = runningCount.value > 0 ? 5000 : 20000;
      pollTimer = setTimeout(async () => {
        pollTimer = null;
        if (!auth.user || document.visibilityState !== 'visible') return;
        await fetchTasks({ silent: true });
        schedulePoll();
      }, intervalMs);
    };

    const fetchTasks = async (opts) => {
      const silent = Boolean(opts && typeof opts === 'object' && opts.silent);
      const skipStatsCascade = Boolean(opts && typeof opts === 'object' && opts.skipStatsCascade);
      const request = startTaskRequest(silent);
      try {
        const prevSig = lastSnapshotSig;
        const p = filterParams();
        p.append('sort_by', filters.sort_by);
        p.append('order', filters.order);
        p.append('page', pagination.page);
        p.append('page_size', pagination.pageSize);
        const data = await getJson(`${API_BASE}/tasks?${p}`);
        if (!request.isCurrent()) return;
        tasks.value = data.items;
        pagination.total = data.total;
        runningCount.value = data.running_count || 0;
        const nextSig = buildTasksSig(data.items, runningCount.value, data.total);
        lastSnapshotSig = nextSig;
        syncClockTimer();
        // 静默轮询发现任务状态/列表摘要有实质变化（含短任务开始并完成）时，联动静默刷新统计和当前抽屉
        if (silent && prevSig && nextSig !== prevSig) {
          fetchMeta();
          if (!skipStatsCascade) {
            fetchStats({ silent: true }).catch((e) => { if (e && e.status !== 401) console.error(e); });
          }
          if (chatDrawer.visible && chatDrawer.task.id && !chatDrawer.renaming && !chatDrawer.editingNote) {
            const matched = data.items.find((it) => it.id === chatDrawer.task.id);
            if (matched && (
              matched.status !== chatDrawer.task.status
              || matched.total_tokens !== chatDrawer.task.total_tokens
              || matched.rounds !== chatDrawer.task.rounds
              || matched.cost !== chatDrawer.task.cost
              || matched.pricing_missing !== chatDrawer.task.pricing_missing
              || matched.score !== chatDrawer.task.score
              || matched.score_source !== chatDrawer.task.score_source
            )) {
              openChatDrawer(matched, { silent: true });
            }
          }
        }
      } catch (e) {
        if (!request.isCurrent() || e.status === 401) return;
        console.error(e);
        if (!silent) ElementPlus.ElMessage.error('加载任务失败');
      } finally {
        request.finish();
      }
    };

    const drilledDate = ref('');
    const drilledModelSource = ref(null);
    let previousDateRange = [];

    const fetchReport = async (opts) => {
      const silent = Boolean(opts && typeof opts === 'object' && opts.silent);
      const request = startReportRequest(silent);
      try {
        const p = filterParams();
        if (report.group_by === 'model') {
          p.delete('model_name');
          if (filters.model_name && drilledModelSource.value !== null) {
            drilledModelSource.value ? p.set('source', drilledModelSource.value) : p.delete('source');
          }
        } else if (report.group_by === 'source') {
          p.delete('source');
        } else if (report.group_by === 'device') {
          p.delete('device_name');
        } else if (report.group_by === 'date' && drilledDate.value) {
          if (previousDateRange.length === 2) {
            p.set('date_from', previousDateRange[0]);
            p.set('date_to', previousDateRange[1]);
          } else {
            p.delete('date_from');
            p.delete('date_to');
          }
        }
        const data = await loadGroupReport(getJson, API_BASE, p, report.group_by, opts && opts.shared);
        if (!request.isCurrent()) return;
        Object.assign(report, data);
      } finally {
        request.finish();
      }
    };

    const fetchStats = async (opts) => {
      const silent = Boolean(opts && typeof opts === 'object' && opts.silent);
      const seq = ++statsSeq;
      const p = filterParams();
      const cp = filterParams();
      const end = calendarEnd.value;
      const start = new Date(Date.parse(end) - (CALENDAR_DAYS - 1) * 86400e3).toISOString().slice(0, 10);
      cp.set('date_from', start);
      cp.set('date_to', end);
      const [summary, tr, ins, cal] = await loadOverview(
        getJson, API_BASE, p, cp, shared => fetchReport({ silent, shared })
      );
      if (seq !== statsSeq) return;
      Object.assign(stats, summary);
      Object.assign(trend, tr);
      Object.assign(insights, ins);
      Object.assign(calendar, cal);
      renderCharts();
    };

    const setGroup = (g) => {
      report.group_by = g;
      fetchReport().catch((e) => { if (e && e.status !== 401) console.error(e); });
    };

    const getFilterState = () => ({
      keyword: filters.keyword,
      source: filters.source,
      model_name: filters.model_name,
      device_name: filters.device_name,
      cost_range: filters.cost_range,
      rating: filters.rating,
      score_source: filters.score_source,
      favorited: Boolean(filters.favorited),
      status: filters.status,
      dateRange: dateRange.value ? [...dateRange.value] : [],
      drilledDate: drilledDate.value,
      previousDateRange: previousDateRange ? [...previousDateRange] : [],
      drilledModelSource: drilledModelSource.value
    });

    const pushHistory = () => {
      try { history.pushState(getFilterState(), ''); } catch (e) {}
    };

    const isRowDateSelected = (dateStr) => Boolean(drilledDate.value && drilledDate.value === dateStr);
    const isModelRowSelected = (row) => filters.model_name === row.key && (!filters.source || filters.source === (row.source || ''));

    const activeFilterTag = computed(() => {
      if (filters.model_name) {
        const labelVal = filters.source ? `${filters.model_name}（${sourceLabel(filters.source)}）` : filters.model_name;
        return { type: 'model', label: '模型', value: labelVal };
      }
      if (filters.source) return { type: 'source', label: '工具', value: sourceLabel(filters.source) };
      if (filters.device_name) return { type: 'device', label: '设备', value: filters.device_name };
      if (drilledDate.value && report.group_by === 'date') {
        return { type: 'date', label: '日期', value: drilledDate.value };
      }
      return null;
    });

    const clearActiveFilter = () => {
      if (filters.model_name) {
        filters.model_name = '';
        if (drilledModelSource.value !== null) {
          filters.source = drilledModelSource.value;
          drilledModelSource.value = null;
        }
      } else if (filters.source) {
        filters.source = '';
      } else if (filters.device_name) {
        filters.device_name = '';
      } else if (drilledDate.value) {
        dateRange.value = previousDateRange || [];
        drilledDate.value = '';
      }
      pushHistory();
      reload();
    };

    const reportRowClass = ({ row }) => {
      if (report.group_by === 'model' && isModelRowSelected(row)) return 'row-selected';
      if (report.group_by === 'source' && filters.source === row.key) return 'row-selected';
      if (report.group_by === 'device' && filters.device_name === row.key) return 'row-selected';
      if (report.group_by === 'date' && isRowDateSelected(row.key)) return 'row-selected';
      return '';
    };

    const drillDown = (row) => {
      if (report.group_by === 'model') {
        if (isModelRowSelected(row)) {
          filters.model_name = '';
          if (drilledModelSource.value !== null) {
            filters.source = drilledModelSource.value;
            drilledModelSource.value = null;
          }
        } else {
          if (drilledModelSource.value === null) drilledModelSource.value = filters.source;
          filters.source = row.source || '';
          filters.model_name = row.key;
        }
      } else if (report.group_by === 'source') {
        drilledModelSource.value = null;
        if (filters.source === row.key) {
          filters.source = '';
        } else {
          filters.source = row.key;
          filters.model_name = '';
        }
      } else if (report.group_by === 'device') {
        if (row.key === '未知') return;
        filters.device_name = filters.device_name === row.key ? '' : row.key;
      } else {
        if (isRowDateSelected(row.key)) {
          dateRange.value = previousDateRange || [];
          drilledDate.value = '';
        } else {
          if (!drilledDate.value) previousDateRange = dateRange.value ? [...dateRange.value] : [];
          drilledDate.value = row.key;
          dateRange.value = [row.key, row.key];
        }
      }
      pushHistory();
      reload();
    };

    const toggleModelFilter = (modelName) => {
      if (drilledModelSource.value !== null) {
        filters.source = drilledModelSource.value;
        drilledModelSource.value = null;
      }
      filters.model_name = filters.model_name === modelName ? '' : modelName;
      pushHistory();
      reload();
    };

    const toggleCostRangeFilter = (key) => {
      if (!key) return;
      filters.cost_range = filters.cost_range === key ? '' : key;
      pushHistory();
      reload();
    };

    const reportSummary = ({ columns }) => {
      const t = report.total;
      const byLabel = {
        '使用次数': formatInt(t.rounds),
        '会话数': formatInt(t.usage_count),
        'Tokens': formatTokens(t.total_tokens),
        '缓存命中率': rateText(t.cache_hit_rate),
        '折合费用': '$' + t.cost.toFixed(2) + (t.unpriced_count ? ' *' : ''),
        '平均每次': '$' + avgCostPerUse(t).toFixed(2),
        '每百万 Token': costPerMText(t.cost_per_m_tokens),
        '加权均分': scoreText(t.avg_score)
      };
      return columns.map((c, i) => (i === 0 ? '合计' : byLabel[c.label] ?? ''));
    };

    const fetchMeta = async () => {
      try {
        Object.assign(meta, await getJson(`${API_BASE}/meta`));
      } catch (e) {
        console.error(e);
      }
    };

    let lastLoadedKeyword = '';
    const reload = () => {
      clearTimeout(keywordTimer);
      lastLoadedKeyword = (filters.keyword || '').trim();
      pagination.page = 1;
      fetchTasks();
      fetchStats().catch((e) => { if (e && e.status !== 401) console.error(e); });
    };
    const onFilterChange = () => {
      drilledModelSource.value = null;
      pushHistory();
      reload();
    };
    const onKeywordInput = () => {
      clearTimeout(keywordTimer);
      const cur = (filters.keyword || '').trim();
      if (cur === lastLoadedKeyword) return;
      keywordTimer = setTimeout(() => {
        if ((filters.keyword || '').trim() === lastLoadedKeyword) return;
        drilledModelSource.value = null;
        reload();
      }, 350);
    };
    const refreshAll = () => {
      fetchMeta();
      reload();
    };

    const setRange = (key) => {
      drilledDate.value = '';
      dateRange.value = rangeDates(key);
      pushHistory();
      reload();
    };
    const onDateRangeChange = () => {
      drilledDate.value = '';
      pushHistory();
      reload();
    };

    const setSource = (value) => {
      drilledModelSource.value = null;
      filters.source = value || '';
      if (filters.model_name && !modelOptions.value.includes(filters.model_name)) filters.model_name = '';
      pushHistory();
      reload();
    };

    const toggleFavoritedFilter = () => {
      filters.favorited = !filters.favorited;
      pushHistory();
      reload();
    };

    const toggleRunningFilter = () => {
      filters.status = filters.status === 'running' ? '' : 'running';
      pushHistory();
      reload();
    };

    const resetFilters = () => {
      clearTimeout(keywordTimer);
      drilledModelSource.value = null;
      Object.assign(filters, { keyword: '', source: '', model_name: '', device_name: '', cost_range: '', rating: '', score_source: '', favorited: false, status: '' });
      pushHistory();
      reload();
    };

    const handleSortChange = ({ prop, order }) => {
      filters.sort_by = order ? prop : 'sort_time';
      filters.order = order === 'ascending' ? 'asc' : 'desc';
      pagination.page = 1;
      fetchTasks();
    };

    const firstQuestion = (q) => (q || '').replace(/^1、/, '').split('\n')[0] || '—';

    const {
      aiScoringIds, batchScore, cancelBatchScore, commitManualScore, dismissReviewFlag, draggingScoreIds,
      getScoreDraft, initScoreDraft, loadBatchScorePreview, onBatchDialogClose, onScoreDraftInput,
      openBatchScoreDialog, patchReview, revokeScore, runSingleAiScore, startBatchScore, stopBatchPoll
    } = useScoring({
      API_BASE, chatDrawer, dateRange, fetchStats, fetchTasks, filters, getJson, meta, reload, tasks
    });

    const openTaskById = (taskId) => {
      if (!taskId) return;
      const found = tasks.value.find((t) => t.id === taskId);
      openChatDrawer(found || { id: taskId, task_name: `会话 #${taskId}` });
    };

    const startNoteEdit = () => {
      if (!chatDrawer.task.id) return;
      chatDrawer.noteText = chatDrawer.task.comment || '';
      chatDrawer.editingNote = true;
      nextTick(() => {
        if (noteInputEl.value && typeof noteInputEl.value.focus === 'function') {
          noteInputEl.value.focus();
        }
      });
    };

    const cancelNoteEdit = () => {
      chatDrawer.editingNote = false;
      chatDrawer.noteText = '';
    };

    const saveNote = async () => {
      if (!chatDrawer.task.id || chatDrawer.savingNote) return;
      chatDrawer.savingNote = true;
      try {
        const data = await patchReview(chatDrawer.task, { comment: chatDrawer.noteText });
        chatDrawer.task.comment = data.comment;
        const inList = tasks.value.find((t) => t.id === chatDrawer.task.id);
        if (inList) inList.comment = data.comment;
        chatDrawer.editingNote = false;
        ElementPlus.ElMessage.success(data.comment ? '备注已保存' : '备注已清空');
      } catch (e) {
        ElementPlus.ElMessage.error('备注保存失败');
      } finally {
        chatDrawer.savingNote = false;
      }
    };

    const onNoteKeydown = (event) => {
      if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        if (event.isComposing || event.keyCode === 229) return;
        saveNote();
      } else if (event.key === 'Escape') {
        event.stopPropagation();
        if (event.isComposing || event.keyCode === 229) return;
        event.preventDefault();
        cancelNoteEdit();
      }
    };

    const { visibleMessages, displayMessages, usageText, highlightVisibleCode } = useConversation({ chatDrawer });

    const openChatDrawer = async (row, opts) => {
      const silent = Boolean(opts && typeof opts === 'object' && opts.silent);
      // 非静默切换正在加载中时跳过后台静默刷新，防止打断初始化并锁死 loading 遮罩
      if (silent && chatDrawer.loading) return true;
      const seq = ++drawerSeq;
      if (!silent) {
        resetVoiceState('drawer');
        for (const k of Object.keys(expandedToolGroups)) delete expandedToolGroups[k];
        const prevRun = drawerContinue.activeRunId ? remote.runsById[drawerContinue.activeRunId] : null;
        if (prevRun && prevRun.task_id !== row.id && prevRun.result_task_id !== row.id) {
          drawerContinue.activeRunId = '';
        }
        drawerContinue.pendingDeriveRunId = '';
        drawerContinue.syncRefreshingRunId = '';
        drawerContinue.showRederiveForm = false;
        Object.assign(chatDrawer, {
          visible: true, loading: true, sharing: false, favoriting: false, cancelling: false,
          renaming: false, renameText: '', savingRename: false,
          editingNote: false, noteText: '', savingNote: false,
          task: row, messages: []
        });
      }
      try {
        const prevServerNotify = Boolean(chatDrawer.task && chatDrawer.task.notify_on_complete);
        const data = await getJson(`${API_BASE}/tasks/${row.id}`);
        if (seq !== drawerSeq) return;
        chatDrawer.task = data;
        if (!draggingScoreIds[data.id]) initScoreDraft(data);
        chatDrawer.messages = (data.messages || []).map((m, i) => {
          if (m.role === 'user') return { ...m, _idx: i };
          const parsed = splitAssistant(m.content);
          return { ...m, ...parsed, aggTools: aggregateTools(parsed.tools), _idx: i, html: parsed.text ? renderMarkdown(parsed.text) : '' };
        });
        const syncedRun = drawerContinue.syncRefreshingRunId ? remote.runsById[drawerContinue.syncRefreshingRunId] : null;
        if (syncedRun && (syncedRun.task_id === data.id || syncedRun.result_task_id === data.id || drawerContinue.activeRunId === syncedRun.id)) {
          drawerContinue.syncRefreshingRunId = '';
        }
        syncClockTimer();
        highlightVisibleCode();
        if (!silent) {
          drawerContinue.device_name = data.device_name || (remote.devices[0] ? remote.devices[0].device_name : '');
          drawerContinue.workspace_path = data.workspace_path || '';
          drawerContinue.prompt = '';
          drawerContinue.goalMode = false;
          drawerContinue.notifyOnComplete = Boolean(data.notify_on_complete);
          drawerContinue.permission_mode = 'auto';
          drawerContinue.pendingDeriveRunId = '';
          drawerContinue.showRederiveForm = false;
          applyInheritedRemoteModel(drawerContinue, data);
          loadTaskRemoteRuns(data.id, seq);
        } else if (!drawerContinue.submitting && !isDrawerRemoteBusy.value && Boolean(data.notify_on_complete) !== prevServerNotify) {
          drawerContinue.notifyOnComplete = Boolean(data.notify_on_complete);
        }
        return true;
      } catch (e) {
        if (seq !== drawerSeq || e.status === 401) return false;
        console.error(e);
        if (!silent) ElementPlus.ElMessage.error('加载对话失败');
        return false;
      } finally {
        if (seq === drawerSeq) chatDrawer.loading = false;
      }
    };

    const cancelRunningTask = async () => {
      if (!chatDrawer.task.id || chatDrawer.cancelling) return;
      chatDrawer.cancelling = true;
      try {
        const res = await getJson(`${API_BASE}/tasks/cancel-placeholder`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            source: chatDrawer.task.source,
            session_id: chatDrawer.task.session_id,
            event_time: new Date().toISOString()
          })
        });
        if (res.deleted) {
          chatDrawer.visible = false;
          ElementPlus.ElMessage.success('已删除空占位任务');
        } else {
          chatDrawer.task.status = 'completed';
          chatDrawer.task.running_since = null;
          ElementPlus.ElMessage.success('已标记为结束');
        }
        reload();
      } catch (e) {
        if (e && e.status !== 401) ElementPlus.ElMessage.error('操作失败');
      } finally {
        chatDrawer.cancelling = false;
      }
    };

    const startRename = () => {
      if (!chatDrawer.task.id) return;
      chatDrawer.renameText = chatDrawer.task.task_name || '';
      chatDrawer.renaming = true;
      nextTick(() => {
        if (renameInputEl.value) {
          renameInputEl.value.focus();
          renameInputEl.value.select();
        }
      });
    };

    const cancelRename = () => {
      chatDrawer.renaming = false;
      chatDrawer.renameText = '';
    };

    const saveRename = async () => {
      if (!chatDrawer.task.id || chatDrawer.savingRename) return;
      const nextName = (chatDrawer.renameText || '').trim();
      if (!nextName) {
        ElementPlus.ElMessage.warning('名称不能为空');
        return;
      }
      if (nextName === chatDrawer.task.task_name) {
        chatDrawer.renaming = false;
        return;
      }
      chatDrawer.savingRename = true;
      try {
        const data = await patchReview(chatDrawer.task, { task_name: nextName });
        chatDrawer.task.task_name = data.task_name;
        const inList = tasks.value.find((t) => t.id === chatDrawer.task.id);
        if (inList) inList.task_name = data.task_name;
        chatDrawer.renaming = false;
        ElementPlus.ElMessage.success('已重命名会话');
      } catch (e) {
        ElementPlus.ElMessage.error(e.message || '重命名失败');
      } finally {
        chatDrawer.savingRename = false;
      }
    };

    const onRenameKeydown = (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        if (event.isComposing || event.keyCode === 229) return;
        saveRename();
      } else if (event.key === 'Escape') {
        event.stopPropagation();
        if (event.isComposing || event.keyCode === 229) return;
        event.preventDefault();
        cancelRename();
      }
    };

    const toggleFavorite = async (target) => {
      if (!target || !target.id || chatDrawer.favoriting) return;
      chatDrawer.favoriting = true;
      const next = !target.is_favorited;
      try {
        const data = await patchReview(target, { is_favorited: next });
        target.is_favorited = data.is_favorited;
        const inList = tasks.value.find((t) => t.id === target.id);
        if (inList) inList.is_favorited = data.is_favorited;
        ElementPlus.ElMessage.success(data.is_favorited ? '已收藏会话' : '已取消收藏');
        if (filters.favorited && !data.is_favorited) reload();
      } catch (e) {
        ElementPlus.ElMessage.error('收藏操作失败');
      } finally {
        chatDrawer.favoriting = false;
      }
    };

    const toggleNotifyOnComplete = async (target) => {
      if (!target || !target.id || notifyingIds[target.id]) return;
      notifyingIds[target.id] = true;
      const next = !target.notify_on_complete;
      try {
        const data = await patchReview(target, { notify_on_complete: next });
        const val = Boolean(data.notify_on_complete);
        target.notify_on_complete = val;
        if (chatDrawer.task && chatDrawer.task.id === target.id) {
          chatDrawer.task.notify_on_complete = val;
          drawerContinue.notifyOnComplete = val;
        }
        const inList = tasks.value.find((t) => t.id === target.id);
        if (inList) inList.notify_on_complete = val;
        ElementPlus.ElMessage.success(val ? '已开启：该会话完成后将推送 Bark 通知' : '已关闭完成通知');
      } catch (e) {
        if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '设置完成通知失败');
      } finally {
        delete notifyingIds[target.id];
      }
    };

    const formatShareExpiry = (iso) => (iso ? String(iso).slice(5, 16).replace('T', ' ') : '');

    const copyText = async (text) => {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return;
      }
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      if (!ok) throw new Error('copy failed');
    };

    const shareTask = async () => {
      if (!chatDrawer.task.id || chatDrawer.sharing) return;
      chatDrawer.sharing = true;
      try {
        const data = await getJson(`${API_BASE}/tasks/${chatDrawer.task.id}/share`, { method: 'POST' });
        chatDrawer.task.share_token = data.share_token;
        chatDrawer.task.share_expires_at = data.share_expires_at;
        const url = `${window.location.origin}${data.share_path}`;
        try {
          await copyText(url);
          ElementPlus.ElMessage.success('分享链接已复制（默认 24 小时内免登录可看）');
        } catch (copyErr) {
          ElementPlus.ElMessageBox.alert(url, '请复制分享链接（24 小时内免登录可看）', { confirmButtonText: '知道了' });
        }
      } catch (e) {
        console.error(e);
        ElementPlus.ElMessage.error('生成分享链接失败');
      } finally {
        chatDrawer.sharing = false;
      }
    };

    const revokeShare = async () => {
      if (!chatDrawer.task.id || chatDrawer.sharing) return;
      chatDrawer.sharing = true;
      try {
        await getJson(`${API_BASE}/tasks/${chatDrawer.task.id}/share`, { method: 'DELETE' });
        chatDrawer.task.share_token = null;
        chatDrawer.task.share_expires_at = null;
        ElementPlus.ElMessage.success('已取消分享');
      } catch (e) {
        console.error(e);
        ElementPlus.ElMessage.error('取消分享失败');
      } finally {
        chatDrawer.sharing = false;
      }
    };

    const {
      calendarChartEl, costDistChartEl, downplayPie, highlightPie, renderCharts, resizeCharts,
      setTrendMetric, sourceShareChartEl, trendChartEl
    } = useCharts({
      analyticsExpanded, auth, calendar, costDistItems, costDistTotal, filters, isCompact, setSource,
      sourceShareItems, sourceShareTotal, toggleCostRangeFilter, trend, trendMetric
    });

    const exportReport = () => {
      if (!report.rows.length) return;
      const q = (s) => `"${String(s ?? '').replace(/"/g, '""')}"`;
      const head = [groupLabel.value, ...(report.group_by === 'model' ? ['工具'] : []), '使用次数', '会话数', 'Tokens', '缓存命中率', '折合费用', '平均每次', '每百万 Token', '加权均分', '价格待核会话数'];
      const line = (key, extra, r) => [
        key, ...extra, r.rounds, r.usage_count, r.total_tokens,
        r.cache_hit_rate !== null && r.cache_hit_rate !== undefined ? `${Number(r.cache_hit_rate).toFixed(1)}%` : '',
        r.cost, Number(avgCostPerUse(r).toFixed(4)),
        r.cost_per_m_tokens !== null && r.cost_per_m_tokens !== undefined ? Number(r.cost_per_m_tokens).toFixed(4) : '',
        r.avg_score !== null && r.avg_score !== undefined ? Number(r.avg_score).toFixed(2) : '', r.unpriced_count || 0
      ];
      const rows = [head];
      report.rows.forEach((r) => rows.push(line(report.group_by === 'source' ? sourceLabel(r.key) : r.key, report.group_by === 'model' ? [sourceLabel(r.source)] : [], r)));
      rows.push(line('合计', report.group_by === 'model' ? [''] : [], report.total));
      const blob = new Blob(['\uFEFF' + rows.map((r) => r.map(q).join(',')).join('\n')], { type: 'text/csv;charset=utf-8;' });
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = `AI任务汇总_${groupLabel.value}_${rangeLabel.value}.csv`;
      link.click();
      URL.revokeObjectURL(link.href);
    };

    const exportCSV = () => {
      if (!tasks.value.length) return;
      const q = (s) => `"${String(s ?? '').replace(/"/g, '""')}"`;
      const rows = [['任务', '工具', '模型', '设备', '日期', '开始', '结束', '轮次', 'Tokens', '缓存命中率', '费用', '每百万 Token', '评分', '评分来源', '权重', '评价', '备注', '价格状态']];
      tasks.value.forEach((t) => {
        const cpm = costPerMOfTask(t);
        rows.push([
          t.task_name, sourceLabel(t.source), t.model_name, t.device_name, t.task_date, t.start_time,
          t.status === 'running' ? '进行中' : t.end_time,
          t.rounds, t.total_tokens, cacheHitRateText(t), t.cost, cpm !== null ? cpm.toFixed(4) : '',
          t.score ?? '', t.score_source === 'manual' ? '人工' : t.score_source === 'auto' ? 'AI' : '',
          t.score_weight ?? '', t.rating, t.comment, priceLabel(t)
        ]);
      });
      const blob = new Blob(['\uFEFF' + rows.map((r) => r.map(q).join(',')).join('\n')], { type: 'text/csv;charset=utf-8;' });
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = `AI任务_${cstDate()}.csv`;
      link.click();
      URL.revokeObjectURL(link.href);
    };

    const remotePanel = useRemote({
      API_BASE, auth, chatDrawer, fetchTasks, getJson, meta, openChatDrawer, tasks,
      getAuthToken: () => authToken, getDrawerSeq: () => drawerSeq
    });
    const {
      remote, drawerContinue, connectRemoteWs, disconnectRemoteWs, fetchRemoteDevices,
      isDrawerRemoteBusy, loadTaskRemoteRuns, resetAllVoiceStates, resetVoiceState
    } = remotePanel;

    let resizeTimer = null;
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible' && auth.user) {
        fetchTasks({ silent: true }).finally(schedulePoll);
        if (!remote.connected) connectRemoteWs();
        else fetchRemoteDevices();
      } else {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
    };
    watch(() => chatDrawer.visible, () => { syncClockTimer(); });
    const onPopState = (e) => {
      if (e.state) {
        Object.assign(filters, {
          keyword: e.state.keyword || '',
          source: e.state.source || '',
          model_name: e.state.model_name || '',
          device_name: e.state.device_name || '',
          cost_range: e.state.cost_range || '',
          rating: e.state.rating || '',
          score_source: e.state.score_source || '',
          favorited: Boolean(e.state.favorited),
          status: e.state.status || ''
        });
        dateRange.value = e.state.dateRange || [];
        drilledDate.value = e.state.drilledDate || '';
        previousDateRange = e.state.previousDateRange || [];
        drilledModelSource.value = e.state.drilledModelSource ?? null;
        reload();
      }
    };
    const onResize = () => {
      viewportWidth.value = window.innerWidth;
      if (!reportUserToggled) reportExpanded.value = !isCompactViewport();
      if (!analyticsUserToggled) analyticsExpanded.value = !isCompactViewport();
      if (!auth.user) return;
      resizeCharts();
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(renderCharts, 150);
    };
    onMounted(() => {
      initAuth();
      document.addEventListener('visibilitychange', onVisibilityChange);
      try { history.replaceState(getFilterState(), ''); } catch (e) {}
      window.addEventListener('popstate', onPopState);
      window.addEventListener('resize', onResize);
    });
    onUnmounted(() => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('popstate', onPopState);
      window.removeEventListener('resize', onResize);
      clearTimeout(resizeTimer);
      clearTimeout(keywordTimer);
      keywordTimer = null;
      resetAllVoiceStates();
      stopLiveTimers();
      disconnectRemoteWs();
      stopBatchPoll();
    });

    return {
      auth, setAuthMode, submitAuth, logout,
      ...remotePanel, renderMarkdown,
      loading, tasks, meta, stats, ranges, activeRange, rangeLabel, dateRange, sourceOptions, costRangeOptions, ratingOptions,
      filters, pagination, runningCount, chatDrawer, expandedToolGroups, toggleToolGroup, renameInputEl, noteInputEl, reportTableRef, isMobile, isCompact, drawerSize,
      reportExpanded, toggleReportExpanded, reportBriefText, analyticsExpanded, toggleAnalyticsExpanded, analyticsBriefText, avgCostPerUse,
      modelOptions, visibleMessages, displayMessages,
      kpiTokenSegments, kpiTokenBarTitle, tokenBreakdown, drawerTokenSegments,
      trendMetric, setTrendMetric, trendSummaryText, calendarStats, SEQ_BLUE,
      modelRankMetric, modelScoreScope, showAllModels, rankedModels, visibleRankedModels, scoredModels, scoreFillClass,
      sourceShareItems, sourceShareTotal, costDistItems, costDistTotal,
      report, reportLoading, groups, groupLabel, SOURCE_COLOR, activeFilterTag, clearActiveFilter, reportRowClass, taskRowClass, runningElapsed, isRowDateSelected, isModelRowSelected,
      trendChartEl, calendarChartEl, sourceShareChartEl, costDistChartEl, highlightPie, downplayPie, costClass, priceLabel,
      formatInt, formatTokens, promptTokensOf, cacheHitRate, rateText, cacheHitRateText, costPerMOfTask, costPerMText,
      modelColor, sourceLabel, scoreText, formatTaskScore, scoreTierLabel, scoreBadgeClass, sliderStyle, signalChipClass, scoreSummaryTooltip, taskScoreTitle,
      byScore, byCacheHitRate, byCostPerM, byAvgCostPerUse, reportSummary,
      firstQuestion, usageText, setGroup, drillDown, toggleModelFilter, toggleCostRangeFilter, exportReport,
      fetchTasks, onFilterChange, onKeywordInput, refreshAll, setRange, onDateRangeChange, setSource, toggleFavoritedFilter, toggleRunningFilter, resetFilters, handleSortChange,
      aiScoringIds, draggingScoreIds, batchScore, initScoreDraft, getScoreDraft, onScoreDraftInput, commitManualScore, revokeScore, dismissReviewFlag, runSingleAiScore,
      openBatchScoreDialog, loadBatchScorePreview, startBatchScore, cancelBatchScore, onBatchDialogClose, openTaskById,
      openChatDrawer, cancelRunningTask, startRename, cancelRename, saveRename, onRenameKeydown, startNoteEdit, cancelNoteEdit, saveNote, onNoteKeydown, toggleFavorite, notifyingIds, toggleNotifyOnComplete, formatShareExpiry, shareTask, revokeShare, exportCSV
    };
  }
}).use(ElementPlus).mount('#app');
