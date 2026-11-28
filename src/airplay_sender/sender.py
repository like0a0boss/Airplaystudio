"""Pro Music Player & AirPlay Sender powered by postlund/pyatv + PyAV + sounddevice.

Supports:
- Local playback (PC speakers / DAC via sounddevice)
- Real-time AirPlay 1/2 streaming via pyatv RAOP with live DSP/EQ processing
- Dual output mode (PC speakers + AirPlay speaker)
- Playlist / queue management, ID3/FLAC/M4A metadata & cover art extraction
"""

from __future__ import annotations

import asyncio
import base64
import os
import random
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import av
import numpy as np
import pyatv
import soco
import sounddevice as sd
from mutagen import File as MutagenFile
from pyatv import const, exceptions
from pyatv.const import Protocol
from pyatv.interface import (
    Audio,
    MediaMetadata,
    Metadata,
    PushUpdater,
    RemoteControl,
)
from pyatv.protocols.raop.audio_source import AudioSource, _to_audio_samples
from pyatv.support.metadata import EMPTY_METADATA

from ..dsp.engine import DSPEngine
from ..utils.logger import get_app_logger
from .sonos_cast import (
    SonosLiveSession,
    discover_sonos_devices,
    get_lan_ip_for_target,
)
from .win_audio import (
    WASAPILoopbackCapture,
    WindowsMuteController,
    list_loopback_devices,
    list_windows_render_endpoints,
)

log = get_app_logger("Sender")

SUPPORTED_EXTS = {
    ".mp3", ".flac", ".wav", ".m4a", ".aac", ".alac",
    ".ogg", ".opus", ".wma", ".aiff", ".aif", ".webm",
}


def extract_track_info(filepath: str) -> Dict[str, Any]:
    """Extract track metadata and base64 cover art using mutagen + PyAV fallback."""
    abs_path = os.path.abspath(filepath)
    filename = os.path.basename(abs_path)
    title = os.path.splitext(filename)[0]
    artist = "Unknown Artist"
    album = ""
    duration = 0.0
    sample_rate = 44100
    bitrate = 0
    codec = os.path.splitext(filename)[1].lstrip(".").upper() or "AUDIO"
    artwork = ""

    try:
        mf = MutagenFile(abs_path, easy=False)
        if mf is not None:
            if getattr(mf, "info", None):
                duration = float(getattr(mf.info, "length", 0.0) or 0.0)
                sample_rate = int(getattr(mf.info, "sample_rate", 44100) or 44100)
                bitrate = int(getattr(mf.info, "bitrate", 0) or 0)
            tags = getattr(mf, "tags", None)
            if tags:
                # Common tag lookups across ID3, MP4, Vorbis/FLAC
                def _first(keys):
                    for k in keys:
                        if k in tags:
                            val = tags[k]
                            if isinstance(val, list) and val:
                                return str(val[0])
                            if hasattr(val, "text") and val.text:
                                return str(val.text[0])
                            return str(val)
                    return None

                t = _first(["TIT2", "\xa9nam", "title", "TITLE"])
                a = _first(["TPE1", "\xa9ART", "artist", "ARTIST"])
                al = _first(["TALB", "\xa9alb", "album", "ALBUM"])
                if t:
                    title = t
                if a:
                    artist = a
                if al:
                    album = al

                # Extract embedded artwork
                for k in list(tags.keys()):
                    if k.startswith("APIC"):
                        pic = tags[k]
                        mime = getattr(pic, "mime", "image/jpeg") or "image/jpeg"
                        artwork = f"data:{mime};base64,{base64.b64encode(pic.data).decode('ascii')}"
                        break
                if not artwork and "covr" in tags and tags["covr"]:
                    cov = bytes(tags["covr"][0])
                    mime = "image/png" if cov.startswith(b"\x89PNG") else "image/jpeg"
                    artwork = f"data:{mime};base64,{base64.b64encode(cov).decode('ascii')}"
            if not artwork and hasattr(mf, "pictures") and mf.pictures:
                pic = mf.pictures[0]
                mime = getattr(pic, "mime", "image/jpeg") or "image/jpeg"
                artwork = f"data:{mime};base64,{base64.b64encode(pic.data).decode('ascii')}"
    except Exception:
        pass

    # PyAV fallback for duration/codec
    if duration <= 0.0:
        try:
            with av.open(abs_path) as container:
                if container.duration:
                    duration = float(container.duration) / 1_000_000.0
                if container.streams.audio:
                    st = container.streams.audio[0]
                    sample_rate = int(st.rate or 44100)
                    codec = str(st.codec_context.name).upper()
        except Exception:
            pass

    return {
        "id": abs_path,
        "path": abs_path,
        "title": title,
        "artist": artist,
        "album": album,
        "duration": round(duration, 2),
        "sample_rate": sample_rate,
        "bitrate": bitrate,
        "codec": codec,
        "artwork": artwork,
    }


class PyAVStreamDecoder:
    """Thread-safe PyAV file decoder producing 44.1kHz stereo float32 chunks with seeking."""

    def __init__(self, filepath: str, target_sr: int = 44100, start_sec: float = 0.0) -> None:
        self.filepath = filepath
        self.target_sr = target_sr
        self._lock = threading.Lock()
        self._container = av.open(filepath)
        self._stream = self._container.streams.audio[0]
        self._resampler = av.AudioResampler(
            format="flt",
            layout="stereo",
            rate=target_sr,
        )
        self._packet_iter = self._container.demux(self._stream)
        self._buf = np.zeros((0, 2), dtype=np.float32)
        self.frames_decoded = int(start_sec * target_sr)
        self.eof = False
        if start_sec > 0.2:
            self.seek(start_sec)

    def seek(self, seconds: float) -> None:
        with self._lock:
            seconds = max(0.0, float(seconds))
            if self._stream.time_base:
                ts = int(seconds / float(self._stream.time_base))
            else:
                ts = int(seconds * 1_000_000)
            try:
                self._container.seek(ts, stream=self._stream, any_frame=False, backward=True)
            except Exception:
                self._container.seek(int(seconds * 1_000_000))
            self._packet_iter = self._container.demux(self._stream)
            self._buf = np.zeros((0, 2), dtype=np.float32)
            self.frames_decoded = int(seconds * self.target_sr)
            self.eof = False

    def read_frames(self, nframes: int) -> np.ndarray:
        with self._lock:
            while self._buf.shape[0] < nframes and not self.eof:
                try:
                    pkt = next(self._packet_iter)
                except StopIteration:
                    self.eof = True
                    break
                if pkt.dts is None:
                    continue
                try:
                    frames = pkt.decode()
                except Exception:
                    continue
                for frame in frames:
                    resampled = self._resampler.resample(frame)
                    if not isinstance(resampled, list):
                        resampled = [resampled]
                    for rf in resampled:
                        arr = rf.to_ndarray()
                        # fltp vs flt packed
                        if arr.ndim == 2 and arr.shape[0] == 2 and arr.shape[1] != 2:
                            arr = arr.T
                        elif arr.ndim == 2 and arr.shape[0] == 1:
                            arr = arr.reshape(-1, 2)
                        elif arr.ndim == 1:
                            arr = arr.reshape(-1, 2)
                        arr = arr.astype(np.float32, copy=False)
                        if arr.shape[0] > 0:
                            self._buf = np.vstack((self._buf, arr))

            if self._buf.shape[0] == 0:
                return np.zeros((0, 2), dtype=np.float32)
            take = min(nframes, self._buf.shape[0])
            out = self._buf[:take]
            self._buf = self._buf[take:]
            self.frames_decoded += take
            return out

    def close(self) -> None:
        with self._lock:
            try:
                self._container.close()
            except Exception:
                pass


class DSPAudioSource(AudioSource):
    """pyatv AudioSource that applies live Pro DSP/EQ to every 352-frame AirPlay packet."""

    def __init__(
        self,
        decoder: PyAVStreamDecoder,
        dsp: DSPEngine,
        track_meta: Dict[str, Any],
        sample_rate: int = 44100,
        channels: int = 2,
        sample_size: int = 2,
        local_monitor: Optional[sd.OutputStream] = None,
        on_position: Optional[Any] = None,
    ) -> None:
        self.decoder = decoder
        self.dsp = dsp
        self.track_meta = track_meta
        self._sample_rate = sample_rate
        self._channels = channels
        self._sample_size = sample_size
        self.local_monitor = local_monitor
        self.on_position = on_position
        self.paused = False
        self.stopped = False

    async def close(self) -> None:
        self.decoder.close()

    async def readframes(self, nframes: int) -> bytes:
        if self.stopped:
            return AudioSource.NO_FRAMES
        if self.paused:
            # Keep AirPlay connection alive with silence while paused
            return b"\x00" * (nframes * self._channels * self._sample_size)

        self.dsp.set_sample_rate(self._sample_rate)
        chunk = self.decoder.read_frames(nframes)
        if chunk.shape[0] == 0:
            return AudioSource.NO_FRAMES

        # Apply live Pro DSP/EQ (AirPlay receiver volume is controlled via RTSP volume,
        # so keep AirPlay PCM at full dynamic range when airplay-only; in dual mode use master volume locally)
        processed = self.dsp.process_float32(chunk, apply_master_volume=True)
        if self.local_monitor is not None:
            try:
                mon = np.clip(processed, -0.995, 0.995).astype(np.float32)
                self.local_monitor.write(mon)
            except Exception:
                pass

        if self.on_position:
            self.on_position(self.decoder.frames_decoded / float(self._sample_rate))

        int16_arr = np.clip(processed * 32767.0, -32768.0, 32767.0).astype(np.int16)
        return _to_audio_samples(int16_arr.tobytes())

    async def get_metadata(self) -> MediaMetadata:
        art_bytes = None
        art_url = self.track_meta.get("artwork") or ""
        if "," in art_url and art_url.startswith("data:"):
            try:
                art_bytes = base64.b64decode(art_url.split(",", 1)[1])
            except Exception:
                art_bytes = None
        return MediaMetadata(
            title=self.track_meta.get("title"),
            artist=self.track_meta.get("artist"),
            album=self.track_meta.get("album"),
            duration=float(self.track_meta.get("duration") or 0.0),
            artwork=art_bytes,
        )

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def sample_size(self) -> int:
        return self._sample_size

    @property
    def duration(self) -> int:
        return int(round(float(self.track_meta.get("duration") or 0.0)))


class WindowsLoopbackAudioSource(AudioSource):
    """pyatv AudioSource streaming live Windows WASAPI loopback audio through DSPEngine."""

    def __init__(
        self,
        capture: WASAPILoopbackCapture,
        dsp: DSPEngine,
        sample_rate: int = 44100,
        channels: int = 2,
        sample_size: int = 2,
        on_position: Optional[Any] = None,
    ) -> None:
        self.capture = capture
        self.dsp = dsp
        self._sample_rate = sample_rate
        self._channels = channels
        self._sample_size = sample_size
        self.on_position = on_position
        self.paused = False
        self.stopped = False
        self._started_at = time.monotonic()

    async def close(self) -> None:
        self.capture.stop()

    async def readframes(self, nframes: int) -> bytes:
        if self.stopped:
            return AudioSource.NO_FRAMES
        if self.paused:
            return b"\x00" * (nframes * self._channels * self._sample_size)

        self.dsp.set_sample_rate(self._sample_rate)
        chunk = self.capture.read_frames(nframes)
        processed = self.dsp.process_float32(chunk, apply_master_volume=True)
        if self.on_position:
            self.on_position(time.monotonic() - self._started_at)
        int16_arr = np.clip(processed * 32767.0, -32768.0, 32767.0).astype(np.int16)
        return _to_audio_samples(int16_arr.tobytes())

    async def get_metadata(self) -> MediaMetadata:
        return MediaMetadata(
            title="Windows System Audio (Live)",
            artist=f"AirPlay Studio Pro · {self.capture.device_name or 'WASAPI Loopback'}",
            album="Live Stream",
            duration=0.0,
        )

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def sample_size(self) -> int:
        return self._sample_size

    @property
    def duration(self) -> int:
        return 0


class AirPlaySenderPlayer:
    """Unified Local + AirPlay Music Player with background asyncio event loop."""

    def __init__(self, dsp: DSPEngine) -> None:
        self.dsp = dsp
        self._lock = threading.RLock()
        self.queue: List[Dict[str, Any]] = []
        self.current_index: int = -1
        self.output_mode: str = "local"  # "local" | "airplay" | "dual"
        self.output_device: Optional[int] = None

        self.devices: List[Dict[str, Any]] = []
        self._configs: Dict[str, Any] = {}
        self._sonos_devices: Dict[str, Dict[str, Any]] = {}
        self.selected_device_id: Optional[str] = None
        self.http_port: int = 0
        self.airplay_volume: float = 80.0
        self.shuffle: bool = False
        self.repeat: str = "all"  # "off" | "all" | "one"

        self.playing: bool = False
        self.paused: bool = False
        self.windows_cast: bool = False
        self.auto_mute_local: bool = True
        self.selected_loopback_index: Optional[int] = None
        self.mute_controller = WindowsMuteController()
        self.position: float = 0.0
        self.duration: float = 0.0
        self.status_message: str = "Ready"
        self.error: str = ""

        # Asyncio loop thread for pyatv
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_loop, daemon=True)
        self._loop_thread.start()

        self._play_thread: Optional[threading.Thread] = None
        self._stop_flag = threading.Event()
        self._pause_flag = threading.Event()
        self._seek_target: Optional[float] = None
        self._active_airplay_task: Optional[asyncio.Future] = None
        self._active_dsp_source: Optional[DSPAudioSource] = None
        self._active_atv: Optional[Any] = None
        self._sonos_session: Optional[SonosLiveSession] = None
        self._active_sonos_zone: Optional[soco.SoCo] = None

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def scan_devices(self, timeout: float = 4.0) -> List[Dict[str, Any]]:
        """Discover both Sonos UPnP speakers and AirPlay / RAOP targets on the LAN."""
        log.info("Scanning LAN for Sonos & AirPlay devices (timeout=%.1fs)...", timeout)

        async def _scan():
            return await pyatv.scan(self._loop, timeout=int(max(2, round(timeout))))

        fut = asyncio.run_coroutine_threadsafe(_scan(), self._loop)
        sonos_list = discover_sonos_devices(timeout=min(3.0, timeout))
        found = fut.result(timeout=timeout + 5.0)

        devices: List[Dict[str, Any]] = []
        configs: Dict[str, Any] = {}
        sonos_map: Dict[str, Dict[str, Any]] = {}

        for sd_dev in sonos_list:
            sonos_map[sd_dev["id"]] = sd_dev
            devices.append(sd_dev)

        for conf in found:
            raop = conf.get_service(Protocol.RAOP)
            ap = conf.get_service(Protocol.AirPlay)
            if not raop and not ap:
                continue
            svc = raop or ap
            did = conf.identifier or str(conf.address)
            props = svc.properties or {}
            is_self = (
                props.get("manufacturer") == "AirPlayStudio"
                or props.get("am") == "AirPlayStudio"
            )
            configs[did] = conf
            devices.append(
                {
                    "id": did,
                    "name": conf.name,
                    "address": str(conf.address),
                    "port": svc.port,
                    "model": conf.device_info.model_str or str(conf.device_info.model),
                    "protocol": "RAOP / AirPlay" if raop else "AirPlay",
                    "transport": "airplay",
                    "requires_password": bool(svc.requires_password),
                    "is_self": is_self,
                }
            )
        # Prioritize: external Sonos UPnP -> external AirPlay -> self receiver
        devices.sort(
            key=lambda d: (
                1 if d["is_self"] else 0,
                0 if d.get("transport") == "sonos" else 1,
                d["name"].lower(),
            )
        )
        with self._lock:
            self.devices = devices
            self._configs = configs
            self._sonos_devices = sonos_map
            if (self.selected_device_id not in configs) and (self.selected_device_id not in sonos_map):
                ext = next((d for d in devices if not d["is_self"]), None)
                self.selected_device_id = (ext or devices[0])["id"] if devices else None
        log.info(
            "Scan complete: found %d device(s): %s (selected=%s)",
            len(devices),
            [(d["name"], d["address"], d["protocol"]) for d in devices],
            self.selected_device_id,
        )
        return devices

    def select_device(self, device_id: str, password: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            self.selected_device_id = device_id
            if device_id in self._configs and password is not None:
                conf = self._configs[device_id]
                for svc in conf.services:
                    svc.password = password
        return self.get_state()

    def set_output_mode(self, mode: str, device_index: Optional[int] = None) -> Dict[str, Any]:
        if mode not in ("local", "airplay", "dual"):
            mode = "local"
        was_playing = self.playing and not self.windows_cast
        cur_idx = self.current_index
        cur_pos = self.position
        with self._lock:
            self.output_mode = mode
            if device_index is not None:
                self.output_device = device_index
            if mode in ("local", "dual"):
                self.mute_controller.restore_all_outputs()
        if was_playing and 0 <= cur_idx < len(self.queue):
            self.play_index(cur_idx, start_sec=cur_pos)
        return self.get_state()

    def set_auto_mute_local(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self.auto_mute_local = bool(enabled)
            if self.playing and (self.windows_cast or self.output_mode == "airplay"):
                if self.auto_mute_local:
                    self.mute_controller.mute_all_outputs(save_state=True)
                else:
                    self.mute_controller.restore_all_outputs()
        return self.get_state()

    def set_airplay_volume(self, pct: float) -> None:
        pct = max(0.0, min(100.0, float(pct)))
        self.airplay_volume = pct
        zone = self._active_sonos_zone
        if zone is not None:
            def _svol():
                try:
                    zone.volume = int(round(pct))
                except Exception:
                    pass
            threading.Thread(target=_svol, daemon=True).start()
        atv = self._active_atv
        if atv is not None:
            async def _vol():
                try:
                    await atv.audio.set_volume(pct)
                except Exception:
                    pass
            asyncio.run_coroutine_threadsafe(_vol(), self._loop)

    def add_files(self, paths: List[str]) -> List[Dict[str, Any]]:
        added: List[Dict[str, Any]] = []
        for p in paths:
            if os.path.isdir(p):
                for root, _dirs, files in os.walk(p):
                    for fn in sorted(files):
                        if os.path.splitext(fn)[1].lower() in SUPPORTED_EXTS:
                            added.append(extract_track_info(os.path.join(root, fn)))
            elif os.path.isfile(p) and os.path.splitext(p)[1].lower() in SUPPORTED_EXTS:
                added.append(extract_track_info(p))
        with self._lock:
            existing = {t["path"] for t in self.queue}
            for item in added:
                if item["path"] not in existing:
                    self.queue.append(item)
                    existing.add(item["path"])
            if self.current_index == -1 and self.queue:
                self.current_index = 0
                self.duration = self.queue[0]["duration"]
        return self.queue

    def remove_track(self, index: int) -> List[Dict[str, Any]]:
        with self._lock:
            if 0 <= index < len(self.queue):
                self.queue.pop(index)
                if index < self.current_index:
                    self.current_index -= 1
                elif index == self.current_index:
                    self.stop()
                    self.current_index = min(index, len(self.queue) - 1)
        return self.queue

    def clear_queue(self) -> None:
        self.stop()
        with self._lock:
            self.queue.clear()
            self.current_index = -1
            self.position = 0.0
            self.duration = 0.0

    def _has_selected_target(self) -> bool:
        sid = self.selected_device_id or ""
        return (sid in self._configs) or (sid in self._sonos_devices)

    def play_index(self, index: int, start_sec: float = 0.0) -> Dict[str, Any]:
        with self._lock:
            if not (0 <= index < len(self.queue)):
                return self.get_state()
        self.stop()
        if self.output_mode in ("airplay", "dual") and not self._has_selected_target():
            try:
                self.scan_devices(timeout=3.0)
            except Exception as exc:
                log.exception("Auto-scan before play failed: %s", exc)
        with self._lock:
            self.current_index = index
            track = self.queue[index]
            self.position = start_sec
            self.duration = float(track.get("duration") or 0.0)
            self.playing = True
            self.paused = False
            self.error = ""
            self._stop_flag.clear()
            self._pause_flag.clear()

            if self.output_mode in ("airplay", "dual"):
                if self.output_mode == "airplay" and self.auto_mute_local:
                    self.mute_controller.mute_all_outputs(save_state=True)
                self._start_target_stream(track=track, start_sec=start_sec, is_windows=False)
            else:
                self._play_thread = threading.Thread(
                    target=self._local_playback_worker, args=(track, start_sec), daemon=True
                )
                self._play_thread.start()
        return self.get_state()

    def start_windows_cast(self, loopback_index: Optional[int] = None) -> Dict[str, Any]:
        """Stream live Windows system audio (Spotify/YouTube/Browser/etc.) to Sonos or AirPlay."""
        self.stop()
        if not self._has_selected_target():
            try:
                self.scan_devices(timeout=3.0)
            except Exception as exc:
                log.exception("Auto-scan before Windows cast failed: %s", exc)
        with self._lock:
            if loopback_index is not None:
                self.selected_loopback_index = int(loopback_index)
            if not self._has_selected_target():
                self.error = "Không tìm thấy loa Sonos/AirPlay nào trong mạng LAN. Hãy kiểm tra Wi-Fi/LAN và bấm 'Quét loa'."
                log.warning("start_windows_cast aborted: %s", self.error)
                self.playing = False
                self.windows_cast = False
                return self.get_state()

            self.windows_cast = True
            self.playing = True
            self.paused = False
            self.position = 0.0
            self.duration = 0.0
            self.error = ""
            self._stop_flag.clear()
            self._pause_flag.clear()

            if self.auto_mute_local:
                self.mute_controller.mute_all_outputs(save_state=True)

            self._start_target_stream(track=None, start_sec=0.0, is_windows=True)
        return self.get_state()

    def stop_windows_cast(self) -> Dict[str, Any]:
        return self.stop()

    def toggle_pause(self) -> Dict[str, Any]:
        with self._lock:
            if not self.playing:
                if 0 <= self.current_index < len(self.queue):
                    return self.play_index(self.current_index, start_sec=self.position)
                return self.get_state()
            self.paused = not self.paused
            if self.paused:
                self._pause_flag.set()
            else:
                self._pause_flag.clear()
            if self._active_dsp_source is not None:
                self._active_dsp_source.paused = self.paused
            if self._sonos_session is not None:
                self._sonos_session.paused = self.paused
        return self.get_state()

    def seek(self, seconds: float) -> Dict[str, Any]:
        with self._lock:
            seconds = max(0.0, float(seconds))
            if self.playing:
                if self._active_dsp_source is not None and hasattr(self._active_dsp_source, "decoder"):
                    self._active_dsp_source.decoder.seek(seconds)
                    self.position = seconds
                elif self._sonos_session is not None and self._sonos_session.decoder is not None:
                    self._sonos_session.decoder.seek(seconds)
                    self.position = seconds
                elif not self.windows_cast:
                    self._seek_target = seconds
            else:
                self.position = seconds
        return self.get_state()

    def next_track(self) -> Dict[str, Any]:
        with self._lock:
            if not self.queue:
                return self.get_state()
            if self.shuffle and len(self.queue) > 1:
                nxt = random.choice([i for i in range(len(self.queue)) if i != self.current_index])
            else:
                nxt = (self.current_index + 1) % len(self.queue)
        return self.play_index(nxt, 0.0)

    def prev_track(self) -> Dict[str, Any]:
        with self._lock:
            if not self.queue:
                return self.get_state()
            if self.position > 3.0 and self.playing:
                return self.seek(0.0)
            prv = (self.current_index - 1) % len(self.queue)
        return self.play_index(prv, 0.0)

    def stop(self) -> Dict[str, Any]:
        self._stop_flag.set()
        self._pause_flag.clear()
        if self._active_dsp_source is not None:
            self._active_dsp_source.stopped = True
        if self._sonos_session is not None:
            self._sonos_session.stop()
            self._sonos_session = None
        if self._active_sonos_zone is not None:
            zone = self._active_sonos_zone
            self._active_sonos_zone = None
            def _stop_sonos():
                try:
                    zone.stop()
                except Exception:
                    pass
            threading.Thread(target=_stop_sonos, daemon=True).start()
        if self._active_airplay_task is not None:
            try:
                self._loop.call_soon_threadsafe(self._active_airplay_task.cancel)
            except Exception:
                pass
            self._active_airplay_task = None
        if self._play_thread and self._play_thread.is_alive():
            self._play_thread.join(timeout=2.0)
        self._play_thread = None
        self.mute_controller.restore_all_outputs()
        with self._lock:
            self.playing = False
            self.paused = False
            self.windows_cast = False
        return self.get_state()

    def _on_track_finished(self) -> None:
        if self._stop_flag.is_set():
            return
        with self._lock:
            if not self.queue:
                self.playing = False
                return
            if self.repeat == "one":
                nxt = self.current_index
            elif self.shuffle and len(self.queue) > 1:
                nxt = random.choice([i for i in range(len(self.queue)) if i != self.current_index])
            elif self.current_index + 1 < len(self.queue):
                nxt = self.current_index + 1
            elif self.repeat == "all":
                nxt = 0
            else:
                self.playing = False
                self.position = 0.0
                return
        self.play_index(nxt, 0.0)

    def _local_playback_worker(self, track: Dict[str, Any], start_sec: float) -> None:
        sr = 44100
        block = 1024
        self.dsp.set_sample_rate(sr)
        decoder = None
        stream = None
        finished_naturally = False
        try:
            decoder = PyAVStreamDecoder(track["path"], target_sr=sr, start_sec=start_sec)
            stream = sd.OutputStream(
                samplerate=sr,
                channels=2,
                dtype="float32",
                device=self.output_device,
                blocksize=block,
            )
            stream.start()
            self.status_message = f"Playing locally: {track['title']}"
            while not self._stop_flag.is_set():
                if self._seek_target is not None:
                    decoder.seek(self._seek_target)
                    self.position = self._seek_target
                    self._seek_target = None
                if self._pause_flag.is_set():
                    time.sleep(0.03)
                    continue
                chunk = decoder.read_frames(block)
                if chunk.shape[0] == 0:
                    finished_naturally = True
                    break
                processed = self.dsp.process_float32(chunk, apply_master_volume=True)
                stream.write(processed)
                self.position = decoder.frames_decoded / float(sr)
        except Exception as exc:
            self.error = str(exc)
            self.playing = False
        finally:
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
            if decoder is not None:
                decoder.close()
            if finished_naturally and not self._stop_flag.is_set():
                threading.Thread(target=self._on_track_finished, daemon=True).start()

    def _start_target_stream(
        self, track: Optional[Dict[str, Any]], start_sec: float, is_windows: bool = False
    ) -> None:
        sid = self.selected_device_id or ""
        if sid in self._sonos_devices:
            self._start_sonos_stream(self._sonos_devices[sid], track=track, start_sec=start_sec, is_windows=is_windows)
        else:
            self._start_airplay_stream(track=track, start_sec=start_sec, is_windows=is_windows)

    def _start_sonos_stream(
        self,
        dev: Dict[str, Any],
        track: Optional[Dict[str, Any]],
        start_sec: float,
        is_windows: bool = False,
    ) -> None:
        if not self.http_port:
            self.error = "HTTP stream server chưa sẵn sàng cho Sonos."
            self.playing = False
            self.windows_cast = False
            self.mute_controller.restore_all_outputs()
            return

        session_id = uuid.uuid4().hex[:10]
        zone_ip = dev["address"]
        lan_ip = get_lan_ip_for_target(zone_ip)
        stream_url = f"http://{lan_ip}:{self.http_port}/api/sonos/live.mp3?sid={session_id}"

        decoder = None
        mon_stream = None
        if not is_windows and track is not None:
            decoder = PyAVStreamDecoder(track["path"], target_sr=44100, start_sec=start_sec)
            if self.output_mode == "dual":
                mon_stream = sd.OutputStream(
                    samplerate=44100,
                    channels=2,
                    dtype="float32",
                    device=self.output_device,
                    blocksize=1152,
                )
                mon_stream.start()

        def _on_pos(pos_sec: float):
            self.position = pos_sec

        def _on_fin():
            if not is_windows and not self._stop_flag.is_set():
                self._on_track_finished()

        session = SonosLiveSession(
            dsp=self.dsp,
            session_id=session_id,
            zone_ip=zone_ip,
            is_windows=is_windows,
            loopback_index=self.selected_loopback_index,
            decoder=decoder,
            local_monitor=mon_stream,
            on_position=_on_pos,
            on_finished=_on_fin,
        )
        self._sonos_session = session
        session.start()

        def _trigger_sonos():
            try:
                self.status_message = f"Connecting Sonos → {dev['name']} ({zone_ip})..."
                log.info("Starting Sonos UPnP stream -> %s (%s) via %s", dev["name"], zone_ip, stream_url)
                zone = soco.SoCo(zone_ip)
                coord = zone.group.coordinator if zone.group and zone.group.coordinator else zone
                self._active_sonos_zone = coord
                try:
                    coord.volume = int(round(self.airplay_volume))
                except Exception:
                    pass
                title = "Windows Live Audio (EQ)" if is_windows else (track.get("title") if track else "AirPlay Studio Pro")
                coord.play_uri(uri=stream_url, title=title, force_radio=True)
                self.status_message = f"Streaming via Sonos → {dev['name']}"
                log.info("Sonos play_uri accepted by %s! Waiting for HTTP stream fetch...", dev["name"])
                if not session.client_connected.wait(timeout=6.0) and not session.stopped:
                    log.warning(
                        "Sonos (%s) chưa kết nối tới %s sau 6s — kiểm tra Windows Defender Firewall cho Python port %s.",
                        zone_ip, stream_url, self.http_port
                    )
                    self.error = f"Sonos không truy cập được {lan_ip}:{self.http_port} (kiểm tra Windows Firewall cho Python)."
            except Exception as exc:
                log.exception("Sonos stream failed for %s: %s", dev["name"], exc)
                self.error = f"Sonos error: {exc}"
                self.playing = False
                self.windows_cast = False
                session.stop()
                self.mute_controller.restore_all_outputs()

        threading.Thread(target=_trigger_sonos, daemon=True).start()

    def _start_airplay_playback(self, track: Dict[str, Any], start_sec: float) -> None:
        self._start_airplay_stream(track=track, start_sec=start_sec, is_windows=False)

    def _start_airplay_stream(
        self, track: Optional[Dict[str, Any]], start_sec: float, is_windows: bool = False
    ) -> None:
        conf = self._configs.get(self.selected_device_id or "")
        if conf is None:
            self.error = "No AirPlay speaker selected. Scan and pick an AirPlay target first."
            self.playing = False
            self.windows_cast = False
            self.mute_controller.restore_all_outputs()
            return

        async def _stream_coro():
            atv = None
            raop_stream = None
            takeover_release = None
            mon_stream = None
            decoder = None
            capture = None
            finished_naturally = False
            try:
                log.info("Connecting pyatv RAOP -> %s (%s:%s)", conf.name, conf.address, [s.port for s in conf.services])
                self.status_message = f"Connecting to {conf.name}..."
                connect_error = None
                for attempt in range(2):
                    try:
                        atv = await pyatv.connect(conf, self._loop, protocol=Protocol.RAOP)
                        connect_error = None
                        break
                    except Exception as exc:
                        connect_error = exc
                        if attempt == 0:
                            log.warning("AirPlay connection attempt 1/2 failed for %s: %s", conf.name, exc)
                            await asyncio.sleep(0.8)
                if atv is None:
                    raise RuntimeError(f"Unable to connect after 2 attempts: {connect_error}")
                self._active_atv = atv
                ifaces = getattr(atv.stream, "_interfaces", None)
                if isinstance(ifaces, dict) and Protocol.RAOP in ifaces:
                    raop_stream = ifaces[Protocol.RAOP]
                else:
                    raop_stream = getattr(atv.stream, "main_instance", atv.stream)
                if not hasattr(raop_stream, "playback_manager"):
                    raise RuntimeError(f"Thiết bị {conf.name} không hỗ trợ RAOP audio streaming")
                takeover_release = raop_stream.core.takeover(
                    Audio, Metadata, PushUpdater, RemoteControl
                )
                client, context = await raop_stream.playback_manager.setup(raop_stream.core.service)
                from pyatv.protocols.raop import extract_credentials
                context.credentials = extract_credentials(raop_stream.core.service)
                context.password = raop_stream.core.service.password
                client.listener = raop_stream.listener
                log.info("Initializing RTSP/HAP session with %s...", conf.name)
                await client.initialize(raop_stream.core.service.properties)
                log.info(
                    "AirPlay session ready -> sr=%s ch=%s server_port=%s control_port=%s",
                    context.sample_rate, context.channels, context.server_port, context.control_port,
                )

                sr = context.sample_rate or 44100

                def _on_pos(pos_sec: float):
                    self.position = pos_sec

                if is_windows:
                    capture = WASAPILoopbackCapture(
                        dsp=self.dsp,
                        loopback_index=self.selected_loopback_index,
                        target_sr=sr,
                    )
                    capture.start()
                    dsp_src = WindowsLoopbackAudioSource(
                        capture=capture,
                        dsp=self.dsp,
                        sample_rate=sr,
                        channels=context.channels or 2,
                        sample_size=context.bytes_per_channel or 2,
                        on_position=_on_pos,
                    )
                    self.status_message = f"Streaming Windows Audio → {conf.name}"
                else:
                    if self.output_mode == "dual":
                        mon_stream = sd.OutputStream(
                            samplerate=sr,
                            channels=context.channels or 2,
                            dtype="float32",
                            device=self.output_device,
                            blocksize=352,
                        )
                        mon_stream.start()
                    decoder = PyAVStreamDecoder(track["path"], target_sr=sr, start_sec=start_sec)
                    dsp_src = DSPAudioSource(
                        decoder=decoder,
                        dsp=self.dsp,
                        track_meta=track,
                        sample_rate=sr,
                        channels=context.channels or 2,
                        sample_size=context.bytes_per_channel or 2,
                        local_monitor=mon_stream,
                        on_position=_on_pos,
                    )
                    self.status_message = f"Streaming via AirPlay to {conf.name}"

                self._active_dsp_source = dsp_src
                meta = await dsp_src.get_metadata()
                log.info("Streaming audio to %s...", conf.name)
                await client.send_audio(dsp_src, meta, volume=self.airplay_volume)
                if not is_windows and not self._stop_flag.is_set():
                    finished_naturally = True
            except asyncio.CancelledError:
                log.info("AirPlay stream cancelled for %s", conf.name)
            except Exception as exc:
                log.exception("AirPlay stream failed for %s: %s", conf.name, exc)
                self.error = f"AirPlay stream error: {exc}"
                self.playing = False
                self.windows_cast = False
                self.mute_controller.restore_all_outputs()
            finally:
                self._active_dsp_source = None
                self._active_atv = None
                if mon_stream is not None:
                    try:
                        mon_stream.stop()
                        mon_stream.close()
                    except Exception:
                        pass
                if capture is not None:
                    capture.stop()
                if decoder is not None:
                    decoder.close()
                if takeover_release is not None:
                    try:
                        takeover_release()
                    except Exception:
                        pass
                if atv is not None:
                    if raop_stream is not None:
                        try:
                            await raop_stream.playback_manager.teardown()
                        except Exception:
                            pass
                    try:
                        atv.close()
                    except Exception:
                        pass
                if finished_naturally and not self._stop_flag.is_set():
                    threading.Thread(target=self._on_track_finished, daemon=True).start()

        self._active_airplay_task = asyncio.run_coroutine_threadsafe(_stream_coro(), self._loop)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            current_track = (
                self.queue[self.current_index]
                if 0 <= self.current_index < len(self.queue)
                else None
            )
            return {
                "output_mode": self.output_mode,
                "output_device": self.output_device,
                "selected_device_id": self.selected_device_id,
                "airplay_volume": round(self.airplay_volume, 1),
                "devices": list(self.devices),
                "queue": [
                    {
                        "index": i,
                        "title": t["title"],
                        "artist": t["artist"],
                        "album": t["album"],
                        "duration": t["duration"],
                        "codec": t["codec"],
                        "sample_rate": t["sample_rate"],
                        "bitrate": t["bitrate"],
                        "artwork": t["artwork"],
                        "path": t["path"],
                    }
                    for i, t in enumerate(self.queue)
                ],
                "current_index": self.current_index,
                "current_track": current_track,
                "playing": self.playing,
                "paused": self.paused,
                "windows_cast": self.windows_cast,
                "auto_mute_local": self.auto_mute_local,
                "selected_loopback_index": self.selected_loopback_index,
                "position": round(self.position, 2),
                "duration": round(self.duration, 2),
                "shuffle": self.shuffle,
                "repeat": self.repeat,
                "status_message": self.status_message,
                "error": self.error,
            }
