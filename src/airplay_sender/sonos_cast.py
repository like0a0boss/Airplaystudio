"""Sonos Native UPnP/SOAP discovery and live HTTP MP3 streaming engine using SoCo + PyAV."""

from __future__ import annotations

import asyncio
import collections
import io
import queue
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import av
import numpy as np
import soco
import sounddevice as sd

from ..dsp.engine import DSPEngine
from ..utils.logger import get_app_logger
from .win_audio import WASAPILoopbackCapture

log = get_app_logger("Sonos")


def get_lan_ip_for_target(target_ip: str) -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((target_ip, 1400))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def discover_sonos_devices(timeout: float = 3.0) -> List[Dict[str, Any]]:
    """Discover Sonos speakers/coordinators on LAN via SoCo SSDP."""
    zones = soco.discover(timeout=timeout) or set()
    devices: List[Dict[str, Any]] = []
    seen_uids = set()
    for z in zones:
        try:
            # Use group coordinator if grouped so play_uri succeeds on grouped rooms
            coord = z.group.coordinator if z.group and z.group.coordinator else z
            info = coord.get_speaker_info(refresh=False)
            uid = coord.uid
            if uid in seen_uids:
                continue
            seen_uids.add(uid)
            devices.append(
                {
                    "id": f"sonos:{uid}",
                    "sonos_uid": uid,
                    "name": coord.player_name,
                    "address": coord.ip_address,
                    "port": 1400,
                    "model": info.get("model_name") or "Sonos Speaker",
                    "protocol": "Sonos (UPnP)",
                    "transport": "sonos",
                    "requires_password": False,
                    "is_self": False,
                    "volume": int(coord.volume),
                }
            )
        except Exception as exc:
            log.warning("Error reading Sonos zone %s: %s", getattr(z, "ip_address", "?"), exc)
    devices.sort(key=lambda d: d["name"].lower())
    log.info("Sonos scan found %d coordinator(s): %s", len(devices), [(d["name"], d["address"]) for d in devices])
    return devices


class _BroadcastSink(io.RawIOBase):
    """File-like sink for PyAV mp3 muxer that broadcasts encoded MP3 frames to all HTTP clients."""

    def __init__(self, session: "SonosLiveSession") -> None:
        self.session = session

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        data = bytes(b)
        if data:
            self.session._broadcast(data)
        return len(data)


class SonosLiveSession:
    """Produces real-time DSP-processed 320kbps MP3 chunks for Sonos HTTP radio stream."""

    FRAME_SAMPLES = 1152  # Standard MPEG-1 Layer 3 frame size
    SAMPLE_RATE = 44100

    def __init__(
        self,
        dsp: DSPEngine,
        session_id: str,
        zone_ip: str,
        is_windows: bool,
        loopback_index: Optional[int] = None,
        decoder: Optional[Any] = None,
        local_monitor: Optional[sd.OutputStream] = None,
        on_position: Optional[Callable[[float], None]] = None,
        on_finished: Optional[Callable[[], None]] = None,
    ) -> None:
        self.dsp = dsp
        self.session_id = session_id
        self.zone_ip = zone_ip
        self.is_windows = is_windows
        self.loopback_index = loopback_index
        self.decoder = decoder
        self.local_monitor = local_monitor
        self.on_position = on_position
        self.on_finished = on_finished

        self.paused = False
        self.stopped = False
        self.client_connected = threading.Event()
        self._sub_lock = threading.Lock()
        self._subscribers: List[queue.Queue[Optional[bytes]]] = []
        self._recent: collections.deque[bytes] = collections.deque(maxlen=25)
        self._capture: Optional[WASAPILoopbackCapture] = None
        self._thread: Optional[threading.Thread] = None

    def subscribe(self) -> queue.Queue:
        q: queue.Queue[Optional[bytes]] = queue.Queue(maxsize=240)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _broadcast(self, data: Optional[bytes]) -> None:
        with self._sub_lock:
            if data is not None:
                self._recent.append(data)
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(data)
                except queue.Full:
                    pass

    def start(self) -> None:
        self._thread = threading.Thread(target=self._producer_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stopped = True
        if self._capture is not None:
            self._capture.stop()
            self._capture = None
        if self.decoder is not None:
            self.decoder.close()
            self.decoder = None
        if self.local_monitor is not None:
            try:
                self.local_monitor.stop()
                self.local_monitor.close()
            except Exception:
                pass
            self.local_monitor = None
        self._broadcast(None)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _producer_loop(self) -> None:
        nframes = self.FRAME_SAMPLES
        sink = _BroadcastSink(self)
        container = None
        stream = None
        finished_naturally = False

        try:
            if self.is_windows:
                self._capture = WASAPILoopbackCapture(
                    dsp=self.dsp, loopback_index=self.loopback_index, target_sr=None
                )
                self._capture.start()
                sr = self._capture.native_sr
                if sr not in (32000, 44100, 48000):
                    # Re-init resampler to 48000 only if device uses exotic rate (e.g. 96kHz)
                    self._capture.stop()
                    self._capture = WASAPILoopbackCapture(
                        dsp=self.dsp, loopback_index=self.loopback_index, target_sr=48000
                    )
                    self._capture.start()
                    sr = 48000
            else:
                sr = self.SAMPLE_RATE

            self.dsp.set_sample_rate(sr)
            container = av.open(sink, mode="w", format="mp3")
            stream = container.add_stream("libmp3lame", rate=sr)
            stream.layout = "stereo"
            stream.bit_rate = 320000

            total_frames = 0
            frame_duration = nframes / float(sr)

            while not self.stopped:
                loop_start = time.monotonic()
                if self.paused:
                    chunk = np.zeros((nframes, 2), dtype=np.float32)
                    if not self.is_windows:
                        time.sleep(nframes / float(sr))
                elif self.is_windows and self._capture is not None:
                    chunk = self._capture.read_frames(nframes)
                    if self.on_position:
                        self.on_position(time.monotonic() - started_at)
                elif self.decoder is not None:
                    chunk = self.decoder.read_frames(nframes)
                    if chunk.shape[0] == 0:
                        finished_naturally = True
                        break
                    if chunk.shape[0] < nframes:
                        pad = np.zeros((nframes - chunk.shape[0], 2), dtype=np.float32)
                        chunk = np.vstack((chunk, pad))
                    if self.on_position:
                        self.on_position(self.decoder.frames_decoded / float(sr))
                else:
                    break

                processed = self.dsp.process_float32(chunk, apply_master_volume=True)
                if self.local_monitor is not None and not self.paused:
                    try:
                        mon = np.clip(processed, -0.995, 0.995).astype(np.float32)
                        self.local_monitor.write(mon)
                    except Exception:
                        pass

                frame = av.AudioFrame.from_ndarray(
                    np.ascontiguousarray(processed).reshape(1, -1),
                    format="flt",
                    layout="stereo",
                )
                frame.sample_rate = sr
                for pkt in stream.encode(frame):
                    container.mux(pkt)

                total_frames += nframes
                if not self.is_windows and not self.paused:
                    # Pace from a monotonic deadline. This avoids both catching up and
                    # buffering extra audio that Sonos would have to drain before playing live.
                    elapsed = time.monotonic() - loop_start
                    remaining = frame_duration - elapsed
                    if remaining > 0.002:
                        time.sleep(remaining)

            for pkt in stream.encode(None):
                container.mux(pkt)
        except Exception as exc:
            log.exception("Sonos live encoder error: %s", exc)
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass
            if self._capture is not None:
                self._capture.stop()
                self._capture = None
            self._broadcast(None)
            if finished_naturally and not self.stopped and self.on_finished:
                threading.Thread(target=self.on_finished, daemon=True).start()
