import base64
import hashlib
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import warnings
import tkinter as tk
from tkinter import filedialog
from datetime import datetime
from pathlib import Path

import customtkinter as ctk
import requests
from PIL import Image

from . import agent
from .listen import MODEL as WHISPER_MODEL, SILENCE, Listener
from .render import ReplyRenderer
from .speech import Speaker, split_ready

MODEL = "qwen2.5-coder:7b"
URL = "http://localhost:11434/api/chat"
GENERATE_URL = "http://localhost:11434/api/generate"  # loads / unloads models
TAGS_URL = "http://localhost:11434/api/tags"
SHOW_URL = "http://localhost:11434/api/show"
PS_URL = "http://localhost:11434/api/ps"  # models loaded in memory
# context window to ask Ollama for (its own default is small, so long chats lose
# their start); capped at what the model supports. Override with "num_ctx" in settings.json
NUM_CTX = 16384
CHAT_DIR = Path.home() / ".local/share/quen/chats"
SETTINGS_FILE = CHAT_DIR.parent / "settings.json"
IMAGE_DIR = CHAT_DIR / "images"  # attached images, named by content hash
VOICE_DIR = CHAT_DIR.parent / "voices"  # Piper voices for Speak; "voice" in settings.json picks one
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
IMAGE_MAX = 1600  # longest side kept when attaching; models scale down further anyway
ICON_DIR = Path(__file__).with_name("assets")  # Lucide icons (ISC), see assets/LICENSE

THEMES = {
    "dark": {
        "window": "#262626",
        "surface": "#171717",
        "panel_border": "#333333",  # 1px edge around the panels
        "text": "#b1b1b1",
        "bubble": "#2e2e2e",
        "bubble_text": "#b1b1b1",
        "ai_text": "#d4d4d4",
        "error": "#f87171",
        "code_bg": "#262626",
        "code_head": "#9a9a9a",
        "code_head_bg": "#333333",
        "muted": "#8f8f8f",
        "link": "#8ab4f8",
        "rule": "#3a3a3a",
        "button": "#525252",
        "button_hover": "#737373",
        "list_hover": "#333333",
        "scrollbar": "#404040",
        "scrollbar_hover": "#525252",
        "syn_keyword": "#c09bc8",
        "syn_string": "#a3b88a",
        "syn_comment": "#767676",
        "syn_number": "#d1a173",
        "syn_builtin": "#80b3ad",
        "syn_func": "#8eaed4",
        "allow": "#3d6b45",
        "allow_hover": "#4a7d53",
        "deny": "#7d3c3c",
        "deny_hover": "#914848",
    },
    "light": {
        "window": "#bdb5a3",
        "surface": "#ded6c3",
        "panel_border": "#a69d89",
        "text": "#332d24",
        "bubble": "#c9c0aa",
        "bubble_text": "#252118",
        "ai_text": "#252118",
        "error": "#a33a2a",
        "code_bg": "#d1c8b2",
        "code_head": "#5c5344",
        "code_head_bg": "#c3b9a1",
        "muted": "#6b6252",
        "link": "#2f5d8a",
        "rule": "#b3a990",
        "button": "#8c806b",
        "button_hover": "#756a58",
        "list_hover": "#cbc2ae",
        "scrollbar": "#a89e8a",
        "scrollbar_hover": "#8c806b",
        "syn_keyword": "#7a3d6c",
        "syn_string": "#4d6a2c",
        "syn_comment": "#7d725e",
        "syn_number": "#8a5220",
        "syn_builtin": "#2c6863",
        "syn_func": "#2f5d8a",
        "allow": "#9fbf8f",
        "allow_hover": "#8fb07f",
        "deny": "#d19a8c",
        "deny_hover": "#c38a7c",
    },
}

FONT_SIZE = 13  # chat and input text; Ctrl +/- change it, Ctrl+0 resets
FONT_MIN, FONT_MAX = 9, 24


def strip_think(text):
    """Reply text without <think> blocks (older setups put reasoning in the content)."""
    return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.S)


def store_image(data):
    """Save image bytes as a PNG in IMAGE_DIR; returns its file name, or None if the
    bytes aren't an image. Same image twice -> same file."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        return None
    img.thumbnail((IMAGE_MAX, IMAGE_MAX))
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    png = buf.getvalue()
    name = hashlib.sha1(png).hexdigest()[:16] + ".png"
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    if not (IMAGE_DIR / name).exists():
        (IMAGE_DIR / name).write_bytes(png)
    return name


def thumbnail(names, height):
    """Tk image of the stored images side by side, at most `height` px tall."""
    imgs = []
    for name in names:
        try:
            im = Image.open(IMAGE_DIR / name).convert("RGBA")
        except OSError:
            continue  # file gone: just leave it out
        im.thumbnail((height * 3, height))
        imgs.append(im)
    if not imgs:
        return None
    gap = 6
    strip = Image.new("RGBA", (sum(i.width for i in imgs) + gap * (len(imgs) - 1),
                               max(i.height for i in imgs)), (0, 0, 0, 0))
    x = 0
    for im in imgs:
        strip.paste(im, (x, 0))
        x += im.width + gap
    buf = io.BytesIO()
    strip.save(buf, "PNG")
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))


def open_images(names):
    """Open stored images in the desktop's image viewer."""
    for n in names:
        if (IMAGE_DIR / n).is_file():
            subprocess.Popen(["xdg-open", str(IMAGE_DIR / n)])


def clipboard_image():
    """Image on the clipboard as bytes, or None. Reads it with wl-paste (Tk can't
    get images from the Wayland clipboard). A copied image file counts too."""
    if not os.environ.get("WAYLAND_DISPLAY") or not shutil.which("wl-paste"):
        return None
    try:
        run = lambda *a: subprocess.run(["wl-paste", *a], capture_output=True, timeout=5).stdout
        types = run("--list-types").decode().split()
        kind = next((t for t in types if t.startswith("image/")), None)
        if kind:
            return run("--type", kind)
        if "text/uri-list" in types:  # e.g. a file copied in the file manager
            for uri in run("--type", "text/uri-list").decode().split():
                path = Path(requests.utils.unquote(uri.removeprefix("file://")))
                if path.suffix.lower() in IMAGE_TYPES and path.is_file():
                    return path.read_bytes()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        pass
    return None


def desktop_file_dialog(save, title, start, label, patterns):
    """The desktop's own file dialog (kdialog or zenity): open several files, or save
    one (`start` is then the suggested path). Returns the chosen paths, [] if cancelled."""
    pattern = " ".join(patterns)
    if shutil.which("kdialog"):
        cmd = ["kdialog", "--title", title,
               "--getsavefilename" if save else "--getopenfilename", str(start), f"{label} ({pattern})"]
        if not save:
            cmd += ["--multiple", "--separate-output"]
    else:
        cmd = ["zenity", "--file-selection", f"--title={title}", f"--file-filter={label} | {pattern}"]
        cmd += ["--save", f"--filename={start}"] if save else ["--multiple", "--separator=\n"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return [p for p in r.stdout.splitlines() if p]


def desktop_folder_dialog(title, start):
    """The desktop's own folder picker (kdialog or zenity): [path], or [] if cancelled."""
    if shutil.which("kdialog"):
        cmd = ["kdialog", "--title", title, "--getexistingdirectory", str(start)]
    else:
        cmd = ["zenity", "--file-selection", "--directory", f"--title={title}",
               f"--filename={start}/"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return [p for p in r.stdout.splitlines() if p][:1]


def load_icon(name, color, size=18):
    """Load a Lucide icon from icons/ as a Tk image, tinted to the given color.

    The PNGs are white masks; only their alpha is used. Built as PNG data for
    tk.PhotoImage so it doesn't need PIL.ImageTk (a separate distro package on Fedora).
    """
    mask = Image.open(ICON_DIR / f"{name}.png").convert("RGBA").getchannel("A")
    mask = mask.resize((size, size), Image.LANCZOS)
    img = Image.new("RGBA", (size, size), color)
    img.putalpha(mask)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return tk.PhotoImage(data=base64.b64encode(buf.getvalue()))


def set_image(widget, image):
    """Give a CTk widget a plain Tk image without CTk's warning about it: the icons
    are scaled for the display by load_icon() instead."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        widget.configure(image=image)


class Tooltip:
    """A small label under a widget once the pointer has rested on it for a moment.
    `text` can be a function, for buttons that change meaning (on/off toggles);
    `theme` gives the current colors."""

    DELAY = 500  # ms

    def __init__(self, widget, text, theme):
        self.widget, self.text, self.theme = widget, text, theme
        self.tip = self.job = None
        self.waited = 0
        self.clicked = False  # no tooltip again until the pointer has left
        # CTk widgets are a frame with a canvas and labels inside: watch them all
        for w in (widget, *widget.winfo_children()):
            tk.Misc.bind(w, "<Enter>", self.enter, add="+")
            tk.Misc.bind(w, "<ButtonPress>", self.click, add="+")

    def pointer_inside(self):
        w = self.widget
        if not w.winfo_exists() or not w.winfo_ismapped():
            return False
        x, y = w.winfo_pointerxy()
        return (w.winfo_rootx() <= x < w.winfo_rootx() + w.winfo_width()
                and w.winfo_rooty() <= y < w.winfo_rooty() + w.winfo_height())

    def enter(self, event=None):
        if self.job is None:
            self.waited = 0
            self.clicked = False
            self.job = self.widget.after(100, self.watch)

    def click(self, event=None):
        self.clicked = True
        self.hide()

    def watch(self):
        """Polls instead of relying on <Leave>: moving between the CTk widget's own
        parts sends Leave events while the pointer is still on the button."""
        self.job = None
        if not self.pointer_inside():
            self.hide()
            return
        self.waited += 100
        if self.tip is None and not self.clicked and self.waited >= self.DELAY:
            self.show()
        self.job = self.widget.after(100, self.watch)

    def show(self):
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        t, w = self.theme(), self.widget
        self.tip = tk.Toplevel(w)
        self.tip.overrideredirect(True)
        tk.Label(self.tip, text=text, bg=t["surface"], fg=t["text"], padx=6, pady=2,
                 highlightthickness=1, highlightbackground=t["rule"],
                 font=("TkDefaultFont", 10)).pack()
        self.tip.update_idletasks()
        x = w.winfo_rootx() + (w.winfo_width() - self.tip.winfo_width()) // 2
        x = max(0, min(x, w.winfo_screenwidth() - self.tip.winfo_width()))
        self.tip.geometry(f"+{x}+{w.winfo_rooty() + w.winfo_height() + 4}")

    def hide(self):
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


class MyApp(ctk.CTk):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.geometry("800x500")
        self.title("LULIM")
        self.settings = self.load_settings()
        self.font_size = self.settings.get("font_size", FONT_SIZE)
        self.theme_name = self.settings.get("theme", "dark")
        if self.theme_name not in THEMES:
            self.theme_name = "dark"

        self.icon = tk.PhotoImage(file=ICON_DIR / "icon.png")
        self.iconphoto(True, self.icon)

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self.response = ctk.CTkTextbox(
            self,
            wrap="word",
            state="disabled",
            font=("TkDefaultFont", self.font_size),
        )
        self.response.grid(row=0, column=1, sticky="nsew", padx=10, pady=(10, 0))
        tb = self.response._textbox
        tb.configure(padx=8, pady=6)
        # user bubbles sit on their own right-justified line
        tb.tag_config("user_line", justify="right", spacing1=14, spacing3=12, rmargin=2)
        self.renderer = ReplyRenderer(self.response, self.font_size)
        tb.bind("<Configure>", lambda e: self.rewrap_bubbles(), add="+")
        self.bubbles = []
        self.tool_thumbs = []  # pictures the model looked at, under their tool step

        self.entry = ctk.CTkTextbox(
            self,
            height=70,
            wrap="word",
            font=("TkDefaultFont", self.font_size),
        )
        self.entry.grid(row=3, column=1, sticky="ew", padx=10, pady=(0, 10))
        self.entry.bind("<Return>", self.on_enter)
        self.entry.bind("<Control-v>", self.on_paste)
        # Tk's own Ctrl+A jumps to the start of the line; select everything instead
        self.entry.bind("<Control-a>", lambda e: (
            self.entry._textbox.tag_add("sel", "1.0", "end-1c"), "break")[1])
        self.entry.bind("<Shift-Return>", self.on_shift_enter)
        self.bind("<Escape>", lambda e: self.on_escape())

        # images waiting to be sent, above the entry; hidden while there are none
        self.pending = []
        self.attach_bar = ctk.CTkFrame(self, fg_color="transparent")
        self.attach_bar.grid(row=2, column=1, sticky="ew", padx=10, pady=(0, 10))
        self.attach_bar.grid_remove()

        # only shown while a reply is streaming or being read aloud, over the right
        # edge of the entry
        self.stop_btn = ctk.CTkButton(self.entry, text="Stop", width=60, command=self.stop)

        # button bar between chat and entry, in groups split by thin dividers:
        #   sidebar, new chat, work folder | attach, mic, speaker   (status)   context, model, system prompt | settings, theme
        self.toolbar = ctk.CTkFrame(self, corner_radius=self.response.cget("corner_radius"))
        self.toolbar.grid(row=1, column=1, sticky="ew", padx=10, pady=10)
        self.toolbar.grid_columnconfigure(7, weight=1)
        self.dividers = []
        for col in (3, 11):
            d = tk.Frame(self.toolbar, width=1, height=18, bd=0)  # CTk won't draw 1px wide
            d.grid(row=0, column=col, padx=6)
            self.dividers.append(d)

        self.sidebar_btn = ctk.CTkButton(
            self.toolbar, text="", width=32, command=self.toggle_sidebar
        )
        self.sidebar_btn.grid(row=0, column=0, padx=(6, 2), pady=6)
        self.new_btn = ctk.CTkButton(self.toolbar, text="", width=32, command=self.new_chat)
        self.new_btn.grid(row=0, column=1, padx=(0, 2), pady=6)
        # open the work folder in the file manager: only shown while one is set
        self.folder_btn = ctk.CTkButton(self.toolbar, text="", width=32,
                                        command=lambda: self.open_folder(self.settings["work_dir"]))
        self.folder_btn.grid(row=0, column=2, padx=(0, 2), pady=6)

        # shown in the bar's empty middle while Ollama can't be reached
        self.status = ctk.CTkLabel(self.toolbar, text="", anchor="e")
        self.status.grid(row=0, column=7, sticky="e", padx=8)
        self.note = self.note_job = None  # brief message shown there, e.g. text size
        self.load_start = None  # when the model started loading for this reply

        # how full the context window is, from the latest reply's stats; hidden until there is one
        self.ctx_bar = tk.Canvas(self.toolbar, highlightthickness=0, bd=0)
        self.ctx_bar.grid(row=0, column=8, padx=(0, 10), pady=6)
        self.ctx_use = None  # (tokens used, context size)

        # attach images: only shown when the current model can see them
        self.attach_btn = ctk.CTkButton(self.toolbar, text="", width=32, command=self.attach_dialog)
        self.attach_btn.grid(row=0, column=4, padx=(0, 2), pady=6)
        self.model_infos = {}  # model -> {"ctx": trained context length, "vision": bool}

        # dictate into the entry: only shown when faster-whisper and a recorder are installed
        self.listener = Listener()
        self.dictation = None  # "listening", then "transcribing"
        self.conversing = False  # listen again once the reply to what you said is done
        self.mic_btn = ctk.CTkButton(self.toolbar, text="", width=32, command=self.toggle_dictation)
        self.mic_btn.grid(row=0, column=5, padx=(0, 2), pady=6)
        if not self.listener.available():
            self.mic_btn.grid_remove()
        self.bind("<Control-m>", lambda e: (self.toggle_dictation(), "break")[1])

        models = self.get_models()
        self.online = True
        self.set_online(models is not None)
        models = models or [MODEL]
        self.model = self.pick_model(models)
        self.model_menu = ctk.CTkOptionMenu(
            self.toolbar,
            values=models,
            width=200,
            command=self.set_model,
        )
        self.model_menu.set(self.model)
        self.model_menu.grid(row=0, column=9, padx=(0, 4), pady=6)

        # read replies aloud as they come in: only shown when Piper and a voice are installed
        self.speaker = Speaker(VOICE_DIR)
        self.spoken = None  # history index of the reply being read aloud
        self.speak_buf = None  # streamed reply text not yet spoken, while it's followed
        self.speech_watched = False
        self.speak_btn = ctk.CTkButton(
            self.toolbar, text="", width=32, command=self.toggle_auto_speak
        )
        self.speak_btn.grid(row=0, column=6, padx=(0, 2), pady=6)
        if not self.speaker.available():
            self.speak_btn.grid_remove()

        self.prompt_btn = ctk.CTkButton(
            self.toolbar, text="", width=32, command=self.edit_system_prompt
        )
        self.prompt_btn.grid(row=0, column=10, pady=6)
        self.prompt_win = None

        self.settings_btn = ctk.CTkButton(
            self.toolbar, text="", width=32, command=self.open_settings
        )
        self.settings_btn.grid(row=0, column=12, padx=(0, 2), pady=6)
        self.settings_win = None

        self.theme_btn = ctk.CTkButton(
            self.toolbar,
            text="",
            width=32,
            command=self.toggle_theme,
        )
        self.theme_btn.grid(row=0, column=13, padx=(0, 6), pady=6)

        # sidebar: just the saved chats
        self.sidebar = ctk.CTkFrame(self, width=250, corner_radius=0, fg_color="transparent")
        self.sidebar.grid(row=0, column=0, rowspan=4, sticky="ns")
        self.sidebar.grid_propagate(False)
        self.sidebar.grid_rowconfigure(0, weight=1)
        self.sidebar.grid_columnconfigure(0, weight=1)

        self.container = ctk.CTkFrame(
            self.sidebar,
            corner_radius=self.response.cget("corner_radius"),
        )
        self.container.grid(row=0, column=0, sticky="nsew", padx=(10, 0), pady=10)
        self.container.grid_columnconfigure(0, weight=1)
        self.container.grid_rowconfigure(1, weight=1)

        # filters the list as you type: every word has to appear in the name or the chat
        self.search = ctk.CTkEntry(self.container, placeholder_text="Search chats", border_width=0)
        self.search.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 0))
        self.search_job = None
        self.search.bind("<KeyRelease>", self.on_search_key)
        self.search.bind("<Escape>", lambda e: self.clear_search())

        self.chat_list = ctk.CTkScrollableFrame(self.container, fg_color="transparent")
        self.chat_list.grid(row=1, column=0, sticky="nsew", padx=5, pady=(4, 10))
        self.chat_list.grid_columnconfigure(0, weight=1)
        self.chat_buttons = []
        self.chat_list._parent_canvas.bind(
            "<Configure>", lambda e: self.after_idle(self.list_resized), add="+"
        )
        self.bind("<Control-b>", lambda e: self.toggle_sidebar())
        self.bind("<Control-f>", lambda e: self.focus_search())
        self.bind("<Control-n>", lambda e: self.new_chat())
        self.bind("<Control-comma>", lambda e: self.open_settings())
        for key, step in (("plus", 1), ("equal", 1), ("KP_Add", 1), ("minus", -1),
                          ("KP_Subtract", -1), ("Key-0", 0)):
            self.bind(f"<Control-{key}>", lambda e, s=step: self.zoom(s))

        self.history = []
        self.q = queue.Queue()
        self.generating = False
        self.stop_event = threading.Event()
        self.resp = None
        self.chat_id = None
        self.armed = self.armed_btn = None  # chat whose trash can was clicked once
        self.closing = False

        self.answers = queue.Queue()  # Allow / Deny for the tool call waiting on you
        self.asking = False
        self.update_title()

        CHAT_DIR.mkdir(parents=True, exist_ok=True)
        self.cleanup_images()  # e.g. attached but never sent before the app closed
        self.apply_theme()
        self.update_attach_btn()
        if self.settings.get("sidebar_hidden"):
            self.sidebar.grid_remove()
        self.after(300, self.preload)
        self.protocol("WM_DELETE_WINDOW", self.close)

        theme = lambda: self.t
        for widget, text in (
            (self.sidebar_btn, lambda: "Show chats (Ctrl+B)" if self.sidebar.winfo_manager() == ""
                               else "Hide chats (Ctrl+B)"),
            (self.new_btn, "New chat (Ctrl+N)"),
            (self.folder_btn, lambda: f"Open work folder: {self.settings.get('work_dir', '')}"),
            (self.attach_btn, "Attach images (or paste one with Ctrl+V)"),
            (self.mic_btn, lambda: "Stop listening (Esc cancels)" if self.dictation == "listening"
                           else "Talk (Ctrl+M)"),
            (self.speak_btn, lambda: "Read replies aloud: " + ("on" if self.settings.get("auto_speak")
                                                                else "off")),
            (self.model_menu, "Model to chat with"),
            (self.ctx_bar, self.ctx_tip),
            (self.prompt_btn, "System prompt"),
            (self.settings_btn, "Settings (Ctrl+,)"),
            (self.theme_btn, lambda: "Light theme" if self.theme_name == "dark" else "Dark theme"),
            (self.stop_btn, "Stop (Esc)"),
        ):
            Tooltip(widget, text, theme)

    def get_models(self):
        """Installed model names, or None if Ollama can't be reached."""
        try:
            r = requests.get(TAGS_URL, timeout=3)
            return [m["name"] for m in r.json()["models"]]
        except Exception:
            return None

    def pick_model(self, models):
        last = self.settings.get("model", MODEL)
        return last if last in models else (MODEL if MODEL in models else models[0])

    def set_online(self, online):
        """Show or clear the "not reachable" notice; while offline, check again every 5s."""
        was = self.online
        self.online = online
        self.update_status()
        if was and not online:
            self.after(5000, self.check_ollama)

    def update_status(self):
        """The toolbar notice: a brief note wins over "Ollama not reachable"."""
        t = THEMES[self.theme_name]
        if self.note:
            self.status.configure(text=self.note, text_color=t["muted"])
        else:
            self.status.configure(text="" if self.online else "Ollama not reachable",
                                  text_color=t["error"])

    def show_note(self, text, ms=2000):
        if self.note_job:
            self.after_cancel(self.note_job)
        self.note = text
        self.update_status()

        def clear():
            self.note = self.note_job = None
            self.update_status()

        self.note_job = self.after(ms, clear)

    def tick_loading(self):
        """Count up in the toolbar while the model loads (Ollama gives no progress)."""
        if self.load_start is None:
            return
        secs = int(time.monotonic() - self.load_start)
        self.show_note(f"Loading {self.model}… {secs}s", 1500)
        self.after(1000, self.tick_loading)

    def end_loading(self):
        if self.load_start is not None:
            self.load_start = None
            self.show_note("", 1)

    def preload(self):
        """Load the model while you type, so the first reply doesn't wait for it.
        Same options as a chat, or Ollama would load it again for the first message."""
        if not self.online or self.model_loaded():
            return
        body = {"model": self.model, "options": self.model_options(self.num_ctx())}
        self.load_start = time.monotonic()
        self.tick_loading()

        def load():
            try:
                requests.post(GENERATE_URL, json=body, timeout=600)
            except requests.RequestException:
                pass
            return []

        self.in_background(load, lambda result: self.end_loading())

    def model_loaded(self):
        """Is the current model in memory with the context size a chat asks for?
        Loaded with another size (e.g. by `ollama run`), the next request loads it
        again. True if Ollama can't say."""
        try:
            r = requests.get(PS_URL, timeout=2)
            ctx = self.num_ctx()
            return any(m.get("name") == self.model and m.get("context_length", ctx) == ctx
                       for m in r.json().get("models", []))
        except Exception:
            return True

    def check_ollama(self):
        if self.online:
            return
        models = self.get_models()
        if models is None:
            self.after(5000, self.check_ollama)
            return
        # it's up: reload the model list, which was only a placeholder
        models = models or [MODEL]
        self.model = self.pick_model(models)
        self.model_menu.configure(values=models)
        self.model_menu.set(self.model)
        self.update_title()
        self.set_online(True)
        self.update_attach_btn()
        self.preload()

    def model_info(self, model):
        """What Ollama reports about a model: {"ctx": trained context length or None,
        "vision": can it read images}. Cached; None while Ollama can't be reached."""
        if model not in self.model_infos:
            try:
                r = requests.post(SHOW_URL, json={"model": model}, timeout=5)
                data = r.json()
            except Exception:
                return None  # don't remember "unknown": ask again next time
            info = data.get("model_info", {})
            self.model_infos[model] = {
                "ctx": next((v for k, v in info.items() if k.endswith(".context_length")), None),
                "vision": "vision" in data.get("capabilities", []),
                "tools": "tools" in data.get("capabilities", []),
            }
        return self.model_infos[model]

    def has_vision(self):
        info = self.model_info(self.model)
        return bool(info and info["vision"])

    def work_dir(self):
        """The folder the model works in through its tools, or None while tools are
        off: no folder chosen in settings, or a model that can't use tools."""
        folder = self.settings.get("work_dir")
        info = self.model_info(self.model)
        if folder and Path(folder).is_dir() and info and info["tools"]:
            return Path(folder)
        return None

    def update_title(self):
        """Window title (with the work folder while tools are on) and the folder button."""
        folder = self.work_dir()
        self.title(f"LULIM - {self.model}" + (f" - {folder.name}/" if folder else ""))
        chosen = self.settings.get("work_dir")
        if chosen and Path(chosen).is_dir():
            self.folder_btn.grid()
        else:
            self.folder_btn.grid_remove()

    def update_attach_btn(self):
        if self.has_vision():
            self.attach_btn.grid()
        else:
            self.attach_btn.grid_remove()
        # the attach / mic / speaker group can be empty: then so is its divider
        if any(b.winfo_manager() for b in (self.attach_btn, self.mic_btn, self.speak_btn)):
            self.dividers[0].grid()
        else:
            self.dividers[0].grid_remove()

    def num_ctx(self):
        """Context window for the current model: the setting, capped at the model's max."""
        want = self.settings.get("num_ctx", NUM_CTX)
        info = self.model_info(self.model)
        limit = info and info["ctx"]
        return min(want, limit) if limit else want

    def load_settings(self):
        try:
            data = json.loads(SETTINGS_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_setting(self, key, value):
        self.settings[key] = value
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(self.settings))
        except OSError:
            pass

    def set_model(self, choice):
        self.model = choice
        self.save_setting("model", choice)
        self.update_title()
        self.update_attach_btn()

    def toggle_sidebar(self):
        hidden = self.sidebar.winfo_manager() == ""
        if hidden:
            self.sidebar.grid()
        else:
            self.sidebar.grid_remove()
        self.save_setting("sidebar_hidden", not hidden)

    def zoom(self, step):
        """Text size of the chat and input box: +1/-1, or 0 to reset."""
        size = FONT_SIZE if step == 0 else min(FONT_MAX, max(FONT_MIN, self.font_size + step))
        if size == FONT_SIZE:
            self.show_note(f"Text size {size} (normal)")
        else:
            limit = " (largest)" if size == FONT_MAX else " (smallest)" if size == FONT_MIN else ""
            self.show_note(f"Text size {size}{limit}  ·  Ctrl+0 resets to {FONT_SIZE}")
        if size == self.font_size:
            return
        self.font_size = size
        self.save_setting("font_size", size)
        font = ("TkDefaultFont", size)
        self.response.configure(font=font)
        self.entry.configure(font=font)
        for b in self.bubbles:
            b.configure(font=font)
        self.renderer.set_size(size)
        self.rewrap_bubbles()

    def toggle_theme(self):
        self.theme_name = "light" if self.theme_name == "dark" else "dark"
        self.save_setting("theme", self.theme_name)
        self.apply_theme()

    def apply_theme(self):
        t = THEMES[self.theme_name]
        self.t = t
        ctk.set_appearance_mode(self.theme_name)
        self.configure(fg_color=t["window"])
        for box in (self.response, self.entry):
            box.configure(
                fg_color=t["surface"],
                border_width=1,
                border_color=t["panel_border"],
                text_color=t["text"],
                scrollbar_button_color=t["scrollbar"],
                scrollbar_button_hover_color=t["scrollbar_hover"],
            )
        self.renderer.apply_theme(t)
        for b in self.bubbles:
            b.configure(fg_color=t["bubble"], text_color=t["bubble_text"], bg_color=t["surface"])
        for label in self.tool_thumbs:
            label.configure(bg=t["surface"])
        self.container.configure(fg_color=t["surface"], border_width=1,
                                 border_color=t["panel_border"])
        self.update_status()
        self.search.configure(
            fg_color=t["list_hover"],
            text_color=t["text"],
            placeholder_text_color=t["muted"],
        )
        self.chat_list.configure(
            fg_color=t["surface"],
            scrollbar_button_color=t["scrollbar"],
            scrollbar_button_hover_color=t["scrollbar_hover"],
        )
        self.toolbar.configure(fg_color=t["surface"], border_width=1,
                               border_color=t["panel_border"])
        self.update_ctx_bar()
        for d in self.dividers:
            d.configure(bg=t["rule"])
        # flat icon buttons on the bar: just the icon, highlighted on hover
        for btn in (self.sidebar_btn, self.new_btn, self.folder_btn, self.attach_btn, self.mic_btn,
                    self.speak_btn, self.prompt_btn, self.settings_btn, self.theme_btn):
            btn.configure(fg_color="transparent", hover_color=t["list_hover"])
        self.stop_btn.configure(
            fg_color=t["button"], hover_color=t["button_hover"], text_color=t["text"]
        )
        self.stop_btn.configure(bg_color=t["surface"])  # rounded corners sit on the entry
        # quiet, one-tone pill like the flat icon buttons around it
        self.model_menu.configure(
            fg_color=t["list_hover"],
            button_color=t["list_hover"],
            button_hover_color=t["scrollbar"],
            text_color=t["text"],
            dropdown_fg_color=t["surface"],
            dropdown_hover_color=t["list_hover"],
            dropdown_text_color=t["text"],
        )
        # the theme button shows the theme you'd switch to: sun while dark, moon while light
        theme = "sun" if self.theme_name == "dark" else "moon"
        size = round(18 * self.theme_btn._get_widget_scaling())
        self._icons = {}  # keep references so Tk doesn't drop the images
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # plain Tk images: we scale them ourselves
            for btn, name in ((self.sidebar_btn, "panel-left"), (self.new_btn, "square-pen"),
                              (self.folder_btn, "folder"),
                              (self.attach_btn, "paperclip"), (self.prompt_btn, "scroll-text"),
                              (self.settings_btn, "settings"), (self.theme_btn, theme)):
                self._icons[name] = load_icon(name, t["text"], size)
                btn.configure(image=self._icons[name])
            for name in ("volume-2", "volume-x", "mic"):
                self._icons[name] = load_icon(name, t["text"], size)
            self._icons["mic-on"] = load_icon("mic", t["error"], size)  # recording
        self.update_speak_btn()
        self.update_mic_btn()
        self.refresh_attachments()
        list_size = round(16 * self.theme_btn._get_widget_scaling())
        self._icons["trash-2"] = load_icon("trash-2", t["muted"], list_size)
        self._icons["trash-armed"] = load_icon("trash-2", t["error"], list_size)
        self.refresh_list()

    CTX_FULL = 0.85  # the context bar turns red from here

    def update_ctx_bar(self):
        """Draw the context bar from the latest reply that has stats, or hide it."""
        stats = next((m["stats"] for m in reversed(self.history)
                      if m.get("stats", {}).get("ctx_max")), None)
        self.ctx_use = stats and (stats["ctx"], stats["ctx_max"])
        if not self.ctx_use:
            self.ctx_bar.grid_remove()
            return
        t, scale = self.t, self.theme_btn._get_widget_scaling()
        w, h = round(56 * scale), round(6 * scale)
        bar = self.ctx_bar
        bar.configure(width=w, height=h, bg=t["surface"])
        bar.delete("all")
        used, size = self.ctx_use
        frac = min(1.0, used / size)
        r = h / 2  # round caps: lines as thick as the bar
        bar.create_line(r, r, w - r, r, width=h, capstyle="round", fill=t["list_hover"])
        if frac > 0:
            bar.create_line(r, r, r + (w - h) * frac, r, width=h, capstyle="round",
                            fill=t["error"] if frac >= self.CTX_FULL else t["muted"])
        bar.grid()

    def ctx_tip(self):
        if not self.ctx_use:
            return ""
        used, size = self.ctx_use
        return (f"Context: {used:,} of {size:,} tokens used, {max(0, size - used):,} left "
                f"({round(100 * used / size)}%)")

    def update_speak_btn(self):
        """Speaker icon while replies are read aloud as they come in, muted one otherwise."""
        name = "volume-2" if self.settings.get("auto_speak") else "volume-x"
        set_image(self.speak_btn, self._icons[name])

    def toggle_auto_speak(self):
        on = not self.settings.get("auto_speak", False)
        self.save_setting("auto_speak", on)
        self.update_speak_btn()
        if not on:
            self.stop_speaking()
        self.show_note("Reading replies aloud" if on else "Not reading replies aloud")

    def update_mic_btn(self):
        """Mic icon, red while listening."""
        name = "mic-on" if self.dictation == "listening" else "mic"
        set_image(self.mic_btn, self._icons[name])

    def toggle_dictation(self):
        """Mic button / Ctrl+M: listen until you stop talking, then send what you said
        (or just type it into the entry, with "dictation_send": false in settings.json).
        Clicking again while listening ends it early."""
        if self.dictation == "listening":
            self.listener.finish()
            return
        if self.dictation or not self.listener.available():
            return
        self.stop_speaking()  # don't talk over yourself
        self.listener.listen(self.settings.get("whisper_model", WHISPER_MODEL),
                             self.settings.get("dictation_silence", SILENCE))
        self.dictation = "listening"
        self.update_mic_btn()
        self.show_note("Listening (Esc to end the conversation)" if self.conversing
                       else "Listening (Esc to cancel)", 600000)
        self.after(100, self.poll_dictation)

    def poll_dictation(self):
        try:
            while True:
                kind, data = self.listener.events.get_nowait()
                if kind == "transcribing":
                    self.dictation = "transcribing"
                    self.update_mic_btn()
                    self.show_note("Transcribing…", 600000)
                    continue
                self.dictation = None
                self.update_mic_btn()
                conversing, self.conversing = self.conversing, self.conversing and bool(data)
                if kind == "error":
                    self.show_note(f"Can't dictate: {data}", 5000)
                elif kind == "cancelled":
                    self.show_note("Conversation ended" if conversing else "Dictation cancelled")
                elif not data:
                    self.show_note("Conversation ended" if conversing else "Didn't catch that", 3000)
                else:
                    self.show_note("", 1)
                    self.dictated(data)
                return
        except queue.Empty:
            self.after(100, self.poll_dictation)

    def dictated(self, text):
        """Put dictated text into the entry, after anything typed there, and send it."""
        before = self.entry.get("insert -1c", "insert")
        if before and not before.isspace():
            text = " " + text
        self.entry.insert("insert", text)
        self.entry.focus_set()
        if self.settings.get("dictation_send", True):
            self.send()  # does nothing while a reply is still coming: then it waits there
            self.conversing = self.generating and self.settings.get("conversation", True)

    def listen_again(self):
        """Conversation mode: once the reply to something you said has been written and
        read out, listen for your answer. Saying nothing ends the conversation."""
        if (self.conversing and not self.generating and not self.speaker.speaking
                and not self.dictation and not self.closing):
            self.toggle_dictation()

    def on_escape(self):
        """Esc cancels dictation; otherwise it's the Stop button."""
        if self.dictation:
            self.listener.cancel()
        else:
            self.stop()

    def close(self):
        if self.generating:
            # stop the reply first; poll() calls close() again once it's saved
            self.closing = True
            self.stop()
            return
        self.stop_speaking()
        self.listener.cancel()
        try:
            requests.post(
                GENERATE_URL,
                json={"model": self.model, "keep_alive": 0},
                timeout=5,
            )
        except requests.RequestException:
            pass
        self.destroy()

    def on_enter(self, event):
        self.send()
        return "break"

    def on_shift_enter(self, event):
        self.entry.insert("insert", "\n")
        return "break"

    def send(self):
        text = self.entry.get("1.0", "end").strip()
        if self.generating or not (text or self.pending):
            return
        self.conversing = False  # dictated() turns it back on for spoken messages
        if self.pending and not self.has_vision():
            self.show_note(f"{self.model} can't read images: remove them or switch models", 4000)
            return
        self.entry.delete("1.0", "end")
        msg = {"role": "user", "content": text}
        if self.pending:
            msg["images"], self.pending = self.pending, []
            self.refresh_attachments()
        self.history.append(msg)
        self.renderer.drop_actions("Regenerate", "Retry")  # only for the latest reply
        self.add_user_bubble(text, len(self.history) - 1, msg.get("images"))
        self.start_reply()

    def start_reply(self):
        """Ask the model to answer the history as it stands."""
        self.generating = True
        self.allow_all = False  # "Allow all" lasts until this reply ends
        self.stop_event.clear()
        self.show_stop_btn()
        self.renderer.start()
        self.stats = None
        if self.settings.get("auto_speak") and self.speaker.available():
            self.speaker.start(*self.voice_settings())
            self.spoken = len(self.history)  # where the reply will go
            self.speak_buf = ""
            if not self.speech_watched:
                self.watch_speech()
        threading.Thread(target=self.worker, daemon=True).start()
        self.after(50, self.poll)

    def regenerate(self):
        """Drop the latest reply (if any; after an error there is none) and ask again."""
        if self.generating or not self.history:
            return
        while self.history and self.history[-1]["role"] != "user":
            self.history.pop()
        self.render_history()
        self.start_reply()

    def reply_actions(self, i):
        """Links under the reply at history[i]: Copy, Speak if Piper and a voice are
        installed, and Regenerate on the latest one."""
        actions = [("Copy", lambda: self.copy_reply(i), "Copied")]
        if self.speaker.available():
            actions.append(("Speak", lambda: self.speak_reply(i), None))
        if i == len(self.history) - 1:
            actions.append(("Regenerate", self.regenerate, None))
        return actions

    def copy_reply(self, i):
        self.clipboard_clear()
        self.clipboard_append(strip_think(self.history[i]["content"]).strip())

    def speak_reply(self, i):
        """Read the reply aloud; clicking Speak again while it's being read stops it."""
        if self.speaker.speaking and self.spoken == i:
            self.stop_speaking()
            return
        self.speak_buf = None  # no longer following a streaming reply
        self.conversing = False
        self.speaker.speak(strip_think(self.history[i]["content"]), *self.voice_settings())
        self.spoken = i
        if not self.speech_watched:
            self.watch_speech()

    def watch_speech(self):
        """Keeps the Stop button up while speech plays; says so if Piper failed."""
        if self.speaker.speaking:
            self.show_stop_btn()
            self.speech_watched = True
            self.after(300, self.watch_speech)
            return
        self.speech_watched = False
        if not self.generating:
            self.stop_btn.place_forget()
        if self.speaker.error:
            self.show_note(f"Can't speak: {self.speaker.error}", 5000)
        self.after(200, self.listen_again)  # a moment for the speakers to fall quiet

    def voice_settings(self):
        """(voice, speed) for the speaker."""
        return self.settings.get("voice"), self.settings.get("speech_speed", 1.0)

    def stop_speaking(self):
        self.speaker.stop()
        self.spoken = self.speak_buf = None

    def show_stop_btn(self):
        self.stop_btn.place(relx=1, rely=0.5, anchor="e", x=-22)

    def stop(self):
        """Stop button / Esc: stops the reply being written, any speech and a
        conversation."""
        self.conversing = False
        self.stop_speaking()
        if not self.generating:
            self.stop_btn.place_forget()
            return
        self.stop_event.set()
        self.answer(False)  # a tool call waiting on you
        # closing the stream unblocks the worker and makes Ollama abort the generation
        r = self.resp
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    def payload_messages(self):
        """History as sent to the model: no saved thinking, stats or <think> blocks.
        The system prompt goes first; it isn't saved with the chat, so editing it
        also applies to old chats when you continue them."""
        system = self.settings.get("system_prompt", "").strip()
        folder = self.work_dir()
        if folder:
            system = "\n\n".join(x for x in (system, agent.PROMPT, agent.knowledge(folder)) if x)
        messages = [{"role": "system", "content": system}] if system else []
        # a model that can't see images gets just the text (e.g. after switching models)
        vision = any(m.get("images") for m in self.history) and self.has_vision()
        for m in self.history:
            msg = {"role": m["role"], "content": strip_think(m["content"])}
            if m.get("tool_calls"):
                msg["tool_calls"] = m["tool_calls"]
            if m["role"] == "tool":
                msg["tool_name"] = m["tool_name"]
            if vision and m.get("images"):
                msg["images"] = [base64.b64encode((IMAGE_DIR / n).read_bytes()).decode()
                                 for n in m["images"] if (IMAGE_DIR / n).is_file()]
            messages.append(msg)
        return messages

    def on_paste(self, event):
        """Ctrl+V: an image on the clipboard gets attached; text pastes as usual."""
        data = clipboard_image()
        if data is None:
            return None
        if not self.has_vision():
            self.show_note(f"{self.model} can't read images", 3000)
        else:
            self.attach(data)
        return "break"

    def file_dialog(self, then, save, title, start, label, patterns):
        """Open/save dialog, then then(paths). The desktop's own dialog runs in a thread
        so the window keeps drawing (and a streaming reply keeps coming) meanwhile;
        without kdialog or zenity it falls back to Tk's basic one."""
        if shutil.which("kdialog") is None and shutil.which("zenity") is None:
            types = [(label, " ".join(patterns))]
            if save:
                p = filedialog.asksaveasfilename(parent=self, title=title, initialdir=start.parent,
                                                 initialfile=start.name, filetypes=types)
                then([p] if p else [])
            else:
                then(list(filedialog.askopenfilenames(parent=self, title=title, initialdir=start,
                                                      filetypes=types)))
            return
        self.in_background(lambda: desktop_file_dialog(save, title, start, label, patterns), then)

    def folder_dialog(self, then, title, start):
        """Pick a folder, then then([path]) ([] if cancelled)."""
        if shutil.which("kdialog") is None and shutil.which("zenity") is None:
            p = filedialog.askdirectory(parent=self, title=title, initialdir=start)
            then([p] if p else [])
            return
        self.in_background(lambda: desktop_folder_dialog(title, start), then)

    def in_background(self, fn, then):
        """Run a desktop dialog in a thread so the window keeps drawing; then(its result)."""
        result = []
        t = threading.Thread(daemon=True, target=lambda: result.extend(fn()))
        t.start()

        def wait():
            if t.is_alive():
                self.after(100, wait)
            else:
                then(result)

        wait()

    def attach_dialog(self):
        """Paperclip button: pick image files to attach."""
        def attach_files(paths):
            for p in paths:
                try:
                    self.attach(Path(p).read_bytes())
                except OSError:
                    pass

        self.file_dialog(attach_files, False, "Attach images", Path.home(), "Images",
                         ["*" + e for e in IMAGE_TYPES])

    def attach(self, data):
        name = store_image(data)
        if name is None:
            self.show_note("That isn't an image Pillow can read", 3000)
            return
        if name not in self.pending:
            self.pending.append(name)
        self.refresh_attachments()

    def refresh_attachments(self):
        """Thumbnails of the images waiting to be sent, each with a remove button."""
        for w in self.attach_bar.winfo_children():
            w.destroy()
        if not self.pending:
            self.attach_bar.grid_remove()
            return
        t = self.t
        height = round(56 * self.attach_btn._get_widget_scaling())
        self._pending_thumbs = []  # keep references so Tk doesn't drop the images
        for name in self.pending:
            thumb = thumbnail([name], height)
            if thumb is None:
                continue
            self._pending_thumbs.append(thumb)
            cell = tk.Label(self.attach_bar, image=thumb, bd=0, bg=t["window"])
            cell.pack(side="left", padx=(0, 8))
            remove = ctk.CTkButton(
                cell, text="×", width=20, height=20, corner_radius=10,
                fg_color=t["button"], hover_color=t["button_hover"], text_color=t["text"],
                command=lambda n=name: self.unattach(n),
            )
            remove.place(relx=1, x=-2, y=2, anchor="ne")
        self.attach_bar.grid()

    def unattach(self, name):
        if name in self.pending:
            self.pending.remove(name)
        self.refresh_attachments()

    def cleanup_images(self):
        """Delete image files no saved chat (or pending message) uses any more."""
        if not IMAGE_DIR.is_dir():
            return
        used = set(self.pending)
        for m in self.history:
            used.update(m.get("images", []))
        for f in CHAT_DIR.glob("*.json"):
            try:
                for m in json.loads(f.read_text())["messages"]:
                    used.update(m.get("images", []))
            except (OSError, ValueError, KeyError):
                return  # can't tell what's used: keep everything
        for f in IMAGE_DIR.glob("*.png"):
            if f.name not in used:
                f.unlink(missing_ok=True)

    def edit_system_prompt(self):
        """Small window to edit the system prompt (one for all chats)."""
        if self.prompt_win is not None and self.prompt_win.winfo_exists():
            self.prompt_win.focus()
            return
        t = self.t
        win = self.prompt_win = ctk.CTkToplevel(self, fg_color=t["window"])
        win.title("System prompt")
        win.geometry("520x320")
        win.transient(self)
        win.grid_columnconfigure(0, weight=1)
        win.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            win,
            text="Instructions sent to the model before every chat.",
            anchor="w",
            text_color=t["muted"],
        ).grid(row=0, column=0, columnspan=3, sticky="ew", padx=10, pady=(10, 4))

        box = ctk.CTkTextbox(
            win,
            wrap="word",
            font=("TkDefaultFont", self.font_size),
            fg_color=t["surface"],
            border_width=1,
            border_color=t["panel_border"],
            text_color=t["text"],
            scrollbar_button_color=t["scrollbar"],
            scrollbar_button_hover_color=t["scrollbar_hover"],
        )
        box.grid(row=1, column=0, columnspan=3, sticky="nsew", padx=10)
        box.insert("1.0", self.settings.get("system_prompt", ""))

        def save():
            self.save_setting("system_prompt", box.get("1.0", "end").strip())
            win.destroy()

        style = dict(width=80, fg_color=t["button"], hover_color=t["button_hover"],
                     text_color=t["text"])
        ctk.CTkButton(win, text="Cancel", command=win.destroy, **style).grid(
            row=2, column=1, padx=(0, 6), pady=10)
        ctk.CTkButton(win, text="Save", command=save, **style).grid(
            row=2, column=2, padx=(0, 10), pady=10)
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Control-Return>", lambda e: save())
        # CTkToplevel finishes setting itself up after a moment; focus once it's shown
        win.after(150, lambda: (win.focus(), box.focus()))

    def open_settings(self):
        """Settings window: model, voice and dictation options. Sections for voice and
        dictation only show when Piper / faster-whisper are installed."""
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.focus()
            return
        t = self.t
        win = self.settings_win = ctk.CTkToplevel(self, fg_color=t["window"])
        win.title("Settings")
        win.resizable(False, False)
        win.transient(self)
        menu_style = dict(
            width=220, fg_color=t["list_hover"], button_color=t["list_hover"],
            button_hover_color=t["scrollbar"], text_color=t["text"],
            dropdown_fg_color=t["surface"], dropdown_hover_color=t["list_hover"],
            dropdown_text_color=t["text"],
        )
        button_style = dict(width=80, fg_color=t["button"], hover_color=t["button_hover"],
                            text_color=t["text"])
        get = {}  # setting -> function giving the value to save
        win.grid_columnconfigure(0, weight=1)
        sec, row, sections = None, 0, 0
        # same label column width in every section, so the controls line up
        label_width = round(110 * self.theme_btn._get_widget_scaling())

        def section(title):
            """A panel like the chat area and toolbar; fields below go into it."""
            nonlocal sec, row, sections
            sec = ctk.CTkFrame(win, fg_color=t["surface"], border_width=1,
                               border_color=t["panel_border"],
                               corner_radius=self.response.cget("corner_radius"))
            sec.grid(row=sections, column=0, sticky="ew", padx=10, pady=(10, 0))
            sec.grid_columnconfigure(0, minsize=label_width)
            sections += 1
            ctk.CTkLabel(sec, text=title, anchor="w", text_color=t["text"],
                         font=ctk.CTkFont(weight="bold")).grid(
                row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(8, 2))
            row = 1

        def field(label, widget, note=""):
            """A row: label on the left, centered on its control; a note under the control."""
            nonlocal row
            ctk.CTkLabel(sec, text=label, anchor="w", text_color=t["text"]).grid(
                row=row, column=0, sticky="w", padx=(14, 12), pady=4)
            widget.grid(row=row, column=1, sticky="w", padx=(0, 14), pady=4)
            row += 1
            if note:
                ctk.CTkLabel(sec, text=note, anchor="w", justify="left", text_color=t["muted"],
                             font=ctk.CTkFont(size=11), height=16).grid(
                    row=row, column=1, sticky="w", padx=(0, 14), pady=(0, 4))
                row += 1
            # room under the last row; moved down as rows are added
            sec.grid_rowconfigure(row, minsize=8)

        def menu(key, choices, current):
            """Dropdown of (label, value) choices; saves the chosen value under key."""
            labels = [c[0] for c in choices]
            m = ctk.CTkOptionMenu(sec, values=labels, **menu_style)
            m.set(next((lbl for lbl, v in choices if v == current), labels[0]))
            get[key] = lambda: dict(choices)[m.get()]
            return m

        def slider(key, lo, hi, steps, current, fmt):
            box = ctk.CTkFrame(sec, fg_color="transparent")
            value = ctk.CTkLabel(box, width=44, anchor="w", text_color=t["text"])
            s = ctk.CTkSlider(
                box, from_=lo, to=hi, number_of_steps=steps, width=170,
                fg_color=t["list_hover"], progress_color=t["button"],
                button_color=t["text"], button_hover_color=t["ai_text"],
                command=lambda v: value.configure(text=fmt(v)),
            )
            s.set(current)
            value.configure(text=fmt(current))
            s.grid(row=0, column=0)
            value.grid(row=0, column=1, padx=(8, 0))
            get[key] = lambda: round(s.get(), 2)
            return box, s

        def check(key, text, current):
            c = ctk.CTkCheckBox(sec, text=text, text_color=t["text"], fg_color=t["button"],
                                hover_color=t["button_hover"], border_color=t["muted"],
                                checkmark_color=t["text"])
            if current:
                c.select()
            get[key] = lambda: bool(c.get())
            return c

        section("Model")
        ctx = self.settings.get("num_ctx", NUM_CTX)
        sizes = sorted({4096, 8192, 16384, 32768, 65536, 131072, ctx})
        limit = (self.model_info(self.model) or {}).get("ctx")
        field("Context size", menu("num_ctx", [(f"{n:,} tokens", n) for n in sizes], ctx),
              "How much of the chat the model can see. Bigger uses more memory."
              + (f"\n{self.model} goes up to {limit:,}." if limit else ""))
        temp = self.settings.get("temperature")
        temps = [("Model's default", None), ("0.2 (focused)", 0.2), ("0.5", 0.5),
                 ("0.8", 0.8), ("1.0 (creative)", 1.0), ("1.3", 1.3)]
        if temp not in dict(temps).values():
            temps.append((str(temp), temp))
        field("Temperature", menu("temperature", temps, temp),
              "Lower sticks to the likeliest answer, higher varies more.")

        section("Work folder")
        folder = [self.settings.get("work_dir")]
        shown = ctk.CTkLabel(sec, anchor="w", text_color=t["text"])

        def set_folder(paths):
            if paths:
                folder[0] = paths[0] or None
            p = folder[0]
            shown.configure(text=p.replace(str(Path.home()), "~", 1) if p else "None (tools off)")

        set_folder([])
        get["work_dir"] = lambda: folder[0]
        field("Folder", shown)
        buttons = ctk.CTkFrame(sec, fg_color="transparent")
        ctk.CTkButton(buttons, text="Choose…", command=lambda: self.folder_dialog(
            set_folder, "Work folder", folder[0] or Path.home()), **button_style).grid(
            row=0, column=0, padx=(0, 6))
        ctk.CTkButton(buttons, text="Clear", command=lambda: set_folder([""]),
                      **button_style).grid(row=0, column=1)
        info = self.model_info(self.model)
        field("", buttons, "The model can read, change and run things in this folder.\n"
              "It asks you before it changes a file or runs a command."
              + ("" if not info or info["tools"] else f"\n{self.model} can't use tools."))

        if self.speaker.available() or VOICE_DIR.is_dir():
            section("Reading aloud")
            voices = self.speaker.voices()
            if voices:
                current = self.settings.get("voice")
                voice = menu("voice", [(v, v) for v in voices],
                             current if current in voices else voices[0])
            else:
                voice = ctk.CTkLabel(sec, text="No voices installed", text_color=t["muted"])
            field("Voice", voice)
            speed_box, speed = slider("speech_speed", 0.5, 2.0, 15,
                                      self.settings.get("speech_speed", 1.0), lambda v: f"{v:.1f}×")
            field("Speed", speed_box)
            buttons = ctk.CTkFrame(sec, fg_color="transparent")
            if voices:
                ctk.CTkButton(buttons, text="Test", command=lambda: self.speaker.speak(
                    "Hello! This is how I sound at this speed.", voice.get(),
                    round(speed.get(), 2)), **button_style).grid(row=0, column=0, padx=(0, 6))
            ctk.CTkButton(buttons, text="Voices folder", command=self.open_voice_dir,
                          **{**button_style, "width": 110}).grid(row=0, column=1)
            field("", buttons, "Add Piper voices (.onnx + .onnx.json) to this folder.")

        if self.listener.available():
            section("Talking to it")
            field("Speech model", menu("whisper_model", [
                ("tiny (fastest)", "tiny"), ("base", "base"), ("small", "small"),
                ("medium", "medium"), ("large-v3-turbo (best)", "large-v3-turbo")],
                self.settings.get("whisper_model", WHISPER_MODEL)),
                "A new model downloads the first time it's used.")
            silence_box, _ = slider("dictation_silence", 0.5, 4.0, 14,
                                    self.settings.get("dictation_silence", SILENCE),
                                    lambda v: f"{v:.1f} s")
            field("Stop listening", silence_box, "of silence once you've started talking.")
            field("", check("dictation_send", "Send what I say right away",
                            self.settings.get("dictation_send", True)))
            field("", check("conversation", "Listen again after each reply",
                            self.settings.get("conversation", True)))

        def save():
            for key, value in get.items():
                self.save_setting(key, value())
            self.update_title()
            win.destroy()

        def cancel():
            self.speaker.stop()  # a voice test still going
            win.destroy()

        buttons = ctk.CTkFrame(win, fg_color="transparent")
        buttons.grid(row=sections, column=0, sticky="e", padx=10, pady=10)
        ctk.CTkButton(buttons, text="Cancel", command=cancel, **button_style).grid(
            row=0, column=0, padx=(0, 6))
        ctk.CTkButton(buttons, text="Save", command=save, **button_style).grid(row=0, column=1)
        win.bind("<Escape>", lambda e: cancel())
        win.protocol("WM_DELETE_WINDOW", cancel)
        win.after(150, win.focus)  # CTkToplevel finishes setting itself up after a moment

    def open_voice_dir(self):
        VOICE_DIR.mkdir(parents=True, exist_ok=True)
        self.open_folder(VOICE_DIR)

    def open_folder(self, path):
        """Show a folder in the desktop's file manager."""
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", str(path)])

    def model_options(self, ctx):
        """Ollama options: the context window, and the temperature if one is set
        (otherwise the model's own default applies)."""
        options = {"num_ctx": ctx}
        if self.settings.get("temperature") is not None:
            options["temperature"] = self.settings["temperature"]
        return options

    def worker(self):
        stats, stopped = None, False
        try:
            ctx = self.num_ctx()
            folder = self.work_dir()
            if not self.model_loaded():
                self.q.put(("loading", None))
            while True:
                calls, stats = self.stream_reply(ctx, folder)
                stopped = self.stop_event.is_set()
                if not calls or stopped:
                    break
                self.q.put(("segment", len(self.history) - 1))
                for call in calls:
                    self.call_tool(call["function"], folder)
                    if self.stop_event.is_set():
                        break
                if self.stop_event.is_set():
                    stopped = True
                    break
        except requests.ConnectionError:
            if not self.stop_event.is_set():
                self.q.put(("error", "[error: can't reach Ollama at localhost:11434. Is it running?]"))
                self.q.put(("offline", None))
        except Exception as e:
            if not self.stop_event.is_set():
                self.q.put(("error", f"[error: {e}]"))
        self.resp = None
        self.q.put(("done", (stats, stopped or self.stop_event.is_set())))

    def stream_reply(self, ctx, folder):
        """One answer from the model, streamed into the chat and added to the history.
        Returns (the tool calls it made, stats)."""
        reply = thinking = ""
        calls, stats = [], None
        body = {
            "model": self.model,
            "messages": self.payload_messages(),
            "stream": True,
            "options": self.model_options(ctx),
        }
        if folder:
            body["tools"] = agent.TOOLS
        try:  # a reply cut short (Stop, or an error) is kept as far as it got
            with requests.post(URL, json=body, stream=True, timeout=300) as r:
                self.resp = r
                r.raise_for_status()
                for line in r.iter_lines():
                    if self.stop_event.is_set():
                        break
                    if not line:
                        continue
                    chunk = json.loads(line)
                    if chunk.get("error"):
                        raise RuntimeError(chunk["error"])
                    msg = chunk.get("message", {})
                    if msg.get("thinking"):
                        thinking += msg["thinking"]
                        self.q.put(("think", msg["thinking"]))
                    if msg.get("content"):
                        reply += msg["content"]
                        self.q.put(("token", msg["content"]))
                    calls += msg.get("tool_calls") or []
                    if chunk.get("done"):
                        n, ns = chunk.get("eval_count"), chunk.get("eval_duration")
                        if n and ns:
                            stats = {"tokens": n, "tps": round(n / (ns / 1e9), 1)}
                            prompt = chunk.get("prompt_eval_count")
                            if prompt:
                                stats["ctx"] = prompt + n
                                stats["ctx_max"] = ctx
                        break
        finally:
            if self.stop_event.is_set():
                calls = []  # stopped: they won't run
            if reply or calls:
                entry = {"role": "assistant", "content": reply}
                if self.stop_event.is_set():
                    entry["stopped"] = True
                if thinking:
                    entry["thinking"] = thinking
                if calls:
                    entry["tool_calls"] = calls
                elif stats:
                    entry["stats"] = stats
                self.history.append(entry)
        return calls, stats

    def call_tool(self, call, folder):
        """Run one tool call (asking first for changes and commands) and add its
        result to the history."""
        name, args = call.get("name", ""), call.get("arguments") or {}
        allowed = name not in agent.ASK
        if name in agent.ASK and not self.stop_event.is_set():
            reason = agent.risk(name, args, folder)
            if self.allow_all and not reason:
                allowed = True
            else:
                self.q.put(("ask", (agent.request(name, args), reason)))
                allowed = self.answers.get()
        if allowed:
            text, images = agent.run(name, args, folder, self.stop_event)
        else:
            text, images = "The user denied this.", []
        entry = {"role": "tool", "tool_name": name, "content": text, "args": args}
        if not allowed:
            entry["denied"] = True
        names = [n for n in map(store_image, images) if n]
        if names:
            entry["images"] = names
        self.history.append(entry)
        self.q.put(("tool", entry))

    def answer(self, allowed, all_calls=False):
        """Allow / Allow all / Deny clicked (or Stop) for the tool call waiting on you.
        Allow all: changes and commands go ahead without asking until the reply ends,
        except commands agent.risk() flags."""
        if self.asking:
            self.asking = False
            if all_calls:
                self.allow_all = True
                self.show_note("Allow all: on for this reply", 4000)
            self.renderer.drop_ask()
            self.answers.put(allowed)

    def poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "loading":
                    if self.load_start is None:  # else it's counting since the app opened
                        self.load_start = time.monotonic()
                        self.tick_loading()
                    continue
                self.end_loading()  # anything else means it's loaded (or failed)
                if kind == "token":
                    self.renderer.feed(data)
                    if self.speak_buf is not None:
                        ready, self.speak_buf = split_ready(self.speak_buf + data)
                        if ready.strip():
                            self.speaker.feed(ready)
                elif kind == "think":
                    self.renderer.think(data)
                elif kind == "error":
                    self.renderer.show_error(data)
                elif kind == "offline":
                    self.set_online(False)
                elif kind == "segment":  # the model called tools: its text so far ends here
                    self.renderer.finish()
                    if self.renderer.think_secs is not None:
                        self.history[data]["think_secs"] = self.renderer.think_secs
                    self.renderer.start()
                elif kind == "ask" and self.stop_event.is_set():
                    self.answers.put(False)  # stopped before it was asked
                elif kind == "ask":
                    self.asking = True
                    text, reason = data
                    if self.allow_all:  # only risky calls get here then
                        text += f"\n(Asking even with Allow all on: {reason}.)"
                    self.renderer.ask(text, lambda: self.answer(True), lambda: self.answer(False),
                                      None if self.allow_all else lambda: self.answer(True, True))
                elif kind == "tool":
                    self.show_tool(data)
                elif kind == "done":
                    stats, stopped = data
                    last = self.history[-1] if self.history else {}
                    if last.get("role") == "assistant" and not last.get("tool_calls"):
                        actions = self.reply_actions(len(self.history) - 1)
                    else:  # no reply: failed (e.g. Ollama down) or stopped before any text
                        actions = [("Retry", self.regenerate, None)]
                        self.conversing = False
                    self.renderer.finish(stats=stats, stopped=stopped, actions=actions)
                    self.update_ctx_bar()
                    secs = self.renderer.think_secs
                    if secs is not None and last.get("role") == "assistant":
                        self.history[-1]["think_secs"] = secs
                    if self.speak_buf is not None:  # the rest of the reply, then done
                        self.speaker.feed(self.speak_buf)
                        self.speaker.finish()
                        self.speak_buf = None
                    self.generating = False
                    if not self.speaker.speaking:
                        self.stop_btn.place_forget()
                    self.save_chat()
                    if self.closing:
                        self.close()
                    elif not self.speech_watched:  # else once it's been read out
                        self.listen_again()
                    return
        except queue.Empty:
            pass
        self.after(50, self.poll)

    def clear_response(self):
        self.response.configure(state="normal")
        self.response.delete("1.0", "end")
        self.response.configure(state="disabled")
        for b in self.bubbles + self.tool_thumbs:
            b.destroy()
        self.bubbles, self.tool_thumbs = [], []
        self.renderer.clear()

    def bubble_wrap(self):
        """Max text width for a user bubble: ~70% of the chat area (unscaled px)."""
        tb = self.response._textbox
        width = tb.winfo_width() / self.response._get_widget_scaling()
        return max(160, int(width * 0.7) - 28)

    def rewrap_bubbles(self):
        wrap = self.bubble_wrap()
        for b in self.bubbles:
            b.configure(wraplength=wrap)
        self.renderer.resize()

    def add_user_bubble(self, text, index, images=None):
        t = self.t
        tb = self.response._textbox
        thumb = images and thumbnail(images, round(120 * self.response._get_widget_scaling()))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # plain Tk image: we scale it ourselves
            bubble = ctk.CTkLabel(
                tb,
                image=thumb or None,
                compound="top",
                text=text,
                justify="left",
                anchor="w",
                corner_radius=14,
                fg_color=t["bubble"],
                bg_color=t["surface"],
                text_color=t["bubble_text"],
                font=("TkDefaultFont", self.font_size),
                wraplength=self.bubble_wrap(),
                padx=6,
                pady=8,
            )
        bubble.thumb = thumb  # keep a reference so Tk doesn't drop the image
        if thumb:  # click the pictures to open them in the image viewer
            bubble.configure(cursor="hand2")
            bubble.bind("<Button-1>", lambda e: open_images(images))
        # wheel over the bubble should still scroll the chat
        self.renderer.forward_wheel(bubble)
        bubble.bind("<Button-3>", lambda e: self.bubble_menu(e, text, index))
        self.bubbles.append(bubble)

        self.response.configure(state="normal")
        start = tb.index("end-1c")
        tb.window_create("end", window=bubble)
        tb.insert("end", "\n")
        tb.tag_add("user_line", start, "end-1c")
        self.response.see("end")
        self.response.configure(state="disabled")

    def bubble_menu(self, event, text, index):
        def copy():
            self.clipboard_clear()
            self.clipboard_append(text)

        menu = self.themed_menu()
        menu.add_command(label="Copy", command=copy)
        menu.add_command(label="Edit", command=lambda: self.edit_message(index),
                         state="disabled" if self.generating else "normal")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def edit_message(self, i):
        """Cut the chat off at your message i and put its text back in the input box
        to change and send again. The saved chat only changes once you send."""
        if self.generating:
            return
        text = self.history[i]["content"]
        self.pending = list(self.history[i].get("images", []))
        self.history = self.history[:i]
        self.render_history()
        self.refresh_attachments()
        self.entry.delete("1.0", "end")
        self.entry.insert("1.0", text)
        self.entry.focus()

    def themed_menu(self):
        t = self.t
        return tk.Menu(
            self,
            tearoff=0,
            bg=t["surface"],
            fg=t["text"],
            activebackground=t["list_hover"],
            activeforeground=t["text"],
            borderwidth=1,
            relief="flat",
        )

    def save_chat(self):
        if not self.history:
            return
        if not self.chat_id:
            self.chat_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = CHAT_DIR / f"{self.chat_id}.json"
        try:
            old = json.loads(path.read_text())
        except (OSError, ValueError):
            old = {}
        data = {"title": (self.history[0]["content"].splitlines() or ["Image"])[0][:40]}
        if old.get("renamed"):  # a name you gave it sticks
            data = {"title": old["title"], "renamed": True}
        data["messages"] = self.history
        path.write_text(json.dumps(data, indent=2))
        self.refresh_list()

    def on_search_key(self, event):
        # wait for a pause in typing so each key doesn't re-read every chat
        if self.search_job:
            self.after_cancel(self.search_job)
        self.search_job = self.after(150, self.refresh_list)

    def clear_search(self):
        self.search.delete(0, "end")
        self.refresh_list()
        self.entry.focus()

    def focus_search(self):
        if self.sidebar.winfo_manager() == "":
            self.toggle_sidebar()
        self.search.focus()
        self.search.select_range(0, "end")

    def chat_matches(self, data, words):
        text = " ".join([data["title"]] + [m["content"] for m in data["messages"]]).lower()
        return all(w in text for w in words)

    def refresh_list(self):
        self.search_job = None
        for w in self.chat_list.winfo_children():
            w.destroy()
        words = self.search.get().lower().split()
        chats = []
        for f in sorted(CHAT_DIR.glob("*.json"), reverse=True):
            try:
                data = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not words or self.chat_matches(data, words):
                chats.append((f, data["title"]))
        if words and not chats:
            ctk.CTkLabel(self.chat_list, text="No chats match", text_color=self.t["muted"]).grid(
                row=0, column=0, sticky="w", padx=10, pady=4)
        self.chat_buttons = []
        for i, (f, title) in enumerate(chats):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # plain Tk image: we scale it ourselves
                btn = ctk.CTkButton(
                    self.chat_list,
                    text=title,
                    anchor="w",
                    fg_color="transparent",
                    hover_color=self.t["list_hover"],
                    text_color=self.t["text"],
                    command=lambda f=f: self.load_chat(f),
                )
                trash = ctk.CTkButton(
                    self.chat_list,
                    text="",
                    image=self._icons["trash-2"],
                    width=28,
                    fg_color="transparent",
                    hover_color=self.t["list_hover"],
                )
            trash.configure(command=lambda f=f, b=trash: self.trash_click(f, b))
            btn.full_title = title
            self.chat_buttons.append(btn)
            btn.bind("<Button-3>", lambda e, f=f, b=btn: self.chat_menu(e, f, b))
            btn.grid(row=i, column=0, sticky="ew", pady=1)
            trash.grid(row=i, column=1, pady=1)
            Tooltip(trash, "Delete (click twice)", lambda: self.t)
        self.after_idle(self.list_resized)

    def chat_menu(self, event, path, btn):
        menu = self.themed_menu()
        menu.add_command(label="Rename", command=lambda: self.rename_chat(path, btn))
        menu.add_command(label="Export as Markdown…", command=lambda: self.export_chat(path))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def export_chat(self, path):
        """Save a chat as a Markdown file you pick; its images go in a folder beside it."""
        data = json.loads(path.read_text())
        name = re.sub(r'[\\/:*?"<>|]+', "", data["title"]).strip() or "chat"
        start = Path.home() / "Documents"
        if not start.is_dir():
            start = Path.home()
        self.file_dialog(lambda paths: paths and self.write_markdown(data, Path(paths[0])),
                         True, "Export chat", start / f"{name}.md", "Markdown", ["*.md"])

    def write_markdown(self, data, dest):
        if dest.suffix.lower() != ".md":
            dest = dest.with_name(dest.name + ".md")
        img_dir = dest.with_name(dest.stem + "-images")
        lines = [f"# {data['title']}", ""]
        try:
            for m in data["messages"]:
                if m["role"] == "tool":
                    lines += [f"> {agent.describe(m['tool_name'], m.get('args', {}), m.get('denied'))}", ""]
                    continue
                text = strip_think(m["content"]).strip()
                if m.get("tool_calls") and not text:
                    continue
                lines += ["## You" if m["role"] == "user" else "## Assistant", ""]
                if text:
                    lines += [text, ""]
                for n in m.get("images", []):
                    if (IMAGE_DIR / n).is_file():
                        img_dir.mkdir(exist_ok=True)
                        shutil.copy(IMAGE_DIR / n, img_dir / n)
                        lines += [f"![image](<{img_dir.name}/{n}>)", ""]  # <> allows spaces
                if m.get("stopped"):
                    lines += ["*(stopped)*", ""]
            dest.write_text("\n".join(lines).rstrip() + "\n")
        except OSError as e:
            self.show_note(f"Export failed: {e.strerror or e}", 4000)
            return
        self.show_note(f"Exported to {dest.name}", 3000)

    def rename_chat(self, path, btn):
        """Edit the chat's name in place: Enter saves, Esc or clicking away cancels."""
        t = self.t
        entry = ctk.CTkEntry(
            self.chat_list,
            fg_color=t["window"],
            border_color=t["button"],
            text_color=t["text"],
        )
        entry.insert(0, btn.full_title)
        entry.grid(**{k: v for k, v in btn.grid_info().items() if k != "in"})
        entry.select_range(0, "end")
        entry.focus()

        def save(e):
            name = entry.get().strip()
            if name:
                data = json.loads(path.read_text())
                data["title"], data["renamed"] = name, True
                path.write_text(json.dumps(data, indent=2))
            self.refresh_list()

        entry.bind("<Return>", save)
        entry.bind("<Escape>", lambda e: entry.destroy())
        entry.bind("<FocusOut>", lambda e: entry.winfo_exists() and entry.destroy())

    def list_resized(self):
        self.update_scrollbar()
        self.fit_titles()

    def fit_titles(self):
        """Shorten chat names that don't fit the sidebar with "…" instead of cutting
        them off mid-letter. Redone whenever the list's width changes."""
        pad = round(7 * self.chat_list._get_widget_scaling())  # button's text inset per side
        for btn in self.chat_buttons:
            if not btn.winfo_exists():
                continue
            room = btn.winfo_width() - 2 * pad
            if room <= 0:
                self.after(50, self.fit_titles)  # not laid out yet
                return
            font, text = btn.cget("font"), btn.full_title
            if font.measure(text) > room:
                while text and font.measure(text.rstrip() + "…") > room:
                    text = text[:-1]
                text = text.rstrip() + "…"
            if btn.cget("text") != text:
                btn.configure(text=text)

    def update_scrollbar(self):
        canvas = self.chat_list._parent_canvas
        bbox = canvas.bbox("all")
        if bbox and bbox[3] > canvas.winfo_height():
            self.chat_list._scrollbar.grid()
        else:
            self.chat_list._scrollbar.grid_remove()

    def trash_click(self, path, btn):
        """First click arms the trash can (turns red), a second within 3s deletes."""
        if self.armed == path:
            self.armed = self.armed_btn = None
            self.delete_chat(path)
            return
        self.disarm()
        self.armed, self.armed_btn = path, btn
        set_image(btn, self._icons["trash-armed"])
        self.after(3000, lambda: self.armed == path and self.disarm())

    def disarm(self):
        btn, self.armed, self.armed_btn = self.armed_btn, None, None
        if btn is not None and btn.winfo_exists():
            set_image(btn, self._icons["trash-2"])

    def delete_chat(self, path):
        if self.generating:
            return
        path.unlink(missing_ok=True)
        if self.chat_id == path.stem:
            self.new_chat()
        self.refresh_list()
        self.cleanup_images()

    def new_chat(self):
        if self.generating:
            return
        self.stop_speaking()
        self.conversing = False
        self.history = []
        self.chat_id = None
        self.clear_response()
        self.update_ctx_bar()

    def load_chat(self, path):
        if self.generating:
            return
        self.stop_speaking()
        self.conversing = False
        self.history = json.loads(path.read_text())["messages"]
        self.chat_id = path.stem
        self.render_history()

    def render_history(self):
        self.clear_response()
        self.update_ctx_bar()
        for i, m in enumerate(self.history):
            if m["role"] == "user":
                self.add_user_bubble(m["content"], i, m.get("images"))
            elif m["role"] == "tool":
                self.show_tool(m)
            else:
                self.renderer.start(think_secs=m.get("think_secs"))
                if m.get("thinking"):
                    self.renderer.think(m["thinking"])
                self.renderer.feed(m["content"])
                self.renderer.finish(stats=m.get("stats"), stopped=m.get("stopped", False),
                                     actions=() if m.get("tool_calls") else self.reply_actions(i))

    def show_tool(self, m):
        """A tool call's heading and result (folded) in the chat."""
        self.renderer.tool(agent.describe(m["tool_name"], m.get("args", {}), m.get("denied")),
                           m["content"])
        names = m.get("images")
        thumb = names and thumbnail(names, round(160 * self.response._get_widget_scaling()))
        if thumb:  # click to open it in the image viewer
            label = tk.Label(self.response._textbox, image=thumb, bd=0, bg=self.t["surface"],
                             cursor="hand2")
            label.thumb = thumb  # keep a reference so Tk doesn't drop the image
            label.bind("<Button-1>", lambda e: open_images(names))
            self.renderer.forward_wheel(label)
            self.renderer.embed(label, "tool_embed")
            self.tool_thumbs.append(label)
