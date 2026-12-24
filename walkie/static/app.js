(() => {
  "use strict";

  const ASSET_V = window.__ASSET_V || "1";
  const TARGET_RATE = 24000;
  const LIVE_BATCH_SAMPLES = 1536; // ~64ms at 24 kHz
  const LIVE_JITTER_SEC = 0.20;    // 200ms fallback jitter cushion for 5G/Funnel
  window.__walkieStats = window.__walkieStats || { liveFramesPlayed: 0 };

  // Per-tab client identity so opening multiple tabs on one device does not collide
  let clientId = sessionStorage.getItem("walkie_client_id");
  if (!clientId) {
    clientId = (crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now()).replace(/-/g, "");
    sessionStorage.setItem("walkie_client_id", clientId);
  }

  function detectDefaultDeviceName() {
    const ua = navigator.userAgent || "";
    if (/iPhone/i.test(ua)) return "iPhone";
    if (/iPad/i.test(ua)) return "iPad";
    if (/Android/i.test(ua)) return "Android";
    if (/Ubuntu|Linux/i.test(ua)) return "Ubuntu Laptop";
    return "Browser";
  }

  function detectDeviceType() {
    const ua = navigator.userAgent || "";
    if (/iPhone|iPad/i.test(ua)) return "ios";
    if (/Linux/i.test(ua)) return "ubuntu";
    return "web";
  }

  const isIos =
    /iPhone|iPad|iPod/i.test(navigator.userAgent || "") ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

  let deviceName = localStorage.getItem("walkie_device_name") || detectDefaultDeviceName();
  const deviceType = detectDeviceType();

  // State
  const urlRoom = new URLSearchParams(location.search).get("room");
  let currentRoomId = (urlRoom || localStorage.getItem("walkie_room_id") || "home").trim() || "home";
  let currentRoomName = "Home Walkie-Talkie";
  let currentRoomPinRequired = false;
  let roomsCache = [];
  let roomAuthToken = sessionStorage.getItem("walkie_auth_token") || "";
  let ws = null;
  let reconnectTimer = null;
  let retryLoadTimer = 0;
  let wsConnectTimer = 0;
  let wsPingTimer = 0;
  let wsPongTimer = 0;
  let pttMode = localStorage.getItem("walkie_ptt_mode_v2") || "live"; // "live" | "clip"
  let isHoldingPtt = false;
  let isRecording = false;
  let activeSpeaker = null;
  let currentSettings = null;
  let statusInfo = null;
  let onlinePeers = [];
  let wakeLock = null;
  let unreadCount = 0;

  // Web Audio state
  let audioCtx = null;
  let audioUnlocked = false;
  let gateDismissed = false;
  let captureWorkletPromise = null;
  let playerWorkletPromise = null;
  let playerNode = null;
  let playerInitFailed = false;
  let pendingPlayerFrames = [];
  let upsamplePrevSample = 0;
  let upsamplePhase = 0;
  let micStream = null;
  let micSource = null;
  let workletNode = null;
  let scriptNode = null;
  let captureSilentGain = null;
  let captureWatchdogTimer = 0;
  let captureBlocksSeen = 0;
  let mediaRecorder = null;
  let recordedMediaChunks = [];
  let recordedMimeType = "";
  let vuAnalyser = null;
  let vuRafId = 0;
  let lastVuTime = 0;
  let resampleBuf = new Float32Array(0);
  let resamplePhase = 0;
  let captureTailBuf = new Float32Array(0);
  let consecutiveFullDrops = 0;
  let liveAgcGain = 1.0;
  let voiceFilterRate = 0;
  let voiceFilterCoeff = null;
  let voiceFilterState = { hx1: 0, hx2: 0, hy1: 0, hy2: 0, lx1: 0, lx2: 0, ly1: 0, ly2: 0 };
  let capturedClipChunks = [];
  let liveOutBuffer = [];
  let liveOutSamples = 0;
  let liveNextPlayTime = 0;
  let livePlayChunks = [];
  let livePlayQueuedSamples = 0;
  let livePlayPrimed = false;
  let livePlaySampleRate = TARGET_RATE;
  let liveRogerTimer = 0;
  let clipPlaybackQueue = Promise.resolve();
  let pendingClipUrls = [];
  let activeReplay = null;
  const decodedClipCache = new Map();

  // DOM Elements
  const connLed = document.getElementById("connLed");
  const connStatus = document.getElementById("connStatus");
  const btnRooms = document.getElementById("btnRooms");
  const roomTitle = document.getElementById("roomTitle");
  const roomLockBadge = document.getElementById("roomLockBadge");
  const oledRoomTag = document.getElementById("oledRoomTag");
  const deviceLabel = document.getElementById("deviceLabel");
  const onlineList = document.getElementById("onlineList");
  const btnAudioEnable = document.getElementById("btnAudioEnable");
  const btnToggleLog = document.getElementById("btnToggleLog");
  const unreadBadge = document.getElementById("unreadBadge");
  const btnCloseLog = document.getElementById("btnCloseLog");
  const mainGrid = document.getElementById("mainGrid");
  const audioUnlockBar = document.getElementById("audioUnlockBar");
  const autoPlayAudio = document.getElementById("autoPlayAudio");
  const btnWakeLock = document.getElementById("btnWakeLock");
  const btnLanInfo = document.getElementById("btnLanInfo");
  const btnSettings = document.getElementById("btnSettings");

  const channelBanner = document.getElementById("channelBanner");
  const channelStateText = document.getElementById("channelStateText");
  const modeClipBtn = document.getElementById("modeClipBtn");
  const modeLiveBtn = document.getElementById("modeLiveBtn");
  const vuRing = document.getElementById("vuRing");
  const pttBtn = document.getElementById("pttBtn");
  const pttIcon = document.getElementById("pttIcon");
  const pttLabel = document.getElementById("pttLabel");
  const pttHint = document.getElementById("pttHint");
  const chkAutoPlay = document.getElementById("chkAutoPlay");
  const chkRadioBeeps = document.getElementById("chkRadioBeeps");

  const timeline = document.getElementById("timeline");
  const emptyState = document.getElementById("emptyState");
  const quickPhrases = document.getElementById("quickPhrases");
  const textForm = document.getElementById("textForm");
  const textInput = document.getElementById("textInput");
  const toastEl = document.getElementById("toast");

  const audioGateModal = document.getElementById("audioGateModal");
  const btnGateEnableAudio = document.getElementById("btnGateEnableAudio");
  const btnGateDismiss = document.getElementById("btnGateDismiss");

  const pinModal = document.getElementById("pinModal");
  const pinTitle = document.getElementById("pinTitle");
  const pinForm = document.getElementById("pinForm");
  const pinInput = document.getElementById("pinInput");
  const pinError = document.getElementById("pinError");
  const btnPinSwitchRoom = document.getElementById("btnPinSwitchRoom");

  const roomsModal = document.getElementById("roomsModal");
  const roomsList = document.getElementById("roomsList");
  const createRoomForm = document.getElementById("createRoomForm");
  const newRoomName = document.getElementById("newRoomName");
  const newRoomPin = document.getElementById("newRoomPin");

  const lanModal = document.getElementById("lanModal");
  const tailscaleSection = document.getElementById("tailscaleSection");
  const tailscaleAppLinks = document.getElementById("tailscaleAppLinks");
  const httpSetupLinks = document.getElementById("httpSetupLinks");
  const httpsAppLinks = document.getElementById("httpsAppLinks");

  const settingsModal = document.getElementById("settingsModal");
  const settingsForm = document.getElementById("settingsForm");

  deviceLabel.textContent = deviceName;

  // Helpers
  let toastTimer = null;
  function saveAuthToken(token) {
    if (typeof token === "string" && token) {
      roomAuthToken = token;
      try {
        sessionStorage.setItem("walkie_auth_token", token);
      } catch (_) {}
    }
  }

  function apiFetch(url, options = {}) {
    if (!roomAuthToken) return fetch(url, options);
    const headers = new Headers(options.headers || {});
    if (!headers.has("X-Walkie-Auth")) {
      headers.set("X-Walkie-Auth", roomAuthToken);
    }
    return fetch(url, { ...options, headers });
  }

  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 3000);
  }

  function formatTime(ts) {
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  // AudioContext management (handles iOS Safari & desktop autoplay unlock cleanly)
  function ensureAudioContext() {
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new Ctx();
      audioCtx.onstatechange = () => {
        if (!audioCtx) return;
        if (audioCtx.state === "running") {
          markAudioUnlocked();
        } else {
          if (isHoldingPtt || isRecording) {
            audioCtx.resume().catch(() => {});
          }
          markAudioLocked();
        }
      };
    }
    if (audioCtx.state === "suspended" || audioCtx.state === "interrupted") {
      audioCtx.resume().catch(() => {});
    }
    if (audioCtx.state === "running") {
      markAudioUnlocked();
    } else {
      markAudioLocked();
    }
    return audioCtx;
  }

  function syncWsAudioState() {
    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(JSON.stringify({ type: "audio_state", unlocked: audioUnlocked }));
      } catch (_) {}
    }
  }

  function markAudioUnlocked() {
    const changed = !audioUnlocked;
    audioUnlocked = true;
    btnAudioEnable.textContent = "🔊 Audio Ready";
    btnAudioEnable.classList.remove("pill-warn");
    btnAudioEnable.classList.add("pill-ok");
    audioUnlockBar.classList.add("hidden");
    audioUnlockBar.classList.remove("urgent");
    if (audioGateModal) {
      audioGateModal.classList.add("hidden");
    }
    if (changed) {
      syncWsAudioState();
    }
    if (pendingClipUrls.length > 0) {
      const queued = pendingClipUrls.splice(0);
      queued.forEach((url) => queueAutoPlayClip(url));
    }
  }

  function markAudioLocked(urgentMsg = "") {
    const changed = audioUnlocked;
    audioUnlocked = false;
    btnAudioEnable.textContent = "🔇 Tap for Audio";
    btnAudioEnable.classList.add("pill-warn");
    btnAudioEnable.classList.remove("pill-ok");
    audioUnlockBar.classList.remove("hidden");
    if (
      audioGateModal &&
      !gateDismissed &&
      pinModal.classList.contains("hidden")
    ) {
      audioGateModal.classList.remove("hidden");
    }
    if (urgentMsg) {
      audioUnlockBar.textContent = urgentMsg;
      audioUnlockBar.classList.add("urgent");
    } else if (!audioUnlockBar.classList.contains("urgent")) {
      audioUnlockBar.textContent = "🔊 Tap here once to enable automatic real-time voice playback";
    }
    if (changed) {
      syncWsAudioState();
    }
  }

  async function unlockAudioFromGesture() {
    const ctx = ensureAudioContext();
    try {
      await ctx.resume();
      // Play 1-sample silent buffer to firmly unlock iOS WebAudio output
      const buf = ctx.createBuffer(1, 1, ctx.sampleRate);
      const src = ctx.createBufferSource();
      src.buffer = buf;
      src.connect(ctx.destination);
      src.start(0);
      // Also prime HTML5 <audio> fallback inside the user gesture
      if (autoPlayAudio && !autoPlayAudio.dataset.primed) {
        autoPlayAudio.dataset.primed = "1";
        autoPlayAudio.src =
          "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";
        autoPlayAudio.play().catch(() => {});
      }
      if (ctx.state === "running") {
        markAudioUnlocked();
        ensurePlayerNode().catch(() => {});
      }
    } catch (_) {}
  }

  function playTone(freqs, durationSec = 0.08, gainVal = 0.08) {
    if (!chkRadioBeeps.checked) return;
    const ctx = ensureAudioContext();
    if (ctx.state !== "running") return;
    let t = ctx.currentTime;
    freqs.forEach((f) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(f, t);
      gain.gain.setValueAtTime(gainVal, t);
      gain.gain.exponentialRampToValueAtTime(0.001, t + durationSec);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(t);
      osc.stop(t + durationSec);
      t += durationSec * 0.95;
    });
  }

  function playPttStartBeep() {
    playTone([880, 1180], 0.038, 0.035);
  }

  function playRogerBeep() {
    playTone([1320, 990], 0.055, 0.05);
  }

  function playMessageChime() {
    playTone([660, 880], 0.07, 0.06);
  }

  // Continuous phase-accurate anti-aliased downsampler + WebKit ring-buffer deduplication
  function resetResampler() {
    resampleBuf = new Float32Array(0);
    resamplePhase = 0;
    captureTailBuf = new Float32Array(0);
    consecutiveFullDrops = 0;
    liveAgcGain = 1.0;
    voiceFilterState = { hx1: 0, hx2: 0, hy1: 0, hy2: 0, lx1: 0, lx2: 0, ly1: 0, ly2: 0 };
  }

  function makeBiquadCoeffs(type, fc, fs) {
    const w0 = (2 * Math.PI * fc) / fs;
    const c = Math.cos(w0);
    const alpha = Math.sin(w0) / (2 * Math.SQRT1_2);
    const a0 = 1 + alpha;
    if (type === "highpass") {
      return {
        b0: ((1 + c) / 2) / a0,
        b1: -(1 + c) / a0,
        b2: ((1 + c) / 2) / a0,
        a1: (-2 * c) / a0,
        a2: (1 - alpha) / a0,
      };
    }
    return {
      b0: ((1 - c) / 2) / a0,
      b1: (1 - c) / a0,
      b2: ((1 - c) / 2) / a0,
      a1: (-2 * c) / a0,
      a2: (1 - alpha) / a0,
    };
  }

  // Runs after deduping raw WebKit input so filter state never masks repeated hardware buffers.
  // 160 Hz HPF removes mobile handling/wind rumble; 6800 Hz LPF trims high-freq MEMS mic hiss.
  function applyVoiceBandFilter(samples, sampleRate) {
    if (samples.length === 0 || !sampleRate) return samples;
    if (voiceFilterRate !== sampleRate || !voiceFilterCoeff) {
      voiceFilterRate = sampleRate;
      voiceFilterCoeff = {
        hp: makeBiquadCoeffs("highpass", Math.min(160, sampleRate * 0.1), sampleRate),
        lp: makeBiquadCoeffs("lowpass", Math.min(6800, sampleRate * 0.42), sampleRate),
      };
    }
    const { hp, lp } = voiceFilterCoeff;
    const st = voiceFilterState;
    const out = new Float32Array(samples.length);
    for (let i = 0; i < samples.length; i++) {
      const x = samples[i];
      const yh =
        hp.b0 * x +
        hp.b1 * st.hx1 +
        hp.b2 * st.hx2 -
        hp.a1 * st.hy1 -
        hp.a2 * st.hy2;
      st.hx2 = st.hx1;
      st.hx1 = x;
      st.hy2 = st.hy1;
      st.hy1 = yh;

      const yl =
        lp.b0 * yh +
        lp.b1 * st.lx1 +
        lp.b2 * st.lx2 -
        lp.a1 * st.ly1 -
        lp.a2 * st.ly2;
      st.lx2 = st.lx1;
      st.lx1 = yh;
      st.ly2 = st.ly1;
      st.ly1 = yl;
      out[i] = yl;
    }
    return out;
  }

  // Strips bit-exact trailing/full-block overlaps caused intermittently by iOS WebKit's capture buffer
  function dedupeCaptureFloatFrames(rawInput) {
    const samples = new Float32Array(rawInput);
    const len = samples.length;
    if (len === 0) return samples;

    let emitted = samples;
    const tLen = captureTailBuf.length;
    if (tLen >= 64 && len >= 64) {
      const startK = Math.min(len, tLen);
      for (let k = startK - (startK % 64); k >= 64; k -= 64) {
        const tStart = tLen - k;
        if (
          Math.abs(samples[0] - captureTailBuf[tStart]) > 1e-6 ||
          Math.abs(samples[k - 1] - captureTailBuf[tLen - 1]) > 1e-6 ||
          Math.abs(samples[k >> 1] - captureTailBuf[tStart + (k >> 1)]) > 1e-6
        ) {
          continue;
        }
        let matched = true;
        let peak = 0;
        for (let i = 0; i < k; i++) {
          const v = samples[i];
          if (Math.abs(v - captureTailBuf[tStart + i]) > 1e-6) {
            matched = false;
            break;
          }
          const av = Math.abs(v);
          if (av > peak) peak = av;
        }
        if (matched && peak > 1e-4) {
          // Guard against synthetic constant-period sine test tones (period <= 96 samples)
          let periodicTone = false;
          for (const p of [32, 48, 64, 96]) {
            if (k >= p * 2) {
              let sameP = true;
              for (let j = 0; j < p; j++) {
                if (Math.abs(samples[j] - samples[j + p]) > 1e-5) {
                  sameP = false;
                  break;
                }
              }
              if (sameP) {
                periodicTone = true;
                break;
              }
            }
          }
          if (!periodicTone) {
            if (k >= len && consecutiveFullDrops >= 2) {
              // Never swallow an entire capture stream if a driver repeats steady frames
              consecutiveFullDrops = 0;
              break;
            }
            consecutiveFullDrops = k >= len ? consecutiveFullDrops + 1 : 0;
            emitted = k >= len ? new Float32Array(0) : samples.subarray(k);
            break;
          }
        }
      }
    }

    if (emitted.length === samples.length) {
      consecutiveFullDrops = 0;
    }
    if (emitted.length > 0) {
      const keepMax = 4096;
      const combined = new Float32Array(captureTailBuf.length + emitted.length);
      combined.set(captureTailBuf, 0);
      combined.set(emitted, captureTailBuf.length);
      captureTailBuf =
        combined.length > keepMax ? combined.subarray(combined.length - keepMax) : combined;
    }
    return emitted;
  }

  // Gentle downward noise squelch + conservative speech leveler with smooth per-sample ramping.
  // Avoids amplifying handheld mobile background hiss or causing block-edge clicks.
  function applyLiveSpeechAgc(samples) {
    if (samples.length === 0) return samples;
    const rms = computeRms(samples);
    let peak = 0;
    for (let i = 0; i < samples.length; i++) {
      const av = Math.abs(samples[i]);
      if (av > peak) peak = av;
    }

    let targetGain = 1.0;
    if (rms < 0.007) {
      targetGain = 0.28; // Softly squelch ambient room/handling noise between words
    } else if (rms < 0.018) {
      targetGain = 1.0;  // Do not amplify low breath/rustle
    } else {
      targetGain = Math.min(1.85, Math.max(1.0, 0.14 / rms));
    }
    if (peak * targetGain > 0.85) {
      targetGain = Math.max(0.28, 0.82 / Math.max(0.001, peak));
    }

    const out = new Float32Array(samples.length);
    let g = liveAgcGain;
    const coeff = targetGain < g ? 0.012 : 0.003;
    for (let i = 0; i < samples.length; i++) {
      g += (targetGain - g) * coeff;
      out[i] = samples[i] * g;
    }
    liveAgcGain = g;
    return out;
  }

  function softLimit(s) {
    if (s > 0.85) return 0.85 + 0.15 * Math.tanh((s - 0.85) / 0.15);
    if (s < -0.85) return -0.85 - 0.15 * Math.tanh((-s - 0.85) / 0.15);
    return s;
  }

  function downsampleToInt16(newSamples, inputRate, targetRate = TARGET_RATE) {
    if (inputRate === targetRate) {
      const out = new Int16Array(newSamples.length);
      for (let i = 0; i < newSamples.length; i++) {
        const s = softLimit(newSamples[i]);
        out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      return out;
    }

    const combined = new Float32Array(resampleBuf.length + newSamples.length);
    combined.set(resampleBuf, 0);
    combined.set(newSamples, resampleBuf.length);

    const ratio = inputRate / targetRate;
    let pos = resamplePhase;
    const maxOut = Math.floor((combined.length - pos) / ratio);
    if (maxOut <= 0) {
      resampleBuf = combined;
      return new Int16Array(0);
    }

    const out = new Int16Array(maxOut);
    for (let i = 0; i < maxOut; i++) {
      const start = pos;
      const end = pos + ratio;
      const idxStart = Math.floor(start);
      const idxEnd = Math.min(combined.length - 1, Math.floor(end));
      let sum = 0;
      let weight = 0;
      for (let j = idxStart; j <= idxEnd; j++) {
        const w = Math.min(j + 1, end) - Math.max(j, start);
        if (w > 0) {
          sum += combined[j] * w;
          weight += w;
        }
      }
      const sample = softLimit(weight > 0 ? sum / weight : combined[idxStart]);
      out[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
      pos = end;
    }

    const consumed = Math.floor(pos);
    resamplePhase = pos - consumed;
    resampleBuf = new Float32Array(combined.subarray(consumed));
    return out;
  }

  function computeRms(floatSamples) {
    let sum = 0;
    for (let i = 0; i < floatSamples.length; i++) {
      sum += floatSamples[i] * floatSamples[i];
    }
    return Math.sqrt(sum / Math.max(1, floatSamples.length));
  }

  function encodeWavFromInt16Chunks(chunks, sampleRate = TARGET_RATE) {
    let totalSamples = 0;
    chunks.forEach((c) => (totalSamples += c.length));
    const pcmBytesLen = totalSamples * 2;
    const buffer = new ArrayBuffer(44 + pcmBytesLen);
    const view = new DataView(buffer);

    function writeStr(offset, str) {
      for (let i = 0; i < str.length; i++) {
        view.setUint8(offset + i, str.charCodeAt(i));
      }
    }

    writeStr(0, "RIFF");
    view.setUint32(4, 36 + pcmBytesLen, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true); // PCM chunk size
    view.setUint16(20, 1, true); // PCM format
    view.setUint16(22, 1, true); // mono
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true); // byte rate
    view.setUint16(32, 2, true); // block align
    view.setUint16(34, 16, true); // bits per sample
    writeStr(36, "data");
    view.setUint32(40, pcmBytesLen, true);

    let offset = 44;
    for (const chunk of chunks) {
      for (let i = 0; i < chunk.length; i++) {
        view.setInt16(offset, chunk[i], true);
        offset += 2;
      }
    }
    return new Blob([buffer], { type: "audio/wav" });
  }

  // Live incoming PCM playback via continuous AudioWorklet (desktop) / prebuffered BufferSource (iOS & fallback)
  function resetPlayerStream() {
    clearTimeout(liveRogerTimer);
    liveRogerTimer = 0;
    liveNextPlayTime = 0;
    upsamplePrevSample = 0;
    upsamplePhase = 0;
    pendingPlayerFrames = [];
    livePlayChunks = [];
    livePlayQueuedSamples = 0;
    livePlayPrimed = false;
    livePlaySampleRate = TARGET_RATE;
    if (playerNode) {
      try {
        playerNode.port.postMessage({ type: "reset" });
      } catch (_) {}
    }
  }

  function upsampleInt16ToFloat(int16, inputRate, outputRate) {
    if (inputRate === outputRate) {
      const out = new Float32Array(int16.length);
      for (let i = 0; i < int16.length; i++) {
        out[i] = int16[i] / 32768;
      }
      if (int16.length > 0) {
        upsamplePrevSample = out[out.length - 1];
      }
      return out;
    }

    const ratio = inputRate / outputRate; // < 1 when upsampling (e.g. 24000/48000 = 0.5)
    // Prepend previous last sample at index -1 mapped via offset +1
    const srcLen = int16.length + 1;
    const src = new Float32Array(srcLen);
    src[0] = upsamplePrevSample;
    for (let i = 0; i < int16.length; i++) {
      src[i + 1] = int16[i] / 32768;
    }

    let pos = 1 + upsamplePhase; // index in src corresponding to start of current chunk
    const maxPos = srcLen - 1;
    const outCount = Math.max(0, Math.floor((maxPos - pos) / ratio) + 1);
    const out = new Float32Array(outCount);
    let idxOut = 0;
    while (pos <= maxPos && idxOut < outCount) {
      const i0 = Math.floor(pos);
      const i1 = Math.min(maxPos, i0 + 1);
      const frac = pos - i0;
      out[idxOut++] = src[i0] + (src[i1] - src[i0]) * frac;
      pos += ratio;
    }

    upsamplePhase = pos - maxPos - 1;
    upsamplePrevSample = src[maxPos];
    return idxOut === out.length ? out : out.subarray(0, idxOut);
  }

  async function ensurePlayerNode() {
    // On iOS Safari/Chrome WKWebView, pure-source AudioWorkletNode can stall after getUserMedia transitions;
    // use the jitter-prebuffered AudioBufferSourceNode path reliably instead.
    if (isIos) return null;
    if (playerNode || playerInitFailed) return playerNode;
    const ctx = ensureAudioContext();
    if (!(ctx.audioWorklet && window.AudioWorkletNode)) {
      playerInitFailed = true;
      return null;
    }
    try {
      if (!playerWorkletPromise) {
        playerWorkletPromise = ctx.audioWorklet.addModule(
          `/static/pcm-player-worklet.js?v=${encodeURIComponent(ASSET_V)}`
        );
      }
      await playerWorkletPromise;
      if (!playerNode) {
        playerNode = new AudioWorkletNode(ctx, "pcm-player-processor", {
          numberOfInputs: 0,
          numberOfOutputs: 1,
          outputChannelCount: [1],
        });
        playerNode.connect(ctx.destination);
      }
      return playerNode;
    } catch (_) {
      playerInitFailed = true;
      return null;
    }
  }

  function pushToPlayerWorklet(int16, sampleRate, ctx) {
    const resampled = upsampleInt16ToFloat(int16, sampleRate, ctx.sampleRate);
    if (resampled.length > 0) {
      const copy = new Float32Array(resampled);
      playerNode.port.postMessage(copy, [copy.buffer]);
      window.__walkieStats.liveFramesPlayed += 1;
    }
  }

  function playIncomingPcmFrame(arrayBuffer, sampleRate = TARGET_RATE) {
    const ctx = ensureAudioContext();
    if (ctx.state !== "running") {
      ctx.resume().then(() => {
        if (ctx.state === "running") {
          markAudioUnlocked();
          playIncomingPcmFrame(arrayBuffer, sampleRate);
        }
      }).catch(() => {});
      const speakerLabel = (activeSpeaker && activeSpeaker.sender_name) || "Peer";
      markAudioLocked(`📡 Live voice from ${speakerLabel} — Tap here to hear in real time!`);
      return;
    }
    const int16 = new Int16Array(arrayBuffer, 0, Math.floor(arrayBuffer.byteLength / 2));
    if (int16.length === 0) return;

    if (!isIos) {
      if (playerNode) {
        pushToPlayerWorklet(int16, sampleRate, ctx);
        return;
      }

      if (!playerInitFailed) {
        pendingPlayerFrames.push({ int16, sampleRate });
        ensurePlayerNode().then((node) => {
          const queued = pendingPlayerFrames.splice(0);
          if (node) {
            queued.forEach((item) => pushToPlayerWorklet(item.int16, item.sampleRate, ctx));
          } else {
            queued.forEach((item) => enqueueLivePlaybackFallback(item.int16, item.sampleRate, ctx));
          }
        });
        return;
      }
    }

    enqueueLivePlaybackFallback(int16, sampleRate, ctx);
  }

  function flushLivePlaybackQueue(ctx) {
    if (livePlayQueuedSamples === 0 || !ctx) return;
    const total = livePlayQueuedSamples;
    const chunks = livePlayChunks;
    const rate = livePlaySampleRate || TARGET_RATE;
    livePlayChunks = [];
    livePlayQueuedSamples = 0;

    const audioBuf = ctx.createBuffer(1, total, rate);
    const channel = audioBuf.getChannelData(0);
    let offset = 0;
    for (const c of chunks) {
      for (let i = 0; i < c.length; i++) {
        channel[offset++] = c[i] / 32768;
      }
    }

    const now = ctx.currentTime;
    const underrunOrStart = liveNextPlayTime < now || liveNextPlayTime > now + 0.85;
    if (underrunOrStart) {
      liveNextPlayTime = now + LIVE_JITTER_SEC;
      const fadeSamples = Math.min(total, Math.floor(rate * 0.003));
      for (let i = 0; i < fadeSamples; i++) {
        channel[i] *= i / Math.max(1, fadeSamples);
      }
    }

    const src = ctx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(ctx.destination);
    src.start(liveNextPlayTime);
    liveNextPlayTime += audioBuf.duration;
    window.__walkieStats.liveFramesPlayed += chunks.length;
  }

  function enqueueLivePlaybackFallback(int16, sampleRate, ctx) {
    livePlayChunks.push(int16);
    livePlayQueuedSamples += int16.length;
    livePlaySampleRate = sampleRate || TARGET_RATE;

    if (!livePlayPrimed) {
      const prebufferSamples = Math.floor(livePlaySampleRate * 0.16);
      if (livePlayQueuedSamples < prebufferSamples) {
        return;
      }
      livePlayPrimed = true;
    }
    flushLivePlaybackQueue(ctx);
  }

  function queueAutoPlayClip(audioUrl) {
    if (!chkAutoPlay.checked || !audioUrl) return;
    clipPlaybackQueue = clipPlaybackQueue.then(async () => {
      try {
        const ctx = ensureAudioContext();
        if (ctx.state !== "running") {
          try {
            await ctx.resume();
          } catch (_) {}
        }

        if (ctx.state === "running") {
          markAudioUnlocked();
          let decoded = decodedClipCache.get(audioUrl);
          if (!decoded) {
            let resp = await apiFetch(audioUrl, { cache: "no-store" });
            if (!resp.ok) {
              resp = await apiFetch(audioUrl, { cache: "no-store" });
            }
            if (!resp.ok) return;
            const arr = await resp.arrayBuffer();
            decoded = await ctx.decodeAudioData(arr);
            if (decodedClipCache.size > 40) {
              const oldestKey = decodedClipCache.keys().next().value;
              decodedClipCache.delete(oldestKey);
            }
            decodedClipCache.set(audioUrl, decoded);
          }
          await new Promise((resolve) => {
            const src = ctx.createBufferSource();
            src.buffer = decoded;
            src.connect(ctx.destination);
            src.onended = resolve;
            src.start(0);
          });
          return;
        }

        // Fallback to HTML5 <audio> auto-play if WebAudio is still suspended
        if (autoPlayAudio) {
          autoPlayAudio.src = audioUrl;
          try {
            await autoPlayAudio.play();
            await new Promise((resolve) => {
              autoPlayAudio.onended = resolve;
              autoPlayAudio.onerror = resolve;
            });
            return;
          } catch (_) {
            // Browser blocked autoplay until user tap -> queue it and prompt loudly
          }
        }

        if (!pendingClipUrls.includes(audioUrl)) {
          pendingClipUrls.push(audioUrl);
        }
        markAudioLocked("🔊 Voice clip arrived — Tap here once to play & enable auto-play!");
      } catch (_) {}
    });
  }

  function getMicConstraints(preferMediaRecorder = false) {
    // Voice Clip (MediaRecorder on iOS) already captures clean native AAC loudness without WebRTC AGC pumping.
    // Live Stream (WebAudio) keeps echoCancellation + autoGainControl enabled so raw mic level isn't -35 dBFS and speaker beeps don't echo.
    if (isIos && preferMediaRecorder) {
      return {
        audio: {
          echoCancellation: false,
          noiseSuppression: true,
          autoGainControl: false,
        },
      };
    }
    return {
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    };
  }

  function pickClipMimeType() {
    if (!window.MediaRecorder || typeof MediaRecorder.isTypeSupported !== "function") {
      return "";
    }
    const candidates = [
      "audio/mp4",
      "audio/webm;codecs=opus",
      "audio/webm",
      "audio/ogg;codecs=opus",
    ];
    for (const mime of candidates) {
      if (MediaRecorder.isTypeSupported(mime)) return mime;
    }
    return "";
  }

  // Microphone capture pipeline (single shared AudioContext to prevent iOS AudioSession teardown)
  async function startMicCapture(onPcmFrame, preferMediaRecorder = false) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("Microphone API unavailable. Make sure you opened HTTPS and trusted the certificate.");
    }

    micStream = await navigator.mediaDevices.getUserMedia(getMicConstraints(preferMediaRecorder));
    const ctx = ensureAudioContext();
    if (ctx.state !== "running") {
      await ctx.resume();
    }
    micSource = ctx.createMediaStreamSource(micStream);

    if (preferMediaRecorder && window.MediaRecorder) {
      try {
        recordedMediaChunks = [];
        const mime = pickClipMimeType();
        mediaRecorder = mime
          ? new MediaRecorder(micStream, { mimeType: mime })
          : new MediaRecorder(micStream);
        recordedMimeType = mediaRecorder.mimeType || mime || "audio/webm";
        mediaRecorder.ondataavailable = (ev) => {
          if (ev.data && ev.data.size > 0) {
            recordedMediaChunks.push(ev.data);
          }
        };
        mediaRecorder.start(200);

        vuAnalyser = ctx.createAnalyser();
        vuAnalyser.fftSize = 256;
        micSource.connect(vuAnalyser);
        const timeData = new Float32Array(vuAnalyser.fftSize);
        const tickVu = () => {
          if (!vuAnalyser) return;
          vuAnalyser.getFloatTimeDomainData(timeData);
          updateVuMeter(computeRms(timeData));
          vuRafId = requestAnimationFrame(tickVu);
        };
        vuRafId = requestAnimationFrame(tickVu);
        return;
      } catch (_) {
        mediaRecorder = null;
        recordedMediaChunks = [];
      }
    }

    const inputRate = ctx.sampleRate;
    captureBlocksSeen = 0;
    clearTimeout(captureWatchdogTimer);

    const handleCaptureBlock = (rawFloat) => {
      captureBlocksSeen += 1;
      const cleanFloat = dedupeCaptureFloatFrames(rawFloat);
      if (cleanFloat.length === 0) return;
      const filteredFloat = applyVoiceBandFilter(cleanFloat, inputRate);
      const leveledFloat = applyLiveSpeechAgc(filteredFloat);
      updateVuMeter(computeRms(leveledFloat));
      const int16 = downsampleToInt16(leveledFloat, inputRate, TARGET_RATE);
      if (int16.length > 0) {
        onPcmFrame(int16);
      }
    };

    const attachScriptCapture = () => {
      if (!micSource || !micStream) return;
      scriptNode = ctx.createScriptProcessor(2048, 1, 1);
      scriptNode.onaudioprocess = (ev) => handleCaptureBlock(ev.inputBuffer.getChannelData(0));
      captureSilentGain = ctx.createGain();
      captureSilentGain.gain.value = 1e-5; // non-zero keeps mobile audio graphs from pruning mic pulls
      micSource.connect(scriptNode);
      scriptNode.connect(captureSilentGain);
      captureSilentGain.connect(ctx.destination);
    };

    // Recover automatically if mobile OS suspends audioCtx or stalls AudioWorklet after getUserMedia()
    captureWatchdogTimer = setTimeout(() => {
      if ((!isHoldingPtt && !isRecording) || !micSource || captureBlocksSeen > 0) return;
      if (ctx.state !== "running") {
        ctx.resume().catch(() => {});
      }
      if (workletNode) {
        try {
          workletNode.disconnect();
          workletNode.port.onmessage = null;
        } catch (_) {}
        workletNode = null;
        if (captureSilentGain) {
          try {
            captureSilentGain.disconnect();
          } catch (_) {}
          captureSilentGain = null;
        }
        attachScriptCapture();
      }
    }, 450);

    if (!isIos && ctx.audioWorklet && window.AudioWorkletNode) {
      try {
        if (!captureWorkletPromise) {
          captureWorkletPromise = ctx.audioWorklet.addModule(
            `/static/pcm-worklet.js?v=${encodeURIComponent(ASSET_V)}`
          );
        }
        await captureWorkletPromise;
        workletNode = new AudioWorkletNode(ctx, "pcm-capture-processor");
        workletNode.port.onmessage = (ev) => handleCaptureBlock(ev.data);
        micSource.connect(workletNode);
        captureSilentGain = ctx.createGain();
        captureSilentGain.gain.value = 1e-5;
        workletNode.connect(captureSilentGain);
        captureSilentGain.connect(ctx.destination);
        return;
      } catch (_) {
        captureWorkletPromise = null;
        // Fallback to ScriptProcessorNode below
      }
    }

    attachScriptCapture();
  }

  function stopMicCapture() {
    clearTimeout(captureWatchdogTimer);
    captureWatchdogTimer = 0;
    updateVuMeter(0, true);
    if (vuRafId) {
      cancelAnimationFrame(vuRafId);
      vuRafId = 0;
    }
    vuAnalyser = null;
    if (workletNode) {
      workletNode.disconnect();
      workletNode.port.onmessage = null;
      workletNode = null;
    }
    if (scriptNode) {
      scriptNode.disconnect();
      scriptNode.onaudioprocess = null;
      scriptNode = null;
    }
    if (captureSilentGain) {
      captureSilentGain.disconnect();
      captureSilentGain = null;
    }
    if (micSource) {
      micSource.disconnect();
      micSource = null;
    }
    if (micStream) {
      micStream.getTracks().forEach((t) => t.stop());
      micStream = null;
    }
    // iOS Safari may briefly interrupt audioCtx when mic track stops; resume cleanly
    if (audioCtx) {
      if (audioCtx.state !== "running") {
        audioCtx.resume().catch(() => {});
      }
      setTimeout(() => {
        if (audioCtx && audioCtx.state !== "running") {
          audioCtx.resume().catch(() => {});
        }
      }, 150);
      setTimeout(() => {
        if (audioCtx && audioCtx.state !== "running") {
          audioCtx.resume().catch(() => {});
        }
      }, 420);
    }
  }

  function updateVuMeter(rms, force = false) {
    const now = performance.now();
    if (!force && now - lastVuTime < 65) return;
    lastVuTime = now;
    const scale = 1 + Math.min(0.14, rms * 0.7);
    vuRing.style.transform = `scale(${scale.toFixed(3)})`;
  }

  // PTT actions
  function setPttMode(mode, persist = true) {
    pttMode = mode === "clip" ? "clip" : "live";
    if (persist) {
      localStorage.setItem("walkie_ptt_mode_v2", pttMode);
    }
    modeClipBtn.classList.toggle("active", pttMode === "clip");
    modeLiveBtn.classList.toggle("active", pttMode === "live");
    updatePttUi();
  }

  function updatePttUi() {
    if (isRecording) {
      pttBtn.classList.add("recording");
      pttBtn.classList.remove("disabled");
      pttIcon.textContent = "🔴";
      pttLabel.textContent = pttMode === "live" ? "LIVE ON AIR…" : "RECORDING CLIP…";
      pttHint.textContent = "Release to send";
      return;
    }

    if (isHoldingPtt) {
      pttBtn.classList.add("recording");
      pttBtn.classList.remove("disabled");
      pttIcon.textContent = "⏳";
      pttLabel.textContent = "OPENING MIC…";
      pttHint.textContent = "Hold steady";
      return;
    }

    pttBtn.classList.remove("recording");
    if (activeSpeaker && activeSpeaker.client_id !== clientId && pttMode === "live") {
      pttBtn.classList.add("disabled");
      pttIcon.textContent = "📻";
      pttLabel.textContent = "CHANNEL BUSY";
      pttHint.textContent = `${activeSpeaker.sender_name} is speaking`;
    } else {
      pttBtn.classList.remove("disabled");
      pttIcon.textContent = pttMode === "live" ? "📡" : "🎙️";
      pttLabel.textContent = pttMode === "live" ? "HOLD LIVE PTT" : "HOLD TO TALK";
      pttHint.textContent = "Hold touch or Spacebar";
    }
  }

  function updateChannelBanner() {
    channelBanner.classList.remove("busy", "tx");
    if (isRecording && pttMode === "live") {
      channelBanner.classList.add("tx");
      channelStateText.textContent = "Transmitting Live Audio…";
    } else if (activeSpeaker && activeSpeaker.client_id !== clientId) {
      channelBanner.classList.add("busy");
      channelStateText.textContent = `🔊 PLAYING LIVE: ${activeSpeaker.sender_name}`;
    } else if (isRecording) {
      channelBanner.classList.add("tx");
      channelStateText.textContent = "Recording Voice Clip…";
    } else {
      channelStateText.textContent = "Channel Clear — Ready";
    }
  }

  async function beginPtt() {
    if (isHoldingPtt || isRecording) return;
    isHoldingPtt = true;
    await unlockAudioFromGesture();

    if (pttMode === "live") {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        isHoldingPtt = false;
        showToast("Not connected to server yet");
        return;
      }
      if (activeSpeaker && activeSpeaker.client_id !== clientId) {
        isHoldingPtt = false;
        showToast(`Channel busy (${activeSpeaker.sender_name})`);
        return;
      }
    }

    capturedClipChunks = [];
    recordedMediaChunks = [];
    mediaRecorder = null;
    liveOutBuffer = [];
    liveOutSamples = 0;
    resetResampler();
    updatePttUi();

    const pressStartMs = performance.now();
    if (chkRadioBeeps.checked) {
      playPttStartBeep();
    }

    try {
      await startMicCapture(
        (int16Frame) => {
          if (!isRecording || int16Frame.length === 0) return;
          if (pttMode === "clip") {
            capturedClipChunks.push(int16Frame);
          } else if (ws && ws.readyState === WebSocket.OPEN) {
            liveOutBuffer.push(int16Frame);
            liveOutSamples += int16Frame.length;
            if (liveOutSamples >= LIVE_BATCH_SAMPLES) {
              flushLiveOutBuffer();
            }
          }
        },
        pttMode === "clip"
      );

      // User might have released finger while waiting for mic prompt
      if (!isHoldingPtt) {
        if (mediaRecorder && mediaRecorder.state !== "inactive") {
          try { mediaRecorder.stop(); } catch (_) {}
          mediaRecorder = null;
        }
        stopMicCapture();
        updatePttUi();
        return;
      }

      if (pttMode === "live" && chkRadioBeeps.checked) {
        const remainingChirpMs = Math.max(0, 80 - (performance.now() - pressStartMs));
        if (remainingChirpMs > 8) {
          await new Promise((resolve) => setTimeout(resolve, remainingChirpMs));
          if (!isHoldingPtt) {
            stopMicCapture();
            updatePttUi();
            return;
          }
        }
      }

      if (audioCtx && audioCtx.state !== "running") {
        await audioCtx.resume().catch(() => {});
      }

      resetResampler();
      isRecording = true;
      if (pttMode === "live" && ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "live_start", sample_rate: TARGET_RATE }));
      }
      updatePttUi();
      updateChannelBanner();
    } catch (err) {
      isHoldingPtt = false;
      isRecording = false;
      mediaRecorder = null;
      stopMicCapture();
      updatePttUi();
      showToast(err.message || "Microphone access denied");
    }
  }

  function flushLiveOutBuffer() {
    if (liveOutSamples === 0 || !ws || ws.readyState !== WebSocket.OPEN) return;
    const merged = new Int16Array(liveOutSamples);
    let offset = 0;
    for (const chunk of liveOutBuffer) {
      merged.set(chunk, offset);
      offset += chunk.length;
    }
    ws.send(merged.buffer);
    liveOutBuffer = [];
    liveOutSamples = 0;
  }

  async function endPtt() {
    if (!isHoldingPtt && !isRecording) return;
    isHoldingPtt = false;

    if (!isRecording) {
      if (mediaRecorder && mediaRecorder.state !== "inactive") {
        try { mediaRecorder.stop(); } catch (_) {}
        mediaRecorder = null;
      }
      stopMicCapture();
      return;
    }
    isRecording = false;
    const modeAtEnd = pttMode;

    if (modeAtEnd === "live") {
      flushLiveOutBuffer();
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "live_end" }));
      }
      stopMicCapture();
      playRogerBeep();
      updatePttUi();
      updateChannelBanner();
      return;
    }

    // Keep WebAudio unlock inside the user gesture before awaiting async MediaRecorder.onstop
    if (audioCtx && audioCtx.state !== "running") {
      audioCtx.resume().catch(() => {});
    }

    // Clip mode: finalize native MediaRecorder blob (or fallback WAV) and upload
    let clipBlob = null;
    let clipFilename = "clip.wav";
    if (mediaRecorder) {
      const rec = mediaRecorder;
      mediaRecorder = null;
      if (rec.state !== "inactive") {
        await new Promise((resolve) => {
          rec.onstop = resolve;
          rec.onerror = resolve;
          try {
            rec.stop();
          } catch (_) {
            resolve();
          }
        });
      }
      if (recordedMediaChunks.length > 0) {
        clipBlob = new Blob(recordedMediaChunks, {
          type: recordedMimeType || "audio/webm",
        });
        clipFilename = (recordedMimeType || "").includes("mp4") ? "clip.mp4" : "clip.webm";
      }
    }

    stopMicCapture();
    playRogerBeep();
    updatePttUi();
    updateChannelBanner();

    if (!clipBlob) {
      let totalSamples = 0;
      capturedClipChunks.forEach((c) => (totalSamples += c.length));
      if (totalSamples < TARGET_RATE * 0.2) {
        showToast("Hold slightly longer to send a voice clip");
        return;
      }
      clipBlob = encodeWavFromInt16Chunks(capturedClipChunks, TARGET_RATE);
      clipFilename = "clip.wav";
    } else if (clipBlob.size < 400) {
      showToast("Hold slightly longer to send a voice clip");
      return;
    }

    const form = new FormData();
    form.append("audio", clipBlob, clipFilename);
    form.append("room_id", currentRoomId);
    form.append("sender_id", clientId);
    form.append("sender_name", deviceName);

    try {
      const resp = await apiFetch("/api/send-clip", { method: "POST", body: form });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        showToast(err.error || "Failed to send voice clip");
      }
    } catch (_) {
      showToast("Network error sending voice clip");
    }
  }

  // Timeline rendering
  const renderedIds = new Set();

  function clearTimelineUi() {
    renderedIds.clear();
    timeline.innerHTML = "";
    timeline.appendChild(emptyState);
    emptyState.classList.remove("hidden");
  }

  function stopActiveReplay() {
    if (!activeReplay) return;
    const prev = activeReplay;
    activeReplay = null;
    if (prev.rafId) cancelAnimationFrame(prev.rafId);
    try {
      prev.src.onended = null;
      prev.src.stop();
    } catch (_) {}
    prev.btn.textContent = "▶ Play";
    prev.btn.classList.remove("playing");
    prev.fill.style.width = "0%";
  }

  async function toggleReplayClip(audioUrl, btn, fill, durLabel) {
    if (activeReplay && activeReplay.url === audioUrl) {
      stopActiveReplay();
      return;
    }
    stopActiveReplay();
    await unlockAudioFromGesture();

    const ctx = ensureAudioContext();
    btn.textContent = "⏳ Loading";

    try {
      let decoded = decodedClipCache.get(audioUrl);
      if (!decoded) {
        let resp = await apiFetch(audioUrl, { cache: "no-store" });
        if (!resp.ok) {
          // One clean retry in case Tailscale Funnel/network had a transient blip
          resp = await apiFetch(audioUrl, { cache: "no-store" });
        }
        if (!resp.ok) {
          throw new Error(`HTTP ${resp.status}`);
        }
        const arr = await resp.arrayBuffer();
        decoded = await ctx.decodeAudioData(arr);
        if (decodedClipCache.size > 40) {
          const oldestKey = decodedClipCache.keys().next().value;
          decodedClipCache.delete(oldestKey);
        }
        decodedClipCache.set(audioUrl, decoded);
      }

      const secs = Math.max(1, Math.round(decoded.duration));
      durLabel.textContent = `0:${String(secs).padStart(2, "0")}`;

      const src = ctx.createBufferSource();
      src.buffer = decoded;
      src.connect(ctx.destination);

      const startedAt = ctx.currentTime;
      const totalDur = Math.max(0.1, decoded.duration);

      btn.textContent = "⏹ Stop";
      btn.classList.add("playing");

      const replayState = { url: audioUrl, src, btn, fill, rafId: 0 };
      activeReplay = replayState;

      const updateBar = () => {
        if (activeReplay !== replayState) return;
        const pct = Math.min(100, ((ctx.currentTime - startedAt) / totalDur) * 100);
        fill.style.width = `${pct.toFixed(1)}%`;
        replayState.rafId = requestAnimationFrame(updateBar);
      };
      replayState.rafId = requestAnimationFrame(updateBar);

      src.onended = () => {
        if (activeReplay === replayState) {
          stopActiveReplay();
        }
      };
      src.start(0);
    } catch (_) {
      btn.textContent = "▶ Retry";
      btn.classList.remove("playing");
      showToast("Could not load audio clip — tap Retry");
    }
  }

  function renderMessage(msg, scroll = true) {
    if (renderedIds.has(msg.id)) return;
    renderedIds.add(msg.id);
    emptyState.classList.add("hidden");

    const card = document.createElement("div");
    card.className = "msg" + (msg.sender_id === clientId ? " self" : "");
    card.dataset.id = msg.id;

    const meta = document.createElement("div");
    meta.className = "msg-meta";

    const senderSpan = document.createElement("span");
    senderSpan.className = "msg-sender";
    senderSpan.textContent = msg.sender_name;
    meta.appendChild(senderSpan);

    const timeSpan = document.createElement("span");
    timeSpan.textContent = formatTime(msg.ts);
    meta.appendChild(timeSpan);

    if (msg.kind === "live_voice") {
      const tag = document.createElement("span");
      tag.textContent = "• Played Live (Replay)";
      meta.appendChild(tag);
    }
    card.appendChild(meta);

    if (msg.text) {
      const txt = document.createElement("div");
      txt.className = "msg-text";
      txt.textContent = msg.text;
      card.appendChild(txt);
    }

    if (msg.audio_url) {
      const player = document.createElement("div");
      player.className = "clip-player";
      player.dataset.audioUrl = msg.audio_url;

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "clip-play-btn";
      btn.textContent = "▶ Play";

      const bar = document.createElement("div");
      bar.className = "clip-bar";
      const fill = document.createElement("div");
      fill.className = "clip-bar-fill";
      bar.appendChild(fill);

      const dur = document.createElement("span");
      dur.className = "clip-dur";
      const secs = Math.max(1, Math.round((msg.duration_ms || 1000) / 1000));
      dur.textContent = `0:${String(secs).padStart(2, "0")}`;

      btn.addEventListener("click", () => toggleReplayClip(msg.audio_url, btn, fill, dur));

      player.appendChild(btn);
      player.appendChild(bar);
      player.appendChild(dur);
      card.appendChild(player);
    }

    timeline.appendChild(card);
    if (scroll) {
      timeline.scrollTop = timeline.scrollHeight;
    }
  }

  function renderOnlineList(peers) {
    onlinePeers = peers || [];
    onlineList.innerHTML = "";
    if (!onlinePeers.length) {
      const span = document.createElement("span");
      span.className = "chip muted";
      span.textContent = "No devices connected";
      onlineList.appendChild(span);
    } else {
      onlinePeers.forEach((p) => {
        const chip = document.createElement("span");
        chip.className = "chip" + (p.client_id === clientId ? " self" : "");
        const icon = p.device === "ios" ? "📱" : p.device === "ubuntu" ? "💻" : "🌐";
        chip.textContent = `${icon} ${p.name}${p.client_id === clientId ? " (You)" : ""}`;
        onlineList.appendChild(chip);
      });
    }
  }

  function renderQuickPhrases(phrases) {
    quickPhrases.innerHTML = "";
    (phrases || []).forEach((phrase) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "quick-btn";
      btn.textContent = phrase;
      btn.addEventListener("click", () => sendTextMessage(phrase));
      quickPhrases.appendChild(btn);
    });
  }

  // API calls
  function updateRoomHeaderUi() {
    roomTitle.textContent = currentRoomName || "Home Walkie-Talkie";
    document.title = currentRoomName || "Home Walkie-Talkie";
    if (roomLockBadge) {
      roomLockBadge.classList.toggle("hidden", !currentRoomPinRequired);
    }
    if (oledRoomTag) {
      oledRoomTag.textContent = `ROOM: ${currentRoomId.toUpperCase()} • 24kHz`;
    }
  }

  function updateBrowserUrlForRoom(roomId) {
    try {
      const nextUrl = new URL(location.href);
      if (roomId && roomId !== "home") {
        nextUrl.searchParams.set("room", roomId);
      } else {
        nextUrl.searchParams.delete("room");
      }
      history.replaceState(null, "", nextUrl.toString());
    } catch (_) {}
  }

  function showPinPrompt(roomName) {
    clearWsTimers();
    if (audioGateModal) audioGateModal.classList.add("hidden");
    connLed.className = "led offline";
    connStatus.textContent = "PIN Required";
    if (pinTitle) {
      pinTitle.textContent = `Unlock ${roomName || "Room"}`;
    }
    pinError.classList.add("hidden");
    pinInput.value = "";
    pinModal.classList.remove("hidden");
    setTimeout(() => pinInput.focus(), 50);
  }

  async function refreshRoomsList() {
    try {
      const resp = await apiFetch("/api/rooms");
      if (resp.ok) {
        const data = await resp.json();
        roomsCache = data.rooms || [];
        renderRoomsList();
      }
    } catch (_) {}
  }

  function renderRoomsList() {
    if (!roomsList) return;
    roomsList.innerHTML = "";
    roomsCache.forEach((room) => {
      const row = document.createElement("div");
      row.className = "room-item" + (room.id === currentRoomId ? " active" : "");

      const info = document.createElement("div");
      info.className = "room-item-info";

      const title = document.createElement("div");
      title.className = "room-item-name";
      title.textContent = room.name + (room.pin_required ? " 🔒" : "");
      info.appendChild(title);

      const meta = document.createElement("div");
      meta.className = "room-item-meta";
      meta.textContent = `/${room.id} • ${room.online_count || 0} online`;
      info.appendChild(meta);

      const actions = document.createElement("div");
      actions.className = "room-item-actions";

      const joinBtn = document.createElement("button");
      joinBtn.type = "button";
      joinBtn.className = room.id === currentRoomId ? "btn btn-outline btn-xs" : "btn btn-primary btn-xs";
      joinBtn.textContent = room.id === currentRoomId ? "Active" : "Join";
      joinBtn.disabled = room.id === currentRoomId;
      joinBtn.addEventListener("click", () => {
        roomsModal.classList.add("hidden");
        switchToRoom(room.id);
      });
      actions.appendChild(joinBtn);

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn btn-outline btn-xs";
      copyBtn.textContent = "Copy Link";
      copyBtn.addEventListener("click", async () => {
        const shareUrl = new URL(location.origin + "/");
        if (room.id !== "home") shareUrl.searchParams.set("room", room.id);
        try {
          await navigator.clipboard.writeText(shareUrl.toString());
          showToast(`Copied link for ${room.name}`);
        } catch (_) {
          showToast(shareUrl.toString());
        }
      });
      actions.appendChild(copyBtn);

      if (room.id !== "home") {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger btn-xs";
        delBtn.textContent = "✕";
        delBtn.title = `Delete ${room.name}`;
        delBtn.addEventListener("click", async () => {
          const resp = await apiFetch(`/api/rooms/${encodeURIComponent(room.id)}`, {
            method: "DELETE",
          });
          if (resp.status === 401) {
            roomsModal.classList.add("hidden");
            await switchToRoom(room.id);
            showToast("Enter the room PIN first before deleting it");
            return;
          }
          if (resp.ok) {
            showToast(`Deleted ${room.name}`);
            if (room.id === currentRoomId) {
              await switchToRoom("home");
            }
            await refreshRoomsList();
          } else {
            const err = await resp.json().catch(() => ({}));
            showToast(err.error || "Failed to delete room");
          }
        });
        actions.appendChild(delBtn);
      }

      row.appendChild(info);
      row.appendChild(actions);
      roomsList.appendChild(row);
    });
  }

  async function switchToRoom(roomId) {
    if (isRecording) {
      await endPtt();
    }
    currentRoomId = roomId || "home";
    localStorage.setItem("walkie_room_id", currentRoomId);
    updateBrowserUrlForRoom(currentRoomId);
    clearTimeout(reconnectTimer);
    clearTimeout(retryLoadTimer);
    clearWsTimers();
    if (ws) {
      ws.onclose = null;
      ws.onerror = null;
      ws.close();
      ws = null;
    }
    activeSpeaker = null;
    unreadCount = 0;
    if (unreadBadge) {
      unreadBadge.textContent = "0";
      unreadBadge.classList.add("hidden");
    }
    clearTimelineUi();
    updatePttUi();
    updateChannelBanner();

    try {
      const statusResp = await apiFetch(`/api/status?room=${encodeURIComponent(currentRoomId)}`);
      if (statusResp.ok) {
        statusInfo = await statusResp.json();
        currentRoomId = statusInfo.room_id || "home";
        currentRoomName = statusInfo.room_name || "Home Walkie-Talkie";
        currentRoomPinRequired = !!statusInfo.pin_required;
        roomsCache = statusInfo.rooms || roomsCache;
        localStorage.setItem("walkie_room_id", currentRoomId);
        updateBrowserUrlForRoom(currentRoomId);
        updateRoomHeaderUi();
        if (statusInfo.room_not_found) {
          showToast("Room not found — switched to Home");
        }
        if (statusInfo.pin_required && !statusInfo.authenticated) {
          showPinPrompt(currentRoomName);
          return;
        }
      }
    } catch (_) {}

    await loadInitialData();
  }

  async function sendTextMessage(text) {
    const clean = text.trim();
    if (!clean) return;
    await unlockAudioFromGesture();
    try {
      const resp = await apiFetch("/api/send-text", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          room_id: currentRoomId,
          sender_id: clientId,
          sender_name: deviceName,
          text: clean,
          send_sms: false,
        }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        showToast(err.error || "Failed to send message");
      }
    } catch (_) {
      showToast("Network error sending message");
    }
  }

  async function loadInitialData() {
    clearTimeout(retryLoadTimer);
    const q = `room=${encodeURIComponent(currentRoomId)}`;
    try {
      const [msgResp, setResp] = await Promise.all([
        apiFetch(`/api/messages?${q}&limit=80`),
        apiFetch(`/api/settings?${q}`),
      ]);

      if (msgResp.status === 401 || setResp.status === 401) {
        showPinPrompt(currentRoomName);
        return;
      }

      if (msgResp.ok) {
        const data = await msgResp.json();
        currentRoomName = data.room_name || currentRoomName;
        clearTimelineUi();
        (data.messages || []).forEach((m) => renderMessage(m, false));
        timeline.scrollTop = timeline.scrollHeight;
        renderOnlineList(data.online || []);
        activeSpeaker = data.active_speaker || null;
        updatePttUi();
        updateChannelBanner();
      }

      if (setResp.ok) {
        const data = await setResp.json();
        applySettingsSnapshot(data.settings);
      }

      connectWebSocket();
    } catch (_) {
      connLed.className = "led offline";
      connStatus.textContent = "Reconnecting…";
      retryLoadTimer = setTimeout(loadInitialData, 2000);
    }
  }

  function applySettingsSnapshot(s) {
    currentSettings = s;
    currentRoomName = s.room_name || "Home Walkie-Talkie";
    currentRoomPinRequired = !!s.pin_enabled;
    updateRoomHeaderUi();
    renderQuickPhrases(s.quick_phrases);
  }

  function clearWsTimers() {
    clearTimeout(wsConnectTimer);
    clearInterval(wsPingTimer);
    clearTimeout(wsPongTimer);
    wsConnectTimer = 0;
    wsPingTimer = 0;
    wsPongTimer = 0;
  }

  // WebSocket connection
  function connectWebSocket() {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    clearWsTimers();
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const tokenPart = roomAuthToken ? `&token=${encodeURIComponent(roomAuthToken)}` : "";
    const url =
      `${proto}//${location.host}/ws?client_id=${encodeURIComponent(clientId)}` +
      `&name=${encodeURIComponent(deviceName)}&device=${encodeURIComponent(deviceType)}` +
      `&room=${encodeURIComponent(currentRoomId)}${tokenPart}`;

    connLed.className = "led";
    connStatus.textContent = "Connecting…";

    const socket = new WebSocket(url);
    ws = socket;
    ws.binaryType = "arraybuffer";

    // Guard against half-open / stalled wss:// handshakes on mobile networks
    wsConnectTimer = setTimeout(() => {
      if (ws === socket && socket.readyState === WebSocket.CONNECTING) {
        try {
          socket.close();
        } catch (_) {}
      }
    }, 8000);

    socket.onopen = () => {
      if (ws !== socket) return;
      clearTimeout(wsConnectTimer);
      wsConnectTimer = 0;
      connLed.className = "led online";
      connStatus.textContent = "Connected";
      syncWsAudioState();

      clearInterval(wsPingTimer);
      wsPingTimer = setInterval(() => {
        if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
        try {
          socket.send(JSON.stringify({ type: "ping" }));
          clearTimeout(wsPongTimer);
          wsPongTimer = setTimeout(() => {
            if (ws === socket && socket.readyState === WebSocket.OPEN) {
              try {
                socket.close();
              } catch (_) {}
            }
          }, 10000);
        } catch (_) {}
      }, 20000);
    };

    socket.onmessage = (ev) => {
      if (typeof ev.data !== "string") {
        if (activeSpeaker && activeSpeaker.client_id !== clientId) {
          playIncomingPcmFrame(ev.data, activeSpeaker.sample_rate || TARGET_RATE);
        }
        return;
      }

      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (_) {
        return;
      }

      switch (msg.type) {
        case "welcome":
        case "presence":
          renderOnlineList(msg.online || []);
          if (msg.active_speaker !== undefined) {
            activeSpeaker = msg.active_speaker;
            updatePttUi();
            updateChannelBanner();
          }
          break;

        case "chat_message":
          if (msg.message) {
            renderMessage(msg.message, true);
            if (msg.message.sender_id !== clientId) {
              if (mainGrid && mainGrid.classList.contains("log-closed")) {
                unreadCount += 1;
                if (unreadBadge) {
                  unreadBadge.textContent = String(unreadCount);
                  unreadBadge.classList.remove("hidden");
                }
                if (msg.message.kind === "text") {
                  showToast(`💬 ${msg.message.sender_name}: ${msg.message.text}`);
                }
              }
              if (msg.auto_play && msg.message.audio_url) {
                queueAutoPlayClip(msg.message.audio_url);
              } else if (msg.message.kind === "text") {
                playMessageChime();
              }
            }
          }
          break;

        case "live_start":
          activeSpeaker = msg.speaker || null;
          if (activeSpeaker && activeSpeaker.client_id !== clientId) {
            resetPlayerStream();
            const ctx = ensureAudioContext();
            if (ctx.state !== "running") {
              markAudioLocked(`📡 Live voice from ${activeSpeaker.sender_name} — Tap here to hear in real time!`);
            } else {
              ensurePlayerNode().catch(() => {});
              playPttStartBeep();
            }
          }
          updatePttUi();
          updateChannelBanner();
          break;

        case "live_end":
          if (activeSpeaker && activeSpeaker.client_id !== clientId) {
            if (audioCtx && audioCtx.state === "running" && livePlayQueuedSamples > 0) {
              livePlayPrimed = true;
              flushLivePlaybackQueue(audioCtx);
            }
            const remMs = audioCtx
              ? Math.min(600, Math.max(0, Math.round((liveNextPlayTime - audioCtx.currentTime) * 1000)))
              : 0;
            clearTimeout(liveRogerTimer);
            liveRogerTimer = setTimeout(() => {
              playRogerBeep();
            }, remMs);
          }
          activeSpeaker = null;
          updatePttUi();
          updateChannelBanner();
          break;

        case "live_denied":
          showToast(msg.reason || "Channel busy");
          if (isRecording) {
            isHoldingPtt = false;
            isRecording = false;
            stopMicCapture();
            updatePttUi();
            updateChannelBanner();
          }
          break;

        case "settings_updated":
          if (msg.settings) applySettingsSnapshot(msg.settings);
          break;

        case "rooms_updated":
          if (!roomsModal.classList.contains("hidden")) {
            refreshRoomsList();
          }
          break;

        case "room_deleted":
          if (msg.room_id === currentRoomId) {
            showToast("Room was deleted — returning to Home");
            switchToRoom("home");
          }
          break;

        case "history_cleared":
          clearTimelineUi();
          showToast("History cleared");
          break;

        case "pong":
          clearTimeout(wsPongTimer);
          wsPongTimer = 0;
          break;

        case "error":
          showToast(msg.error || "Connection error");
          break;
      }
    };

    socket.onerror = () => {
      // onclose handles retry/UI
    };

    socket.onclose = (ev) => {
      if (ws !== socket) return;
      clearWsTimers();
      ws = null;
      connLed.className = "led offline";
      connStatus.textContent = "Reconnecting…";
      if (ev.code === 4401) {
        showPinPrompt(currentRoomName);
        return;
      }
      if (ev.code === 4404) {
        switchToRoom("home");
        return;
      }
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(connectWebSocket, 1500);
    };
  }

  // Wake Lock toggle
  async function toggleWakeLock() {
    if (!("wakeLock" in navigator)) {
      showToast("Wake Lock not supported in this browser");
      return;
    }
    if (wakeLock) {
      await wakeLock.release();
      wakeLock = null;
      btnWakeLock.textContent = "☀️ Screen: Normal";
      btnWakeLock.classList.remove("pill-ok");
      return;
    }
    try {
      wakeLock = await navigator.wakeLock.request("screen");
      btnWakeLock.textContent = "☀️ Screen: Awake";
      btnWakeLock.classList.add("pill-ok");
      wakeLock.addEventListener("release", () => {
        wakeLock = null;
        btnWakeLock.textContent = "☀️ Screen: Normal";
        btnWakeLock.classList.remove("pill-ok");
      });
    } catch (_) {
      showToast("Could not acquire Screen Wake Lock");
    }
  }

  // Settings Modal logic
  function populateSettingsModal() {
    const s = currentSettings || {};
    const titleEl = document.getElementById("settingsTitle");
    if (titleEl) {
      titleEl.textContent = `Settings — ${currentRoomName}`;
    }
    document.getElementById("setDeviceName").value = deviceName;
    document.getElementById("setRoomName").value = s.room_name || "Home Walkie-Talkie";
    document.getElementById("setPinCode").value = "";
    document.getElementById("setClearPin").checked = false;
    document.getElementById("setSaveLive").checked = s.save_live_clips !== false;
    document.getElementById("setLaptopSpeaker").checked = !!s.laptop_speaker;
    document.getElementById("setLaptopNotify").checked = s.laptop_notify !== false;
  }

  function populateLanModal() {
    const urls = (statusInfo && statusInfo.urls) || { http_setup: [], https: [], tailscale: [] };
    httpSetupLinks.innerHTML = "";
    httpsAppLinks.innerHTML = "";
    if (tailscaleAppLinks && tailscaleSection) {
      tailscaleAppLinks.innerHTML = "";
      const tsList = urls.tailscale || [];
      tailscaleSection.classList.toggle("hidden", tsList.length === 0);
      tsList.forEach((u) => {
        const a = document.createElement("a");
        a.href = u;
        a.target = "_blank";
        a.rel = "noopener";
        a.textContent = u;
        tailscaleAppLinks.appendChild(a);
      });
    }
    (urls.http_setup || []).forEach((u) => {
      const a = document.createElement("a");
      a.href = u;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = u;
      httpSetupLinks.appendChild(a);
    });
    (urls.https || []).forEach((u) => {
      const a = document.createElement("a");
      a.href = u;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = u;
      httpsAppLinks.appendChild(a);
    });
  }

  function setLogOpen(open) {
    if (!mainGrid) return;
    mainGrid.classList.toggle("log-closed", !open);
    if (btnToggleLog) {
      btnToggleLog.classList.toggle("pill-active", open);
    }
    if (open) {
      unreadCount = 0;
      if (unreadBadge) {
        unreadBadge.textContent = "0";
        unreadBadge.classList.add("hidden");
      }
      timeline.scrollTop = timeline.scrollHeight;
    }
  }

  // Event listeners
  btnAudioEnable.addEventListener("click", unlockAudioFromGesture);
  if (btnToggleLog) {
    btnToggleLog.addEventListener("click", () => {
      setLogOpen(mainGrid.classList.contains("log-closed"));
    });
  }
  if (btnCloseLog) {
    btnCloseLog.addEventListener("click", () => setLogOpen(false));
  }
  audioUnlockBar.addEventListener("click", unlockAudioFromGesture);
  if (btnGateEnableAudio) {
    btnGateEnableAudio.addEventListener("click", () => {
      gateDismissed = false;
      unlockAudioFromGesture();
    });
  }
  if (btnGateDismiss) {
    btnGateDismiss.addEventListener("click", () => {
      gateDismissed = true;
      audioGateModal.classList.add("hidden");
    });
  }
  ["click", "touchend", "mousedown", "keydown"].forEach((evtName) => {
    document.addEventListener(
      evtName,
      () => {
        if (!audioUnlocked || (audioCtx && audioCtx.state !== "running")) {
          unlockAudioFromGesture();
        }
      },
      { capture: true, passive: true }
    );
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      if (audioCtx && audioCtx.state !== "running") {
        audioCtx.resume().catch(() => {});
        if (audioCtx.state !== "running") {
          markAudioLocked("🔊 Tap here once to resume automatic real-time voice playback");
        }
      }
      if (pinModal.classList.contains("hidden")) {
        if (!ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING) {
          connectWebSocket();
        } else if (ws.readyState === WebSocket.OPEN) {
          try {
            ws.send(JSON.stringify({ type: "ping" }));
          } catch (_) {}
        }
      }
    }
  });
  window.addEventListener("online", () => {
    if (pinModal.classList.contains("hidden")) {
      connectWebSocket();
    }
  });
  btnWakeLock.addEventListener("click", toggleWakeLock);

  modeClipBtn.addEventListener("click", () => setPttMode("clip", true));
  modeLiveBtn.addEventListener("click", () => setPttMode("live", true));

  pttBtn.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    try {
      pttBtn.setPointerCapture(ev.pointerId);
    } catch (_) {}
    beginPtt();
  });
  pttBtn.addEventListener("pointerup", (ev) => {
    ev.preventDefault();
    endPtt();
  });
  pttBtn.addEventListener("pointercancel", () => endPtt());
  pttBtn.addEventListener("contextmenu", (ev) => ev.preventDefault());

  // Spacebar Push-to-Talk on Ubuntu desktop
  window.addEventListener("keydown", (ev) => {
    if (ev.code !== "Space" || ev.repeat) return;
    const tag = (document.activeElement && document.activeElement.tagName) || "";
    if (["INPUT", "TEXTAREA", "SELECT", "BUTTON"].includes(tag)) return;
    if (
      !pinModal.classList.contains("hidden") ||
      !settingsModal.classList.contains("hidden") ||
      !roomsModal.classList.contains("hidden")
    ) {
      return;
    }
    ev.preventDefault();
    beginPtt();
  });

  window.addEventListener("keyup", (ev) => {
    if (ev.code !== "Space") return;
    if (isHoldingPtt || isRecording) {
      ev.preventDefault();
      endPtt();
    }
  });

  textForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const val = textInput.value;
    if (!val.trim()) return;
    textInput.value = "";
    await sendTextMessage(val);
  });

  pinForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    pinError.classList.add("hidden");
    try {
      const resp = await apiFetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ room_id: currentRoomId, pin: pinInput.value }),
      });
      if (resp.ok) {
        const data = await resp.json().catch(() => ({}));
        saveAuthToken(data.auth_token);
        pinModal.classList.add("hidden");
        pinInput.value = "";
        await loadInitialData();
      } else {
        pinError.textContent = "Incorrect PIN. Please try again.";
        pinError.classList.remove("hidden");
      }
    } catch (_) {
      pinError.textContent = "Network error connecting to server. Please try again.";
      pinError.classList.remove("hidden");
    }
  });

  if (btnPinSwitchRoom) {
    btnPinSwitchRoom.addEventListener("click", async () => {
      pinModal.classList.add("hidden");
      await refreshRoomsList();
      roomsModal.classList.remove("hidden");
    });
  }

  if (btnRooms) {
    btnRooms.addEventListener("click", async () => {
      await refreshRoomsList();
      roomsModal.classList.remove("hidden");
    });
  }

  if (createRoomForm) {
    createRoomForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const name = newRoomName.value.trim();
      const pin = newRoomPin.value.trim();
      if (!name) return;
      try {
        const resp = await apiFetch("/api/rooms", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, pin }),
        });
        if (resp.ok) {
          const data = await resp.json();
          saveAuthToken(data.auth_token);
          newRoomName.value = "";
          newRoomPin.value = "";
          roomsModal.classList.add("hidden");
          await switchToRoom(data.room.id);
          showToast(`Created & joined ${data.room.name}`);
        } else {
          const err = await resp.json().catch(() => ({}));
          showToast(err.error || "Could not create room");
        }
      } catch (_) {
        showToast("Network error creating room");
      }
    });
  }

  btnLanInfo.addEventListener("click", () => {
    populateLanModal();
    lanModal.classList.remove("hidden");
  });

  btnSettings.addEventListener("click", () => {
    populateSettingsModal();
    settingsModal.classList.remove("hidden");
  });

  document.querySelectorAll(".close-modal").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById(btn.dataset.close).classList.add("hidden");
    });
  });

  settingsForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const newName = document.getElementById("setDeviceName").value.trim();
    if (newName && newName !== deviceName) {
      deviceName = newName;
      localStorage.setItem("walkie_device_name", deviceName);
      deviceLabel.textContent = deviceName;
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "rename", name: deviceName }));
      }
    }

    const payload = {
      room_id: currentRoomId,
      room_name: document.getElementById("setRoomName").value.trim() || currentRoomName,
      pin_code: document.getElementById("setPinCode").value,
      clear_pin: document.getElementById("setClearPin").checked,
      save_live_clips: document.getElementById("setSaveLive").checked,
      laptop_speaker: document.getElementById("setLaptopSpeaker").checked,
      laptop_notify: document.getElementById("setLaptopNotify").checked,
    };

    const resp = await apiFetch(`/api/settings?room=${encodeURIComponent(currentRoomId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    if (resp.ok) {
      const data = await resp.json();
      saveAuthToken(data.auth_token);
      applySettingsSnapshot(data.settings);
      settingsModal.classList.add("hidden");
      showToast("Settings saved");
    } else {
      showToast("Failed to save settings");
    }
  });

  document.getElementById("btnClearHistory").addEventListener("click", async () => {
    const resp = await apiFetch(`/api/messages?room=${encodeURIComponent(currentRoomId)}`, { method: "DELETE" });
    if (resp.ok) {
      settingsModal.classList.add("hidden");
    }
  });

  // Boot
  async function init() {
    setPttMode(pttMode, false);
    ensureAudioContext();
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }

    await switchToRoom(currentRoomId);
  }

  init();
})();
