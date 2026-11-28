"""HTTP + WebSocket Backend Server for AirPlay Studio Pro."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
from typing import Any, Callable, Dict, List, Optional, Set

import sounddevice as sd
from aiohttp import web

from ..airplay_receiver.receiver import AirPlayReceiverManager, list_network_interfaces
from ..airplay_sender.sender import SUPPORTED_EXTS, AirPlaySenderPlayer
from ..airplay_sender.win_audio import list_loopback_devices, list_windows_render_endpoints
from ..dsp.engine import DSPEngine
from ..utils.logger import LOG_FILE_PATH, clear_recent_logs, get_app_logger, get_recent_logs

log = get_app_logger("Server")


def list_output_audio_devices() -> List[Dict[str, Any]]:
    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    default_out = sd.default.device[1] if isinstance(sd.default.device, (list, tuple)) else None
    out: List[Dict[str, Any]] = []
    for idx, d in enumerate(devices):
        if d.get("max_output_channels", 0) <= 0:
            continue
        ha_name = ""
        ha_idx = d.get("hostapi", 0)
        if 0 <= ha_idx < len(hostapis):
            ha_name = hostapis[ha_idx].get("name", "")
        # Prefer WASAPI & DirectSound / MME clean list
        out.append(
            {
                "index": idx,
                "name": d.get("name", f"Device {idx}"),
                "hostapi": ha_name,
                "channels": int(d.get("max_output_channels", 2)),
                "sample_rate": int(d.get("default_samplerate", 44100)),
                "is_default": idx == default_out,
            }
        )
    return out


class StudioBackendServer:
    """Hosts UI static assets, REST control endpoints, and 30fps WebSocket telemetry."""

    def __init__(
        self,
        dsp: DSPEngine,
        receiver: AirPlayReceiverManager,
        sender: AirPlaySenderPlayer,
        ui_dir: str,
        file_picker_cb: Optional[Callable[[str], List[str]]] = None,
    ) -> None:
        self.dsp = dsp
        self.receiver = receiver
        self.sender = sender
        self.ui_dir = ui_dir
        self.file_picker_cb = file_picker_cb

        self._ws_clients: Set[web.WebSocketResponse] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._runner: Optional[web.AppRunner] = None
        self.port: int = 0

    def _build_app(self) -> web.Application:
        app = web.Application(client_max_size=1024 * 1024 * 128)
        app.router.add_get("/ws", self._ws_handler)
        app.router.add_get("/api/bootstrap", self._api_bootstrap)

        # DSP routes
        app.router.add_post("/api/dsp/update", self._api_dsp_update)
        app.router.add_post("/api/dsp/preset", self._api_dsp_preset)
        app.router.add_post("/api/dsp/preset/save", self._api_dsp_preset_save)
        app.router.add_post("/api/dsp/preset/delete", self._api_dsp_preset_delete)
        app.router.add_post("/api/audio-device", self._api_audio_device)

        # Receiver routes
        app.router.add_post("/api/receiver/start", self._api_receiver_start)
        app.router.add_post("/api/receiver/stop", self._api_receiver_stop)

        # Sender / Player routes
        app.router.add_post("/api/sender/scan", self._api_sender_scan)
        app.router.add_post("/api/sender/select-device", self._api_sender_select_device)
        app.router.add_post("/api/sender/output-mode", self._api_sender_output_mode)
        app.router.add_post("/api/sender/volume", self._api_sender_volume)
        app.router.add_post("/api/sender/pick-files", self._api_sender_pick_files)
        app.router.add_post("/api/sender/pick-folder", self._api_sender_pick_folder)
        app.router.add_post("/api/sender/add-paths", self._api_sender_add_paths)
        app.router.add_post("/api/sender/play", self._api_sender_play)
        app.router.add_post("/api/sender/pause", self._api_sender_pause)
        app.router.add_post("/api/sender/stop", self._api_sender_stop)
        app.router.add_post("/api/sender/next", self._api_sender_next)
        app.router.add_post("/api/sender/prev", self._api_sender_prev)
        app.router.add_post("/api/sender/seek", self._api_sender_seek)
        app.router.add_post("/api/sender/remove", self._api_sender_remove)
        app.router.add_post("/api/sender/clear", self._api_sender_clear)
        app.router.add_post("/api/sender/playback-mode", self._api_sender_playback_mode)
        app.router.add_post("/api/sender/cast-windows", self._api_sender_cast_windows)
        app.router.add_post("/api/sender/auto-mute", self._api_sender_auto_mute)

        # Windows Audio / Mute routes
        app.router.add_get("/api/windows-audio/endpoints", self._api_win_endpoints)
        app.router.add_post("/api/windows-audio/mute", self._api_win_mute)
        app.router.add_post("/api/windows-audio/mute-all", self._api_win_mute_all)

        # Logs routes
        app.router.add_get("/api/logs", self._api_logs)
        app.router.add_post("/api/logs/clear", self._api_logs_clear)

        # Sonos HTTP Live Audio stream route
        app.router.add_route("GET", "/api/sonos/live.mp3", self._api_sonos_live_mp3)
        app.router.add_route("HEAD", "/api/sonos/live.mp3", self._api_sonos_live_mp3)

        app.router.add_get("/", self._serve_index)
        app.router.add_static("/", self.ui_dir, show_index=False)
        return app

    async def _serve_index(self, _request: web.Request) -> web.FileResponse:
        return web.FileResponse(os.path.join(self.ui_dir, "index.html"))

    def _light_receiver_state(self, include_art: bool = False) -> Dict[str, Any]:
        st = self.receiver.get_state()
        art = st.get("artwork", "")
        st["artwork_hash"] = hash(art) if art else 0
        if not include_art:
            st.pop("artwork", None)
        return st

    def _light_sender_state(self, include_art: bool = False) -> Dict[str, Any]:
        st = self.sender.get_state()
        cur = st.get("current_track")
        if cur:
            cur = dict(cur)
            art = cur.get("artwork", "")
            cur["artwork_hash"] = hash(art) if art else 0
            if not include_art:
                cur.pop("artwork", None)
            st["current_track"] = cur
        if not include_art:
            for item in st.get("queue", []):
                art = item.pop("artwork", "")
                item["has_artwork"] = bool(art)
        return st

    async def _api_bootstrap(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "dsp": self.dsp.get_config(),
                "receiver": self.receiver.get_state(),
                "sender": self.sender.get_state(),
                "audio_devices": list_output_audio_devices(),
                "network_interfaces": list_network_interfaces(),
                "windows_endpoints": list_windows_render_endpoints(),
                "loopback_devices": list_loopback_devices(),
            }
        )

    async def _api_dsp_update(self, request: web.Request) -> web.Response:
        body = await request.json()
        cfg = self.dsp.update_state(body)
        return web.json_response(cfg)

    async def _api_dsp_preset(self, request: web.Request) -> web.Response:
        body = await request.json()
        cfg = self.dsp.apply_preset(body.get("name", ""))
        return web.json_response(cfg)

    async def _api_dsp_preset_save(self, request: web.Request) -> web.Response:
        body = await request.json()
        try:
            cfg = self.dsp.save_custom_preset(body.get("name", ""))
            return web.json_response({"ok": True, "dsp": cfg})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _api_dsp_preset_delete(self, request: web.Request) -> web.Response:
        body = await request.json()
        cfg = self.dsp.delete_custom_preset(body.get("name", ""))
        return web.json_response({"ok": True, "dsp": cfg})

    async def _api_audio_device(self, request: web.Request) -> web.Response:
        body = await request.json()
        idx = body.get("index")
        dev_idx = int(idx) if idx is not None and idx != "" else None
        self.receiver.set_output_device(dev_idx)
        st = self.sender.set_output_mode(self.sender.output_mode, device_index=dev_idx)
        return web.json_response({"ok": True, "output_device": dev_idx, "sender": st})

    async def _api_receiver_start(self, request: web.Request) -> web.Response:
        body = await request.json()
        name = body.get("name")
        iface_id = body.get("iface_id")
        st = await asyncio.get_event_loop().run_in_executor(
            None, lambda: self.receiver.start(name=name, iface_id=iface_id)
        )
        return web.json_response(st)

    async def _api_receiver_stop(self, _request: web.Request) -> web.Response:
        st = await asyncio.get_event_loop().run_in_executor(None, self.receiver.stop)
        return web.json_response(st)

    async def _api_sender_scan(self, _request: web.Request) -> web.Response:
        devices = await asyncio.get_event_loop().run_in_executor(
            None, lambda: self.sender.scan_devices(timeout=4.0)
        )
        return web.json_response({"devices": devices, "sender": self.sender.get_state()})

    async def _api_sender_select_device(self, request: web.Request) -> web.Response:
        body = await request.json()
        st = self.sender.select_device(body.get("device_id", ""), body.get("password"))
        return web.json_response(st)

    async def _api_sender_output_mode(self, request: web.Request) -> web.Response:
        body = await request.json()
        st = await asyncio.get_event_loop().run_in_executor(
            None, lambda: self.sender.set_output_mode(body.get("mode", "local"))
        )
        return web.json_response(st)

    async def _api_sender_volume(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.sender.set_airplay_volume(float(body.get("volume", 80.0)))
        return web.json_response({"ok": True, "airplay_volume": self.sender.airplay_volume})

    async def _api_sender_pick_files(self, _request: web.Request) -> web.Response:
        paths: List[str] = []
        if self.file_picker_cb:
            paths = await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.file_picker_cb("files")
            )
        if paths:
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.sender.add_files(paths)
            )
        return web.json_response({"added": len(paths), "sender": self.sender.get_state()})

    async def _api_sender_pick_folder(self, _request: web.Request) -> web.Response:
        paths: List[str] = []
        if self.file_picker_cb:
            paths = await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.file_picker_cb("folder")
            )
        if paths:
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.sender.add_files(paths)
            )
        return web.json_response({"added": len(paths), "sender": self.sender.get_state()})

    async def _api_sender_add_paths(self, request: web.Request) -> web.Response:
        body = await request.json()
        paths = [p for p in body.get("paths", []) if isinstance(p, str)]
        if paths:
            await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.sender.add_files(paths)
            )
        return web.json_response({"sender": self.sender.get_state()})

    async def _api_sender_play(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        idx = int(body.get("index", self.sender.current_index))
        start_sec = float(body.get("start_sec", 0.0))
        st = await asyncio.get_event_loop().run_in_executor(
            None, lambda: self.sender.play_index(idx, start_sec)
        )
        return web.json_response(st)

    async def _api_sender_pause(self, _request: web.Request) -> web.Response:
        return web.json_response(self.sender.toggle_pause())

    async def _api_sender_stop(self, _request: web.Request) -> web.Response:
        st = await asyncio.get_event_loop().run_in_executor(None, self.sender.stop)
        return web.json_response(st)

    async def _api_sender_next(self, _request: web.Request) -> web.Response:
        st = await asyncio.get_event_loop().run_in_executor(None, self.sender.next_track)
        return web.json_response(st)

    async def _api_sender_prev(self, _request: web.Request) -> web.Response:
        st = await asyncio.get_event_loop().run_in_executor(None, self.sender.prev_track)
        return web.json_response(st)

    async def _api_sender_seek(self, request: web.Request) -> web.Response:
        body = await request.json()
        return web.json_response(self.sender.seek(float(body.get("seconds", 0.0))))

    async def _api_sender_remove(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.sender.remove_track(int(body.get("index", -1)))
        return web.json_response(self.sender.get_state())

    async def _api_sender_clear(self, _request: web.Request) -> web.Response:
        self.sender.clear_queue()
        return web.json_response(self.sender.get_state())

    async def _api_sender_playback_mode(self, request: web.Request) -> web.Response:
        body = await request.json()
        if "shuffle" in body:
            self.sender.shuffle = bool(body["shuffle"])
        if "repeat" in body and body["repeat"] in ("off", "all", "one"):
            self.sender.repeat = body["repeat"]
        return web.json_response(self.sender.get_state())

    async def _api_sender_cast_windows(self, request: web.Request) -> web.Response:
        body = await request.json()
        action = body.get("action", "start")
        lb = body.get("loopback_index")
        lb_idx = int(lb) if lb is not None and lb != "" else None
        if action == "stop":
            st = await asyncio.get_event_loop().run_in_executor(None, self.sender.stop_windows_cast)
        else:
            st = await asyncio.get_event_loop().run_in_executor(
                None, lambda: self.sender.start_windows_cast(loopback_index=lb_idx)
            )
        return web.json_response({
            "sender": st,
            "windows_endpoints": list_windows_render_endpoints(),
        })

    async def _api_sender_auto_mute(self, request: web.Request) -> web.Response:
        body = await request.json()
        st = self.sender.set_auto_mute_local(bool(body.get("enabled", True)))
        return web.json_response({
            "sender": st,
            "windows_endpoints": list_windows_render_endpoints(),
        })

    async def _api_win_endpoints(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "windows_endpoints": list_windows_render_endpoints(),
            "loopback_devices": list_loopback_devices(),
        })

    async def _api_win_mute(self, request: web.Request) -> web.Response:
        body = await request.json()
        eps = self.sender.mute_controller.set_endpoint_mute(
            body.get("id", ""), bool(body.get("muted", True))
        )
        return web.json_response({"windows_endpoints": eps})

    async def _api_logs(self, _request: web.Request) -> web.Response:
        return web.json_response({"logs": get_recent_logs(250), "log_file": LOG_FILE_PATH})

    async def _api_logs_clear(self, _request: web.Request) -> web.Response:
        clear_recent_logs()
        return web.json_response({"ok": True, "logs": []})

    async def _api_sonos_live_mp3(self, request: web.Request) -> web.StreamResponse:
        sid = request.query.get("sid", "")
        session = self.sender._sonos_session
        if session is None or (sid and session.session_id != sid):
            return web.Response(status=404, text="No active Sonos stream session")

        if request.method == "HEAD":
            return web.Response(
                status=200,
                headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-cache"},
            )

        log.info("Sonos speaker connected to HTTP MP3 stream from %s (sid=%s)", request.remote, sid)
        session.client_connected.set()
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/mpeg",
                "Cache-Control": "no-cache, no-store",
                "Connection": "close",
                "icy-name": "AirPlay Studio Pro",
            },
        )
        await resp.prepare(request)
        loop = asyncio.get_event_loop()
        sub_q = session.subscribe()
        try:
            while not session.stopped:
                try:
                    chunk = await loop.run_in_executor(None, lambda: sub_q.get(timeout=0.5))
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                await resp.write(chunk)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            log.warning("Sonos HTTP client disconnected: %s", exc)
        finally:
            session.unsubscribe(sub_q)
        return resp

    async def _api_win_mute_all(self, request: web.Request) -> web.Response:
        body = await request.json()
        muted = bool(body.get("muted", True))
        if muted:
            eps = self.sender.mute_controller.mute_all_outputs(save_state=True)
        else:
            self.sender.mute_controller._saved_mutes.clear()
            import comtypes
            from pycaw.pycaw import AudioUtilities
            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            for dev in AudioUtilities.GetAllDevices():
                try:
                    if str(dev.id).startswith("{0.0.0.") and "Active" in str(dev.state):
                        dev.EndpointVolume.SetMute(0, None)
                except Exception:
                    pass
            eps = list_windows_render_endpoints()
        return web.json_response({"windows_endpoints": eps})

    async def _api_logs(self, _request: web.Request) -> web.Response:
        return web.json_response({"logs": get_recent_logs(250), "log_file": LOG_FILE_PATH})

    async def _api_logs_clear(self, _request: web.Request) -> web.Response:
        clear_recent_logs()
        return web.json_response({"ok": True, "logs": []})

    async def _api_sonos_live_mp3(self, request: web.Request) -> web.StreamResponse:
        sid = request.query.get("sid", "")
        session = self.sender._sonos_session
        if session is None or (sid and session.session_id != sid):
            return web.Response(status=404, text="No active Sonos stream session")

        if request.method == "HEAD":
            return web.Response(
                status=200,
                headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-cache"},
            )

        log.info("Sonos speaker connected to HTTP MP3 stream from %s (sid=%s)", request.remote, sid)
        session.client_connected.set()
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/mpeg",
                "Cache-Control": "no-cache, no-store",
                "Connection": "close",
                "icy-name": "AirPlay Studio Pro",
            },
        )
        await resp.prepare(request)
        loop = asyncio.get_event_loop()
        sub_q = session.subscribe()
        try:
            while not session.stopped:
                try:
                    chunk = await loop.run_in_executor(None, lambda: sub_q.get(timeout=0.5))
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                await resp.write(chunk)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:
            log.warning("Sonos HTTP client disconnected: %s", exc)
        finally:
            session.unsubscribe(sub_q)
        return resp

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws_clients.add(ws)
        last_rx_art = 0
        last_tx_art = 0
        try:
            async def _sender_loop():
                nonlocal last_rx_art, last_tx_art
                while not ws.closed:
                    rx = self._light_receiver_state(include_art=False)
                    if rx["artwork_hash"] != last_rx_art:
                        last_rx_art = rx["artwork_hash"]
                        rx["artwork"] = self.receiver.get_state().get("artwork", "")
                    tx = self._light_sender_state(include_art=False)
                    cur = tx.get("current_track")
                    cur_hash = cur["artwork_hash"] if cur else 0
                    if cur_hash != last_tx_art:
                        last_tx_art = cur_hash
                        if cur:
                            full_cur = self.sender.get_state().get("current_track")
                            cur["artwork"] = full_cur.get("artwork", "") if full_cur else ""

                    payload = {
                        "type": "tick",
                        "telemetry": self.dsp.get_telemetry(),
                        "receiver": rx,
                        "sender": tx,
                    }
                    await ws.send_str(json.dumps(payload))
                    active = rx.get("playing") or tx.get("playing")
                    await asyncio.sleep(0.033 if active else 0.25)

            task = asyncio.create_task(_sender_loop())
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        if data.get("type") == "dsp":
                            self.dsp.update_state(data.get("payload", {}))
                    except Exception:
                        pass
            task.cancel()
        except Exception:
            pass
        finally:
            self._ws_clients.discard(ws)
        return ws

    def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        ready = threading.Event()

        def _run():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

            async def _boot():
                app = self._build_app()
                self._runner = web.AppRunner(app)
                await self._runner.setup()
                site = web.TCPSite(self._runner, host, port)
                await site.start()
                socks = site._server.sockets if site._server else []
                if socks:
                    self.port = socks[0].getsockname()[1]
                    self.sender.http_port = self.port
                ready.set()

            self._loop.run_until_complete(_boot())
            self._loop.run_forever()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        ready.wait(timeout=10.0)
        return self.port

    def stop(self) -> None:
        if self._loop and self._runner:
            fut = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop)
            try:
                fut.result(timeout=2.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
