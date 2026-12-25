// 静默轮询可能接替手动请求。只有最后一次请求可以更新视图或关闭加载遮罩。
export function requestTracker(loading) {
  let sequence = 0;
  return (silent = false) => {
    const current = ++sequence;
    if (!silent) loading.value = true;
    return {
      isCurrent: () => current === sequence,
      finish() {
        if (current === sequence) loading.value = false;
      },
    };
  };
}

export function buildTasksSig(items, running, total) {
  return JSON.stringify([running, total, ...items.map(t => [
    t.id, t.status, t.total_tokens, t.rounds, t.end_time, t.cost,
    t.pricing_missing, t.score, t.score_source, t.model_name, t.device_name,
  ])]);
}

export function priceLabel(task) {
  if (task.pricing_missing) return task.cost ? '含未定价' : '未配置价格';
  if (task.pricing_missing == null && task.total_tokens > 0 && task.cost === 0) return '价格待核';
  return '';
}

// 仅复用同一次刷新、筛选条件完全相同的聚合。钻取模型后报表仍需展示同级选项。
export async function loadGroupReport(getJson, api, params, group, shared) {
  if (group === 'model' && shared && shared.query === params.toString()) {
    const data = await shared.insights;
    if (data.model_total) return { group_by: group, rows: data.models, total: data.model_total };
  }
  const query = new URLSearchParams(params);
  query.set('group_by', group);
  return getJson(`${api}/stats/report?${query}`);
}

export function loadOverview(getJson, api, params, calendarParams, loadReport) {
  const query = params.toString();
  const insights = getJson(`${api}/stats/insights?${query}`);
  const trend = getJson(`${api}/stats/trend?${query}`);
  return Promise.all([
    insights.then(data => data.model_total || getJson(`${api}/stats/summary?${query}`)),
    trend,
    insights,
    query === calendarParams.toString() ? trend : getJson(`${api}/stats/trend?${calendarParams}`),
    loadReport({ query, insights }),
  ]);
}
