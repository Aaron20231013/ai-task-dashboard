export const VOICE_SILENCE_AUTO_STOP_MS = 1800;

// 自适应静音停顿检测器（纯状态机，便于单测）：检测到开口说话后连续静音达 silenceMs 时触发自动停录转写
export function createSilenceDetector({
  silenceMs = VOICE_SILENCE_AUTO_STOP_MS,
  minSpeechMs = 260,
  baseThreshold = 0.015,
  maxThreshold = 0.055,
  noiseMultiplier = 2.4,
  speechDecayRate = 0.5,
} = {}) {
  let noiseFloor = baseThreshold / noiseMultiplier;
  let lastTs = null;
  let speechAccumMs = 0;
  let hasSpeech = false;
  let silenceAccumMs = 0;
  let stopped = false;

  return {
    feed(rms, nowMs) {
      const level = Math.max(0, Number(rms) || 0);
      const dt = lastTs === null ? 0 : Math.max(0, Math.min(250, nowMs - lastTs));
      lastTs = nowMs;

      const threshold = Math.max(baseThreshold, Math.min(maxThreshold, noiseFloor * noiseMultiplier));
      const speaking = level >= threshold;

      if (speaking) {
        speechAccumMs += dt;
        if (speechAccumMs >= minSpeechMs) {
          hasSpeech = true;
        }
        silenceAccumMs = 0;
      } else {
        if (level < maxThreshold * 0.65) {
          const alpha = dt > 0 ? Math.min(0.18, dt / 600) : 0.08;
          noiseFloor = noiseFloor * (1 - alpha) + level * alpha;
        }
        if (hasSpeech) {
          silenceAccumMs += dt;
        } else if (speechAccumMs > 0 && dt > 0) {
          speechAccumMs = Math.max(0, speechAccumMs - dt * speechDecayRate);
        }
      }

      const shouldStop = Boolean(!stopped && hasSpeech && silenceAccumMs >= silenceMs);
      if (shouldStop) stopped = true;
      const silenceProgress = hasSpeech && silenceAccumMs >= 450
        ? Math.min(100, Math.round(((silenceAccumMs - 450) / Math.max(1, silenceMs - 450)) * 100))
        : 0;
      const inputLevel = Math.min(100, Math.round((level / Math.max(0.08, threshold * 3.5)) * 100));

      return {
        speaking,
        hasSpeech,
        silenceMs: silenceAccumMs,
        silenceProgress,
        inputLevel,
        threshold,
        shouldStop,
      };
    },
  };
}

export function useVoiceInput({ API_BASE, chatDrawer, getJson, remoteNew }) {
  const { computed, reactive, watch } = Vue;

  // 简化语音输入（静音停顿自动转写 → 点 1 次确认自动纠错入输入框 → 点 1 次发送）
  const voiceSupported = computed(() =>
    typeof window !== 'undefined'
    && typeof navigator !== 'undefined'
    && Boolean(navigator.mediaDevices && typeof navigator.mediaDevices.getUserMedia === 'function')
    && typeof MediaRecorder !== 'undefined'
  );
  const makeVoiceState = () => reactive({
    phase: 'idle', // idle | recording_draft | recording_correction | transcribing | draft | confirming
    draftText: '',
    corrections: [],
    durationSec: 0,
    lastModel: '',
    includeContext: true,
    vadActive: false,
    hasSpeech: false,
    silenceProgress: 0,
    inputLevel: 0,
    autoStopped: false,
    error: '',
  });
  const voiceDrawer = makeVoiceState();
  const voiceNew = makeVoiceState();
  const voiceStates = { drawer: voiceDrawer, new: voiceNew };
  const VOICE_MAX_DURATION_SEC = 180;
  const VOICE_MAX_AUDIO_BYTES = 15 * 1024 * 1024;
  const VOICE_MAX_CORRECTIONS = 12;
  const VOICE_VAD_POLL_MS = 60;
  const makeRuntime = () => ({
    recorder: null,
    stream: null,
    chunks: [],
    timer: null,
    vadTimer: null,
    audioCtx: null,
    sourceNode: null,
    analyserNode: null,
    cancelFlag: false,
    mode: 'draft',
    mimeType: '',
    opGen: 0,
    abortCtrl: null,
    starting: false,
  });
  const voiceRecRuntime = {
    drawer: makeRuntime(),
    new: makeRuntime(),
  };
  const pickVoiceMimeType = () => {
    if (typeof MediaRecorder === 'undefined' || typeof MediaRecorder.isTypeSupported !== 'function') return '';
    const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus', 'audio/ogg'];
    return candidates.find((t) => MediaRecorder.isTypeSupported(t)) || '';
  };
  const formatVoiceDuration = (sec) => {
    const s = Math.max(0, Math.floor(sec || 0));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  };
  const cleanupVoiceVad = (key) => {
    const rt = voiceRecRuntime[key];
    const st = voiceStates[key];
    if (rt) {
      if (rt.vadTimer) { clearInterval(rt.vadTimer); rt.vadTimer = null; }
      if (rt.sourceNode) {
        try { rt.sourceNode.disconnect(); } catch (_) {}
        rt.sourceNode = null;
      }
      if (rt.analyserNode) {
        try { rt.analyserNode.disconnect(); } catch (_) {}
        rt.analyserNode = null;
      }
      if (rt.audioCtx) {
        try { rt.audioCtx.close().catch(() => {}); } catch (_) {}
        rt.audioCtx = null;
      }
    }
    if (st) {
      st.vadActive = false;
      st.hasSpeech = false;
      st.silenceProgress = 0;
      st.inputLevel = 0;
    }
  };
  const cleanupVoiceMedia = (key) => {
    const rt = voiceRecRuntime[key];
    if (!rt) return;
    if (rt.timer) { clearInterval(rt.timer); rt.timer = null; }
    cleanupVoiceVad(key);
    if (rt.stream) {
      try { rt.stream.getTracks().forEach((tr) => tr.stop()); } catch (_) {}
      rt.stream = null;
    }
    rt.recorder = null;
    rt.starting = false;
  };
  const abortVoiceRequest = (key) => {
    const rt = voiceRecRuntime[key];
    if (rt && rt.abortCtrl) {
      try { rt.abortCtrl.abort(); } catch (_) {}
      rt.abortCtrl = null;
    }
  };
  const resetVoiceState = (key) => {
    const st = voiceStates[key];
    const rt = voiceRecRuntime[key];
    if (!st || !rt) return;
    rt.opGen += 1;
    rt.cancelFlag = true;
    rt.starting = false;
    abortVoiceRequest(key);
    if (rt.recorder && rt.recorder.state !== 'inactive') {
      try { rt.recorder.stop(); } catch (_) {}
    }
    cleanupVoiceMedia(key);
    rt.chunks = [];
    st.phase = 'idle';
    st.draftText = '';
    st.corrections = [];
    st.durationSec = 0;
    st.lastModel = '';
    st.includeContext = true;
    st.autoStopped = false;
    st.error = '';
  };
  const resetAllVoiceStates = () => {
    resetVoiceState('drawer');
    resetVoiceState('new');
  };
  const focusPromptInput = (key) => {
    if (typeof document === 'undefined') return;
    const targetId = key === 'drawer' ? 'drawer-continue-prompt' : 'remote-new-prompt';
    const focusNow = () => {
      const el = document.getElementById(targetId);
      if (!el) return;
      const textarea = el.tagName === 'TEXTAREA' ? el : el.querySelector('textarea');
      if (textarea && typeof textarea.focus === 'function') {
        textarea.focus();
        if (typeof textarea.setSelectionRange === 'function') {
          const len = textarea.value.length;
          textarea.setSelectionRange(len, len);
        }
      }
    };
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(focusNow);
    } else {
      setTimeout(focusNow, 0);
    }
  };
  const setupVoiceVad = (key, stream, myGen) => {
    const st = voiceStates[key];
    const rt = voiceRecRuntime[key];
    if (!st || !rt || typeof window === 'undefined') return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (typeof AudioCtx !== 'function') {
      st.vadActive = false;
      return;
    }
    try {
      const audioCtx = new AudioCtx();
      if (audioCtx.state === 'suspended' && typeof audioCtx.resume === 'function') {
        audioCtx.resume().catch(() => {});
      }
      const sourceNode = audioCtx.createMediaStreamSource(stream);
      const analyser = audioCtx.createAnalyser();
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.2;
      sourceNode.connect(analyser);

      const useFloat = typeof analyser.getFloatTimeDomainData === 'function';
      const floatBuf = useFloat ? new Float32Array(analyser.fftSize) : null;
      const byteBuf = useFloat ? null : new Uint8Array(analyser.fftSize);
      const detector = createSilenceDetector({ silenceMs: VOICE_SILENCE_AUTO_STOP_MS });

      rt.audioCtx = audioCtx;
      rt.sourceNode = sourceNode;
      rt.analyserNode = analyser;
      st.vadActive = true;
      st.hasSpeech = false;
      st.silenceProgress = 0;
      st.inputLevel = 0;

      rt.vadTimer = setInterval(() => {
        if (rt.opGen !== myGen || !rt.recorder || rt.recorder.state !== 'recording') return;
        let sumSq = 0;
        if (useFloat && floatBuf) {
          analyser.getFloatTimeDomainData(floatBuf);
          for (let i = 0; i < floatBuf.length; i += 1) {
            sumSq += floatBuf[i] * floatBuf[i];
          }
          sumSq /= floatBuf.length;
        } else if (byteBuf) {
          analyser.getByteTimeDomainData(byteBuf);
          for (let i = 0; i < byteBuf.length; i += 1) {
            const norm = (byteBuf[i] - 128) / 128;
            sumSq += norm * norm;
          }
          sumSq /= byteBuf.length;
        }
        const rms = Math.sqrt(sumSq);
        const nowMs = typeof performance !== 'undefined' && typeof performance.now === 'function'
          ? performance.now()
          : Date.now();
        const res = detector.feed(rms, nowMs);
        st.hasSpeech = res.hasSpeech;
        st.silenceProgress = res.silenceProgress;
        st.inputLevel = res.inputLevel;
        if (res.shouldStop) {
          stopVoiceRecording(key, { auto: true });
        }
      }, VOICE_VAD_POLL_MS);
    } catch (_) {
      cleanupVoiceVad(key);
    }
  };
  const blobToBase64 = (blob) => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const res = String(reader.result || '');
      const idx = res.indexOf(',');
      resolve(idx >= 0 ? res.slice(idx + 1) : res);
    };
    reader.onerror = () => reject(new Error('读取录音数据失败'));
    reader.readAsDataURL(blob);
  });
  const acquireMicStream = async () => {
    try {
      return await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
    } catch (err) {
      if (err && (err.name === 'OverconstrainedError' || err.name === 'ConstraintNotSatisfiedError')) {
        return navigator.mediaDevices.getUserMedia({ audio: true });
      }
      throw err;
    }
  };
  const startVoiceRecording = async (key, mode) => {
    const st = voiceStates[key];
    const rt = voiceRecRuntime[key];
    if (!st || !rt || !voiceSupported.value) return;
    if (rt.starting || st.phase === 'recording_draft' || st.phase === 'recording_correction' || st.phase === 'transcribing' || st.phase === 'confirming') {
      return;
    }
    const recMode = mode === 'correction' ? 'correction' : 'draft';
    if (recMode === 'correction' && st.corrections.length >= VOICE_MAX_CORRECTIONS) {
      st.error = `最多支持 ${VOICE_MAX_CORRECTIONS} 条口头纠正，请先确认定稿或删除旧条目`;
      return;
    }
    const myGen = ++rt.opGen;
    rt.starting = true;
    st.error = '';
    st.autoStopped = false;
    let stream;
    try {
      stream = await acquireMicStream();
    } catch (err) {
      if (rt.opGen === myGen) {
        rt.starting = false;
        st.error = '无法访问麦克风，请检查浏览器权限';
        ElementPlus.ElMessage.error(st.error);
      }
      return;
    }
    // 权限授权或异步等待期间若已切换任务/关闭抽屉/重复触发，立即释放麦克风避免后台泄漏
    if (rt.opGen !== myGen) {
      try { stream.getTracks().forEach((tr) => tr.stop()); } catch (_) {}
      return;
    }
    const mimeType = pickVoiceMimeType();
    let recorder;
    try {
      recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
    } catch (err) {
      try { stream.getTracks().forEach((tr) => tr.stop()); } catch (_) {}
      rt.starting = false;
      st.error = '当前浏览器不支持录音编码格式';
      ElementPlus.ElMessage.error(st.error);
      return;
    }
    if (recMode === 'draft') {
      st.draftText = '';
      st.corrections = [];
    }
    rt.starting = false;
    rt.stream = stream;
    rt.recorder = recorder;
    rt.chunks = [];
    rt.cancelFlag = false;
    rt.mode = recMode;
    rt.mimeType = (recorder.mimeType || mimeType || '').split(';')[0].trim();

    recorder.ondataavailable = (ev) => {
      if (rt.opGen !== myGen) return;
      if (ev.data && ev.data.size > 0) rt.chunks.push(ev.data);
    };
    recorder.onerror = () => {
      if (rt.opGen !== myGen) return;
      cleanupVoiceMedia(key);
      rt.chunks = [];
      st.error = '录音意外中断，请重试';
      st.phase = st.draftText ? 'draft' : 'idle';
      st.durationSec = 0;
      if (st.phase === 'idle') ElementPlus.ElMessage.error(st.error);
    };
    recorder.onstop = async () => {
      const wasCancelled = rt.cancelFlag || rt.opGen !== myGen;
      const activeMode = rt.mode;
      const chunks = rt.chunks.slice();
      const firstChunkType = chunks.find((c) => c && c.type)?.type || '';
      const recMime = (firstChunkType || recorder.mimeType || rt.mimeType || 'audio/webm').split(';')[0].trim() || 'audio/webm';
      rt.chunks = [];
      cleanupVoiceMedia(key);
      if (wasCancelled) {
        if (rt.opGen === myGen) {
          st.phase = st.draftText ? 'draft' : 'idle';
          st.durationSec = 0;
          st.autoStopped = false;
        }
        return;
      }
      const blob = new Blob(chunks, { type: recMime });
      if (!blob.size) {
        st.error = '录音内容为空，请重试';
        st.phase = st.draftText ? 'draft' : 'idle';
        if (st.phase === 'idle') ElementPlus.ElMessage.warning(st.error);
        return;
      }
      if (blob.size > VOICE_MAX_AUDIO_BYTES) {
        st.error = '录音体积超过 15 MB 上限，请分段口述';
        st.phase = st.draftText ? 'draft' : 'idle';
        if (st.phase === 'idle') ElementPlus.ElMessage.warning(st.error);
        return;
      }
      st.phase = 'transcribing';
      const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
      rt.abortCtrl = ctrl;
      try {
        const audioBase64 = await blobToBase64(blob);
        if (rt.opGen !== myGen) return;
        const res = await getJson(`${API_BASE}/voice/draft`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          signal: ctrl ? ctrl.signal : undefined,
          body: JSON.stringify({
            audio_base64: audioBase64,
            mime_type: recMime,
            context_hint: activeMode === 'correction' ? st.draftText.slice(0, 300) : '',
          }),
        });
        if (rt.opGen !== myGen) return;
        const txt = String((res && res.text) || '').trim();
        st.lastModel = String((res && res.model) || '');
        if (!txt) {
          st.error = '未识别到有效语音，请再试一次';
          st.phase = st.draftText ? 'draft' : 'idle';
          if (st.phase === 'idle') ElementPlus.ElMessage.warning(st.error);
          return;
        }
        if (activeMode === 'correction') {
          st.corrections.push(txt);
        } else {
          st.draftText = txt;
        }
        st.phase = 'draft';
      } catch (e) {
        if (rt.opGen !== myGen || (e && (e.name === 'AbortError' || e.status === 401))) return;
        st.error = (e && (e.detail || e.message)) || '语音转写失败，请重试';
        st.phase = st.draftText ? 'draft' : 'idle';
        if (st.phase === 'idle') ElementPlus.ElMessage.error(st.error);
      } finally {
        if (rt.abortCtrl === ctrl) rt.abortCtrl = null;
      }
    };
    try {
      recorder.start();
    } catch (err) {
      cleanupVoiceMedia(key);
      rt.chunks = [];
      st.durationSec = 0;
      st.phase = st.draftText ? 'draft' : 'idle';
      st.error = '启动录音失败，请检查麦克风占用状态后重试';
      ElementPlus.ElMessage.error(st.error);
      return;
    }
    st.durationSec = 0;
    st.phase = rt.mode === 'correction' ? 'recording_correction' : 'recording_draft';
    setupVoiceVad(key, stream, myGen);
    rt.timer = setInterval(() => {
      if (rt.opGen !== myGen) return;
      st.durationSec += 1;
      if (st.durationSec >= VOICE_MAX_DURATION_SEC) {
        ElementPlus.ElMessage.info('已达 3 分钟录音上限，自动停止并转写');
        stopVoiceRecording(key, { auto: true });
      }
    }, 1000);
  };
  const stopVoiceRecording = (key, opts) => {
    const rt = voiceRecRuntime[key];
    const st = voiceStates[key];
    if (rt && rt.recorder && rt.recorder.state !== 'inactive') {
      if (st) st.autoStopped = Boolean(opts && opts.auto);
      rt.recorder.stop();
    }
  };
  const cancelVoiceRecording = (key) => {
    const st = voiceStates[key];
    const rt = voiceRecRuntime[key];
    if (!st || !rt) return;
    rt.cancelFlag = true;
    if (rt.recorder && rt.recorder.state !== 'inactive') {
      rt.recorder.stop();
    } else {
      cleanupVoiceMedia(key);
      st.phase = st.draftText ? 'draft' : 'idle';
    }
  };
  const restartVoiceRecording = (key) => {
    const st = voiceStates[key];
    if (!st || st.phase === 'transcribing' || st.phase === 'confirming') return;
    startVoiceRecording(key, 'draft');
  };
  const removeVoiceCorrection = (key, idx) => {
    const st = voiceStates[key];
    if (st) st.corrections.splice(idx, 1);
  };
  const discardVoiceDraft = (key) => {
    const st = voiceStates[key];
    const rt = voiceRecRuntime[key];
    if (!st || !rt) return;
    if (st.phase === 'transcribing' || st.phase === 'confirming') {
      rt.opGen += 1;
      abortVoiceRequest(key);
      st.error = '';
      st.phase = st.draftText ? 'draft' : 'idle';
      return;
    }
    resetVoiceState(key);
  };
  const confirmVoiceDraft = async (key, targetObj) => {
    const st = voiceStates[key];
    const rt = voiceRecRuntime[key];
    if (!st || !rt || !st.draftText.trim() || st.phase === 'confirming' || st.phase === 'transcribing') return;
    const myGen = ++rt.opGen;
    st.phase = 'confirming';
    st.error = '';
    const snapDraft = st.draftText.trim();
    const preExisting = String((targetObj && targetObj.prompt) || '').trim();
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    rt.abortCtrl = ctrl;
    try {
      const res = await getJson(`${API_BASE}/voice/confirm`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: ctrl ? ctrl.signal : undefined,
        body: JSON.stringify({
          draft_text: snapDraft,
          corrections: st.corrections.slice(0, VOICE_MAX_CORRECTIONS),
          base_prompt: preExisting ? preExisting.slice(-600) : undefined,
          task_id: key === 'drawer' ? (chatDrawer.task.id || undefined) : undefined,
          include_context: key === 'drawer' ? Boolean(st.includeContext) : false,
        }),
      });
      if (rt.opGen !== myGen) return;
      const finalText = String((res && res.text) || '').trim() || snapDraft;
      const latestExisting = String((targetObj && targetObj.prompt) || '').trim();
      targetObj.prompt = latestExisting ? `${latestExisting}\n${finalText}` : finalText;
      const skippedReason = res && res.context_skipped_reason;
      resetVoiceState(key);
      focusPromptInput(key);
      if (skippedReason) {
        ElementPlus.ElMessage.success(`已自动纠错填入（${skippedReason}，未附带前文上下文）`);
      } else {
        ElementPlus.ElMessage.success('已自动纠错并填入输入框，确认无误即可发送');
      }
    } catch (e) {
      if (rt.opGen !== myGen || (e && (e.name === 'AbortError' || e.status === 401))) return;
      st.error = (e && (e.detail || e.message)) || '自动纠错定稿失败，请重试';
      st.phase = 'draft';
    } finally {
      if (rt.abortCtrl === ctrl) rt.abortCtrl = null;
    }
  };
  const onVoiceDraftKeydown = (key, targetObj, ev) => {
    if (!ev || ev.isComposing || ev.keyCode === 229) return;
    if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter') {
      ev.preventDefault();
      confirmVoiceDraft(key, targetObj);
    }
  };
  watch(() => remoteNew.visible, (v) => {
    if (!v) resetVoiceState('new');
  });
  watch(() => chatDrawer.visible, (v) => {
    if (!v) resetVoiceState('drawer');
  });

  return {
    resetAllVoiceStates, resetVoiceState, cancelVoiceRecording, confirmVoiceDraft, discardVoiceDraft,
    formatVoiceDuration, onVoiceDraftKeydown, removeVoiceCorrection, restartVoiceRecording,
    startVoiceRecording, stopVoiceRecording, voiceDrawer, voiceNew, voiceSupported
  };
}
