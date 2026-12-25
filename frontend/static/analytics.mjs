import {
  COST_BUCKET_META, SOURCE_COLOR, SOURCE_LABEL, formatInt, formatTokens, promptTokensOf
} from './format.mjs';

export function useAnalytics({
  calendar, chatDrawer, insights, modelRankMetric, modelScoreScope, showAllModels, stats, trend, trendMetric
}) {
  const { computed } = Vue;

  const buildTokenSegments = (obj) => {
    const inp = obj.input_tokens || 0, out = obj.output_tokens || 0;
    const cr = obj.cache_read_tokens || 0, cw = obj.cache_write_tokens || 0;
    const total = obj.total_tokens || inp + out + cr + cw;
    const items = [
      { label: '输入', raw: inp, color: 'var(--tok-in)' },
      { label: '输出', raw: out, color: 'var(--tok-out)' },
      { label: '读缓存', raw: cr, color: 'var(--tok-cr)' },
      { label: '写缓存', raw: cw, color: 'var(--tok-cw)' }
    ];
    return items.map((it) => ({
      ...it,
      value: formatTokens(it.raw),
      pct: total ? (it.raw / total) * 100 : 0,
      sub: total ? `${((it.raw / total) * 100).toFixed(1)}%` : '—',
      title: `${formatInt(it.raw)} tokens`
    }));
  };

  const kpiTokenSegments = computed(() => buildTokenSegments(stats).filter((s) => s.raw > 0));
  const kpiTokenBarTitle = computed(() =>
    buildTokenSegments(stats).map((s) => `${s.label} ${s.value} (${s.sub})`).join(' · ')
  );

  const tokenBreakdown = computed(() => buildTokenSegments(chatDrawer.task));
  const drawerTokenSegments = computed(() => tokenBreakdown.value.filter((s) => s.raw > 0));

  // 统计图数据派生：合并同名模型、计算分布占比与排行
  const mergedModels = computed(() => {
    const modelMap = new Map();
    (insights.models || []).forEach((m) => {
      let cur = modelMap.get(m.key);
      if (!cur) {
        cur = {
          key: m.key, usage_count: 0, rounds: 0,
          input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0,
          total_tokens: 0, cost: 0,
          rated_count: 0, manual_rated_count: 0, auto_rated_count: 0,
          good_count: 0, medium_count: 0, poor_count: 0,
          weighted_score_sum: 0, score_weight_sum: 0, score_sum: 0,
          non_light_rated_count: 0, non_light_weighted_score_sum: 0,
          non_light_score_weight_sum: 0, non_light_score_sum: 0, sources: []
        };
        modelMap.set(m.key, cur);
      }
      cur.usage_count += m.usage_count || 0;
      cur.rounds += m.rounds || 0;
      cur.input_tokens += m.input_tokens || 0;
      cur.output_tokens += m.output_tokens || 0;
      cur.cache_read_tokens += m.cache_read_tokens || 0;
      cur.cache_write_tokens += m.cache_write_tokens || 0;
      cur.total_tokens += m.total_tokens || 0;
      cur.cost += m.cost || 0;
      cur.rated_count += m.rated_count || 0;
      cur.manual_rated_count += m.manual_rated_count || 0;
      cur.auto_rated_count += m.auto_rated_count || 0;
      cur.good_count += m.good_count || 0;
      cur.medium_count += m.medium_count || 0;
      cur.poor_count += m.poor_count || 0;
      cur.weighted_score_sum += m.weighted_score_sum || 0;
      cur.score_weight_sum += m.score_weight_sum || 0;
      cur.score_sum += m.score_sum || 0;
      cur.non_light_rated_count += m.non_light_rated_count || 0;
      cur.non_light_weighted_score_sum += m.non_light_weighted_score_sum || 0;
      cur.non_light_score_weight_sum += m.non_light_score_weight_sum || 0;
      cur.non_light_score_sum += m.non_light_score_sum || 0;
      cur.sources.push({ source: m.source, usage_count: m.usage_count || 0, rounds: m.rounds || 0, cost: m.cost || 0 });
    });
    const list = [...modelMap.values()];
    const totalCost = list.reduce((s, m) => s + m.cost, 0);
    const totalRounds = list.reduce((s, m) => s + m.rounds, 0);
    const maxCost = Math.max(0, ...list.map((m) => m.cost));
    const maxRounds = Math.max(0, ...list.map((m) => m.rounds));
    return list.map((m) => {
      const prompt = promptTokensOf(m);
      const avgScore = m.score_weight_sum > 0 ? m.weighted_score_sum / m.score_weight_sum : null;
      const simpleAvg = m.rated_count > 0 ? m.score_sum / m.rated_count : null;
      const nonLightAvg = m.non_light_score_weight_sum > 0 ? m.non_light_weighted_score_sum / m.non_light_score_weight_sum : null;
      const nonLightSimple = m.non_light_rated_count > 0 ? m.non_light_score_sum / m.non_light_rated_count : null;
      const lightRatedCount = Math.max(0, m.rated_count - m.non_light_rated_count);
      const lightRatedPct = m.rated_count > 0 ? Math.round((lightRatedCount / m.rated_count) * 100) : 0;
      return {
        ...m,
        avg_cost: m.usage_count ? m.cost / m.usage_count : 0,
        cache_hit_rate: prompt ? (m.cache_read_tokens / prompt) * 100 : null,
        cost_per_m_tokens: m.total_tokens ? (m.cost * 1e6) / m.total_tokens : null,
        avg_score: avgScore !== null ? Number(avgScore.toFixed(2)) : null,
        simple_avg_score: simpleAvg !== null ? Number(simpleAvg.toFixed(2)) : null,
        non_light_avg_score: nonLightAvg !== null ? Number(nonLightAvg.toFixed(2)) : null,
        non_light_simple_avg_score: nonLightSimple !== null ? Number(nonLightSimple.toFixed(2)) : null,
        light_rated_count: lightRatedCount,
        light_rated_pct: lightRatedPct,
        costPct: totalCost ? `${((m.cost / totalCost) * 100).toFixed(1)}%` : '0%',
        usagePct: totalRounds ? `${((m.rounds / totalRounds) * 100).toFixed(1)}%` : '0%',
        costBar: maxCost && m.cost > 0 ? Math.max(2, (m.cost / maxCost) * 100) : 0,
        usageBar: maxRounds && m.rounds > 0 ? Math.max(2, (m.rounds / maxRounds) * 100) : 0,
        sortedSources: [...m.sources].sort((a, b) => (b.cost - a.cost) || (b.rounds - a.rounds))
      };
    });
  });

  const rankedModels = computed(() => {
    const list = [...mergedModels.value];
    if (modelRankMetric.value === 'cost') {
      return list.sort((a, b) => (b.cost - a.cost) || (b.rounds - a.rounds));
    }
    return list.sort((a, b) => (b.rounds - a.rounds) || (b.cost - a.cost));
  });

  const visibleRankedModels = computed(() =>
    showAllModels.value ? rankedModels.value : rankedModels.value.slice(0, 6)
  );

  const scoredModels = computed(() => {
    const excludeLight = modelScoreScope && modelScoreScope.value === 'non_light';
    return mergedModels.value
      .map((m) => {
        const displayScore = excludeLight ? m.non_light_avg_score : m.avg_score;
        const displaySimple = excludeLight ? m.non_light_simple_avg_score : m.simple_avg_score;
        const displayCount = excludeLight ? m.non_light_rated_count : m.rated_count;
        let auxHint = '';
        if (!excludeLight && m.rated_count > 0 && m.light_rated_pct >= 60) {
          auxHint = `极轻 ${m.light_rated_pct}%`;
        } else if (displayCount > 0 && displayCount < 5) {
          auxHint = '样本少';
        }
        return {
          ...m,
          display_score: displayScore,
          display_simple_avg: displaySimple,
          display_rated_count: displayCount,
          score_aux_hint: auxHint
        };
      })
      .filter((m) => m.display_score !== null && m.display_rated_count > 0)
      .sort((a, b) => (b.display_score - a.display_score) || (b.display_rated_count - a.display_rated_count));
  });

  const scoreFillClass = (v) => (v >= 7.5 ? 'is-good' : v >= 4.5 ? 'is-warn' : 'is-bad');

  const sourceShareItems = computed(() => {
    const bySource = {};
    insights.models.forEach((m) => { bySource[m.source] = (bySource[m.source] || 0) + (m.rounds || 0); });
    const raw = Object.keys(SOURCE_LABEL)
      .filter((s) => bySource[s])
      .map((s) => ({ key: s, name: SOURCE_LABEL[s], value: bySource[s], color: SOURCE_COLOR[s] }))
      .sort((a, b) => b.value - a.value);
    const total = raw.reduce((sum, it) => sum + it.value, 0);
    return raw.map((it) => ({
      ...it,
      pct: total ? (it.value / total) * 100 : 0,
      pctText: total ? `${Math.round((it.value / total) * 100)}%` : '0%'
    }));
  });
  const sourceShareTotal = computed(() => sourceShareItems.value.reduce((s, it) => s + it.value, 0));

  const costDistItems = computed(() => {
    const norm = (s) => String(s ?? '').replace(/\s+/g, '');
    const raw = (insights.cost_buckets || [])
      .map((b, i) => {
        const metaItem = COST_BUCKET_META.find((c) => norm(c.label) === norm(b.label)) || COST_BUCKET_META[i];
        return {
          key: metaItem ? metaItem.key : '',
          name: b.label,
          value: b.usage_count || 0,
          cost: b.cost || 0,
          color: metaItem ? metaItem.color : '#b8b5ad'
        };
      })
      .filter((it) => it.value > 0);
    const total = raw.reduce((sum, it) => sum + it.value, 0);
    return raw.map((it) => ({
      ...it,
      pct: total ? (it.value / total) * 100 : 0,
      pctText: total ? `${Math.round((it.value / total) * 100)}%` : '0%'
    }));
  });
  const costDistTotal = computed(() => costDistItems.value.reduce((s, it) => s + it.value, 0));

  const trendSummaryText = computed(() => {
    const n = trend.daily.length;
    if (!n) return '';
    if (trendMetric.value === 'cost') {
      const sum = trend.daily.reduce((s, d) => s + (d.cost || 0), 0);
      return `共 $${sum.toFixed(2)} · 日均 $${(sum / n).toFixed(2)}`;
    }
    if (trendMetric.value === 'usage') {
      const sum = trend.daily.reduce((s, d) => s + (d.rounds || d.usage_count || 0), 0);
      return `共 ${formatInt(sum)} 次 · 日均 ${(sum / n).toFixed(1)} 次`;
    }
    const sum = trend.daily.reduce((s, d) => s + (d.total_tokens || 0), 0);
    return `共 ${formatTokens(sum)} · 日均 ${formatTokens(Math.round(sum / n))}`;
  });

  const calendarStats = computed(() => {
    const days = calendar.daily;
    const activeDays = days.filter((d) => (d.cost || 0) > 0 || (d.usage_count || 0) > 0).length;
    const peakCost = Math.max(0, ...days.map((d) => d.cost || 0));
    return { activeDays, peakCost };
  });

  return {
    calendarStats, costDistItems, costDistTotal, drawerTokenSegments, kpiTokenBarTitle,
    kpiTokenSegments, rankedModels, scoreFillClass, scoredModels, sourceShareItems, sourceShareTotal,
    tokenBreakdown, trendSummaryText, visibleRankedModels
  };
}
