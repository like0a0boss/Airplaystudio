/* AirPlay Studio Pro — Frontend Controller & Canvas Mastering EQ */

const state = {
  dsp: null,
  receiver: null,
  sender: null,
  audioDevices: [],
  netIfaces: [],
  winEndpoints: [],
  loopbacks: [],
  telemetry: {
    spectrum: new Array(64).fill(-78),
    peaks: new Array(64).fill(-78),
    peak_l: -72,
    peak_r: -72,
    rms_l: -72,
    rms_r: -72,
    correlation: 1.0,
    gain_reduction: 0,
  },
  selectedBand: 5,
  draggingBand: -1,
  hoverBand: -1,
  ws: null,
  seeking: false,
};

const $ = (id) => document.getElementById(id);

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${s.toString().padStart(2, "0")}`;
}

async function api(url, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  return res.json();
}

function sendDspWS(payload) {
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    state.ws.send(JSON.stringify({ type: "dsp", payload }));
  } else {
    api("/api/dsp/update", "POST", payload).then((cfg) => {
      state.dsp = cfg;
    });
  }
}

/* ==================== INITIALIZATION ==================== */
async function bootstrap() {
  const data = await api("/api/bootstrap");
  state.dsp = data.dsp;
  state.receiver = data.receiver;
  state.sender = data.sender;
  state.audioDevices = data.audio_devices || [];
  state.netIfaces = data.network_interfaces || [];
  state.winEndpoints = data.windows_endpoints || [];
  state.loopbacks = data.loopback_devices || [];

  renderAudioDevices();
  renderNetIfaces();
  renderLoopbacks();
  renderWinEndpoints();
  renderPresets();
  buildFaderBank();
  syncDspControls();
  renderReceiverState();
  renderSenderState();
  connectWS();
  requestAnimationFrame(drawEqLoop);
}

function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  state.ws = ws;

  ws.onopen = () => {
    $("wsStatusPill").classList.remove("offline");
    $("wsStatusText").textContent = "Live DSP Sync";
  };

  ws.onclose = () => {
    $("wsStatusPill").classList.add("offline");
    $("wsStatusText").textContent = "Reconnecting...";
    setTimeout(connectWS, 1500);
  };

  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "tick") {
        state.telemetry = msg.telemetry;
        if (msg.receiver) {
          if (msg.receiver.artwork === undefined && state.receiver?.artwork && msg.receiver.artwork_hash === state.receiver.artwork_hash) {
            msg.receiver.artwork = state.receiver.artwork;
          }
          state.receiver = msg.receiver;
          renderReceiverState();
        }
        if (msg.sender) {
          if (msg.sender.current_track && msg.sender.current_track.artwork === undefined && state.sender?.current_track?.artwork && msg.sender.current_track.artwork_hash === state.sender.current_track.artwork_hash) {
            msg.sender.current_track.artwork = state.sender.current_track.artwork;
          }
          state.sender = msg.sender;
          renderSenderState(true);
        }
        renderMeters();
      }
    } catch (_) {}
  };
}

/* ==================== RENDERING ==================== */
function renderAudioDevices() {
  const sel = $("audioDeviceSelect");
  sel.innerHTML = `<option value="">System Default Output</option>`;
  for (const d of state.audioDevices) {
    const opt = document.createElement("option");
    opt.value = d.index;
    opt.textContent = `${d.name} (${d.hostapi})`;
    if (d.is_default) opt.textContent += " ★";
    sel.appendChild(opt);
  }
}

function renderNetIfaces() {
  const sel = $("rxIfaceSelect");
  sel.innerHTML = "";
  for (const nic of state.netIfaces) {
    const opt = document.createElement("option");
    opt.value = nic.id;
    opt.textContent = `${nic.ipv4}${nic.is_default ? " (Primary)" : ""}`;
    if (nic.is_default) opt.selected = true;
    sel.appendChild(opt);
  }
}

function renderPresets() {
  const sel = $("presetSelect");
  sel.innerHTML = "";
  const builtins = state.dsp.builtin_presets || [];
  const customs = state.dsp.custom_presets || [];

  const grp1 = document.createElement("optgroup");
  grp1.label = "Studio Presets";
  for (const p of builtins) {
    const o = document.createElement("option");
    o.value = p;
    o.textContent = p;
    grp1.appendChild(o);
  }
  sel.appendChild(grp1);

  if (customs.length) {
    const grp2 = document.createElement("optgroup");
    grp2.label = "Custom Presets";
    for (const p of customs) {
      const o = document.createElement("option");
      o.value = p;
      o.textContent = p;
      grp2.appendChild(o);
    }
    sel.appendChild(grp2);
  }

  if (state.dsp.active_preset === "Custom") {
    const o = document.createElement("option");
    o.value = "Custom";
    o.textContent = "Custom (Modified)";
    sel.appendChild(o);
  }
  sel.value = state.dsp.active_preset || "Studio Mastering";
  $("deletePresetBtn").classList.toggle("hidden", !customs.includes(sel.value));
}

function buildFaderBank() {
  const bank = $("faderBank");
  bank.innerHTML = "";
  for (const b of state.dsp.bands) {
    const col = document.createElement("div");
    col.className = "fader-col" + (b.id === state.selectedBand ? " selected" : "");
    col.dataset.bandId = b.id;

    const gainLbl = document.createElement("div");
    gainLbl.className = "fader-gain";
    gainLbl.id = `faderGain_${b.id}`;
    gainLbl.textContent = `${b.gain >= 0 ? "+" : ""}${b.gain.toFixed(1)}`;

    const wrap = document.createElement("div");
    wrap.className = "fader-slider-wrap";

    const inp = document.createElement("input");
    inp.type = "range";
    inp.className = "fader-slider";
    inp.min = "-15";
    inp.max = "15";
    inp.step = "0.2";
    inp.value = b.gain;
    inp.id = `faderSlider_${b.id}`;
    inp.addEventListener("input", () => {
      selectBand(b.id);
      updateBandParam(b.id, { gain: parseFloat(inp.value) });
    });
    inp.addEventListener("dblclick", () => {
      updateBandParam(b.id, { gain: 0.0 });
    });

    const freqLbl = document.createElement("div");
    freqLbl.className = "fader-freq";
    freqLbl.id = `faderFreq_${b.id}`;
    freqLbl.textContent = b.label;

    col.addEventListener("click", () => selectBand(b.id));
    wrap.appendChild(inp);
    col.append(gainLbl, wrap, freqLbl);
    bank.appendChild(col);
  }
}

function selectBand(id) {
  state.selectedBand = id;
  document.querySelectorAll(".fader-col").forEach((el) => {
    el.classList.toggle("selected", parseInt(el.dataset.bandId, 10) === id);
  });
  syncInspector();
}

function syncInspector() {
  const b = state.dsp?.bands?.[state.selectedBand];
  if (!b) return;
  const fStr = b.freq >= 1000 ? `${(b.freq / 1000).toFixed(2)} kHz` : `${Math.round(b.freq)} Hz`;
  $("inspBandChip").textContent = `BAND ${b.id + 1} · ${fStr}`;
  $("inspEnabled").checked = b.enabled !== false;
  $("inspType").value = b.type;
  $("inspFreq").value = b.freq;
  $("inspFreqVal").textContent = fStr;
  $("inspGain").value = b.gain;
  $("inspGainVal").textContent = `${b.gain >= 0 ? "+" : ""}${b.gain.toFixed(1)} dB`;
  $("inspQ").value = b.q;
  $("inspQVal").textContent = b.q.toFixed(2);
}

function syncDspControls() {
  if (!state.dsp) return;
  $("eqBypassBtn").classList.toggle("active", state.dsp.eq_enabled);
  $("limiterBtn").classList.toggle("active", state.dsp.limiter_enabled);

  $("masterVolumeSlider").value = state.dsp.master_volume;
  $("masterVolumeLabel").textContent = `${Math.round(state.dsp.master_volume * 100)}%`;

  $("preampSlider").value = state.dsp.preamp;
  $("preampVal").textContent = `${state.dsp.preamp >= 0 ? "+" : ""}${state.dsp.preamp.toFixed(1)} dB`;

  $("bassBoostSlider").value = state.dsp.bass_boost;
  $("bassBoostVal").textContent = `+${state.dsp.bass_boost.toFixed(1)} dB`;

  $("airBoostSlider").value = state.dsp.air_boost;
  $("airBoostVal").textContent = `+${state.dsp.air_boost.toFixed(1)} dB`;

  $("stereoWidthSlider").value = state.dsp.stereo_width;
  $("stereoWidthVal").textContent = `${Math.round(state.dsp.stereo_width * 100)}%`;

  $("balanceSlider").value = state.dsp.balance;
  $("balanceVal").textContent =
    Math.abs(state.dsp.balance) < 0.03 ? "C" : state.dsp.balance < 0 ? `L${Math.round(-state.dsp.balance * 100)}` : `R${Math.round(state.dsp.balance * 100)}`;

  for (const b of state.dsp.bands) {
    const sl = $(`faderSlider_${b.id}`);
    const gl = $(`faderGain_${b.id}`);
    const fl = $(`faderFreq_${b.id}`);
    if (sl) sl.value = b.gain;
    if (gl) gl.textContent = `${b.gain >= 0 ? "+" : ""}${b.gain.toFixed(1)}`;
    if (fl) fl.textContent = b.freq >= 1000 ? `${(b.freq / 1000).toFixed(1)}k` : `${Math.round(b.freq)}`;
  }
  syncInspector();
}

function updateBandParam(id, patch) {
  const b = state.dsp.bands[id];
  Object.assign(b, patch);
  state.dsp.active_preset = "Custom";
  syncDspControls();
  // Send immediately via WS and periodically refresh curve from REST
  sendDspWS({ band: { id, ...patch } });
}

/* ==================== METERS & RECEIVER / SENDER UI ==================== */
function renderMeters() {
  const t = state.telemetry;
  const pct = (db) => Math.max(0, Math.min(100, ((db + 60) / 60) * 100));
  $("meterL").style.width = `${pct(t.rms_l)}%`;
  $("meterR").style.width = `${pct(t.rms_r)}%`;
  $("peakL").style.left = `${pct(t.peak_l)}%`;
  $("peakR").style.left = `${pct(t.peak_r)}%`;
  $("dbL").textContent = t.peak_l <= -68 ? "-∞" : t.peak_l.toFixed(0);
  $("dbR").textContent = t.peak_r <= -68 ? "-∞" : t.peak_r.toFixed(0);
  $("corrVal").textContent = (t.correlation >= 0 ? "+" : "") + t.correlation.toFixed(2);
  $("grVal").textContent = `${t.gain_reduction.toFixed(1)} dB`;
}

function renderReceiverState() {
  const rx = state.receiver;
  if (!rx) return;
  const btn = $("rxToggleBtn");
  btn.textContent = rx.enabled ? "Tắt Receiver" : "Bật Receiver";
  btn.classList.toggle("active", rx.enabled);

  const beacon = $("rxBeacon");
  beacon.className = "rx-beacon" + (rx.playing ? " streaming" : rx.enabled ? " on" : "");
  $("rxNetLabel").textContent = rx.enabled ? `${rx.ipv4}:${rx.port} · ${rx.name}` : "Receiver Offline";

  if (rx.codec) {
    $("rxCodecBadge").classList.remove("hidden");
    $("rxCodecBadge").textContent = `${rx.codec.split("_")[0]} ${(rx.sample_rate / 1000).toFixed(1)}k`;
  } else {
    $("rxCodecBadge").classList.add("hidden");
  }

  $("rxTitle").textContent = rx.title || "Waiting for AirPlay Stream...";
  $("rxArtist").textContent = rx.artist || (rx.enabled ? "Chọn '" + rx.name + "' trong AirPlay iPhone/Mac" : "Bật Receiver để hiển thị trên iPhone/Mac");
  $("rxClient").textContent = rx.client_name ? `Casting from: ${rx.client_name}` : "";

  if (rx.artwork) {
    $("rxArtImg").src = rx.artwork;
    $("rxArtImg").classList.remove("hidden");
    $("rxArtPlaceholder").classList.add("hidden");
  } else {
    $("rxArtImg").classList.add("hidden");
    $("rxArtPlaceholder").classList.remove("hidden");
  }

  const dur = rx.duration || 0;
  const pos = rx.position || 0;
  $("rxPosTime").textContent = fmtTime(pos);
  $("rxDurTime").textContent = fmtTime(dur);
  $("rxProgressFill").style.width = dur > 0 ? `${Math.min(100, (pos / dur) * 100)}%` : "0%";
}

function renderSenderState(fromTick = false) {
  const tx = state.sender;
  if (!tx) return;

  document.querySelectorAll("#outputModeGroup .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === tx.output_mode);
  });

  const selDev = (tx.devices || []).find((d) => d.id === tx.selected_device_id);
  const isSonosSel = selDev?.transport === "sonos";
  $("txModeBadge").textContent = tx.windows_cast
    ? isSonosSel ? "WINDOWS → SONOS" : "WINDOWS → AIRPLAY"
    : tx.output_mode === "airplay"
    ? isSonosSel ? "SONOS" : "AIRPLAY"
    : tx.output_mode === "dual"
    ? "DUAL PC+LOA"
    : "PC LOCAL";

  const winCastBtn = $("winCastBtn");
  if (winCastBtn) {
    winCastBtn.textContent = tx.windows_cast ? "⏹ Dừng Stream Windows" : "▶ Stream Windows";
    winCastBtn.classList.toggle("active", !!tx.windows_cast);
  }
  if ($("autoMuteCheck")) {
    $("autoMuteCheck").checked = tx.auto_mute_local !== false;
  }

  const cur = tx.current_track;
  if (tx.windows_cast) {
    $("txTitle").textContent = "Windows System Audio (Live)";
    $("txArtist").textContent = "Đang stream âm thanh Windows + EQ qua AirPlay";
    $("txCodecBadge").classList.remove("hidden");
    $("txCodecBadge").textContent = "WASAPI LIVE";
    $("txArtImg").classList.add("hidden");
    $("txArtPlaceholder").classList.remove("hidden");
  } else if (cur) {
    $("txTitle").textContent = cur.title;
    $("txArtist").textContent = `${cur.artist}${cur.album ? " — " + cur.album : ""}`;
    $("txCodecBadge").classList.remove("hidden");
    $("txCodecBadge").textContent = `${cur.codec} ${(cur.sample_rate / 1000).toFixed(1)}k`;
    if (cur.artwork) {
      $("txArtImg").src = cur.artwork;
      $("txArtImg").classList.remove("hidden");
      $("txArtPlaceholder").classList.add("hidden");
    } else {
      $("txArtImg").classList.add("hidden");
      $("txArtPlaceholder").classList.remove("hidden");
    }
  } else {
    $("txTitle").textContent = "Chưa có bài hát";
    $("txArtist").textContent = "Thêm file nhạc hoặc thư mục để phát";
    $("txCodecBadge").classList.add("hidden");
    $("txArtImg").classList.add("hidden");
    $("txArtPlaceholder").classList.remove("hidden");
  }

  $("txStatusMsg").textContent = tx.error ? `⚠ ${tx.error}` : tx.status_message || "Ready";
  $("txStatusMsg").style.color = tx.error ? "#fda4af" : "#34d399";

  const banner = $("txCastBanner");
  if (banner) {
    if (tx.error) {
      banner.textContent = `⚠ ${tx.error}`;
      banner.className = "cast-banner error";
    } else if (tx.windows_cast || (tx.playing && tx.output_mode !== "local")) {
      banner.textContent = `● ${tx.status_message}`;
      banner.className = "cast-banner";
    } else {
      banner.className = "cast-banner hidden";
    }
  }

  $("playPauseBtn").textContent = tx.playing && !tx.paused ? "⏸" : "▶";
  $("shuffleBtn").classList.toggle("active", !!tx.shuffle);
  $("repeatBtn").textContent = tx.repeat === "one" ? "ONE" : tx.repeat === "off" ? "OFF" : "ALL";
  $("repeatBtn").classList.toggle("active", tx.repeat !== "off");

  if (!state.seeking) {
    const dur = tx.duration || 0;
    const pos = tx.position || 0;
    $("txSeekSlider").max = dur > 0 ? dur : 100;
    $("txSeekSlider").value = pos;
    $("txPosTime").textContent = fmtTime(pos);
    $("txDurTime").textContent = fmtTime(dur);
  }

  if (!fromTick) {
    renderDevicesList();
    renderQueueList();
  } else {
    // Lightweight active-index highlight sync
    document.querySelectorAll(".queue-item").forEach((el) => {
      el.classList.toggle("active", parseInt(el.dataset.idx, 10) === tx.current_index);
    });
  }
}

function renderLoopbacks() {
  const sel = $("loopbackSelect");
  if (!sel) return;
  sel.innerHTML = `<option value="">Nguồn Windows mặc định (Auto)</option>`;
  for (const lb of state.loopbacks || []) {
    const opt = document.createElement("option");
    opt.value = lb.index;
    opt.textContent = lb.name.replace(" [Loopback]", "") + (lb.is_default ? " ★" : "");
    sel.appendChild(opt);
  }
}

function renderWinEndpoints() {
  const box = $("winEndpointsList");
  if (!box) return;
  const eps = state.winEndpoints || [];
  if (!eps.length) {
    box.innerHTML = `<div class="empty-hint">Không phát hiện thiết bị xuất Windows.</div>`;
    return;
  }
  box.innerHTML = "";
  for (const ep of eps) {
    const row = document.createElement("div");
    row.className = "win-ep-row";
    row.innerHTML = `
      <div class="win-ep-info">
        <div class="win-ep-name">${ep.name}${ep.is_default ? " ★" : ""}</div>
        <div class="win-ep-sub">${ep.kind} · Vol ${ep.volume}%</div>
      </div>
      <button class="btn-ep-mute ${ep.muted ? "muted" : ""}">${ep.muted ? "🔇 Muted" : "🔊 On"}</button>
    `;
    row.querySelector(".btn-ep-mute").addEventListener("click", async () => {
      const res = await api("/api/windows-audio/mute", "POST", { id: ep.id, muted: !ep.muted });
      state.winEndpoints = res.windows_endpoints || [];
      renderWinEndpoints();
    });
    box.appendChild(row);
  }
}

function renderDevicesList() {
  const list = $("txDevicesList");
  const devs = state.sender?.devices || [];
  if (!devs.length) {
    list.innerHTML = `<div class="empty-hint">Chưa tìm thấy loa AirPlay. Nhấn "Quét loa" để quét mạng LAN.</div>`;
    return;
  }
  list.innerHTML = "";
  for (const d of devs) {
    const isSonos = d.transport === "sonos" || (d.protocol || "").includes("Sonos");
    const item = document.createElement("div");
    item.className = "device-item" + (d.id === state.sender.selected_device_id ? " selected" : "");
    item.innerHTML = `
      <div>
        <div class="dev-name">${d.name} ${d.is_self ? "<span style='color:#64748b;font-size:10px'>(PC này)</span>" : ""} ${d.requires_password ? "🔒" : ""}</div>
        <div class="dev-sub">${d.address}:${d.port} · ${d.model}</div>
      </div>
      <span class="codec-pill ${isSonos ? "sonos" : ""}">${isSonos ? "SONOS" : (d.protocol.includes("RAOP") ? "RAOP/AP" : "AP2")}</span>
    `;
    item.addEventListener("click", async () => {
      const pw = $("txPasswordInput").value || null;
      state.sender = await api("/api/sender/select-device", "POST", { device_id: d.id, password: pw });
      renderDevicesList();
    });
    list.appendChild(item);
  }
}

function renderQueueList() {
  const q = state.sender?.queue || [];
  $("queueCountLabel").textContent = `${q.length} tracks · MP3, FLAC, WAV, ALAC, M4A`;
  const list = $("queueList");
  if (!q.length) {
    list.innerHTML = `<div class="empty-hint">Nhấn "+ File" hoặc "+ Folder" để thêm nhạc vào hàng đợi phát qua loa PC hoặc AirPlay.</div>`;
    return;
  }
  list.innerHTML = "";
  for (const t of q) {
    const row = document.createElement("div");
    row.className = "queue-item" + (t.index === state.sender.current_index ? " active" : "");
    row.dataset.idx = t.index;
    row.innerHTML = `
      <span class="q-idx">${t.index === state.sender.current_index ? "♫" : t.index + 1}</span>
      <div class="q-meta">
        <div class="q-title">${t.title}</div>
        <div class="q-sub">${t.artist} · ${t.codec}</div>
      </div>
      <span class="q-dur">${fmtTime(t.duration)}</span>
      <button class="q-del" title="Xóa khỏi hàng đợi">×</button>
    `;
    row.addEventListener("click", async (ev) => {
      if (ev.target.classList.contains("q-del")) return;
      state.sender = await api("/api/sender/play", "POST", { index: t.index, start_sec: 0 });
      renderSenderState(false);
    });
    row.querySelector(".q-del").addEventListener("click", async (ev) => {
      ev.stopPropagation();
      state.sender = await api("/api/sender/remove", "POST", { index: t.index });
      renderSenderState(false);
    });
    list.appendChild(row);
  }
}

/* ==================== INTERACTIVE PARAMETRIC EQ CANVAS ==================== */
const LOG_MIN = Math.log10(20);
const LOG_MAX = Math.log10(20000);
const DB_MIN = -18;
const DB_MAX = 18;

function freqToX(freq, w) {
  const norm = (Math.log10(Math.max(20, Math.min(20000, freq))) - LOG_MIN) / (LOG_MAX - LOG_MIN);
  return norm * w;
}
function xToFreq(x, w) {
  const norm = Math.max(0, Math.min(1, x / w));
  return Math.pow(10, LOG_MIN + norm * (LOG_MAX - LOG_MIN));
}
function dbToY(db, h) {
  const norm = (DB_MAX - Math.max(DB_MIN, Math.min(DB_MAX, db))) / (DB_MAX - DB_MIN);
  return norm * h;
}
function yToDb(y, h) {
  const norm = Math.max(0, Math.min(1, y / h));
  return DB_MAX - norm * (DB_MAX - DB_MIN);
}

// Local RBJ magnitude preview so dragging feels 60fps instant even before REST response
function biquadMagDb(band, freq, fs = 44100) {
  if (band.enabled === false || Math.abs(band.gain) < 0.02) return 0;
  const A = Math.pow(10, band.gain / 40);
  const w0 = (2 * Math.PI * band.freq) / fs;
  const cosw = Math.cos(w0);
  const sinw = Math.sin(w0);
  const alpha = sinw / (2 * Math.max(0.2, band.q));

  let b0, b1, b2, a0, a1, a2;
  if (band.type === "lowshelf") {
    const t = 2 * Math.sqrt(A) * alpha;
    b0 = A * (A + 1 - (A - 1) * cosw + t);
    b1 = 2 * A * (A - 1 - (A + 1) * cosw);
    b2 = A * (A + 1 - (A - 1) * cosw - t);
    a0 = A + 1 + (A - 1) * cosw + t;
    a1 = -2 * (A - 1 + (A + 1) * cosw);
    a2 = A + 1 + (A - 1) * cosw - t;
  } else if (band.type === "highshelf") {
    const t = 2 * Math.sqrt(A) * alpha;
    b0 = A * (A + 1 + (A - 1) * cosw + t);
    b1 = -2 * A * (A - 1 + (A + 1) * cosw);
    b2 = A * (A + 1 + (A - 1) * cosw - t);
    a0 = A + 1 - (A - 1) * cosw + t;
    a1 = 2 * (A - 1 - (A + 1) * cosw);
    a2 = A + 1 - (A - 1) * cosw - t;
  } else {
    b0 = 1 + alpha * A;
    b1 = -2 * cosw;
    b2 = 1 - alpha * A;
    a0 = 1 + alpha / A;
    a1 = -2 * cosw;
    a2 = 1 - alpha / A;
  }
  const w = (2 * Math.PI * freq) / fs;
  const cw1 = Math.cos(w), sw1 = Math.sin(w);
  const cw2 = Math.cos(2 * w), sw2 = Math.sin(2 * w);
  const numRe = b0 + b1 * cw1 + b2 * cw2;
  const numIm = -(b1 * sw1 + b2 * sw2);
  const denRe = a0 + a1 * cw1 + a2 * cw2;
  const denIm = -(a1 * sw1 + a2 * sw2);
  const magSq = (numRe * numRe + numIm * numIm) / Math.max(1e-12, denRe * denRe + denIm * denIm);
  return 10 * Math.log10(Math.max(1e-12, magSq));
}

function drawEqLoop() {
  const canvas = $("eqCanvas");
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(300, Math.floor(rect.width));
  const h = Math.max(160, Math.floor(rect.height));
  if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
    canvas.width = w * dpr;
    canvas.height = h * dpr;
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  // Grid lines
  const gridFreqs = [30, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 16000];
  ctx.lineWidth = 1;
  ctx.font = '10px "JetBrains Mono", monospace';
  for (const f of gridFreqs) {
    const x = freqToX(f, w);
    ctx.strokeStyle = "rgba(148, 163, 184, 0.1)";
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
    ctx.fillStyle = "rgba(148, 163, 184, 0.48)";
    ctx.fillText(f >= 1000 ? `${f / 1000}k` : `${f}`, x + 3, h - 6);
  }
  for (const db of [-12, -6, 0, 6, 12]) {
    const y = dbToY(db, h);
    ctx.strokeStyle = db === 0 ? "rgba(148, 163, 184, 0.28)" : "rgba(148, 163, 184, 0.09)";
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
    ctx.fillStyle = "rgba(148, 163, 184, 0.48)";
    ctx.fillText(`${db > 0 ? "+" : ""}${db}`, 5, y - 3);
  }

  // 64-band RTA FFT Spectrum
  const spec = state.telemetry.spectrum || [];
  const peaks = state.telemetry.peaks || [];
  if (spec.length) {
    const grad = ctx.createLinearGradient(0, h, 0, 0);
    grad.addColorStop(0, "rgba(6, 182, 212, 0.06)");
    grad.addColorStop(0.55, "rgba(34, 211, 238, 0.28)");
    grad.addColorStop(1, "rgba(129, 140, 248, 0.55)");

    ctx.beginPath();
    ctx.moveTo(0, h);
    for (let i = 0; i < spec.length; i++) {
      const f = 24 * Math.pow(19500 / 24, (i + 0.5) / spec.length);
      const x = freqToX(f, w);
      const norm = Math.max(0, Math.min(1, (spec[i] + 76) / 74));
      const y = h - norm * (h * 0.92);
      ctx.lineTo(x, y);
    }
    ctx.lineTo(w, h);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // Peak hold line
    ctx.beginPath();
    for (let i = 0; i < peaks.length; i++) {
      const f = 24 * Math.pow(19500 / 24, (i + 0.5) / peaks.length);
      const x = freqToX(f, w);
      const norm = Math.max(0, Math.min(1, (peaks[i] + 76) / 74));
      const y = h - norm * (h * 0.92);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = "rgba(34, 211, 238, 0.45)";
    ctx.lineWidth = 1.2;
    ctx.stroke();
  }

  // Composite EQ Curve
  if (state.dsp) {
    const bands = state.dsp.bands || [];
    const eqOn = state.dsp.eq_enabled;
    const pts = 160;
    const zeroY = dbToY(0, h);
    ctx.beginPath();
    for (let i = 0; i <= pts; i++) {
      const x = (i / pts) * w;
      const f = xToFreq(x, w);
      let totalDb = eqOn ? state.dsp.preamp : 0;
      if (eqOn) {
        for (const b of bands) totalDb += biquadMagDb(b, f, state.dsp.sample_rate || 44100);
        if (state.dsp.bass_boost > 0.02) {
          totalDb += biquadMagDb({ type: "lowshelf", freq: 85, gain: state.dsp.bass_boost, q: 0.707, enabled: true }, f, state.dsp.sample_rate || 44100);
        }
        if (state.dsp.air_boost > 0.02) {
          totalDb += biquadMagDb({ type: "highshelf", freq: 11000, gain: state.dsp.air_boost, q: 0.707, enabled: true }, f, state.dsp.sample_rate || 44100);
        }
      }
      const y = dbToY(totalDb, h);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = eqOn ? "#22d3ee" : "#64748b";
    ctx.lineWidth = 2.4;
    ctx.shadowColor = eqOn ? "rgba(34, 211, 238, 0.75)" : "transparent";
    ctx.shadowBlur = eqOn ? 10 : 0;
    ctx.stroke();
    ctx.shadowBlur = 0;

    // Translucent fill under/above 0dB
    ctx.lineTo(w, zeroY);
    ctx.lineTo(0, zeroY);
    ctx.closePath();
    ctx.fillStyle = eqOn ? "rgba(34, 211, 238, 0.10)" : "rgba(100, 116, 139, 0.05)";
    ctx.fill();

    // Draw interactive EQ band handles
    for (const b of bands) {
      const x = freqToX(b.freq, w);
      const y = dbToY(b.gain, h);
      const isSel = b.id === state.selectedBand;
      const isHov = b.id === state.hoverBand;
      const active = b.enabled !== false && eqOn;

      ctx.beginPath();
      ctx.arc(x, y, isSel || isHov ? 8 : 6, 0, Math.PI * 2);
      ctx.fillStyle = active ? (isSel ? "#22d3ee" : "#0ea5e9") : "#475569";
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = isSel ? "#ffffff" : "#09101a";
      ctx.stroke();

      ctx.fillStyle = "#fff";
      ctx.font = 'bold 9px "JetBrains Mono", monospace';
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(String(b.id + 1), x, y + 0.5);
      ctx.textAlign = "left";
      ctx.textBaseline = "alphabetic";
    }
  }

  requestAnimationFrame(drawEqLoop);
}

/* ==================== CANVAS POINTER INTERACTION ==================== */
function setupCanvasEvents() {
  const canvas = $("eqCanvas");

  function findBandAt(mx, my, w, h) {
    if (!state.dsp) return -1;
    let best = -1, bestDist = 18;
    for (const b of state.dsp.bands) {
      const bx = freqToX(b.freq, w);
      const by = dbToY(b.gain, h);
      const d = Math.hypot(mx - bx, my - by);
      if (d < bestDist) {
        bestDist = d;
        best = b.id;
      }
    }
    return best;
  }

  canvas.addEventListener("mousedown", (e) => {
    const r = canvas.getBoundingClientRect();
    const mx = e.clientX - r.left, my = e.clientY - r.top;
    const hit = findBandAt(mx, my, r.width, r.height);
    if (hit !== -1) {
      state.draggingBand = hit;
      selectBand(hit);
    }
  });

  window.addEventListener("mousemove", (e) => {
    const r = canvas.getBoundingClientRect();
    const mx = e.clientX - r.left, my = e.clientY - r.top;
    if (state.draggingBand !== -1) {
      const freq = Math.round(xToFreq(mx, r.width));
      const gain = Math.round(Math.max(-15, Math.min(15, yToDb(my, r.height))) * 10) / 10;
      updateBandParam(state.draggingBand, { freq, gain });
    } else if (mx >= 0 && mx <= r.width && my >= 0 && my <= r.height) {
      state.hoverBand = findBandAt(mx, my, r.width, r.height);
      canvas.style.cursor = state.hoverBand !== -1 ? "grab" : "crosshair";
    }
  });

  window.addEventListener("mouseup", () => {
    if (state.draggingBand !== -1) {
      state.draggingBand = -1;
      renderPresets();
    }
  });

  canvas.addEventListener("dblclick", (e) => {
    const r = canvas.getBoundingClientRect();
    const hit = findBandAt(e.clientX - r.left, e.clientY - r.top, r.width, r.height);
    if (hit !== -1) {
      updateBandParam(hit, { gain: 0.0 });
    }
  });

  canvas.addEventListener("wheel", (e) => {
    const r = canvas.getBoundingClientRect();
    const hit = findBandAt(e.clientX - r.left, e.clientY - r.top, r.width, r.height);
    const id = hit !== -1 ? hit : state.selectedBand;
    const b = state.dsp?.bands?.[id];
    if (!b) return;
    e.preventDefault();
    const delta = e.deltaY < 0 ? 0.15 : -0.15;
    const q = Math.round(Math.max(0.3, Math.min(12.0, b.q + delta)) * 100) / 100;
    selectBand(id);
    updateBandParam(id, { q });
  }, { passive: false });
}

/* ==================== DOM WIRING ==================== */
function wireControls() {
  $("audioDeviceSelect").addEventListener("change", async (e) => {
    await api("/api/audio-device", "POST", { index: e.target.value });
  });

  $("eqBypassBtn").addEventListener("click", async () => {
    state.dsp = await api("/api/dsp/update", "POST", { eq_enabled: !state.dsp.eq_enabled });
    syncDspControls();
  });

  $("limiterBtn").addEventListener("click", async () => {
    state.dsp = await api("/api/dsp/update", "POST", { limiter_enabled: !state.dsp.limiter_enabled });
    syncDspControls();
  });

  $("masterVolumeSlider").addEventListener("input", (e) => {
    const v = parseFloat(e.target.value);
    state.dsp.master_volume = v;
    $("masterVolumeLabel").textContent = `${Math.round(v * 100)}%`;
    sendDspWS({ master_volume: v });
  });

  // Inspector controls
  $("inspEnabled").addEventListener("change", (e) => updateBandParam(state.selectedBand, { enabled: e.target.checked }));
  $("inspType").addEventListener("change", (e) => updateBandParam(state.selectedBand, { type: e.target.value }));
  $("inspFreq").addEventListener("input", (e) => updateBandParam(state.selectedBand, { freq: parseFloat(e.target.value) }));
  $("inspGain").addEventListener("input", (e) => updateBandParam(state.selectedBand, { gain: parseFloat(e.target.value) }));
  $("inspQ").addEventListener("input", (e) => updateBandParam(state.selectedBand, { q: parseFloat(e.target.value) }));

  // Macros
  $("preampSlider").addEventListener("input", (e) => {
    state.dsp.preamp = parseFloat(e.target.value);
    syncDspControls();
    sendDspWS({ preamp: state.dsp.preamp });
  });
  $("bassBoostSlider").addEventListener("input", (e) => {
    state.dsp.bass_boost = parseFloat(e.target.value);
    syncDspControls();
    sendDspWS({ bass_boost: state.dsp.bass_boost });
  });
  $("airBoostSlider").addEventListener("input", (e) => {
    state.dsp.air_boost = parseFloat(e.target.value);
    syncDspControls();
    sendDspWS({ air_boost: state.dsp.air_boost });
  });
  $("stereoWidthSlider").addEventListener("input", (e) => {
    state.dsp.stereo_width = parseFloat(e.target.value);
    syncDspControls();
    sendDspWS({ stereo_width: state.dsp.stereo_width });
  });
  $("balanceSlider").addEventListener("input", (e) => {
    state.dsp.balance = parseFloat(e.target.value);
    syncDspControls();
    sendDspWS({ balance: state.dsp.balance });
  });

  // Presets
  $("presetSelect").addEventListener("change", async (e) => {
    if (e.target.value === "Custom") return;
    state.dsp = await api("/api/dsp/preset", "POST", { name: e.target.value });
    renderPresets();
    syncDspControls();
  });
  $("resetEqBtn").addEventListener("click", async () => {
    state.dsp = await api("/api/dsp/preset", "POST", { name: "Flat (Bypass Reference)" });
    renderPresets();
    syncDspControls();
  });
  $("savePresetBtn").addEventListener("click", () => {
    $("customPresetNameInput").value = "";
    $("presetModal").classList.remove("hidden");
    $("customPresetNameInput").focus();
  });
  $("cancelPresetModal").addEventListener("click", () => $("presetModal").classList.add("hidden"));
  $("confirmPresetModal").addEventListener("click", async () => {
    const name = $("customPresetNameInput").value.trim();
    if (!name) return;
    const res = await api("/api/dsp/preset/save", "POST", { name });
    if (res.ok) {
      state.dsp = res.dsp;
      $("presetModal").classList.add("hidden");
      renderPresets();
      syncDspControls();
    }
  });
  $("deletePresetBtn").addEventListener("click", async () => {
    const res = await api("/api/dsp/preset/delete", "POST", { name: $("presetSelect").value });
    state.dsp = res.dsp;
    renderPresets();
    syncDspControls();
  });

  // Receiver
  $("rxToggleBtn").addEventListener("click", async () => {
    if (state.receiver?.enabled) {
      state.receiver = await api("/api/receiver/stop", "POST", {});
    } else {
      state.receiver = await api("/api/receiver/start", "POST", {
        name: $("rxNameInput").value.trim() || "AirPlay Studio PC",
        iface_id: $("rxIfaceSelect").value,
      });
    }
    renderReceiverState();
  });

  // Sender & Player
  $("winCastBtn").addEventListener("click", async () => {
    const isCasting = !!state.sender?.windows_cast;
    const lbVal = $("loopbackSelect").value;
    const res = await api("/api/sender/cast-windows", "POST", {
      action: isCasting ? "stop" : "start",
      loopback_index: lbVal === "" ? null : parseInt(lbVal, 10),
    });
    state.sender = res.sender;
    state.winEndpoints = res.windows_endpoints || state.winEndpoints;
    renderWinEndpoints();
    renderSenderState(false);
  });

  $("autoMuteCheck").addEventListener("change", async (e) => {
    const res = await api("/api/sender/auto-mute", "POST", { enabled: e.target.checked });
    state.sender = res.sender;
    state.winEndpoints = res.windows_endpoints || state.winEndpoints;
    renderWinEndpoints();
  });

  $("muteAllWinBtn").addEventListener("click", async () => {
    const res = await api("/api/windows-audio/mute-all", "POST", { muted: true });
    state.winEndpoints = res.windows_endpoints || [];
    renderWinEndpoints();
  });

  $("unmuteAllWinBtn").addEventListener("click", async () => {
    const res = await api("/api/windows-audio/mute-all", "POST", { muted: false });
    state.winEndpoints = res.windows_endpoints || [];
    renderWinEndpoints();
  });

  $("txScanBtn").addEventListener("click", async () => {
    $("txScanBtn").textContent = "Đang quét...";
    $("txScanBtn").disabled = true;
    try {
      const res = await api("/api/sender/scan", "POST", {});
      state.sender = res.sender;
      renderSenderState(false);
    } finally {
      $("txScanBtn").textContent = "Quét loa";
      $("txScanBtn").disabled = false;
    }
  });

  async function refreshWinEndpoints() {
    const epRes = await api("/api/windows-audio/endpoints");
    state.winEndpoints = epRes.windows_endpoints || [];
    state.loopbacks = epRes.loopback_devices || state.loopbacks;
    renderWinEndpoints();
  }

  document.querySelectorAll("#outputModeGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      state.sender = await api("/api/sender/output-mode", "POST", { mode: btn.dataset.mode });
      renderSenderState(false);
      await refreshWinEndpoints();
    });
  });

  $("txVolSlider").addEventListener("input", (e) => {
    const v = parseFloat(e.target.value);
    $("txVolLabel").textContent = `${Math.round(v)}%`;
    api("/api/sender/volume", "POST", { volume: v });
  });

  $("addFilesBtn").addEventListener("click", async () => {
    const res = await api("/api/sender/pick-files", "POST", {});
    state.sender = res.sender;
    renderSenderState(false);
  });
  $("addFolderBtn").addEventListener("click", async () => {
    const res = await api("/api/sender/pick-folder", "POST", {});
    state.sender = res.sender;
    renderSenderState(false);
  });
  $("clearQueueBtn").addEventListener("click", async () => {
    state.sender = await api("/api/sender/clear", "POST", {});
    renderSenderState(false);
  });

  $("playPauseBtn").addEventListener("click", async () => {
    if (!state.sender?.playing) {
      state.sender = await api("/api/sender/play", "POST", { index: Math.max(0, state.sender?.current_index || 0), start_sec: state.sender?.position || 0 });
    } else {
      state.sender = await api("/api/sender/pause", "POST", {});
    }
    renderSenderState(false);
    await refreshWinEndpoints();
  });
  $("stopBtn").addEventListener("click", async () => {
    state.sender = await api("/api/sender/stop", "POST", {});
    renderSenderState(false);
    await refreshWinEndpoints();
  });
  $("nextBtn").addEventListener("click", async () => {
    state.sender = await api("/api/sender/next", "POST", {});
    renderSenderState(false);
  });
  $("prevBtn").addEventListener("click", async () => {
    state.sender = await api("/api/sender/prev", "POST", {});
    renderSenderState(false);
  });
  $("shuffleBtn").addEventListener("click", async () => {
    state.sender = await api("/api/sender/playback-mode", "POST", { shuffle: !state.sender?.shuffle });
    renderSenderState(false);
  });
  $("repeatBtn").addEventListener("click", async () => {
    const order = ["all", "one", "off"];
    const next = order[(order.indexOf(state.sender?.repeat || "all") + 1) % order.length];
    state.sender = await api("/api/sender/playback-mode", "POST", { repeat: next });
    renderSenderState(false);
  });

  $("txSeekSlider").addEventListener("mousedown", () => { state.seeking = true; });
  $("txSeekSlider").addEventListener("mouseup", async (e) => {
    state.seeking = false;
    state.sender = await api("/api/sender/seek", "POST", { seconds: parseFloat(e.target.value) });
  });
  $("txSeekSlider").addEventListener("input", (e) => {
    $("txPosTime").textContent = fmtTime(parseFloat(e.target.value));
  });

  // Live Debug Log Modal
  let logsTimer = null;
  async function loadLogs() {
    const res = await api("/api/logs");
    if ($("logFilePathLabel")) $("logFilePathLabel").textContent = res.log_file || "data/logs/airplay_studio.log";
    const body = $("logsBody");
    if (!body) return;
    body.innerHTML = "";
    for (const item of res.logs || []) {
      const div = document.createElement("div");
      div.className = `log-line ${item.level || "INFO"}`;
      div.textContent = `[${item.ts}] [${item.level}] ${item.logger}: ${item.message}`;
      body.appendChild(div);
    }
    body.scrollTop = body.scrollHeight;
  }

  $("openLogsBtn").addEventListener("click", async () => {
    $("logsModal").classList.remove("hidden");
    await loadLogs();
    if (logsTimer) clearInterval(logsTimer);
    logsTimer = setInterval(loadLogs, 1200);
  });
  $("closeLogsModal").addEventListener("click", () => {
    $("logsModal").classList.add("hidden");
    if (logsTimer) { clearInterval(logsTimer); logsTimer = null; }
  });
  $("clearLogsBtn").addEventListener("click", async () => {
    await api("/api/logs/clear", "POST", {});
    await loadLogs();
  });
  $("copyLogsBtn").addEventListener("click", async () => {
    const text = $("logsBody").innerText;
    if (navigator.clipboard) await navigator.clipboard.writeText(text);
    $("copyLogsBtn").textContent = "Copied!";
    setTimeout(() => { $("copyLogsBtn").textContent = "Copy"; }, 1200);
  });
}

setupCanvasEvents();
wireControls();
bootstrap();
