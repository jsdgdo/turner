# Turner

Turner converts FLAC music libraries to other audio formats while preserving metadata and cover art. Built for getting lossless music onto an iPod, it supports any output format ffmpeg can produce.

## Features

- Converts FLAC files to ALAC, MP3, AAC, Opus, OGG, WAV, or AIFF
- Embeds cover art directly into output files (required for iPod display)
- Fetches missing cover art automatically from the iTunes catalog
- Mirrors your library's folder structure into the output directory
- Parallel conversion using all CPU cores
- Skips already-converted files for safe incremental runs
- Interactive TUI with live progress, or scriptable via CLI arguments

## Requirements

- Python 3.10+
- [ffmpeg](https://ffmpeg.org/download.html) in your PATH
- `pip install -r requirements.txt`

## Usage

### TUI (interactive)

```
turner
```

Launches a full-screen interface. Paste your input folder, pick a format, choose Auto or Custom output path, and press **Convert** or **Ctrl+S**.

### CLI

```
python turner.py <input_dir> <output_dir> [--format alac] [--bitrate 320k] [--workers 8]
```

| Option | Default | Description |
|---|---|---|
| `--format` | `alac` | Output format: `alac`, `mp3`, `aac`, `opus`, `ogg`, `wav`, `aiff` |
| `--bitrate` | format default | Bitrate for lossy formats, e.g. `320k`, `192k` |
| `--workers` | CPU count | Number of parallel conversion workers |

## Output formats

| Format | Type | Best for |
|---|---|---|
| ALAC | Lossless | iPod, iPhone, Apple ecosystem |
| MP3 | Lossy | Universal compatibility |
| AAC | Lossy | Apple devices, good quality/size ratio |
| Opus | Lossy | Best quality at low bitrates |
| OGG | Lossy | Open source players |
| WAV | Lossless | Uncompressed, studio use |
| AIFF | Lossless | Uncompressed, Apple uncompressed |
