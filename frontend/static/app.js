(() => {
  const $ = (id) => document.getElementById(id);

  // State
  let liveWs = null;
  let isLiveActive = false;
  let starting = false, voiceAttempt = 0, voiceTimeout, ringTimeout;
  let voiceError = "", liveKeepaliveTimer = null, liveReconnectTimer = null;
  let userStoppedVoice = false, liveReconnectCount = 0, liveFatalError = false;
  let screenLock;
  async function keepAwake() {
    if (!isLiveActive || document.hidden || screenLock || !navigator.wakeLock) return;
    try {
      const lock = await navigator.wakeLock.request("screen");
      if (!isLiveActive) { await lock.release(); return; }
      screenLock = lock;
      lock.addEventListener("release", () => { if (screenLock === lock) screenLock = null; });
    } catch (_) {}
  }
  function resumeVoice(fromGesture = false) {
    if ((!isLiveActive && !starting) || document.hidden) return;
    keepAwake();
    if (playCtx && playCtx.state !== "running") {
      ensurePlayContext(fromGesture);
    } else if (fromGesture) {
      ensurePlayContext(true);
    }
    if (captureCtx && captureCtx !== playCtx && captureCtx.state !== "running") {
      captureCtx.resume().catch(() => {});
    }
  }
  document.addEventListener("visibilitychange", () => resumeVoice(false));
  document.addEventListener("pointerdown", () => resumeVoice(true), {passive:true});
  document.addEventListener("keydown", () => resumeVoice(true), {passive:true});
  let isMuted = false;
  let micStream = null;
  let captureCtx = null;
  let workletNode = null;
  let captureGain = null;
  let scriptProcessorNode = null;

  let playCtx = null;
  let playGain = null;
  let nextPlayTime = 0;
  let activeSources = [];
  let pendingPcmChunks = [];
  let audioUnlockWarned = false;

  let pcVisionTimer = null;
  let camStream = null;
  let camTimer = null;
  let currentOrigRes = { w: 1920, h: 1080 };

  let currentUserMsgEl = null;
  let currentCRUCIMsgEl = null;

  let eventsWs = null;
  let activeIncomingCall = null;
  let ringInterval = null;
  let ringCtx = null;
  let ringGeneration = 0;
  let activeRingNodes = [];
  const tabClientId =
    (window.crypto && typeof window.crypto.randomUUID === "function")
      ? window.crypto.randomUUID()
      : Math.random().toString(36).slice(2, 12);
  const deviceLabel = /iPhone|iPad|iPod/i.test(navigator.userAgent)
    ? "iPhone / iOS"
    : /Android/i.test(navigator.userAgent)
      ? "Android"
      : /Windows/i.test(navigator.userAgent)
        ? "Mac"
        : /Mac/i.test(navigator.userAgent)
          ? "Mac"
          : "Browser";
  const renderedMessageIds = new Set();

  async function ensureRingContext() {
    if (!ringCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return null;
      ringCtx = new AudioCtx();
    }
    if (ringCtx.state === "suspended") {
      try {
        await ringCtx.resume();
      } catch (_) {}
    }
    return ringCtx;
  }

  function unlockRingAudioOnce() {
    ensureRingContext();
  }
  document.addEventListener("pointerdown", unlockRingAudioOnce, { once: true, passive: true });
  document.addEventListener("keydown", unlockRingAudioOnce, { once: true, passive: true });

  // --- Auth & Backend Endpoint Resolution ---
  const TOKEN_KEY = "cruci_token";
  let API_BASE = "";
  let WS_BASE = `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}`;
  let authToken = "";
  let hasCloudConfig = false;
  let autoStreamEnabled = false;
  let pcOnline = false;
  let activeDeviceId = "";
  try {
    authToken = localStorage.getItem(TOKEN_KEY) || "";
  } catch (_) {}

  function apiUrl(path) {
    return (path.startsWith("/") && API_BASE) ? `${API_BASE}${path}` : path;
  }

  function wsUrl(pathWithQuery) {
    let full = `${WS_BASE}${pathWithQuery}`;
    if (authToken) {
      const sep = full.includes("?") ? "&" : "?";
      full += `${sep}token=${encodeURIComponent(authToken)}`;
    }
    return full;
  }

  function authHeaders(extra = {}) {
    const h = { ...extra };
    if (authToken) {
      h["Authorization"] = `Bearer ${authToken}`;
    }
    return h;
  }

  async function _probeBackend(base, timeoutMs = 4500) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const hRes = await fetch(`${base}/api/health`, { cache: "no-store", signal: ctrl.signal });
      clearTimeout(timer);
      return hRes.ok;
    } catch (_) {
      clearTimeout(timer);
      return false;
    }
  }

  async function resolveBackendBase() {
    const host = location.hostname || "";
    const isPortalHost = host.endsWith(".web.app") || host.endsWith(".firebaseapp.com");
    if (!isPortalHost) {
      API_BASE = "";
      WS_BASE = `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}`;
      return true;
    }
    try {
      const cfgRes = await fetch(`/config.json?ts=${Date.now()}`, { cache: "no-store" });
      if (!cfgRes.ok) throw new Error("Missing portal config.json");
      const cfg = await cfgRes.json();
      const cloudUrl = String(cfg.cloudUrl || "").trim().replace(/\/+$/, "");
      const tunnelUrl = String(cfg.tunnelUrl || "").trim().replace(/\/+$/, "");
      hasCloudConfig = Boolean(cloudUrl);

      if (cloudUrl) {
        API_BASE = cloudUrl;
        WS_BASE = cloudUrl.replace(/^http/i, "ws");
        if (await _probeBackend(cloudUrl, 95000)) return true;
        if (tunnelUrl && await _probeBackend(tunnelUrl, 4500)) {
          API_BASE = tunnelUrl;
          WS_BASE = tunnelUrl.replace(/^http/i, "ws");
          return true;
        }
        return false;
      }

      if (!tunnelUrl) throw new Error("Backend URL not configured.");
      API_BASE = tunnelUrl;
      WS_BASE = tunnelUrl.replace(/^http/i, "ws");
      return await _probeBackend(tunnelUrl, 4500);
    } catch (_) {
      return false;
    }
  }

  async function api(url, opts = {}) {
    const res = await fetch(apiUrl(url), {
      credentials: "include",
      ...opts,
      headers: authHeaders({ "Content-Type": "application/json", ...(opts.headers || {}) }),
    });
    if (res.status === 401) {
      authToken = "";
      try { localStorage.removeItem(TOKEN_KEY); } catch (_) {}
      $("auth-overlay").classList.remove("hidden");
      throw new Error("Authentication required");
    }
    return res;
  }

  async function initAuth() {
    const reachable = await resolveBackendBase();
    if (!reachable) {
      $("auth-overlay").classList.remove("hidden");
      $("auth-error").textContent = hasCloudConfig
        ? "CRUCI cloud server is waking up or unreachable. Wait a few seconds and tap Unlock or refresh."
        : "Backend is offline. Run Start CRUCI.command on your Mac (or set cloudUrl in hosting/config.json), then refresh.";
      return;
    }
    try {
      const res = await fetch(apiUrl("/api/auth/status"), {
        credentials: "include",
        headers: authHeaders(),
      });
      const data = await res.json();
      if (!data.authenticated) {
        $("auth-overlay").classList.remove("hidden");
      } else {
        $("auth-overlay").classList.add("hidden");
        await bootstrapApp();
      }
    } catch (_) {
      $("auth-overlay").classList.remove("hidden");
      $("auth-error").textContent = "Could not reach backend server. Wait a few seconds and try again.";
    }
  }

  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    unlockRingAudioOnce();
    $("auth-error").textContent = "";
    const pin = $("pin-input").value.trim();
    if (!API_BASE) {
      await resolveBackendBase();
    }
    try {
      const res = await fetch(apiUrl("/api/auth/login"), {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin }),
      });
      if (!res.ok) {
        $("auth-error").textContent = "Enter the private PIN you created at first launch.";
        return;
      }
      const data = await res.json();
      if (data.token) {
        authToken = data.token;
        try { localStorage.setItem(TOKEN_KEY, authToken); } catch (_) {}
      }
      $("pin-input").value = "";
      $("auth-overlay").classList.add("hidden");
      await bootstrapApp();
    } catch (_) {
      $("auth-error").textContent = "Cannot connect to Mac backend. Verify CRUCI is running.";
    }
  });

  // --- Tabs (Mobile) ---
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $("tab-" + btn.dataset.tab).classList.add("active");
    });
  });

  // --- Feed helpers ---
  let noticeTimeout;
  function appendMsg(role, text, extraHtml = "") {
    if(role==="tool" && !document.body.classList.contains("thread") && !/^⚙|^Live session ready/.test(text)){
      $("notice").textContent=String(text).slice(0,190);
      clearTimeout(noticeTimeout);
      noticeTimeout=setTimeout(()=>$("notice").textContent="",5000);
    }
    const feed = $("chat-feed");
    const div = document.createElement("div");
    div.className = `msg ${role}`;
    div.textContent = text;
    if (extraHtml) {
      const wrap = document.createElement("div");
      wrap.innerHTML = extraHtml;
      div.appendChild(wrap);
    }
    if (role === "tool" && text.length > 170 && !extraHtml) {
      const details=document.createElement("details"), label=document.createElement("summary");
      label.textContent="Tool details";
      details.append(label,...div.childNodes); div.append(details);
    }
    feed.appendChild(div);
    feed.scrollTop = feed.scrollHeight;
    return div;
  }

  function updateStreamingMsg(role, text) {
    const feed = $("chat-feed");
    if (role === "user") {
      if (!currentUserMsgEl) {
        currentUserMsgEl = appendMsg("user", text);
      } else {
        currentUserMsgEl.textContent += text;
      }
    } else {
      if (!currentCRUCIMsgEl) {
        currentCRUCIMsgEl = appendMsg("cruci", text);
      } else {
        currentCRUCIMsgEl.textContent += text;
      }
    }
    feed.scrollTop = feed.scrollHeight;
  }

  function setOrbState(state, statusText) {
    const orb = $("voice-orb");
    orb.classList.remove("listening", "speaking", "working");
    if (state) orb.classList.add(state);
    if (statusText) $("orb-status").textContent = statusText;
    const dot = $("conn-dot");
    dot.classList.remove("live", "busy");
    if (isLiveActive) dot.classList.add(state === "working" ? "busy" : "live");
    $("conn-label").textContent = isLiveActive ? `Live · ${statusText}` : "Standby · Ready";
  }

  // --- Audio Playback (24kHz PCM16 with instant barge-in clear) ---
  function setIosAudioSession(mode) {
    if (deviceLabel !== "iPhone / iOS") return;
    try {
      if (navigator.audioSession && navigator.audioSession.type !== mode) {
        navigator.audioSession.type = mode;
      }
    } catch (_) {}
  }

  function _createAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;
    try {
      return new AudioCtx({ latencyHint: "interactive" });
    } catch (_) {
      return new AudioCtx();
    }
  }

  function _unlockPlayContextGraph() {
    if (!playCtx || !playGain) return;
    try {
      const silent = playCtx.createBuffer(1, 1, 24000);
      const src = playCtx.createBufferSource();
      src.buffer = silent;
      src.connect(playGain);
      src.start(0);
    } catch (_) {}
  }

  function flushPendingPcm() {
    if (!playCtx || playCtx.state !== "running" || !pendingPcmChunks.length) return;
    audioUnlockWarned = false;
    const queued = pendingPcmChunks.splice(0, pendingPcmChunks.length);
    for (const buf of queued) {
      schedulePCM24k(buf);
    }
  }

  function ensurePlayContext(unlock = false) {
    if (!playCtx || playCtx.state === "closed") {
      playCtx = _createAudioContext();
      playGain = null;
      if (playCtx) {
        playCtx.onstatechange = () => {
          if (playCtx && playCtx.state === "running") {
            flushPendingPcm();
          }
        };
      }
    }
    if (playCtx && !playGain) {
      playGain = playCtx.createGain();
      playGain.gain.value = 1.0;
      playGain.connect(playCtx.destination);
      window.cruciAura?.output(playGain);
    }
    if (playCtx && unlock) {
      _unlockPlayContextGraph();
    }
    if (playCtx && playCtx.state !== "running") {
      playCtx.resume().then(() => flushPendingPcm()).catch(() => {});
    }
  }

  function ensureCaptureContext() {
    setIosAudioSession("play-and-record");
    ensurePlayContext(true);
    if (deviceLabel === "iPhone / iOS") {
      captureCtx = playCtx;
      return;
    }
    if (!captureCtx || captureCtx.state === "closed" || captureCtx === playCtx) {
      captureCtx = _createAudioContext();
    }
    if (captureCtx && captureCtx.state !== "running") {
      captureCtx.resume().catch(() => {});
    }
  }

  function clearPlaybackQueue() {
    window.cruciAura?.interrupt();
    pendingPcmChunks = [];
    for (const src of activeSources) {
      try { src.stop(); } catch (_) {}
    }
    activeSources = [];
    if (playCtx) {
      nextPlayTime = playCtx.currentTime;
    }
  }

  function schedulePCM24k(arrayBuffer) {
    const sampleCount = Math.floor((arrayBuffer?.byteLength || 0) / 2);
    if (sampleCount <= 0 || !playCtx || !playGain) return;

    const int16 = new Int16Array(arrayBuffer, 0, sampleCount);
    const float32 = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i++) {
      float32[i] = int16[i] / 32768.0;
    }
    const audioBuf = playCtx.createBuffer(1, float32.length, 24000);
    audioBuf.copyToChannel(float32, 0);

    const source = playCtx.createBufferSource();
    source.buffer = audioBuf;
    source.connect(playGain);

    const now = playCtx.currentTime;
    if (!Number.isFinite(nextPlayTime) || nextPlayTime < now + 0.01 || nextPlayTime > now + 15) {
      nextPlayTime = now + 0.04;
    }
    source.start(nextPlayTime);
    nextPlayTime += audioBuf.duration;

    activeSources.push(source);
    source.onended = () => {
      activeSources = activeSources.filter((s) => s !== source);
      if (activeSources.length === 0 && isLiveActive && !pendingPcmChunks.length) {
        setOrbState("listening", "Listening (Tamil / English)...");
      }
    };
  }

  function enqueuePCM24k(arrayBuffer) {
    ensurePlayContext(false);
    if (!playCtx || !playGain || !arrayBuffer || arrayBuffer.byteLength < 2) return;
    if (playCtx.state !== "running") {
      if (pendingPcmChunks.length >= 120) pendingPcmChunks.shift();
      pendingPcmChunks.push(arrayBuffer.slice(0));
      if (!audioUnlockWarned) {
        audioUnlockWarned = true;
        setOrbState("speaking", "Tap anywhere to unmute CRUCI voice");
        appendMsg("tool", "🔇 Browser paused speaker playback — click or tap anywhere to hear CRUCI.");
      }
      playCtx.resume().then(() => flushPendingPcm()).catch(() => {});
      return;
    }
    flushPendingPcm();
    schedulePCM24k(arrayBuffer);
  }

  // --- Live Session (Gemini Live API over WebSocket) ---
  function sendDownsampledPCM16(floatSamples, inputRate, targetRate = 16000) {
    if (isMuted || !liveWs || liveWs.readyState !== WebSocket.OPEN || !floatSamples.length) return;
    const ratio = inputRate / targetRate;
    const outLen = Math.max(1, Math.floor(floatSamples.length / ratio));
    const pcm16 = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const srcIdx = i * ratio;
      const idx0 = Math.floor(srcIdx);
      const idx1 = Math.min(idx0 + 1, floatSamples.length - 1);
      const frac = srcIdx - idx0;
      const sample = floatSamples[idx0] * (1 - frac) + floatSamples[idx1] * frac;
      const clamped = Math.max(-1, Math.min(1, sample));
      pcm16[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    }
    liveWs.send(pcm16.buffer);
  }

  async function startLiveSession(callId = "") {
    if (isLiveActive || starting) return;
    const attempt = ++voiceAttempt;
    starting = true;
    voiceError = "";
    userStoppedVoice = false;
    liveFatalError = false;
    liveReconnectCount = 0;
    if (liveReconnectTimer) { clearTimeout(liveReconnectTimer); liveReconnectTimer = null; }
    $("toggle-live-btn").textContent = "Cancel";
    setOrbState("working", callId ? "Answering 2-Way Call..." : "Connecting to CRUCI Live...");

    // Create & unlock audio contexts synchronously inside the tap gesture for iPhone/iOS Safari
    try {
      ensureCaptureContext();
      if (!captureCtx) throw Error("Web Audio unavailable");
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      if (attempt !== voiceAttempt) { stream.getTracks().forEach(t => t.stop()); return; }
      micStream = stream;
      micStream.getAudioTracks()[0].onended = () => {
        if (attempt === voiceAttempt) {
          userStoppedVoice = true;
          voiceError = "Microphone interrupted. Tap Start Live Voice again.";
          stopLiveSession();
        }
      };
    } catch (err) {
      if (attempt !== voiceAttempt) return;
      starting = false;
      $("toggle-live-btn").textContent = "Start live voice";
      if (captureCtx && captureCtx !== playCtx) { try { captureCtx.close(); } catch (_) {} }
      if (playCtx) { try { playCtx.close(); } catch (_) {} }
      captureCtx = null; playCtx = null; playGain = null;
      setIosAudioSession("playback");
      setOrbState("", "Allow microphone access for CRUCI in Safari, then tap Start Live Voice.");
      appendMsg("tool", "Mic error: " + err.message);
      return;
    }

    const startMic = async () => {
      ensureCaptureContext();
      if (playCtx && playCtx.state === "suspended") {
        playCtx.resume().then(() => flushPendingPcm()).catch(() => {});
      }
      if (captureCtx && captureCtx.state === "suspended") {
        await captureCtx.resume();
      }
      if (attempt !== voiceAttempt || userStoppedVoice) return;
      if (!workletNode && !scriptProcessorNode) {
        const source = captureCtx.createMediaStreamSource(micStream);
        window.cruciAura?.input(source);
        captureGain = captureCtx.createGain();
        captureGain.gain.value = 0;

        let usedWorklet = false;
        if (captureCtx.audioWorklet && typeof AudioWorkletNode !== "undefined") {
          try {
            await captureCtx.audioWorklet.addModule("/static/audio-processor.js?v=5");
            if (attempt !== voiceAttempt || userStoppedVoice) return;
            workletNode = new AudioWorkletNode(captureCtx, "cruci-pcm-processor", {
              processorOptions: { targetRate: 16000 },
            });
            workletNode.port.onmessage = (ev) => {
              if (!isMuted && liveWs && liveWs.readyState === WebSocket.OPEN && liveWs.bufferedAmount < 64000) {
                liveWs.send(ev.data);
              }
            };
            source.connect(workletNode);
            // Connecting through a 0-gain node keeps iOS Safari WebKit clocking the AudioWorklet
            workletNode.connect(captureGain);
            captureGain.connect(captureCtx.destination);
            usedWorklet = true;
          } catch (_) {
            workletNode = null;
          }
        }

        if (attempt !== voiceAttempt || userStoppedVoice) return;
        if (!usedWorklet && typeof captureCtx.createScriptProcessor === "function") {
          scriptProcessorNode = captureCtx.createScriptProcessor(2048, 1, 1);
          scriptProcessorNode.onaudioprocess = (ev) => {
            sendDownsampledPCM16(ev.inputBuffer.getChannelData(0), captureCtx.sampleRate, 16000);
          };
          source.connect(scriptProcessorNode);
          scriptProcessorNode.connect(captureGain);
          captureGain.connect(captureCtx.destination);
        }

        if (!usedWorklet && !scriptProcessorNode) throw Error("No microphone processor available");
      }
      starting = false;
      clearTimeout(voiceTimeout);
      isLiveActive = true;
      keepAwake();
      $("toggle-live-btn").textContent = "Stop voice";
      $("toggle-live-btn").classList.add("active");
      $("mute-mic-btn").classList.remove("hidden");
      setOrbState(isMuted ? "" : "listening", isMuted ? "Mic muted" : "Listening (Tamil / English)...");
    };

    const openLiveSocket = (activeCallId = "") => {
      if (attempt !== voiceAttempt || userStoppedVoice || !micStream) return;
      const params = new URLSearchParams();
      if (activeCallId) params.set("call_id", activeCallId);
      params.set("device", deviceLabel);
      params.set("client_id", tabClientId);
      const socket = new WebSocket(wsUrl(`/ws/live?${params.toString()}`));
      socket.binaryType = "arraybuffer";
      liveWs = socket;

      clearTimeout(voiceTimeout);
      voiceTimeout = setTimeout(() => {
        if (socket === liveWs && socket.readyState !== WebSocket.OPEN) {
          try { socket.close(); } catch (_) {}
        }
      }, 35000);

      socket.onmessage = async (ev) => {
        if (socket !== liveWs) return;
        if (ev.data instanceof ArrayBuffer) {
          setOrbState("speaking", "CRUCI speaking...");
          enqueuePCM24k(ev.data);
          return;
        }
        if (typeof Blob !== "undefined" && ev.data instanceof Blob) {
          const buf = await ev.data.arrayBuffer();
          if (socket !== liveWs) return;
          setOrbState("speaking", "CRUCI speaking...");
          enqueuePCM24k(buf);
          return;
        }
        let msg;
        try { msg = JSON.parse(ev.data); } catch { return; }

        if (msg.type === "pong") {
          return;
        } else if (msg.type === "ready") {
          const wasReconnect = liveReconnectCount > 0;
          liveReconnectCount = 0;
          if (liveKeepaliveTimer) clearInterval(liveKeepaliveTimer);
          liveKeepaliveTimer = setInterval(() => {
            if (liveWs === socket && socket.readyState === WebSocket.OPEN) {
              try { socket.send(JSON.stringify({ type: "keepalive" })); } catch (_) {}
            }
          }, 15000);
          try {
            await startMic();
          } catch (err) {
            if (socket === liveWs) {
              userStoppedVoice = true;
              appendMsg("tool", "Audio setup error: " + err.message);
              stopLiveSession();
            }
            return;
          }
          const persona = msg.voice === "Sulafat" ? "FRIDAY" : (msg.voice || "");
          if (wasReconnect) {
            appendMsg("tool", "✅ Voice link restored.");
          } else {
            appendMsg("tool", `Live session ready (${msg.model} · ${msg.language}${persona ? ` · ${persona}` : ""})`);
          }
        } else if (msg.type === "reconnecting") {
          setOrbState("working", msg.message || "Refreshing voice link...");
        } else if (msg.type === "interrupted") {
          clearPlaybackQueue();
          currentCRUCIMsgEl = null;
          setOrbState("listening", "Listening (interrupted)...");
        } else if (msg.type === "turn_complete") {
          currentUserMsgEl = null;
          currentCRUCIMsgEl = null;
          if (activeSources.length === 0 && isLiveActive) {
            setOrbState("listening", "Listening (Tamil / English)...");
          }
        } else if (msg.type === "transcript_user") {
          updateStreamingMsg("user", msg.text || "");
        } else if (msg.type === "transcript_model") {
          updateStreamingMsg("cruci", msg.text || "");
        } else if (msg.type === "tool_start") {
          setOrbState("working", `Running ${msg.tool}...`);
          appendMsg("tool", `⚙️ Running ${msg.tool}(${JSON.stringify(msg.args || {})})`);
        } else if (msg.type === "tool_result") {
          let extra = "";
          if (msg.screenshot_b64) {
            const url = "data:image/jpeg;base64," + msg.screenshot_b64;
            updateScreenPreview(url, msg.result?.original_resolution || msg.original_resolution);
            extra = buildScreenshotHtml(msg.screenshot_b64, msg.saved_path, msg.saved_name);
          }
          const summary = JSON.stringify(msg.result || {}).slice(0, 320);
          const icon = msg.status === "ok" ? "✅" : "❌";
          appendMsg("tool", `${icon} ${msg.tool} (${msg.status}): ${summary}`, extra);
          scheduleRefreshOps();
        } else if (msg.type === "pc_frame") {
          if (msg.jpeg_b64) {
            updateScreenPreview("data:image/jpeg;base64," + msg.jpeg_b64, msg.resolution);
          }
        } else if (msg.type === "error") {
          appendMsg("tool", "❌ " + msg.message);
          voiceError = msg.message;
          if (/GEMINI_API_KEY|Unauthorized|Call already answered|Call ended|1007|not supported/i.test(String(msg.message || ""))) {
            liveFatalError = true;
          }
          setOrbState("", msg.message);
        }
      };

      socket.onclose = (ev) => {
        if (liveKeepaliveTimer) { clearInterval(liveKeepaliveTimer); liveKeepaliveTimer = null; }
        clearTimeout(voiceTimeout);
        if (socket !== liveWs || attempt !== voiceAttempt) return;
        const fatalCode = ev && (ev.code === 4401 || ev.code === 1008);
        if (userStoppedVoice || liveFatalError || fatalCode || !micStream || liveReconnectCount >= 6) {
          voiceError ||= "Call ended. Tap Start Live Voice to reconnect.";
          stopLiveSession(true);
          return;
        }
        liveReconnectCount += 1;
        const delayMs = Math.min(5000, 700 * liveReconnectCount);
        setOrbState("working", `Reconnecting voice (${liveReconnectCount}/6)...`);
        if (liveReconnectCount === 1) {
          appendMsg("tool", "🔄 Voice connection interrupted — reconnecting automatically...");
        }
        liveReconnectTimer = setTimeout(() => {
          liveReconnectTimer = null;
          openLiveSocket("");
        }, delayMs);
      };
    };

    openLiveSocket(callId);
  }

  function stopLiveSession(fromClose = false) {
    userStoppedVoice = true;
    ++voiceAttempt;
    starting = false;
    clearTimeout(voiceTimeout);
    if (liveKeepaliveTimer) { clearInterval(liveKeepaliveTimer); liveKeepaliveTimer = null; }
    if (liveReconnectTimer) { clearTimeout(liveReconnectTimer); liveReconnectTimer = null; }
    screenLock?.release().catch(() => {});
    screenLock = null;
    isLiveActive = false;
    isMuted = false;
    stopPcVision();
    stopCamVision();
    clearPlaybackQueue();

    if (workletNode) { try { workletNode.disconnect(); } catch (_) {} workletNode = null; }
    if (scriptProcessorNode) { try { scriptProcessorNode.disconnect(); } catch (_) {} scriptProcessorNode = null; }
    if (captureGain) { try { captureGain.disconnect(); } catch (_) {} captureGain = null; }
    if (captureCtx) { try { captureCtx.close(); } catch (_) {} captureCtx = null; }
    if (playGain) { try { playGain.disconnect(); } catch (_) {} playGain = null; }
    if (playCtx && playCtx.state !== "closed") { try { playCtx.close(); } catch (_) {} }
    setIosAudioSession("playback");
    if (micStream) {
      micStream.getTracks().forEach((t) => t.stop());
      micStream = null;
    }
    window.cruciAura?.reset();
    playCtx = null; nextPlayTime = 0; pendingPcmChunks = []; audioUnlockWarned = false;
    if (!fromClose && liveWs && liveWs.readyState <= WebSocket.OPEN) {
      liveWs.close();
    }
    liveWs = null;
    $("toggle-live-btn").textContent = "Start live voice";
    $("toggle-live-btn").classList.remove("active");
    $("mute-mic-btn").classList.add("hidden");
    $("mute-mic-btn").textContent = "Mute";
    setOrbState("", voiceError || "What can I help you with today?");
  }

  $("toggle-live-btn").addEventListener("click", () => {
    if (starting || isLiveActive) stopLiveSession();
    else startLiveSession();
  });

  $("mute-mic-btn").addEventListener("click", () => {
    isMuted = !isMuted;
    window.cruciAura?.mute(isMuted);
    if (isMuted && liveWs && liveWs.readyState === WebSocket.OPEN) {
      liveWs.send(JSON.stringify({ type: "audio_stream_end" }));
    }
    $("mute-mic-btn").textContent = isMuted ? "Unmute" : "Mute";
    setOrbState(isMuted ? "" : "listening", isMuted ? "Mic muted" : "Listening...");
  });

  // --- Vision toggles (Mac Screen Stream & Phone/Web Camera) ---
  function startPcVision() {
    if (pcVisionTimer) return;
    $("pc-vision-btn").classList.add("active");
    pcVisionTimer = setInterval(async () => {
      if (liveWs && liveWs.readyState === WebSocket.OPEN) {
        liveWs.send(JSON.stringify({ type: "pc_screen_tick" }));
      } else {
        await captureScreenOnce();
      }
    }, 1400);
  }

  function stopPcVision() {
    if (pcVisionTimer) {
      clearInterval(pcVisionTimer);
      pcVisionTimer = null;
    }
    $("pc-vision-btn").classList.remove("active");
  }

  $("pc-vision-btn").addEventListener("click", () => {
    if (pcVisionTimer) stopPcVision();
    else startPcVision();
  });

  async function startCamVision() {
    if (camTimer) return;
    try {
      camStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "environment", width: { ideal: 640 } },
      });
      const video = $("cam-preview");
      video.srcObject = camStream;
      video.classList.remove("hidden");
      $("cam-vision-btn").classList.add("active");

      const canvas = document.createElement("canvas");
      canvas.width = 480;
      canvas.height = 360;
      const ctx = canvas.getContext("2d");

      camTimer = setInterval(() => {
        if (!liveWs || liveWs.readyState !== WebSocket.OPEN) return;
        ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
        const dataUrl = canvas.toDataURL("image/jpeg", 0.65);
        const b64 = dataUrl.split(",")[1];
        liveWs.send(JSON.stringify({ type: "video_frame", jpeg_b64: b64 }));
      }, 1200);
    } catch (err) {
      appendMsg("tool", "Camera error: " + err.message);
    }
  }

  function stopCamVision() {
    if (camTimer) { clearInterval(camTimer); camTimer = null; }
    if (camStream) { camStream.getTracks().forEach((t) => t.stop()); camStream = null; }
    $("cam-preview").classList.add("hidden");
    $("cam-vision-btn").classList.remove("active");
  }

  $("cam-vision-btn").addEventListener("click", () => {
    if (camTimer) stopCamVision();
    else startCamVision();
  });

  // --- Text Prompt & Quick Chips ---
  async function sendTextCommand(text) {
    if (!text.trim()) return;
    window.showThread();
    appendMsg("user", text);
    currentUserMsgEl = null;
    currentCRUCIMsgEl = null;

    if (liveWs && liveWs.readyState === WebSocket.OPEN) {
      ensurePlayContext(true);
      liveWs.send(JSON.stringify({ type: "text", text }));
      return;
    }

    // Fallback when Live mic is off: run text turn via REST API
    setOrbState("working", "Thinking & running tools...");
    try {
      const res = await api("/api/chat", {
        method: "POST",
        body: JSON.stringify({
          message: text,
          device_label: deviceLabel,
          origin_client_id: tabClientId,
        }),
      });
      if (!res.ok) {
        const errText = await res.text().catch(() => "");
        throw new Error(`HTTP ${res.status}: ${errText.slice(0, 180) || "Server error"}`);
      }
      const data = await res.json();
      if (data.tool_events) {
        for (const ev of data.tool_events) {
          appendMsg("tool", `⚙️ ${ev.tool}: ${JSON.stringify(ev.result || {}).slice(0, 260)}`);
        }
      }
      if (data.screenshots && data.screenshots.length) {
        for (const s of data.screenshots) {
          if (!s.screenshot_b64) continue;
          updateScreenPreview("data:image/jpeg;base64," + s.screenshot_b64, s.original_resolution);
          const label = s.saved_name ? `📸 Screenshot: ${s.saved_name}` : "📸 Screenshot";
          appendMsg("tool", label, buildScreenshotHtml(s.screenshot_b64, s.saved_path, s.saved_name));
        }
      }
      appendMsg("cruci", data.reply || "(Done)");
      refreshOps();
    } catch (err) {
      appendMsg("tool", "❌ " + err.message);
    } finally {
      setOrbState("", "What can I help you with today?");
    }
  }

  $("text-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const val = $("text-input").value;
    $("text-input").value = "";
    sendTextCommand(val);
  });

  document.querySelectorAll(".chip").forEach((c) => {
    c.addEventListener("click", () => sendTextCommand(c.dataset.prompt));
  });

  // --- Remote Mac Panel & Auto Live Screen ---
  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
  }

  function applyPcStatus(snap) {
    if (!snap) return;
    const wasOnline = pcOnline;
    pcOnline = Boolean(snap.pc_online);
    activeDeviceId = snap.active_device_id || "";
    const devs = Array.isArray(snap.devices) ? snap.devices : [];

    const pill = $("pc-online-pill");
    if (pill) {
      pill.classList.toggle("online", pcOnline);
      pill.classList.toggle("offline", !pcOnline);
      pill.textContent = pcOnline
        ? "Mac online"
        : "Mac offline";
    }

    const sel = $("pc-device-select");
    if (sel) {
      if (devs.length) {
        sel.innerHTML = devs
          .map((d) => `<option value="${escapeHtml(d.device_id)}">${d.local ? "🖥️" : "💻"} ${escapeHtml(d.device_name)} (Online)</option>`)
          .join("");
        if (activeDeviceId) sel.value = activeDeviceId;
      } else {
        sel.innerHTML = `<option value="">No Mac Online (Cloud Mode)</option>`;
      }
    }

    const mobileCard = $("mobile-pc-card");
    const mobileLabel = $("mobile-pc-label");
    if (mobileCard) {
      if (pcOnline) {
        if (mobileLabel) mobileLabel.textContent = `🟢 Live · ${snap.active_device_name || "Mac"}`;
      } else {
        mobileCard.classList.add("hidden");
      }
    }

    if (!pcOnline) {
      $("pc-screen-img").classList.add("hidden");
      $("pc-screen-placeholder").classList.remove("hidden");
      $("pc-screen-placeholder").textContent =
        "Mac / Laptop is offline. Cloud AI, voice, college docs & calling are active; turn on your Mac to view its screen automatically.";
      $("stat-cpu").textContent = "--%";
      $("stat-ram").textContent = "--%";
      $("stat-disk").textContent = "-- GB";
      $("stat-bat").textContent = "--";
      $("screen-res-label").textContent = "";
    } else if (!wasOnline || $("pc-screen-img").classList.contains("hidden")) {
      captureScreenOnce().catch(() => {});
      refreshSystemStats().catch(() => {});
    }
  }

  async function refreshPcDevices() {
    try {
      const res = await api("/api/pc/devices");
      const snap = await res.json();
      applyPcStatus(snap);
    } catch (_) {}
  }

  function updateScreenPreview(src, resStr, deviceName = "") {
    const img = $("pc-screen-img");
    img.src = src;
    img.classList.remove("hidden");
    $("pc-screen-placeholder").classList.add("hidden");
    const mImg = $("mobile-pc-screen-img");
    const mCard = $("mobile-pc-card");
    if (mImg && mCard) {
      mImg.src = src;
      mCard.classList.remove("hidden");
      if (deviceName && $("mobile-pc-label")) {
        $("mobile-pc-label").textContent = `🟢 Live · ${deviceName}`;
      }
    }
    if (resStr && resStr.includes("x")) {
      const [w, h] = resStr.split("x").map(Number);
      if (w && h) currentOrigRes = { w, h };
      $("screen-res-label").textContent = resStr;
    }
  }

  async function captureScreenOnce() {
    const res = await api("/api/pc/screenshot");
    const data = await res.json();
    if (data.base64_jpeg) {
      updateScreenPreview("data:image/jpeg;base64," + data.base64_jpeg, data.original_resolution);
    }
  }

  async function refreshSystemStats() {
    const res = await api("/api/pc/status");
    const s = await res.json();
    if (s.pc_online === false || s.cpu_percent === null || s.cpu_percent === undefined) {
      $("stat-cpu").textContent = "--%";
      $("stat-ram").textContent = "--%";
      $("stat-disk").textContent = "-- GB";
      $("stat-bat").textContent = "--";
      return;
    }
    $("stat-cpu").textContent = `${s.cpu_percent}%`;
    $("stat-ram").textContent = `${s.ram_percent}%`;
    $("stat-disk").textContent = `${s.disk_c_free_gb} GB`;
    $("stat-bat").textContent = s.battery_percent !== null && s.battery_percent !== undefined ? `${s.battery_percent}%` : "AC";
  }

  $("refresh-screen-btn").addEventListener("click", captureScreenOnce);
  $("refresh-sys-btn").addEventListener("click", refreshSystemStats);
  if ($("pc-online-pill")) {
    $("pc-online-pill").addEventListener("click", () => {
      switchTab("remote");
      refreshPcDevices();
      if (pcOnline) captureScreenOnce().catch(() => {});
    });
  }
  if ($("mobile-open-remote-btn")) {
    $("mobile-open-remote-btn").addEventListener("click", () => switchTab("remote"));
  }
  if ($("mobile-pc-screen-img")) {
    $("mobile-pc-screen-img").addEventListener("click", () => switchTab("remote"));
  }
  if ($("pc-device-select")) {
    $("pc-device-select").addEventListener("change", async (e) => {
      const device_id = e.target.value;
      if (!device_id) return;
      const res = await api("/api/pc/devices/select", {
        method: "POST",
        body: JSON.stringify({ device_id }),
      });
      const snap = await res.json();
      applyPcStatus(snap);
      captureScreenOnce().catch(() => {});
      refreshSystemStats().catch(() => {});
    });
  }
  if ($("auto-stream-btn")) {
    $("auto-stream-btn").addEventListener("click", () => {
      autoStreamEnabled = !autoStreamEnabled;
      $("auto-stream-btn").classList.toggle("active", autoStreamEnabled);
      $("auto-stream-btn").textContent = autoStreamEnabled ? "Auto live" : "Paused";
      if (eventsWs && eventsWs.readyState === WebSocket.OPEN) {
        eventsWs.send(JSON.stringify({ type: "subscribe_screen", enabled: autoStreamEnabled }));
      }
    });
  }
  if ($("expand-screen-btn")) {
    $("expand-screen-btn").addEventListener("click", () => {
      const box = $("pc-screen-img").closest(".screen-box");
      if (!box) return;
      const full = box.classList.toggle("fullscreen");
      $("expand-screen-btn").textContent = full ? "✕ Exit" : "⛶";
    });
  }

  $("pc-screen-img").addEventListener("click", async (e) => {
    if (!$("tap-click-toggle").checked) return;
    const img = $("pc-screen-img");
    const rect = img.getBoundingClientRect();
    const natW = img.naturalWidth || currentOrigRes.w;
    const natH = img.naturalHeight || currentOrigRes.h;
    // Compute exact rendered content box inside object-fit: contain
    const scale = Math.min(rect.width / natW, rect.height / natH);
    const drawW = natW * scale;
    const drawH = natH * scale;
    const offX = rect.left + (rect.width - drawW) / 2;
    const offY = rect.top + (rect.height - drawH) / 2;
    const normX = Math.max(0, Math.min(1, (e.clientX - offX) / drawW));
    const normY = Math.max(0, Math.min(1, (e.clientY - offY) / drawH));
    const targetX = Math.round(normX * currentOrigRes.w);
    const targetY = Math.round(normY * currentOrigRes.h);
    await api("/api/pc/mouse", {
      method: "POST",
      body: JSON.stringify({ action: "click", x: targetX, y: targetY }),
    });
    setTimeout(captureScreenOnce, 350);
  });

  $("remote-type-btn").addEventListener("click", async () => {
    const val = $("remote-type-input").value;
    if (!val) return;
    await api("/api/pc/keyboard", {
      method: "POST",
      body: JSON.stringify({ action: "paste_text", text: val }),
    });
    $("remote-type-input").value = "";
    setTimeout(captureScreenOnce, 300);
  });

  $("remote-open-btn").addEventListener("click", async () => {
    const val = $("remote-type-input").value.trim();
    if (!val) return;
    const res = await api("/api/pc/open", {
      method: "POST",
      body: JSON.stringify({ target: val }),
    });
    const data = await res.json();
    if (!data.ok) {
      appendMsg("tool", `❌ Open failed: ${data.error || val}`);
    }
    $("remote-type-input").value = "";
    setTimeout(captureScreenOnce, 500);
  });

  document.querySelectorAll(".hotkey-btn").forEach((b) => {
    b.addEventListener("click", async () => {
      const keys = b.dataset.keys.split(",");
      await api("/api/pc/keyboard", {
        method: "POST",
        body: JSON.stringify({ action: "hotkey", keys }),
      });
      setTimeout(captureScreenOnce, 350);
    });
  });

  // --- Phone Call Owner ---
  $("call-now-btn").addEventListener("click", async () => {
    unlockRingAudioOnce();
    const reason = prompt("What should CRUCI say when calling your phone?", "Hi! This is CRUCI. How can I help?");
    if (reason === null) return;
    const res = await api("/api/phone/call-now", {
      method: "POST",
      body: JSON.stringify({
        reason: "Owner requested call",
        spoken_brief: reason,
        caller_client_id: tabClientId,
      }),
    });
    const data = await res.json();
    if (data.ok) {
      if (data.provider === "internet") {
        appendMsg("tool", data.note || "Ringing CRUCI.");
      } else {
        appendMsg("tool", `📞 Placing call to ${data.to} (${data.provider} · ${data.mode || "initiated"})`);
      }
    } else {
      appendMsg("tool", `📞 Call error: ${data.error}`);
    }
    refreshOps();
  });

  let refreshOpsTimer = null;
  function scheduleRefreshOps(delayMs = 900) {
    if (refreshOpsTimer) clearTimeout(refreshOpsTimer);
    refreshOpsTimer = setTimeout(() => {
      refreshOpsTimer = null;
      refreshOps().catch(() => {});
    }, delayMs);
  }

  // --- College, Tasks, Reminders & Files ---
  async function refreshOps() {
    const [opsRes, filesRes] = await Promise.all([api("/api/ops"), api("/api/files")]);
    const ops = await opsRes.json();
    const files = await filesRes.json();

    const tasksEl = $("tasks-list");
    tasksEl.innerHTML = ops.tasks.length
      ? ops.tasks.map((t) => `<div class="item-row"><div><strong>${escapeHtml(t.title)}</strong><small>${t.status} · ${escapeHtml((t.result_summary || "").slice(0, 120))}</small></div></div>`).join("")
      : `<div class="muted">No background tasks yet.</div>`;

    const colEl = $("college-list");
    colEl.innerHTML = ops.college_items.length
      ? ops.college_items.map((c) => `<div class="item-row"><div><strong>${escapeHtml(c.title)}</strong><small>${escapeHtml(c.course || "General")} · Due: ${escapeHtml(c.due_date || "TBD")} · ${c.status}</small></div></div>`).join("")
      : `<div class="muted">No college items added yet.</div>`;

    const callEl = $("calls-list");
    const remHtml = ops.reminders.map((r) => `<div class="item-row"><div><strong>⏰ ${escapeHtml(r.title)}</strong><small>${r.status} · ${escapeHtml(r.remind_at_iso)}</small></div></div>`);
    const logHtml = ops.call_logs.map((l) => `<div class="item-row"><div><strong>📞 ${escapeHtml(l.to_number)}</strong><small>${l.provider} · ${l.status} · ${escapeHtml(l.reason)}</small></div></div>`);
    callEl.innerHTML = (remHtml.length || logHtml.length)
      ? [...remHtml, ...logHtml].join("")
      : `<div class="muted">No scheduled calls or call history yet.</div>`;

    const filesEl = $("files-list");
    filesEl.innerHTML = files.files.length
      ? files.files.map((f) => {
          const dlUrl = apiUrl(`/api/files/download?rel=${encodeURIComponent(f.rel_path)}${authToken ? `&token=${encodeURIComponent(authToken)}` : ""}`);
          return `<div class="item-row"><div><strong>${escapeHtml(f.name)}</strong><small>${escapeHtml(f.rel_path)}</small></div><a href="${dlUrl}" target="_blank">Download</a></div>`;
        }).join("")
      : `<div class="muted">Generated DOCX/PPTX/PDF files appear here.</div>`;

    const actEl = $("activity-list");
    if (actEl) {
      const acts = ops.activity || [];
      actEl.innerHTML = acts.length
        ? acts.map((a) => `<div class="item-row"><div><strong>${escapeHtml(a.action)}</strong><small>${escapeHtml(a.channel)} · ${escapeHtml(a.status)} · ${escapeHtml((a.details || "").slice(0, 120))}</small></div></div>`).join("")
        : `<div class="muted">No activity logs yet.</div>`;
    }
    return ops;
  }

  function renderPersistedMessage(m) {
    if (!m || (m.id && renderedMessageIds.has(m.id))) return;
    if (m.id) renderedMessageIds.add(m.id);
    if (m.tool_events && m.tool_events.length) {
      for (const ev of m.tool_events) {
        const summary = ev.summary || JSON.stringify(ev.result || {}).slice(0, 260);
        appendMsg("tool", `⚙️ ${ev.tool}: ${summary}`);
      }
    }
    const prefix = m.role === "user" && m.device_label ? `[${m.device_label}] ` : "";
    appendMsg(m.role === "user" ? "user" : "cruci", prefix + (m.content || ""));
  }

  $("refresh-ops-btn").addEventListener("click", refreshOps);
  $("refresh-files-btn").addEventListener("click", refreshOps);

  $("new-bg-task-btn").addEventListener("click", async () => {
    const title = prompt("Task title (e.g. AI Seminar PPT + Notes):");
    if (!title) return;
    const details = prompt("Describe everything CRUCI should research and build autonomously:");
    if (!details) return;
    await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({ title, prompt: details, call_on_complete: false }),
    });
    refreshOps();
  });

  $("new-college-btn").addEventListener("click", async () => {
    const title = prompt("Assignment / Exam title:");
    if (!title) return;
    const course = prompt("Course / Subject:") || "";
    const due_date = prompt("Due date (e.g. 2026-12-20):") || "";
    await api("/api/college", {
      method: "POST",
      body: JSON.stringify({ title, course, due_date }),
    });
    refreshOps();
  });

  $("new-reminder-btn").addEventListener("click", async () => {
    const title = prompt("Reminder title:");
    if (!title) return;
    const mins = Number(prompt("Call you in how many minutes? (e.g. 15)", "10"));
    if (!mins || mins <= 0) return;
    const msg = prompt("What should CRUCI say on the call?", `Reminder: ${title}`);
    await api("/api/reminders", {
      method: "POST",
      body: JSON.stringify({ title, message_to_speak: msg || title, delay_minutes: mins }),
    });
    refreshOps();
  });

  // --- Settings & Customization ---
  async function loadSettings() {
    const res = await api("/api/settings");
    const data = await res.json();
    const p = data.prefs;
    $("brand-name").textContent = p.assistant_name || "CRUCI";
    if(p.owner_name && !/^(boss|owner|user)$/i.test(p.owner_name)){
      const first=p.owner_name.trim().split(/\s+/)[0];
      document.querySelector("#welcome span").textContent=first;
      document.querySelector(".identity b").textContent=first.slice(0,1).toUpperCase();
      document.querySelector(".identity div").firstChild.textContent=first;
    }
    $("quick-lang").value = p.language_mode || "bilingual";

    const form = $("settings-form");
    for (const field of form.querySelectorAll('input[type=password]')) {
      field.value = "";
      const key = field.name.replace(/_override$/, "");
      field.placeholder = data.configured?.[key] ? "Configured ? leave blank to keep" : "Enter to update";
    }
    for (const [k, v] of Object.entries(p)) {
      const el = form.elements.namedItem(k);
      if (!el) continue;
      if (el.type === "checkbox") el.checked = Boolean(v);
      else el.value = v ?? "";
    }
  }

  $("quick-lang").addEventListener("change", async (e) => {
    await api("/api/settings", {
      method: "PUT",
      body: JSON.stringify({ language_mode: e.target.value }),
    });
    appendMsg("tool", `Language switched to ${e.target.value}.`);
    if (isLiveActive) {
      stopLiveSession();
      setTimeout(startLiveSession, 300);
    }
  });

  $("open-settings-btn").addEventListener("click", async () => {
    await loadSettings();
    $("settings-modal").classList.remove("hidden");
  });
  $("close-settings-btn").addEventListener("click", () => {
    $("settings-modal").classList.add("hidden");
  });

  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.target;
    const payload = {};
    for (const el of form.elements) {
      if (!el.name || (el.type === "password" && !el.value.trim())) continue;
      if (el.type === "checkbox") payload[el.name] = el.checked;
      else payload[el.name] = el.value;
    }
    await api("/api/settings", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    for (const el of form.querySelectorAll('input[type=password]')) el.value = "";
    $("settings-modal").classList.add("hidden");
    await loadSettings();
    appendMsg("tool", "✅ Settings saved.");
    if (isLiveActive) {
      stopLiveSession();
      setTimeout(startLiveSession, 300);
    }
  });

  // --- Incoming 2-Way Internet Call Ringtone & Push Events ---
  async function playRingToneBurst(gen = ringGeneration) {
    try {
      const ctx = await ensureRingContext();
      if (!ctx || ctx.state !== "running" || gen !== ringGeneration || !ringInterval) {
        return;
      }
      const now = ctx.currentTime + 0.02;
      // Classic smooth dual-tone telephone cadence (zero-crossing linear ramps prevent ticking/clicks)
      [0, 0.54].forEach((offset) => {
        const startAt = now + offset;
        const fadeOutAt = startAt + 0.37;
        const endAt = startAt + 0.42;
        const masterGain = ctx.createGain();
        masterGain.gain.setValueAtTime(0, startAt);
        masterGain.gain.linearRampToValueAtTime(0.14, startAt + 0.03);
        masterGain.gain.setValueAtTime(0.14, fadeOutAt);
        masterGain.gain.linearRampToValueAtTime(0, endAt);
        masterGain.connect(ctx.destination);

        [440, 480].forEach((freq) => {
          const osc = ctx.createOscillator();
          osc.type = "sine";
          osc.frequency.setValueAtTime(freq, startAt);
          osc.connect(masterGain);
          osc.start(startAt);
          osc.stop(endAt + 0.02);
          activeRingNodes.push(osc);
          osc.onended = () => {
            activeRingNodes = activeRingNodes.filter((n) => n !== osc);
          };
        });
      });
      if (navigator.vibrate) navigator.vibrate([260, 140, 260]);
    } catch (_) {}
  }

  function startRingtone() {
    stopRingtone();
    const myGen = ++ringGeneration;
    ringInterval = setInterval(() => playRingToneBurst(myGen), 2200);
    playRingToneBurst(myGen);
  }

  function stopRingtone() {
    ringGeneration++;
    if (ringInterval) {
      clearInterval(ringInterval);
      ringInterval = null;
    }
    for (const osc of activeRingNodes) {
      try { osc.stop(); } catch (_) {}
    }
    activeRingNodes = [];
    try {
      if (navigator.vibrate) navigator.vibrate(0);
    } catch (_) {}
  }

  function showIncomingCallModal(callObj) {
    if (isLiveActive || starting || callObj.status !== "ringing") return;
    const remaining = (callObj.created_ts * 1000 + 120000) - Date.now();
    if (remaining <= 0) return;
    if (activeIncomingCall && activeIncomingCall.call_id === callObj.call_id) return;
    clearTimeout(ringTimeout);
    ringTimeout = setTimeout(() => { hideIncomingCallModal(); activeIncomingCall = null; }, remaining);
    activeIncomingCall = callObj;
    $("incoming-caller-name").textContent = callObj.assistant_name || $("brand-name").textContent || "CRUCI";
    $("incoming-call-reason").textContent = callObj.reason || callObj.spoken_brief || "Calling you for a 2-way update";
    $("incoming-call-modal").classList.remove("hidden");
    startRingtone();
  }

  function hideIncomingCallModal() {
    clearTimeout(ringTimeout);
    stopRingtone();
    $("incoming-call-modal").classList.add("hidden");
  }

  $("answer-call-btn").addEventListener("click", async () => {
    const callId = activeIncomingCall ? activeIncomingCall.call_id : "";
    hideIncomingCallModal();
    activeIncomingCall = null;
    if (isLiveActive) {
      stopLiveSession();
      await new Promise((r) => setTimeout(r, 250));
    }
    await startLiveSession(callId);
    refreshOps();
  });

  $("decline-call-btn").addEventListener("click", async () => {
    const callId = activeIncomingCall ? activeIncomingCall.call_id : "";
    hideIncomingCallModal();
    activeIncomingCall = null;
    if (callId) {
      await api(`/api/phone/internet/${encodeURIComponent(callId)}/decline`, { method: "POST" }).catch(() => {});
    }
    refreshOps();
  });

  function connectEventsSocket() {
    if (eventsWs && (eventsWs.readyState === WebSocket.OPEN || eventsWs.readyState === WebSocket.CONNECTING)) {
      return;
    }
    eventsWs = new WebSocket(wsUrl(`/ws/events?client_id=${encodeURIComponent(tabClientId)}`));
    eventsWs.onopen = () => {
      try {
        eventsWs.send(JSON.stringify({ type: "subscribe_screen", enabled: autoStreamEnabled }));
      } catch (_) {}
    };
    eventsWs.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === "health_alert") appendMsg("tool",msg.message);
      else if (msg.type === "pc_status") {
        applyPcStatus(msg);
      } else if (msg.type === "pc_frame") {
        if (autoStreamEnabled && msg.jpeg_b64) {
          updateScreenPreview("data:image/jpeg;base64," + msg.jpeg_b64, msg.resolution, msg.device_name || "");
        }
      } else if (msg.type === "incoming_call") {
        appendMsg("tool", `📞 Incoming 2-way call: ${msg.reason || ""}`);
        showIncomingCallModal(msg);
      } else if (msg.type === "call_status") {
        if (activeIncomingCall && activeIncomingCall.call_id === msg.call_id && msg.status !== "ringing") {
          hideIncomingCallModal();
          activeIncomingCall = null;
        }
        refreshOps();
      } else if (msg.type === "sync_message") {
        if (msg.origin_client_id && msg.origin_client_id === tabClientId) {
          return;
        }
        renderPersistedMessage(msg.message);
        scheduleRefreshOps(600);
      } else if (msg.type === "task_update" || msg.type === "activity_update") {
        scheduleRefreshOps(500);
      }
    };
    eventsWs.onclose = () => {
      eventsWs = null;
      setTimeout(connectEventsSocket, 4000);
    };
  }

  $("gen-ntfy-btn").addEventListener("click", () => {
    const rand = Math.random().toString(36).slice(2, 8);
    $("ntfy-topic-input").value = `cruci-${rand}`;
  });

  function buildScreenshotHtml(b64, savedPath = "", savedName = "") {
    const cleanB64 = String(b64 || "").replace(/[^A-Za-z0-9+/=]/g, "");
    if (!cleanB64) return "";
    const url = "data:image/jpeg;base64," + cleanB64;
    const dlName = (savedName || "CRUCI-screenshot").replace(/\.png$/i, "") + ".jpg";
    const locNote = savedPath ? `<span class="shot-path">Saved on Mac: ${escapeHtml(savedPath)}</span>` : "";
    return `<img class="inline-shot" src="${url}" alt="Mac Screen" /><div class="shot-meta">${locNote}<a class="shot-dl" href="${url}" download="${escapeHtml(dlName)}">Download image</a></div>`;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  const alertBtn = $("call-alerts");
  const alertHint = $("alert-status");
  let pushRegistration, pushKey, subscription;
  function paintAlerts() {
    alertBtn.textContent = subscription ? "Disable call alerts" : "Enable call alerts";
    alertBtn.disabled = false;
  }
  async function setupCallAlerts() {
    alertBtn.disabled = true;
    if (deviceLabel === "iPhone / iOS" && !navigator.standalone && !matchMedia("(display-mode: standalone)").matches) {
      alertHint.textContent = "For call alerts, use Safari > Share > Add to Home Screen. Open CRUCI from that icon.";
      alertBtn.hidden = true;
      return;
    }
    if (!("serviceWorker" in navigator && "PushManager" in window && "Notification" in window)) {
      alertBtn.hidden = true;
      alertHint.textContent = "Keep CRUCI open to receive in-app calls.";
      return;
    }
    try {
      await navigator.serviceWorker.register("/call-worker.js", {scope: "/"});
      pushRegistration = await navigator.serviceWorker.ready;
      const response = await api("/api/phone/push-key");
      if (!response.ok) throw Error();
      const {key} = await response.json();
      pushKey = Uint8Array.from(atob(key.replace(/-/g, "+").replace(/_/g, "/") + "="), c => c.charCodeAt(0));
      subscription = await pushRegistration.pushManager.getSubscription();
      paintAlerts();
    } catch (_) {
      alertHint.textContent = "Call alerts unavailable. Refresh to retry or keep CRUCI open.";
    }
  }
  alertBtn.onclick = async () => {
    alertBtn.disabled = true;
    try {
      if (subscription) {
        const res = await api("/api/phone/push", {method:"DELETE", body:JSON.stringify(subscription)});
        if (!res.ok) throw Error();
        await subscription.unsubscribe();
        subscription = null;
        alertHint.textContent = "Call alerts off. Open CRUCI to receive calls.";
      } else {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") {
          alertHint.textContent = "Allow notifications for CRUCI in iPhone Settings to get call alerts.";
          return;
        }
        const sub = await pushRegistration.pushManager.subscribe({userVisibleOnly:true, applicationServerKey:pushKey});
        const res = await api("/api/phone/push", {method:"POST",body:JSON.stringify(sub)});
        if (!res.ok) { await sub.unsubscribe(); throw Error(); }
        subscription = sub;
        alertHint.textContent = "Call alerts on for this device. Tap an alert, then Answer.";
      }
    } catch (_) { alertHint.textContent = "Could not change alerts. Check notification permissions and retry."; }
    finally { paintAlerts(); }
  };
  async function openAlert(id) {
    if (!/^[a-f0-9]{12}$/.test(id)) return;
    const url = new URL(location.href);
    url.searchParams.set("answer_call", id);
    history.replaceState({}, "", url);
    if (!authToken || !$("auth-overlay").classList.contains("hidden")) return;
    try {
      const res = await api("/api/phone/internet/" + id);
      const call = res.ok ? await res.json() : null;
      if (call?.status === "ringing") showIncomingCallModal(call);
      else alertHint.textContent = "Call ended. Tap Start Live Voice to call CRUCI.";
      history.replaceState({}, "", "/");
    } catch (_) { alertHint.textContent = "Reconnect to open your call."; }
  }
  navigator.serviceWorker?.addEventListener("message", e => {
    if (e.data?.type === "answer-alert") openAlert(e.data.id);
  });

  async function bootstrapApp() {
    connectEventsSocket();
    setupCallAlerts();
    const results = await Promise.allSettled([loadSettings(), refreshSystemStats(), refreshOps(), refreshPcDevices()]);
    const ops = results[2].value;
    const savedMsgs = (ops && ops.messages) ? ops.messages : [];
    if (savedMsgs.length) {
      for (const m of savedMsgs) {
        renderPersistedMessage(m);
      }
    } else {
      appendMsg("cruci", "Vanakkam! I am CRUCI, your remote Mac & college assistant. Tap 'Start Live Voice' to talk in Tamil or English, or type below.");
    }

    const params = new URLSearchParams(location.search);
    const answerId = params.get("answer_call");
    if (answerId) await openAlert(answerId);
  }

  window.installAssistant?.({api,appendMsg,$,allowed:()=> !API_BASE && (location.protocol==="https:"||["localhost","127.0.0.1"].includes(location.hostname))});
  initAuth();
})();
