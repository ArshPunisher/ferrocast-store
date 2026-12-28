# Ferrocast Reels Resource Packs (S5a)

Builds and verifies the downloadable resource packs for the Ferrocast Reels editor.

## Layout

- `sources/*.json` — pinned source manifests per pack (`url` pinned to 40-char commit SHAs or deterministic `build.py` generators, SHA-256 hashes, verified licence IDs/URLs, authors).
- `build.py` — deterministic builder using Python 3 standard library + `ffmpeg` on `PATH`.
- `test_build.py` — verification suite for licences, plain paths, SHA-256 integrity, build repeatability, font `cmap` coverage, sound decoding & `-1 dBFS` peak ceiling, sticker/overlay alpha transparency, `.cube` LUT validation, and WebP previews.
- `REJECTED.md` — evaluated external sources/formats excluded for disallowed or unclear licences or compatibility issues.
- `cache/` — cached verified downloads and licence files.
- `out/` — built `<pack>-<version>.ferropack` archives, `previews/<pack>.webp`, and `catalog.json`.

## Audio Format Choice

Sound assets are stored as canonical 44.1 kHz 16-bit mono PCM `.wav` files (normalized <= -1.5 dBFS). OGG Vorbis support varies across Safari and WebKit versions, and M4A/AAC introduces encoder priming padding and GStreamer plugin differences on Linux WebKitGTK, whereas PCM WAV decodes identically and sample-accurately in Safari, WKWebView, WebKitGTK, WebView2, `ffmpeg`, and Ferrocast's media sniffer.

## Usage

```bash
python3 build.py
python3 -m unittest test_build.py -v
```
