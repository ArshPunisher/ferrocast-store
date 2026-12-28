# Ferrocast Reels Resource Packs (S5a)

Builds and verifies the downloadable resource packs for the Ferrocast Reels editor.

## Layout

- `sources/*.json` — pinned source manifests per pack (`url` pinned to 40-char commit SHAs or deterministic `build.py` generators, SHA-256 hashes, verified licence IDs/URLs, authors).
- `build.py` — deterministic builder using Python 3 standard library + `ffmpeg` on `PATH`.
- `test_build.py` — verification suite for licences, plain paths, SHA-256 integrity, build repeatability, font `cmap` coverage, sound decoding & `-1 dBFS` peak ceiling, sticker/overlay alpha transparency, `.cube` LUT validation, and WebP previews.
- `REJECTED.md` — evaluated external sources/formats excluded for disallowed or unclear licences or compatibility issues.
- `cache/` — cached verified downloads and licence files.
- `out/` — built `<pack>-<version>.ferroreel` archives, `previews/<pack>.webp`, and `catalog.json`.

## Audio Format Choice

- **Short SFX (`sounds`, `essentials`):** Stored as canonical 44.1 kHz 16-bit mono PCM `.wav` files (normalized <= -1.5 dBFS). Short sound effects (< 3 s) stay compact in uncompressed PCM and decode sample-accurately with zero encoder priming padding across Safari, WKWebView, WebKitGTK, WebView2, `ffmpeg`, and Ferrocast's media sniffer.
- **Music loops (`music`, 10–60 s):** Stored as stereo 44.1 kHz 160 kbps AAC-LC `.m4a` (`-f ipod -movflags +faststart -fflags +bitexact`, peak <= -2.5 dBFS) matching `REELS.md` D23 (`media::to_m4a`). Uncompressed WAV at 10–60 s stereo (~5–10 MB per track) would blow past the 40 MB pack budget (~150–250 MB for 30 tracks), whereas M4A keeps a 30-track pack ~15–20 MB, is explicitly supported by `crates/engine/src/reels/packs.rs` (`m4a`) and `media.rs::sniff` (`ftypM4A`), plays natively in WebAudio (`decodeAudioData`) on macOS/Safari/WKWebView/Edge/Chrome and Linux WebKitGTK GStreamer, and decodes deterministically via `ffmpeg`.

## Canonical Groups & Tags

Every asset in every pack carries 3 to 8 lowercase `[a-z0-9-]+` tags where `tags[0]` is a canonical group chip shared across all packs of the same kind:

- `font`: `display`, `sans`, `serif`, `handwritten`, `mono`, `gaming`, `indian`
- `sound`: `whoosh`, `impact`, `ui`, `glitch`, `foley`, `jingle`, `ambience`, `music`
- `sticker`: `faces`, `hands`, `hearts`, `food`, `animals`, `sports`, `objects`, `symbols`, `shapes`
- `overlay`: `film`, `weather`, `particles`, `game`, `frames`, `energy`, `endscreen`
- `look`: `cinema`, `warm`, `cool`, `noir`, `vintage`, `pastel`, `neon`, `game`, `portrait`

## Usage

```bash
python3 build.py
python3 -m unittest test_build.py -v
```
