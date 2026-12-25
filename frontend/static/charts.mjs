import { SOURCE_COLOR, SOURCE_LABEL, escapeHtml, formatInt, formatTokens } from './format.mjs';

// 热力图顺序钴蓝色阶（5 档）
export const SEQ_BLUE = ['#dce8f8', '#b5d0f1', '#81b0e6', '#4a88d4', '#2463b8'];
const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];

// 读取 CSS 变量，供 ECharts 同步使用
const cssVar = (name, fallback = '') =>
  getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;

const buildChartTheme = () => {
  const font = cssVar('--font');
  const mono = cssVar('--mono');
  const ink = cssVar('--ink', '#161513');
  const ink2 = cssVar('--ink-2', '#4f4d48');
  const ink3 = cssVar('--ink-3', '#6c6a64');
  const border = cssVar('--el-border-color', '#e2e0da');
  const gridLine = cssVar('--grid-line', 'rgba(22, 21, 19, 0.06)');
  const surface = cssVar('--surface', '#ffffff');
  const accent = cssVar('--accent', '#2463b8');
  const shadowFloat = cssVar('--shadow-float', '0 8px 24px rgba(22, 21, 19, 0.08)');
  return {
    ink, ink2, ink3, border, gridLine, surface, accent, font, mono,
    base: {
      textStyle: { fontFamily: font },
      grid: { top: 28, right: 24, bottom: 8, left: 8, containLabel: true },
      tooltip: {
        backgroundColor: surface, borderColor: border, borderWidth: 1, padding: [8, 12],
        textStyle: { color: ink, fontSize: 12, fontFamily: font },
        extraCssText: `box-shadow: ${shadowFloat}; border-radius: 8px;`
      }
    },
    axis: {
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: ink3, fontSize: 11, fontFamily: mono },
      splitLine: { lineStyle: { color: gridLine } }
    }
  };
};

export function useCharts({
  analyticsExpanded, auth, calendar, costDistItems, costDistTotal, filters, isCompact, setSource,
  sourceShareItems, sourceShareTotal, toggleCostRangeFilter, trend, trendMetric
}) {
  const { ref, nextTick, onUnmounted } = Vue;

  // 图表：趋势主图（柱状图） + 13 周使用日历 + 2 个结构分布环形饼图
  const trendChartEl = ref(null);
  const calendarChartEl = ref(null);
  const sourceShareChartEl = ref(null);
  const costDistChartEl = ref(null);
  const charts = {};
  const chartOf = (key, el) => {
    if (charts[key] && charts[key].getDom() !== el.value) {
      charts[key].dispose();
      delete charts[key];
    }
    return (charts[key] = charts[key] || echarts.init(el.value));
  };

  const renderTrendChart = () => {
    if (!trendChartEl.value) return;
    const theme = buildChartTheme();
    const days = trend.daily.map((d) => d.task_date.slice(5));
    const srcs = Object.keys(SOURCE_LABEL).filter((s) => trend.daily.some((d) => (d.by_source && d.by_source[s]) || (d.rounds_by_source && d.rounds_by_source[s]) || (d.cost_by_source && d.cost_by_source[s])));
    const hasData = trend.daily.some((d) => (d.usage_count || 0) > 0 || (d.total_tokens || 0) > 0 || (d.cost || 0) > 0);
    const showTopLabels = days.length <= 14;
    const topLabelStyle = {
      show: showTopLabels, position: 'top', distance: 4,
      color: theme.ink3, fontSize: 11, fontFamily: theme.mono
    };

    if (!trend.daily.length || !hasData || (trendMetric.value !== 'tokens' && !srcs.length)) {
      chartOf('trend', trendChartEl).setOption({
        title: { text: '当前范围暂无趋势数据', left: 'center', top: 'middle', textStyle: { color: theme.ink3, fontSize: 13, fontWeight: 400 } }
      }, true);
      return;
    }

    if (trendMetric.value === 'cost') {
      const barSeries = srcs.map((s) => ({
        name: SOURCE_LABEL[s], type: 'bar', stack: 'cost', barMaxWidth: 28,
        data: trend.daily.map((d) => (d.cost_by_source && d.cost_by_source[s]) || 0),
        itemStyle: { color: SOURCE_COLOR[s], borderColor: theme.surface, borderWidth: 1 }
      }));
      if (showTopLabels) {
        barSeries.push({
          name: '__total__', type: 'bar', stack: 'cost', barMaxWidth: 28, silent: true,
          tooltip: { show: false },
          data: trend.daily.map((d) => ({ value: 0, total: d.cost || 0 })),
          itemStyle: { color: 'transparent', borderWidth: 0 },
          label: {
            ...topLabelStyle,
            formatter: (p) => {
              const v = p.data && p.data.total;
              if (!v) return '';
              return v >= 10 ? `$${v.toFixed(0)}` : `$${v.toFixed(2)}`;
            }
          }
        });
      }
      chartOf('trend', trendChartEl).setOption({
        ...theme.base,
        grid: { ...theme.base.grid, top: 34 },
        legend: { top: 0, right: 0, itemWidth: 10, itemHeight: 10, icon: 'roundRect', data: srcs.map((s) => SOURCE_LABEL[s]), textStyle: { color: theme.ink2, fontSize: 11 } },
        tooltip: {
          ...theme.base.tooltip,
          trigger: 'axis',
          axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(22,21,19,0.03)' } },
          formatter: (ps) => {
            if (!ps || !ps.length) return '';
            const d = trend.daily[ps[0].dataIndex];
            if (!d) return '';
            const lines = ps.filter((p) => p.seriesName !== '__total__' && p.value).map((p) => `${p.marker}${escapeHtml(p.seriesName)} <span class="num">$${Number(p.value).toFixed(2)}</span>`);
            return `${escapeHtml(d.task_date)} · 共 <b class="num">$${(d.cost || 0).toFixed(2)}</b>` + (lines.length ? '<br/>' + lines.join('<br/>') : '');
          }
        },
        xAxis: { type: 'category', data: days, ...theme.axis, splitLine: { show: false } },
        yAxis: { type: 'value', ...theme.axis, axisLabel: { ...theme.axis.axisLabel, formatter: (v) => '$' + v } },
        series: barSeries
      }, true);
      return;
    }

    if (trendMetric.value === 'usage') {
      const roundsOfSrc = (d, s) => {
        if (d.rounds_by_source && Object.keys(d.rounds_by_source).length) return d.rounds_by_source[s] || 0;
        return (d.by_source && d.by_source[s]) || 0;
      };
      const roundsOfDay = (d) => (d.rounds || d.usage_count || 0);
      const barSeries = srcs.map((s) => ({
        name: SOURCE_LABEL[s], type: 'bar', stack: 'usage', barMaxWidth: 28,
        data: trend.daily.map((d) => roundsOfSrc(d, s)),
        itemStyle: { color: SOURCE_COLOR[s], borderColor: theme.surface, borderWidth: 1 }
      }));
      if (showTopLabels) {
        barSeries.push({
          name: '__total__', type: 'bar', stack: 'usage', barMaxWidth: 28, silent: true,
          tooltip: { show: false },
          data: trend.daily.map((d) => ({ value: 0, total: roundsOfDay(d) })),
          itemStyle: { color: 'transparent', borderWidth: 0 },
          label: {
            ...topLabelStyle,
            formatter: (p) => {
              const v = p.data && p.data.total;
              return v ? formatInt(v) : '';
            }
          }
        });
      }
      chartOf('trend', trendChartEl).setOption({
        ...theme.base,
        grid: { ...theme.base.grid, top: 34 },
        legend: { top: 0, right: 0, itemWidth: 10, itemHeight: 10, icon: 'roundRect', data: srcs.map((s) => SOURCE_LABEL[s]), textStyle: { color: theme.ink2, fontSize: 11 } },
        tooltip: {
          ...theme.base.tooltip,
          trigger: 'axis',
          axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(22,21,19,0.03)' } },
          formatter: (ps) => {
            if (!ps || !ps.length) return '';
            const d = trend.daily[ps[0].dataIndex];
            if (!d) return '';
            const lines = ps.filter((p) => p.seriesName !== '__total__' && p.value).map((p) => `${p.marker}${escapeHtml(p.seriesName)} <span class="num">${formatInt(p.value)}</span>`);
            return `${escapeHtml(d.task_date)} · 共 <b class="num">${formatInt(roundsOfDay(d))}</b> 次（${formatInt(d.usage_count)} 会话）` + (lines.length ? '<br/>' + lines.join('<br/>') : '');
          }
        },
        xAxis: { type: 'category', data: days, ...theme.axis, splitLine: { show: false } },
        yAxis: { type: 'value', minInterval: 1, ...theme.axis },
        series: barSeries
      }, true);
      return;
    }

    chartOf('trend', trendChartEl).setOption({
      ...theme.base,
      grid: { ...theme.base.grid, top: 24 },
      tooltip: {
        ...theme.base.tooltip,
        trigger: 'axis',
        axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(22,21,19,0.03)' } },
        formatter: (ps) => {
          if (!ps || !ps.length) return '';
          const d = trend.daily[ps[0].dataIndex];
          if (!d) return '';
          return `${escapeHtml(d.task_date)}<br/><b class="num">${formatInt(ps[0].value)}</b> tokens · ${formatInt(d.rounds || d.usage_count)} 次使用（${formatInt(d.usage_count)} 会话）`;
        }
      },
      xAxis: { type: 'category', data: days, ...theme.axis, splitLine: { show: false } },
      yAxis: { type: 'value', ...theme.axis, axisLabel: { ...theme.axis.axisLabel, formatter: formatTokens } },
      series: [{
        type: 'bar', barMaxWidth: 28,
        data: trend.daily.map((d) => d.total_tokens || 0),
        itemStyle: { color: theme.accent, borderRadius: [4, 4, 0, 0] },
        label: {
          ...topLabelStyle,
          formatter: (p) => (p.value ? formatTokens(p.value) : '')
        }
      }]
    }, true);
  };

  const setTrendMetric = (metric) => {
    if (trendMetric.value === metric) return;
    trendMetric.value = metric;
    renderTrendChart();
  };

  const heatCostPieces = (days) => {
    const pieces = [{ value: 0, color: '#f0efe9' }];
    const pos = days.map((d) => Number(d.cost || 0)).filter((v) => v > 0).sort((a, b) => a - b);
    if (!pos.length) return pieces;
    const steps = SEQ_BLUE.length;
    const maxVal = pos[pos.length - 1];
    let cuts = [];
    if (pos.length >= steps) {
      for (let i = 1; i < steps; i++) {
        const idx = Math.min(pos.length - 1, Math.floor((pos.length * i) / steps));
        const c = Number(pos[idx].toFixed(4));
        if (!cuts.length || c > cuts[cuts.length - 1]) cuts.push(c);
      }
    } else {
      for (let i = 1; i < steps; i++) {
        cuts.push(Number(((maxVal * i) / steps).toFixed(4)));
      }
    }
    let prev = 0;
    cuts.forEach((c, idx) => {
      pieces.push({ gt: prev, lte: c, color: SEQ_BLUE[Math.min(idx, steps - 1)] });
      prev = c;
    });
    pieces.push({ gt: prev, color: SEQ_BLUE[steps - 1] });
    return pieces;
  };

  const renderCalendar = () => {
    const el = calendarChartEl.value;
    if (!el || !el.clientWidth) return;
    const theme = buildChartTheme();
    if (!calendar.daily.length) {
      chartOf('calendar', calendarChartEl).setOption({
        title: { text: '暂无活跃记录', left: 'center', top: 'middle', textStyle: { color: theme.ink3, fontSize: 13, fontWeight: 400 } }
      }, true);
      return;
    }
    const days = calendar.daily;
    const first = days[0].task_date;
    const last = days[days.length - 1].task_date;
    const firstWeekday = (new Date(first).getUTCDay() + 6) % 7;
    const weeks = Math.ceil((firstWeekday + days.length) / 7);
    const top = 24;
    const size = Math.max(12, Math.min(26, Math.floor(Math.min((el.clientWidth - 40) / weeks, (el.clientHeight - top - 8) / 7))));
    const left = Math.max(30, Math.floor((el.clientWidth - size * weeks) / 2));
    const byDate = Object.fromEntries(days.map((d) => [d.task_date, d]));

    chartOf('calendar', calendarChartEl).setOption({
      ...theme.base,
      tooltip: {
        ...theme.base.tooltip,
        trigger: 'item',
        formatter: (p) => {
          if (!p || !p.value) return '';
          const d = byDate[p.value[0]];
          if (!d) return '';
          const wd = WEEKDAYS[(new Date(p.value[0]).getUTCDay() + 6) % 7];
          return `${escapeHtml(p.value[0])} ${wd}<br/><b class="num">$${(d.cost || 0).toFixed(2)}</b> · <span class="num">${formatInt(d.rounds || d.usage_count)}</span> 次 · <span class="num">${formatInt(d.usage_count)}</span> 会话`;
        }
      },
      visualMap: { show: false, type: 'piecewise', pieces: heatCostPieces(days) },
      calendar: {
        range: [first, last], top, left, cellSize: [size, size], orient: 'horizontal',
        splitLine: { show: false },
        itemStyle: { color: '#f0efe9', borderColor: theme.surface, borderWidth: 3 },
        dayLabel: { firstDay: 1, nameMap: ['日', '一', '二', '三', '四', '五', '六'], color: theme.ink3, fontSize: 11, margin: 8 },
        monthLabel: { nameMap: ['1月', '2月', '3月', '4月', '5月', '6月', '7月', '8月', '9月', '10月', '11月', '12月'], color: theme.ink3, fontSize: 11, margin: 8 },
        yearLabel: { show: false }
      },
      series: [{
        type: 'heatmap', coordinateSystem: 'calendar',
        data: days.map((d) => [d.task_date, Number((d.cost || 0).toFixed(4))]),
        itemStyle: { borderColor: theme.surface, borderWidth: 3, borderRadius: 3 },
        emphasis: { itemStyle: { borderColor: theme.ink, borderWidth: 1 } }
      }]
    }, true);
  };

  const renderDonut = (key, el, items, total, opts) => {
    if (!el.value || !el.value.clientWidth || !items.length) return;
    const unit = (opts && opts.unit) || '次';
    const theme = buildChartTheme();
    const chart = chartOf(key, el);
    chart.setOption({
      ...theme.base,
      title: {
        text: formatInt(total), subtext: unit, left: 'center', top: 'middle', itemGap: 2,
        textStyle: { color: theme.ink, fontSize: 15, fontWeight: 500, fontFamily: theme.mono },
        subtextStyle: { color: theme.ink3, fontSize: 11, fontFamily: theme.font }
      },
      tooltip: {
        ...theme.base.tooltip,
        trigger: 'item',
        confine: true,
        formatter: (p) => {
          const it = items[p.dataIndex];
          if (!it) return '';
          const extra = opts.extraTooltip ? opts.extraTooltip(it) : '';
          return `${p.marker}${escapeHtml(it.name)}<br/><b class="num">${formatInt(it.value)}</b> ${unit} · <span class="num">${escapeHtml(it.pctText)}</span>${extra}`;
        }
      },
      series: [{
        type: 'pie', radius: ['54%', '86%'], center: ['50%', '50%'],
        padAngle: 2, minAngle: 4, avoidLabelOverlap: false,
        itemStyle: { borderColor: theme.surface, borderWidth: 2, borderRadius: 4 },
        label: { show: false },
        emphasis: { scale: true, scaleSize: 4 },
        data: items.map((it) => ({ name: it.name, value: it.value, key: it.key, itemStyle: { color: it.color } }))
      }]
    }, true);
    chart.off('click');
    chart.on('click', (p) => {
      if (p && p.data && opts.onClick) opts.onClick(p.data.key);
    });
  };

  const renderDistCharts = () => {
    nextTick(() => {
      if (!auth.user || (isCompact.value && !analyticsExpanded.value)) return;
      renderDonut('sourceShare', sourceShareChartEl, sourceShareItems.value, sourceShareTotal.value, {
        unit: '次',
        onClick: (k) => setSource(filters.source === k ? '' : k)
      });
      renderDonut('costDist', costDistChartEl, costDistItems.value, costDistTotal.value, {
        unit: '会话',
        extraTooltip: (it) => (it.cost ? `<br/><span style="color:#6c6a64">合计 <span class="num">$${it.cost.toFixed(2)}</span></span>` : ''),
        onClick: (k) => toggleCostRangeFilter(k)
      });
    });
  };

  const highlightPie = (key, dataIndex) => {
    if (charts[key]) charts[key].dispatchAction({ type: 'highlight', seriesIndex: 0, dataIndex });
  };
  const downplayPie = (key, dataIndex) => {
    if (charts[key]) charts[key].dispatchAction({ type: 'downplay', seriesIndex: 0, dataIndex });
  };

  let resizeRaf = null;
  const resizeCharts = () => {
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(() => {
      resizeRaf = null;
      if (isCompact.value && !analyticsExpanded.value) return;
      Object.values(charts).forEach((c) => c.resize());
    });
  };

  const renderCharts = () => {
    if (!auth.user || (isCompact.value && !analyticsExpanded.value)) return;
    renderTrendChart();
    renderCalendar();
    renderDistCharts();
  };

  onUnmounted(() => {
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    Object.values(charts).forEach(chart => chart.dispose());
  });

  return {
    calendarChartEl, costDistChartEl, downplayPie, highlightPie, renderCharts, resizeCharts,
    setTrendMetric, sourceShareChartEl, trendChartEl
  };
}
