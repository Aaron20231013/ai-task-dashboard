// 模型色板：融入暖纸灰底色的协调降饱和色阶，颜色跟随模型本身
const PALETTE = [
  '#2463b8', '#c95d35', '#1e8a64', '#bd8317',
  '#6b55b8', '#ba4b7c', '#187d7a', '#b84242',
  '#4662c4', '#9c5618', '#338042', '#8246a1'
];
const MODEL_SLOT = {
  'Gemini 3.8 Flash': 0, 'Claude Opus 5.5': 1, 'Claude Sonnet 5.5': 2, 'Claude Haiku 5.5': 3,
  'Gemini 4 Carbon': 3, 'Grok 4.7': 4, 'Gemini 4 Argon': 4,
  'GPT-6.1 Sol': 5, 'GPT-6.2 Sol': 5, 'GPT-6 Astra': 6, 'GPT-6.2 Astra': 6,
  'Claude Fable 5.2': 7, 'Gemini 4 Hydrogen': 8, 'Gemini 4 Helium': 9, 'Gemini 4 Neon': 10
};
const modelColor = (name) => {
  if (!name) return '#b5b2a8';
  if (name in MODEL_SLOT) return PALETTE[MODEL_SLOT[name]];
  let h = 2166136261;
  for (const ch of name) h = Math.imul(h ^ ch.charCodeAt(0), 16777619) >>> 0;
  return PALETTE[h % PALETTE.length];
};

// 工具颜色固定，与模型颜色各自独立
const SOURCE_COLOR = { antigravity: PALETTE[0], claude: PALETTE[1], codex: PALETTE[2], grok: PALETTE[3] };
const SOURCE_LABEL = { antigravity: 'Antigravity', claude: 'Claude Code', codex: 'Codex', grok: 'Grok Build' };
const sourceLabel = (s) => SOURCE_LABEL[s] || s || '—';

// 费用底色阈值（美元），与单次费用分布一致
const costClass = (v) => (v > 10 ? 'cost-high' : v > 3 ? 'cost-warn' : v > 1 ? 'cost-low' : '');
const COST_BUCKET_META = [
  { key: 'lte_1', label: '≤ $1', color: '#b8b5ad' },
  { key: '1_3', label: '$1 – 3', color: '#2b8a57' },
  { key: '3_10', label: '$3 – 10', color: '#c48a1d' },
  { key: 'gt_10', label: '> $10', color: '#c24141' }
];

// 北京时间的日期字符串
const cstDate = (offsetDays = 0) =>
  new Date(Date.now() + 8 * 3600e3 + offsetDays * 86400e3).toISOString().slice(0, 10);

const formatInt = (num) => Number(num || 0).toLocaleString();

const formatTokens = (num) => {
  if (!num) return '0';
  if (num >= 1e9) return (num / 1e9).toFixed(num >= 1e10 ? 1 : 2) + 'B';
  if (num >= 1e6) return (num / 1e6).toFixed(num >= 1e8 ? 0 : 1) + 'M';
  if (num >= 1e3) return (num / 1e3).toFixed(num >= 1e5 ? 0 : 1) + 'k';
  return String(num);
};

const promptTokensOf = (row) => {
  if (!row) return 0;
  return (row.input_tokens || 0) + (row.cache_read_tokens || 0) + (row.cache_write_tokens || 0);
};

const cacheHitRate = (row) => {
  if (!row) return null;
  const cr = row.cache_read_tokens || 0;
  const prompt = promptTokensOf(row);
  return prompt ? (cr / prompt) * 100 : null;
};

const rateText = (rate) => (rate === null || rate === undefined ? '—' : `${Number(rate).toFixed(1)}%`);
const cacheHitRateText = (row) => rateText(cacheHitRate(row));

const costPerMOfTask = (row) => {
  if (!row || !row.total_tokens) return null;
  return ((row.cost || 0) * 1e6) / row.total_tokens;
};

const costPerMText = (v) => (v === null || v === undefined ? '—' : `$${Number(v).toFixed(2)}`);

const escapeHtml = (text) => String(text ?? '').replace(/[&<>"']/g, (c) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
}[c]));

const avgCostPerUse = (obj) => {
  if (!obj) return 0;
  const denom = obj.rounds || obj.usage_count || 0;
  return denom ? (obj.cost || 0) / denom : 0;
};

const scoreText = (v) => (v === null || v === undefined ? '—' : Number(v).toFixed(2));
const formatTaskScore = (v) => {
  if (v === null || v === undefined) return '—';
  const num = Number(v);
  return Number.isInteger(num) ? String(num) : num.toFixed(1);
};
const scoreTierLabel = (v) => {
  if (v === null || v === undefined) return '未评';
  const num = Number(v);
  return num >= 7.5 ? '好' : num >= 4.5 ? '中' : '差';
};
const scoreBadgeClass = (v) => {
  if (v === null || v === undefined) return 'is-unrated';
  const num = Number(v);
  return num >= 7.5 ? 'is-good' : num >= 4.5 ? 'is-mid' : 'is-bad';
};
const sliderStyle = (v) => {
  const num = Math.min(10, Math.max(1, Math.round(Number(v || 7))));
  const fill = num >= 8 ? 'var(--good)' : num >= 5 ? 'var(--warn)' : 'var(--bad)';
  return {
    '--attr-min': '1',
    '--attr-max': '10',
    '--control-value': String(num),
    '--slider-fill-color': fill
  };
};
const signalChipClass = (sig) => {
  if (sig.includes('返工') || sig.includes('未完全')) return 'is-bad';
  if (sig.includes('单轮') || sig.includes('修复') || sig.includes('极轻') || sig.includes('截断') || sig.includes('暂停') || sig.includes('部分')) return 'is-warn';
  return '';
};
const scoreSummaryTooltip = (agg) => {
  const weightRule = '规模权重：极轻 0.25× / 轻量 0.5× / 常规 1× / 中大 2× / 重型 3× / 超大 4×';
  if (!agg || !agg.rated_count) return `暂无已评分会话（${weightRule}）`;
  const simple = agg.simple_avg_score !== null && agg.simple_avg_score !== undefined ? Number(agg.simple_avg_score).toFixed(2) : '—';
  return `加权均分 ${scoreText(agg.avg_score)}（简单均分 ${simple}）· 已评 ${agg.rated_count}/${agg.usage_count}（人工 ${agg.manual_rated_count || 0} / AI ${agg.auto_rated_count || 0}；好 ${agg.good_count} 中 ${agg.medium_count} 差 ${agg.poor_count}）· ${weightRule}`;
};
const taskScoreTitle = (row) => {
  if (!row) return '';
  const parts = [`权重 ${row.score_weight || 1}×`];
  if (row.score !== null && row.score !== undefined) {
    parts.push(`${row.score_source === 'manual' ? '人工锁定' : 'AI 评分'} ${formatTaskScore(row.score)}/10`);
    if (row.penalty_score > 0) parts.push(`含跨会话返工扣分 -${Number(row.penalty_score).toFixed(1)}`);
    if (row.needs_review) parts.push('疑似被后续会话修复，请复核');
  } else if (row.score_source === 'skipped') {
    parts.push(`已跳过 AI 打分（${(row.score_meta && row.score_meta.skip_reason) || '敏感或隐私内容'}）`);
  } else {
    parts.push('点击拖动 1–10 分评分或发起 AI 打分');
  }
  return parts.join(' · ');
};
const byNullableNum = (field) => (a, b) => (a[field] ?? -1) - (b[field] ?? -1);
const byScore = byNullableNum('avg_score');
const byCacheHitRate = byNullableNum('cache_hit_rate');
const byCostPerM = byNullableNum('cost_per_m_tokens');
const byAvgCostPerUse = (a, b) => avgCostPerUse(a) - avgCostPerUse(b);

export {
  COST_BUCKET_META, SOURCE_COLOR, SOURCE_LABEL, avgCostPerUse, byAvgCostPerUse, byCacheHitRate,
  byCostPerM, byScore, cacheHitRate, cacheHitRateText, costClass, costPerMOfTask, costPerMText,
  cstDate, escapeHtml, formatInt, formatTaskScore, formatTokens, modelColor, promptTokensOf, rateText,
  scoreBadgeClass, scoreSummaryTooltip, scoreText, scoreTierLabel, signalChipClass, sliderStyle,
  sourceLabel, taskScoreTitle
};
