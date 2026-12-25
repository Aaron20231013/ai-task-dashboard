const EFFORT_LABELS = {
  none: 'None',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'XHigh',
  max: 'Max',
  ultra: 'Ultra',
  persistent: 'Persistent',
};
const DEFAULT_EFFORTS_BY_SOURCE = {
  antigravity: ['none', 'low', 'medium', 'high', 'xhigh', 'max'],
  codex: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'],
  grok: ['low', 'medium', 'high'],
  claude: [],
};
const REMOTE_MODEL_DEFAULTS = {
  antigravity: { model: 'gemini-4-neon', effort: 'high' },
  codex: { model: 'gpt-6.3-astra', effort: 'xhigh' },
  claude: { model: '', effort: '' },
  grok: { model: '', effort: '' },
};
const REMOTE_MODEL_PRESETS = {
  antigravity: [
    { value: 'gemini-4-neon', label: 'Gemini 4 Neon', efforts: ['low', 'medium', 'high', 'xhigh'], defaultEffort: 'high' },
    { value: 'gemini-4-carbon', label: 'Gemini 4 Carbon', efforts: ['low', 'medium', 'high'], defaultEffort: 'high' },
    { value: 'gemini-helium', label: 'Gemini Helium', efforts: ['low', 'medium', 'high', 'xhigh'], defaultEffort: 'high' },
    { value: 'gemini-4-hydrogen', label: 'Gemini 4 Hydrogen', efforts: ['low', 'medium', 'high', 'xhigh'], defaultEffort: 'high' },
    { value: 'gemini-pro-orchestrator-neon', label: 'Orchestrator (Neon)', efforts: [], defaultEffort: '' },
    { value: 'gemini-pro-orchestrator', label: 'Orchestrator (Carbon)', efforts: [], defaultEffort: '' },
    { value: 'claude-opus-5-5', label: 'Claude Opus 5.5', efforts: ['low', 'medium', 'high'], defaultEffort: 'high' },
    { value: 'claude-sonnet-5-5', label: 'Claude Sonnet 5.5', efforts: ['low', 'medium', 'high'], defaultEffort: 'high' },
  ],
  codex: [
    { value: 'gpt-6.3-astra', label: 'GPT-6.3-Astra', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'], defaultEffort: 'xhigh' },
    { value: 'gpt-6.2-astra', label: 'GPT-6.2-Astra', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], defaultEffort: 'xhigh' },
    { value: 'gpt-6.2-sol', label: 'GPT-6.2-Sol', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], defaultEffort: 'xhigh' },
    { value: 'gpt-6.1-terra', label: 'GPT-6.1-Terra', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], defaultEffort: 'high' },
    { value: 'gpt-6.1-sol', label: 'GPT-6.1-Sol', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], defaultEffort: 'high' },
    { value: 'gpt-6-astra', label: 'GPT-6-Astra', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], defaultEffort: 'high' },
    { value: 'gpt-6-sol', label: 'GPT-6-Sol', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'], defaultEffort: 'high' },
    { value: 'gpt-6-luna', label: 'GPT-6-Luna', efforts: ['low', 'medium', 'high', 'xhigh', 'max'], defaultEffort: 'high' },
    { value: 'gpt-5.6-luna', label: 'GPT-5.6-Luna', efforts: ['low', 'medium', 'high', 'xhigh', 'max'], defaultEffort: 'high' },
  ],
  claude: [],
  grok: [],
};
const sourceSupportsEffort = (source) => {
  const src = String(source || '').toLowerCase();
  return (DEFAULT_EFFORTS_BY_SOURCE[src] || []).length > 0;
};
const ANTIGRAVITY_ALLOWED_EFFORTS = new Set(['none', 'low', 'medium', 'high', 'xhigh', 'max']);
const normalizeEffortAlias = (raw) => {
  const v = String(raw || '').trim().toLowerCase();
  if (v === 'extra_high' || v === 'extra-high' || v === 'extra high') return 'xhigh';
  return v;
};
const normalizeModelMatchKey = (raw) =>
  String(raw || '').trim().toLowerCase().replace(/[\s_-]+/g, '-');
const buildRemoteEffortOptions = (source, model, currentEffort) => {
  const src = String(source || '').toLowerCase();
  const presets = REMOTE_MODEL_PRESETS[src] || [];
  const hit = presets.find((p) => p.value === String(model || '').trim());
  // 命中固定无档位预设（如 Orchestrator）直接禁用推理强度下拉，避免塞入非法 --effort
  if (hit && hit.efforts.length === 0) return [];
  const list = [...(hit ? hit.efforts : (DEFAULT_EFFORTS_BY_SOURCE[src] || []))];
  const cur = normalizeEffortAlias(currentEffort);
  const curAllowed = !hit && (src !== 'antigravity' || ANTIGRAVITY_ALLOWED_EFFORTS.has(cur));
  if (cur && sourceSupportsEffort(src) && curAllowed && !list.includes(cur)) {
    list.push(cur);
  }
  return list.map((v) => ({ value: v, label: EFFORT_LABELS[v] || v }));
};
const ANTIGRAVITY_MODEL_ALIASES = {
  'gemini-4-helium': 'gemini-helium',
  'orchestrator-(neon)': 'gemini-pro-orchestrator-neon',
  'orchestrator-neon': 'gemini-pro-orchestrator-neon',
  'orchestrator-(carbon)': 'gemini-pro-orchestrator',
  'orchestrator-carbon': 'gemini-pro-orchestrator',
  'claude-opus-5.5': 'claude-opus-5-5',
  'claude-sonnet-5.5': 'claude-sonnet-5-5',
  'claude-haiku-5.5': 'claude-haiku-5-5',
};
const normalizeInheritedModel = (source, rawModel) => {
  const src = String(source || '').toLowerCase();
  const m = String(rawModel || '').trim().replace(/^models\//i, '');
  if (!m) return '';
  if (src === 'antigravity') {
    const alias = ANTIGRAVITY_MODEL_ALIASES[m.toLowerCase()];
    if (alias) return alias;
  }
  return m;
};
const applyInheritedRemoteModel = (target, task) => {
  const src = String((task && task.source) || '').toLowerCase();
  const presets = REMOTE_MODEL_PRESETS[src] || [];
  const def = REMOTE_MODEL_DEFAULTS[src] || { model: '', effort: '' };
  let model = normalizeInheritedModel(src, task && task.last_model);
  if (!model && task && task.model_name) {
    const normName = normalizeModelMatchKey(task.model_name);
    if (src === 'antigravity' && normName === 'gemini-4-helium') {
      model = 'gemini-helium';
    } else {
      const labelHit = presets.find(
        (p) => normalizeModelMatchKey(p.label) === normName || normalizeModelMatchKey(p.value) === normName
      );
      if (labelHit) model = labelHit.value;
    }
  }
  target.model = model || def.model;
  const hit = presets.find((p) => p.value === String(target.model || '').trim());
  if (hit && hit.efforts.length === 0) {
    target.effort = '';
    return;
  }
  const rawEffort = normalizeEffortAlias(task && task.reasoning_effort);
  const allowed = hit ? hit.efforts : (DEFAULT_EFFORTS_BY_SOURCE[src] || []);
  const effortValid = Boolean(
    rawEffort
    && sourceSupportsEffort(src)
    && (hit ? allowed.includes(rawEffort) : (src !== 'antigravity' || ANTIGRAVITY_ALLOWED_EFFORTS.has(rawEffort)))
  );
  if (effortValid) {
    target.effort = rawEffort;
  } else {
    target.effort = hit ? (hit.defaultEffort || '') : (sourceSupportsEffort(src) ? def.effort : '');
  }
};
const syncEffortForModel = (target, source) => {
  const src = String(source || '').toLowerCase();
  const presets = REMOTE_MODEL_PRESETS[src] || [];
  const hit = presets.find((p) => p.value === String(target.model || '').trim());
  const allowed = hit ? hit.efforts : (DEFAULT_EFFORTS_BY_SOURCE[src] || []);
  if (!allowed.length) {
    target.effort = '';
    return;
  }
  const cur = String(target.effort || '').trim();
  if (!cur || !allowed.includes(cur)) {
    target.effort = hit ? (hit.defaultEffort || allowed[0]) : ((REMOTE_MODEL_DEFAULTS[src] || {}).effort || '');
  }
};
const applyRemoteModelDefaults = (target, source) => {
  const src = String(source || '').toLowerCase();
  const def = REMOTE_MODEL_DEFAULTS[src] || { model: '', effort: '' };
  target.model = def.model;
  target.effort = def.effort;
};
const buildRemoteModelOptions = (source, extraModel) => {
  const src = String(source || '').toLowerCase();
  const base = REMOTE_MODEL_PRESETS[src] || [];
  // 无内置预设列表的工具（如 claude / grok）固定返回空数组，避免输入首字符时 el-input 与 el-select 闪切失焦
  if (!base.length) return [];
  const seen = new Set(base.map((o) => o.value));
  const opts = [...base];
  const extra = String(extraModel || '').trim();
  if (extra && !seen.has(extra)) {
    opts.push({ value: extra, label: extra });
  }
  return opts;
};

export {
  applyInheritedRemoteModel, applyRemoteModelDefaults, buildRemoteEffortOptions,
  buildRemoteModelOptions, sourceSupportsEffort, syncEffortForModel
};
