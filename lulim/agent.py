"""Tools the model can use on a work folder: read, search and change files, run
commands and look at pictures. Paths are relative to the work folder and can't
leave it; commands run in it (the app asks before changes and commands)."""
import os
import re
import shlex
import signal
import subprocess
from pathlib import Path

ASK = {"write_file", "edit_file", "run_command"}  # the user allows or denies these first
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".godot"}
READ_MAX = 100_000  # characters of a file sent to the model
OUT_MAX = 20_000  # characters of command output / listings sent to the model
TIMEOUT = 300  # seconds a command may run

PROMPT = """You are working on the user's computer, using tools, in their work folder.
The work folder is the current folder: every path is relative to it, so write
`main.py` or `art/sheet.png`, never the folder's own name in front, and never cd
into it (commands already run there). list_dir with no path shows what's in it.
Read the code before changing it, make changes with edit_file (or write_file for new
files), and run things yourself with run_command (e.g. `python3 script.py`) to check
that they work, instead of asking the user to.
Blender scripts: `blender -b --python-exit-code 1 --python script.py`, so an error in
the script fails the command. To look at a picture, e.g. a render or a plot you saved,
use view_image. The user allows or denies each change and command; if one is denied,
ask what they want instead."""


KNOWLEDGE = "knowledge"  # folder in the work folder with notes for the model
KNOWLEDGE_MAIN = "overall.md"  # sent with every request; the other notes are listed
KNOWLEDGE_MAX = 30_000  # characters of overall.md sent


def knowledge(folder):
    """The work folder's notes for the model: knowledge/overall.md in full, and the
    names of the other files in knowledge/ so it can read the ones it needs."""
    kdir = Path(folder) / KNOWLEDGE
    if not kdir.is_dir():
        return ""
    parts = []
    main = kdir / KNOWLEDGE_MAIN
    if main.is_file():
        try:
            parts.append(main.read_text(errors="replace")[:KNOWLEDGE_MAX].strip())
        except OSError:
            pass
    others = sorted(f.name for f in kdir.iterdir() if f.is_file() and f.name != KNOWLEDGE_MAIN)
    if others:
        parts.append(f"More notes in {KNOWLEDGE}/ (read_file the ones that fit the task "
                     "before starting it):\n" + "\n".join(f"- {KNOWLEDGE}/{n}" for n in others))
    return "\n\n".join(parts)


def tool(name, description, **params):
    """Schema for one tool; params are name=description, all strings, all required
    unless the description starts with "Optional"."""
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {
            "type": "object",
            "properties": {k: {"type": "string", "description": v} for k, v in params.items()},
            "required": [k for k, v in params.items() if not v.startswith("Optional")],
        },
    }}


TOOLS = [
    tool("list_dir", "List the files and folders in a folder.",
         path="Optional folder, default the work folder"),
    tool("read_file", "Read a text file.", path="File to read"),
    tool("search", "Search the text files in a folder for a regular expression; "
         "returns file:line: text for each match.",
         pattern="Regular expression", path="Optional folder or file, default the work folder"),
    tool("write_file", "Create a file, or replace all of one, with the given text.",
         path="File to write", content="The whole new text of the file"),
    tool("edit_file", "Replace one piece of text in a file. old_text must appear in "
         "the file exactly once: include enough lines around it to make it unique.",
         path="File to change", old_text="Exact text to replace", new_text="Text to put there"),
    tool("run_command", f"Run a shell command in the work folder and get its output "
         f"and exit code. Stops after {TIMEOUT}s; it can't read input.",
         command="The command, e.g. python3 main.py"),
    tool("view_image", "Look at an image file (PNG, JPEG, ...).", path="Image file"),
]

DONE = {"list_dir": "Listed", "read_file": "Read", "search": "Searched for",
        "write_file": "Wrote", "edit_file": "Edited", "run_command": "Ran",
        "view_image": "Looked at"}
TODO = {"write_file": "Write", "edit_file": "Edit", "run_command": "Run"}


class ToolError(Exception):
    pass


def target(name, args):
    """What a call is about, in one line: its command, pattern or path."""
    if name == "run_command":
        text = str(args.get("command", ""))
    elif name == "search":
        text = repr(args.get("pattern", ""))
    else:
        text = str(args.get("path", ".") or ".")
    text = " ".join(text.split())
    return text if len(text) <= 90 else text[:89] + "…"


def describe(name, args, denied=False):
    """Heading for a call in the chat, e.g. "Ran python3 main.py"."""
    if denied:
        return f"Denied: {TODO.get(name, name)} {target(name, args)}"
    return f"{DONE.get(name, name)} {target(name, args)}"


# commands that still need asking after "Allow all": they reach outside the work folder,
# delete, install, or use the network. A seatbelt, not a sandbox: it can be fooled.
RISKY = [
    (re.compile(r"\b(rm|rmdir|shred|dd|mkfs\w*|chmod|chown|truncate)\b"), "it deletes or overwrites"),
    (re.compile(r"\b(sudo|su|pkexec|systemctl|reboot|shutdown|kill|pkill|killall)\b"),
     "it changes the system or other programs"),
    (re.compile(r"\b(curl|wget|ssh|scp|rsync|ftp|nc)\b"), "it uses the network"),
    (re.compile(r"\bgit\s+(push|reset|clean|checkout|restore|rebase|filter-branch)\b"),
     "it changes git history or files"),
    (re.compile(r"\b(pip3?|pipx|uv|npm|dnf|yum|apt|apt-get|flatpak|cargo|gem)\s+"
                r"(install|uninstall|remove|add|erase)\b|\bpython3?\s+-m\s+pip\b"),
     "it installs or removes software"),
]


def risk(name, args, folder):
    """Why a call still needs asking after "Allow all", or None. Only commands can
    be risky: the file tools can't leave the work folder."""
    if name != "run_command":
        return None
    command = str(args.get("command", ""))
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    root = Path(folder).resolve()
    for word in words:
        for part in word.replace(">", "=").replace("<", "=").split("="):
            if part == "/dev/null" or not (part.startswith(("/", "~")) or ".." in part):
                continue
            if not (root / Path(part).expanduser()).resolve().is_relative_to(root):
                return f"it uses a path outside the work folder ({part})"
    for rx, why in RISKY:
        if rx.search(command):
            return why
    return None


def request(name, args):
    """What the user is asked to allow: the command, or the change to the file."""
    if name == "run_command":
        return f"Run this command?\n$ {args.get('command', '')}"
    if name == "edit_file":
        old = "".join(f"- {line}\n" for line in str(args.get("old_text", "")).splitlines())
        new = "".join(f"+ {line}\n" for line in str(args.get("new_text", "")).splitlines())
        return f"Change {args.get('path', '')}?\n{old}{new}".rstrip("\n")
    content = str(args.get("content", ""))
    lines = content.splitlines()
    shown = "\n".join(lines[:40]) + (f"\n… ({len(lines) - 40} more lines)" if len(lines) > 40 else "")
    return f"Write {args.get('path', '')} ({len(lines)} lines)?\n{shown}"


def resolve(folder, path):
    p = (folder / (path or ".")).resolve()
    if not p.is_relative_to(folder.resolve()):
        raise ToolError(f"{path} is outside the work folder")
    return p


def clip(text, limit=OUT_MAX):
    """Long output: its start and its end, which usually holds the error."""
    if len(text) <= limit:
        return text
    head = limit // 4
    return f"{text[:head]}\n… ({len(text) - limit} characters left out) …\n{text[-(limit - head):]}"


def text_files(root):
    if root.is_file():
        yield root
        return
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for f in sorted(files):
            yield Path(dirpath) / f


def run(name, args, folder, stop):
    """Do one call. Returns (text for the model, list of image bytes).
    `stop` is a threading.Event that ends a running command early."""
    folder = Path(folder)
    try:
        if not isinstance(args, dict):
            raise ToolError("arguments must be an object")
        if name == "list_dir":
            p = resolve(folder, args.get("path"))
            items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            lines = [x.name + "/" if x.is_dir() else x.name for x in items]
            return clip("\n".join(lines) or "(empty folder)"), []
        if name == "read_file":
            p = resolve(folder, args["path"])
            text = p.read_text(errors="replace")
            if len(text) > READ_MAX:
                text = text[:READ_MAX] + f"\n… (file cut off: it has {len(text)} characters)"
            return text or "(empty file)", []
        if name == "search":
            try:
                rx = re.compile(args["pattern"])
            except re.error:
                rx = re.compile(re.escape(args["pattern"]))
            root = resolve(folder, args.get("path"))
            hits = []
            for f in text_files(root):
                try:
                    lines = f.read_text().splitlines()
                except (OSError, UnicodeDecodeError):
                    continue  # binary or unreadable
                hits += [f"{f.relative_to(folder.resolve())}:{i}: {line.strip()[:200]}"
                         for i, line in enumerate(lines, 1) if rx.search(line)]
                if len(hits) >= 200:
                    hits = hits[:200] + ["… (more matches left out)"]
                    break
            return "\n".join(hits) or "No matches", []
        if name == "write_file":
            p = resolve(folder, args["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"])
            return f"Wrote {args['path']} ({len(args['content'].splitlines())} lines)", []
        if name == "edit_file":
            p = resolve(folder, args["path"])
            text = p.read_text()
            n = text.count(args["old_text"])
            if n != 1:
                raise ToolError(f"old_text appears {n} times in {args['path']}; it must appear "
                                "exactly once (read the file and copy the text exactly)")
            p.write_text(text.replace(args["old_text"], args["new_text"]))
            return f"Edited {args['path']}", []
        if name == "run_command":
            return run_command(args["command"], folder, stop), []
        if name == "view_image":
            p = resolve(folder, args["path"])
            return f"Here is {args['path']}.", [p.read_bytes()]
        raise ToolError(f"there is no tool named {name}")
    except KeyError as e:
        return f"Error: missing argument {e}", []
    except (ToolError, OSError, UnicodeDecodeError) as e:
        return f"Error: {e}", []


def run_command(command, folder, stop):
    proc = subprocess.Popen(command, shell=True, cwd=folder, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace", start_new_session=True)
    waited = 0.0
    while True:
        try:
            out, _ = proc.communicate(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            waited += 0.25
            if stop.is_set() or waited >= TIMEOUT:
                if hasattr(os, "killpg"):
                    os.killpg(proc.pid, signal.SIGKILL)  # the command and anything it started
                else:
                    proc.kill()
                out, _ = proc.communicate()
                why = "stopped by the user" if stop.is_set() else f"stopped after {TIMEOUT}s"
                return clip(f"{out}\n({why})")
    return clip(f"Exit code {proc.returncode}\n{out}".rstrip())
