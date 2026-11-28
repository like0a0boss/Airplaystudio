"""Windows Core Audio endpoint mute controller and WASAPI Loopback capture.

Uses pycaw (IAudioEndpointVolume) to mute/unmute local speakers & HDMI outputs,
and pyaudiowpatch + PyAV AudioResampler to capture system audio in real time
for AirPlay streaming through the Pro DSP/EQ engine.
"""

from __future__ import annotations

import collections
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import av
import numpy as np
import pyaudiowpatch as pa
from pycaw.pycaw import AudioUtilities

from ..dsp.engine import DSPEngine
from ..utils.logger import get_app_logger

log = get_app_logger("WinAudio")


def _ensure_com():
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass


def list_windows_render_endpoints() -> List[Dict[str, Any]]:
    """Return active Windows render endpoints with mute state and volume."""
    _ensure_com()
    endpoints: List[Dict[str, Any]] = []
    default_id = None
    try:
        def_dev = AudioUtilities.GetSpeakers()
        if def_dev is not None:
            default_id = def_dev.id
    except Exception:
        pass

    try:
        all_devs = AudioUtilities.GetAllDevices()
    except Exception:
        return endpoints

    for dev in all_devs:
        try:
            # {0.0.0.*} = Render devices; AudioDeviceState.Active
            if not str(dev.id).startswith("{0.0.0."):
                continue
            if "Active" not in str(dev.state):
                continue
            ep = dev.EndpointVolume
            muted = bool(ep.GetMute())
            vol = float(ep.GetMasterVolumeLevelScalar())
            endpoints.append(
                {
                    "id": dev.id,
                    "name": dev.FriendlyName,
                    "muted": muted,
                    "volume": round(vol * 100),
                    "is_default": dev.id == default_id,
                    "kind": "HDMI / Display" if ("Display" in dev.FriendlyName or "HDMI" in dev.FriendlyName) else "Local Speaker",
                }
            )
        except Exception:
            continue
    return endpoints


def list_loopback_devices() -> List[Dict[str, Any]]:
    """Return available WASAPI loopback capture devices."""
    _ensure_com()
    result: List[Dict[str, Any]] = []
    default_name = ""
    try:
        def_dev = AudioUtilities.GetSpeakers()
        if def_dev:
            default_name = def_dev.FriendlyName
    except Exception:
        pass

    p = pa.PyAudio()
    try:
        for d in p.get_loopback_device_info_generator():
            name = d.get("name", "Loopback")
            result.append(
                {
                    "index": int(d["index"]),
                    "name": name,
                    "sample_rate": int(d.get("defaultSampleRate", 48000)),
                    "channels": int(d.get("maxInputChannels", 2)),
                    "is_default": bool(default_name and default_name in name),
                }
            )
    finally:
        p.terminate()
    return result


class WindowsMuteController:
    """Manages muting/restoring Windows physical/HDMI audio endpoints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._saved_mutes: Dict[str, int] = {}

    def set_endpoint_mute(self, endpoint_id: str, muted: bool) -> List[Dict[str, Any]]:
        _ensure_com()
        with self._lock:
            for dev in AudioUtilities.GetAllDevices():
                if dev.id == endpoint_id:
                    try:
                        dev.EndpointVolume.SetMute(1 if muted else 0, None)
                    except Exception:
                        pass
                    break
        return list_windows_render_endpoints()

    def mute_all_outputs(self, save_state: bool = True) -> List[Dict[str, Any]]:
        _ensure_com()
        with self._lock:
            for dev in AudioUtilities.GetAllDevices():
                try:
                    if not str(dev.id).startswith("{0.0.0.") or "Active" not in str(dev.state):
                        continue
                    ep = dev.EndpointVolume
                    if save_state and dev.id not in self._saved_mutes:
                        self._saved_mutes[dev.id] = int(ep.GetMute())
                    ep.SetMute(1, None)
                except Exception:
                    continue
        return list_windows_render_endpoints()

    def restore_all_outputs(self) -> List[Dict[str, Any]]:
        _ensure_com()
        with self._lock:
            if not self._saved_mutes:
                return list_windows_render_endpoints()
            for dev in AudioUtilities.GetAllDevices():
                try:
                    if dev.id in self._saved_mutes:
                        dev.EndpointVolume.SetMute(self._saved_mutes[dev.id], None)
                except Exception:
                    continue
            self._saved_mutes.clear()
        return list_windows_render_endpoints()


class WASAPILoopbackCapture:
    """Continuous non-blocking WASAPI loopback capture resampled to 44.1kHz stereo float32."""

    def __init__(
        self,
        dsp: DSPEngine,
        loopback_index: Optional[int] = None,
        target_sr: Optional[int] = None,
    ) -> None:
        self.dsp = dsp
        self.loopback_index = loopback_index
        self.target_sr = target_sr

        self._cond = threading.Condition()
        self._buf = np.zeros((0, 2), dtype=np.float32)
        self._stop_event = threading.Event()
        self._pa: Optional[pa.PyAudio] = None
        self._stream: Optional[Any] = None
        self._resampler: Optional[av.AudioResampler] = None
        self.device_name: str = ""
        self.native_sr: int = 48000
        self.native_channels: int = 2

    def start(self) -> None:
        _ensure_com()
        self._pa = pa.PyAudio()
        devs = list(self._pa.get_loopback_device_info_generator())
        if not devs:
            self._pa.terminate()
            self._pa = None
            raise RuntimeError("No WASAPI loopback device found on Windows")

        chosen = None
        if self.loopback_index is not None:
            chosen = next((d for d in devs if int(d["index"]) == self.loopback_index), None)
        if chosen is None:
            default_name = ""
            try:
                def_dev = AudioUtilities.GetSpeakers()
                if def_dev:
                    default_name = def_dev.FriendlyName
            except Exception:
                pass
            if default_name:
                chosen = next((d for d in devs if default_name in d["name"]), None)
        if chosen is None:
            chosen = devs[0]

        self.loopback_index = int(chosen["index"])
        self.device_name = chosen["name"]
        self.native_sr = int(chosen.get("defaultSampleRate", 48000))
        self.native_channels = max(1, min(2, int(chosen.get("maxInputChannels", 2))))
        if self.target_sr is None:
            self.target_sr = self.native_sr
        log.info(
            "WASAPI Loopback started: [%s] %s (native=%dHz -> target=%dHz, %dch)",
            self.loopback_index, self.device_name, self.native_sr, self.target_sr, self.native_channels,
        )

        self._resampler = (
            av.AudioResampler(format="flt", layout="stereo", rate=self.target_sr)
            if self.native_sr != self.target_sr
            else None
        )
        self.dsp.set_sample_rate(self.target_sr)

        def _callback(in_data, frame_count, _time_info, _status):
            if self._stop_event.is_set():
                return (None, pa.paComplete)
            if in_data:
                arr = np.frombuffer(in_data, dtype=np.float32)
                n_frames = len(arr) // self.native_channels
                if n_frames > 0:
                    stereo = arr[: n_frames * self.native_channels].reshape(n_frames, self.native_channels)
                    if self.native_channels == 1:
                        stereo = np.repeat(stereo, 2, axis=1)
                    if self._resampler is not None:
                        frame = av.AudioFrame.from_ndarray(
                            np.ascontiguousarray(stereo).reshape(1, -1),
                            format="flt",
                            layout="stereo",
                        )
                        frame.sample_rate = self.native_sr
                        res_list = self._resampler.resample(frame)
                        if not isinstance(res_list, list):
                            res_list = [res_list]
                        chunks = []
                        for rf in res_list:
                            ra = rf.to_ndarray().astype(np.float32, copy=False)
                            if ra.ndim == 2 and ra.shape[0] == 1:
                                ra = ra.reshape(-1, 2)
                            elif ra.ndim == 2 and ra.shape[0] == 2 and ra.shape[1] != 2:
                                ra = ra.T
                            elif ra.ndim == 1:
                                ra = ra.reshape(-1, 2)
                            chunks.append(ra)
                        out_stereo = np.vstack(chunks) if chunks else np.zeros((0, 2), dtype=np.float32)
                    else:
                        out_stereo = stereo.copy()

                    if out_stereo.shape[0] > 0:
                        with self._cond:
                            self._buf = np.vstack((self._buf, out_stereo))
                            max_buf = int(self.target_sr * 0.6)
                            if self._buf.shape[0] > max_buf:
                                self._buf = self._buf[-max_buf:]
                            self._cond.notify_all()
            return (None, pa.paContinue)

        self._stream = self._pa.open(
            format=pa.paFloat32,
            channels=self.native_channels,
            rate=self.native_sr,
            input=True,
            input_device_index=self.loopback_index,
            frames_per_buffer=480,
            stream_callback=_callback,
        )
        self._stream.start_stream()

    def read_frames(self, nframes: int) -> np.ndarray:
        """Wait for nframes continuous samples; only emit silence if Windows goes idle."""
        frame_dur = nframes / float(self.target_sr)
        wait_timeout = max(0.045, frame_dur * 1.8)
        with self._cond:
            deadline = time.monotonic() + wait_timeout
            while not self._stop_event.is_set() and self._buf.shape[0] < nframes:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)

            avail = self._buf.shape[0]
            if avail >= nframes:
                out = self._buf[:nframes]
                self._buf = self._buf[nframes:]
                return out
            elif avail > 0 and self._stop_event.is_set():
                pad = np.zeros((nframes - avail, 2), dtype=np.float32)
                out = np.vstack((self._buf, pad))
                self._buf = np.zeros((0, 2), dtype=np.float32)
                return out
            else:
                # Windows is silent (no audio callbacks arriving) — do NOT drop partial avail;
                # only emit silence when completely empty so active speech/music stays 100% continuous.
                if avail == 0:
                    return np.zeros((nframes, 2), dtype=np.float32)
                out = self._buf[:avail]
                self._buf = self._buf[avail:]
                pad = np.zeros((nframes - avail, 2), dtype=np.float32)
                return np.vstack((out, pad))

    def stop(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
