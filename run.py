"""Main launcher for AirPlay Studio Pro (Desktop pywebview + optional --web mode)."""

from __future__ import annotations

import argparse
import atexit
import os
import sys
import threading
import tkinter as tk
from tkinter import filedialog
from typing import List

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = BASE_DIR
if BUNDLE_DIR not in sys.path:
    sys.path.insert(0, BUNDLE_DIR)

from src.airplay_receiver.receiver import AirPlayReceiverManager
from src.airplay_sender.sender import AirPlaySenderPlayer
from src.dsp.engine import DSPEngine
from src.server.app import StudioBackendServer
from src.utils.logger import setup_logging


def _tk_pick(kind: str) -> List[str]:
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if kind == "folder":
            folder = filedialog.askdirectory(title="Chọn thư mục nhạc")
            return [folder] if folder else []
        files = filedialog.askopenfilenames(
            title="Chọn file nhạc",
            filetypes=[
                ("Audio Files", "*.mp3 *.flac *.wav *.m4a *.aac *.alac *.ogg *.opus *.wma *.aiff"),
                ("All Files", "*.*"),
            ],
        )
        return list(files) if files else []
    finally:
        root.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description="AirPlay Studio Pro")
    parser.add_argument("--web", action="store_true", help="Run in headless/browser mode without pywebview")
    parser.add_argument("--port", type=int, default=0, help="HTTP server port (0 = auto)")
    parser.add_argument("--no-auto-rx", action="store_true", help="Do not auto-start AirPlay Receiver on launch")
    args = parser.parse_args()

    setup_logging()
    presets_path = os.path.join(BASE_DIR, "data", "presets.json")
    ui_dir = os.path.join(BUNDLE_DIR, "src", "ui")

    dsp = DSPEngine(sample_rate=44100, presets_path=presets_path)
    receiver = AirPlayReceiverManager(dsp=dsp, name="AirPlay Studio PC")
    sender = AirPlaySenderPlayer(dsp=dsp)
    atexit.register(sender.mute_controller.restore_all_outputs)

    window_holder = {"win": None}

    def pick_files_or_folder(kind: str) -> List[str]:
        win = window_holder.get("win")
        if win is not None:
            try:
                import webview
                if kind == "folder":
                    res = win.create_file_dialog(webview.FileDialog.FOLDER)
                else:
                    res = win.create_file_dialog(
                        webview.FileDialog.OPEN,
                        allow_multiple=True,
                        file_types=("Audio Files (*.mp3;*.flac;*.wav;*.m4a;*.aac;*.alac;*.ogg;*.opus)", "All files (*.*)"),
                    )
                return list(res) if res else []
            except Exception:
                pass
        return _tk_pick(kind)

    server = StudioBackendServer(
        dsp=dsp,
        receiver=receiver,
        sender=sender,
        ui_dir=ui_dir,
        file_picker_cb=pick_files_or_folder,
    )
    port = server.start(host="0.0.0.0", port=args.port)
    url = f"http://127.0.0.1:{port}/"
    print(f"[AirPlayStudio] Backend ready at {url}")

    if not args.no_auto_rx:
        threading.Thread(target=receiver.start, daemon=True).start()

    if args.web:
        print("[AirPlayStudio] Running in --web mode. Press Ctrl+C to exit.")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            sender.stop()
            receiver.stop()
            server.stop()
        return

    import webview

    win = webview.create_window(
        "AirPlay Studio Pro — 2-Way AirPlay & Mastering EQ",
        url=url,
        width=1420,
        height=880,
        min_size=(1180, 740),
        background_color="#07090e",
    )
    window_holder["win"] = win

    try:
        webview.start(gui="edgechromium")
    finally:
        sender.stop()
        receiver.stop()
        server.stop()


if __name__ == "__main__":
    main()
