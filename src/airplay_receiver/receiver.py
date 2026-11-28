"""AirPlay 2 Receiver Manager built on openairplay/airplay2-receiver (ap2_core).

Provides Windows auto-NIC detection, modern zeroconf registration,
real-time Pro DSP/EQ hook, volume sync, and live Now-Playing metadata/artwork.
"""

from __future__ import annotations

import base64
import http.server
import pprint
import socket
import socketserver
import threading
import time
from threading import current_thread
from typing import Any, Callable, Dict, List, Optional

import netifaces as ni
from biplist import InvalidPlistException, readPlistFromString, writePlistToString
from zeroconf import IPVersion, NonUniqueNameException, ServiceInfo, Zeroconf

from ..ap2_core.airplay1 import AP1Security
from ..ap2_core.bitflags import FeatureFlags, StatusFlags
from ..ap2_core.connections.audio import Audio
from ..ap2_core.connections.event import EventGeneric
from ..ap2_core.connections.session_properties import Session
from ..ap2_core.connections.stream import Stream
from ..ap2_core.dxxp import parse_dxxp
from ..ap2_core.pairing.hap import LTPK, DeviceProperties, HAPSocket, Hap
from ..ap2_core.playfair import FairPlayAES, PlayFair
from ..ap2_core.sdphandler import SDPHandler
from ..ap2_core.utils import get_screen_logger, interpolate, set_volume_callbacks
from ..dsp.engine import DSPEngine

PI = b"aa5cb8df-7f14-4249-901a-5e748ce57a93"
SERVER_VERSION = "366.0"
HTTP_CT_BPLIST = "application/x-apple-binary-plist"
HTTP_CT_PARAM = "text/parameters"
HTTP_CT_IMAGE = "image/"
HTTP_CT_DMAP = "application/x-dmap-tagged"
AIRPLAY_BUFFER = 8388608


def _get_default_route_ip() -> Optional[str]:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def list_network_interfaces() -> List[Dict[str, Any]]:
    default_ip = _get_default_route_ip()
    result: List[Dict[str, Any]] = []
    for iface in ni.interfaces():
        addrs = ni.ifaddresses(iface)
        v4_list = addrs.get(ni.AF_INET, [])
        link_list = addrs.get(ni.AF_LINK, [])
        mac = link_list[0].get("addr") if link_list else None
        for entry in v4_list:
            ip = entry.get("addr")
            if not ip or ip.startswith("127.") or ip.startswith("169.254."):
                continue
            result.append(
                {
                    "id": iface,
                    "ipv4": ip,
                    "mac": mac or "02:11:22:33:44:55",
                    "is_default": ip == default_ip,
                }
            )
    return result


def _hex_bitmask(val: int) -> str:
    if val.bit_length() <= 32:
        return hex(val)
    return f"{hex(val & 0xffffffff)},{hex((val >> 32) & 0xffffffff)}"


class _AP2Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    timeout = 60

    def __init__(self, addr_port, handler, manager: "AirPlayReceiverManager"):
        self.manager = manager
        self.connections: Dict[Any, Any] = {}
        self.serv_addr, self.serv_port = addr_port
        self.event_proc = None
        self.event_port = None
        self.timing_proc = None
        self.timing_port = None
        self.streams: List[Stream] = []
        self.sessions: List[Session] = []
        super().__init__(addr_port, handler)

    def get_request(self):
        client_socket, client_addr = super().get_request()
        self.connections[client_addr] = client_socket
        return client_socket, client_addr

    def upgrade_to_encrypted(self, client_address, shared_key):
        client_socket = self.connections[client_address]
        hap_socket = HAPSocket(client_socket, shared_key)
        self.connections[client_address] = hap_socket
        return hap_socket

    def shutdown_all(self):
        for s in list(self.streams):
            try:
                s.teardown()
            except Exception:
                pass
        self.streams.clear()
        for proc in (self.event_proc, self.timing_proc):
            if proc:
                try:
                    proc.terminate()
                    proc.join(timeout=1.5)
                except Exception:
                    pass
        self.event_proc = None
        self.timing_proc = None


class _StudioAP2Handler(http.server.BaseHTTPRequestHandler):
    pp = pprint.PrettyPrinter()

    HANDLERS = {
        "POST": {
            "/command": "handle_command",
            "/feedback": "handle_feedback",
            "/audioMode": "handle_audiomode",
            "/auth-setup": "handle_auth_setup",
            "/fp-setup": "handle_fp_setup",
            "/fp-setup2": "handle_auth_setup",
            "/pair-pin-start": "handle_pair_pin_start",
            "/pair-setup": "handle_pair_setup",
            "/pair-verify": "handle_pair_verify",
            "/pair-add": "handle_pair_add",
            "/pair-remove": "handle_pair_remove",
            "/pair-list": "handle_pair_list",
            "/configure": "handle_configure",
        },
        "GET": {
            "/info": "handle_info",
        },
    }

    def __init__(self, sock, client_address, server):
        self.aeskeyobj = None
        self.fairplay_keymsg = None
        self.ecdh_shared_key = None
        self.session = None
        self.hap = None
        self.aud_params = None
        self.sdp = None
        self.is_encrypted = False
        self.logger = get_screen_logger(f"AP2:{client_address[0]}:{current_thread().name}", level="INFO")
        super().__init__(sock, client_address, server)

    def log_message(self, format, *args):
        return

    @property
    def mgr(self) -> AirPlayReceiverManager:
        return self.server.manager

    def parse_request(self):
        self.raw_requestline = self.raw_requestline.replace(b"RTSP/1.0", b"HTTP/1.1")
        r = super().parse_request()
        self.protocol_version = "RTSP/1.0"
        self.close_connection = 0
        cn = self.headers.get("X-Apple-Client-Name")
        if cn:
            self.mgr.update_state(client_name=cn, connected=True)
        return r

    def send_response(self, code, message=None):
        if message is None:
            message = self.responses[code][0] if code in self.responses else ""
        response = f"{self.protocol_version} {code} {message}\r\n"
        self.wfile.write(response.encode())

    def version_string(self):
        return f"AirTunes/{SERVER_VERSION}"

    def dispatch(self):
        path = self.path.split("?")[0]
        try:
            method_name = self.HANDLERS[self.command][path]
            getattr(self, method_name)()
        except KeyError:
            self.send_error(404, f"Method {self.command} Path {path} not implemented")
            self.hap = None

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        if "Apple-Challenge" in self.headers:
            apple_response = AP1Security.compute_apple_response(
                self.headers["Apple-Challenge"], self.mgr.ip4_bin, self.mgr.device_id_bin
            )
            self.send_header("Apple-Jack-Status", "connected; type=analog")
            self.send_header("Apple-Response", apple_response)
        self.send_header(
            "Public",
            "ANNOUNCE, SETUP, RECORD, PAUSE, FLUSH, FLUSHBUFFERED, TEARDOWN, OPTIONS, POST, GET, PUT, SETPEERSX, SETMAGICCOOKIE",
        )
        self.end_headers()

    def do_ANNOUNCE(self):
        if self.headers.get("Content-Type") == "application/sdp":
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                sdp_body = self.rfile.read(content_len).decode("utf-8", errors="replace")
                sdp = SDPHandler(sdp_body)
                self.aud_params = getattr(sdp, "params", None)
                if sdp.has_mfi:
                    self.send_response(404)
                    self.hap = None
                else:
                    if sdp.has_fp and self.fairplay_keymsg:
                        self.aeskeyobj = FairPlayAES(
                            fpaeskeyb64=sdp.aeskey, aesivb64=sdp.aesiv, keymsg=self.fairplay_keymsg
                        )
                    elif sdp.has_rsa:
                        self.aeskeyobj = FairPlayAES(rsaaeskeyb64=sdp.aeskey, aesivb64=sdp.aesiv)
                    self.send_response(200)
                    self.send_header("Server", self.version_string())
                    self.send_header("CSeq", self.headers.get("CSeq", "0"))
                    self.end_headers()
                self.sdp = sdp

    def do_FLUSHBUFFERED(self):
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                plist = readPlistFromString(self.rfile.read(content_len))
                fr = plist.get("flushFromSeq", 0)
                if "flushUntilSeq" in plist:
                    to = plist["flushUntilSeq"]
                    for s in self.server.streams:
                        if s.isAudio() and s.isInitialized():
                            s.getAudioConnection().send(f"flush_from_until_seq-{fr}-{to}")

    def do_SETUP(self):
        if self.headers.get("Transport"):
            sr = int(getattr(self.sdp, "audio_format_sr", 44100) or 44100)
            stream = {
                "audioFormat": getattr(self.sdp, "AirplayAudFmt", 1 << 12),
                "latencyMin": sr // 4
                if not getattr(self.sdp, "minlatency", 0)
                else int(self.sdp.minlatency),
                "latencyMax": sr * 2
                if not getattr(self.sdp, "maxlatency", 0)
                else int(self.sdp.maxlatency),
                "ct": 0,
                "shk": self.aeskeyobj.aeskey if self.aeskeyobj else b"",
                "shiv": self.aeskeyobj.aesiv if self.aeskeyobj else b"",
                "spf": int(getattr(self.sdp, "spf", 352) or 352),
                "type": int(getattr(self.sdp, "payload_type", 96) or 96),
                "controlPort": 0,
            }
            streamobj = Stream(
                stream,
                self.mgr.ipv4,
                buff_size=AIRPLAY_BUFFER,
                stream_id=self.mgr.next_stream_id(),
                shared_key=self.ecdh_shared_key,
                isDebug=False,
                aud_params=self.aud_params,
            )
            self.server.streams.append(streamobj)
            if not self.server.event_proc:
                self.server.event_port, self.server.event_proc = EventGeneric.spawn(
                    self.server.server_address, name="events", shared_key=self.ecdh_shared_key
                )
            if not self.server.timing_proc:
                self.server.timing_port, self.server.timing_proc = EventGeneric.spawn(
                    self.server.server_address, name="ntp", shared_key=self.ecdh_shared_key
                )
            res = [
                "RTP/AVP/UDP",
                "unicast",
                "mode=record",
                f"control_port={streamobj.getControlPort()}",
                f"server_port={streamobj.getDataPort()}",
                f"timing_port={self.server.timing_port}",
            ]
            self.send_response(200)
            self.send_header("Transport", ";".join(res))
            self.send_header("Session", "1")
            self.send_header("Audio-Jack-Status", "connected; type=analog")
            self.send_header("Server", self.version_string())
            self.send_header("CSeq", self.headers.get("CSeq", "0"))
            self.end_headers()
            self.mgr.set_session_active(True)
            return

        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                plist = readPlistFromString(self.rfile.read(content_len))
                if not self.session:
                    self.session = Session(plist, self.fairplay_keymsg)

                if "streams" not in plist:
                    self.server.event_port, self.server.event_proc = EventGeneric.spawn(
                        self.server.server_address, name="events", shared_key=self.ecdh_shared_key
                    )
                    dev_setup = dict(self.mgr.device_setup)
                    dev_setup["eventPort"] = self.server.event_port
                    res = writePlistToString(dev_setup)
                else:
                    setup_data: Dict[str, Any] = {"streams": []}
                    for stream in plist["streams"]:
                        s = Stream(
                            stream,
                            self.mgr.ipv4,
                            buff_size=AIRPLAY_BUFFER,
                            stream_id=self.mgr.next_stream_id(),
                            shared_key=self.ecdh_shared_key,
                            isDebug=False,
                        )
                        self.server.streams.append(s)
                        setup_data["streams"].append(s.descriptor)
                    res = writePlistToString(setup_data)
                    self.mgr.set_session_active(True)

                self.send_response(200)
                self.send_header("Content-Length", str(len(res)))
                self.send_header("Content-Type", HTTP_CT_BPLIST)
                self.send_header("Server", self.version_string())
                self.send_header("CSeq", self.headers.get("CSeq", "0"))
                self.end_headers()
                self.wfile.write(res)
                return
        self.send_error(404)

    def do_GET_PARAMETER(self):
        content_len = int(self.headers.get("Content-Length", 0))
        params_res = {}
        if content_len > 0:
            for p in self.rfile.read(content_len).splitlines():
                if p == b"volume":
                    params_res[p] = str(self.mgr.get_ap_volume()).encode()
        res = b"\r\n".join(b"%s: %s" % (k, v) for k, v in params_res.items()) + b"\r\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(res)))
        self.send_header("Content-Type", HTTP_CT_PARAM)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()
        self.wfile.write(res)

    def do_SET_PARAMETER(self):
        content_type = self.headers.get("Content-Type", "")
        content_len = int(self.headers.get("Content-Length", 0))
        if content_type == HTTP_CT_PARAM and content_len > 0:
            body = self.rfile.read(content_len)
            for p in body.splitlines():
                if b":" not in p:
                    continue
                k, v = p.split(b":", 1)
                if k == b"volume":
                    try:
                        self.mgr.set_ap_volume(float(v.strip()))
                    except ValueError:
                        pass
                elif k == b"progress":
                    prog = v.decode("utf-8", errors="ignore").strip()
                    for s in self.server.streams:
                        if s.isAudio() and s.isInitialized():
                            s.getAudioConnection().send(f"progress-{prog}")
                    try:
                        st, cu, sp = [int(x) for x in prog.split("/")]
                        sr = self.mgr.state.get("sample_rate", 44100) or 44100
                        dur = max(0.0, (sp - st) / sr)
                        pos = max(0.0, (cu - st) / sr)
                        self.mgr.update_state(position=pos, duration=dur)
                    except Exception:
                        pass
        elif content_type.startswith(HTTP_CT_IMAGE) and content_len > 0:
            img_bytes = self.rfile.read(content_len)
            mime = content_type.split(";")[0].strip() or "image/jpeg"
            b64 = base64.b64encode(img_bytes).decode("ascii")
            self.mgr.update_state(artwork=f"data:{mime};base64,{b64}")
        elif content_type == HTTP_CT_DMAP and content_len > 0:
            raw = self.rfile.read(content_len)
            try:
                parsed = parse_dxxp(raw)
                if isinstance(parsed, dict):
                    self.mgr.update_state(
                        title=parsed.get("dmap.itemname") or self.mgr.state.get("title"),
                        artist=parsed.get("daap.songartist") or self.mgr.state.get("artist"),
                        album=parsed.get("daap.songalbum") or self.mgr.state.get("album"),
                    )
            except Exception:
                pass
        elif content_len > 0:
            self.rfile.read(content_len)

        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def do_RECORD(self):
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                self.rfile.read(content_len)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.send_header("Audio-Latency", "0")
        self.end_headers()

    def do_SETRATEANCHORTIME(self):
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                plist = readPlistFromString(self.rfile.read(content_len))
                rate = plist.get("rate", 0)
                if rate == 1:
                    self.mgr.update_state(playing=True, connected=True)
                    for s in self.server.streams:
                        if s.isAudio() and s.isInitialized():
                            s.getAudioConnection().send(f"play-{plist['rtpTime']}")
                elif rate == 0:
                    self.mgr.update_state(playing=False)
                    for s in self.server.streams:
                        if s.isAudio() and s.isInitialized():
                            s.getAudioConnection().send("pause")
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def do_TEARDOWN(self):
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                plist = readPlistFromString(self.rfile.read(content_len))
                if "streams" in plist:
                    for s in plist["streams"]:
                        sid = s.get("streamID")
                        stype = s.get("type")
                        for st in self.server.streams:
                            if stype == st.getStreamType() and sid == st.getStreamID():
                                st.teardown()
                        self.server.streams[:] = [st for st in self.server.streams if not st.isCulled()]
                if plist == {} and len(self.server.streams) == 0:
                    if self.server.event_proc:
                        self.server.event_proc.terminate()
                    self.mgr.update_state(playing=False, connected=False)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()
        if not self.server.streams:
            self.mgr.set_session_active(False)
            self.mgr.update_state(playing=False, connected=False)

    def do_SETPEERS(self):
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len > 0:
            self.rfile.read(content_len)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def do_SETPEERSX(self):
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len > 0:
            self.rfile.read(content_len)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def do_FLUSH(self):
        if "RTP-Info" in self.headers:
            try:
                seq, rtptime = self.headers["RTP-Info"].split(";")
                seq = seq.split("=")[1]
                rtptime = rtptime.split("=")[1]
                for s in self.server.streams:
                    if s.isAudio() and s.isInitialized():
                        s.getAudioConnection().send(f"flush_seq_rtptime-{seq}-{rtptime}")
            except Exception:
                pass
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def do_SETMAGICCOOKIE(self):
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len > 0:
            self.rfile.read(content_len)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def handle_command(self):
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                plist = readPlistFromString(self.rfile.read(content_len))
                params = plist.get("params", {})
                if isinstance(params, dict):
                    np_params = params.get("params", params)
                    if isinstance(np_params, dict):
                        updates: Dict[str, Any] = {}
                        if "kMRMediaRemoteNowPlayingInfoTitle" in np_params:
                            updates["title"] = np_params["kMRMediaRemoteNowPlayingInfoTitle"]
                        if "kMRMediaRemoteNowPlayingInfoArtist" in np_params:
                            updates["artist"] = np_params["kMRMediaRemoteNowPlayingInfoArtist"]
                        if "kMRMediaRemoteNowPlayingInfoAlbum" in np_params:
                            updates["album"] = np_params["kMRMediaRemoteNowPlayingInfoAlbum"]
                        if "kMRMediaRemoteNowPlayingInfoDuration" in np_params:
                            updates["duration"] = float(np_params["kMRMediaRemoteNowPlayingInfoDuration"])
                        if "kMRMediaRemoteNowPlayingInfoElapsedTime" in np_params:
                            updates["position"] = float(np_params["kMRMediaRemoteNowPlayingInfoElapsedTime"])
                        if "kMRMediaRemoteNowPlayingInfoPlaybackRate" in np_params:
                            updates["playing"] = float(np_params["kMRMediaRemoteNowPlayingInfoPlaybackRate"]) > 0
                        art = np_params.get("kMRMediaRemoteNowPlayingInfoArtworkData")
                        if isinstance(art, (bytes, bytearray)) and len(art) > 0:
                            mime = np_params.get("kMRMediaRemoteNowPlayingInfoArtworkMIMEType", "image/jpeg")
                            updates["artwork"] = f"data:{mime};base64,{base64.b64encode(art).decode('ascii')}"
                        if updates:
                            self.mgr.update_state(**updates)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def handle_feedback(self):
        self.handle_generic(feedback=True)

    def handle_audiomode(self):
        self.handle_generic()

    def handle_generic(self, feedback=False):
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST:
            content_len = int(self.headers.get("Content-Length", 0))
            if content_len > 0:
                self.rfile.read(content_len)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        res = b""
        if feedback:
            if len(self.server.streams) > 0:
                stream_data = {"streams": [s.getDescriptor() for s in self.server.streams]}
            else:
                stream_data = {}
            res = writePlistToString(stream_data)
            self.send_header("Content-Length", str(len(res)))
            self.send_header("Content-Type", HTTP_CT_BPLIST)
        self.end_headers()
        if feedback:
            self.wfile.write(res)

    def handle_auth_setup(self):
        self.handle_X_setup("auth")

    def handle_fp_setup(self):
        self.handle_X_setup("fp")

    def handle_X_setup(self, op: str = ""):
        response = b""
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len > 0:
            self.fairplay_keymsg = body = self.rfile.read(content_len)
            if op == "fp":
                pf = PlayFair()
                pf_info = PlayFair.fairplay_s()
                response = pf.fairplay_setup(pf_info, body)
            elif op == "auth":
                try:
                    readPlistFromString(body)
                except InvalidPlistException:
                    self.send_response(404)
                    return
        if response:
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.send_header("Server", self.version_string())
            self.send_header("CSeq", self.headers.get("CSeq", "0"))
            self.end_headers()
            if op == "fp":
                self.wfile.write(response)
        else:
            self.send_error(101)

    def handle_pair_pin_start(self):
        if not self.hap:
            self.hap = Hap(PI, False)
        self.send_response(200)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()

    def handle_pair_setup(self):
        self.handle_pair_SV("setup")

    def handle_pair_verify(self):
        self.handle_pair_SV("verify")

    def handle_pair_SV(self, op):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if not self.hap:
            self.hap = Hap(PI, False)
        if op == "verify":
            res = self.hap.pair_verify(body)
        else:
            res = self.hap.pair_setup(body, self.mgr.dev_props.getDevicePassword())

        self.send_response(200)
        self.send_header("Content-Length", str(len(res)))
        self.send_header("Content-Type", self.headers.get("Content-Type", "application/pairing+tlv8"))
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()
        self.wfile.write(res)

        if self.hap.encrypted and not self.hap.mfi_setup:
            self.ecdh_shared_key = self.hap.accessory_shared_key
            self.upgrade_to_encrypted(self.hap.accessory_shared_key)

    def handle_pair_add(self):
        self.handle_pair_ARL("add")

    def handle_pair_remove(self):
        self.handle_pair_ARL("remove")

    def handle_pair_list(self):
        self.handle_pair_ARL("list")

    def handle_pair_ARL(self, op):
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len > 0:
            body = self.rfile.read(content_len)
            if op == "add":
                res = self.hap.pair_add(body)
            elif op == "remove":
                res = self.hap.pair_remove(body)
            else:
                res = self.hap.pair_list(body)
            self.send_response(200)
            self.send_header("Content-Type", self.headers.get("Content-Type", "application/pairing+tlv8"))
            self.send_header("Content-Length", str(len(res)))
            self.send_header("Server", self.version_string())
            self.send_header("CSeq", self.headers.get("CSeq", "0"))
            self.end_headers()
            self.wfile.write(res)

    def handle_configure(self):
        content_len = int(self.headers.get("Content-Length", 0))
        acl = 0
        dn = self.mgr.name
        hkac = True
        pw = ""
        if content_len > 0:
            plist = readPlistFromString(self.rfile.read(content_len))
            cd = plist.get("ConfigurationDictionary", {})
            if "Access_Control_Level" in cd:
                acl = int(cd["Access_Control_Level"])
                self.mgr.dev_props.setDeviceACL(acl)
            if "Device_Name" in cd:
                dn = cd["Device_Name"]
                self.mgr.dev_props.setDeviceName(dn)
            if "Enable_HK_Access_Control" in cd:
                hkac = bool(cd["Enable_HK_Access_Control"])
                self.mgr.dev_props.setHKACL(hkac)
            if "Password" in cd:
                pw = cd["Password"]
                self.mgr.dev_props.setDevicePassword(pw)

        accessory_id, accessory_ltpk = self.hap.configure()
        configure_info = {
            "Identifier": accessory_id.decode("utf-8"),
            "Enable_HK_Access_Control": hkac,
            "PublicKey": accessory_ltpk,
            "Device_Name": dn,
            "Access_Control_Level": acl,
        }
        if pw:
            configure_info["Password"] = pw
        res = writePlistToString(configure_info)
        self.send_response(200)
        self.send_header("Content-Length", str(len(res)))
        self.send_header("Content-Type", HTTP_CT_BPLIST)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()
        self.wfile.write(res)

    def handle_info(self):
        content_len = int(self.headers.get("Content-Length", 0))
        if self.headers.get("Content-Type") == HTTP_CT_BPLIST and content_len > 0:
            plist = readPlistFromString(self.rfile.read(content_len))
            if "qualifier" not in plist or "txtAirPlay" not in plist["qualifier"]:
                self.send_error(404)
                return
        res = writePlistToString(self.mgr.device_info)
        self.send_response(200)
        self.send_header("Content-Length", str(len(res)))
        self.send_header("Content-Type", HTTP_CT_BPLIST)
        self.send_header("Server", self.version_string())
        self.send_header("CSeq", self.headers.get("CSeq", "0"))
        self.end_headers()
        self.wfile.write(res)

    def upgrade_to_encrypted(self, shared_key):
        self.request = self.server.upgrade_to_encrypted(self.client_address, shared_key)
        self.connection = self.request
        self.rfile = self.connection.makefile("rb", self.rbufsize)
        self.wfile = self.connection.makefile("wb")
        self.is_encrypted = True


class AirPlayReceiverManager:
    """Lifecycle and state controller for the AirPlay 2 Receiver."""

    def __init__(self, dsp: DSPEngine, name: str = "AirPlay Studio PC") -> None:
        self.dsp = dsp
        self.name = name
        self.port = 7000
        self.features = int(FeatureFlags.GetDefaultAirplayTwoFlags(FeatureFlags))
        self.status_flags = int(StatusFlags.GetDefaultStatusFlags(StatusFlags))
        self.dev_props = DeviceProperties(PI, False)
        self.ltpk = LTPK(PI, False)

        self.iface_id: Optional[str] = None
        self.ipv4: Optional[str] = None
        self.ip4_bin: bytes = b""
        self.device_id: str = "02:11:22:33:44:55"
        self.device_id_bin: bytes = b"\x02\x11\x22\x33\x44\x55"

        self._stream_id = 0
        self._lock = threading.RLock()
        self._running = False
        self._server: Optional[_AP2Server] = None
        self._server_thread: Optional[threading.Thread] = None
        self._zeroconf: Optional[Zeroconf] = None
        self._service_info: Optional[ServiceInfo] = None
        self._raop_info: Optional[ServiceInfo] = None

        self.device_info: Dict[str, Any] = {}
        self.device_setup: Dict[str, Any] = {}
        self.mdns_props: Dict[str, Any] = {}

        self.state: Dict[str, Any] = {
            "enabled": False,
            "name": self.name,
            "ipv4": "",
            "port": self.port,
            "iface_id": "",
            "connected": False,
            "playing": False,
            "client_name": "",
            "title": "Waiting for AirPlay Stream...",
            "artist": "Connect from iPhone, iPad, or Mac",
            "album": "",
            "artwork": "",
            "codec": "",
            "sample_rate": 44100,
            "sample_size": 16,
            "channels": 2,
            "position": 0.0,
            "duration": 0.0,
            "error": "",
        }

        # Wire DSP & audio status hooks
        Audio.dsp_hook = self._on_audio_pcm
        Audio.status_hook = self._on_audio_format
        set_volume_callbacks(self.get_ap_volume, self.set_ap_volume)

    def _on_audio_pcm(self, pcm_bytes: bytes, sample_rate: int, channels: int) -> bytes:
        self.dsp.set_sample_rate(sample_rate)
        return self.dsp.process_pcm16_bytes(pcm_bytes, channels=channels, apply_master_volume=True)

    def _on_audio_format(self, info: Dict[str, Any]) -> None:
        self.update_state(
            codec=info.get("codec", ""),
            sample_rate=info.get("sample_rate", 44100),
            sample_size=info.get("sample_size", 16),
            channels=info.get("channels", 2),
            playing=True,
            connected=True,
        )

    def get_ap_volume(self) -> float:
        vol = self.dsp.master_volume
        if vol <= 0.005:
            return -144.0
        return float(interpolate(min(1.0, max(0.0, vol)), 0.0, 1.0, -30.0, 0.0))

    def set_ap_volume(self, db_vol: float) -> None:
        if db_vol <= -140.0 or db_vol <= -30.0:
            self.dsp.update_state({"master_volume": 0.0})
        else:
            lin = float(interpolate(max(-30.0, min(0.0, db_vol)), -30.0, 0.0, 0.0, 1.0))
            self.dsp.update_state({"master_volume": lin})

    def next_stream_id(self) -> int:
        with self._lock:
            self._stream_id = (self._stream_id + 1) & 0xFFFFFFFF
            return self._stream_id

    def update_state(self, **kwargs: Any) -> None:
        with self._lock:
            self.state.update(kwargs)

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.state)

    def set_output_device(self, device_index: Optional[int]) -> None:
        Audio.output_device = device_index

    def _build_structs(self) -> None:
        self.device_info = {
            "audioLatencies": [{"inputLatencyMicros": 0, "outputLatencyMicros": 400000}],
            "deviceID": self.device_id,
            "features": int(self.features),
            "keepAliveLowPower": True,
            "keepAliveSendStatsAsBody": True,
            "manufacturer": "AirPlayStudio",
            "model": "ReceiverPro",
            "name": self.name,
            "nameIsFactoryDefault": False,
            "pi": PI.decode(),
            "protocolVersion": "1.1",
            "sdk": "AirPlay;2.0.2",
            "sourceVersion": SERVER_VERSION,
            "statusFlags": _hex_bitmask(self.status_flags),
        }
        self.device_setup = {
            "eventPort": 0,
            "timingPort": 0,
            "timingPeerInfo": {"Addresses": [self.ipv4], "ID": self.device_id},
        }
        self.mdns_props = {
            "acl": "0",
            "deviceid": self.device_id,
            "features": _hex_bitmask(self.features),
            "flags": _hex_bitmask(self.status_flags),
            "gcgl": "0",
            "gid": "5dccfd20-b166-49cc-a593-6abd5f724ddb",
            "manufacturer": "AirPlayStudio",
            "model": "Airplay2-Receiver",
            "name": self.name,
            "protovers": "1.1",
            "rsf": "0x0",
            "serialNumber": self.device_id,
            "srcvers": SERVER_VERSION,
            "ch": "2",
            "cn": "0,1,2",
            "pi": PI.decode(),
            "pk": self.ltpk.get_pub_string(),
            "sf": _hex_bitmask(self.status_flags),
        }

    def set_session_active(self, active: bool) -> None:
        flag = int(StatusFlags.getRecvSessActive(StatusFlags))
        if active and not (self.status_flags & flag):
            self.status_flags ^= flag
        elif not active and (self.status_flags & flag):
            self.status_flags ^= flag
        self._build_structs()
        if self._zeroconf and self._service_info:
            try:
                self._service_info = ServiceInfo(
                    "_airplay._tcp.local.",
                    f"{self.name}._airplay._tcp.local.",
                    addresses=[self.ip4_bin],
                    port=self.port,
                    properties=self.mdns_props,
                    server=f"{self.device_id.replace(':', '')}@{self.name}._airplay.local.",
                )
                self._zeroconf.update_service(self._service_info)
            except Exception:
                pass

    def start(self, name: Optional[str] = None, iface_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self._running:
                self.stop()
            if name:
                self.name = name.strip()[:40] or "AirPlay Studio PC"
            ifaces = list_network_interfaces()
            if not ifaces:
                self.update_state(enabled=False, error="No active IPv4 network interface found")
                return self.get_state()

            chosen = None
            if iface_id:
                chosen = next((i for i in ifaces if i["id"] == iface_id), None)
            if not chosen:
                chosen = next((i for i in ifaces if i["is_default"]), ifaces[0])

            self.iface_id = chosen["id"]
            self.ipv4 = chosen["ipv4"]
            self.ip4_bin = socket.inet_pton(socket.AF_INET, self.ipv4)
            self.device_id = chosen["mac"].upper()
            try:
                self.device_id_bin = bytes.fromhex(self.device_id.replace(":", "").replace("-", ""))
            except ValueError:
                self.device_id_bin = b"\x02\x11\x22\x33\x44\x55"
                self.device_id = "02:11:22:33:44:55"

            self.dev_props.setDeviceName(self.name)
            self._build_structs()

            # Bind RTSP server on port 7000 (or fallback free port)
            bound_port = 7000
            try:
                self._server = _AP2Server((self.ipv4, 7000), _StudioAP2Handler, self)
            except OSError:
                self._server = _AP2Server((self.ipv4, 0), _StudioAP2Handler, self)
                bound_port = self._server.server_address[1]
            self.port = bound_port

            self._server_thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._server_thread.start()

            # Register mDNS services (_airplay._tcp + _raop._tcp)
            mac_compact = self.device_id.replace(":", "").upper()
            raop_props = {
                "txtvers": "1",
                "ch": "2",
                "cn": "0,1,2",
                "et": "0,1,3",
                "md": "0,1,2",
                "pw": "false",
                "sr": "44100",
                "ss": "16",
                "tp": "UDP",
                "vs": SERVER_VERSION,
                "am": "AirPlayStudio",
                "pk": self.ltpk.get_pub_string(),
            }
            self._zeroconf = Zeroconf(ip_version=IPVersion.V4Only)
            try:
                self._service_info = ServiceInfo(
                    "_airplay._tcp.local.",
                    f"{self.name}._airplay._tcp.local.",
                    addresses=[self.ip4_bin],
                    port=self.port,
                    properties=self.mdns_props,
                    server=f"{mac_compact}@{self.name}._airplay.local.",
                )
                self._zeroconf.register_service(self._service_info)
            except NonUniqueNameException:
                self.name = f"{self.name} ({int(time.time()) % 100})"
                self._service_info = ServiceInfo(
                    "_airplay._tcp.local.",
                    f"{self.name}._airplay._tcp.local.",
                    addresses=[self.ip4_bin],
                    port=self.port,
                    properties=self.mdns_props,
                    server=f"{mac_compact}@{self.name}._airplay.local.",
                )
                self._zeroconf.register_service(self._service_info)

            try:
                self._raop_info = ServiceInfo(
                    "_raop._tcp.local.",
                    f"{mac_compact}@{self.name}._raop._tcp.local.",
                    addresses=[self.ip4_bin],
                    port=self.port,
                    properties=raop_props,
                    server=f"{mac_compact}@{self.name}._raop.local.",
                )
                self._zeroconf.register_service(self._raop_info)
            except Exception:
                self._raop_info = None

            self._running = True
            self.update_state(
                enabled=True,
                name=self.name,
                ipv4=self.ipv4,
                port=self.port,
                iface_id=self.iface_id,
                error="",
            )
            return self.get_state()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._running = False
            if self._zeroconf:
                for info in (self._service_info, self._raop_info):
                    if info:
                        try:
                            self._zeroconf.unregister_service(info)
                        except Exception:
                            pass
                try:
                    self._zeroconf.close()
                except Exception:
                    pass
            self._zeroconf = None
            self._service_info = None
            self._raop_info = None

            if self._server:
                try:
                    self._server.shutdown_all()
                    self._server.shutdown()
                    self._server.server_close()
                except Exception:
                    pass
            self._server = None
            self._server_thread = None
            self.update_state(enabled=False, connected=False, playing=False)
            return self.get_state()
