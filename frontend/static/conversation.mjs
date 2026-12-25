import { escapeHtml, formatTokens } from './format.mjs';

// DOMPurify 钩子：对话里的外链统一在新标签页安全打开
if (typeof DOMPurify !== 'undefined') {
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName === 'A') {
      const href = node.getAttribute('href');
      if (href && !href.startsWith('#')) {
        node.setAttribute('target', '_blank');
        node.setAttribute('rel', 'noopener noreferrer');
      }
    }
  });
}

const TOOL_RE = /\[工具调用: ([^\]]+)\]/g;
const PLACEHOLDERS = new Set(['模型已回复', '系统已输出', '思考完成 (模型已输出)']);

// 把一条模型回复拆成正文和工具调用名
const splitAssistant = (content) => {
  let text = content || '';
  let tools = [...text.matchAll(TOOL_RE)].map((m) => m[1]);
  text = text.replace(TOOL_RE, '');
  const agy = text.match(/^执行工具调用: (.*)$/);
  if (agy) {
    tools = agy[1].split(',').map((s) => s.trim()).filter(Boolean);
    text = '';
  }
  text = text.trim();
  if (PLACEHOLDERS.has(text)) text = '';
  return { tools, text };
};

const simplifyToolName = (name) => String(name || '').replace(/^mcp_[^_]+_/, '');

const aggregateTools = (tools) => {
  const map = new Map();
  for (const raw of (tools || [])) {
    if (!raw) continue;
    const cur = map.get(raw);
    if (cur) cur.count += 1;
    else map.set(raw, { raw, short: simplifyToolName(raw), count: 1 });
  }
  return [...map.values()];
};

const renderMarkdown = (text) => {
  try {
    const clean = DOMPurify.sanitize(marked.parse(text));
    const box = document.createElement('div');
    box.innerHTML = clean;
    box.querySelectorAll('table').forEach((tbl) => {
      if (tbl.parentElement && tbl.parentElement.classList.contains('md-table-wrap')) return;
      const wrap = document.createElement('div');
      wrap.className = 'md-table-wrap';
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });
    return box.innerHTML;
  } catch (e) {
    return escapeHtml(text);
  }
};

export { splitAssistant, aggregateTools, renderMarkdown };

export function useConversation({ chatDrawer }) {
  const { computed, nextTick, watch } = Vue;

  const visibleMessages = computed(() =>
    chatDrawer.messages.filter((m) => !(chatDrawer.hideTools && m.role !== 'user' && !m.text))
  );

  const displayMessages = computed(() => {
    const out = [];
    let buf = [];
    const flush = () => {
      if (!buf.length) return;
      const steps = buf;
      buf = [];
      const allTools = steps.flatMap((s) => s.tools || []);
      const aggTools = aggregateTools(allTools);
      const totalCost = steps.reduce((s, x) => s + (Number(x.cost) || 0), 0);
      const t0 = steps[0].created_at || '';
      const t1 = steps[steps.length - 1].created_at || '';
      const timeText = t0 && t1 && t0 !== t1 ? `${t0}–${t1}` : t0;
      const prefix = steps.length > 1 ? `${steps.length} 步工具` : (allTools.length ? `工具×${allTools.length}` : '模型输出');
      const namesStr = aggTools.map((t) => (t.count > 1 ? `${t.short} ×${t.count}` : t.short)).join(', ');
      out.push({
        kind: 'tool_group',
        key: `tg-${steps[0]._idx}-${steps[steps.length - 1]._idx}`,
        steps,
        stepCount: steps.length,
        aggTools,
        timeText,
        summaryText: namesStr ? `${prefix} · ${namesStr}` : prefix,
        cost_str: `$${totalCost.toFixed(2)}`,
        usage: {
          input_tokens: steps.reduce((s, x) => s + (x.input_tokens || 0), 0),
          output_tokens: steps.reduce((s, x) => s + (x.output_tokens || 0), 0),
          cache_read_tokens: steps.reduce((s, x) => s + (x.cache_read_tokens || 0), 0),
          cache_write_tokens: steps.reduce((s, x) => s + (x.cache_write_tokens || 0), 0)
        }
      });
    };
    for (const msg of visibleMessages.value) {
      if (msg.role !== 'user' && !msg.text) {
        buf.push(msg);
      } else {
        flush();
        out.push({ kind: msg.role === 'user' ? 'user' : 'ai', key: `m-${msg._idx}`, msg });
      }
    }
    flush();
    return out;
  });

  const usageText = (m) => {
    const parts = [`入 ${formatTokens(m.input_tokens)}`, `出 ${formatTokens(m.output_tokens)}`];
    if (m.cache_read_tokens) parts.push(`读 ${formatTokens(m.cache_read_tokens)}`);
    if (m.cache_write_tokens) parts.push(`写 ${formatTokens(m.cache_write_tokens)}`);
    return parts.join(' ');
  };

  const highlightVisibleCode = () => {
    if (!window.hljs) return;
    nextTick(() => {
      document.querySelectorAll('.md pre code:not([data-highlighted])').forEach((b) => window.hljs.highlightElement(b));
    });
  };

  watch(visibleMessages, () => {
    if (chatDrawer.visible && chatDrawer.messages.length) highlightVisibleCode();
  });

  return { visibleMessages, displayMessages, usageText, highlightVisibleCode };
}
