import os
import queue
import socket
import threading

from ..utils import get_file_logger, get_free_port


class ThreadHandle:
    """Thread wrapper compatible with multiprocessing.Process.terminate/join."""

    def __init__(self, target, args=(), stop_event=None):
        self.stop_event = stop_event or threading.Event()
        self.thread = threading.Thread(target=target, args=args, daemon=True)

    def start(self):
        self.thread.start()

    def terminate(self):
        self.stop_event.set()

    def join(self, timeout=2.0):
        self.thread.join(timeout=timeout)


class EventGeneric:
    def __init__(self, addr=None, port=None, name='events', shared_key=None, isDebug=False, stop_event=None):
        self.name = name
        self.isDebug = isDebug
        self.shared_key = shared_key
        self.stop_event = stop_event or threading.Event()
        if port is None:
            self.port = get_free_port()
        else:
            self.port = port
        if addr is not None:
            self.addr, _ = addr
        else:
            self.addr = "0.0.0.0"

    def serve(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.5)
        try:
            sock.bind((self.addr, self.port))
            sock.listen(1)
            while not self.stop_event.is_set():
                try:
                    conn, _addr = sock.accept()
                except socket.timeout:
                    continue
                conn.settimeout(0.5)
                try:
                    while not self.stop_event.is_set():
                        try:
                            data = conn.recv(1024)
                            if not data:
                                break
                        except socket.timeout:
                            continue
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                break
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except Exception:
                pass

    @staticmethod
    def spawn(addr=None, port=None, name='events', shared_key=None, isDebug=False):
        stop_event = threading.Event()
        event = EventGeneric(addr, port, name, shared_key, isDebug, stop_event=stop_event)
        handle = ThreadHandle(target=event.serve, stop_event=stop_event)
        handle.start()
        return event.port, handle
