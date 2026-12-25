import { formatTaskScore } from './format.mjs';

export function buildBatchSummaryText(job = {}) {
  const succeeded = Number(job.succeeded || 0);
  const apiReqs = Number(job.api_requests || 0);
  const penalties = Number(job.penalties_applied || 0);
  const skippedSensitive = Number(job.skipped_sensitive || 0);
  const extras = [];
  if (apiReqs > 0) extras.push(`共 ${apiReqs} 次请求`);
  if (penalties > 0) extras.push(`跨会话降分 ${penalties} 条`);
  if (skippedSensitive > 0) extras.push(`敏感跳过 ${skippedSensitive} 条`);
  const suffix = extras.length ? `（${extras.join('，')}）` : '';
  return `批量 AI 打分完成：成功 ${succeeded} 条${suffix}`;
}

export function useScoring({
  API_BASE, chatDrawer, dateRange, fetchStats, fetchTasks, filters, getJson, meta, reload, tasks,
  autoCloseDelayMs = 300
}) {
  const { reactive } = Vue;

  const scoreDrafts = reactive({});
  const draggingScoreIds = reactive({});
  const aiScoringIds = reactive({});
  const batchScore = reactive({
    visible: false,
    stage: 'preview',
    loadingPreview: false,
    starting: false,
    options: { include_auto: false, skip_light_single_round: false, check_followup: true },
    preview: {
      total_matched: 0, eligible_count: 0, skipped_manual_count: 0,
      skipped_auto_count: 0, skipped_light_single_count: 0, skipped_no_messages_count: 0,
      skipped_sensitive_count: 0,
      estimated_input_tokens: 0, estimated_cost_usd: 0,
      estimated_requests: 0, pending_followup_count: 0, pack_max_tasks: 10
    },
    job: {
      job_id: '', status: 'completed', stage: 'done', concurrency: 1,
      pack_max_tasks: 1, api_requests: 0,
      total: 0, done: 0, succeeded: 0, failed: 0,
      skipped_manual: 0, skipped_sensitive: 0, followup_total: 0, followup_done: 0,
      penalties_applied: 0, flagged_manual_count: 0,
      total_input_tokens: 0, estimated_cost_usd: 0, current_task_name: '',
      rate_limited: false, rate_limit_message: '', rate_limit_resume_at: '',
      errors: []
    }
  });
  let batchPollTimer = null;
  let batchAutoCloseTimer = null;
  let finalizedBatchJobId = '';

  const patchReview = (row, body) => getJson(`${API_BASE}/tasks/${row.id}/review`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });

  const syncScoreFields = (taskId, data) => {
    const patch = {
      rating: data.rating ?? null,
      score: data.score ?? null,
      score_source: data.score_source ?? null,
      raw_score: data.raw_score ?? null,
      penalty_score: Number(data.penalty_score || 0),
      score_confidence: data.score_confidence ?? null,
      needs_review: Boolean(data.needs_review),
      score_meta: data.score_meta ?? null
    };
    if (data.score_weight !== undefined) patch.score_weight = data.score_weight;
    const inList = tasks.value.find((t) => t.id === taskId);
    if (inList) Object.assign(inList, patch);
    if (chatDrawer.task && chatDrawer.task.id === taskId) Object.assign(chatDrawer.task, patch);
    if (patch.score !== null) scoreDrafts[taskId] = patch.score;
    else delete scoreDrafts[taskId];
  };

  const initScoreDraft = (row) => {
    if (!row || !row.id) return;
    delete draggingScoreIds[row.id];
    scoreDrafts[row.id] = row.score !== null && row.score !== undefined ? Number(row.score) : 7;
  };

  const getScoreDraft = (row) => {
    if (!row || !row.id) return 7;
    if (scoreDrafts[row.id] !== undefined) return Number(scoreDrafts[row.id]);
    if (row.score !== null && row.score !== undefined) return Number(row.score);
    return 7;
  };

  const onScoreDraftInput = (row, event) => {
    if (!row || !row.id) return;
    const val = Number(event.target.value);
    draggingScoreIds[row.id] = true;
    scoreDrafts[row.id] = val;
  };

  const commitManualScore = async (row, val) => {
    if (!row || !row.id) return;
    const num = Math.min(10, Math.max(1, Math.round(Number(val))));
    scoreDrafts[row.id] = num;
    delete draggingScoreIds[row.id];
    try {
      const data = await patchReview(row, { score: num });
      syncScoreFields(row.id, data);
      fetchStats().catch((e) => { if (e && e.status !== 401) console.error(e); });
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '人工评分保存失败');
    }
  };

  const revokeScore = async (row) => {
    if (!row || !row.id) return;
    delete draggingScoreIds[row.id];
    const wasSkipped = row.score_source === 'skipped';
    const hadFixedOrigin = Boolean(row.score_meta && row.score_meta.fixed_origin);
    try {
      const data = await patchReview(row, { clear_score: true });
      syncScoreFields(row.id, data);
      ElementPlus.ElMessage.success(wasSkipped ? '已取消跳过标注' : '已撤销评分，下次可由 AI 批量打分');
      fetchStats().catch((e) => { if (e && e.status !== 401) console.error(e); });
      if (hadFixedOrigin || (wasSkipped && filters.score_source === 'skipped')) {
        fetchTasks({ silent: true, skipStatsCascade: true }).catch((e) => { if (e && e.status !== 401) console.error(e); });
      }
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || (wasSkipped ? '取消跳过失败' : '撤销评分失败'));
    }
  };

  const dismissReviewFlag = async (row) => {
    if (!row || !row.id) return;
    try {
      const data = await patchReview(row, { dismiss_review: true });
      syncScoreFields(row.id, data);
      ElementPlus.ElMessage.success('已忽略返工复核提醒');
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '操作失败');
    }
  };

  const runSingleAiScore = async (row) => {
    if (!row || !row.id || aiScoringIds[row.id]) return;
    if (row.score_source === 'manual') {
      ElementPlus.ElMessage.warning('该任务已人工锁定，请先撤销人工评分');
      return;
    }
    aiScoringIds[row.id] = true;
    try {
      const data = await getJson(`${API_BASE}/ai-score/tasks/${row.id}?check_followup=true`, { method: 'POST' });
      syncScoreFields(row.id, data);
      if (data.skipped || data.score_source === 'skipped') {
        ElementPlus.ElMessage.warning(`已跳过 AI 打分：${data.skip_reason || '敏感或隐私内容'}`);
        fetchTasks({ silent: true });
        return;
      }
      const adjs = data.followup_adjustments || [];
      if (adjs.length) {
        const adj = adjs[0];
        const msg = adj.applied
          ? `AI 评分 ${formatTaskScore(data.score)} 分；同时检测到返工，前置会话已下调 -${Number(adj.penalty).toFixed(1)} 分`
          : (adj.origin_score_source === 'manual'
            ? `AI 评分 ${formatTaskScore(data.score)} 分；同时检测到前置人工评分会话疑似返工，已挂待复核提醒`
            : `AI 评分 ${formatTaskScore(data.score)} 分；已为未评分前置会话预记录返工扣分 -${Number(adj.penalty).toFixed(1)} 分`);
        ElementPlus.ElMessage.success(msg);
        fetchTasks({ silent: true, skipStatsCascade: true });
      } else {
        ElementPlus.ElMessage.success(`AI 评分完成：${formatTaskScore(data.score)} 分`);
      }
      fetchStats().catch((e) => { if (e && e.status !== 401) console.error(e); });
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || 'AI 打分失败');
    } finally {
      delete aiScoringIds[row.id];
    }
  };

  const currentBatchFilterBody = () => {
    const body = {
      include_auto: Boolean(batchScore.options.include_auto),
      skip_light_single_round: Boolean(batchScore.options.skip_light_single_round),
      check_followup: Boolean(batchScore.options.check_followup)
    };
    for (const k of ['keyword', 'source', 'model_name', 'device_name', 'cost_range', 'rating', 'score_source', 'status']) {
      if (filters[k]) body[k] = filters[k];
    }
    if (filters.favorited) body.favorited = true;
    if (dateRange.value && dateRange.value.length === 2) {
      body.date_from = dateRange.value[0];
      body.date_to = dateRange.value[1];
    }
    return body;
  };

  const clearBatchAutoClose = () => {
    clearTimeout(batchAutoCloseTimer);
    batchAutoCloseTimer = null;
  };

  const stopBatchPoll = () => {
    clearTimeout(batchPollTimer);
    batchPollTimer = null;
    clearBatchAutoClose();
  };

  const finalizeBatchJob = (data, { fromUserCancel = false } = {}) => {
    const targetJobId = data?.job_id || '';
    if (targetJobId && finalizedBatchJobId === targetJobId) return;
    if (targetJobId) finalizedBatchJobId = targetJobId;
    clearBatchAutoClose();
    fetchTasks({ silent: true, skipStatsCascade: true });
    fetchStats({ silent: true }).catch(() => {});

    const status = data?.status || 'completed';
    const failed = Number(data?.failed || 0);
    const succeeded = Number(data?.succeeded || 0);
    const hasErrors = Array.isArray(data?.errors) && data.errors.length > 0;

    if (fromUserCancel || status === 'cancelled') {
      batchScore.visible = false;
      ElementPlus.ElMessage.info(`已中止批量 AI 打分（已完成 ${succeeded} 条）`);
      return;
    }

    if (status === 'rate_limited') {
      const remain = Math.max(0, Number(data?.total || 0) - Number(data?.done || 0));
      const fupRemain = Math.max(0, Number(data?.followup_total || 0) - Number(data?.followup_done || 0));
      const remainText = remain > 0
        ? `剩余 ${remain} 条未执行`
        : (fupRemain > 0 ? `跨会话归因剩余 ${fupRemain} 条未执行` : '已保留已完成结果');
      ElementPlus.ElMessage.warning(
        `批量打分触发 429 限流已熔断（已成功 ${succeeded} 条，${remainText}）`
      );
      return;
    }

    if (status === 'completed' && failed === 0 && !hasErrors) {
      ElementPlus.ElMessage.success(buildBatchSummaryText(data));
      const closeIfUnchanged = () => {
        batchAutoCloseTimer = null;
        if (
          batchScore.visible
          && batchScore.stage === 'progress'
          && batchScore.job.job_id === targetJobId
          && batchScore.job.status === 'completed'
          && !Number(batchScore.job.failed || 0)
          && !(Array.isArray(batchScore.job.errors) && batchScore.job.errors.length > 0)
        ) {
          batchScore.visible = false;
        }
      };
      if (autoCloseDelayMs <= 0) closeIfUnchanged();
      else batchAutoCloseTimer = setTimeout(closeIfUnchanged, autoCloseDelayMs);
      return;
    }

    if (status === 'failed') {
      ElementPlus.ElMessage.error(data?.errors?.[0] || '批量 AI 打分执行异常');
      return;
    }

    if (failed === 0 && hasErrors) {
      ElementPlus.ElMessage.warning(`批量 AI 打分完成（成功 ${succeeded} 条），部分跨会话归因异常请查看详情`);
      return;
    }

    ElementPlus.ElMessage.warning(`批量 AI 打分结束：成功 ${succeeded} 条，失败 ${failed} 条，请查看详情`);
  };

  const loadBatchScorePreview = async () => {
    batchScore.loadingPreview = true;
    try {
      const data = await getJson(`${API_BASE}/ai-score/preview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(currentBatchFilterBody())
      });
      Object.assign(batchScore.preview, data);
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '预估批量打分范围失败');
    } finally {
      batchScore.loadingPreview = false;
    }
  };

  const openBatchScoreDialog = async () => {
    if (!meta.ai_score_enabled) return;
    stopBatchPoll();
    batchScore.visible = true;
    try {
      const active = await getJson(`${API_BASE}/ai-score/batch/active`);
      if (active && active.job_id && active.status === 'running') {
        if (finalizedBatchJobId === active.job_id) finalizedBatchJobId = '';
        Object.assign(batchScore.job, active);
        batchScore.stage = 'progress';
        pollBatchStatus(active.job_id);
        return;
      }
    } catch (e) { /* 忽略探测失败，回退预览 */ }
    batchScore.stage = 'preview';
    loadBatchScorePreview();
  };

  const pollBatchStatus = async (jobId) => {
    clearTimeout(batchPollTimer);
    batchPollTimer = null;
    try {
      const data = await getJson(`${API_BASE}/ai-score/batch/${jobId}`);
      if (batchScore.job.job_id && batchScore.job.job_id !== jobId) return;
      Object.assign(batchScore.job, data);
      if (data.status === 'running') {
        batchPollTimer = setTimeout(() => pollBatchStatus(jobId), 800);
      } else {
        finalizeBatchJob(data);
      }
    } catch (e) {
      if (e && (e.status === 401 || e.status === 404)) return;
      console.error(e);
      if (batchScore.job.status === 'running' && batchScore.job.job_id === jobId) {
        batchPollTimer = setTimeout(() => pollBatchStatus(jobId), 2500);
      }
    }
  };

  const startBatchScore = async () => {
    if (batchScore.starting) return;
    clearBatchAutoClose();
    batchScore.starting = true;
    try {
      const res = await getJson(`${API_BASE}/ai-score/batch`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(currentBatchFilterBody())
      });
      if (finalizedBatchJobId === res.job_id) finalizedBatchJobId = '';
      Object.assign(batchScore.job, {
        job_id: res.job_id,
        status: res.status,
        stage: res.status === 'running' ? 'scoring' : 'done',
        concurrency: res.concurrency || 1,
        pack_max_tasks: res.pack_max_tasks || 1,
        api_requests: 0,
        total: res.total,
        done: 0,
        succeeded: 0,
        failed: 0,
        skipped_manual: res.skipped_manual || 0,
        skipped_sensitive: res.skipped_sensitive || 0,
        followup_total: 0,
        followup_done: 0,
        penalties_applied: 0,
        flagged_manual_count: 0,
        total_input_tokens: 0,
        estimated_cost_usd: 0,
        current_task_name: '',
        rate_limited: false,
        rate_limit_message: '',
        rate_limit_resume_at: '',
        errors: []
      });
      batchScore.stage = 'progress';
      if (res.status === 'running') {
        pollBatchStatus(res.job_id);
      } else {
        finalizeBatchJob(batchScore.job);
      }
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '启动批量 AI 打分失败');
    } finally {
      batchScore.starting = false;
    }
  };

  const cancelBatchScore = async () => {
    if (!batchScore.job.job_id) return;
    try {
      const data = await getJson(`${API_BASE}/ai-score/batch/${batchScore.job.job_id}/cancel`, { method: 'POST' });
      Object.assign(batchScore.job, data);
      stopBatchPoll();
      finalizeBatchJob(data, { fromUserCancel: true });
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '中止失败');
    }
  };

  const onBatchDialogClose = () => {
    clearBatchAutoClose();
    if (batchScore.job.status !== 'running') stopBatchPoll();
  };

  return {
    aiScoringIds, batchScore, cancelBatchScore, commitManualScore, dismissReviewFlag, draggingScoreIds,
    getScoreDraft, initScoreDraft, loadBatchScorePreview, onBatchDialogClose, onScoreDraftInput,
    openBatchScoreDialog, patchReview, revokeScore, runSingleAiScore, startBatchScore, stopBatchPoll
  };
}
