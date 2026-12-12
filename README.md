# LULIM

A small desktop chat app for local LLMs running in [Ollama](https://ollama.com),
built with Python and [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter).

<img width="1143" height="566" alt="image" src="https://github.com/user-attachments/assets/048a7316-49f6-490b-bef2-f39822e908b6" />


## Features

- Streams replies token by token from your local Ollama server
- Stop a reply mid-stream with the Stop button (or Esc); the partial reply is kept
- Lists every model you have installed in Ollama and lets you switch between them
  (the window title shows the current model)
- Renders Markdown as it arrives: code blocks, bold/italic, lists, quotes, headings and links
- Syntax highlighting in code blocks that name their language (needs the optional `pygments` package)
- Shows the reasoning of thinking models (Ollama's `thinking` field or `<think>` tags)
  separately from the answer, with how long the model thought
- Shows tokens, tokens/sec and how full the context window is for each reply
- Reopen any saved chat and keep going: the whole conversation is sent back to the model
- Saves chats automatically and lists them in the sidebar; right-click a chat to rename it
  or export it as a Markdown file (its images are copied to a folder next to it),
  click its trash can twice to delete it. The search box above the list filters chats
  by name and message text
- Copy any reply, or regenerate the latest one, from the links under it;
  a failed send (e.g. Ollama not running) gets a Retry link
- Right-click your own messages to copy them, or edit one and send it again
  (the chat is cut off at that message)
- Attach images for models that can see them (Ollama reports this per model, so the
  paperclip button only shows for those): pick files with the paperclip, or paste a
  screenshot or a copied image file with Ctrl+V. Click a picture in the chat to open it
- A system prompt for all chats (the scroll button in the toolbar), e.g. "be concise,
  best option first"; it's sent with every request but not saved into chats
- Read replies aloud with the Speak link under them, using [Piper](https://github.com/OHF-Voice/piper1-gpl)
  on the CPU (optional, see below), or turn on the speaker button in the toolbar to have every
  reply read out as it streams in. Code blocks are skipped; Stop (or Esc) stops the speech too
- Talk instead of typing: click the mic (or Ctrl+M) and talk; when you stop, what you said is
  sent. Uses Whisper on the CPU (optional, see below); Esc cancels. Once the reply has been
  written (and read out, with the speaker button on) it listens again, so you can keep talking
  back and forth; saying nothing for a while, Esc or Stop ends the conversation
- A settings window (gear button, or Ctrl+,) for the context size and temperature, the voice
  and speed for reading aloud (with a Test button), and the dictation options
- Let it work on a folder (Settings → Work folder, for models that can use tools): it reads and
  searches files, changes them, runs commands such as `python3 main.py` and looks at the pictures
  they make. You allow or deny each change and command in the chat; Allow all lets the rest of that
  reply go ahead, but still asks about commands that delete, install, use the network or reach
  outside the folder. The folder button in the toolbar
  opens the work folder. Notes in its `knowledge/` folder help the model: `knowledge/overall.md` is
  sent with every message, and the other files there are listed so it can read the ones it needs
- Dark and light themes
- Unloads the model from memory when you close the window

## Requirements

- Python 3.10+ with Tk
- [Ollama](https://ollama.com) running locally on the default port (`11434`)
  with at least one model pulled
- Python packages: `customtkinter`, `requests`, `pillow`
- Optional: `pygments` for syntax highlighting in code blocks
- Optional, for reading replies aloud: `piper-tts` and at least one Piper voice
- Optional, for dictation: `faster-whisper`, and `pw-record` (PipeWire) or `arecord` to use the mic
- Optional, for images: `wl-paste` (package `wl-clipboard`) to paste images on Wayland, and
  `kdialog` or `zenity` for the desktop's own file picker (otherwise Tk's basic one is used)

On Fedora, Tk is a separate package:

```bash
sudo dnf install python3-tkinter
```

## Install

Install it with [pipx](https://pipx.pypa.io). It gets its own environment, so nothing else on your system is affected:

```bash
pipx install "lulim[voice] @ git+https://github.com/KillGorack/LULIM.git"
lulim --install-menu
```

The first command installs the `lulim` command. The second adds **LuLiM** to your applications menu.
`[voice]` adds Speak (Piper) and dictation (Whisper). To install without voice, leave it out:
`pipx install git+https://github.com/KillGorack/LULIM.git`.

- **Update:** `pipx upgrade lulim`
- **Uninstall:** `lulim --uninstall-menu`, then `pipx uninstall lulim`. Your chats, settings and voices
  in `~/.local/share/quen/` are kept.

No models are installed with the app. The LLMs come from Ollama, the voices go in
`~/.local/share/quen/voices/` (see [Configuration](#configuration)), and Whisper downloads its own model
on first use.

### Run from source (development)

```bash
git clone https://github.com/KillGorack/LULIM.git
cd LULIM
pip install --user customtkinter requests pillow pygments
pip install --user piper-tts faster-whisper  # optional: Speak and dictation
./main.py
```

To install your local copy instead of the GitHub one: `pipx install --force "lulim[voice] @ file://$PWD"`

Pull a model if you don't have one yet. The default is `qwen2.5-coder:7b`:

```bash
ollama pull qwen2.5-coder:7b
```

## Run

Open **LuLiM** from your applications menu, or run `lulim`. From the source folder, run `./main.py`.

- **Enter** sends the message
- **Shift+Enter** adds a new line
- **Esc** stops a reply
- **Ctrl+N** starts a new chat
- **Ctrl+B** shows or hides the sidebar
- **Ctrl+F** searches your chats (Esc clears the search)
- **Ctrl +** / **Ctrl −** make the chat text bigger or smaller, **Ctrl+0** resets it

## Configuration

These settings are constants at the top of `lulim/app.py`:

| Constant   | Default                                 | What it is                          |
|------------|-----------------------------------------|-------------------------------------|
| `MODEL`    | `qwen2.5-coder:7b`                      | Model used if no other is chosen   |
| `URL`      | `http://localhost:11434/api/chat`       | Ollama chat endpoint                |
| `CHAT_DIR` | `~/.local/share/quen/chats`             | Where chats are saved; attached images go in `images/` inside it |
| `NUM_CTX`  | `16384`                                 | Context window in tokens, capped at the model's max |

Your last model and theme are remembered in `~/.local/share/quen/settings.json`.

For the Speak link, put a Piper voice (its `.onnx` and `.onnx.json` files) in
`~/.local/share/quen/voices/`, e.g.:

```bash
mkdir -p ~/.local/share/quen/voices && cd ~/.local/share/quen/voices
~/.local/share/pipx/venvs/lulim/bin/python -m piper.download_voices en_US-lessac-medium
```

(When running from source, use `python3 -m piper.download_voices` instead.)

With several voices there, set `"voice": "en_US-lessac-medium"` in `settings.json` to pick one;
otherwise the first one (alphabetically) is used. Voices can be heard at
https://rhasspy.github.io/piper-samples/.

Dictation uses Whisper's `small` model, downloaded (~465 MB) to `~/.cache/huggingface` the
first time you use the mic. Set `"whisper_model"` in `settings.json` to `base` for faster but
rougher results, or `large-v3-turbo` for the most accurate. Listening ends after 1.5 seconds of
quiet (`"dictation_silence"`), or when you click the mic again. With `"dictation_send": false` the
text is only typed into the chatbox, for you to check and send yourself, and `"conversation": false`
stops it listening again after each reply. It records from the system's default
input, so if nothing is heard, check that device isn't muted (and that a Bluetooth headset is in
its headset profile, which is the one with a working mic).
You can also set `"num_ctx"` there to override `NUM_CTX`. A bigger context window
lets the model remember more of a long chat, but uses more memory (VRAM/RAM).

## Files

- `pyproject.toml` is the package info: name, version, dependencies, the `lulim` command and the `voice` extra
- `main.py` runs the app from the source folder
- `lulim/__main__.py` starts the app and handles `--install-menu`, `--uninstall-menu` and `--version`
- `lulim/app.py` is the window, the sidebar, the Ollama connection and chat saving
- `lulim/render.py` is the streaming Markdown renderer for replies
- `lulim/speech.py` reads replies aloud with Piper
- `lulim/listen.py` is dictation with Whisper
- `lulim/desktop.py` writes and removes the applications-menu entry
- `lulim/assets/icon.png` is the window icon
- `lulim/assets/` also holds the toolbar and chat list icons from [Lucide](https://lucide.dev)
  (ISC license, see `lulim/assets/LICENSE`). They are white PNGs tinted to the theme at runtime;
  to add one, convert the Lucide SVG to a 96×96 white PNG and load it by name with `load_icon`

## License

MIT, see [LICENSE](LICENSE).
