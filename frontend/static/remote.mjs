import { sourceLabel } from './format.mjs';
import {
  applyRemoteModelDefaults, buildRemoteEffortOptions, buildRemoteModelOptions, sourceSupportsEffort,
  syncEffortForModel
} from './remote-models.mjs';
import { useVoiceInput } from './voice-input.mjs';

export function isPureCompactRun(run) {
  return Boolean(
    run &&
    !(run.output_text || '').trim() &&
    /^\/compact(?:\s|$)/i.test((run.prompt || '').trim())
  );
}

export function shouldShowDrawerRemoteRun(run, task, syncRefreshingRunId = '') {
  if (!run) return false;
  if (run.status === 'queued' || run.status === 'running') return true;
  if (run.status !== 'completed') return true;
  if (run.error_message) return true;
  if (syncRefreshingRunId && run.id === syncRefreshingRunId) return true;
  const tid = task && task.id;
  if (
    run.action === 'derive_cli' &&
    tid &&
    run.task_id === tid &&
    run.result_task_id &&
    run.result_task_id !== tid
  ) {
    return false;
  }
  if (run.synced_to_task) return false;
  return true;
}

export function useRemote({
  API_BASE, auth, chatDrawer, fetchTasks, getJson, meta, openChatDrawer, tasks, getAuthToken,
  getDrawerSeq
}) {
  const { computed, reactive, watch } = Vue;

  // ==================== 远程执行（反连设备状态、WebSocket 流式接收、续聊与新建） ====================
  const remote = reactive({
    connected: false,
    devices: [],
    runsById: {},
  });

  const drawerContinue = reactive({
    device_name: '',
    workspace_path: '',
    prompt: '',
    model: 'gemini-4-neon',
    effort: 'high',
    permission_mode: 'auto',
    goalMode: false,
    notifyOnComplete: false,
    submitting: false,
    aborting: false,
    activeRunId: '',
    pendingDeriveRunId: '',
    syncRefreshingRunId: '',
    showRederiveForm: false,
  });
  const remoteNew = reactive({
    visible: false,
    device_name: '',
    source: 'antigravity',
    workspace_path: '',
    model: 'gemini-4-neon',
    effort: 'high',
    permission_mode: 'auto',
    goalMode: false,
    notifyOnComplete: false,
    prompt: '',
    submitting: false,
    activeRunId: '',
    pendingNewRunId: '',
  });
  const drawerContinueModelOptions = computed(() =>
    buildRemoteModelOptions(chatDrawer.task.source, drawerContinue.model)
  );
  const drawerContinueSupportsEffort = computed(() => sourceSupportsEffort(chatDrawer.task.source));
  const drawerContinueEffortOptions = computed(() =>
    buildRemoteEffortOptions(chatDrawer.task.source, drawerContinue.model, drawerContinue.effort)
  );
  const remoteNewModelOptions = computed(() =>
    buildRemoteModelOptions(remoteNew.source, remoteNew.model)
  );
  const remoteNewSupportsEffort = computed(() => sourceSupportsEffort(remoteNew.source));
  const remoteNewEffortOptions = computed(() =>
    buildRemoteEffortOptions(remoteNew.source, remoteNew.model, remoteNew.effort)
  );
  const onDrawerContinueModelChange = () => syncEffortForModel(drawerContinue, chatDrawer.task.source);
  const onRemoteNewModelChange = () => syncEffortForModel(remoteNew, remoteNew.source);

  const voice = useVoiceInput({ API_BASE, chatDrawer, getJson, remoteNew });
  const { resetVoiceState } = voice;

  let remoteWs = null;
  let remoteWsPingTimer = null;
  let remoteWsReconnectTimer = null;
  let remoteWsBackoff = 1500;

  const REMOTE_TERMINAL_STATUSES = new Set(['completed', 'failed', 'aborted']);

  const upsertRemoteRun = (run) => {
    if (!run || !run.id) return;
    const prev = remote.runsById[run.id];
    if (!prev) {
      remote.runsById[run.id] = {
        ...run,
        steps: Array.isArray(run.steps) ? run.steps : [],
        output_text: typeof run.output_text === 'string' ? run.output_text : '',
        synced_to_task: Boolean(run.synced_to_task),
      };
      return;
    }
    const prevSeq = Number(prev.last_seq || 0);
    const nextSeq = Number(run.last_seq || 0);
    const prevTerminal = REMOTE_TERMINAL_STATUSES.has(prev.status);
    const nextTerminal = REMOTE_TERMINAL_STATUSES.has(run.status);
    const isStale = (prevTerminal && !nextTerminal) || (nextSeq < prevSeq && (prevTerminal || !nextTerminal));
    const merged = isStale
      ? {
          ...run,
          ...prev,
          result_task_id: prev.result_task_id || run.result_task_id || null,
          result_session_id: prev.result_session_id || run.result_session_id || null,
          synced_to_task: Boolean(prev.synced_to_task || (run.synced_to_task && !prev.error_message)),
        }
      : {
          ...prev,
          ...run,
          result_task_id: run.result_task_id || prev.result_task_id || null,
          result_session_id: run.result_session_id || prev.result_session_id || null,
          synced_to_task: run.synced_to_task !== undefined ? Boolean(run.synced_to_task) : Boolean(prev.synced_to_task),
          last_seq: Math.max(prevSeq, nextSeq),
          steps: Array.isArray(run.steps) && (run.steps.length >= (prev.steps || []).length || nextSeq >= prevSeq)
            ? run.steps
            : (prev.steps || []),
          output_text: typeof run.output_text === 'string' && (run.output_text.length >= (prev.output_text || '').length || nextSeq >= prevSeq)
            ? run.output_text
            : (prev.output_text || ''),
        };
    remote.runsById[run.id] = merged;
  };

  const fetchRemoteDevices = async () => {
    if (!auth.user) return;
    try {
      const data = await getJson(`${API_BASE}/remote/devices`);
      remote.devices = data.devices || [];
    } catch (e) { /* 静默降级 */ }
  };

  const loadTaskRemoteRuns = async (taskId, expectedSeq) => {
    if (!taskId || !auth.user) return;
    try {
      const data = await getJson(`${API_BASE}/remote/runs?task_id=${taskId}&limit=5`);
      const list = data.runs || [];
      list.forEach(upsertRemoteRun);
      if (expectedSeq !== undefined && expectedSeq !== getDrawerSeq()) return;
      if (!chatDrawer.task || chatDrawer.task.id !== taskId) return;
      const active = list.find((r) => r.status === 'queued' || r.status === 'running') || list[0];
      drawerContinue.activeRunId = active ? active.id : '';
      if (
        active &&
        remoteWs &&
        remoteWs.readyState === WebSocket.OPEN &&
        (!REMOTE_TERMINAL_STATUSES.has(active.status) || (active.status === 'completed' && !active.synced_to_task && !active.error_message))
      ) {
        const live = remote.runsById[active.id] || active;
        remoteWs.send(JSON.stringify({ type: 'subscribe', run_id: active.id, after_seq: live.last_seq || 0 }));
      }
    } catch (e) { /* 忽略 */ }
  };

  const disconnectRemoteWs = () => {
    clearInterval(remoteWsPingTimer);
    remoteWsPingTimer = null;
    clearTimeout(remoteWsReconnectTimer);
    remoteWsReconnectTimer = null;
    if (remoteWs) {
      try { remoteWs.onclose = null; remoteWs.close(); } catch (e) {}
      remoteWs = null;
    }
    remote.connected = false;
  };

  const isDrawerRunMatch = (run) => Boolean(
    run &&
    chatDrawer.visible &&
    chatDrawer.task &&
    chatDrawer.task.id &&
    (run.task_id === chatDrawer.task.id || run.result_task_id === chatDrawer.task.id || drawerContinue.activeRunId === run.id)
  );

  const refreshDrawerForSyncedRun = (run, { showCompactToast = false } = {}) => {
    if (!isDrawerRunMatch(run)) return;
    const rid = run.id;
    const willHide = Boolean(run.status === 'completed' && run.synced_to_task && !run.error_message);
    if (willHide) {
      drawerContinue.syncRefreshingRunId = rid;
    }
    Promise.resolve(openChatDrawer(chatDrawer.task, { silent: true })).then((ok) => {
      if (willHide && drawerContinue.syncRefreshingRunId === rid && ok !== false) {
        drawerContinue.syncRefreshingRunId = '';
      }
    });
    if (willHide && showCompactToast && isPureCompactRun(run)) {
      ElementPlus.ElMessage.success('上下文压缩完成');
    }
  };

  const clearPendingHandoff = (runId) => {
    if (!runId) return;
    if (drawerContinue.pendingDeriveRunId === runId) drawerContinue.pendingDeriveRunId = '';
    if (remoteNew.pendingNewRunId === runId) remoteNew.pendingNewRunId = '';
    if (drawerContinue.syncRefreshingRunId === runId) drawerContinue.syncRefreshingRunId = '';
  };

  const connectRemoteWs = () => {
    if (!getAuthToken() || !auth.user) return;
    disconnectRemoteWs();
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${proto}//${window.location.host}${API_BASE}/remote/ws`;
    let ws;
    try {
      ws = new WebSocket(wsUrl);
    } catch (e) {
      fetchRemoteDevices();
      return;
    }
    remoteWs = ws;
    ws.onopen = () => {
      remoteWsBackoff = 1500;
      ws.send(JSON.stringify({ type: 'auth', token: getAuthToken() }));
      remoteWsPingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          try { ws.send(JSON.stringify({ type: 'ping' })); } catch (e) {}
        }
      }, 20000);
    };
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'hello') {
        remote.connected = true;
        remote.devices = msg.devices || [];
        const activeIds = new Set();
        (msg.active_runs || []).forEach((run) => {
          activeIds.add(run.id);
          const prevRun = remote.runsById[run.id];
          const prevTargetId = prevRun ? prevRun.result_task_id : null;
          upsertRemoteRun(run);
          const curSnap = remote.runsById[run.id];
          if (curSnap && prevRun && prevRun.action === 'continue' && curSnap.action === 'derive_cli' &&
              chatDrawer.visible && chatDrawer.task && chatDrawer.task.id === curSnap.task_id) {
            if (!curSnap.result_task_id) drawerContinue.pendingDeriveRunId = curSnap.id;
            if (chatDrawer.task.status === 'running') chatDrawer.task.status = 'completed';
          }
          if (curSnap && curSnap.result_task_id) {
            tryAutoJumpRun(curSnap, { newlyBound: !prevTargetId });
          }
        });
        // 断线期间可能已有任务结束或完成绑定，对仍在追踪且不在 active_runs 中的任务补拉快照
        const trackedIds = new Set(
          [drawerContinue.activeRunId, drawerContinue.pendingDeriveRunId, remoteNew.activeRunId, remoteNew.pendingNewRunId]
            .filter(Boolean)
        );
        trackedIds.forEach((rid) => {
          if (activeIds.has(rid)) return;
          const live = remote.runsById[rid];
          const needsSyncCheck = !live || !REMOTE_TERMINAL_STATUSES.has(live.status) ||
            (live.status === 'completed' && !live.synced_to_task && !live.error_message) ||
            rid === drawerContinue.pendingDeriveRunId ||
            rid === remoteNew.pendingNewRunId;
          if (needsSyncCheck && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'subscribe', run_id: rid, after_seq: (live && live.last_seq) || 0 }));
          }
        });
      } else if (msg.type === 'devices_update') {
        remote.devices = msg.devices || [];
      } else if (msg.type === 'run_created' && msg.run) {
        upsertRemoteRun(msg.run);
      } else if (msg.type === 'run_snapshot' && msg.run) {
        const prev = remote.runsById[msg.run.id];
        const prevTargetId = prev ? prev.result_task_id : null;
        const prevSynced = Boolean(prev && prev.synced_to_task);
        const prevTerminal = Boolean(prev && REMOTE_TERMINAL_STATUSES.has(prev.status));
        if (msg.run.status === 'completed' && msg.run.synced_to_task && !msg.run.error_message && !prevSynced && isDrawerRunMatch(msg.run)) {
          drawerContinue.syncRefreshingRunId = msg.run.id;
        }
        upsertRemoteRun(msg.run);
        const curSnap = remote.runsById[msg.run.id];
        if (curSnap && prev && prev.action === 'continue' && curSnap.action === 'derive_cli' &&
            chatDrawer.visible && chatDrawer.task && chatDrawer.task.id === curSnap.task_id) {
          if (!curSnap.result_task_id && !REMOTE_TERMINAL_STATUSES.has(curSnap.status)) {
            drawerContinue.pendingDeriveRunId = curSnap.id;
          }
          if (chatDrawer.task.status === 'running') chatDrawer.task.status = 'completed';
        }
        if (curSnap && (curSnap.status === 'failed' || curSnap.status === 'aborted')) {
          clearPendingHandoff(curSnap.id);
        }
        const autoJumped = curSnap && curSnap.result_task_id
          ? tryAutoJumpRun(curSnap, { newlyBound: !prevTargetId })
          : false;
        if (!autoJumped && curSnap && ((!prevTerminal && REMOTE_TERMINAL_STATUSES.has(curSnap.status)) || (!prevSynced && curSnap.synced_to_task))) {
          fetchTasks({ silent: true });
          refreshDrawerForSyncedRun(curSnap, { showCompactToast: !prevSynced && Boolean(curSnap.synced_to_task) });
        }
      } else if (msg.type === 'run_event') {
        const rid = msg.run_id;
        if (!rid) return;
        const prev = remote.runsById[rid];
        if (prev && msg.event !== 'task_bound') {
          if (msg.seq && Number(msg.seq) <= Number(prev.last_seq || 0)) return;
          if (REMOTE_TERMINAL_STATUSES.has(prev.status) && msg.status && !REMOTE_TERMINAL_STATUSES.has(msg.status)) return;
        }
        const prevTargetId = prev ? prev.result_task_id : null;
        const prevSynced = Boolean(prev && prev.synced_to_task);
        if (msg.event === 'task_synced' && msg.run && msg.run.synced_to_task && !msg.run.error_message && isDrawerRunMatch(msg.run)) {
          drawerContinue.syncRefreshingRunId = rid;
        }
        if (msg.run) upsertRemoteRun(msg.run);
        const cur = remote.runsById[rid] || { id: rid, status: msg.status || 'running', output_text: '', steps: [], synced_to_task: false };
        if (msg.status) cur.status = msg.status;
        if (msg.task_id) cur.task_id = msg.task_id;
        if (msg.result_task_id) cur.result_task_id = msg.result_task_id;
        if (msg.session_id) cur.result_session_id = msg.session_id;
        if (msg.event === 'text_delta' && msg.text) {
          cur.output_text = (cur.output_text || '') + msg.text;
        } else if (msg.event === 'text_replace') {
          cur.output_text = msg.text || '';
        } else if (msg.event === 'tool_step' && msg.title) {
          const nextStep = {
            step_id: msg.step_id || '',
            kind: msg.kind || 'tool',
            title: msg.title,
            detail: msg.detail || '',
            status: msg.step_status || 'running',
          };
          const list = [...(cur.steps || [])];
          const hit = nextStep.step_id ? list.findIndex((s) => s.step_id === nextStep.step_id) : -1;
          if (hit >= 0) {
            list[hit] = { ...list[hit], ...nextStep, detail: nextStep.detail || list[hit].detail };
          } else {
            list.push(nextStep);
          }
          cur.steps = list;
        } else if ((msg.event === 'failed' || msg.event === 'aborted') && msg.error) {
          cur.error_message = msg.error;
        }
        if (msg.seq) cur.last_seq = msg.seq;
        remote.runsById[rid] = { ...cur };

        if (msg.event === 'forked') {
          if (chatDrawer.visible && chatDrawer.task && chatDrawer.task.id && cur.task_id === chatDrawer.task.id) {
            drawerContinue.pendingDeriveRunId = rid;
            if (chatDrawer.task.status === 'running') chatDrawer.task.status = 'completed';
            if (chatDrawer.task.notify_on_complete) chatDrawer.task.notify_on_complete = false;
            const inList = tasks.value.find((t) => t.id === chatDrawer.task.id);
            if (inList) {
              if (inList.status === 'running') inList.status = 'completed';
              if (inList.notify_on_complete) inList.notify_on_complete = false;
            }
          }
          fetchTasks({ silent: true });
        }

        if (msg.event === 'failed' || msg.event === 'aborted') {
          clearPendingHandoff(rid);
        }

        const newlyBound = Boolean(!prevTargetId && cur.result_task_id);
        const autoJumped = cur.result_task_id ? tryAutoJumpRun(cur, { newlyBound }) : false;
        if (!autoJumped && (msg.event === 'task_bound' || (msg.event === 'session' && cur.result_task_id))) {
          fetchTasks({ silent: true });
        }
        if (!autoJumped && (msg.event === 'task_synced' || msg.event === 'completed' || msg.event === 'failed' || msg.event === 'aborted')) {
          fetchTasks({ silent: true });
          refreshDrawerForSyncedRun(cur, { showCompactToast: msg.event === 'task_synced' && !prevSynced });
        }
      }
    };
    ws.onclose = () => {
      clearInterval(remoteWsPingTimer);
      remoteWsPingTimer = null;
      remote.connected = false;
      if (remoteWs === ws) remoteWs = null;
      if (auth.user && getAuthToken()) {
        remoteWsReconnectTimer = setTimeout(() => {
          remoteWsBackoff = Math.min(remoteWsBackoff * 1.8, 15000);
          connectRemoteWs();
        }, remoteWsBackoff);
      }
    };
    ws.onerror = () => { /* 交由 onclose 统一重连 */ };
  };

  const remoteDevicesTooltip = computed(() => {
    if (!remote.devices.length) return '暂无在线本机 Worker，点击查看启动方式';
    return remote.devices.map((d) => {
      const tools = (d.tools || []).filter((t) => t.available).map((t) => t.source).join(', ');
      return `${d.device_name}: ${tools || '无可用CLI'}`;
    }).join(' | ');
  });

  const drawerSelectedDevice = computed(() => {
    const targetName = (drawerContinue.device_name || chatDrawer.task.device_name || '').trim().toLowerCase();
    if (!targetName) return remote.devices[0] || null;
    return remote.devices.find((d) => d.device_name.toLowerCase() === targetName) || null;
  });

  const drawerRemoteStatus = computed(() => {
    const t = chatDrawer.task || {};
    const dev = drawerSelectedDevice.value;
    const wantedName = drawerContinue.device_name || t.device_name || '';
    const src = (t.source || '').toLowerCase();
    const deriveCli = src === 'antigravity' && t.client_kind !== 'antigravity-cli';
    if (!dev) {
      return {
        online: false,
        deriveCli,
        deviceName: wantedName,
        reason: wantedName
          ? `来源设备 ${wantedName} 当前未在线（请在该机运行 python3 scripts/remote_worker.py）`
          : '暂无在线设备，请先在主力机启动 remote_worker.py',
      };
    }
    const hasTool = (dev.tools || []).some((x) => x.source === src && x.available);
    if (!hasTool) {
      return {
        online: false,
        deriveCli,
        deviceName: dev.device_name,
        reason: `设备 ${dev.device_name} 在线，但未检测到 ${sourceLabel(src)} CLI`,
      };
    }
    return { online: true, deriveCli, deviceName: dev.device_name, reason: '' };
  });

  const activeDrawerRemoteRun = computed(() => {
    const tid = chatDrawer.task && chatDrawer.task.id;
    if (drawerContinue.activeRunId && remote.runsById[drawerContinue.activeRunId]) {
      const r = remote.runsById[drawerContinue.activeRunId];
      if (!tid || (!r.task_id && !r.result_task_id) || r.task_id === tid || r.result_task_id === tid ||
          r.target_session_id === (chatDrawer.task.raw_session_id || chatDrawer.task.session_id)) {
        return r;
      }
    }
    if (!tid) return null;
    const matched = Object.values(remote.runsById)
      .filter((r) => r.task_id === tid || r.result_task_id === tid)
      .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
    return matched[0] || null;
  });

  const visibleDrawerRemoteRun = computed(() => {
    const r = activeDrawerRemoteRun.value;
    return shouldShowDrawerRemoteRun(r, chatDrawer.task, drawerContinue.syncRefreshingRunId) ? r : null;
  });

  const isDrawerRemoteBusy = computed(() => {
    const r = activeDrawerRemoteRun.value;
    return Boolean(r && (r.status === 'queued' || r.status === 'running'));
  });

  const isDeriveHandoffWaiting = computed(() => {
    const tid = chatDrawer.task && chatDrawer.task.id;
    if (!tid) return false;
    if (drawerContinue.pendingDeriveRunId) {
      const pending = remote.runsById[drawerContinue.pendingDeriveRunId];
      if (pending && pending.action === 'derive_cli' && pending.task_id === tid &&
          (!pending.result_task_id || pending.result_task_id === tid) &&
          (pending.status === 'queued' || pending.status === 'running')) {
        return true;
      }
    }
    const r = activeDrawerRemoteRun.value;
    return Boolean(
      drawerRemoteStatus.value.deriveCli &&
      r &&
      r.action === 'derive_cli' &&
      r.task_id === tid &&
      (!r.result_task_id || r.result_task_id === tid) &&
      (r.status === 'queued' || r.status === 'running')
    );
  });

  const derivedTargetTaskId = computed(() => {
    const tid = chatDrawer.task && chatDrawer.task.id;
    if (!tid || !drawerRemoteStatus.value.deriveCli) return 0;
    const r = activeDrawerRemoteRun.value;
    if (r && r.action === 'derive_cli' && r.task_id === tid && r.result_task_id && r.result_task_id !== tid) {
      return r.result_task_id;
    }
    const hit = Object.values(remote.runsById)
      .filter((x) => x.action === 'derive_cli' && x.task_id === tid && x.result_task_id && x.result_task_id !== tid)
      .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')))[0];
    return hit ? hit.result_task_id : 0;
  });

  watch(
    () => !isDeriveHandoffWaiting.value && (!derivedTargetTaskId.value || drawerContinue.showRederiveForm),
    (visible) => {
      if (!visible) resetVoiceState('drawer');
    }
  );

  watch(
    () => remoteNew.visible,
    (visible) => {
      if (!visible) remoteNew.pendingNewRunId = '';
    }
  );

  const tryAutoJumpDerivedRun = (run, opts) => {
    if (!run || run.action !== 'derive_cli') return false;
    const targetId = run.result_task_id;
    const curTid = chatDrawer.task && chatDrawer.task.id;
    if (!targetId || !chatDrawer.visible || !curTid || targetId === curTid) return false;
    const newlyBound = Boolean(opts && opts.newlyBound);
    const isTracked = drawerContinue.pendingDeriveRunId === run.id ||
      (newlyBound && run.task_id === curTid && (
        run.status === 'queued' || run.status === 'running' || drawerContinue.activeRunId === run.id
      ));
    if (!isTracked) return false;
    drawerContinue.pendingDeriveRunId = '';
    drawerContinue.activeRunId = run.id;
    const isCodexFork = String(run.source || '').toLowerCase() === 'codex';
    ElementPlus.ElMessage.success(isCodexFork ? '原会话被桌面端占用，已自动分叉至新会话' : '已切换至派生 CLI 会话');
    fetchTasks({ silent: true });
    openChatDrawer({
      id: targetId,
      source: run.source || (chatDrawer.task && chatDrawer.task.source) || 'antigravity',
      device_name: run.device_name || (chatDrawer.task && chatDrawer.task.device_name) || '',
      client_kind: run.client_kind || (isCodexFork ? 'codex' : 'antigravity-cli'),
      workspace_path: run.workspace_path || (chatDrawer.task && chatDrawer.task.workspace_path) || '',
      last_model: run.model || '',
      reasoning_effort: run.effort || '',
      status: run.status === 'completed' ? 'completed' : 'running',
      notify_on_complete: Boolean(run.notify_on_complete),
      task_name: isCodexFork ? '正在打开分叉新会话…' : '正在打开派生 CLI 会话…',
    });
    return true;
  };

  const tryAutoJumpNewRun = (run) => {
    if (!run || run.action !== 'new') return false;
    const targetId = run.result_task_id;
    if (!targetId || !remoteNew.visible || remoteNew.pendingNewRunId !== run.id) return false;
    remoteNew.pendingNewRunId = '';
    remoteNew.visible = false;
    drawerContinue.activeRunId = run.id;
    ElementPlus.ElMessage.success('已打开新建会话');
    fetchTasks({ silent: true });
    openChatDrawer({
      id: targetId,
      source: run.source || remoteNew.source || 'antigravity',
      device_name: run.device_name || remoteNew.device_name || '',
      client_kind: run.client_kind || '',
      workspace_path: run.workspace_path || remoteNew.workspace_path || '',
      last_model: run.model || '',
      reasoning_effort: run.effort || '',
      status: run.status === 'completed' ? 'completed' : 'running',
      notify_on_complete: Boolean(run.notify_on_complete),
      task_name: '正在打开新建会话…',
    });
    return true;
  };

  const tryAutoJumpRun = (run, opts) => {
    if (!run) return false;
    if (run.action === 'derive_cli') return tryAutoJumpDerivedRun(run, opts);
    if (run.action === 'new') return tryAutoJumpNewRun(run);
    return false;
  };

  const clientKindLabel = (kind) => ({
    'antigravity-app': 'Antigravity 桌面端',
    'antigravity-cli': 'Antigravity CLI',
    'codex': 'Codex',
    'claude-cli': 'Claude Code',
    'grok-cli': 'Grok CLI',
  }[kind] || kind);

  const remoteRunStatusLabel = (st) => ({
    queued: '排队中',
    running: '远程执行中',
    completed: '已完成',
    failed: '执行失败',
    aborted: '已停止',
  }[st] || st);

  const remoteRunStatusClass = (st) => {
    if (st === 'completed') return 'ok';
    if (st === 'failed' || st === 'aborted') return 'err';
    return 'warn';
  };

  const drawerContinueSubmitLabel = computed(() => {
    const isGoal = chatDrawer.task.source === 'antigravity' && drawerContinue.goalMode;
    if (drawerRemoteStatus.value.deriveCli) return isGoal ? '以 /goal 派生续跑' : '派生 CLI 续跑';
    return isGoal ? '以 /goal 续跑' : '发送续聊';
  });

  const dispatchDrawerContinue = async (slashCommand) => {
    const text = drawerContinue.prompt.trim();
    if (!chatDrawer.task.id || drawerContinue.submitting) return;
    if (slashCommand !== 'compact' && !text) return;
    drawerContinue.submitting = true;
    try {
      const isCompactOnly = slashCommand === 'compact';
      const sendEffort = !isCompactOnly && drawerContinueEffortOptions.value.length > 0;
      const payload = {
        prompt: text,
        action: 'auto',
        slash_command: slashCommand || undefined,
        device_name: drawerRemoteStatus.value.deviceName || undefined,
        workspace_path: (drawerContinue.workspace_path || chatDrawer.task.workspace_path || '').trim() || undefined,
        model: isCompactOnly ? undefined : ((drawerContinue.model || '').trim() || undefined),
        effort: sendEffort ? ((drawerContinue.effort || '').trim() || undefined) : undefined,
        permission_mode: drawerContinue.permission_mode,
        notify_on_complete: Boolean(meta.bark_enabled && drawerContinue.notifyOnComplete),
      };
      const run = await getJson(`${API_BASE}/tasks/${chatDrawer.task.id}/remote/continue`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      upsertRemoteRun(run);
      drawerContinue.activeRunId = run.id;
      drawerContinue.prompt = '';
      if (!isCompactOnly) resetVoiceState('drawer');
      if (run.action === 'derive_cli') {
        drawerContinue.pendingDeriveRunId = run.id;
        drawerContinue.showRederiveForm = false;
        if (tryAutoJumpDerivedRun(run)) return;
      } else if (run.action === 'continue') {
        chatDrawer.task.status = 'running';
        chatDrawer.task.notify_on_complete = Boolean(run.notify_on_complete);
        drawerContinue.notifyOnComplete = Boolean(run.notify_on_complete);
        const inList = tasks.value.find((t) => t.id === chatDrawer.task.id);
        if (inList) inList.notify_on_complete = Boolean(run.notify_on_complete);
      }
      const okMsg = slashCommand === 'compact'
        ? '已下发 /compact 上下文压缩'
        : (slashCommand === 'goal' ? '已下发 /goal 长任务' : (run.action === 'derive_cli' ? '已下发派生 CLI 任务，新会话上报后自动切换' : '已下发远程续聊任务'));
      ElementPlus.ElMessage.success(okMsg);
      fetchTasks({ silent: true });
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '下发远程续聊失败');
    } finally {
      drawerContinue.submitting = false;
    }
  };

  const submitRemoteContinue = () => {
    const slash = chatDrawer.task.source === 'antigravity' && drawerContinue.goalMode ? 'goal' : null;
    return dispatchDrawerContinue(slash);
  };

  const submitRemoteCompact = () => dispatchDrawerContinue('compact');

  const onContinueKeydown = (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      submitRemoteContinue();
    }
  };

  const abortRemoteRun = async (runId) => {
    if (!runId) return;
    drawerContinue.aborting = true;
    try {
      const run = await getJson(`${API_BASE}/remote/runs/${runId}/abort`, { method: 'POST' });
      upsertRemoteRun(run);
      if (run.status === 'aborted') {
        clearPendingHandoff(runId);
      }
      ElementPlus.ElMessage.info('已发送停止指令');
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '停止失败');
    } finally {
      drawerContinue.aborting = false;
    }
  };

  const jumpToSyncedTask = (taskId) => {
    if (!taskId) return;
    openChatDrawer({ id: taskId });
  };

  const remoteNewSelectedDevice = computed(() =>
    remote.devices.find((d) => d.device_name === remoteNew.device_name) || remote.devices[0] || null
  );
  const remoteNewAvailableTools = computed(() =>
    (remoteNewSelectedDevice.value && remoteNewSelectedDevice.value.tools || []).filter((t) => t.available)
  );
  const activeRemoteNewRun = computed(() =>
    remoteNew.activeRunId ? remote.runsById[remoteNew.activeRunId] || null : null
  );
  const isNewRunHandoffWaiting = computed(() => {
    if (!remoteNew.visible || !remoteNew.pendingNewRunId) return false;
    const pending = remote.runsById[remoteNew.pendingNewRunId];
    return Boolean(
      pending &&
      pending.action === 'new' &&
      !pending.result_task_id &&
      (pending.status === 'queued' || pending.status === 'running')
    );
  });

  const onRemoteNewSourceChange = () => {
    applyRemoteModelDefaults(remoteNew, remoteNew.source);
    if (remoteNew.source !== 'antigravity') remoteNew.goalMode = false;
  };

  const onRemoteNewDeviceChange = () => {
    const dev = remoteNewSelectedDevice.value;
    if (!dev) return;
    const avail = (dev.tools || []).filter((t) => t.available);
    if (avail.length && !avail.some((t) => t.source === remoteNew.source)) {
      remoteNew.source = avail[0].source;
      onRemoteNewSourceChange();
    }
    if (!remoteNew.workspace_path && dev.workspace_roots && dev.workspace_roots.length) {
      remoteNew.workspace_path = dev.workspace_roots[0];
    }
    if (remoteNew.permission_mode === 'bypass' && !dev.allow_bypass_permissions) {
      remoteNew.permission_mode = 'auto';
    }
  };

  const syncRemoteNewDeviceSelection = () => {
    if (!remote.devices.length) return;
    if (!remoteNew.device_name || !remote.devices.some((d) => d.device_name === remoteNew.device_name)) {
      remoteNew.device_name = remote.devices[0].device_name;
    }
    onRemoteNewDeviceChange();
  };

  const openRemoteNewDialog = async () => {
    remoteNew.visible = true;
    remoteNew.notifyOnComplete = false;
    remoteNew.pendingNewRunId = '';
    if (remoteNew.activeRunId) {
      const prev = remote.runsById[remoteNew.activeRunId];
      if (!prev || (prev.status === 'completed' && !prev.error_message && (prev.synced_to_task || prev.result_task_id))) {
        remoteNew.activeRunId = '';
      }
    }
    if (!remote.devices.length) {
      await fetchRemoteDevices();
    } else {
      fetchRemoteDevices().then(() => {
        if (remoteNew.visible) syncRemoteNewDeviceSelection();
      });
    }
    syncRemoteNewDeviceSelection();
  };

  const submitRemoteNew = async () => {
    if (remoteNew.submitting || !remoteNew.prompt.trim()) return;
    remoteNew.submitting = true;
    try {
      const sendEffort = remoteNewEffortOptions.value.length > 0;
      const run = await getJson(`${API_BASE}/remote/runs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          device_name: remoteNew.device_name,
          source: remoteNew.source,
          workspace_path: remoteNew.workspace_path.trim(),
          model: (remoteNew.model || '').trim() || undefined,
          effort: sendEffort ? ((remoteNew.effort || '').trim() || undefined) : undefined,
          permission_mode: remoteNew.permission_mode,
          slash_command: remoteNew.source === 'antigravity' && remoteNew.goalMode ? 'goal' : undefined,
          notify_on_complete: Boolean(meta.bark_enabled && remoteNew.notifyOnComplete),
          prompt: remoteNew.prompt.trim(),
        }),
      });
      upsertRemoteRun(run);
      remoteNew.activeRunId = run.id;
      remoteNew.pendingNewRunId = run.id;
      remoteNew.prompt = '';
      resetVoiceState('new');
      if (tryAutoJumpNewRun(run)) return;
      ElementPlus.ElMessage.success(`已向 ${run.device_name} 下发新任务，新会话建立后自动打开`);
    } catch (e) {
      if (e && e.status !== 401) ElementPlus.ElMessage.error(e.detail || '远程发起失败');
    } finally {
      remoteNew.submitting = false;
    }
  };

  const onRemoteNewKeydown = (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      submitRemoteNew();
    }
  };

  const openTaskFromRemoteNew = (taskId) => {
    remoteNew.visible = false;
    openChatDrawer({ id: taskId });
  };

  return {
    ...voice, remote, drawerContinue, remoteNew, remoteDevicesTooltip, drawerSelectedDevice,
    drawerRemoteStatus, activeDrawerRemoteRun, visibleDrawerRemoteRun, isDrawerRemoteBusy,
    isDeriveHandoffWaiting, derivedTargetTaskId, remoteNewSelectedDevice, remoteNewAvailableTools,
    activeRemoteNewRun, isNewRunHandoffWaiting,
    clientKindLabel, remoteRunStatusLabel, remoteRunStatusClass, submitRemoteContinue,
    submitRemoteCompact, drawerContinueSubmitLabel, onContinueKeydown, abortRemoteRun,
    jumpToSyncedTask, openRemoteNewDialog, onRemoteNewDeviceChange, onRemoteNewSourceChange,
    submitRemoteNew, onRemoteNewKeydown, openTaskFromRemoteNew, drawerContinueModelOptions,
    drawerContinueSupportsEffort, drawerContinueEffortOptions, onDrawerContinueModelChange,
    remoteNewModelOptions, remoteNewSupportsEffort, remoteNewEffortOptions, onRemoteNewModelChange,
    connectRemoteWs, disconnectRemoteWs, fetchRemoteDevices, loadTaskRemoteRuns
  };
}
