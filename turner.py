import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

COVER_ART_NAMES = {"folder.jpg", "cover.jpg", "cover.png", "AlbumArt.jpg", "front.jpg"}

# Sentinel: use whatever art stream is already embedded in the FLAC
_EMBEDDED = object()

FORMATS = [
    {
        "key": "alac",
        "label": "ALAC — Apple Lossless (.m4a)",
        "ext": ".m4a",
        "tag": "ALAC",
        "codec_args": ["-c:a", "alac"],
        "bitrates": None,
    },
    {
        "key": "mp3",
        "label": "MP3 — MPEG Audio (.mp3)",
        "ext": ".mp3",
        "tag": "MP3",
        "codec_args": ["-c:a", "libmp3lame"],
        "bitrates": ["320k", "256k", "192k", "128k"],
        "default_bitrate": "320k",
    },
    {
        "key": "aac",
        "label": "AAC — Advanced Audio Coding (.m4a)",
        "ext": ".m4a",
        "tag": "AAC",
        "codec_args": ["-c:a", "aac"],
        "bitrates": ["256k", "192k", "128k"],
        "default_bitrate": "256k",
    },
    {
        "key": "opus",
        "label": "Opus (.opus)",
        "ext": ".opus",
        "tag": "OPUS",
        "codec_args": ["-c:a", "libopus"],
        "bitrates": ["192k", "128k", "96k", "64k"],
        "default_bitrate": "192k",
    },
    {
        "key": "ogg",
        "label": "OGG Vorbis (.ogg)",
        "ext": ".ogg",
        "tag": "OGG",
        "codec_args": ["-c:a", "libvorbis"],
        "bitrates": ["320k", "256k", "192k", "128k"],
        "default_bitrate": "192k",
    },
    {
        "key": "wav",
        "label": "WAV — Uncompressed (.wav)",
        "ext": ".wav",
        "tag": "WAV",
        "codec_args": ["-c:a", "pcm_s16le"],
        "bitrates": None,
    },
    {
        "key": "aiff",
        "label": "AIFF — Apple Uncompressed (.aiff)",
        "ext": ".aiff",
        "tag": "AIFF",
        "codec_args": ["-c:a", "pcm_s16be"],
        "bitrates": None,
    },
]


# ── cover art helpers ─────────────────────────────────────────────────────────

def find_local_cover(directory: Path) -> Path | None:
    for name in COVER_ART_NAMES:
        p = directory / name
        if p.exists():
            return p
    return None


def has_embedded_art(flac_path: Path) -> bool:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_streams", "-select_streams", "v",
                str(flac_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
        )
        data = json.loads(result.stdout or "{}")
        return bool(data.get("streams"))
    except Exception:
        return False


def get_metadata(flac_path: Path) -> dict:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_format",
                str(flac_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
        )
        data = json.loads(result.stdout or "{}")
        tags = data.get("format", {}).get("tags", {})
        # Normalise keys to lowercase
        return {k.lower(): v for k, v in tags.items()}
    except Exception:
        return {}


def fetch_itunes_art(artist: str, album: str) -> bytes | None:
    term = f"{artist} {album}".strip()
    if not term:
        return None
    try:
        url = (
            "https://itunes.apple.com/search?"
            + urllib.parse.urlencode({"term": term, "entity": "album", "limit": 5, "media": "music"})
        )
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
        results = data.get("results", [])
        if not results:
            return None
        art_url = results[0].get("artworkUrl100", "")
        if not art_url:
            return None
        # Bump thumbnail to 600×600
        art_url = art_url.replace("100x100bb", "600x600bb")
        with urllib.request.urlopen(art_url, timeout=10) as resp:
            return resp.read()
    except Exception:
        return None


def prepare_art_for_dirs(
    flac_files: list,
    input_root: Path,
    output_root: Path,
    on_status=None,
) -> dict:
    """
    Returns a dict mapping each input directory to its art source:
      Path    → use this image file
      _EMBEDDED → use art already embedded in the FLAC
      None    → no art available
    Fetches from iTunes for any directory with no local or embedded art.
    """
    # Collect one representative FLAC per directory
    dirs: dict[Path, Path] = {}
    for f in flac_files:
        if f.parent not in dirs:
            dirs[f.parent] = f

    art_map: dict[Path, object] = {}

    for directory, first_flac in dirs.items():
        rel = directory.relative_to(input_root)
        out_dir = output_root / rel

        # 1. Local image file in the source directory
        local = find_local_cover(directory)
        if local:
            art_map[directory] = local
            continue

        # 2. Art already embedded in the FLAC
        if has_embedded_art(first_flac):
            art_map[directory] = _EMBEDDED
            continue

        # 3. Fetch from iTunes Search API
        meta = get_metadata(first_flac)
        artist = meta.get("artist") or meta.get("album_artist") or ""
        album = meta.get("album") or ""

        label = f"{artist} — {album}".strip(" —") or first_flac.parent.name
        if on_status:
            on_status(f"Fetching art: {label}")

        art_bytes = fetch_itunes_art(artist, album)
        if art_bytes:
            out_dir.mkdir(parents=True, exist_ok=True)
            art_path = out_dir / "folder.jpg"
            art_path.write_bytes(art_bytes)
            art_map[directory] = art_path
        else:
            art_map[directory] = None

    return art_map


# ── core conversion ───────────────────────────────────────────────────────────

def check_ffmpeg() -> None:
    try:
        subprocess.run(
            ["ffmpeg", "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        print("ERROR: ffmpeg not found in PATH.")
        print("Download it from https://ffmpeg.org/download.html and add it to your PATH.")
        sys.exit(1)


def auto_output_path(input_dir: Path, tag: str) -> Path:
    name = input_dir.name
    new_name, n = re.subn(r"\[FLAC\]", f"[{tag}]", name, flags=re.IGNORECASE)
    if n == 0:
        new_name = name + f" [{tag}]"
    return input_dir.parent / new_name


def mirror_path(file: Path, input_root: Path, output_root: Path, new_suffix: str = None) -> Path:
    relative = file.relative_to(input_root)
    output_path = output_root / relative
    if new_suffix is not None:
        output_path = output_path.with_suffix(new_suffix)
    return output_path


def collect_files(input_dir: Path) -> tuple:
    flac_files = sorted(input_dir.rglob("*.flac"))
    cover_files = []
    for name in COVER_ART_NAMES:
        cover_files.extend(input_dir.rglob(name))
    return flac_files, cover_files


def convert_file(src: Path, dst: Path, codec_args: list, bitrate: str, art) -> tuple:
    """
    art: Path  → embed this image file
         _EMBEDDED → embed whatever art stream is in the source FLAC
         None  → no art
    """
    if dst.exists():
        return (src.name, "SKIP", None)

    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["ffmpeg"]

    if isinstance(art, Path):
        cmd += ["-i", str(src), "-i", str(art)]
        cmd += ["-map", "0:a", "-map", "1:v"]
        cmd += codec_args
        if bitrate:
            cmd += ["-b:a", bitrate]
        cmd += ["-c:v", "mjpeg", "-q:v", "2", "-map_metadata", "0"]
    elif art is _EMBEDDED:
        cmd += ["-i", str(src)]
        cmd += ["-map", "0:a", "-map", "0:v?"]
        cmd += codec_args
        if bitrate:
            cmd += ["-b:a", bitrate]
        cmd += ["-c:v", "mjpeg", "-q:v", "2", "-map_metadata", "0"]
    else:
        cmd += ["-i", str(src), "-map", "0:a"]
        cmd += codec_args
        if bitrate:
            cmd += ["-b:a", bitrate]
        cmd += ["-map_metadata", "0"]

    cmd.append(str(dst))

    result = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )

    if result.returncode != 0:
        if dst.exists():
            dst.unlink()
        return (src.name, "ERROR", result.stderr)

    return (src.name, "OK", None)


def run(input_dir: Path, output_dir: Path, fmt: dict, bitrate: str, workers: int) -> None:
    from tqdm import tqdm

    if not input_dir.exists() or not input_dir.is_dir():
        print(f"ERROR: Input directory not found: {input_dir}")
        sys.exit(1)

    check_ffmpeg()
    output_dir.mkdir(parents=True, exist_ok=True)

    print("Scanning library...")
    flac_files, _ = collect_files(input_dir)

    if not flac_files:
        print("No FLAC files found.")
        sys.exit(0)

    print(f"Found {len(flac_files)} FLAC file(s). Preparing cover art...")

    def status(msg):
        tqdm.write(f"  {msg}")

    art_map = prepare_art_for_dirs(flac_files, input_dir, output_dir, on_status=status)

    fetched = sum(1 for v in art_map.values() if isinstance(v, Path) and v.parent != v.parent)
    print()

    tasks = [
        (src, mirror_path(src, input_dir, output_dir, fmt["ext"]), art_map.get(src.parent))
        for src in flac_files
    ]

    lock = threading.Lock()
    counts = {"OK": 0, "SKIP": 0, "ERROR": 0}

    with tqdm(total=len(tasks), unit="file", desc="Converting", dynamic_ncols=True) as progress:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(convert_file, src, dst, fmt["codec_args"], bitrate, art): src.name
                for src, dst, art in tasks
            }
            for future in as_completed(futures):
                name, status_str, detail = future.result()
                counts[status_str] += 1
                with lock:
                    if status_str == "ERROR":
                        tqdm.write(f"  ERROR  {name}")
                        if detail:
                            for line in detail.strip().splitlines()[-3:]:
                                tqdm.write(f"         {line}")
                    else:
                        tqdm.write(f"  {status_str:<5}  {name}")
                progress.update(1)

    print(f"\nDone. {counts['OK']} converted, {counts['SKIP']} skipped, {counts['ERROR']} errors.")
    if counts["ERROR"]:
        sys.exit(1)


# ── TUI ──────────────────────────────────────────────────────────────────────

CSS = """
Screen {
    background: #0d1117;
}

Header {
    background: #6d28d9;
    color: #f5f3ff;
    text-style: bold;
    height: 2;
}

Footer {
    background: #161b22;
    color: #6b7280;
}

#main {
    height: 1fr;
}

#left-panel {
    width: 44;
    height: 100%;
    background: #161b22;
    border: tall #6d28d9;
    padding: 0 1 1 1;
    margin: 0 0 0 1;
}

#right-panel {
    width: 1fr;
    height: 100%;
    background: #161b22;
    border: tall #30363d;
    padding: 0 1 1 1;
    margin: 0 1 0 1;
}

.field-label {
    color: #a78bfa;
    text-style: bold;
    height: 1;
    margin-top: 1;
    margin-bottom: 0;
}

Input {
    border: tall #2d333b;
    background: #0d1117;
    color: #e2e8f0;
}

Input:focus {
    border: tall #7c3aed;
}

Input:disabled {
    color: #4b5563;
    border: tall #1f2937;
    background: #0a0e14;
}

Select {
    border: tall #2d333b;
    background: #0d1117;
    color: #e2e8f0;
}

SelectCurrent {
    background: #0d1117;
}

Select:focus > SelectCurrent {
    border: tall #7c3aed;
}

SelectOverlay {
    background: #1e2432;
    border: tall #6d28d9;
}

#format-row {
    height: auto;
    margin: 0;
}

#format-container {
    width: 2fr;
    padding-right: 1;
}

#bitrate-container {
    width: 1fr;
    display: none;
}

#bitrate-container.active {
    display: block;
}

#output-mode-row {
    height: 3;
    margin-top: 1;
}

#btn-auto, #btn-custom {
    width: 1fr;
    background: #21262d;
    border: tall #30363d;
    color: #6b7280;
}

#btn-auto.selected, #btn-custom.selected {
    background: #3b1f6e;
    border: tall #6d28d9;
    color: #e9d5ff;
    text-style: bold;
}

#btn-auto:hover, #btn-custom:hover {
    background: #30363d;
    color: #c9d1d9;
}

#convert-btn {
    margin-top: 1;
    width: 100%;
    background: #6d28d9;
    color: #f5f3ff;
    border: tall #7c3aed;
    text-style: bold;
}

#convert-btn:hover {
    background: #7c3aed;
    border: tall #8b5cf6;
}

#convert-btn:disabled {
    background: #21262d;
    color: #484f58;
    border: tall #30363d;
}

#status-line {
    color: #8b949e;
    height: 1;
    margin-top: 1;
}

#stats-line {
    color: #6b7280;
    height: 1;
    text-align: right;
}

ProgressBar {
    margin-top: 1;
    display: none;
}

ProgressBar > .bar--bar {
    color: #6d28d9;
}

ProgressBar > .bar--complete {
    color: #22c55e;
}

ProgressBar > .bar--indeterminate {
    color: #6d28d9;
}

RichLog {
    margin-top: 1;
    height: 1fr;
    background: #0d1117;
    border: tall #21262d;
    scrollbar-color: #30363d;
    scrollbar-color-hover: #6d28d9;
}
"""


def build_tui(workers: int) -> None:
    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, Vertical
    from textual.message import Message
    from textual.widgets import (
        Button, Footer, Header, Input, Label,
        ProgressBar, RichLog, Select, Static,
    )
    from textual import work
    from rich.text import Text

    class TurnerApp(App):
        CSS_PATH = None
        CSS = CSS
        TITLE = "Turner"
        SUB_TITLE = "FLAC Converter"
        BINDINGS = [
            ("ctrl+s", "convert", "Convert"),
            ("q", "quit", "Quit"),
        ]

        class FileResult(Message):
            def __init__(self, name: str, status: str, detail: str | None) -> None:
                self.name = name
                self.status = status
                self.detail = detail
                super().__init__()

        class ConversionComplete(Message):
            def __init__(self, counts: dict) -> None:
                self.counts = counts
                super().__init__()

        class StatusUpdate(Message):
            def __init__(self, text: str) -> None:
                self.text = text
                super().__init__()

        class ProgressSetup(Message):
            def __init__(self, total: int) -> None:
                self.total = total
                super().__init__()

        class LogLine(Message):
            def __init__(self, text: str, style: str = "") -> None:
                self.text = text
                self.style = style
                super().__init__()

        def __init__(self, workers: int) -> None:
            super().__init__()
            self._num_workers = workers
            self._fmt = FORMATS[0]
            self._bitrate: str | None = None
            self._converting = False
            self._output_mode = "auto"
            self._counts = {"OK": 0, "SKIP": 0, "ERROR": 0}

        def compose(self) -> ComposeResult:
            yield Header()
            with Horizontal(id="main"):
                # ── left: form ────────────────────────────────────────────
                with Vertical(id="left-panel"):
                    yield Label("Input folder", classes="field-label")
                    yield Input(placeholder="Paste folder path here...", id="input-dir")

                    with Horizontal(id="format-row"):
                        with Vertical(id="format-container"):
                            yield Label("Format", classes="field-label")
                            yield Select(
                                [(f["label"], f["key"]) for f in FORMATS],
                                value="alac",
                                id="format-select",
                            )
                        with Vertical(id="bitrate-container"):
                            yield Label("Bitrate", classes="field-label")
                            yield Select([], id="bitrate-select", allow_blank=True)

                    yield Label("Output folder", classes="field-label")
                    with Horizontal(id="output-mode-row"):
                        yield Button("⟳  Auto", id="btn-auto")
                        yield Button("✎  Custom", id="btn-custom")
                    yield Input(
                        placeholder="Auto-computed from input path...",
                        id="output-dir",
                        disabled=True,
                    )

                    yield Button("▶   Convert   Ctrl+S", id="convert-btn", variant="primary")

                # ── right: progress + log ─────────────────────────────────
                with Vertical(id="right-panel"):
                    yield Static("Enter an input folder and press Convert.", id="status-line")
                    yield Static("", id="stats-line")
                    yield ProgressBar(total=100, show_eta=False, id="progress")
                    yield RichLog(id="log", highlight=False, markup=False)

            yield Footer()

        def on_mount(self) -> None:
            self.query_one("#btn-auto", Button).add_class("selected")
            self.query_one("#input-dir", Input).focus()

        # ── output mode ───────────────────────────────────────────────────

        def _set_output_mode(self, mode: str) -> None:
            self._output_mode = mode
            auto_btn = self.query_one("#btn-auto", Button)
            custom_btn = self.query_one("#btn-custom", Button)
            output_input = self.query_one("#output-dir", Input)

            if mode == "auto":
                auto_btn.add_class("selected")
                custom_btn.remove_class("selected")
                output_input.disabled = True
                self._refresh_auto_output()
            else:
                auto_btn.remove_class("selected")
                custom_btn.add_class("selected")
                output_input.disabled = False
                output_input.focus()

        def _refresh_auto_output(self) -> None:
            if self._output_mode != "auto":
                return
            raw = self.query_one("#input-dir", Input).value.strip().strip('"')
            if not raw:
                return
            p = Path(raw)
            if p.exists() and p.is_dir():
                suggested = auto_output_path(p, self._fmt["tag"])
                self.query_one("#output-dir", Input).value = str(suggested)

        # ── event handlers ────────────────────────────────────────────────

        def action_convert(self) -> None:
            self._start_conversion()

        def on_input_submitted(self, event: Input.Submitted) -> None:
            self._start_conversion()

        def on_input_changed(self, event: Input.Changed) -> None:
            if event.input.id == "input-dir":
                self._refresh_auto_output()

        def on_select_changed(self, event: Select.Changed) -> None:
            if event.select.id == "format-select" and event.value != Select.BLANK:
                fmt = next((f for f in FORMATS if f["key"] == event.value), FORMATS[0])
                self._fmt = fmt
                bitrate_container = self.query_one("#bitrate-container")
                bitrate_select = self.query_one("#bitrate-select", Select)

                if fmt.get("bitrates"):
                    bitrate_select.set_options([(b, b) for b in fmt["bitrates"]])
                    bitrate_select.value = fmt["default_bitrate"]
                    self._bitrate = fmt["default_bitrate"]
                    bitrate_container.add_class("active")
                else:
                    self._bitrate = None
                    bitrate_container.remove_class("active")

                self._refresh_auto_output()

            elif event.select.id == "bitrate-select" and event.value != Select.BLANK:
                self._bitrate = str(event.value)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn-auto":
                self._set_output_mode("auto")
            elif event.button.id == "btn-custom":
                self._set_output_mode("custom")
            elif event.button.id == "convert-btn":
                self._start_conversion()

        # ── conversion ────────────────────────────────────────────────────

        def _start_conversion(self) -> None:
            if self._converting:
                return

            raw_input = self.query_one("#input-dir", Input).value.strip().strip('"')
            raw_output = self.query_one("#output-dir", Input).value.strip().strip('"')

            if not raw_input:
                self.notify("Please enter an input folder.", severity="error")
                return

            input_dir = Path(raw_input).resolve()
            if not input_dir.exists() or not input_dir.is_dir():
                self.notify("Input folder not found.", severity="error")
                return

            if not raw_output:
                self.notify("Please enter or auto-compute an output folder.", severity="error")
                return

            output_dir = Path(raw_output).resolve()

            try:
                subprocess.run(
                    ["ffmpeg", "-version"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                )
            except (FileNotFoundError, subprocess.CalledProcessError):
                self.notify("ffmpeg not found in PATH.", severity="error")
                return

            self._converting = True
            self._counts = {"OK": 0, "SKIP": 0, "ERROR": 0}
            self.query_one("#convert-btn", Button).disabled = True
            self.query_one("#log", RichLog).clear()
            self.query_one("#stats-line", Static).update("")

            self._do_convert(input_dir, output_dir, self._fmt, self._bitrate, self._num_workers)

        @work(thread=True)
        def _do_convert(
            self,
            input_dir: Path,
            output_dir: Path,
            fmt: dict,
            bitrate: str | None,
            num_workers: int,
        ) -> None:
            self.post_message(self.StatusUpdate("Scanning library..."))

            flac_files, _ = collect_files(input_dir)

            if not flac_files:
                self.post_message(self.StatusUpdate("No FLAC files found."))
                self.post_message(self.ConversionComplete({"OK": 0, "SKIP": 0, "ERROR": 0}))
                return

            output_dir.mkdir(parents=True, exist_ok=True)

            self.post_message(self.StatusUpdate(
                f"Found {len(flac_files)} file(s) — fetching cover art..."
            ))

            def on_art_status(msg: str) -> None:
                self.post_message(self.LogLine(msg, style="#a78bfa"))

            art_map = prepare_art_for_dirs(
                flac_files, input_dir, output_dir, on_status=on_art_status
            )

            tasks = [
                (src, mirror_path(src, input_dir, output_dir, fmt["ext"]), art_map.get(src.parent))
                for src in flac_files
            ]

            self.post_message(self.ProgressSetup(len(tasks)))

            counts = {"OK": 0, "SKIP": 0, "ERROR": 0}

            with ThreadPoolExecutor(max_workers=num_workers) as executor:
                futures = {
                    executor.submit(convert_file, src, dst, fmt["codec_args"], bitrate, art): src
                    for src, dst, art in tasks
                }
                for future in as_completed(futures):
                    name, status, detail = future.result()
                    counts[status] += 1
                    self.post_message(self.FileResult(name, status, detail))

            self.post_message(self.ConversionComplete(counts))

        # ── message handlers ──────────────────────────────────────────────

        def on_turner_app_status_update(self, event: "TurnerApp.StatusUpdate") -> None:
            self.query_one("#status-line", Static).update(event.text)

        def on_turner_app_log_line(self, event: "TurnerApp.LogLine") -> None:
            log = self.query_one("#log", RichLog)
            t = Text(f"  {event.text}", style=event.style) if event.style else Text(event.text)
            log.write(t)

        def on_turner_app_progress_setup(self, event: "TurnerApp.ProgressSetup") -> None:
            progress = self.query_one("#progress", ProgressBar)
            progress.display = True
            progress.total = event.total
            progress.progress = 0
            self.query_one("#status-line", Static).update(
                f"Converting {event.total} file(s)..."
            )

        def on_turner_app_file_result(self, event: "TurnerApp.FileResult") -> None:
            log = self.query_one("#log", RichLog)
            self._counts[event.status] += 1
            c = self._counts

            if event.status == "OK":
                log.write(Text.assemble(("  OK    ", "bold green"), (event.name, "#c9d1d9")))
            elif event.status == "SKIP":
                log.write(Text.assemble(("  SKIP  ", "bold yellow"), (event.name, "#6b7280")))
            elif event.status == "ERROR":
                log.write(Text.assemble(("  ERROR  ", "bold red"), (event.name, "#c9d1d9")))
                if event.detail:
                    for line in event.detail.strip().splitlines()[-2:]:
                        log.write(Text.assemble(("         ", ""), (line.strip(), "#ef4444")))

            self.query_one("#progress", ProgressBar).advance(1)
            self.query_one("#stats-line", Static).update(
                f"✓ {c['OK']}  ⊘ {c['SKIP']}  ✗ {c['ERROR']}"
            )

        def on_turner_app_conversion_complete(self, event: "TurnerApp.ConversionComplete") -> None:
            c = event.counts
            self.query_one("#status-line", Static).update(
                f"Done — {c['OK']} converted, {c['SKIP']} skipped, {c['ERROR']} errors."
            )
            self.query_one("#convert-btn", Button).disabled = False
            self._converting = False

            if c["ERROR"] == 0 and c["OK"] > 0:
                self.notify(f"Converted {c['OK']} file(s) successfully!", title="Done")
            elif c["ERROR"]:
                self.notify(
                    f"{c['ERROR']} error(s) — check the log.",
                    title="Errors",
                    severity="error",
                )

    TurnerApp(workers=workers).run()


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Turner — Convert a FLAC music library to a chosen audio format."
    )
    parser.add_argument("input_dir", type=Path, nargs="?")
    parser.add_argument("output_dir", type=Path, nargs="?")
    parser.add_argument("--format", choices=[f["key"] for f in FORMATS], default="alac")
    parser.add_argument("--bitrate", default=None, metavar="BITRATE")
    parser.add_argument("--workers", type=int, default=os.cpu_count(), metavar="N")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if args.input_dir and args.output_dir:
        fmt = next(f for f in FORMATS if f["key"] == args.format)
        bitrate = args.bitrate or fmt.get("default_bitrate")
        run(args.input_dir.resolve(), args.output_dir.resolve(), fmt, bitrate, args.workers)
    else:
        build_tui(args.workers)


if __name__ == "__main__":
    main()
