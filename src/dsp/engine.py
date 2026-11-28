"""Pro Studio Audio DSP Engine.

Implements a stateful 10-band Parametric/Graphic Biquad Equalizer,
Mid/Side Stereo Widener, Warmth & Air Shelf Enhancers, Soft-Knee Limiter,
and real-time 64-band FFT Spectrum / L-R VU / Correlation telemetry.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from copy import deepcopy
from typing import Any, Dict, List, Optional

import numpy as np
from scipy import signal

DEFAULT_BANDS: List[Dict[str, Any]] = [
    {"id": 0, "freq": 31.0, "gain": 0.0, "q": 0.85, "type": "lowshelf", "enabled": True, "label": "31"},
    {"id": 1, "freq": 62.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "62"},
    {"id": 2, "freq": 125.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "125"},
    {"id": 3, "freq": 250.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "250"},
    {"id": 4, "freq": 500.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "500"},
    {"id": 5, "freq": 1000.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "1k"},
    {"id": 6, "freq": 2000.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "2k"},
    {"id": 7, "freq": 4000.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "4k"},
    {"id": 8, "freq": 8000.0, "gain": 0.0, "q": 1.4, "type": "peaking", "enabled": True, "label": "8k"},
    {"id": 9, "freq": 16000.0, "gain": 0.0, "q": 0.85, "type": "highshelf", "enabled": True, "label": "16k"},
]

BUILTIN_PRESETS: Dict[str, Dict[str, Any]] = {
    "Flat (Bypass Reference)": {
        "gains": [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
        "preamp": 0.0,
        "bass_boost": 0.0,
        "air_boost": 0.0,
        "stereo_width": 1.0,
    },
    "Studio Mastering": {
        "gains": [1.5, 2.0, 0.5, -1.0, -0.5, 0.5, 1.5, 2.5, 3.0, 2.0],
        "preamp": -1.5,
        "bass_boost": 1.0,
        "air_boost": 1.5,
        "stereo_width": 1.12,
    },
    "Deep Bass & Club": {
        "gains": [6.5, 5.5, 3.5, 0.5, -1.5, -1.0, 0.5, 2.0, 3.5, 3.0],
        "preamp": -4.0,
        "bass_boost": 3.0,
        "air_boost": 1.0,
        "stereo_width": 1.18,
    },
    "Vocal & Acoustic Clarity": {
        "gains": [-2.0, -1.0, 0.5, 1.5, 2.5, 3.5, 4.0, 3.0, 1.5, 1.0],
        "preamp": -2.0,
        "bass_boost": 0.0,
        "air_boost": 2.0,
        "stereo_width": 1.05,
    },
    "Apple HomePod Warmth": {
        "gains": [3.5, 3.0, 1.5, 0.0, -0.5, 0.5, 1.5, 2.5, 3.5, 3.0],
        "preamp": -2.0,
        "bass_boost": 1.5,
        "air_boost": 1.5,
        "stereo_width": 1.15,
    },
    "EDM / Electronic": {
        "gains": [5.5, 4.5, 2.0, -1.5, -2.0, 0.0, 2.0, 3.5, 4.5, 4.0],
        "preamp": -3.5,
        "bass_boost": 2.0,
        "air_boost": 2.0,
        "stereo_width": 1.25,
    },
    "Jazz & Audiophile": {
        "gains": [2.0, 1.5, 0.5, 1.0, 0.0, 0.5, 1.5, 2.0, 2.5, 2.0],
        "preamp": -1.5,
        "bass_boost": 0.5,
        "air_boost": 1.5,
        "stereo_width": 1.1,
    },
    "Rock & Live Arena": {
        "gains": [4.0, 3.0, 1.0, -1.0, -1.5, 1.0, 2.5, 3.5, 3.0, 2.5],
        "preamp": -2.5,
        "bass_boost": 1.0,
        "air_boost": 1.0,
        "stereo_width": 1.2,
    },
    "Lo-Fi / Chill Vinyl": {
        "gains": [3.0, 3.5, 2.5, 1.5, 0.5, -0.5, -1.5, -2.5, -3.5, -4.5],
        "preamp": -1.5,
        "bass_boost": 2.0,
        "air_boost": 0.0,
        "stereo_width": 0.92,
    },
    "Late Night Loudness": {
        "gains": [4.5, 3.5, 1.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 2.0],
        "preamp": -3.0,
        "bass_boost": 2.0,
        "air_boost": 1.0,
        "stereo_width": 1.0,
    },
    "V-Shape Hi-Fi": {
        "gains": [5.0, 4.0, 1.5, -1.5, -2.5, -1.5, 1.0, 3.5, 4.5, 4.0],
        "preamp": -3.0,
        "bass_boost": 1.5,
        "air_boost": 2.0,
        "stereo_width": 1.2,
    },
    "Podcast / Speech": {
        "gains": [-8.0, -4.0, -1.0, 1.5, 3.0, 4.0, 3.5, 2.0, 0.0, -2.0],
        "preamp": -2.0,
        "bass_boost": 0.0,
        "air_boost": 0.5,
        "stereo_width": 0.7,
    },
}


def _db_to_lin(db: float) -> float:
    return 10.0 ** (db / 20.0)


def _lin_to_db(lin: float, floor_db: float = -80.0) -> float:
    if lin <= 1e-9:
        return floor_db
    return max(floor_db, 20.0 * math.log10(lin))


def design_biquad_sos(
    filter_type: str, freq: float, gain_db: float, q: float, fs: float
) -> np.ndarray:
    """Compute a 1x6 SOS row using RBJ Audio EQ Cookbook formulas."""
    freq = max(15.0, min(freq, fs * 0.46))
    q = max(0.2, min(q, 18.0))
    if abs(gain_db) < 1e-4:
        return np.array([[1.0, 0.0, 0.0, 1.0, 0.0, 0.0]], dtype=np.float64)

    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * q)

    if filter_type == "lowshelf":
        two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = 2.0 * A * ((A - 1.0) - (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = -2.0 * ((A - 1.0) + (A + 1.0) * cos_w0)
        a2 = (A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha
    elif filter_type == "highshelf":
        two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w0)
        a2 = (A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha
    else:  # peaking
        b0 = 1.0 + alpha * A
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * A
        a0 = 1.0 + alpha / A
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / A

    return np.array(
        [[b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]], dtype=np.float64
    )


class DSPEngine:
    """Thread-safe real-time audio DSP processor and spectrum analyzer."""

    FFT_SIZE = 2048
    SPECTRUM_BINS = 64

    def __init__(self, sample_rate: int = 44100, presets_path: Optional[str] = None) -> None:
        self._lock = threading.RLock()
        self.sample_rate = sample_rate
        self.presets_path = presets_path

        self.eq_enabled: bool = True
        self.limiter_enabled: bool = True
        self.preamp_db: float = 0.0
        self.bass_boost_db: float = 0.0
        self.air_boost_db: float = 0.0
        self.stereo_width: float = 1.0  # 0.0 = mono, 1.0 = normal, 2.0 = wide
        self.balance: float = 0.0       # -1.0 = L, 0.0 = C, +1.0 = R
        self.master_volume: float = 0.90
        self.active_preset: str = "Studio Mastering"

        self.bands: List[Dict[str, Any]] = deepcopy(DEFAULT_BANDS)
        self.custom_presets: Dict[str, Dict[str, Any]] = {}
        self._load_custom_presets()

        # Filter SOS matrices & continuous filter states (L & R)
        self._sos: Optional[np.ndarray] = None
        self._zi_l: Optional[np.ndarray] = None
        self._zi_r: Optional[np.ndarray] = None

        # Precomputed frequency grid for UI EQ curve rendering
        self._curve_freqs = np.geomspace(20.0, 20000.0, 128)
        self._curve_db = np.zeros(128, dtype=np.float64)

        # Spectrum & VU meter telemetry buffers
        self._fft_ring = np.zeros(self.FFT_SIZE, dtype=np.float32)
        self._fft_window = np.hanning(self.FFT_SIZE).astype(np.float32)
        self._spec_smooth = np.full(self.SPECTRUM_BINS, -78.0, dtype=np.float64)
        self._spec_peaks = np.full(self.SPECTRUM_BINS, -78.0, dtype=np.float64)
        self._bin_edges = np.geomspace(24.0, 19500.0, self.SPECTRUM_BINS + 1)

        self.peak_l_db: float = -72.0
        self.peak_r_db: float = -72.0
        self.rms_l_db: float = -72.0
        self.rms_r_db: float = -72.0
        self.correlation: float = 1.0
        self.gain_reduction_db: float = 0.0
        self.last_audio_ts: float = 0.0

        # Apply default Studio Mastering preset cleanly
        self.apply_preset("Studio Mastering")

    def _load_custom_presets(self) -> None:
        if not self.presets_path or not os.path.exists(self.presets_path):
            return
        try:
            with open(self.presets_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.custom_presets = data
        except Exception:
            self.custom_presets = {}

    def _save_custom_presets(self) -> None:
        if not self.presets_path:
            return
        os.makedirs(os.path.dirname(self.presets_path), exist_ok=True)
        with open(self.presets_path, "w", encoding="utf-8") as f:
            json.dump(self.custom_presets, f, indent=2, ensure_ascii=False)

    def set_sample_rate(self, sample_rate: int) -> None:
        with self._lock:
            if sample_rate != self.sample_rate and sample_rate > 8000:
                self.sample_rate = sample_rate
                self._rebuild_filters(reset_state=True)

    def _rebuild_filters(self, reset_state: bool = False) -> None:
        """Rebuild the cascaded SOS matrix from all active EQ + macro shelf bands."""
        sos_sections: List[np.ndarray] = []
        for b in self.bands:
            if b.get("enabled", True) and abs(float(b["gain"])) >= 0.02:
                sos_sections.append(
                    design_biquad_sos(
                        b["type"], float(b["freq"]), float(b["gain"]), float(b["q"]), self.sample_rate
                    )
                )
        if abs(self.bass_boost_db) >= 0.02:
            sos_sections.append(
                design_biquad_sos("lowshelf", 85.0, self.bass_boost_db, 0.707, self.sample_rate)
            )
        if abs(self.air_boost_db) >= 0.02:
            sos_sections.append(
                design_biquad_sos("highshelf", 11000.0, self.air_boost_db, 0.707, self.sample_rate)
            )

        if not sos_sections:
            self._sos = None
            self._zi_l = None
            self._zi_r = None
            self._curve_db = np.zeros(128, dtype=np.float64)
            return

        new_sos = np.vstack(sos_sections)
        n_sections = new_sos.shape[0]
        if reset_state or self._zi_l is None or self._zi_l.shape[0] != n_sections:
            # Preserve continuity smoothly if section count matches; otherwise zero-init
            self._zi_l = np.zeros((n_sections, 2), dtype=np.float64)
            self._zi_r = np.zeros((n_sections, 2), dtype=np.float64)
        self._sos = new_sos

        # Compute combined frequency response curve for UI
        w = 2.0 * math.pi * self._curve_freqs / self.sample_rate
        _, h = signal.sosfreqz(new_sos, worN=w)
        mag = np.maximum(np.abs(h), 1e-6)
        self._curve_db = np.clip(20.0 * np.log10(mag) + self.preamp_db, -24.0, 24.0)

    def update_state(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Update EQ / DSP parameters from the UI."""
        with self._lock:
            if "eq_enabled" in payload:
                self.eq_enabled = bool(payload["eq_enabled"])
            if "limiter_enabled" in payload:
                self.limiter_enabled = bool(payload["limiter_enabled"])
            if "preamp" in payload:
                self.preamp_db = max(-18.0, min(18.0, float(payload["preamp"])))
            if "bass_boost" in payload:
                self.bass_boost_db = max(0.0, min(12.0, float(payload["bass_boost"])))
            if "air_boost" in payload:
                self.air_boost_db = max(0.0, min(12.0, float(payload["air_boost"])))
            if "stereo_width" in payload:
                self.stereo_width = max(0.0, min(2.0, float(payload["stereo_width"])))
            if "balance" in payload:
                self.balance = max(-1.0, min(1.0, float(payload["balance"])))
            if "master_volume" in payload:
                self.master_volume = max(0.0, min(2.0, float(payload["master_volume"])))

            if "bands" in payload and isinstance(payload["bands"], list):
                for upd in payload["bands"]:
                    idx = int(upd.get("id", -1))
                    if 0 <= idx < len(self.bands):
                        band = self.bands[idx]
                        if "freq" in upd:
                            band["freq"] = max(20.0, min(20000.0, float(upd["freq"])))
                        if "gain" in upd:
                            band["gain"] = max(-15.0, min(15.0, float(upd["gain"])))
                        if "q" in upd:
                            band["q"] = max(0.3, min(12.0, float(upd["q"])))
                        if "type" in upd and upd["type"] in ("peaking", "lowshelf", "highshelf"):
                            band["type"] = upd["type"]
                        if "enabled" in upd:
                            band["enabled"] = bool(upd["enabled"])
                self.active_preset = "Custom"

            if "band" in payload and isinstance(payload["band"], dict):
                upd = payload["band"]
                idx = int(upd.get("id", -1))
                if 0 <= idx < len(self.bands):
                    band = self.bands[idx]
                    if "freq" in upd:
                        band["freq"] = max(20.0, min(20000.0, float(upd["freq"])))
                    if "gain" in upd:
                        band["gain"] = max(-15.0, min(15.0, float(upd["gain"])))
                    if "q" in upd:
                        band["q"] = max(0.3, min(12.0, float(upd["q"])))
                    if "type" in upd and upd["type"] in ("peaking", "lowshelf", "highshelf"):
                        band["type"] = upd["type"]
                    if "enabled" in upd:
                        band["enabled"] = bool(upd["enabled"])
                self.active_preset = "Custom"

            self._rebuild_filters(reset_state=False)
            return self.get_config()

    def apply_preset(self, name: str) -> Dict[str, Any]:
        with self._lock:
            preset = BUILTIN_PRESETS.get(name) or self.custom_presets.get(name)
            if not preset:
                return self.get_config()
            gains = preset.get("gains", [0.0] * 10)
            for i, g in enumerate(gains[: len(self.bands)]):
                self.bands[i]["gain"] = float(g)
                self.bands[i]["freq"] = DEFAULT_BANDS[i]["freq"]
                self.bands[i]["q"] = DEFAULT_BANDS[i]["q"]
                self.bands[i]["type"] = DEFAULT_BANDS[i]["type"]
                self.bands[i]["enabled"] = True
            if "bands" in preset:
                for i, b in enumerate(preset["bands"][: len(self.bands)]):
                    self.bands[i].update(b)
            self.preamp_db = float(preset.get("preamp", 0.0))
            self.bass_boost_db = float(preset.get("bass_boost", 0.0))
            self.air_boost_db = float(preset.get("air_boost", 0.0))
            self.stereo_width = float(preset.get("stereo_width", 1.0))
            self.active_preset = name
            self._rebuild_filters(reset_state=False)
            return self.get_config()

    def save_custom_preset(self, name: str) -> Dict[str, Any]:
        name = name.strip()[:48]
        if not name or name in BUILTIN_PRESETS:
            raise ValueError("Invalid or reserved preset name")
        with self._lock:
            self.custom_presets[name] = {
                "gains": [b["gain"] for b in self.bands],
                "bands": deepcopy(self.bands),
                "preamp": self.preamp_db,
                "bass_boost": self.bass_boost_db,
                "air_boost": self.air_boost_db,
                "stereo_width": self.stereo_width,
            }
            self.active_preset = name
            self._save_custom_presets()
            return self.get_config()

    def delete_custom_preset(self, name: str) -> Dict[str, Any]:
        with self._lock:
            if name in self.custom_presets:
                del self.custom_presets[name]
                self._save_custom_presets()
                if self.active_preset == name:
                    self.active_preset = "Custom"
            return self.get_config()

    def get_config(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "sample_rate": self.sample_rate,
                "eq_enabled": self.eq_enabled,
                "limiter_enabled": self.limiter_enabled,
                "preamp": round(self.preamp_db, 2),
                "bass_boost": round(self.bass_boost_db, 2),
                "air_boost": round(self.air_boost_db, 2),
                "stereo_width": round(self.stereo_width, 2),
                "balance": round(self.balance, 2),
                "master_volume": round(self.master_volume, 3),
                "active_preset": self.active_preset,
                "bands": deepcopy(self.bands),
                "builtin_presets": list(BUILTIN_PRESETS.keys()),
                "custom_presets": list(self.custom_presets.keys()),
                "curve_freqs": [round(float(f), 1) for f in self._curve_freqs],
                "curve_db": [round(float(d), 2) for d in self._curve_db],
            }

    def process_float32(self, stereo: np.ndarray, apply_master_volume: bool = True) -> np.ndarray:
        """Process a (N, 2) float32 stereo block in range [-1.0, 1.0]."""
        if stereo.size == 0:
            return stereo
        if stereo.ndim == 1:
            stereo = np.column_stack((stereo, stereo))
        elif stereo.shape[1] == 1:
            stereo = np.repeat(stereo, 2, axis=1)

        with self._lock:
            eq_on = self.eq_enabled
            limiter_on = self.limiter_enabled
            preamp_lin = _db_to_lin(self.preamp_db)
            width = self.stereo_width
            balance = self.balance
            vol = self.master_volume if apply_master_volume else 1.0
            sos = self._sos
            zi_l = self._zi_l
            zi_r = self._zi_r
            fs = self.sample_rate

            left = stereo[:, 0].astype(np.float64, copy=True)
            right = stereo[:, 1].astype(np.float64, copy=True)

            if eq_on:
                if abs(preamp_lin - 1.0) > 1e-4:
                    left *= preamp_lin
                    right *= preamp_lin

                if sos is not None and zi_l is not None and zi_r is not None:
                    left, self._zi_l = signal.sosfilt(sos, left, zi=zi_l)
                    right, self._zi_r = signal.sosfilt(sos, right, zi=zi_r)

                # Mid/Side stereo width processing
                if abs(width - 1.0) > 1e-3:
                    mid = 0.5 * (left + right)
                    side = 0.5 * (left - right) * width
                    left = mid + side
                    right = mid - side

            # Balance
            if abs(balance) > 1e-3:
                if balance > 0:
                    left *= max(0.0, 1.0 - balance)
                else:
                    right *= max(0.0, 1.0 + balance)

            # Master volume
            if abs(vol - 1.0) > 1e-4:
                left *= vol
                right *= vol

            # Soft-knee mastering limiter above -1.5 dBFS (0.841)
            gr_db = 0.0
            if limiter_on:
                peak_pre = max(float(np.max(np.abs(left))), float(np.max(np.abs(right))))
                thresh = 0.841
                if peak_pre > thresh:
                    # Smooth tanh knee mapping [thresh, inf) -> [thresh, 0.985)
                    headroom = 0.985 - thresh
                    for arr in (left, right):
                        mask = np.abs(arr) > thresh
                        if np.any(mask):
                            x = arr[mask]
                            sgn = np.sign(x)
                            over = (np.abs(x) - thresh) / headroom
                            arr[mask] = sgn * (thresh + headroom * np.tanh(over))
                    peak_post = max(float(np.max(np.abs(left))), float(np.max(np.abs(right))))
                    if peak_post > 1e-9:
                        gr_db = _lin_to_db(peak_post / peak_pre, -24.0)

            out_l = np.clip(left, -0.995, 0.995).astype(np.float32)
            out_r = np.clip(right, -0.995, 0.995).astype(np.float32)

            # Telemetry update (VU + Correlation + FFT Spectrum)
            self._update_telemetry(out_l, out_r, gr_db, fs)

            return np.column_stack((out_l, out_r))

    def process_pcm16_bytes(self, pcm_bytes: bytes, channels: int = 2, apply_master_volume: bool = True) -> bytes:
        """Process little-endian int16 PCM bytes and return processed int16 PCM bytes."""
        if not pcm_bytes:
            return pcm_bytes
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        if channels == 1:
            stereo = np.column_stack((samples, samples))
        else:
            n_frames = len(samples) // channels
            stereo = samples[: n_frames * channels].reshape((n_frames, channels))[:, :2]
        processed = self.process_float32(stereo, apply_master_volume=apply_master_volume)
        int16_out = np.clip(processed * 32767.0, -32768.0, 32767.0).astype(np.int16)
        return int16_out.tobytes()

    def _update_telemetry(self, left: np.ndarray, right: np.ndarray, gr_db: float, fs: int) -> None:
        self.last_audio_ts = time.monotonic()
        self.gain_reduction_db = 0.7 * self.gain_reduction_db + 0.3 * gr_db

        peak_l = float(np.max(np.abs(left)))
        peak_r = float(np.max(np.abs(right)))
        rms_l = float(np.sqrt(np.mean(left * left)))
        rms_r = float(np.sqrt(np.mean(right * right)))

        self.peak_l_db = max(_lin_to_db(peak_l, -72.0), self.peak_l_db - 1.8)
        self.peak_r_db = max(_lin_to_db(peak_r, -72.0), self.peak_r_db - 1.8)
        self.rms_l_db = 0.65 * self.rms_l_db + 0.35 * _lin_to_db(rms_l, -72.0)
        self.rms_r_db = 0.65 * self.rms_r_db + 0.35 * _lin_to_db(rms_r, -72.0)

        denom = float(np.sqrt(np.sum(left * left) * np.sum(right * right)))
        if denom > 1e-9:
            corr = float(np.sum(left * right) / denom)
            self.correlation = 0.8 * self.correlation + 0.2 * max(-1.0, min(1.0, corr))

        mono = 0.5 * (left + right)
        n = len(mono)
        if n >= self.FFT_SIZE:
            self._fft_ring[:] = mono[-self.FFT_SIZE :]
        else:
            self._fft_ring[:-n] = self._fft_ring[n:]
            self._fft_ring[-n:] = mono

        # Compute FFT
        fft_mag = np.abs(np.fft.rfft(self._fft_ring * self._fft_window)) / (self.FFT_SIZE * 0.25)
        freqs = np.fft.rfftfreq(self.FFT_SIZE, d=1.0 / fs)
        for i in range(self.SPECTRUM_BINS):
            f_lo = self._bin_edges[i]
            f_hi = self._bin_edges[i + 1]
            mask = (freqs >= f_lo) & (freqs < f_hi)
            if np.any(mask):
                val = float(np.max(fft_mag[mask]))
            else:
                idx = int(np.argmin(np.abs(freqs - 0.5 * (f_lo + f_hi))))
                val = float(fft_mag[idx])
            db = _lin_to_db(val, -78.0)
            # Fast attack, smooth decay
            if db > self._spec_smooth[i]:
                self._spec_smooth[i] = 0.55 * db + 0.45 * self._spec_smooth[i]
            else:
                self._spec_smooth[i] = 0.20 * db + 0.80 * self._spec_smooth[i]
            if self._spec_smooth[i] > self._spec_peaks[i]:
                self._spec_peaks[i] = self._spec_smooth[i]
            else:
                self._spec_peaks[i] = max(-78.0, self._spec_peaks[i] - 0.55)

    def get_telemetry(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            # Decay gracefully when audio stops
            if now - self.last_audio_ts > 0.15:
                self._spec_smooth = np.maximum(-78.0, self._spec_smooth - 2.5)
                self._spec_peaks = np.maximum(-78.0, self._spec_peaks - 1.2)
                self.peak_l_db = max(-72.0, self.peak_l_db - 2.5)
                self.peak_r_db = max(-72.0, self.peak_r_db - 2.5)
                self.rms_l_db = max(-72.0, self.rms_l_db - 3.0)
                self.rms_r_db = max(-72.0, self.rms_r_db - 3.0)
                self.gain_reduction_db = 0.0

            return {
                "spectrum": [round(float(x), 1) for x in self._spec_smooth],
                "peaks": [round(float(x), 1) for x in self._spec_peaks],
                "peak_l": round(self.peak_l_db, 1),
                "peak_r": round(self.peak_r_db, 1),
                "rms_l": round(self.rms_l_db, 1),
                "rms_r": round(self.rms_r_db, 1),
                "correlation": round(self.correlation, 2),
                "gain_reduction": round(self.gain_reduction_db, 2),
            }
