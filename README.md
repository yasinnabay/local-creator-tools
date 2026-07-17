# local-creator-tools

Three small, local-first servers for content creators. Everything runs on **your own machine**: your files never leave your Mac except for the specific cloud APIs you explicitly configure (transcription, LLM summaries), and those all have free tiers.

I built these for my own YouTube workflow and cleaned them up for anyone to use. No accounts, no telemetry, no Electron: each tool is a single-file Python stdlib server plus a single-file web UI.

| Tool | Port | What it does |
|------|------|--------------|
| **Downloader** | 8765 | Download video/audio from YouTube/Instagram/TikTok (yt-dlp) and transcribe locally with faster-whisper large-v3 |
| **Edit Assistant** | 8766 | Turn a voice track into a **time-coded edit plan**: which technique (b-roll, zoom, split-screen, quote overlay, map animation...) to apply at which second, with b-roll search terms and sound cues |
| **Radar** | 8767 | Follow every update in your field: topic-based RSS feeds **plus feed-less page watching** (sentence-level diffs on policy pages), with one-sentence AI summaries |

## Why local-first?

- **Privacy:** your downloads, voice recordings and reading habits stay on your machine.
- **Ownership:** plain JSON files on disk; delete or back up whatever you want.
- **Cost:** the only cloud calls are AssemblyAI (transcription, free tier) and NVIDIA's free hosted models (build.nvidia.com) for summaries/edit plans. Both optional depending on the tool.

## Security model

- All servers bind to `127.0.0.1` only; nothing is reachable from the network.
- Browser requests are checked against an origin allowlist (`localhost:8080` / `localhost:8788` by default; add your own in each tool's `config.json` under `"allowed_origins"`).
- Chrome's Private Network Access preflight is handled correctly.

## Quick start

Requirements: macOS (tested), Python 3.9+. Per tool:

### Downloader

```bash
# prerequisites
# yt-dlp:  https://github.com/yt-dlp/yt-dlp  (pipx/uv tool install yt-dlp)
# deno:    https://deno.land  (YouTube requires a JS runtime for some formats)
# ffmpeg:  any static build on PATH (for h264+aac merging; downloads work without it at reduced quality)
# whisper: ./install.sh whisper   (creates a venv with faster-whisper; model downloads ~3 GB on first run)

python3 downloader/server.py
```

Downloads land in `~/CreatorTools/downloads`. The API gives you progress, in-browser playback with Range support (`/media/<id>`), copyable transcripts (`/icerik/<id>`), and single/bulk delete.

### Edit Assistant

```bash
mkdir -p ~/.creator-tools/edit-assistant
cp edit-assistant/config.json.example ~/.creator-tools/edit-assistant/config.json
# put your AssemblyAI key (assemblyai.com, free tier) and
# NVIDIA API key (build.nvidia.com, free) into that config.json

python3 edit-assistant/server.py
```

Upload an audio/video file; you get back a sentence-by-sentence plan like:

```
[00:08.2 - 00:11.9]  "Last year 63 billion, this year 30."
  -> #3 split-screen comparison, green numbers
  b-roll search: "dollar chart year comparison"   sound: cash register + whoosh
```

The technique library (12 techniques + trigger rules baked into the system prompt) is fully editable in `server.py`.

### Radar

```bash
mkdir -p ~/.creator-tools/radar
cp radar/config.json.example ~/.creator-tools/radar/config.json   # optional: AI summaries
cp radar/kaynaklar.example.json ~/.creator-tools/radar/kaynaklar.json

python3 radar/server.py
```

Two source types per topic:
- `rss`: any RSS/Atom feed (a YouTube channel is `youtube.com/feeds/videos.xml?channel_id=...`)
- `sayfa` (page watch): for pages with no feed, e.g. platform policy pages. The server extracts visible text, diffs it sentence-by-sentence on change, and reports what was added/removed. Session-token noise is normalized away.

The example sources ship with YouTube's official blog, the Creator Insider channel and three YouTube policy pages that have no RSS: exactly the pages where monetization rules quietly change.

## Web UIs

Minimal single-file pages live in `ui/`. Serve them locally (same origin as the default allowlist):

```bash
cd ui && python3 -m http.server 8080
# then open http://localhost:8080/downloader.html  (or edit-assistant.html / radar.html)
```

## Autostart (optional)

```bash
./install.sh downloader --autostart     # writes a LaunchAgent so the server starts at login
./install.sh edit-assistant --autostart
./install.sh radar --autostart
```

## Notes and roadmap

- The codebase started life in Turkish (it powered my own Turkish-language dashboard); user-facing strings and JSON field names are being anglicized gradually. The READMEs and UIs are English.
- Roadmap: silence-cut pass for vlog footage (ffmpeg), configurable edit-style libraries as separate files, i18n of API field names.

Issues and PRs welcome. MIT licensed.
