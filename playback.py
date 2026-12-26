"""Embedded media preview. Only Tk's thread touches widgets; VLC runs in a worker."""
import os
from pathlib import Path
from queue import Empty, Queue, SimpleQueue
import sys
import threading
import tkinter as tk
from tkinter import ttk
import urllib.parse

from PIL import Image, ImageTk


def vlc_runtime():
    root = (Path(sys._MEIPASS) / "vlc_runtime" if hasattr(sys, "_MEIPASS")
            else Path(__file__).resolve().parent / "assets/vlc")
    dll = root / "libvlc.dll"
    plugins = root / "plugins"
    if not dll.is_file() or not plugins.is_dir():
        raise FileNotFoundError("Missing bundled VLC runtime")
    # python-vlc otherwise searches the registry and the system PATH.
    os.environ["PYTHON_VLC_LIB_PATH"] = str(dll)
    os.environ["PYTHON_VLC_MODULE_PATH"] = str(plugins)
    os.environ["VLC_PLUGIN_PATH"] = str(plugins)
    import vlc
    return vlc


def ftp_source(host, port, login, path):
    if not host or any(ch in host for ch in "/@?#\\"):
        raise ValueError("Configure the PS5 address in Settings.")
    username = login.get("username")
    auth = ""
    if username:
        auth = (urllib.parse.quote(username, safe="") + ":" +
                urllib.parse.quote(login.get("password", ""), safe="") + "@")
    # The second slash tells VLC to use the absolute FTP path.
    return f"ftp://{auth}{host}:{port}//" + urllib.parse.quote(path.lstrip("/"))


def clock(ms):
    minutes, seconds = divmod(max(ms, 0) // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}:" if hours else "") + f"{minutes:02}:{seconds:02}"


class Player(tk.Toplevel):
    def __init__(self, app, item, *, video=False, tune=None, release=None, step=None, replay=None,
                 fallback=None):
        super().__init__(app)
        self.app = app
        self.step = step
        self.replay = replay
        self.video = video
        self.commands = Queue()
        self.events = SimpleQueue()
        self.cancel = threading.Event()
        self.dragging = False
        self.duration = 0
        self.finished = False
        self.on_closed = None
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.title("Leonida · Now playing")
        self.configure(bg="#14141e")
        self.geometry("800x565" if video else "530x250")
        self.minsize(490, 300 if video else 245)
        self.bind("<Escape>", self.escape)
        self.bind("<space>", self.toggle)
        self.bind("<Left>", lambda _: self.send("skip", -10000))
        self.bind("<Right>", lambda _: self.send("skip", 10000))
        bar = "#24202f"
        header = tk.Frame(self, bg=bar, padx=14, pady=10)
        header.pack(fill="x")
        self.status = tk.Label(header, text="Opening…", fg="#ffaaa1", bg=bar)
        self.status.pack(side="right", padx=(8, 0))
        tk.Label(header, text=item["title"], bg=bar, fg="#f5eff2", anchor="w",
                 font=("Segoe UI", 12, "bold")).pack(fill="x")
        bottom = tk.Frame(self, bg=bar, padx=12, pady=8)
        bottom.pack(side="bottom", fill="x")
        timeline = tk.Frame(bottom, bg=bar)
        timeline.pack(fill="x", pady=(0, 6))
        self.elapsed = tk.Label(timeline, text="00:00", bg=bar, fg="#e8dae3")
        self.elapsed.pack(side="left")
        self.length = tk.Label(timeline, text="--:--", bg=bar, fg="#e8dae3")
        self.length.pack(side="right")
        self.seek = ttk.Scale(timeline, from_=0, to=1000, state="disabled")
        self.seek.pack(fill="x", expand=True, padx=10)
        self.seek.bind("<Button-1>", self.begin_seek)
        self.seek.bind("<B1-Motion>", self.drag)
        self.seek.bind("<ButtonRelease-1>", self.end_seek)
        if step:
            ttk.Button(bottom, text="Previous", width=8, command=lambda: step(-1)).pack(side="left")
        if video and not tune:
            self.back = ttk.Button(bottom, text="−10s", width=5, state="disabled",
                                   command=lambda: self.send("skip", -10000))
            self.back.pack(side="left")
        self.pause = ttk.Button(bottom, text="Pause", width=7, style="Accent.TButton", command=self.toggle)
        self.pause.pack(side="left", padx=4)
        if video and not tune:
            self.forward = ttk.Button(bottom, text="+10s", width=5, state="disabled",
                                      command=lambda: self.send("skip", 10000))
            self.forward.pack(side="left")
            self.minsize(610, 300)
        if step:
            ttk.Button(bottom, text="Next", width=6, command=lambda: step(1)).pack(side="left")
        ttk.Button(bottom, text="Stop", width=5, command=self.close).pack(side="left", padx=4)
        if video:
            ttk.Button(bottom, text="Full screen", command=self.fullscreen).pack(side="left")
            self.bind("<F11>", self.fullscreen)
        self.volume = ttk.Scale(bottom, from_=0, to=100, length=105, value=app.preview_volume,
                                command=self.set_volume)
        self.volume.pack(side="right", padx=(5, 2))
        tk.Label(bottom, text="Volume", bg=bar, fg="#e8dae3").pack(side="right")
        self.surface = tk.Frame(self, bg="#08080e" if video else "#14141e")
        self.surface.pack(fill="both", expand=True)
        if not video:
            self.audio_card(item)
        self.update_idletasks()
        self.lift()
        self.focus_set()
        args = (self.surface.winfo_id(), item["source"], app.preview_volume, tune, release, fallback)
        threading.Thread(target=self.run, args=args, daemon=True).start()
        self.after(60, self.poll)

    def audio_card(self, item):
        frame = self.surface
        art = tk.Label(frame, text="♪", font=("Segoe UI", 34), bg="#38303f", fg="#ffaaa1")
        art.place(x=16, rely=.5, anchor="w", width=90, height=90)
        if item.get("cover"):
            try:
                with Image.open(item["cover"]) as image:
                    image.thumbnail((90, 90), Image.Resampling.LANCZOS)
                    self.cover = ImageTk.PhotoImage(image.copy(), master=self)
                    art.configure(image=self.cover, text="")
            except (ValueError, OSError):
                pass
        info = tk.Frame(frame, bg=frame["bg"])
        info.place(x=122, rely=.5, anchor="w", relwidth=1, width=-138)
        tk.Label(info, text=item.get("artist") or "Unknown artist", font=("Segoe UI", 14, "bold"),
                 anchor="w", bg=frame["bg"], fg="#f5eff2").pack(fill="x")
        tk.Label(info, text=item["station"], anchor="w", bg=frame["bg"], fg="#ffaaa1").pack(fill="x")

    def send(self, action, value=None):
        if not self.cancel.is_set():
            self.commands.put((action, value))
        return "break"

    def toggle(self, _event=None):
        if self.finished:
            if self.step:
                self.step(0)
            elif self.replay:
                self.replay()
        else:
            self.send("toggle")
        return "break"

    def set_volume(self, value):
        self.app.preview_volume = round(float(value))
        self.send("volume", self.app.preview_volume)

    def begin_seek(self, event):
        self.focus_set()
        self.dragging = not self.seek.instate(["disabled"])
        return self.drag(event)

    def drag(self, event):
        if self.dragging:
            self.seek.set(1000 * event.x / max(1, self.seek.winfo_width()))
            self.elapsed.configure(text=clock(int(self.duration * self.seek.get() / 1000)))
        return "break"

    def end_seek(self, event):
        if self.dragging:
            self.drag(event)
            self.send("seek", self.seek.get() / 1000)
            self.dragging = False
        return "break"

    def fullscreen(self, _event=None):
        self.attributes("-fullscreen", not self.attributes("-fullscreen"))

    def escape(self, _event=None):
        if self.attributes("-fullscreen"):
            self.attributes("-fullscreen", False)
        else:
            self.close()

    def close(self, callback=None):
        self.on_closed = callback
        self.cancel.set()
        self.withdraw()
        self.commands.put(("close", None))
        if self.finished:
            self.finish_close()

    def finish_close(self):
        self.app.player = None
        self.destroy()
        if self.on_closed:
            self.on_closed()

    def poll(self):
        while not self.events.empty():
            event = self.events.get()
            if event[0] == "done":
                self.finished = True
                if event[2]:
                    self.app.status.set("Could not release the preview tuner. Check Jellyfin sessions.")
                if self.cancel.is_set():
                    self.finish_close()
                else:
                    self.status.configure(text=event[1])
                    self.pause.configure(text="Replay")
                    self.seek.state(["disabled"])
                    if hasattr(self, "forward"):
                        self.back.state(["disabled"])
                        self.forward.state(["disabled"])
                return
            state, elapsed, duration, seekable = event
            self.status.configure(text=state)
            self.pause.configure(text="Play" if state == "Paused" else "Pause")
            self.duration = duration
            self.length.configure(text=clock(duration) if duration > 0 else "--:--")
            self.seek.state(["!disabled" if duration > 0 and seekable else "disabled"])
            if hasattr(self, "forward"):
                for button in (self.back, self.forward):
                    button.state(["!disabled" if seekable else "disabled"])
            if not self.dragging:
                self.elapsed.configure(text=clock(elapsed))
                self.seek.set(1000 * elapsed / duration if duration > 0 else 0)
        self.after(100, self.poll)

    def run(self, hwnd, source, volume, tune, release, fallback=None):
        engine = player = session = None
        message = "Ended"
        release_error = False
        try:
            vlc = vlc_runtime()
            engine = vlc.Instance("--quiet", "--ignore-config", "--no-video-title-show",
                                  "--no-metadata-network-access", "--no-media-library",
                                  "--no-plugins-cache", "--network-caching=1100")
            player = engine.media_player_new()
            if self.video:
                player.set_hwnd(hwnd)
                player.video_set_key_input(False)
                player.video_set_mouse_input(False)
            if tune and not self.cancel.is_set():
                self.events.put(("Tuning…", 0, 0, False))
                session = tune(source)
                source = session
            if self.cancel.is_set():
                return
            def start(url):
                media = engine.media_new_location(url)
                if not self.video:
                    media.add_option(":no-video")
                player.set_media(media)
                media.release()
                player.audio_set_volume(volume)
                return player.play() != -1

            if not start(source):
                if not fallback or not start(fallback):
                    raise RuntimeError()
                fallback = None
            started = False
            while not self.cancel.is_set():
                try:
                    action, value = self.commands.get(timeout=.18)
                except Empty:
                    action = None
                if action == "close":
                    break
                if action == "volume":
                    volume = value
                    player.audio_set_volume(volume)
                elif action == "toggle":
                    player.pause()
                elif action == "seek" and player.is_seekable():
                    player.set_position(value)
                elif action == "skip" and player.is_seekable():
                    player.set_time(max(0, player.get_time() + value))
                state = player.get_state()
                if fallback and not started and state in (vlc.State.Error, vlc.State.Ended):
                    player.stop()
                    if not start(fallback):
                        raise RuntimeError()
                    fallback = None
                    continue
                if state == vlc.State.Error:
                    raise RuntimeError()
                if state in (vlc.State.Ended, vlc.State.Stopped):
                    break
                if state == vlc.State.Playing and not started:
                    player.audio_set_volume(volume)
                    started = True
                self.events.put((str(state).split(".")[-1], player.get_time(), player.get_length(),
                                 player.is_seekable()))
        except (ImportError, FileNotFoundError, SystemExit):
            message = "Playback engine unavailable"
        except Exception:
            message = "Playback failed · check source"
        finally:
            try:
                if player:
                    player.stop()
                    player.release()
                if engine:
                    engine.release()
            finally:
                if session:
                    try:
                        release(session)
                    except Exception:
                        release_error = True
                self.events.put(("done", message, release_error))
