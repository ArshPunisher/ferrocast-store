#!/usr/bin/env python3
"""Deterministic resource pack builder for Ferrocast Reels.

Uses only the Python 3 standard library plus `ffmpeg` on PATH.
Reads `sources/<pack>.json`, verifies pinned downloads and licences in `cache/`,
generates procedural sounds/stickers/overlays/LUTs, writes deterministic
`out/<pack>-<version>.ferroreel` zip archives, `out/previews/<pack>.webp`,
and `out/catalog.json`.
"""

from __future__ import annotations

import argparse
import array
import collections
import hashlib
import heapq
import io
import json
import math
import os
import pathlib
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
import zlib
from typing import Any

BASE_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_SOURCES = BASE_DIR / "sources"
DEFAULT_CACHE = BASE_DIR / "cache"
DEFAULT_OUT = BASE_DIR / "out"

ALLOWED_LICENCES = frozenset({
    "CC0-1.0",
    "OFL-1.1",
    "MIT",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
})

PACK_ORDER = [
    "essentials",
    "fonts-latin",
    "fonts-india",
    "sounds",
    "music",
    "stickers",
    "stickers-animated",
    "overlays",
    "overlays-2",
    "looks",
]

MAX_OVERLAY_BYTES = 3 * 1024 * 1024
MAX_OVERLAY_SIDE = 8192
MAX_OVERLAY_PIXELS = 40_000_000
MAX_PACK_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_BYTES = 40 * 1024 * 1024
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_ASSETS_PER_PACK = 2000
MAX_ESSENTIALS_BYTES = 12 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_NAME_CHARS = 128
MAX_NAME_BYTES = 200
WINDOWS_DEVICE_NAMES = frozenset({"CON", "PRN", "AUX", "NUL"})
WINDOWS_NUMBERED_PREFIXES = ("COM", "LPT")
ALLOWED_AUDIO_EXTS = frozenset({"aac", "flac", "m4a", "mp3", "ogg", "wav"})
ALLOWED_IMAGE_EXTS = frozenset({"jpeg", "jpg", "png", "webp"})
ALLOWED_FONT_EXTS = frozenset({"otf", "ttf"})
AUDIO_SAMPLE_RATE = 44100
MAX_PEAK_DBFS = -1.0
TARGET_PEAK_DBFS = -1.5
TARGET_PEAK_INT = int(32767 * (10.0 ** (TARGET_PEAK_DBFS / 20.0)))  # 27570
MUSIC_TARGET_PEAK_DBFS = -3.5
MUSIC_TARGET_PEAK_INT = int(32767 * (10.0 ** (MUSIC_TARGET_PEAK_DBFS / 20.0)))

CANONICAL_GROUPS: dict[str, frozenset[str]] = {
    "font": frozenset({"display", "sans", "serif", "handwritten", "mono", "gaming", "indian"}),
    "sound": frozenset({"whoosh", "impact", "ui", "glitch", "foley", "jingle", "ambience", "music"}),
    "sticker": frozenset({"faces", "hands", "hearts", "food", "animals", "sports", "objects", "symbols", "shapes"}),
    "overlay": frozenset({"film", "weather", "particles", "game", "frames", "energy", "endscreen"}),
    "look": frozenset({"cinema", "warm", "cool", "noir", "vintage", "pastel", "neon", "game", "portrait"}),
}

TAG_RE = re.compile(r"^[a-z0-9-]+$")
PLAIN_PATH_RE = re.compile(r"^[A-Za-z0-9 _.-]+(?:/[A-Za-z0-9 _.-]+){0,3}$")
PINNED_GITHUB_RAW_RE = re.compile(
    r"^https://raw\.githubusercontent\.com/[^/]+/[^/]+/[0-9a-f]{40}/.+"
)
PINNED_GITHUB_MEDIA_RE = re.compile(
    r"^https://media\.githubusercontent\.com/media/[^/]+/[^/]+/[0-9a-f]{40}/.+"
)

FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)

CC0_TEXT = (
    "Creative Commons Zero v1.0 Universal (CC0 1.0)\n"
    "Public Domain Dedication — https://creativecommons.org/publicdomain/zero/1.0/\n\n"
    "The person who associated a work with this deed has dedicated the work to the public\n"
    "domain by waiving all of his or her rights to the work worldwide under copyright law,\n"
    "including all related and neighboring rights, to the extent allowed by law.\n"
    "You can copy, modify, distribute and perform the work, even for commercial purposes,\n"
    "all without asking permission.\n"
)

SCRIPT_SAMPLES: dict[str, str] = {
    "latin": "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "devanagari": "अआइईउऊएऐओऔकखगघचछजझटठडढणतथदधनपफबभमयरलवशषसह",
    "gurmukhi": "ਅਆਇਈਉਊਏਐਓਔਕਖਗਘਚਛਜਝਟਠਡਢਣਤਥਦਧਨਪਫਬਭਮਯਰਲਵਸਹ",
    "tamil": "அஆஇஈஉஊஎஏஐஒஓஔகஙசஞடணதநபமயரலவழளறன",
    "telugu": "అఆఇఈఉఊఎఏఐఒఓఔకఖగఘచఛజఝటఠడఢణతథదధనపఫబభమయరలవశషసహ",
    "bengali": "অআইঈউঊএঐওঔকখগঘচছজঝটঠডঢণতথদধনপফবভমযরলশষসহ",
    "gujarati": "અઆઇઈઉઊએઐઓઔકખગઘચછજઝટઠડઢણતથદધનપફબભમયરલવશષસહ",
    "kannada": "ಅಆಇಈಉಊಎಏಐಒಓಔಕಖಗಘಚಛಜಝಟಠಡಢಣತಥದಧನಪಫಬಭಮಯರಲವಶಷಸಹ",
    "malayalam": "അആഇഈഉഊഎഏഐഒഓഔകഖഗഘചഛജഞടഠഡഢണതഥദധനപഫബഭമയരലവശഷസഹ",
}


class BuildError(Exception):
    """Raised when validation, download, verification, or build fails."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def find_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise BuildError("ffmpeg was not found on PATH")
    return path


def find_ffprobe() -> str:
    path = shutil.which("ffprobe")
    if not path:
        raise BuildError("ffprobe was not found on PATH")
    return path


def validate_plain_segment(segment: str) -> None:
    """Enforce `crates/engine/src/clips/mod.rs::plain_name` rules."""
    if not segment:
        raise BuildError("empty path segment")
    if len(segment) > MAX_NAME_CHARS or len(segment.encode("utf-8")) > MAX_NAME_BYTES:
        raise BuildError(f"path segment exceeds max length: {segment!r}")
    if segment.startswith((" ", ".")) or segment.endswith((" ", ".")):
        raise BuildError(f"invalid leading/trailing space or dot in {segment!r}")
    if any(ch in segment for ch in '/\\:*?"<>|') or ".." in segment:
        raise BuildError(f"disallowed path character in {segment!r}")
    if any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in segment):
        raise BuildError(f"control character in {segment!r}")
    stem = segment.split(".")[0].rstrip(" ").upper()
    is_numbered_device = (
        len(stem) == 4
        and stem[:3] in WINDOWS_NUMBERED_PREFIXES
        and stem[3] in "123456789\u00b9\u00b2\u00b3"
    )
    if stem in WINDOWS_DEVICE_NAMES or is_numbered_device:
        raise BuildError(f"reserved Windows device name: {segment!r}")


def validate_asset_path(rel_path: str) -> None:
    """Validate path against both strict plain characters and `packs.rs::inside`."""
    if not rel_path or ".." in rel_path or "\\" in rel_path or ":" in rel_path:
        raise BuildError(f"unsafe asset path: {rel_path!r}")
    if not PLAIN_PATH_RE.match(rel_path):
        raise BuildError(f"asset path must contain plain characters only: {rel_path!r}")
    parts = rel_path.split("/")
    if len(parts) > 4:
        raise BuildError(f"asset path exceeds 4 segments: {rel_path!r}")
    for part in parts:
        validate_plain_segment(part)
    if rel_path.lower() == "pack.json":
        raise BuildError("asset path cannot be 'pack.json'")


def validate_pack_asset_contract(entry: dict[str, Any], file_bytes: bytes | None = None) -> None:
    """Validate a `pack.json` asset entry against `crates/engine/src/reels/packs.rs`."""
    path = entry["path"]
    validate_asset_path(path)
    kind = entry["kind"]
    title = entry.get("title")
    if not isinstance(title, str) or not (1 <= len(title.strip()) <= MAX_NAME_CHARS):
        raise BuildError(f"{path}: invalid title {title!r}")
    tags = entry.get("tags")
    if not isinstance(tags, list) or not (3 <= len(tags) <= 8):
        raise BuildError(f"{path}: expected 3 to 8 tags, got {tags!r}")
    if any(not isinstance(t, str) or not TAG_RE.fullmatch(t) for t in tags):
        raise BuildError(f"{path}: tags must be lowercase ASCII [a-z0-9-]+, got {tags!r}")
    if len(set(tags)) != len(tags):
        raise BuildError(f"{path}: duplicate tags in {tags!r}")
    groups = CANONICAL_GROUPS.get(kind)
    if not groups or tags[0] not in groups:
        raise BuildError(f"{path}: tags[0] ({tags[0]!r}) must be a canonical {kind} group")
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if kind == "font":
        if ext not in ALLOWED_FONT_EXTS:
            raise BuildError(f"{path}: font extension must be ttf/otf, got {ext!r}")
        if not entry.get("family"):
            raise BuildError(f"{path}: font missing 'family'")
        upem = int(entry.get("units_per_em") or 0)
        wa = int(entry.get("win_ascent") or 0)
        wd = int(entry.get("win_descent") or 0)
        if upem <= 0 or (wa + wd) <= 0:
            raise BuildError(f"{path}: invalid font metrics upem={upem} wa={wa} wd={wd}")
        if not entry.get("scripts"):
            raise BuildError(f"{path}: font missing 'scripts'")
    elif kind == "look":
        if ext != "cube":
            raise BuildError(f"{path}: look extension must be cube, got {ext!r}")
    elif kind == "sound":
        if ext not in ALLOWED_AUDIO_EXTS:
            raise BuildError(f"{path}: disallowed sound extension {ext!r}")
    elif kind in ("sticker", "overlay"):
        if ext not in ALLOWED_IMAGE_EXTS:
            raise BuildError(f"{path}: disallowed image extension {ext!r} (no APNG/SVG)")
        w = int(entry.get("w") or 0)
        h = int(entry.get("h") or 0)
        if w <= 0 or h <= 0:
            raise BuildError(f"{path}: missing image dimensions")
        sprite = entry.get("sprite")
        if sprite is not None:
            frames = int(sprite.get("frames") or 0)
            cols = int(sprite.get("cols") or 0)
            fps = float(sprite.get("fps") or 0.0)
            if frames < 2 or cols < 1 or fps <= 0.0:
                raise BuildError(f"{path}: invalid sprite metadata {sprite!r}")
            rows = (frames + cols - 1) // cols
            sheet_w, sheet_h = cols * w, rows * h
            if max(sheet_w, sheet_h) > MAX_OVERLAY_SIDE:
                raise BuildError(f"{path}: sprite sheet {sheet_w}x{sheet_h} exceeds {MAX_OVERLAY_SIDE}")
            if sheet_w * sheet_h > MAX_OVERLAY_PIXELS:
                raise BuildError(f"{path}: sprite sheet pixels exceed {MAX_OVERLAY_PIXELS}")
            if file_bytes is not None:
                aw, ah = image_dimensions(file_bytes)
                if (aw, ah) != (sheet_w, sheet_h):
                    raise BuildError(
                        f"{path}: sprite sheet size {aw}x{ah} != cols*w ({sheet_w}) by rows*h ({sheet_h})"
                    )
        elif file_bytes is not None:
            aw, ah = image_dimensions(file_bytes)
            if (aw, ah) != (w, h):
                raise BuildError(f"{path}: image size {aw}x{ah} != metadata {w}x{h}")
    else:
        raise BuildError(f"{path}: unknown kind {kind!r}")


def validate_pinned_url(url: str) -> None:
    if not url or not url.startswith("https://"):
        raise BuildError(f"external URL must use https://: {url!r}")
    lower = url.lower()
    if any(bad in lower for bad in ("/main/", "/master/", "/heads/", "expires=")):
        raise BuildError(f"URL is not pinned to a commit or fixed version: {url}")
    if url.startswith("https://raw.githubusercontent.com/") and not PINNED_GITHUB_RAW_RE.match(url):
        raise BuildError(f"GitHub raw URL must pin a 40-char commit SHA: {url}")
    if url.startswith("https://media.githubusercontent.com/") and not PINNED_GITHUB_MEDIA_RE.match(url):
        raise BuildError(f"GitHub media URL must pin a 40-char commit SHA: {url}")


def _run_ffmpeg(cmd: list[str], input_bytes: bytes, label: str, cwd: str | None = None) -> bytes:
    proc = subprocess.run(cmd, input=input_bytes, cwd=cwd, capture_output=True, check=False)
    if proc.returncode != 0:
        raise BuildError(f"{label}: {proc.stderr.decode(errors='replace')[:200]}")
    return proc.stdout


# ---------------------------------------------------------------------------
# Pure-Python PNG & Lossless WebP (VP8L) encoders
# ---------------------------------------------------------------------------


def encode_png_rgba(rgba: bytes, width: int, height: int) -> bytes:
    """Encode raw RGBA bytes into a deterministic PNG image."""
    if len(rgba) != width * height * 4:
        raise BuildError("PNG buffer size mismatch")

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    stride = width * 4
    # Use Sub filter (type 1) per scanline for clean compression and determinism
    raw_lines = bytearray()
    for y in range(height):
        row = rgba[y * stride : (y + 1) * stride]
        raw_lines.append(1)  # filter type 1: Sub
        raw_lines.extend(row[:4])
        for i in range(4, stride):
            raw_lines.append((row[i] - row[i - 4]) & 0xFF)
    compressed = zlib.compress(bytes(raw_lines), level=6)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", compressed)
        + chunk(b"IEND", b"")
    )


def encode_webp_vp8l(rgba: bytes, width: int, height: int) -> bytes:
    """Encode raw RGBA bytes into RFC 9649 lossless WebP (VP8L) using pure stdlib."""
    if len(rgba) != width * height * 4:
        raise BuildError("WebP buffer size mismatch")

    buf = bytearray()
    acc = 0
    acc_bits = 0

    def put(val: int, nbits: int) -> None:
        nonlocal acc, acc_bits
        acc |= (val & ((1 << nbits) - 1)) << acc_bits
        acc_bits += nbits
        while acc_bits >= 8:
            buf.append(acc & 0xFF)
            acc >>= 8
            acc_bits -= 8

    def rev(code: int, nbits: int) -> int:
        out = 0
        for _ in range(nbits):
            out = (out << 1) | (code & 1)
            code >>= 1
        return out

    def limited_lengths(freqs: list[int], max_len: int) -> list[int]:
        used = [(f, i) for i, f in enumerate(freqs) if f > 0]
        if len(used) <= 1:
            lengths = [0] * len(freqs)
            if used:
                lengths[used[0][1]] = 1
            return lengths
        scale = 1
        while True:
            heap = [(max(1, f // scale), idx) for f, idx in used]
            heapq.heapify(heap)
            next_id = len(freqs)
            children: dict[int, tuple[int, int]] = {}
            while len(heap) > 1:
                f1, n1 = heapq.heappop(heap)
                f2, n2 = heapq.heappop(heap)
                children[next_id] = (n1, n2)
                heapq.heappush(heap, (f1 + f2, next_id))
                next_id += 1
            lengths = [0] * len(freqs)
            stack = [(heap[0][1], 0)]
            max_d = 0
            while stack:
                node, depth = stack.pop()
                if node in children:
                    left, right = children[node]
                    stack.append((left, depth + 1))
                    stack.append((right, depth + 1))
                else:
                    lengths[node] = depth
                    if depth > max_d:
                        max_d = depth
            if max_d <= max_len:
                return lengths
            scale *= 2

    def canonical_codes(lengths: list[int]) -> list[int]:
        max_l = max(lengths) if lengths else 0
        bl_count = [0] * (max_l + 1)
        for ln in lengths:
            if ln > 0:
                bl_count[ln] += 1
        next_code = [0] * (max_l + 1)
        code = 0
        for b in range(1, max_l + 1):
            code = (code + bl_count[b - 1]) << 1
            next_code[b] = code
        codes = [0] * len(lengths)
        for sym, ln in enumerate(lengths):
            if ln > 0:
                codes[sym] = rev(next_code[ln], ln)
                next_code[ln] += 1
        return codes

    def write_prefix_code(freqs: list[int]) -> dict[int, tuple[int, int]]:
        used = [i for i, f in enumerate(freqs) if f > 0]
        if len(used) <= 1:
            s0 = used[0] if used else 0
            put(1, 1)
            put(0, 1)
            if s0 <= 1:
                put(0, 1)
                put(s0, 1)
            else:
                put(1, 1)
                put(s0, 8)
            return {s0: (0, 0)}
        if len(used) == 2 and max(used) < 256:
            s0, s1 = used[0], used[1]
            put(1, 1)
            put(1, 1)
            if s0 <= 1:
                put(0, 1)
                put(s0, 1)
            else:
                put(1, 1)
                put(s0, 8)
            put(s1, 8)
            return {s0: (0, 1), s1: (1, 1)}

        lengths = limited_lengths(freqs, 15)
        codes = canonical_codes(lengths)
        rle: list[tuple[int, int]] = []
        idx = 0
        while idx < len(lengths):
            ln = lengths[idx]
            if ln == 0:
                run = 1
                while idx + run < len(lengths) and lengths[idx + run] == 0 and run < 138:
                    run += 1
                if run >= 11:
                    rle.append((18, run - 11))
                    idx += run
                    continue
                if run >= 3:
                    rle.append((17, run - 3))
                    idx += run
                    continue
            rle.append((ln, 0))
            idx += 1
        cl_freqs = [0] * 19
        for sym, _ in rle:
            cl_freqs[sym] += 1
        cl_lengths = limited_lengths(cl_freqs, 7)
        nz_cl = [i for i, ln in enumerate(cl_lengths) if ln > 0]
        cl_codes = canonical_codes(cl_lengths)
        # RFC 9649 code-length order (16 sits between 5 and 6)
        order = [17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
        num_cl = 19
        while num_cl > 4 and cl_lengths[order[num_cl - 1]] == 0:
            num_cl -= 1
        put(0, 1)
        put(num_cl - 4, 4)
        for k in range(num_cl):
            put(cl_lengths[order[k]], 3)
        put(0, 1)
        single_cl = len(nz_cl) == 1
        for sym, extra in rle:
            if not single_cl:
                put(cl_codes[sym], cl_lengths[sym])
            if sym == 17:
                put(extra, 3)
            elif sym == 18:
                put(extra, 7)
        return {sym: (codes[sym], lengths[sym]) for sym in range(len(freqs)) if lengths[sym] > 0}

    def encode_length(length: int) -> tuple[int, int, int]:
        if length <= 4:
            return length - 1, 0, 0
        n = (length - 1).bit_length() - 2
        hi = (length - 1) >> n
        code = 2 * n + hi
        base = (hi << n) + 1
        return code, length - base, n

    has_alpha = any(rgba[i + 3] != 255 for i in range(0, len(rgba), 4))
    put(0x2F, 8)
    put(width - 1, 14)
    put(height - 1, 14)
    put(1 if has_alpha else 0, 1)
    put(0, 3)
    put(1, 1)
    put(2, 2)  # SUBTRACT_GREEN transform
    put(0, 1)
    put(0, 1)
    put(0, 1)

    n_pix = width * height
    tokens: list[tuple[int, ...]] = []
    gf = [0] * 280
    rf = [0] * 256
    bf = [0] * 256
    af = [0] * 256
    df = [0] * 40
    p = 0
    while p < n_pix:
        if p > 0 and rgba[p * 4 : p * 4 + 4] == rgba[(p - 1) * 4 : (p - 1) * 4 + 4]:
            run = 1
            ref = rgba[p * 4 : p * 4 + 4]
            limit = min(4096, n_pix - p)
            while run < limit and rgba[(p + run) * 4 : (p + run) * 4 + 4] == ref:
                run += 1
            if run >= 2:
                lc, lex, lnb = encode_length(run)
                sym = 256 + lc
                gf[sym] += 1
                df[1] += 1  # code 1 = (1, 0) left neighbor
                tokens.append((1, sym, lex, lnb))
                p += run
                continue
        off = p * 4
        r, g, b, a = rgba[off], rgba[off + 1], rgba[off + 2], rgba[off + 3]
        r = (r - g) & 0xFF
        b = (b - g) & 0xFF
        gf[g] += 1
        rf[r] += 1
        bf[b] += 1
        af[a] += 1
        tokens.append((0, g, r, b, a))
        p += 1

    gt = write_prefix_code(gf)
    rt = write_prefix_code(rf)
    bt = write_prefix_code(bf)
    at = write_prefix_code(af)
    dt = write_prefix_code(df)

    for tok in tokens:
        if tok[0] == 1:
            _, sym, lex, lnb = tok
            c, l = gt[sym]
            if l:
                put(c, l)
            if lnb:
                put(lex, lnb)
            dc, dl = dt[1]
            if dl:
                put(dc, dl)
        else:
            _, g, r, b, a = tok
            for tbl, sym in ((gt, g), (rt, r), (bt, b), (at, a)):
                c, l = tbl[sym]
                if l:
                    put(c, l)

    if acc_bits > 0:
        buf.append(acc & 0xFF)
    payload = bytes(buf)
    pad = b"\x00" if len(payload) % 2 else b""
    riff_size = 4 + 8 + len(payload) + len(pad)
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WEBP"
        + b"VP8L"
        + struct.pack("<I", len(payload))
        + payload
        + pad
    )


# ---------------------------------------------------------------------------
# Pure-Python TrueType SFNT parser & glyph rasterizer
# ---------------------------------------------------------------------------


def parse_sfnt_tables(ttf: bytes) -> dict[str, bytes]:
    if len(ttf) < 12:
        raise BuildError("font file truncated")
    sf = ttf[:4]
    if sf not in (b"\x00\x01\x00\x00", b"OTTO"):
        raise BuildError(f"unsupported SFNT version: {sf!r}")
    num_tables = struct.unpack(">H", ttf[4:6])[0]
    if len(ttf) < 12 + num_tables * 16:
        raise BuildError("font table directory truncated")
    tables: dict[str, bytes] = {}
    for i in range(num_tables):
        off = 12 + i * 16
        tag = ttf[off : off + 4].decode("latin1")
        t_off, t_len = struct.unpack(">II", ttf[off + 8 : off + 16])
        if t_off + t_len > len(ttf):
            raise BuildError(f"font table {tag!r} out of bounds")
        tables[tag] = ttf[t_off : t_off + t_len]
    return tables


def parse_ttf_cmap(ttf: bytes) -> dict[int, int]:
    """Return mapping of Unicode codepoint -> glyph ID from a TTF/OTF cmap table."""
    tables = parse_sfnt_tables(ttf)
    if "cmap" not in tables:
        raise BuildError("font missing cmap table")
    cmap = tables["cmap"]
    if len(cmap) < 4:
        raise BuildError("cmap table too small")
    n_sub = struct.unpack(">H", cmap[2:4])[0]
    cp_to_gid: dict[int, int] = {}
    for i in range(n_sub):
        plat, enc, sub_off = struct.unpack(">HHI", cmap[4 + i * 8 : 12 + i * 8])
        if not (plat == 0 or (plat == 3 and enc in (1, 10))):
            continue
        if sub_off + 4 > len(cmap):
            continue
        fmt = struct.unpack(">H", cmap[sub_off : sub_off + 2])[0]
        if fmt == 4:
            seg_count = struct.unpack(">H", cmap[sub_off + 6 : sub_off + 8])[0] // 2
            end_base = sub_off + 14
            start_base = end_base + seg_count * 2 + 2
            delta_base = start_base + seg_count * 2
            range_base = delta_base + seg_count * 2
            for s in range(seg_count):
                end_c = struct.unpack(">H", cmap[end_base + s * 2 : end_base + s * 2 + 2])[0]
                start_c = struct.unpack(">H", cmap[start_base + s * 2 : start_base + s * 2 + 2])[0]
                id_delta = struct.unpack(">h", cmap[delta_base + s * 2 : delta_base + s * 2 + 2])[0]
                id_range_off = struct.unpack(">H", cmap[range_base + s * 2 : range_base + s * 2 + 2])[0]
                if start_c == 0xFFFF:
                    continue
                for cp in range(start_c, end_c + 1):
                    if id_range_off == 0:
                        gid = (cp + id_delta) & 0xFFFF
                    else:
                        addr = range_base + s * 2 + id_range_off + (cp - start_c) * 2
                        if addr + 2 > len(cmap):
                            continue
                        gid = struct.unpack(">H", cmap[addr : addr + 2])[0]
                        if gid != 0:
                            gid = (gid + id_delta) & 0xFFFF
                    if gid != 0:
                        cp_to_gid.setdefault(cp, gid)
        elif fmt == 12:
            n_groups = struct.unpack(">I", cmap[sub_off + 12 : sub_off + 16])[0]
            for g in range(n_groups):
                go = sub_off + 16 + g * 12
                if go + 12 > len(cmap):
                    break
                sc, ec, sg = struct.unpack(">III", cmap[go : go + 12])
                if sg == 0:
                    continue
                for offset, cp in enumerate(range(sc, min(ec + 1, 0x110000))):
                    cp_to_gid[cp] = sg + offset
        elif fmt == 0 and sub_off + 262 <= len(cmap):
            for cp in range(256):
                gid = cmap[sub_off + 6 + cp]
                if gid:
                    cp_to_gid.setdefault(cp, gid)
    if not cp_to_gid:
        raise BuildError("cmap table contains no Unicode mappings")
    return cp_to_gid


def parse_font_metadata(ttf: bytes) -> dict[str, Any]:
    """Extract SFNT metrics, libass/browser-matched family name, and cmap scripts."""
    tables = parse_sfnt_tables(ttf)
    if "head" not in tables or "OS/2" not in tables or "name" not in tables:
        raise BuildError("font missing required head, OS/2, or name table")

    head = tables["head"]
    os2 = tables["OS/2"]
    if len(head) < 20 or len(os2) < 78:
        raise BuildError("font head or OS/2 table truncated")

    units_per_em = struct.unpack(">H", head[18:20])[0]
    us_weight = struct.unpack(">H", os2[4:6])[0]
    win_ascent, win_descent = struct.unpack(">HH", os2[74:78])
    if units_per_em <= 0 or (win_ascent + win_descent) <= 0:
        raise BuildError(f"invalid font metrics: upem={units_per_em} wa={win_ascent} wd={win_descent}")

    name_tbl = tables["name"]
    if len(name_tbl) < 6:
        raise BuildError("name table truncated")
    _fmt, count, str_off = struct.unpack(">3H", name_tbl[:6])
    names: dict[int, tuple[int, str]] = {}
    all_name_strings: list[tuple[int, str]] = []
    for i in range(count):
        rec_off = 6 + i * 12
        if rec_off + 12 > len(name_tbl):
            break
        plat, enc, lang, nid, length, offset = struct.unpack(">6H", name_tbl[rec_off : rec_off + 12])
        raw = name_tbl[str_off + offset : str_off + offset + length]
        if plat in (0, 3):
            val = raw.decode("utf-16-be", errors="replace").strip()
        elif plat == 1 and enc == 0:
            val = raw.decode("mac_roman", errors="replace").strip()
        else:
            continue
        if not val:
            continue
        all_name_strings.append((nid, val))
        prio = 0 if (plat == 3 and lang == 0x0409) else (1 if plat == 3 else (2 if plat == 0 else 3))
        if nid not in names or prio < names[nid][0]:
            names[nid] = (prio, val)

    n = {k: v[1] for k, v in names.items()}
    # Typographic family (id 16) matches fontdb/ferrocore, libass CoreText/Fontconfig/DirectWrite,
    # and CSS family matching; id 1 is used when id 16 is absent.
    family = n.get(16) or n.get(1)
    if not family:
        raise BuildError("font missing family name in SFNT name table")

    cmap = parse_ttf_cmap(ttf)
    scripts = [sc for sc, sample in SCRIPT_SAMPLES.items() if all(ord(ch) in cmap for ch in sample)]

    var_hits = [
        f"id{nid}={val!r}"
        for nid, val in all_name_strings
        if nid == 25 or (nid in (1, 2, 4, 6, 16, 17) and any(tok in val.lower() for tok in ("variable", "[wght]", "[opsz]", "[wdth]")))
    ]
    return {
        "family": family,
        "units_per_em": units_per_em,
        "win_ascent": win_ascent,
        "win_descent": win_descent,
        "weight": us_weight,
        "scripts": scripts,
        "id1": n.get(1, ""),
        "id2": n.get(2, ""),
        "id16": n.get(16, ""),
        "id17": n.get(17, ""),
        "id25": n.get(25, ""),
        "has_fvar": "fvar" in tables,
        "has_stat": "STAT" in tables,
        "var_hits": var_hits,
    }


def _glyph_contours(tables: dict[str, bytes], gid: int, depth: int = 0) -> list[list[tuple[float, float]]]:
    """Decode quadratic TrueType contours from `glyf` into polyline rings."""
    if depth > 4 or "glyf" not in tables or "loca" not in tables or "head" not in tables:
        return []
    head = tables["head"]
    loca = tables["loca"]
    glyf = tables["glyf"]
    index_to_loc = struct.unpack(">h", head[50:52])[0]
    if index_to_loc == 0:
        if (gid + 1) * 2 + 2 > len(loca):
            return []
        g_off = struct.unpack(">H", loca[gid * 2 : gid * 2 + 2])[0] * 2
        g_end = struct.unpack(">H", loca[gid * 2 + 2 : gid * 2 + 4])[0] * 2
    else:
        if (gid + 1) * 4 + 4 > len(loca):
            return []
        g_off = struct.unpack(">I", loca[gid * 4 : gid * 4 + 4])[0]
        g_end = struct.unpack(">I", loca[gid * 4 + 4 : gid * 4 + 8])[0]
    if g_end <= g_off or g_end > len(glyf):
        return []
    data = glyf[g_off:g_end]
    if len(data) < 10:
        return []
    n_contours = struct.unpack(">h", data[0:2])[0]
    if n_contours == 0:
        return []
    if n_contours < 0:
        # Compound glyph
        pos = 10
        out: list[list[tuple[float, float]]] = []
        while pos + 4 <= len(data):
            flags, comp_gid = struct.unpack(">HH", data[pos : pos + 4])
            pos += 4
            if flags & 0x0001:  # ARG_1_AND_2_ARE_WORDS
                dx, dy = struct.unpack(">hh", data[pos : pos + 4])
                pos += 4
            else:
                dx, dy = struct.unpack(">bb", data[pos : pos + 2])
                pos += 2
            a, b, c, d = 1.0, 0.0, 0.0, 1.0
            if flags & 0x0008:  # WE_HAVE_A_SCALE
                s = struct.unpack(">h", data[pos : pos + 2])[0] / 16384.0
                a = d = s
                pos += 2
            elif flags & 0x0040:  # WE_HAVE_AN_X_AND_Y_SCALE
                sx, sy = struct.unpack(">hh", data[pos : pos + 4])
                a, d = sx / 16384.0, sy / 16384.0
                pos += 4
            elif flags & 0x0080:  # WE_HAVE_A_TWO_BY_TWO
                m0, m1, m2, m3 = struct.unpack(">hhhh", data[pos : pos + 8])
                a, b, c, d = m0 / 16384.0, m1 / 16384.0, m2 / 16384.0, m3 / 16384.0
                pos += 8
            if not (flags & 0x0002):
                dx = dy = 0
            for ring in _glyph_contours(tables, comp_gid, depth + 1):
                out.append([(a * x + c * y + dx, b * x + d * y + dy) for x, y in ring])
            if not (flags & 0x0020):  # MORE_COMPONENTS
                break
        return out

    end_pts = [struct.unpack(">H", data[10 + i * 2 : 12 + i * 2])[0] for i in range(n_contours)]
    pos = 10 + n_contours * 2
    inst_len = struct.unpack(">H", data[pos : pos + 2])[0]
    pos += 2 + inst_len
    n_pts = end_pts[-1] + 1
    flags_arr: list[int] = []
    while len(flags_arr) < n_pts and pos < len(data):
        fl = data[pos]
        pos += 1
        flags_arr.append(fl)
        if fl & 0x08:
            rep = data[pos]
            pos += 1
            flags_arr.extend([fl] * rep)
    xs = [0] * n_pts
    cur = 0
    for i, fl in enumerate(flags_arr[:n_pts]):
        if fl & 0x02:
            d = data[pos]
            pos += 1
            cur += d if (fl & 0x10) else -d
        elif not (fl & 0x10):
            cur += struct.unpack(">h", data[pos : pos + 2])[0]
            pos += 2
        xs[i] = cur
    ys = [0] * n_pts
    cur = 0
    for i, fl in enumerate(flags_arr[:n_pts]):
        if fl & 0x04:
            d = data[pos]
            pos += 1
            cur += d if (fl & 0x20) else -d
        elif not (fl & 0x20):
            cur += struct.unpack(">h", data[pos : pos + 2])[0]
            pos += 2
        ys[i] = cur

    rings: list[list[tuple[float, float]]] = []
    start = 0
    for end in end_pts:
        pts = [(float(xs[i]), float(ys[i]), bool(flags_arr[i] & 0x01)) for i in range(start, end + 1)]
        start = end + 1
        if len(pts) < 2:
            continue
        # Normalize ring starting with an on-curve point
        expanded: list[tuple[float, float, bool]] = []
        for idx, (x0, y0, on0) in enumerate(pts):
            x1, y1, on1 = pts[(idx + 1) % len(pts)]
            expanded.append((x0, y0, on0))
            if not on0 and not on1:
                expanded.append(((x0 + x1) * 0.5, (y0 + y1) * 0.5, True))
        if not expanded[0][2]:
            expanded = expanded[1:] + expanded[:1]
        poly: list[tuple[float, float]] = []
        i = 0
        m = len(expanded)
        while i < m:
            p0 = expanded[i]
            p1 = expanded[(i + 1) % m]
            if p1[2]:
                poly.append((p0[0], p0[1]))
                i += 1
            else:
                p2 = expanded[(i + 2) % m]
                steps = 4
                for s in range(steps):
                    t = s / steps
                    mt = 1.0 - t
                    qx = mt * mt * p0[0] + 2 * mt * t * p1[0] + t * t * p2[0]
                    qy = mt * mt * p0[1] + 2 * mt * t * p1[1] + t * t * p2[1]
                    poly.append((qx, qy))
                i += 2
        if len(poly) >= 3:
            rings.append(poly)
    return rings


def rasterize_glyph_into(
    buf: bytearray,
    buf_w: int,
    buf_h: int,
    ttf: bytes,
    char: str,
    cx: int,
    baseline_y: int,
    px_size: float,
    color: tuple[int, int, int],
) -> int:
    """Rasterize one glyph into RGBA `buf` via scanline even-odd fill. Returns advance x."""
    tables = parse_sfnt_tables(ttf)
    cmap = parse_ttf_cmap(ttf)
    gid = cmap.get(ord(char), 0)
    upem = struct.unpack(">H", tables["head"][18:20])[0]
    scale = px_size / max(1, upem)

    # Read horizontal advance
    adv = int(px_size * 0.6)
    if "hmtx" in tables and "hhea" in tables:
        num_hmetrics = struct.unpack(">H", tables["hhea"][34:36])[0]
        if gid < num_hmetrics and gid * 4 + 2 <= len(tables["hmtx"]):
            adv = int(round(struct.unpack(">H", tables["hmtx"][gid * 4 : gid * 4 + 2])[0] * scale))

    rings = _glyph_contours(tables, gid)
    if not rings:
        return max(4, adv)

    scaled = [[(cx + x * scale, baseline_y - y * scale) for x, y in ring] for ring in rings]
    min_y = max(0, int(math.floor(min(y for r in scaled for _, y in r))))
    max_y = min(buf_h - 1, int(math.ceil(max(y for r in scaled for _, y in r))))
    cr, cg, cb = color
    for y in range(min_y, max_y + 1):
        # 2x vertical supersampling for cleaner anti-aliasing
        for sub_y in (y + 0.25, y + 0.75):
            xs_hit: list[float] = []
            for ring in scaled:
                n = len(ring)
                for i in range(n):
                    x0, y0 = ring[i]
                    x1, y1 = ring[(i + 1) % n]
                    if (y0 <= sub_y < y1) or (y1 <= sub_y < y0):
                        t = (sub_y - y0) / (y1 - y0)
                        xs_hit.append(x0 + t * (x1 - x0))
            xs_hit.sort()
            for j in range(0, len(xs_hit) - 1, 2):
                x_start = max(0, int(math.floor(xs_hit[j])))
                x_end = min(buf_w - 1, int(math.ceil(xs_hit[j + 1])))
                for x in range(x_start, x_end + 1):
                    # Coverage estimate
                    cov = min(1.0, min(x + 1.0, xs_hit[j + 1]) - max(float(x), xs_hit[j]))
                    if cov <= 0.0:
                        continue
                    a = cov * 0.5
                    idx = (y * buf_w + x) * 4
                    buf[idx] = min(255, int(buf[idx] * (1.0 - a) + cr * a))
                    buf[idx + 1] = min(255, int(buf[idx + 1] * (1.0 - a) + cg * a))
                    buf[idx + 2] = min(255, int(buf[idx + 2] * (1.0 - a) + cb * a))
    return max(4, adv)


# ---------------------------------------------------------------------------
# Audio Synthesis & ffmpeg Normalization
# ---------------------------------------------------------------------------


def pcm_to_wav(samples: list[int], sample_rate: int = AUDIO_SAMPLE_RATE) -> bytes:
    """Wrap 16-bit mono PCM samples into a canonical 44-byte RIFF/WAVE header."""
    data_bytes = struct.pack(f"<{len(samples)}h", *samples)
    byte_rate = sample_rate * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data_bytes),
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        sample_rate,
        byte_rate,
        2,  # block align
        16,  # bits per sample
        b"data",
        len(data_bytes),
    )
    return header + data_bytes


def normalize_pcm_samples(floats: list[float], target_int: int = TARGET_PEAK_INT) -> list[int]:
    """Scale samples so peak sits at `target_int` (-1.5 dBFS) with soft limiting."""
    if not floats:
        return [0]
    peak = max(abs(x) for x in floats)
    if peak <= 1e-9:
        return [0] * len(floats)
    scale = target_int / peak
    out: list[int] = []
    for x in floats:
        v = int(round(x * scale))
        if v > 32767:
            v = 32767
        elif v < -32767:
            v = -32767
        out.append(v)
    return out


def audio_bytes_to_normalized_wav(raw_bytes: bytes, ffmpeg_bin: str) -> bytes:
    """Decode an audio file (OGG/WAV/MP3) with ffmpeg and enforce peak <= -1.5 dBFS WAV."""
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", "pipe:0",
        "-f", "s16le",
        "-ac", "1",
        "-ar", str(AUDIO_SAMPLE_RATE),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, input=raw_bytes, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise BuildError(f"ffmpeg failed decoding sound: {proc.stderr.decode(errors='replace')[:200]}")
    n = len(proc.stdout) // 2
    samples = list(struct.unpack(f"<{n}h", proc.stdout[: n * 2]))
    peak = max((abs(s) for s in samples), default=0)
    if peak == 0:
        return pcm_to_wav(samples)
    if peak > TARGET_PEAK_INT:
        scale = TARGET_PEAK_INT / peak
        samples = [int(round(s * scale)) for s in samples]
    elif peak < int(0.25 * 32767):
        # Gently lift ultra-quiet hits without over-amplifying noise floor
        scale = min(6.0, TARGET_PEAK_INT / peak)
        samples = [int(round(s * scale)) for s in samples]
    return pcm_to_wav(samples)


def ogg_bytes_to_normalized_wav(ogg_bytes: bytes, ffmpeg_bin: str) -> bytes:
    return audio_bytes_to_normalized_wav(ogg_bytes, ffmpeg_bin)


def wav_duration_ms(wav_bytes: bytes) -> int:
    if len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        raise BuildError("invalid WAV header")
    sr = struct.unpack("<I", wav_bytes[24:28])[0]
    channels = struct.unpack("<H", wav_bytes[22:24])[0]
    bps = struct.unpack("<H", wav_bytes[34:36])[0]
    data_sz = struct.unpack("<I", wav_bytes[40:44])[0]
    n_frames = data_sz // max(1, channels * (bps // 8))
    return max(1, int(round(n_frames * 1000 / max(1, sr))))


def media_duration_ms(audio_bytes: bytes, ffmpeg_bin: str) -> int:
    if len(audio_bytes) >= 44 and audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return wav_duration_ms(audio_bytes)
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "a.m4a"
        p.write_bytes(audio_bytes)
        ffprobe_bin = find_ffprobe()
        proc = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(p)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise BuildError(f"ffprobe duration failed: {proc.stderr.decode(errors='replace')[:200]}")
        return max(1, int(round(float(proc.stdout.strip()) * 1000.0)))


def encode_stereo_pcm_to_m4a(
    left: list[float],
    right: list[float],
    ffmpeg_bin: str,
    bitrate: str = "160k",
) -> bytes:
    """Normalize stereo floats <= -3.5 dBFS (and verify decoded AAC <= -1.2 dBFS) into deterministic faststart M4A."""
    n = min(len(left), len(right))
    if n <= 0:
        raise BuildError("empty stereo audio buffer")
    peak = max(max((abs(v) for v in left[:n]), default=0.0), max((abs(v) for v in right[:n]), default=0.0))
    scale = (MUSIC_TARGET_PEAK_INT / peak) if peak > 1e-9 else 0.0
    max_allowed = int(32767 * (10.0 ** (-1.2 / 20.0)))  # -1.2 dBFS strict ceiling after AAC decode
    safe_target = int(32767 * (10.0 ** (-1.8 / 20.0)))

    with tempfile.TemporaryDirectory() as td:
        out_m4a = pathlib.Path(td) / "out.m4a"
        for _attempt in range(3):
            pcm = array.array("h")
            for i in range(n):
                pcm.append(max(-32767, min(32767, int(round(left[i] * scale)))))
                pcm.append(max(-32767, min(32767, int(round(right[i] * scale)))))
            cmd = [
                ffmpeg_bin,
                "-v", "error",
                "-y",
                "-threads", "1",
                "-f", "s16le",
                "-ar", str(AUDIO_SAMPLE_RATE),
                "-ac", "2",
                "-i", "pipe:0",
                "-c:a", "aac",
                "-b:a", bitrate,
                "-movflags", "+faststart",
                "-map_metadata", "-1",
                "-flags", "+bitexact",
                "-fflags", "+bitexact",
                "-f", "ipod",
                str(out_m4a),
            ]
            proc = subprocess.run(cmd, input=pcm.tobytes(), capture_output=True, check=False)
            if proc.returncode != 0 or not out_m4a.exists():
                raise BuildError(f"ffmpeg m4a encode failed: {proc.stderr.decode(errors='replace')[:200]}")
            m4a_bytes = out_m4a.read_bytes()
            dec = subprocess.run(
                [ffmpeg_bin, "-v", "error", "-threads", "1", "-i", str(out_m4a), "-f", "s16le", "-ac", "2", "-ar", str(AUDIO_SAMPLE_RATE), "pipe:1"],
                capture_output=True,
                check=False,
            )
            if dec.returncode != 0 or not dec.stdout:
                raise BuildError(f"ffmpeg m4a verify decode failed: {dec.stderr.decode(errors='replace')[:200]}")
            dec_samples = array.array("h")
            dec_samples.frombytes(dec.stdout[: (len(dec.stdout) // 2) * 2])
            dec_peak = max(abs(max(dec_samples, default=0)), abs(min(dec_samples, default=0)))
            if dec_peak <= max_allowed:
                return m4a_bytes
            # Dense/square waveforms can overshoot in AAC MDCT filterbank; back off deterministically
            scale *= (safe_target / max(1, dec_peak)) * 0.92
        return m4a_bytes


def music_bytes_to_loop_m4a(
    raw_bytes: bytes,
    start_s: float,
    dur_s: float,
    fade_s: float,
    ffmpeg_bin: str,
) -> bytes:
    """Trim a CC0 music track into a seamless crossfade loop and encode deterministic M4A."""
    sr = AUDIO_SAMPLE_RATE
    fade_s = max(0.25, min(fade_s, dur_s * 0.2))
    pre_start = max(0.0, start_s - fade_s)
    lead_in = start_s - pre_start
    total_dec_s = lead_in + dur_s
    with tempfile.TemporaryDirectory() as td:
        src_p = pathlib.Path(td) / "src.audio"
        src_p.write_bytes(raw_bytes)
        cmd = [
            ffmpeg_bin,
            "-v", "error",
            "-threads", "1",
            "-i", str(src_p),
            "-ss", f"{pre_start:.3f}",
            "-t", f"{total_dec_s:.3f}",
            "-f", "s16le",
            "-ac", "2",
            "-ar", str(sr),
            "pipe:1",
        ]
        proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise BuildError(f"ffmpeg music decode failed: {proc.stderr.decode(errors='replace')[:200]}")
    n_frames = len(proc.stdout) // 4
    raw_s = struct.unpack(f"<{n_frames * 2}h", proc.stdout[: n_frames * 4])
    lead_n = int(round(lead_in * sr))
    loop_n = min(int(round(dur_s * sr)), n_frames - lead_n)
    if loop_n < sr * 8:
        raise BuildError(f"trimmed music loop too short: {loop_n / sr:.2f}s")

    left = [raw_s[(lead_n + i) * 2] / 32768.0 for i in range(loop_n)]
    right = [raw_s[(lead_n + i) * 2 + 1] / 32768.0 for i in range(loop_n)]
    # Equal-power crossfade the tail fade_n samples with pre-start or start fade for seamless loop wrap
    fade_n = min(int(round(fade_s * sr)), loop_n // 5, lead_n if lead_n > 0 else int(round(fade_s * sr)))
    if fade_n > 100 and lead_n >= fade_n:
        for i in range(fade_n):
            u = i / max(1, fade_n - 1)
            w_out = math.cos(u * math.pi * 0.5)
            w_in = math.sin(u * math.pi * 0.5)
            pre_idx = (lead_n - fade_n + i) * 2
            tail_idx = loop_n - fade_n + i
            left[tail_idx] = left[tail_idx] * w_out + (raw_s[pre_idx] / 32768.0) * w_in
            right[tail_idx] = right[tail_idx] * w_out + (raw_s[pre_idx + 1] / 32768.0) * w_in
    else:
        edge = min(loop_n // 10, int(round(0.05 * sr)))
        for i in range(edge):
            w = 0.5 * (1.0 - math.cos(math.pi * i / max(1, edge)))
            left[i] *= w
            right[i] *= w
            left[loop_n - 1 - i] *= w
            right[loop_n - 1 - i] *= w
    return encode_stereo_pcm_to_m4a(left, right, ffmpeg_bin)


# What each sound generator reads besides `seed` and `dur_s`. A recipe naming anything else is refused:
# a misspelt setting would silently give the default sound.
SOUND_PARAMS: dict[str, frozenset[str]] = {
    "whoosh": frozenset({"f_start", "f_peak", "f_end", "q"}),
    "swoosh": frozenset({"f_start", "f_peak", "f_end", "q"}),
    "pop": frozenset({"f0", "f1"}),
    "click": frozenset({"freq"}),
    "boom": frozenset({"f_start", "f_end"}),
    "riser": frozenset({"f_start", "f_end"}),
    "ding": frozenset({"freqs", "partials"}),
    "glitch": frozenset({"step_s", "bits"}),
    "scratch": frozenset({"base_f"}),
    "record_stop": frozenset({"f0"}),
    "bleep": frozenset({"freq"}),
    "chirp": frozenset({"f0", "f1"}),
    "sub_drop": frozenset({"f_start", "f_end", "curve"}),
    "typing": frozenset({"count", "style", "freq", "bell"}),
    "cash": frozenset({"style", "coins", "freq", "freqs"}),
    "notification": frozenset({"freqs", "step_s", "decay"}),
    "ambience": frozenset({"style"}),
}


def synthesize_sound(generator: str, params: dict[str, Any]) -> bytes:
    """Deterministic Python DSP sound effect generator (44.1 kHz mono WAV <= -1.5 dBFS)."""
    unknown = set(params) - SOUND_PARAMS.get(generator, frozenset()) - {"seed", "dur_s"}
    if unknown:
        raise BuildError(f"sound generator {generator!r} does not know: {', '.join(sorted(unknown))}")
    sr = AUDIO_SAMPLE_RATE
    seed = int(params.get("seed", 1))
    rng = random.Random(seed)
    dur_s = float(params.get("dur_s", 0.5))
    n = int(round(sr * dur_s))
    floats = [0.0] * n

    def pink_noise_stream(count: int) -> list[float]:
        b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
        out: list[float] = []
        for _ in range(count):
            w = rng.uniform(-1.0, 1.0)
            b0 = 0.99886 * b0 + w * 0.0555179
            b1 = 0.99332 * b1 + w * 0.0750759
            b2 = 0.96900 * b2 + w * 0.1538520
            b3 = 0.86650 * b3 + w * 0.3104856
            b4 = 0.55000 * b4 + w * 0.5329522
            b5 = -0.7616 * b5 - w * 0.0168980
            out.append((b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362) * 0.12)
            b6 = w * 0.115926
        return out

    def svf_bandpass(x: float, state: list[float], fc: float, q: float) -> float:
        f = min(0.85, 2.0 * math.sin(math.pi * min(fc, sr * 0.42) / sr))
        low, band = state
        low = low + f * band
        high = x - low - band / max(0.3, q)
        band = f * high + band
        state[0] = low
        state[1] = band
        return band

    if generator in ("whoosh", "swoosh"):
        noise = pink_noise_stream(n)
        f_start = float(params.get("f_start", 220.0))
        f_peak = float(params.get("f_peak", 3200.0))
        f_end = float(params.get("f_end", 350.0))
        q = float(params.get("q", 2.2))
        st1 = [0.0, 0.0]
        st2 = [0.0, 0.0]
        for i in range(n):
            u = i / max(1, n - 1)
            env = math.sin(math.pi * (u ** 0.7)) ** 1.3
            if u < 0.45:
                k = u / 0.45
                fc = f_start * ((f_peak / f_start) ** k)
            else:
                k = (u - 0.45) / 0.55
                fc = f_peak * ((f_end / f_peak) ** k)
            bp = svf_bandpass(noise[i], st1, fc, q)
            bp = svf_bandpass(bp, st2, fc * 1.15, q * 0.8)
            floats[i] = bp * env

    elif generator == "pop":
        f0 = float(params.get("f0", 240.0))
        f1 = float(params.get("f1", 980.0))
        phase = 0.0
        for i in range(n):
            u = i / max(1, n - 1)
            # Quick frequency rise (bubble) or drop (mouth)
            freq = f0 + (f1 - f0) * (u ** 0.55)
            phase += 2.0 * math.pi * freq / sr
            env = math.sin(math.pi * min(1.0, u / 0.15)) if u < 0.15 else math.exp(-7.5 * (u - 0.15))
            floats[i] = math.sin(phase) * env

    elif generator == "click":
        f_res = float(params.get("freq", 2600.0))
        for i in range(n):
            t = i / sr
            env = math.exp(-t * 140.0)
            transient = rng.uniform(-1.0, 1.0) * math.exp(-t * 320.0) * 0.65
            tone = math.sin(2.0 * math.pi * f_res * t) + 0.4 * math.sin(2.0 * math.pi * f_res * 1.73 * t)
            floats[i] = (tone + transient) * env

    elif generator == "boom":
        f_start = float(params.get("f_start", 140.0))
        f_end = float(params.get("f_end", 34.0))
        phase = 0.0
        st = [0.0, 0.0]
        for i in range(n):
            t = i / sr
            u = i / max(1, n - 1)
            freq = f_end + (f_start - f_end) * math.exp(-t * 16.0)
            phase += 2.0 * math.pi * freq / sr
            sub = math.tanh(1.6 * math.sin(phase)) * math.exp(-t * 3.6)
            punch = svf_bandpass(rng.uniform(-1.0, 1.0), st, 180.0, 1.2) * math.exp(-t * 35.0) * 0.8
            floats[i] = sub + punch * (1.0 - 0.3 * u)

    elif generator == "riser":
        f_start = float(params.get("f_start", 150.0))
        f_end = float(params.get("f_end", 1500.0))
        noise = pink_noise_stream(n)
        st = [0.0, 0.0]
        p1 = p2 = 0.0
        for i in range(n):
            u = i / max(1, n - 1)
            freq = f_start * ((f_end / f_start) ** (u ** 1.4))
            p1 += 2.0 * math.pi * freq / sr
            p2 += 2.0 * math.pi * (freq * 1.503) / sr
            env = (u ** 1.5) * (1.0 if u < 0.94 else (1.0 - u) / 0.06)
            tone = 0.55 * math.sin(p1) + 0.35 * math.sin(p2)
            air = svf_bandpass(noise[i], st, freq * 2.1, 2.0) * 0.9
            floats[i] = (tone + air) * env

    elif generator == "ding":
        freqs = params.get("freqs", [1046.5])
        partials = params.get("partials", [1.0, 2.0, 2.76, 4.07])
        seg_n = max(1, n // len(freqs))
        for idx_f, base_f in enumerate(freqs):
            start_i = idx_f * (seg_n // 2 if len(freqs) > 1 else 0)
            for i in range(start_i, n):
                t = (i - start_i) / sr
                attack = min(1.0, t / 0.004)
                val = 0.0
                for k, mult in enumerate(partials):
                    amp = 0.6 ** k
                    decay = math.exp(-t * (3.2 + k * 2.8))
                    val += amp * math.sin(2.0 * math.pi * base_f * mult * t) * decay
                floats[i] += val * attack

    elif generator == "glitch":
        chunk_len = max(64, int(sr * float(params.get("step_s", 0.025))))
        phase = 0.0
        bits = int(params.get("bits", 4))
        levels = 1 << bits
        cur_f = 400.0
        for i in range(n):
            if i % chunk_len == 0:
                cur_f = rng.choice([180.0, 340.0, 720.0, 1280.0, 2400.0, 420.0, 960.0])
                gate = rng.choice([0.0, 0.8, 1.0, 1.0])
            phase += 2.0 * math.pi * cur_f / sr
            raw_v = math.sin(phase) + 0.5 * rng.uniform(-1.0, 1.0)
            q_v = round(raw_v * levels) / levels
            floats[i] = q_v * gate

    elif generator == "scratch":
        # Back-and-forth vinyl groove scrub
        phase = 0.0
        noise = pink_noise_stream(n)
        st = [0.0, 0.0]
        base_f = float(params.get("base_f", 260.0))
        for i in range(n):
            u = i / max(1, n - 1)
            # Velocity sweeps positive -> negative -> positive
            vel = math.sin(2.0 * math.pi * 3.2 * u) * (1.2 - 0.5 * u)
            phase += 2.0 * math.pi * (base_f * vel) / sr
            groove = math.sin(phase) + 0.6 * math.sin(2.0 * phase) + 0.35 * math.sin(3.0 * phase)
            crackle = svf_bandpass(noise[i], st, 2200.0, 1.5) * 0.35
            env = math.sin(math.pi * u) ** 0.45
            floats[i] = (groove * 0.55 + crackle) * env

    elif generator == "record_stop":
        phase = 0.0
        f0 = float(params.get("f0", 520.0))
        for i in range(n):
            u = i / max(1, n - 1)
            freq = max(18.0, f0 * ((1.0 - u) ** 1.7))
            phase += 2.0 * math.pi * freq / sr
            chord = math.sin(phase) + 0.6 * math.sin(phase * 1.25) + 0.4 * math.sin(phase * 1.5)
            env = 1.0 - (u ** 2.4)
            floats[i] = chord * env

    elif generator == "bleep":
        freq = float(params.get("freq", 1000.0))
        fade = max(1, int(sr * 0.008))
        for i in range(n):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i >= n - fade:
                env = (n - 1 - i) / fade
            floats[i] = math.sin(2.0 * math.pi * freq * (i / sr)) * env

    elif generator == "shutter":
        # Two crisp mechanical clicks separated by 65 ms
        gap = int(sr * 0.065)
        for offset, f_hi in ((0, 3200.0), (gap, 2400.0)):
            for i in range(offset, min(n, offset + int(sr * 0.045))):
                t = (i - offset) / sr
                env = math.exp(-t * 160.0)
                floats[i] += (rng.uniform(-1.0, 1.0) * 0.8 + math.sin(2 * math.pi * f_hi * t) * 0.5) * env

    elif generator == "chirp":
        f0 = float(params.get("f0", 880.0))
        f1 = float(params.get("f1", 1320.0))
        for pulse in (0, 1):
            start_i = int(pulse * n * 0.45)
            end_i = min(n, start_i + int(sr * 0.14))
            phase = 0.0
            for i in range(start_i, end_i):
                u = (i - start_i) / max(1, end_i - start_i - 1)
                freq = f0 + (f1 - f0) * u
                phase += 2.0 * math.pi * freq / sr
                env = math.sin(math.pi * u) ** 0.7
                floats[i] += math.sin(phase) * env

    elif generator == "sub_drop":
        f_start = float(params.get("f_start", 115.0))
        f_end = float(params.get("f_end", 30.0))
        curve = float(params.get("curve", 3.5))
        phase = 0.0
        st = [0.0, 0.0]
        for i in range(n):
            t = i / sr
            u = i / max(1, n - 1)
            freq = f_end + (f_start - f_end) * math.exp(-t * curve)
            phase += 2.0 * math.pi * freq / sr
            attack = min(1.0, t / 0.008)
            env = attack * ((1.0 - u) ** 1.35) * math.exp(-t * 1.1)
            sub = math.tanh(1.8 * math.sin(phase) + 0.35 * math.sin(2.0 * phase))
            punch = svf_bandpass(rng.uniform(-1.0, 1.0), st, 190.0, 1.4) * math.exp(-t * 45.0) * 0.55
            floats[i] = sub * env + punch

    elif generator == "typing":
        count = int(params.get("count", 8))
        style = params.get("style", "mech")
        base_f = float(params.get("freq", 2200.0))
        step_s = (dur_s - 0.08) / max(1, count)
        for k in range(count):
            jitter = rng.uniform(-0.012, 0.012) if count > 1 else 0.0
            start_i = max(0, int((0.02 + k * step_s + jitter) * sr))
            f_click = base_f * rng.uniform(0.86, 1.18)
            f_thock = 290.0 * rng.uniform(0.9, 1.12)
            dur_k = min(n - start_i, int(sr * 0.042))
            for i in range(dur_k):
                t = i / sr
                click_e = math.exp(-t * 210.0)
                thock_e = math.exp(-t * 95.0)
                noise_b = rng.uniform(-1.0, 1.0) * math.exp(-t * 290.0)
                if style == "typewriter":
                    val = (noise_b * 0.9 + math.sin(2.0 * math.pi * f_click * t) * 0.7) * click_e
                else:
                    val = (
                        math.sin(2.0 * math.pi * f_thock * t) * 0.65 * thock_e
                        + (math.sin(2.0 * math.pi * f_click * t) * 0.45 + noise_b * 0.65) * click_e
                    )
                floats[start_i + i] += val
        if params.get("bell", False):
            bell_i = max(0, n - int(sr * 0.35))
            for i in range(bell_i, n):
                t = (i - bell_i) / sr
                floats[i] += 0.55 * math.sin(2.0 * math.pi * 2637.0 * t) * math.exp(-t * 9.0) * min(1.0, t / 0.003)

    elif generator == "cash":
        style = params.get("style", "register")
        if style == "register":
            # Mechanical drawer snap + crisp dual high bell ding
            for i in range(min(n, int(sr * 0.09))):
                t = i / sr
                floats[i] += (rng.uniform(-1.0, 1.0) * 0.65 + math.sin(2.0 * math.pi * 520.0 * t) * 0.5) * math.exp(-t * 70.0)
            b0 = int(sr * 0.085)
            for idx_n, f_bell in enumerate(params.get("freqs", (2093.0, 2637.0))):
                st_i = b0 + idx_n * int(sr * 0.055)
                for i in range(st_i, n):
                    t = (i - st_i) / sr
                    att = min(1.0, t / 0.003)
                    sig = (
                        math.sin(2.0 * math.pi * f_bell * t) * math.exp(-t * 5.2)
                        + 0.45 * math.sin(2.0 * math.pi * f_bell * 2.756 * t) * math.exp(-t * 11.0)
                    )
                    floats[i] += sig * att * 0.7
        else:
            # Coin shower / clink
            coins = int(params.get("coins", 4))
            for c in range(coins):
                st_i = int((c * (dur_s * 0.6 / max(1, coins))) * sr)
                fc = float(params.get("freq", 3100.0)) * (1.0 + 0.09 * c)
                for i in range(st_i, n):
                    t = (i - st_i) / sr
                    sig = (
                        math.sin(2.0 * math.pi * fc * t) * math.exp(-t * 11.0)
                        + 0.55 * math.sin(2.0 * math.pi * fc * 1.49 * t) * math.exp(-t * 16.0)
                    )
                    floats[i] += sig * min(1.0, t / 0.002) * 0.5

    elif generator == "notification":
        freqs = params.get("freqs", [784.0, 1046.5, 1318.5])
        step_s = float(params.get("step_s", 0.09))
        decay = float(params.get("decay", 7.5))
        for idx_f, f0 in enumerate(freqs):
            st_i = int(round(idx_f * step_s * sr))
            for i in range(st_i, n):
                t = (i - st_i) / sr
                att = min(1.0, t / 0.005)
                body = (
                    math.sin(2.0 * math.pi * f0 * t) * math.exp(-t * decay)
                    + 0.32 * math.sin(2.0 * math.pi * f0 * 2.0 * t) * math.exp(-t * decay * 1.8)
                    + 0.14 * math.sin(2.0 * math.pi * f0 * 3.0 * t) * math.exp(-t * decay * 2.8)
                )
                floats[i] += body * att

    elif generator == "ambience":
        style = params.get("style", "rain_soft")
        noise = pink_noise_stream(n)
        st1 = [0.0, 0.0]
        st2 = [0.0, 0.0]
        if style == "rain_soft":
            for i in range(n):
                u = i / max(1, n - 1)
                sway = 0.88 + 0.12 * math.sin(2.0 * math.pi * u * 2.0)
                drop = 0.0
                if rng.random() < 0.003:
                    drop = rng.uniform(-0.35, 0.35)
                floats[i] = (svf_bandpass(noise[i], st1, 1400.0, 0.7) + 0.45 * svf_bandpass(noise[i], st2, 4200.0, 0.9) + drop) * sway
        elif style == "fire_crackle":
            pop_env = 0.0
            for i in range(n):
                if rng.random() < 0.0022:
                    pop_env = rng.uniform(0.5, 1.0)
                pop_env *= 0.972
                rumble = svf_bandpass(noise[i], st1, 190.0, 0.8) * 1.4
                crackle = svf_bandpass(rng.uniform(-1.0, 1.0) * pop_env, st2, 3200.0, 1.6) * 0.85
                floats[i] = rumble + crackle
        elif style == "wind_breeze":
            for i in range(n):
                u = i / max(1, n - 1)
                fc = 260.0 + 180.0 * math.sin(2.0 * math.pi * u * 1.0) + 70.0 * math.sin(2.0 * math.pi * u * 3.0)
                floats[i] = svf_bandpass(noise[i], st1, fc, 2.2) * (0.75 + 0.25 * math.sin(2.0 * math.pi * u * 2.0))
        elif style == "night_crickets":
            # Subtle night air bed + gentle distant rhythmic cricket chirps (crowd-free)
            chirp_rate = 1.6
            for i in range(n):
                t = i / sr
                air = svf_bandpass(noise[i], st1, 320.0, 0.8) * 0.35
                cyc = (t * chirp_rate) % 1.0
                pulse_e = max(0.0, math.sin(math.pi * min(1.0, cyc / 0.22))) if cyc < 0.22 else 0.0
                pulse_e *= 0.5 + 0.5 * math.sin(2.0 * math.pi * 24.0 * t)
                tone = (math.sin(2.0 * math.pi * 4120.0 * t) + 0.5 * math.sin(2.0 * math.pi * 4280.0 * t)) * pulse_e * 0.22
                floats[i] = air + tone
        elif style == "vinyl_crackle":
            dust_e = 0.0
            for i in range(n):
                if rng.random() < 0.0018:
                    dust_e = rng.uniform(0.4, 1.0)
                dust_e *= 0.94
                hiss = svf_bandpass(noise[i], st1, 1800.0, 0.7) * 0.25
                tick = svf_bandpass(rng.uniform(-1.0, 1.0) * dust_e, st2, 4600.0, 1.4) * 0.9
                hum = 0.04 * math.sin(2.0 * math.pi * 110.0 * (i / sr))
                floats[i] = hiss + tick + hum
        else:  # studio_hum / room_tone
            for i in range(n):
                t = i / sr
                bed = svf_bandpass(noise[i], st1, 220.0, 0.6) * 0.75
                pad = 0.14 * math.sin(2.0 * math.pi * 130.81 * t) + 0.09 * math.sin(2.0 * math.pi * 196.0 * t)
                floats[i] = bed + pad
        # Longer smooth fade on ambience beds
        amb_fade = min(n // 6, int(sr * 0.18))
        for i in range(amb_fade):
            w = 0.5 * (1.0 - math.cos(math.pi * i / max(1, amb_fade)))
            floats[i] *= w
            floats[n - 1 - i] *= w

    else:
        raise BuildError(f"unknown sound generator: {generator!r}")

    # Smooth 3ms edge fade on every generated SFX to prevent clicks
    fade_n = min(n // 4, int(sr * 0.003))
    for i in range(fade_n):
        w = i / max(1, fade_n)
        floats[i] *= w
        floats[n - 1 - i] *= w
    return pcm_to_wav(normalize_pcm_samples(floats))


def compose_music_loop(params: dict[str, Any], ffmpeg_bin: str) -> bytes:
    """Compose a deterministic stereo seamless musical loop (M4A) in Python DSP.

    Supports styles: `lofi`, `synth`, `chiptune`, `tense`, `upbeat`.
    Each loop runs an integer number of bars at exact BPM with modulo-wrapped release/delay
    tails so end -> start playback wraps seamlessly without clicks or gaps.
    """
    sr = AUDIO_SAMPLE_RATE
    style = str(params.get("style", "lofi"))
    bpm = float(params.get("bpm", 84.0))
    bars = int(params.get("bars", 8))
    seed = int(params.get("seed", 1))
    root_midi = int(params.get("root_midi", 60))
    rng = random.Random(seed)

    beat_s = 60.0 / bpm
    step_s = beat_s / 4.0  # 16th note
    total_steps = bars * 16
    total_n = int(round(bars * 4.0 * beat_s * sr))
    left = [0.0] * total_n
    right = [0.0] * total_n

    def midi_hz(m: float) -> float:
        return 440.0 * (2.0 ** ((m - 69.0) / 12.0))

    def step_sample(step_idx: int, swing: float = 0.0) -> int:
        sw = swing * step_s if (step_idx % 2 == 1) else 0.0
        return int(round((step_idx * step_s + sw) * sr)) % total_n

    def add_stereo(idx_start: int, l_buf: list[float], r_buf: list[float]) -> None:
        m = len(l_buf)
        for i in range(m):
            pos = (idx_start + i) % total_n
            left[pos] += l_buf[i]
            right[pos] += r_buf[i]

    def add_drum(kind: str, start_i: int, vel: float) -> None:
        if kind == "kick":
            dur = int(sr * 0.24)
            ph = 0.0
            f0 = 135.0 if style != "chiptune" else 160.0
            f1 = 44.0 if style != "chiptune" else 48.0
            lb, rb = [0.0] * dur, [0.0] * dur
            for i in range(dur):
                t = i / sr
                freq = f1 + (f0 - f1) * math.exp(-t * 36.0)
                ph += 2.0 * math.pi * freq / sr
                env = math.exp(-t * 14.0) * min(1.0, t / 0.002)
                click = math.sin(2.0 * math.pi * 1900.0 * t) * math.exp(-t * 180.0) * 0.22
                v = (math.tanh(1.5 * math.sin(ph)) * env + click) * vel * 0.65
                lb[i] = rb[i] = v
            add_stereo(start_i, lb, rb)
        elif kind == "snare":
            dur = int(sr * 0.19)
            lb, rb = [0.0] * dur, [0.0] * dur
            lp = 0.0
            for i in range(dur):
                t = i / sr
                att = min(1.0, t / 0.0015)
                body = math.sin(2.0 * math.pi * (188.0 + 45.0 * math.exp(-t * 50.0)) * t) * math.exp(-t * 24.0)
                nz = rng.uniform(-1.0, 1.0)
                lp = 0.62 * lp + 0.38 * nz
                snap = (nz - lp) * math.exp(-t * 19.0) * 0.9
                if style == "chiptune":
                    snap = (1.0 if rng.random() > 0.5 else -1.0) * math.exp(-t * 24.0) * 0.55
                v = (body * 0.55 + snap) * att * vel * 0.42
                lb[i] = v * 0.95
                rb[i] = v * 1.05
            add_stereo(start_i, lb, rb)
        elif kind == "clap":
            dur = int(sr * 0.21)
            lb, rb = [0.0] * dur, [0.0] * dur
            prev = 0.0
            for i in range(dur):
                t = i / sr
                burst = sum(math.exp(-max(0.0, t - d) * 140.0) for d in (0.0, 0.011, 0.022) if t >= d)
                tail = math.exp(-max(0.0, t - 0.024) * 18.0) * 0.55 if t >= 0.024 else 0.0
                nz = rng.uniform(-1.0, 1.0)
                hp = nz - prev
                prev = 0.5 * prev + 0.5 * nz
                v = hp * (burst * 0.45 + tail) * vel * 0.34
                lb[i] = v * 1.08
                rb[i] = v * 0.92
            add_stereo(start_i, lb, rb)
        elif kind in ("hat", "hat_open"):
            dur = int(sr * (0.065 if kind == "hat" else 0.22))
            decay = 58.0 if kind == "hat" else 13.0
            lb, rb = [0.0] * dur, [0.0] * dur
            prev = 0.0
            for i in range(dur):
                t = i / sr
                nz = rng.uniform(-1.0, 1.0)
                hp = nz - prev
                prev = nz * 0.72 + prev * 0.28
                metal = math.sin(2.0 * math.pi * 6310.0 * t) * 0.22 + math.sin(2.0 * math.pi * 8740.0 * t) * 0.16
                v = (hp * 0.75 + metal) * math.exp(-t * decay) * min(1.0, t / 0.001) * vel * 0.20
                lb[i] = v * 0.85
                rb[i] = v * 1.15
            add_stereo(start_i, lb, rb)

    def add_tone(inst: str, freq: float, start_i: int, dur_s: float, vel: float, pan: float = 0.0) -> None:
        dur = max(64, int(round(dur_s * sr)))
        lb, rb = [0.0] * dur, [0.0] * dur
        pan_l = math.cos((pan + 1.0) * math.pi * 0.25)
        pan_r = math.sin((pan + 1.0) * math.pi * 0.25)
        tau = 2.0 * math.pi
        if inst == "rhodes":
            lp = 0.0
            for i in range(dur):
                t = i / sr
                u = i / max(1, dur - 1)
                att = min(1.0, t / 0.006)
                rel = 1.0 if u < 0.82 else (1.0 - u) / 0.18
                tine = math.sin(tau * freq * 3.0 * t) * math.exp(-t * 14.0) * 0.32
                body = math.sin(tau * freq * t) + 0.28 * math.sin(tau * freq * 2.0 * t) + tine
                lp = 0.82 * lp + 0.18 * body
                v = lp * att * rel * vel * 0.30
                lb[i], rb[i] = v * pan_l, v * pan_r
        elif inst == "supersaw":
            lp_l = lp_r = 0.0
            f1, f2, f3 = freq * 0.994, freq, freq * 1.006
            p1 = p2 = p3 = 0.0
            d1, d2, d3 = f1 / sr, f2 / sr, f3 / sr
            for i in range(dur):
                t = i / sr
                u = i / max(1, dur - 1)
                att = min(1.0, t / 0.03)
                rel = 1.0 if u < 0.86 else (1.0 - u) / 0.14
                p1 = (p1 + d1) % 1.0
                p2 = (p2 + d2) % 1.0
                p3 = (p3 + d3) % 1.0
                s_l = (2.0 * p1 - 1.0) * 0.45 + (2.0 * p2 - 1.0) * 0.55
                s_r = (2.0 * p3 - 1.0) * 0.45 + (2.0 * p2 - 1.0) * 0.55
                cutoff = 0.16 + 0.18 * math.exp(-t * 3.0)
                lp_l += cutoff * (s_l - lp_l)
                lp_r += cutoff * (s_r - lp_r)
                env = att * rel * vel * 0.26
                lb[i], rb[i] = lp_l * env * pan_l, lp_r * env * pan_r
        elif inst == "pulse":
            duty = float(params.get("duty", 0.28))
            ph = 0.0
            dp = freq / sr
            for i in range(dur):
                t = i / sr
                u = i / max(1, dur - 1)
                att = min(1.0, t / 0.004)
                rel = 1.0 if u < 0.80 else (1.0 - u) / 0.20
                ph = (ph + dp) % 1.0
                sq = 1.0 if ph < duty else -1.0
                v = sq * att * rel * math.exp(-t * 2.2) * vel * 0.22
                lb[i], rb[i] = v * pan_l, v * pan_r
        elif inst == "tri_bass":
            ph = 0.0
            dp = freq / sr
            for i in range(dur):
                t = i / sr
                u = i / max(1, dur - 1)
                att = min(1.0, t / 0.004)
                rel = 1.0 if u < 0.85 else (1.0 - u) / 0.15
                ph = (ph + dp) % 1.0
                tri = 4.0 * abs(ph - 0.5) - 1.0
                v = (tri * 0.7 + math.sin(tau * freq * t) * 0.5) * att * rel * vel * 0.42
                lb[i], rb[i] = v, v
        elif inst == "bass_warm":
            lp = 0.0
            ph = 0.0
            dp = freq / sr
            for i in range(dur):
                t = i / sr
                u = i / max(1, dur - 1)
                att = min(1.0, t / 0.006)
                rel = 1.0 if u < 0.85 else (1.0 - u) / 0.15
                ph = (ph + dp) % 1.0
                saw = 2.0 * ph - 1.0
                cutoff = 0.06 + 0.14 * math.exp(-t * 8.0)
                lp += cutoff * (saw - lp)
                sub = math.sin(tau * freq * t) * 0.75
                v = math.tanh(1.3 * (sub + lp * 0.6)) * att * rel * vel * 0.42
                lb[i], rb[i] = v, v
        elif inst == "pluck":
            lp = 0.0
            ph = 0.0
            dp = freq / sr
            for i in range(dur):
                t = i / sr
                att = min(1.0, t / 0.003)
                decay = math.exp(-t * 6.5)
                ph = (ph + dp) % 1.0
                saw = (2.0 * ph - 1.0) * 0.6 + math.sin(tau * freq * 2.0 * t) * 0.4
                cutoff = 0.08 + 0.35 * math.exp(-t * 14.0)
                lp += cutoff * (saw - lp)
                v = lp * att * decay * vel * 0.34
                lb[i], rb[i] = v * pan_l, v * pan_r
        else:  # lead_sine / bell
            for i in range(dur):
                t = i / sr
                u = i / max(1, dur - 1)
                att = min(1.0, t / 0.012)
                rel = 1.0 if u < 0.82 else (1.0 - u) / 0.18
                vib = 1.0 + 0.004 * math.sin(2.0 * math.pi * 5.2 * t) if t > 0.12 else 1.0
                sig = math.sin(tau * freq * vib * t) * 0.75 + math.sin(tau * freq * 2.0 * t) * 0.22
                v = sig * att * rel * math.exp(-t * 2.0) * vel * 0.28
                lb[i], rb[i] = v * pan_l, v * pan_r
        add_stereo(start_i, lb, rb)

    # Chord & scale definitions per style
    default_chords = {
        "lofi": [[2, 5, 9, 12], [7, 11, 14, 17], [0, 4, 7, 11], [9, 12, 16, 19]],        # ii7 - V7 - Imaj7 - vi7
        "synth": [[0, 3, 7, 12], [-4, 0, 3, 7], [-2, 2, 5, 10], [-5, -1, 2, 7]],         # i - VI - VII - v
        "chiptune": [[0, 4, 7, 12], [5, 9, 12, 17], [7, 11, 14, 19], [0, 4, 7, 12]],     # I - IV - V - I
        "tense": [[0, 3, 7, 11], [1, 5, 8, 12], [0, 3, 7, 10], [-2, 1, 5, 8]],           # i(maj7) - bII - i7 - bVII
        "upbeat": [[0, 4, 7, 11], [7, 11, 14, 19], [9, 12, 16, 19], [5, 9, 12, 16]],     # I - V - vi - IV
    }
    chords = params.get("chords") or default_chords.get(style, default_chords["lofi"])
    scale = params.get("scale") or (
        [0, 2, 3, 5, 7, 8, 10] if style in ("synth", "tense") else [0, 2, 4, 5, 7, 9, 11]
    )
    swing = float(params.get("swing", 0.18 if style == "lofi" else 0.0))

    # 1) Schedule Drums (16th-note grid across all bars)
    for bar in range(bars):
        b0 = bar * 16
        for s in range(16):
            st_i = step_sample(b0 + s, swing)
            if style == "lofi":
                if s in (0, 10) or (s == 7 and rng.random() < 0.45):
                    add_drum("kick", st_i, 0.92 if s == 0 else 0.72)
                if s in (4, 12):
                    add_drum("snare", st_i, 0.85)
                if s % 2 == 0:
                    add_drum("hat", st_i, 0.65 if s % 4 == 0 else 0.42)
            elif style == "synth":
                if s in (0, 4, 8, 12):
                    add_drum("kick", st_i, 0.95)
                if s in (4, 12):
                    add_drum("snare", st_i, 0.90)
                if s % 2 == 1:
                    add_drum("hat_open" if s == 14 else "hat", st_i, 0.65)
            elif style == "chiptune":
                if s in (0, 6, 8, 14):
                    add_drum("kick", st_i, 0.90)
                if s in (4, 12):
                    add_drum("snare", st_i, 0.85)
                if s % 2 == 0:
                    add_drum("hat", st_i, 0.55)
            elif style == "tense":
                if s in (0, 3, 8, 10):
                    add_drum("kick", st_i, 0.95 if s == 0 else 0.70)
                if s == 12 or (bar % 2 == 1 and s == 14):
                    add_drum("clap", st_i, 0.78)
                if s % 2 == 0:
                    add_drum("hat", st_i, 0.45 + 0.15 * (s % 4 == 0))
            else:  # upbeat
                if s in (0, 4, 8, 12) or (s == 14 and bar % 2 == 1):
                    add_drum("kick", st_i, 0.95)
                if s in (4, 12):
                    add_drum("clap", st_i, 0.85)
                if s % 2 == 1:
                    add_drum("hat_open" if s == 10 else "hat", st_i, 0.65)

    # 2) Schedule Chords & Bass (one chord per bar or half-bar)
    chord_inst = {
        "lofi": "rhodes",
        "synth": "supersaw",
        "chiptune": "pulse",
        "tense": "supersaw",
        "upbeat": "pluck",
    }.get(style, "rhodes")
    bass_inst = "tri_bass" if style == "chiptune" else "bass_warm"

    for bar in range(bars):
        ch = chords[bar % len(chords)]
        bar_start_s = bar * 16
        # Chords
        if style == "chiptune":
            # Fast 16th-note chiptune arpeggio over chord tones
            for s in range(16):
                note = root_midi + ch[s % len(ch)]
                add_tone("pulse", midi_hz(note), step_sample(bar_start_s + s), step_s * 0.85, 0.65, pan=-0.25 if s % 2 == 0 else 0.25)
        elif style == "upbeat":
            for s in (0, 3, 6, 10, 12):
                for j, semi in enumerate(ch):
                    add_tone("pluck", midi_hz(root_midi + semi), step_sample(bar_start_s + s), step_s * 2.2, 0.62, pan=(-0.3 + 0.2 * j))
        elif style == "tense":
            for s in (0, 4, 8, 12):
                for j, semi in enumerate(ch[:3]):
                    add_tone("supersaw", midi_hz(root_midi + semi - 12), step_sample(bar_start_s + s), step_s * 3.2, 0.55, pan=(-0.25 + 0.25 * j))
        else:
            # Sustained chord pad / EP chord
            for j, semi in enumerate(ch):
                add_tone(chord_inst, midi_hz(root_midi + semi), step_sample(bar_start_s, swing), beat_s * 3.85, 0.65, pan=(-0.35 + 0.23 * j))
                if style == "lofi" and bar % 2 == 1:
                    add_tone("rhodes", midi_hz(root_midi + semi), step_sample(bar_start_s + 10, swing), beat_s * 1.4, 0.42, pan=(0.35 - 0.23 * j))

        # Bassline
        bass_root = root_midi - 24 + ch[0]
        if style in ("synth", "tense"):
            # Driving 8th-note bass pulse
            for s in range(0, 16, 2):
                oct_up = 12 if (s % 4 == 2) else 0
                add_tone(bass_inst, midi_hz(bass_root + oct_up), step_sample(bar_start_s + s), step_s * 1.75, 0.80)
        elif style == "upbeat":
            for s, oct_up in ((0, 0), (3, 0), (6, 12), (8, 0), (11, 7), (14, 12)):
                add_tone(bass_inst, midi_hz(bass_root + oct_up), step_sample(bar_start_s + s), step_s * 2.1, 0.82)
        elif style == "chiptune":
            for s in (0, 4, 6, 8, 12, 14):
                add_tone("tri_bass", midi_hz(bass_root + (12 if s in (6, 14) else 0)), step_sample(bar_start_s + s), step_s * 1.6, 0.85)
        else:  # lofi
            for s, off in ((0, 0), (6, 7), (10, 0), (14, 5)):
                add_tone("bass_warm", midi_hz(bass_root + off), step_sample(bar_start_s + s, swing), step_s * 3.0, 0.80)

    # 3) Compose an expressive 2-bar motif (repeated with subtle B-bar variation)
    motif_steps = [0, 2, 4, 7, 8, 10, 12, 14, 16, 18, 20, 23, 24, 27, 28, 30]
    motif_a = [rng.choice(scale) + (12 if rng.random() < 0.35 else 0) for _ in range(len(motif_steps))]
    mel_inst = {"lofi": "lead_sine", "synth": "pluck", "chiptune": "pulse", "tense": "pluck", "upbeat": "lead_sine"}.get(style, "lead_sine")
    for rep in range(max(1, bars // 2)):
        for idx_m, st_off in enumerate(motif_steps):
            if rng.random() < 0.22:
                continue
            step_pos = rep * 32 + st_off
            if step_pos >= total_steps:
                continue
            deg = motif_a[idx_m]
            if rep % 2 == 1 and idx_m >= len(motif_steps) - 3:
                base_deg = deg % 12
                idx_sc = scale.index(base_deg) if base_deg in scale else 0
                deg = scale[(idx_sc + 2) % len(scale)] + 12
            note_hz = midi_hz(root_midi + 12 + deg)
            dur_m = step_s * rng.choice([1.6, 2.2, 3.0])
            pan_m = 0.22 * math.sin(idx_m * 0.9)
            add_tone(mel_inst, note_hz, step_sample(step_pos, swing), dur_m, 0.72, pan=pan_m)

    # 4) Subtle stereo wrap-around 3/8-beat delay + optional lofi tape noise
    delay_n = int(round(beat_s * 0.75 * sr)) % total_n
    if delay_n > 0:
        dry_l = list(left)
        dry_r = list(right)
        for i in range(total_n):
            src = (i - delay_n) % total_n
            left[i] += dry_r[src] * 0.16
            right[i] += dry_l[src] * 0.16

    if style == "lofi":
        lp_n = 0.0
        for i in range(total_n):
            nz = rng.uniform(-1.0, 1.0)
            lp_n = 0.85 * lp_n + 0.15 * nz
            crackle = 0.035 if rng.random() < 0.0009 else 0.0
            left[i] += lp_n * 0.012 + crackle
            right[i] += lp_n * 0.012 - crackle * 0.6

    # Soft bus saturation for glue
    for i in range(total_n):
        left[i] = math.tanh(left[i] * 0.9)
        right[i] = math.tanh(right[i] * 0.9)

    return encode_stereo_pcm_to_m4a(left, right, ffmpeg_bin)


# ---------------------------------------------------------------------------
# Custom 512x512 Transparent PNG Shape Stickers
# ---------------------------------------------------------------------------


def _dist_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    c1 = wx * vx + wy * vy
    if c1 <= 0.0:
        return math.hypot(px - ax, py - ay)
    c2 = vx * vx + vy * vy
    if c2 <= c1:
        return math.hypot(px - bx, py - by)
    b = c1 / c2
    return math.hypot(px - (ax + b * vx), py - (ay + b * vy))


def _dist_round_rect(px: float, py: float, cx: float, cy: float, hw: float, hh: float, r: float) -> float:
    qx = abs(px - cx) - (hw - r)
    qy = abs(py - cy) - (hh - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def _dist_triangle(px: float, py: float, p0: tuple[float, float], p1: tuple[float, float], p2: tuple[float, float]) -> float:
    pts = (p0, p1, p2)
    d = min(_dist_seg(px, py, pts[i][0], pts[i][1], pts[(i + 1) % 3][0], pts[(i + 1) % 3][1]) for i in range(3))
    # Point-in-triangle sign
    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    s0 = cross(p0, p1, (px, py))
    s1 = cross(p1, p2, (px, py))
    s2 = cross(p2, p0, (px, py))
    inside = (s0 >= 0 and s1 >= 0 and s2 >= 0) or (s0 <= 0 and s1 <= 0 and s2 <= 0)
    return -d if inside else d


def _blend_px(buf: bytearray, idx: int, r: int, g: int, b: int, a: float) -> None:
    if a <= 0.0:
        return
    a = min(1.0, a)
    sa = buf[idx + 3] / 255.0
    out_a = a + sa * (1.0 - a)
    if out_a <= 1e-6:
        return
    buf[idx] = min(255, int(round((r * a + buf[idx] * sa * (1.0 - a)) / out_a)))
    buf[idx + 1] = min(255, int(round((g * a + buf[idx + 1] * sa * (1.0 - a)) / out_a)))
    buf[idx + 2] = min(255, int(round((b * a + buf[idx + 2] * sa * (1.0 - a)) / out_a)))
    buf[idx + 3] = min(255, int(round(out_a * 255.0)))


def render_shape_sticker(generator: str, params: dict[str, Any]) -> bytes:
    """Render a crisp anti-aliased 512x512 RGBA transparent PNG vector sticker."""
    w = h = 512
    buf = bytearray(w * h * 4)
    fill = tuple(params.get("fill", [255, 59, 48]))
    stroke = tuple(params.get("stroke", [20, 20, 24]))
    outline_w = float(params.get("outline", 10.0))

    def aa(d: float) -> float:
        return max(0.0, min(1.0, 0.5 - d / 1.5))

    def paint_sdf(sdf_fn) -> None:
        for y in range(h):
            py = y + 0.5
            row = y * w * 4
            for x in range(w):
                d = sdf_fn(x + 0.5, py)
                if d > outline_w + 2.0:
                    continue
                if d <= 0.0:
                    a = aa(d)
                    idx = row + x * 4
                    _blend_px(buf, idx, fill[0], fill[1], fill[2], a)
                elif outline_w > 0.0 and d <= outline_w + 1.5:
                    # Border band around fill
                    a_out = aa(d - outline_w)
                    a_in = aa(d)
                    idx = row + x * 4
                    _blend_px(buf, idx, stroke[0], stroke[1], stroke[2], a_out)
                    if a_in > 0.0:
                        _blend_px(buf, idx, fill[0], fill[1], fill[2], a_in)

    if generator == "arrow":
        direction = params.get("dir", "right")
        def sdf_arrow(px: float, py: float) -> float:
            # Rotate coordinates into canonical right-pointing arrow
            cx, cy = px - 256.0, py - 256.0
            if direction == "left":
                rx, ry = -cx, -cy
            elif direction == "up":
                rx, ry = -cy, cx
            elif direction == "down":
                rx, ry = cy, -cx
            else:
                rx, ry = cx, cy
            ux, uy = rx + 256.0, ry + 256.0
            shaft = _dist_round_rect(ux, uy, 196.0, 256.0, 128.0, 34.0, 16.0)
            head = _dist_triangle(ux, uy, (295.0, 136.0), (454.0, 256.0), (295.0, 376.0))
            return min(shaft, head)
        paint_sdf(sdf_arrow)

    elif generator == "curved_arrow":
        flip_y = bool(params.get("flip_y", False))
        # Pre-sample smooth cubic Bezier polyline
        pts: list[tuple[float, float]] = []
        p0, p1, p2, p3 = (84.0, 130.0), (220.0, 90.0), (350.0, 180.0), (374.0, 330.0)
        for s in range(36):
            t = s / 35.0
            mt = 1.0 - t
            x = mt**3 * p0[0] + 3 * mt**2 * t * p1[0] + 3 * mt * t**2 * p2[0] + t**3 * p3[0]
            y = mt**3 * p0[1] + 3 * mt**2 * t * p1[1] + 3 * mt * t**2 * p2[1] + t**3 * p3[1]
            if flip_y:
                y = 512.0 - y
            pts.append((x, y))
        tip = (380.0, 412.0 if not flip_y else 100.0)
        w1 = (302.0, 326.0 if not flip_y else 186.0)
        w2 = (446.0, 314.0 if not flip_y else 198.0)

        def sdf_curved(px: float, py: float) -> float:
            d = min(_dist_seg(px, py, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]) for i in range(len(pts) - 1)) - 22.0
            head = _dist_triangle(px, py, tip, w1, w2)
            return min(d, head)
        paint_sdf(sdf_curved)

    elif generator == "circle":
        thick = float(params.get("thick", 22.0))
        rad = float(params.get("radius", 190.0))
        def sdf_circle(px: float, py: float) -> float:
            # Slight organic hand-drawn wobble for natural creator look
            ang = math.atan2(py - 256.0, px - 256.0)
            r = rad + 6.0 * math.sin(3.0 * ang + 0.5)
            return abs(math.hypot(px - 256.0, py - 256.0) - r) - thick * 0.5
        paint_sdf(sdf_circle)

    elif generator == "rect_frame":
        thick = float(params.get("thick", 22.0))
        def sdf_frame(px: float, py: float) -> float:
            return abs(_dist_round_rect(px, py, 256.0, 256.0, 200.0, 130.0, 34.0)) - thick * 0.5
        paint_sdf(sdf_frame)

    elif generator == "underline":
        style = params.get("style", "straight")
        if style == "straight":
            def sdf_u(px: float, py: float) -> float:
                return _dist_round_rect(px, py, 256.0, 256.0, 212.0, 20.0, 20.0)
        elif style == "double":
            def sdf_u(px: float, py: float) -> float:
                return min(
                    _dist_round_rect(px, py, 256.0, 224.0, 210.0, 14.0, 14.0),
                    _dist_round_rect(px, py, 256.0, 286.0, 180.0, 14.0, 14.0),
                )
        elif style == "arc":
            pts = [(56.0 + 400.0 * (i / 32.0), 278.0 - 44.0 * math.sin(math.pi * i / 32.0)) for i in range(33)]
            def sdf_u(px: float, py: float) -> float:
                return min(_dist_seg(px, py, pts[i][0], pts[i][1], pts[i+1][0], pts[i+1][1]) for i in range(32)) - 17.0
        else:  # wave
            pts = [(52.0 + 408.0 * (i / 48.0), 256.0 + 22.0 * math.sin(5.0 * math.pi * i / 48.0)) for i in range(49)]
            def sdf_u(px: float, py: float) -> float:
                return min(_dist_seg(px, py, pts[i][0], pts[i][1], pts[i+1][0], pts[i+1][1]) for i in range(48)) - 16.0
        paint_sdf(sdf_u)

    elif generator == "bubble":
        style = params.get("style", "speech")
        if style == "thought":
            circles = [(175, 190, 92), (265, 165, 102), (350, 200, 86), (320, 275, 84), (200, 275, 86), (135, 390, 28), (95, 438, 16)]
            def sdf_b(px: float, py: float) -> float:
                return min(math.hypot(px - cx, py - cy) - r for cx, cy, r in circles)
        elif style == "pill":
            def sdf_b(px: float, py: float) -> float:
                return _dist_round_rect(px, py, 256.0, 256.0, 206.0, 82.0, 82.0)
        else:
            def sdf_b(px: float, py: float) -> float:
                box = _dist_round_rect(px, py, 256.0, 224.0, 204.0, 128.0, 52.0)
                tail = _dist_triangle(px, py, (140.0, 336.0), (222.0, 336.0), (110.0, 444.0))
                return min(box, tail)
        paint_sdf(sdf_b)

    elif generator == "starburst":
        spikes = int(params.get("spikes", 12))
        def sdf_star(px: float, py: float) -> float:
            dx, dy = px - 256.0, py - 256.0
            r = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)
            wave = 166.0 + 46.0 * math.cos(spikes * ang)
            return r - wave
        paint_sdf(sdf_star)

    elif generator == "double_arrow":
        vertical = bool(params.get("vertical", False))
        def sdf_da(px: float, py: float) -> float:
            ux, uy = (py, px) if vertical else (px, py)
            shaft = _dist_round_rect(ux, uy, 256.0, 256.0, 128.0, 28.0, 12.0)
            left_h = _dist_triangle(ux, uy, (46.0, 256.0), (160.0, 160.0), (160.0, 352.0))
            right_h = _dist_triangle(ux, uy, (466.0, 256.0), (352.0, 160.0), (352.0, 352.0))
            return min(shaft, left_h, right_h)
        paint_sdf(sdf_da)

    elif generator == "dashed_circle":
        rad = float(params.get("radius", 188.0))
        thick = float(params.get("thick", 22.0))
        dashes = int(params.get("dashes", 14))
        def sdf_dc(px: float, py: float) -> float:
            dx, dy = px - 256.0, py - 256.0
            r = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)
            ring = abs(r - rad) - thick * 0.5
            gap = math.cos(dashes * ang)
            if gap < -0.15:
                return ring + (-0.15 - gap) * 28.0
            return ring
        paint_sdf(sdf_dc)

    elif generator == "bracket_callout":
        arm = float(params.get("arm", 96.0))
        thick = float(params.get("thick", 22.0))
        m = 74.0
        segs = [
            (m, m, m + arm, m), (m, m, m, m + arm),
            (512.0 - m - arm, m, 512.0 - m, m), (512.0 - m, m, 512.0 - m, m + arm),
            (m, 512.0 - m, m + arm, 512.0 - m), (m, 512.0 - m - arm, m, 512.0 - m),
            (512.0 - m - arm, 512.0 - m, 512.0 - m, 512.0 - m), (512.0 - m, 512.0 - m - arm, 512.0 - m, 512.0 - m),
        ]
        def sdf_br(px: float, py: float) -> float:
            return min(_dist_seg(px, py, ax, ay, bx, by) for ax, ay, bx, by in segs) - thick * 0.5
        paint_sdf(sdf_br)

    elif generator == "shout_bubble":
        spikes = int(params.get("spikes", 14))
        def sdf_sh(px: float, py: float) -> float:
            dx, dy = (px - 256.0) / 1.15, (py - 236.0) / 0.90
            r = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)
            wave = 148.0 + 38.0 * abs(math.sin(spikes * 0.5 * ang))
            body = (r - wave) * 0.92
            tail = _dist_triangle(px, py, (148.0, 342.0), (222.0, 342.0), (108.0, 456.0))
            return min(body, tail)
        paint_sdf(sdf_sh)

    elif generator == "ribbon_banner":
        def sdf_rb(px: float, py: float) -> float:
            center = _dist_round_rect(px, py, 256.0, 240.0, 178.0, 58.0, 16.0)
            left_tail = _dist_round_rect(px, py, 78.0, 272.0, 48.0, 44.0, 8.0)
            right_tail = _dist_round_rect(px, py, 434.0, 272.0, 48.0, 44.0, 8.0)
            notch_l = _dist_triangle(px, py, (28.0, 272.0), (58.0, 232.0), (58.0, 312.0))
            notch_r = _dist_triangle(px, py, (484.0, 272.0), (454.0, 232.0), (454.0, 312.0))
            tails = max(min(left_tail, right_tail), -min(notch_l, notch_r))
            return min(center, tails)
        paint_sdf(sdf_rb)

    elif generator == "shield_badge":
        def sdf_sd(px: float, py: float) -> float:
            top = _dist_round_rect(px, py, 256.0, 194.0, 152.0, 114.0, 28.0)
            bot = _dist_triangle(px, py, (104.0, 260.0), (408.0, 260.0), (256.0, 456.0))
            return min(top, bot)
        paint_sdf(sdf_sd)

    elif generator == "pill_badge":
        hw = float(params.get("hw", 198.0))
        hh = float(params.get("hh", 76.0))
        def sdf_pb(px: float, py: float) -> float:
            return _dist_round_rect(px, py, 256.0, 256.0, hw, hh, hh)
        paint_sdf(sdf_pb)

    elif generator == "crown_shape":
        def sdf_cr(px: float, py: float) -> float:
            base = _dist_round_rect(px, py, 256.0, 356.0, 166.0, 36.0, 14.0)
            p_l = _dist_triangle(px, py, (92.0, 344.0), (88.0, 156.0), (206.0, 304.0))
            p_m = _dist_triangle(px, py, (176.0, 336.0), (256.0, 122.0), (336.0, 336.0))
            p_r = _dist_triangle(px, py, (306.0, 304.0), (424.0, 156.0), (420.0, 344.0))
            return min(base, p_l, p_m, p_r)
        paint_sdf(sdf_cr)

    elif generator == "sparkle_cluster":
        stars = [(228.0, 244.0, 142.0), (382.0, 146.0, 68.0), (366.0, 368.0, 56.0)]
        def sdf_sc(px: float, py: float) -> float:
            best = 1e9
            for cx, cy, rad in stars:
                ax, ay = abs(px - cx), abs(py - cy)
                d = (ax ** 0.55 + ay ** 0.55) ** (1.0 / 0.55) - rad * 0.55
                best = min(best, d)
            return best
        paint_sdf(sdf_sc)

    elif generator == "verified_badge":
        spikes = int(params.get("spikes", 10))
        check_col = tuple(params.get("check", [255, 255, 255]))
        def sdf_vb(px: float, py: float) -> float:
            dx, dy = px - 256.0, py - 256.0
            r = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)
            wave = 186.0 + 18.0 * math.cos(spikes * ang)
            return r - wave
        paint_sdf(sdf_vb)
        # Crisp white checkmark inside badge
        for y in range(160, 355):
            row = y * w * 4
            for x in range(155, 360):
                d1 = _dist_seg(x + 0.5, y + 0.5, 184.0, 258.0, 236.0, 312.0) - 20.0
                d2 = _dist_seg(x + 0.5, y + 0.5, 236.0, 312.0, 332.0, 198.0) - 20.0
                d = min(d1, d2)
                if d < 1.5:
                    _blend_px(buf, row + x * 4, check_col[0], check_col[1], check_col[2], aa(d))

    elif generator == "arrow_hand":
        flip = bool(params.get("flip", False))
        pts = [
            (72.0, 356.0), (124.0, 276.0), (206.0, 214.0), (304.0, 188.0), (392.0, 196.0)
        ]
        if flip:
            pts = [(512.0 - x, y) for x, y in pts]
        tip = (446.0 if not flip else 66.0, 206.0)
        w1 = (352.0 if not flip else 160.0, 134.0)
        w2 = (368.0 if not flip else 144.0, 278.0)
        def sdf_ah(px: float, py: float) -> float:
            d = min(_dist_seg(px, py, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]) for i in range(len(pts) - 1)) - 22.0
            head = _dist_triangle(px, py, tip, w1, w2)
            return min(d, head)
        paint_sdf(sdf_ah)

    else:
        raise BuildError(f"unknown sticker generator: {generator!r}")

    return encode_png_rgba(bytes(buf), w, h)


# ---------------------------------------------------------------------------
# Transparent PNG / Sprite-Sheet Overlays (24 total, each < 3 MB, <= 8192 px)
# ---------------------------------------------------------------------------


def _encode_via_ffmpeg(
    frames_rgba: bytes,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
    n_frames: int,
    cols: int,
    ffmpeg_bin: str,
) -> bytes:
    """Scale and tile raw RGBA frames via FFmpeg into a deterministic PNG or sprite sheet."""
    filters: list[str] = []
    if (dst_w, dst_h) != (src_w, src_h):
        filters.append(f"scale={dst_w}:{dst_h}:flags=bicubic")
    if n_frames > 1:
        rows = (n_frames + cols - 1) // cols
        filters.append(f"tile={cols}x{rows}:nb_frames={n_frames}")
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-f", "rawvideo",
        "-pix_fmt", "rgba",
        "-s", f"{src_w}x{src_h}",
        "-i", "pipe:0",
    ]
    if filters:
        cmd.extend(["-vf", ",".join(filters)])
    cmd.extend([
        "-frames:v", "1",
        "-f", "image2",
        "-c:v", "png",
        "-pred", "paeth",
        "-compression_level", "6",
        "-map_metadata", "-1",
        "-fflags", "+bitexact",
        "pipe:1",
    ])
    proc = subprocess.run(cmd, input=frames_rgba, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise BuildError(f"ffmpeg overlay encode failed: {proc.stderr.decode(errors='replace')[:200]}")
    return proc.stdout


def apng_to_sprite_sheet(
    apng_bytes: bytes,
    target_w: int,
    target_h: int,
    target_frames: int,
    cols: int,
    ffmpeg_bin: str,
) -> tuple[bytes, dict[str, Any]]:
    """Decode an APNG via ffmpeg, evenly sample `target_frames`, and tile into a sprite sheet PNG."""
    with tempfile.TemporaryDirectory() as td:
        ap = pathlib.Path(td) / "anim.png"
        ap.write_bytes(apng_bytes)
        ffprobe_bin = find_ffprobe()
        probe = subprocess.run(
            [
                ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate",
                "-of", "json", str(ap),
            ],
            capture_output=True,
            check=False,
        )
        if probe.returncode != 0:
            raise BuildError(f"ffprobe apng failed: {probe.stderr.decode(errors='replace')[:200]}")
        st = (json.loads(probe.stdout or b"{}").get("streams") or [{}])[0]
        sw, sh = int(st.get("width") or 256), int(st.get("height") or 256)
        rates = (st.get("avg_frame_rate"), st.get("r_frame_rate"), "24/1")
        fr_str = next(r for r in rates if r and not r.startswith("0/") and r != "0")
        if "/" in fr_str:
            num, den = fr_str.split("/", 1)
            src_fps = float(num) / max(1.0, float(den))
        else:
            src_fps = float(fr_str)

        dec = subprocess.run(
            [
                ffmpeg_bin, "-v", "error", "-f", "apng", "-i", str(ap),
                "-vf", f"scale={target_w}:{target_h}:flags=lanczos,format=rgba",
                "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
        if dec.returncode != 0 or not dec.stdout:
            raise BuildError(f"ffmpeg apng decode failed: {dec.stderr.decode(errors='replace')[:200]}")
        frame_sz = target_w * target_h * 4
        n_src = len(dec.stdout) // frame_sz
        if n_src < 2:
            raise BuildError(f"apng has too few frames: {n_src}")
        step = max(1, target_frames)
        picked = bytearray()
        for i in range(step):
            src_idx = min(n_src - 1, (i * n_src) // step)
            picked.extend(dec.stdout[src_idx * frame_sz : (src_idx + 1) * frame_sz])
        orig_dur = n_src / max(1.0, src_fps)
        fps = round(max(6.0, min(16.0, step / max(0.5, orig_dur))), 2)
        sheet_png = _encode_via_ffmpeg(bytes(picked), target_w, target_h, target_w, target_h, step, cols, ffmpeg_bin)
        return sheet_png, {"frames": step, "cols": cols, "fps": fps}


def _blit_stamp(
    dst: bytearray,
    dw: int,
    dh: int,
    stamp: bytes,
    sw: int,
    sh: int,
    cx: float,
    cy: float,
    alpha_mul: float = 1.0,
) -> None:
    """Fast premultiply-free RGBA stamp blit centered at (cx, cy)."""
    ox = int(round(cx - sw * 0.5))
    oy = int(round(cy - sh * 0.5))
    x0 = max(0, ox)
    y0 = max(0, oy)
    x1 = min(dw, ox + sw)
    y1 = min(dh, oy + sh)
    if x0 >= x1 or y0 >= y1:
        return
    for ty in range(y0, y1):
        sy = ty - oy
        d_row = ty * dw * 4
        s_row = sy * sw * 4
        for tx in range(x0, x1):
            si = s_row + (tx - ox) * 4
            sa_raw = stamp[si + 3]
            if sa_raw == 0:
                continue
            a = (sa_raw / 255.0) * alpha_mul
            di = d_row + tx * 4
            da = dst[di + 3] / 255.0
            out_a = a + da * (1.0 - a)
            if out_a <= 1e-5:
                continue
            inv = 1.0 / out_a
            omb = da * (1.0 - a)
            dst[di] = min(255, int((stamp[si] * a + dst[di] * omb) * inv))
            dst[di + 1] = min(255, int((stamp[si + 1] * a + dst[di + 1] * omb) * inv))
            dst[di + 2] = min(255, int((stamp[si + 2] * a + dst[di + 2] * omb) * inv))
            dst[di + 3] = min(255, int(out_a * 255.0))


def _draw_thick_seg(
    buf: bytearray,
    w: int,
    h: int,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    rad: float,
    col: tuple[int, int, int],
    max_a: float,
) -> None:
    """Draw a capsule stroke with smooth circular edge falloff."""
    x0 = max(0, int(math.floor(min(ax, bx) - rad - 1.5)))
    x1 = min(w - 1, int(math.ceil(max(ax, bx) + rad + 1.5)))
    y0 = max(0, int(math.floor(min(ay, by) - rad - 1.5)))
    y1 = min(h - 1, int(math.ceil(max(ay, by) + rad + 1.5)))
    for y in range(y0, y1 + 1):
        py = y + 0.5
        row = y * w * 4
        for x in range(x0, x1 + 1):
            d = _dist_seg(x + 0.5, py, ax, ay, bx, by) - rad
            if d < 1.2:
                cov = max(0.0, min(1.0, 0.5 - d / 1.2))
                _blend_px(buf, row + x * 4, col[0], col[1], col[2], cov * max_a)


def _draw_soft_disc(
    buf: bytearray,
    w: int,
    h: int,
    cx: float,
    cy: float,
    rad: float,
    col: tuple[int, int, int],
    alpha: float,
    power: float = 2.0,
) -> None:
    """Additive-free blended radial disc clamped to canvas bounds."""
    ir = int(math.ceil(rad + 1.0))
    y0 = max(0, int(cy) - ir)
    y1 = min(h, int(cy) + ir + 1)
    x0 = max(0, int(cx) - ir)
    x1 = min(w, int(cx) + ir + 1)
    inv_r = 1.0 / max(1e-4, rad)
    for y in range(y0, y1):
        dy = y + 0.5 - cy
        row = y * w * 4
        for x in range(x0, x1):
            d = math.hypot(x + 0.5 - cx, dy) * inv_r
            if d < 1.0:
                _blend_px(buf, row + x * 4, col[0], col[1], col[2], ((1.0 - d) ** power) * alpha)


def render_overlay(
    generator: str,
    params: dict[str, Any],
    ffmpeg_bin: str,
) -> tuple[bytes, int, int, dict[str, Any] | None]:
    """Generate a deterministic static PNG or looping sprite-sheet PNG overlay (< 3 MB).

    Returns `(png_bytes, frame_w, frame_h, sprite_dict_or_None)`.
    """
    seed = int(params.get("seed", 42))
    rng = random.Random(seed)

    # --- Static 1080x1920 vignettes & frame borders ---

    if generator == "vignette":
        gw, gh = 270, 480
        dw, dh = 1080, 1920
        strength = float(params.get("strength", 0.58))
        power = float(params.get("power", 2.0))
        inner = float(params.get("inner", 0.42))
        tint = tuple(int(c) for c in params.get("tint", [6, 8, 12]))
        buf = bytearray(gw * gh * 4)
        for y in range(gh):
            ny = (y + 0.5) / gh * 2.0 - 1.0
            for x in range(gw):
                nx = (x + 0.5) / gw * 2.0 - 1.0
                r = math.hypot(nx * 0.92, ny * 0.86)
                t = max(0.0, (r - inner) / max(0.05, 1.32 - inner))
                a = min(1.0, (min(1.15, t) ** power) * strength)
                idx = (y * gw + x) * 4
                buf[idx : idx + 4] = bytes([tint[0], tint[1], tint[2], int(round(a * 255.0))])
        return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

    if generator == "frame_rec":
        w, h = 1080, 1920
        buf = bytearray(w * h * 4)
        m, arm, th = 62, 108, 9
        # Subtle dark backdrop behind corner L-brackets & center crosshair
        brackets = [
            (m, m, m + arm, m), (m, m, m, m + arm),
            (w - m - arm, m, w - m, m), (w - m, m, w - m, m + arm),
            (m, h - m, m + arm, h - m), (m, h - m - arm, m, h - m),
            (w - m - arm, h - m, w - m, h - m), (w - m, h - m - arm, w - m, h - m),
            # Rule-of-thirds outer ticks & center crosshair
            (w * 0.5 - 28, h * 0.5, w * 0.5 - 10, h * 0.5),
            (w * 0.5 + 10, h * 0.5, w * 0.5 + 28, h * 0.5),
            (w * 0.5, h * 0.5 - 28, w * 0.5, h * 0.5 - 10),
            (w * 0.5, h * 0.5 + 10, w * 0.5, h * 0.5 + 28),
        ]
        for ax, ay, bx, by in brackets:
            _draw_thick_seg(buf, w, h, ax, ay, bx, by, th * 0.5 + 3.0, (10, 12, 18), 0.72)
        for ax, ay, bx, by in brackets:
            _draw_thick_seg(buf, w, h, ax, ay, bx, by, th * 0.5, (255, 255, 255), 0.94)
        # Top-left REC pill badge + glowing dot + crisp segment letters "REC"
        px0, py0, px1, py1 = m + 28, m + 22, m + 228, m + 84
        for y in range(py0, py1):
            row = y * w * 4
            for x in range(px0, px1):
                d = _dist_round_rect(x + 0.5, y + 0.5, (px0 + px1) * 0.5, (py0 + py1) * 0.5, (px1 - px0) * 0.5, (py1 - py0) * 0.5, 18.0)
                if d < 1.2:
                    cov = max(0.0, min(1.0, 0.5 - d / 1.2))
                    _blend_px(buf, row + x * 4, 12, 14, 22, cov * 0.68)
        _draw_soft_disc(buf, w, h, m + 58, m + 53, 22.0, (255, 48, 48), 0.45, power=1.6)
        _draw_soft_disc(buf, w, h, m + 58, m + 53, 12.5, (255, 58, 52), 0.98, power=0.3)
        rx0, ry0 = float(m + 88), float(m + 39)
        rec_segs = [
            # R
            (rx0, ry0, rx0, ry0 + 28), (rx0, ry0, rx0 + 16, ry0), (rx0 + 16, ry0, rx0 + 16, ry0 + 14),
            (rx0, ry0 + 14, rx0 + 16, ry0 + 14), (rx0 + 4, ry0 + 14, rx0 + 17, ry0 + 28),
            # E
            (rx0 + 30, ry0, rx0 + 30, ry0 + 28), (rx0 + 30, ry0, rx0 + 46, ry0),
            (rx0 + 30, ry0 + 14, rx0 + 43, ry0 + 14), (rx0 + 30, ry0 + 28, rx0 + 46, ry0 + 28),
            # C
            (rx0 + 76, ry0, rx0 + 60, ry0), (rx0 + 60, ry0, rx0 + 60, ry0 + 28), (rx0 + 60, ry0 + 28, rx0 + 76, ry0 + 28),
        ]
        for ax, ay, bx, by in rec_segs:
            _draw_thick_seg(buf, w, h, ax, ay, bx, by, 2.3, (255, 255, 255), 0.95)
        return _encode_via_ffmpeg(bytes(buf), w, h, w, h, 1, 1, ffmpeg_bin), w, h, None

    if generator == "frame_cinema":
        w, h = 1080, 1920
        bar_h = int(params.get("bar_h", 216))
        buf = bytearray(w * h * 4)
        for y in range(h):
            top_d = bar_h - y
            bot_d = y - (h - 1 - bar_h)
            if top_d > 0 or bot_d > 0:
                buf[y * w * 4 : (y + 1) * w * 4] = bytes([8, 10, 14, 246]) * w
            elif y in (bar_h, bar_h + 1, h - 1 - bar_h, h - 2 - bar_h):
                buf[y * w * 4 : (y + 1) * w * 4] = bytes([240, 244, 252, 200]) * w
        return _encode_via_ffmpeg(bytes(buf), w, h, w, h, 1, 1, ffmpeg_bin), w, h, None

    if generator == "frame_film":
        gw, gh, dw, dh = 540, 960, 1080, 1920
        buf = bytearray(gw * gh * 4)
        rail, top_m = 46, 32
        hx, hy = gw * 0.5 - rail, gh * 0.5 - top_m
        sprockets = []
        for s in range(11):
            sy = 55.0 + s * ((gh - 110.0) / 10.0)
            sprockets.append((22.0, sy))
            sprockets.append((gw - 22.0, sy))
        for y in range(gh):
            py = y + 0.5
            row = y * gw * 4
            in_mid_y = (top_m + 18) <= y < (gh - top_m - 18)
            x_ranges = (range(0, rail + 18), range(gw - rail - 18, gw)) if in_mid_y else (range(0, gw),)
            near_sp = [sp for sp in sprockets if abs(sp[1] - py) < 22.0]
            for xr in x_ranges:
                for x in xr:
                    px = x + 0.5
                    d_gate = _dist_round_rect(px, py, gw * 0.5, gh * 0.5, hx, hy, 14.0)
                    if d_gate <= -1.2:
                        continue
                    if d_gate <= 1.2:
                        cov = max(0.0, min(1.0, 1.0 - abs(d_gate) / 1.2))
                        _blend_px(buf, row + x * 4, 255, 206, 136, cov * 0.78)
                        continue
                    a_frame = max(0.0, min(1.0, (d_gate + 0.8) / 1.4)) * 0.94
                    if (x < rail or x > gw - rail) and near_sp:
                        d_sp = min(_dist_round_rect(px, py, sx, sy, 10.0, 13.0, 3.5) for sx, sy in near_sp)
                        if d_sp <= 0.0:
                            _blend_px(buf, row + x * 4, 215, 220, 228, 0.24)
                            continue
                        if d_sp <= 1.2:
                            _blend_px(buf, row + x * 4, 255, 168, 72, 0.58)
                            continue
                    _blend_px(buf, row + x * 4, 16, 15, 19, a_frame)
        return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

    if generator == "frame_neon":
        gw, gh, dw, dh = 540, 960, 1080, 1920
        buf = bytearray(gw * gh * 4)
        hw, hh = gw * 0.5 - 24.0, gh * 0.5 - 26.0
        palette = params.get("palette", "default")
        for y in range(gh):
            py = y + 0.5
            v = py / gh
            row = y * gw * 4
            for x in range(gw):
                px = x + 0.5
                u = px / gw
                d = abs(_dist_round_rect(px, py, gw * 0.5, gh * 0.5, hw, hh, 28.0))
                if d > 24.0:
                    continue
                t = 0.5 * (u + v)
                if palette == "gold":
                    nr = int(round(255 - 10 * t))
                    ng = int(round(218 - 88 * t))
                    nb = int(round(72 - 42 * t))
                elif palette == "emerald":
                    nr = int(round(40 + 18 * t))
                    ng = int(round(255 - 35 * t))
                    nb = int(round(160 + 85 * t))
                else:
                    # Cyan -> violet -> hot magenta gradient around perimeter
                    nr = int(round(36 + 219 * t))
                    ng = int(round(238 * (1.0 - 0.72 * t) + 64 * t))
                    nb = int(round(255 - 65 * t))
                idx = row + x * 4
                if d < 18.0:
                    _blend_px(buf, idx, 10, 12, 24, max(0.0, 1.0 - d / 18.0) * 0.78)
                glow = math.exp(-((d / 7.5) ** 2)) * 0.92
                _blend_px(buf, idx, nr, ng, nb, glow)
                if d < 2.2:
                    core = max(0.0, 1.0 - d / 2.2)
                    _blend_px(buf, idx, 244, 252, 255, core * 0.98)
        return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

    if generator == "prism_border":
        gw, gh, dw, dh = 270, 480, 1080, 1920
        buf = bytearray(gw * gh * 4)
        for y in range(gh):
            v = y / (gh - 1)
            ny = abs(v * 2.0 - 1.0) ** 3.2
            for x in range(gw):
                u = x / (gw - 1)
                # Smooth superellipse border distance -> zero diagonal miter creases
                nx = abs(u * 2.0 - 1.0) ** 3.2
                ring = (nx + ny) ** 0.31
                edge = max(0.0, (ring - 0.56) / 0.62)
                a = min(0.70, (edge ** 1.6) * 0.68)
                r = int(round(255 * (1.0 - u) + 52 * u))
                g = int(round(132 * (1.0 - v) + 216 * v * u + 72 * v * (1.0 - u)))
                b = int(round(238 * u + 92 * (1.0 - u)))
                idx = (y * gw + x) * 4
                buf[idx : idx + 4] = bytes([r, g, b, int(round(a * 255.0))])
        return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

    # --- Moving Overlays: 18 Seamless Looping Sprite Sheets ---

    if generator == "film_grain":
        w, h, n_frames, cols, fps = 360, 640, int(params.get("frames", 16)), int(params.get("cols", 4)), float(params.get("fps", 16.0))
        frames = bytearray()
        n_specks = int(params.get("specks", 7200))
        alpha_hi = int(params.get("alpha_hi", 74))
        alpha_lo = int(params.get("alpha_lo", 44))
        warm_tint = bool(params.get("warm", False))
        for _ in range(n_frames):
            fbuf = bytearray(w * h * 4)
            for _ in range(n_specks):
                x = rng.randrange(w)
                y = rng.randrange(h)
                bright = rng.random() > 0.48
                if warm_tint:
                    r_c, g_c, b_c = (250, 232, 198) if bright else (26, 20, 16)
                else:
                    lum = 246 if bright else 18
                    r_c = g_c = b_c = lum
                alpha = alpha_hi if rng.random() > 0.4 else alpha_lo
                idx = (y * w + x) * 4
                fbuf[idx : idx + 4] = bytes([r_c, g_c, b_c, alpha])
                if x + 1 < w and rng.random() < 0.35:
                    fbuf[idx + 4 : idx + 8] = bytes([r_c, g_c, b_c, alpha // 2])
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "dust_scratches":
        w, h = 450, 800
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        n_scr = int(params.get("scratches", 14))
        n_mot = int(params.get("motes", 44))
        n_fib = int(params.get("fibers", 18))
        # Organic broken emulsion nicks, soft gate dust, and wispy curved lint
        scratches = [
            (rng.uniform(28, w - 28), rng.uniform(0, h), rng.uniform(24, 72), rng.choice([1, 2]) * (h / n_frames), rng.choice([True, False]))
            for _ in range(n_scr)
        ]
        motes = [
            (rng.uniform(18, w - 18), rng.uniform(18, h - 18), rng.uniform(2.8, 7.0), rng.uniform(0, 2 * math.pi), rng.random() > 0.45)
            for _ in range(n_mot)
        ]
        fibers = [
            (rng.uniform(30, w - 30), rng.uniform(30, h - 30), rng.uniform(0, 2 * math.pi), rng.uniform(10.0, 24.0), rng.uniform(0, 2 * math.pi), rng.random() > 0.45)
            for _ in range(n_fib)
        ]
        frames = bytearray()
        for f in range(n_frames):
            ang = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for sx0, sy0, slen, svy, bright in scratches:
                fade = max(0.15, 0.55 + 0.45 * math.sin(ang + sx0))
                sx = sx0 + 2.0 * math.sin(ang + sx0)
                sy_top = (sy0 + svy * f) % h
                col = (242, 236, 224) if bright else (20, 18, 22)
                rim = (20, 18, 22) if bright else (238, 234, 224)
                segs = 3
                px_p, py_p = sx, sy_top
                for s in range(1, segs + 1):
                    nx_p = sx + 2.2 * math.sin(s * 1.3 + sx0)
                    ny_p = min(h - 2, sy_top + (slen * s) / segs)
                    _draw_thick_seg(fbuf, w, h, px_p + 0.9, py_p, nx_p + 0.9, ny_p, 0.65, rim, 0.28 * fade)
                    _draw_thick_seg(fbuf, w, h, px_p, py_p, nx_p, ny_p, 0.75, col, 0.58 * fade)
                    px_p, py_p = nx_p, ny_p
            for mx0, my0, mrad, mph, bright in motes:
                fade = max(0.25, 0.65 + 0.35 * math.cos(ang * 2.0 + mph))
                cx = (mx0 + 6.0 * math.cos(ang + mph)) % w
                cy = (my0 + 8.0 * math.sin(ang + mph)) % h
                col = (245, 240, 228) if bright else (18, 18, 20)
                _draw_soft_disc(fbuf, w, h, cx, cy, mrad, col, 0.68 * fade, power=1.6)
            for fx, fy, fang, flen, fph, bright in fibers:
                cx = (fx + 8.0 * math.cos(ang + fph)) % w
                cy = (fy + 10.0 * math.sin(ang + fph * 1.4)) % h
                ang_f = fang + 0.25 * math.sin(ang + fph)
                dx, dy = math.cos(ang_f) * flen, math.sin(ang_f) * flen
                p0 = (cx, cy)
                p1 = (cx + dx * 0.35 - dy * 0.32, cy + dy * 0.35 + dx * 0.32)
                p2 = (cx + dx * 0.72 + dy * 0.18, cy + dy * 0.72 - dx * 0.18)
                p3 = (cx + dx, cy + dy)
                col = (248, 244, 234) if bright else (20, 18, 22)
                rim = (20, 18, 22) if bright else (244, 240, 232)
                for a_pt, b_pt in ((p0, p1), (p1, p2), (p2, p3)):
                    _draw_thick_seg(fbuf, w, h, a_pt[0] + 0.8, a_pt[1] + 0.8, b_pt[0] + 0.8, b_pt[1] + 0.8, 0.65, rim, 0.28)
                    _draw_thick_seg(fbuf, w, h, a_pt[0], a_pt[1], b_pt[0], b_pt[1], 0.7, col, 0.65)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "light_leak":
        gw, gh, dw, dh = 120, 214, 360, 640
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        palette = params.get("palette", "warm")
        pal_map = {
            "warm": ((255, 212, 96), (255, 108, 28), (228, 36, 72)),
            "cool": ((132, 248, 255), (34, 186, 255), (108, 56, 255)),
            "rose": ((255, 180, 152), (255, 56, 138), (186, 38, 224)),
            "emerald": ((148, 255, 196), (34, 218, 146), (20, 136, 255)),
            "violet": ((255, 206, 128), (192, 82, 255), (96, 48, 232)),
            "sunset": ((255, 224, 128), (255, 118, 86), (255, 62, 136)),
            "amber": ((255, 236, 148), (255, 162, 42), (218, 82, 18)),
            "teal": ((156, 255, 214), (16, 232, 178), (24, 148, 232)),
        }
        c1, c2, c3 = pal_map.get(palette, pal_map["rose"])
        frames = bytearray()
        u_coords = [x / gw for x in range(gw)]
        v_coords = [y / gh for y in range(gh)]
        for f in range(n_frames):
            ang = 2.0 * math.pi * f / n_frames
            # Orbit flares around edges/corners so center subject remains legible
            ax1, ay1 = 0.08 + 0.14 * math.cos(ang), 0.10 + 0.14 * math.sin(ang)
            ax2, ay2 = 0.92 - 0.14 * math.sin(ang), 0.86 - 0.16 * math.cos(ang)
            ax3, ay3 = 0.88 - 0.12 * math.cos(ang), 0.16 + 0.16 * math.sin(ang)
            exp1_x = [math.exp(-((u - ax1) ** 2) / 0.11) for u in u_coords]
            exp1_y = [math.exp(-((v - ay1) ** 2) / 0.09) for v in v_coords]
            exp2_x = [math.exp(-((u - ax2) ** 2) / 0.12) for u in u_coords]
            exp2_y = [math.exp(-((v - ay2) ** 2) / 0.10) for v in v_coords]
            exp3_x = [math.exp(-((u - ax3) ** 2) / 0.10) for u in u_coords]
            exp3_y = [math.exp(-((v - ay3) ** 2) / 0.08) for v in v_coords]
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for y in range(gh):
                y1, y2, y3 = exp1_y[y] * 0.72, exp2_y[y] * 0.64, exp3_y[y] * 0.48
                for x in range(gw):
                    w1 = exp1_x[x] * y1
                    w2 = exp2_x[x] * y2
                    w3 = exp3_x[x] * y3
                    tot_w = w1 + w2 + w3
                    denom = tot_w if tot_w > 1e-5 else 1e-5
                    r = int((c1[0] * w1 + c2[0] * w2 + c3[0] * w3) / denom)
                    g = int((c1[1] * w1 + c2[1] * w2 + c3[1] * w3) / denom)
                    b = int((c1[2] * w1 + c2[2] * w2 + c3[2] * w3) / denom)
                    a = int(min(0.84, tot_w) * 255.0)
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = r, g, b, a
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "confetti":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        pal_map = {
            "default": [(255, 64, 88), (255, 206, 42), (42, 214, 134), (48, 166, 255), (196, 86, 255), (255, 136, 40)],
            "gold": [(255, 228, 118), (255, 192, 48), (255, 246, 188), (235, 158, 36)],
            "pastel": [(255, 166, 204), (166, 230, 255), (255, 232, 152), (176, 246, 198), (218, 178, 255)],
            "neon": [(0, 248, 255), (255, 44, 186), (132, 255, 58), (255, 218, 38), (156, 82, 255)],
            "crimson": [(255, 52, 78), (255, 128, 148), (255, 212, 82), (244, 244, 248)],
        }
        colors = pal_map.get(params.get("palette", "default"), pal_map["default"])
        n_pieces = int(params.get("count", 58))
        pieces = [
            (
                rng.uniform(16, w - 16),
                rng.uniform(0, h),
                rng.uniform(8.0, 22.0),
                rng.choice([1, 2]) * (h / n_frames),
                rng.uniform(13.0, 21.0),
                rng.uniform(6.5, 10.5),
                rng.uniform(0, math.pi),
                rng.choice([-1, 1]) * (math.pi / n_frames),
                rng.uniform(0, 2 * math.pi),
                rng.choice(colors),
            )
            for _ in range(n_pieces)
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for x0, y0, sway, vy, pw, ph, a0, va, ph0, col in pieces:
                cx = (x0 + sway * math.sin(cyc + ph0)) % w
                cy = (y0 + vy * f) % h
                ang = a0 + va * f
                ca, sa = math.cos(ang), math.sin(ang)
                rad = int(math.ceil(max(pw, ph))) + 3
                for y in range(max(0, int(cy) - rad), min(h, int(cy) + rad + 1)):
                    dy = y - cy
                    row = y * w * 4
                    for x in range(max(0, int(cx) - rad), min(w, int(cx) + rad + 1)):
                        dx = x - cx
                        lx = abs(dx * ca + dy * sa)
                        ly = abs(-dx * sa + dy * ca)
                        if lx <= pw * 0.5 and ly <= ph * 0.5:
                            fbuf[row + x * 4 : row + x * 4 + 4] = bytes([col[0], col[1], col[2], 245])
                        elif lx <= pw * 0.5 + 1.3 and ly <= ph * 0.5 + 1.3:
                            _blend_px(fbuf, row + x * 4, 18, 20, 28, 0.62)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "sparks":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        palette = params.get("palette", "fire")
        pal_sp = {
            "fire": ((235, 58, 10), lambda d: (255, int(64 + 190 * (1.0 - d)), int(14 + 205 * ((1.0 - d) ** 2.4)))),
            "gold": ((210, 140, 18), lambda d: (255, int(196 + 58 * (1.0 - d)), int(62 + 185 * ((1.0 - d) ** 1.8)))),
            "cyan": ((14, 148, 240), lambda d: (int(68 + 187 * ((1.0 - d) ** 1.8)), int(218 + 37 * (1.0 - d)), 255)),
            "violet": ((142, 40, 236), lambda d: (int(196 + 59 * (1.0 - d)), int(96 + 150 * ((1.0 - d) ** 2.0)), 255)),
            "emerald": ((18, 185, 96), lambda d: (int(78 + 170 * ((1.0 - d) ** 1.8)), 255, int(148 + 102 * ((1.0 - d) ** 1.6)))),
        }
        tail_col, glow_fn = pal_sp.get(palette, pal_sp["fire"])
        sparks = [
            (
                rng.uniform(16, w - 16),
                rng.uniform(0, h),
                rng.uniform(-14.0, 14.0),
                rng.choice([1, 2]) * (h / n_frames),
                rng.uniform(8.0, 18.0),
                rng.uniform(0, 2 * math.pi),
            )
            for _ in range(int(params.get("count", 44)))
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for x0, y0, sway, vy, rad, phase in sparks:
                cx = (x0 + sway * math.sin(cyc + phase)) % w
                cy = (y0 - vy * f) % h
                vx_inst = sway * (2.0 * math.pi / n_frames) * math.cos(cyc + phase)
                vy_inst = -vy
                t_norm = max(1e-4, math.hypot(vx_inst, vy_inst))
                tail_x = cx - (vx_inst / t_norm) * (rad * 1.9)
                tail_y = cy - (vy_inst / t_norm) * (rad * 1.9)
                if 0 <= tail_y < h:
                    _draw_thick_seg(fbuf, w, h, cx, cy, tail_x, tail_y, rad * 0.22, tail_col, 0.65)
                ir = int(math.ceil(rad))
                for y in range(max(0, int(cy) - ir), min(h, int(cy) + ir + 1)):
                    row = y * w * 4
                    for x in range(max(0, int(cx) - ir), min(w, int(cx) + ir + 1)):
                        d = math.hypot(x - cx, y - cy) / rad
                        if d < 1.0:
                            glow = (1.0 - d) ** 1.85
                            gr, gg, gb = glow_fn(d)
                            _blend_px(fbuf, row + x * 4, gr, gg, gb, glow * 0.96)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "speed_lines":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 16.0))
        line_col = tuple(int(c) for c in params.get("color", [255, 255, 255]))
        rim_col = tuple(int(c) for c in params.get("rim_color", [16, 18, 28]))
        cx, cy = w * 0.5, h * 0.5
        n_rays = int(params.get("rays", 48))
        r_inner_min = float(params.get("inner_min", 0.32))
        rays = [
            (2.0 * math.pi * i / n_rays + rng.uniform(-0.022, 0.022), rng.uniform(r_inner_min, r_inner_min + 0.14), rng.uniform(0.014, 0.032))
            for i in range(n_rays)
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            r1 = max(w, h) * 0.65
            for base_a, r_in, half_ang in rays:
                ang = base_a + 0.02 * math.sin(cyc + base_a * 4.0)
                ca, sa = math.cos(ang), math.sin(ang)
                r0 = r_in * min(w, h) + 28.0 * math.sin(cyc + base_a * 5.0)
                nx, ny = -sa, ca
                steps = int((r1 - r0) / 0.75)
                for s in range(steps):
                    t = s / max(1, steps)
                    rr = r0 + (r1 - r0) * t
                    px, py = cx + ca * rr, cy + sa * rr
                    if not (-8 <= px < w + 8 and -8 <= py < h + 8):
                        continue
                    half_w = max(0.8, rr * half_ang * t)
                    tip_fade = min(1.0, t * 2.4)
                    lim = int(half_w) + 2
                    for o in range(-lim, lim + 1):
                        xx, yy = int(px + nx * o), int(py + ny * o)
                        if 0 <= xx < w and 0 <= yy < h:
                            dist = abs(o)
                            idx = (yy * w + xx) * 4
                            if dist <= half_w:
                                fade = max(0.0, 1.0 - dist / (half_w + 0.5)) * tip_fade
                                a_val = int(fade * 242)
                                if a_val > fbuf[idx + 3]:
                                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = line_col[0], line_col[1], line_col[2], a_val
                            elif fbuf[idx + 3] < 165:
                                a_rim = int(tip_fade * 165)
                                if fbuf[idx + 3] < a_rim:
                                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = rim_col[0], rim_col[1], rim_col[2], a_rim
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "snow":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        n_flakes = int(params.get("count", 56))
        rad_min = float(params.get("rad_min", 4.5))
        rad_max = float(params.get("rad_max", 11.5))
        drift_mul = int(params.get("wind", 1))
        flakes = [
            (
                rng.uniform(0, w),
                rng.uniform(0, h),
                rng.choice([-1, 0, 1]) * drift_mul * (w / n_frames),
                rng.choice([1, 2]) * (h / n_frames),
                rng.uniform(10.0, 22.0),
                rng.uniform(rad_min, rad_max),
                rng.uniform(0, 2 * math.pi),
            )
            for _ in range(n_flakes)
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for x0, y0, vx, vy, sway, rad, phase in flakes:
                cx = (x0 + vx * f + sway * math.sin(cyc + phase)) % w
                cy = (y0 + vy * f) % h
                # Cool slate-blue outer rim + crisp snow-white core for light & dark scenes
                _draw_soft_disc(fbuf, w, h, cx, cy, rad + 1.5, (86, 142, 206), 0.58, power=1.4)
                _draw_soft_disc(fbuf, w, h, cx, cy, rad * 0.78, (255, 255, 255), 0.96, power=1.3)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "rain":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 16.0))
        n_drops = int(params.get("count", 72))
        vx_dir = int(params.get("vx_dir", -1))
        len_lo = float(params.get("len_min", 34.0))
        len_hi = float(params.get("len_max", 66.0))
        # Diagonal velocity aligns drop angle and wraps modulo (w, h) cleanly
        drops = [
            (
                rng.uniform(0, w),
                rng.uniform(0, h),
                rng.uniform(len_lo, len_hi),
                rng.choice([2, 3]),
            )
            for _ in range(n_drops)
        ]
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            for x0, y0, length, mult in drops:
                vx = vx_dir * mult * (w / n_frames)
                vy = 2 * mult * (h / n_frames)
                cx = (x0 + vx * f) % w
                cy = (y0 + vy * f) % h
                # Unit direction parallel to (vx, vy)
                norm = math.hypot(vx, vy)
                dx, dy = (vx / norm) * length, (vy / norm) * length
                _draw_thick_seg(fbuf, w, h, cx + 1.3, cy, cx + dx + 1.3, cy + dy, 1.0, (44, 78, 122), 0.65)
                _draw_thick_seg(fbuf, w, h, cx, cy, cx + dx, cy + dy, 0.95, (226, 244, 255), 0.88)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "bokeh":
        gw, gh, w, h = 180, 320, 360, 640
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        pal_b = {
            "default": [(255, 204, 88), (255, 140, 62), (92, 218, 255), (255, 118, 178), (255, 236, 172)],
            "warm": [(255, 214, 112), (255, 162, 64), (255, 242, 188), (255, 122, 82)],
            "pastel": [(255, 176, 212), (168, 226, 255), (218, 192, 255), (255, 236, 186)],
            "neon": [(0, 246, 255), (255, 48, 198), (112, 124, 255), (72, 255, 182)],
        }
        palette = pal_b.get(params.get("palette", "default"), pal_b["default"])
        discs = [
            (
                rng.uniform(10, gw - 10),
                rng.uniform(10, gh - 10),
                rng.uniform(10.0, 22.0),
                rng.uniform(6.0, 13.0),
                rng.uniform(0, 2 * math.pi),
                rng.choice(palette),
            )
            for _ in range(22)
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(gw * gh * 4)
            for x0, y0, rad, drift, ph, col in discs:
                cx = (x0 + drift * math.cos(cyc + ph)) % gw
                cy = (y0 + drift * 1.2 * math.sin(cyc + ph * 1.3)) % gh
                ir = int(math.ceil(rad + 2.0))
                for y in range(max(0, int(cy) - ir), min(gh, int(cy) + ir + 1)):
                    row = y * gw * 4
                    for x in range(max(0, int(cx) - ir), min(gw, int(cx) + ir + 1)):
                        d = math.hypot(x + 0.5 - cx, y + 0.5 - cy) / rad
                        if d < 1.0:
                            rim = math.exp(-(((d - 0.86) / 0.11) ** 2)) * 0.62
                            fill = (1.0 - d * d) * 0.28
                            edge = max(0.0, 1.0 - max(0.0, d - 0.94) / 0.06)
                            _blend_px(fbuf, row + x * 4, col[0], col[1], col[2], (fill + rim) * edge)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "vhs_lines":
        w, h = 360, 640
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 15.0))
        heavy = bool(params.get("heavy", False))
        scan_alpha = 96 if heavy else 72
        band_w = 34 if heavy else 22
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            band_y = (f / n_frames) * h
            jitter = int(round((10.0 if heavy else 6.0) * math.sin(2.0 * math.pi * f / n_frames)))
            for y in range(h):
                row = y * w * 4
                dist_bar = min(abs(y - band_y), h - abs(y - band_y))
                if dist_bar < band_w:
                    t = 1.0 - dist_bar / float(band_w)
                    # Chromatic split tracking bar + static snow speckles
                    col = (48, 232, 255) if y % 3 == 0 else ((255, 64, 192) if y % 3 == 1 else (238, 244, 255))
                    a_bar = int(round((0.30 + 0.35 * t) * 255.0))
                    fbuf[row : row + w * 4] = bytes([col[0], col[1], col[2], a_bar]) * w
                    for _ in range(28 if heavy else 18):
                        sx = (rng.randrange(w) + jitter) % w
                        fbuf[row + sx * 4 : row + sx * 4 + 4] = b"\xff\xff\xff\xd8"
                elif y >= h - (26 if heavy else 18):
                    # Bottom VHS head-switching tear band
                    fbuf[row : row + w * 4] = bytes([28, 32, 42, 165]) * w
                    for _ in range(40 if heavy else 28):
                        sx = rng.randrange(w)
                        fbuf[row + sx * 4 : row + sx * 4 + 4] = b"\xe8\xf6\xff\xd0"
                elif y % 4 == 0:
                    fbuf[row : row + w * 4] = bytes([8, 10, 14, scan_alpha]) * w
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "glitch_bars":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 16.0))
        gpal = {
            "default": [(0, 240, 255), (255, 40, 180), (74, 255, 146), (14, 16, 24), (255, 255, 255)],
            "crimson": [(255, 42, 68), (255, 210, 62), (24, 16, 24), (255, 255, 255)],
            "mono": [(250, 250, 252), (176, 184, 196), (24, 26, 32), (112, 120, 134)],
        }
        gcols = gpal.get(params.get("palette", "default"), gpal["default"])
        # Cyclic smooth bursts around frames 3 and 11, subtle baseline bars around loop wrap (0/15)
        frames = bytearray()
        base_bars = [(180, 12, gcols[0], 140), (540, 10, gcols[1 % len(gcols)], 140)]
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            burst = 0.28 + 0.72 * max(0.0, math.sin(2.0 * cyc - 0.5)) ** 2
            fbuf = bytearray(w * h * 4)
            for by, bh, bcol, ba in base_bars:
                oy = int(round(by + 16.0 * math.sin(cyc + by))) % (h - bh)
                for y in range(oy, oy + bh):
                    row = y * w * 4
                    x0 = int((0.12 + 0.20 * math.sin(cyc)) * w) % w
                    span = w // 2
                    for dx in range(span):
                        xx = (x0 + dx) % w
                        fbuf[row + xx * 4 : row + xx * 4 + 4] = bytes([bcol[0], bcol[1], bcol[2], ba])
            n_bars = int(round(4 + 14 * burst))
            for _ in range(n_bars):
                y0 = rng.randrange(h - 28)
                bh = rng.randint(4, 26)
                x0 = rng.randrange(w - 56)
                bw = rng.randint(48, w - x0)
                col = rng.choice(gcols)
                alpha = int(round((0.48 + 0.44 * burst) * 255))
                seg = bytes([col[0], col[1], col[2], alpha]) * bw
                for y in range(y0, y0 + bh):
                    idx = (y * w + x0) * 4
                    fbuf[idx : idx + bw * 4] = seg
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "flash":
        gw, gh, dw, dh, n_frames, cols, fps = 120, 214, 360, 640, 16, 4, 16.0
        frames = bytearray()
        xs_n = [x / (gw - 1) * 2.0 - 1.0 for x in range(gw)]
        ys_n = [y / (gh - 1) * 2.0 - 1.0 for y in range(gh)]
        flare_x = [math.exp(-abs(nx) * 1.1) for nx in xs_n]
        flare_y = [math.exp(-abs(ny) * 10.5) for ny in ys_n]
        rad_x = [math.exp(-(nx * nx) * 0.95) for nx in xs_n]
        rad_y = [math.exp(-(ny * ny) * 0.65) for ny in ys_n]
        fall_x = [nx * nx for nx in xs_n]
        fall_y = [ny * ny for ny in ys_n]
        for f in range(n_frames):
            phase = ((f - 3) % n_frames) / n_frames
            env = max(0.0, math.exp(-phase * 7.0) - 0.03) if f >= 3 else ((f / 3.0) ** 2.2)
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for y in range(gh):
                ry, fy, vy2 = rad_y[y], flare_y[y], fall_y[y]
                for x in range(gw):
                    rad = rad_x[x] * ry
                    flare = flare_x[x] * fy
                    corner_fade = max(0.0, min(1.0, 1.38 - (fall_x[x] + vy2)))
                    a = min(0.86, env * corner_fade * (0.24 + 0.58 * rad + 0.52 * flare))
                    warm = min(1.0, 0.25 + 0.75 * rad)
                    fbuf[idx] = 255
                    fbuf[idx + 1] = int(226 + 29 * warm)
                    fbuf[idx + 2] = int(152 + 98 * warm)
                    fbuf[idx + 3] = int(a * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "heart_burst":
        w, h = int(params.get("w", 450)), int(params.get("h", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        hpal = {
            "default": [(255, 56, 108), (255, 86, 146), (235, 38, 86)],
            "neon": [(255, 46, 188), (186, 68, 255), (255, 102, 224)],
            "gold": [(255, 208, 72), (255, 146, 86), (255, 232, 138)],
        }
        hcolors = hpal.get(params.get("palette", "default"), hpal["default"])
        hearts = [
            (
                rng.uniform(44, w - 44),
                rng.uniform(200, h - 60),
                rng.uniform(-55, 55),
                rng.uniform(160, 320),
                rng.uniform(17.0, 31.0),
                (i / 24.0 + rng.uniform(-0.02, 0.02)) % 1.0,
                rng.uniform(-0.28, 0.28),
                rng.choice(hcolors),
            )
            for i in range(24)
        ]
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            t_global = f / n_frames
            for x0, y0, drift_x, rise_y, size, ph, tilt, col in hearts:
                u = (t_global + ph) % 1.0
                ease = math.sin(math.pi * u)
                if ease < 0.08:
                    continue
                rad = size * (0.45 + 0.65 * (ease ** 0.55))
                alpha = min(1.0, ease ** 0.75) * 0.94
                cx = x0 + drift_x * u
                cy = y0 - rise_y * u
                ct, st = math.cos(tilt), math.sin(tilt)
                ir = int(math.ceil(rad * 1.4)) + 2
                for y in range(max(0, int(cy) - ir), min(h, int(cy) + ir + 1)):
                    dy = y + 0.5 - cy
                    row = y * w * 4
                    for x in range(max(0, int(cx) - ir), min(w, int(cx) + ir + 1)):
                        dx = x + 0.5 - cx
                        hx = (dx * ct + dy * st) / rad * 1.15
                        hy = -(-dx * st + dy * ct) / rad * 1.15 - 0.12
                        x2, y2 = hx * hx, hy * hy
                        t_val = x2 + y2 - 1.0
                        implicit = t_val * t_val * t_val - x2 * y2 * hy
                        if implicit < 0.35:
                            gx = 6.0 * hx * t_val * t_val - 2.0 * hx * y2 * hy
                            gy = 6.0 * hy * t_val * t_val - 3.0 * x2 * y2
                            gnorm = max(0.25, math.hypot(gx, gy))
                            dist_px = (implicit / gnorm) * (rad / 1.15)
                            if dist_px <= 0.0:
                                cov = max(0.0, min(1.0, 0.5 - dist_px / 1.2))
                                spec = max(0.0, 1.0 - math.hypot(hx + 0.38, hy - 0.38) / 0.55) * 0.35
                                rr = min(255, int(col[0] + (255 - col[0]) * spec))
                                gg = min(255, int(col[1] + (255 - col[1]) * spec))
                                bb = min(255, int(col[2] + (255 - col[2]) * spec))
                                _blend_px(buf=fbuf, idx=row + x * 4, r=rr, g=gg, b=bb, a=cov * alpha)
                            elif dist_px <= 2.4:
                                cov = max(0.0, min(1.0, 1.0 - dist_px / 2.4))
                                _blend_px(buf=fbuf, idx=row + x * 4, r=105, g=14, b=42, a=cov * alpha * 0.85)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "fire_edge":
        gw, gh = 150, 266
        dw = int(params.get("dw", 450))
        dh = int(params.get("dh", 800))
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 14.0))
        palette = params.get("palette", "fire")
        frames = bytearray()
        u_vals = [x / (gw - 1) for x in range(gw)]
        v_vals = [y / (gh - 1) for y in range(gh)]
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(gw * gh * 4)
            # Precompute perimeter height irregularity across columns
            flame_reach_x = [
                0.24
                + 0.14 * math.sin(u * 13.0 + cyc)
                + 0.11 * math.cos(u * 29.0 - 2.0 * cyc)
                + 0.08 * math.sin(u * 47.0 + cyc)
                for u in u_vals
            ]
            idx = 0
            for y in range(gh):
                v = v_vals[y]
                for x in range(gw):
                    u = u_vals[x]
                    reach = flame_reach_x[x]
                    bot = max(0.0, (v - (1.0 - reach)) / max(0.08, reach))
                    side_w = 0.14 + 0.06 * math.sin(v * 21.0 + cyc)
                    side = max(0.0, 1.0 - min(u, 1.0 - u) / side_w) * (0.20 + 0.80 * (v ** 1.4))
                    base = max(bot, side * 0.90)
                    if base <= 0.01:
                        fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = 210, 36, 12, 0
                        idx += 4
                        continue
                    curl = 0.72 + 0.28 * math.sin(u * 35.0 - v * 16.0 - 2.0 * cyc)
                    heat = max(0.0, min(1.0, (base ** 1.1) * curl * 1.15))
                    if palette == "blue":
                        r = min(255, int(18 + 185 * (heat ** 2.6)))
                        g = min(255, int(86 + 158 * (heat ** 1.4)))
                        b = min(255, int(205 + 50 * min(1.0, heat * 1.5)))
                    elif palette == "emerald":
                        r = min(255, int(24 + 170 * (heat ** 2.8)))
                        g = min(255, int(196 + 59 * min(1.0, heat * 1.4)))
                        b = min(255, int(68 + 155 * (heat ** 2.0)))
                    else:
                        r = min(255, int(204 + 51 * min(1.0, heat * 1.5)))
                        g = min(255, int(28 + 215 * (heat ** 1.55)))
                        b = min(255, int(10 + 160 * (heat ** 3.0)))
                    a = min(0.94, (heat ** 1.05) * 0.94)
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = r, g, b, int(a * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "smoke":
        # Smooth organic drifting dry-ice haze + overlapping billowing cloud puffs
        gw, gh, dw, dh = 135, 240, 360, 640
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 10.0))
        sm_pal = {
            "default": ((168, 178, 194), (224, 232, 242), (68, 78, 96)),
            "purple": ((142, 112, 186), (218, 186, 255), (62, 36, 98)),
            "crimson": ((168, 92, 108), (242, 186, 196), (78, 28, 38)),
        }
        base_col, light_col, dark_col = sm_pal.get(params.get("palette", "default"), sm_pal["default"])
        puffs = [
            (
                rng.uniform(-16, gw + 16),
                rng.uniform(gh * 0.56, gh * 1.06),
                rng.uniform(36.0, 68.0),
                rng.uniform(12.0, 26.0),
                rng.uniform(8.0, 16.0),
                rng.uniform(0, 2 * math.pi),
                rng.random() > 0.45,
            )
            for _ in range(36)
        ]
        puffs.extend(
            (
                rng.choice([rng.uniform(-12, 16), rng.uniform(gw - 16, gw + 12)]),
                rng.uniform(gh * 0.30, gh * 0.96),
                rng.uniform(30.0, 56.0),
                rng.uniform(10.0, 18.0),
                rng.uniform(10.0, 20.0),
                rng.uniform(0, 2 * math.pi),
                rng.random() > 0.45,
            )
            for _ in range(12)
        )
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(gw * gh * 4)
            # Soft continuous bottom ground mist base so wisps merge organically without polka-dot gaps
            for y in range(int(gh * 0.48), gh):
                v = max(0.0, (y - gh * 0.48) / (gh * 0.52))
                base_a = int(((v ** 1.7) * 0.34) * 255.0)
                fbuf[y * gw * 4 : (y + 1) * gw * 4] = bytes([base_col[0], base_col[1], base_col[2], base_a]) * gw
            for x0, y0, rad, sx_a, sy_a, ph, light in puffs:
                cx = x0 + sx_a * math.sin(cyc + ph)
                cy = y0 + sy_a * math.cos(cyc + ph * 1.3)
                col = light_col if light else dark_col
                _draw_soft_disc(fbuf, gw, gh, cx, cy, rad, col, 0.22, power=1.7)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    # --- Expanded Streamer Overlay Generators ---

    if generator == "film_8mm":
        gw, gh, dw, dh = 270, 480, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 12.0))
        warm_tint = bool(params.get("warm", True))
        frames = bytearray()
        rail = 22
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            weave_x = 1.6 * math.sin(cyc * 2.0 + 0.4)
            weave_y = 2.4 * math.cos(cyc * 3.0)
            fbuf = bytearray(gw * gh * 4)
            sp_off = ((f * gh) // n_frames) % 96
            sprockets = [-48 + sp_off + k * 96 for k in range(7)]
            for y in range(gh):
                py = y + 0.5 - weave_y
                row = y * gw * 4
                near_sp = [sy for sy in sprockets if abs(sy - py) < 16.0]
                in_mid_y = 18 <= y < gh - 18
                xr_iter = (range(0, rail + 14), range(gw - rail - 14, gw)) if in_mid_y else (range(0, gw),)
                for xr in xr_iter:
                    for x in xr:
                        px = x + 0.5 - weave_x
                        d_gate = _dist_round_rect(px, py, gw * 0.5, gh * 0.5, gw * 0.5 - rail, gh * 0.5 - 16.0, 12.0)
                        if d_gate <= -1.0:
                            continue
                        if d_gate <= 1.2:
                            cov = max(0.0, min(1.0, 1.0 - abs(d_gate) / 1.2))
                            _blend_px(fbuf, row + x * 4, 245, 198, 128 if warm_tint else 230, cov * 0.72)
                            continue
                        if x < rail + 4 and near_sp:
                            d_sp = min(_dist_round_rect(px, py, 12.0, float(sy), 6.5, 11.0, 2.5) for sy in near_sp)
                            if d_sp <= 0.0:
                                _blend_px(fbuf, row + x * 4, 232, 224, 210, 0.20)
                                continue
                        _blend_px(fbuf, row + x * 4, 18, 15, 14, 0.90)
            # Subtle film flicker + hair nicks
            for _ in range(18):
                hx, hy = rng.randrange(rail + 8, gw - rail - 8), rng.randrange(20, gh - 20)
                _draw_soft_disc(fbuf, gw, gh, hx, hy, rng.uniform(1.0, 2.4), (242, 232, 210) if rng.random() > 0.4 else (24, 20, 18), 0.55)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "film_burn":
        gw, gh, dw, dh = 120, 214, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 14.0))
        palette = params.get("palette", "amber")
        fb_pal = {
            "amber": ((255, 242, 168), (255, 118, 22), (206, 24, 12)),
            "rose": ((255, 226, 218), (255, 62, 128), (186, 18, 92)),
            "cool": ((206, 252, 255), (42, 186, 255), (56, 48, 216)),
        }
        c_core, c_mid, c_edge = fb_pal.get(palette, fb_pal["amber"])
        us = [x / (gw - 1) for x in range(gw)]
        vs = [y / (gh - 1) for y in range(gh)]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            env = 0.25 + 0.75 * (0.5 - 0.5 * math.cos(cyc)) ** 1.4
            px1 = 0.10 + 0.22 * math.sin(cyc)
            py1 = 0.22 + 0.42 * (0.5 + 0.5 * math.sin(cyc - 0.7))
            px2 = 0.90 - 0.20 * math.cos(cyc)
            py2 = 0.78 - 0.36 * (0.5 + 0.5 * math.cos(cyc + 0.5))
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for v in vs:
                for u in us:
                    b1 = math.exp(-(((u - px1) ** 2) / 0.10 + ((v - py1) ** 2) / 0.14))
                    b2 = math.exp(-(((u - px2) ** 2) / 0.09 + ((v - py2) ** 2) / 0.16)) * 0.85
                    burn = min(1.0, max(0.0, (b1 + b2) * env * 1.25 - 0.08) / 0.92)
                    if burn > 0.55:
                        t = (burn - 0.55) / 0.45
                        r = int(c_mid[0] + (c_core[0] - c_mid[0]) * t)
                        g = int(c_mid[1] + (c_core[1] - c_mid[1]) * t)
                        b = int(c_mid[2] + (c_core[2] - c_mid[2]) * t)
                    else:
                        t = burn / 0.55
                        r = int(c_edge[0] + (c_mid[0] - c_edge[0]) * t)
                        g = int(c_edge[1] + (c_mid[1] - c_edge[1]) * t)
                        b = int(c_edge[2] + (c_mid[2] - c_edge[2]) * t)
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = r, g, b, int(min(0.88, burn * 0.88) * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "vhs_rec":
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 10.0))
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            # Subtle interlaced scanlines + corner brackets
            for y in range(0, h, 4):
                fbuf[y * w * 4 : (y + 1) * w * 4] = b"\x0a\x0c\x12\x30" * w
            for ax, ay, bx, by in ((26, 26, 62, 26), (26, 26, 26, 62), (w - 62, 26, w - 26, 26), (w - 26, 26, w - 26, 62), (26, h - 26, 62, h - 26), (26, h - 62, 26, h - 26), (w - 62, h - 26, w - 26, h - 26), (w - 26, h - 62, w - 26, h - 26)):
                _draw_thick_seg(fbuf, w, h, ax, ay, bx, by, 1.8, (238, 244, 255), 0.86)
            # Blinking red dot + PLAY arrow triangle
            if (f % 10) < 6:
                _draw_soft_disc(fbuf, w, h, 52, 54, 13.0, (255, 42, 48), 0.45, power=1.6)
                _draw_soft_disc(fbuf, w, h, 52, 54, 7.5, (255, 58, 52), 0.96, power=0.35)
            # Clean segment digits "REC" top-left & "PLAY >" top-right
            for ax, ay, bx, by in ((72, 46, 72, 62), (72, 46, 82, 46), (82, 46, 82, 54), (72, 54, 82, 54), (75, 54, 83, 62), (90, 46, 90, 62), (90, 46, 99, 46), (90, 54, 97, 54), (90, 62, 99, 62), (107, 46, 117, 46), (107, 46, 107, 62), (107, 62, 117, 62)):
                _draw_thick_seg(fbuf, w, h, ax, ay, bx, by, 1.4, (244, 248, 255), 0.94)
            for ty in range(46, 63):
                half = 8 - abs(ty - 54)
                for tx in range(w - 56, w - 56 + max(1, half)):
                    _blend_px(fbuf, (ty * w + tx) * 4, 244, 248, 255, 0.92)
            # Drifting VHS tracking glitch line
            bar_y = (f * h) // n_frames
            for dy in range(-4, 5):
                yy = (bar_y + dy) % h
                row = yy * w * 4
                fbuf[row : row + w * 4] = (b"\x40\xf0\xff\x66" if dy % 2 == 0 else b"\xff\x40\xc8\x58") * w
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "fog_drift":
        gw, gh, dw, dh = 135, 240, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 10.0))
        mode = params.get("mode", "ground")
        fcol = tuple(int(c) for c in params.get("color", [222, 232, 244]))
        y_lo = gh * (0.48 if mode == "ground" else 0.34)
        y_hi = gh * 0.96
        rad_hi = 70.0 if mode == "ground" else 56.0
        banks = [
            (
                rng.uniform(0, gw),
                rng.uniform(y_lo, y_hi),
                rng.choice([1, 2]) * (gw / n_frames),
                rng.uniform(34.0, rad_hi),
                rng.uniform(5.0, 10.0),
                rng.uniform(0, 2 * math.pi),
            )
            for _ in range(26 if mode == "ground" else 22)
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(gw * gh * 4)
            if mode == "ground":
                y0_fog = int(gh * 0.62)
                for y in range(y0_fog, gh):
                    v = (y - y0_fog) / max(1, gh - y0_fog)
                    base_a = int(((v ** 1.8) * 0.24) * 255.0)
                    fbuf[y * gw * 4 : (y + 1) * gw * 4] = bytes([fcol[0], fcol[1], fcol[2], base_a]) * gw
            for x0, y0, vx, rad, sy_amp, ph in banks:
                cx = (x0 + vx * f) % gw
                cy = y0 + sy_amp * math.sin(cyc + ph)
                for wrap_x in (cx - gw, cx, cx + gw):
                    if -rad <= wrap_x <= gw + rad:
                        _draw_soft_disc(fbuf, gw, gh, wrap_x, cy, rad, fcol, 0.22, power=1.8)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "weather_sunbeams":
        gw, gh, dw, dh = 120, 214, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 10.0))
        col = tuple(int(c) for c in params.get("color", [255, 224, 148]))
        us = [x / gw for x in range(gw)]
        vs = [y / gh for y in range(gh)]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for v in vs:
                fade_y = max(0.0, 1.0 - v * 1.05) ** 1.15
                for u in us:
                    diag = u * 0.85 - v * 0.42
                    beam = (
                        0.45 * (0.5 + 0.5 * math.sin(diag * 19.0 + cyc)) ** 2.2
                        + 0.35 * (0.5 + 0.5 * math.cos(diag * 31.0 - cyc)) ** 2.6
                        + 0.20 * math.exp(-((u - 0.12) ** 2 + (v - 0.06) ** 2) / 0.12)
                    )
                    a = min(0.72, max(0.0, fade_y * beam * 0.78))
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = col[0], col[1], col[2], int(a * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "stars_twinkle":
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 12.0))
        spal = {
            "gold": [(255, 224, 96), (255, 246, 198), (255, 188, 62)],
            "pastel": [(255, 178, 218), (168, 228, 255), (255, 236, 168), (212, 186, 255)],
            "neon": [(0, 248, 255), (255, 62, 206), (255, 238, 92)],
            "white": [(255, 255, 255), (222, 238, 255)],
        }
        colors = spal.get(params.get("palette", "gold"), spal["gold"])
        stamps: list[tuple[int, int, bytes]] = []
        for col in colors:
            for sz in (22, 30, 38):
                sb = bytearray(sz * sz * 4)
                half = sz * 0.5
                for y in range(sz):
                    dy = abs(y + 0.5 - half) / half
                    for x in range(sz):
                        dx = abs(x + 0.5 - half) / half
                        d_glow = math.hypot(dx, dy)
                        if d_glow < 1.0:
                            arm = max(0.0, 1.0 - (min(dx, dy) * 3.8 + max(dx, dy) * 0.85))
                            core = max(0.0, 1.0 - d_glow * 2.4) ** 1.5
                            val = min(1.0, arm * 0.95 + core * 0.85)
                            if val > 0.02:
                                _blend_px(sb, (y * sz + x) * 4, col[0], col[1], col[2], val)
                stamps.append((sz, sz, bytes(sb)))
        stars = [
            (rng.uniform(24, w - 24), rng.uniform(24, h - 24), rng.uniform(0, 2 * math.pi), rng.choice([1.0, 2.0]), rng.randrange(len(stamps)))
            for _ in range(int(params.get("count", 38)))
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for cx, cy, ph, mult, sidx in stars:
                tw = 0.25 + 0.75 * (0.5 + 0.5 * math.sin(mult * cyc + ph)) ** 2.0
                sw, sh, st = stamps[sidx]
                _blit_stamp(fbuf, w, h, st, sw, sh, cx, cy, tw)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "money_rain":
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 14.0))
        mode = params.get("mode", "mix")
        # Build crisp 38x24 green bill stamp and 24x24 gold coin stamp
        bw, bh = 40, 24
        bill = bytearray(bw * bh * 4)
        for y in range(bh):
            for x in range(bw):
                d = _dist_round_rect(x + 0.5, y + 0.5, bw * 0.5, bh * 0.5, bw * 0.45, bh * 0.44, 3.0)
                if d <= 0.0:
                    border = d > -2.5
                    center = math.hypot((x + 0.5 - bw * 0.5) / 6.5, (y + 0.5 - bh * 0.5) / 5.5) < 1.0
                    c = (212, 248, 206) if border else ((232, 250, 214) if center else (62, 168, 78))
                    _blend_px(bill, (y * bw + x) * 4, c[0], c[1], c[2], 0.96)
                elif d <= 1.5:
                    _blend_px(bill, (y * bw + x) * 4, 20, 62, 28, 0.78)
        cw = 26
        coin = bytearray(cw * cw * 4)
        for y in range(cw):
            for x in range(cw):
                d = math.hypot(x + 0.5 - cw * 0.5, y + 0.5 - cw * 0.5) - cw * 0.42
                if d <= 0.0:
                    ring = abs(d + 3.0) < 1.2
                    c = (255, 244, 178) if ring else (255, 198, 42)
                    _blend_px(coin, (y * cw + x) * 4, c[0], c[1], c[2], 0.98)
                elif d <= 1.6:
                    _blend_px(coin, (y * cw + x) * 4, 128, 78, 8, 0.78)
        bill_s, coin_s = bytes(bill), bytes(coin)
        items = [
            (
                rng.uniform(20, w - 20),
                rng.uniform(0, h),
                rng.uniform(10.0, 22.0),
                rng.choice([1, 2]) * (h / n_frames),
                rng.uniform(0, 2 * math.pi),
                (rng.random() > 0.45) if mode == "mix" else (mode == "coins"),
            )
            for _ in range(int(params.get("count", 30)))
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for x0, y0, sway, vy, ph, is_coin in items:
                cx = (x0 + sway * math.sin(cyc + ph)) % w
                cy = (y0 + vy * f) % h
                if is_coin:
                    _blit_stamp(fbuf, w, h, coin_s, cw, cw, cx, cy, 0.95)
                else:
                    _blit_stamp(fbuf, w, h, bill_s, bw, bh, cx, cy, 0.95)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "bubbles_rise":
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 12.0))
        bubbles_stamps: list[tuple[int, bytes]] = []
        for rad in (14, 20, 26, 32):
            sz = rad * 2 + 4
            sb = bytearray(sz * sz * 4)
            mid = sz * 0.5
            for y in range(sz):
                dy = (y + 0.5 - mid) / rad
                for x in range(sz):
                    dx = (x + 0.5 - mid) / rad
                    r_n = math.hypot(dx, dy)
                    if r_n < 1.0:
                        rim = max(0.0, (r_n ** 3.8) * 0.85)
                        spec = math.exp(-((dx + 0.42) ** 2 + (dy + 0.42) ** 2) / 0.05) * 0.92
                        irid_r = int(170 + 85 * (0.5 + 0.5 * math.sin(dx * 3.0 + dy * 2.0)))
                        irid_g = int(218 + 37 * (0.5 + 0.5 * math.cos(dx * 2.0 - dy * 3.0)))
                        irid_b = 255
                        a = min(0.95, 0.14 + rim + spec)
                        if spec > 0.25:
                            rr, gg, bb = 255, 255, 255
                        else:
                            rr, gg, bb = irid_r, irid_g, irid_b
                        _blend_px(sb, (y * sz + x) * 4, rr, gg, bb, a)
            bubbles_stamps.append((sz, bytes(sb)))
        parts = [
            (rng.uniform(22, w - 22), rng.uniform(0, h), rng.uniform(8.0, 18.0), rng.choice([1, 2]) * (h / n_frames), rng.uniform(0, 2 * math.pi), rng.randrange(len(bubbles_stamps)))
            for _ in range(int(params.get("count", 28)))
        ]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(w * h * 4)
            for x0, y0, sway, vy, ph, bidx in parts:
                cx = (x0 + sway * math.sin(cyc + ph)) % w
                cy = (y0 - vy * f) % h
                sz, st = bubbles_stamps[bidx]
                _blit_stamp(fbuf, w, h, st, sz, sz, cx, cy, 0.92)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "game_hitmarker":
        w, h = 360, 640
        n_frames = int(params.get("frames", 18))
        cols = int(params.get("cols", 6))
        fps = float(params.get("fps", 18.0))
        hm_pal = {"white": (255, 255, 255), "crit": (255, 52, 62), "gold": (255, 212, 48), "cyan": (48, 242, 255)}
        col = hm_pal.get(params.get("palette", "white"), hm_pal["white"])
        cx, cy = w * 0.5, h * 0.5
        frames = bytearray()
        for f in range(n_frames):
            t = f / max(1, n_frames - 1)
            kick = math.sin(math.pi * min(1.0, t * 1.4))
            alpha = max(0.22, 1.0 - 0.55 * (t ** 1.4))
            r0 = 14.0 + 18.0 * kick
            r1 = r0 + 28.0 + 10.0 * kick
            fbuf = bytearray(w * h * 4)
            for sx_dir, sy_dir in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
                s = 0.70710678
                ax, ay = cx + sx_dir * r0 * s, cy + sy_dir * r0 * s
                bx, by = cx + sx_dir * r1 * s, cy + sy_dir * r1 * s
                _draw_thick_seg(fbuf, w, h, ax, ay, bx, by, 5.2, (12, 14, 20), alpha * 0.75)
                _draw_thick_seg(fbuf, w, h, ax, ay, bx, by, 3.0, col, alpha)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "game_scanlines":
        w, h = 360, 640
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 12.0))
        spal = {"green": (72, 255, 138), "cyan": (48, 232, 255), "magenta": (255, 68, 212), "amber": (255, 186, 48)}
        col = spal.get(params.get("palette", "cyan"), spal["cyan"])
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            sweep = (f / n_frames) * h
            for y in range(0, h, 3):
                dist = min(abs(y - sweep), h - abs(y - sweep))
                boost = max(0.0, 1.0 - dist / 48.0)
                row = y * w * 4
                if boost > 0.05:
                    a_b = int(round((0.18 + 0.36 * boost) * 255.0))
                    fbuf[row : row + w * 4] = bytes([col[0], col[1], col[2], a_b]) * w
                else:
                    fbuf[row : row + w * 4] = b"\x08\x0a\x10\x46" * w
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "game_hud":
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 12.0))
        hpal = {"cyan": (48, 236, 255), "amber": (255, 186, 42), "emerald": (56, 244, 152), "crimson": (255, 58, 76)}
        col = hpal.get(params.get("palette", "cyan"), hpal["cyan"])
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            pulse = 0.65 + 0.35 * math.sin(cyc)
            fbuf = bytearray(w * h * 4)
            # Corner brackets + HUD bars
            m, arm = 24, 52
            segs = [
                (m, m, m + arm, m), (m, m, m, m + arm),
                (w - m - arm, m, w - m, m), (w - m, m, w - m, m + arm),
                (m, h - m, m + arm, h - m), (m, h - m - arm, m, h - m),
                (w - m - arm, h - m, w - m, h - m), (w - m, h - m - arm, w - m, h - m),
                # Side telemetry ticks
                (14, h * 0.35, 24, h * 0.35), (14, h * 0.50, 28, h * 0.50), (14, h * 0.65, 24, h * 0.65),
                (w - 24, h * 0.35, w - 14, h * 0.35), (w - 28, h * 0.50, w - 14, h * 0.50), (w - 24, h * 0.65, w - 14, h * 0.65),
            ]
            for ax, ay, bx, by in segs:
                _draw_thick_seg(fbuf, w, h, ax, ay, bx, by, 3.2, (8, 12, 18), 0.7)
                _draw_thick_seg(fbuf, w, h, ax, ay, bx, by, 1.8, col, 0.88 * pulse)
            # Top health/shield bar outline + moving energy bar
            bar_w = int(60 + 50 * (0.5 + 0.5 * math.sin(cyc)))
            _draw_thick_seg(fbuf, w, h, 36, 40, 156, 40, 5.0, (12, 16, 24), 0.72)
            _draw_thick_seg(fbuf, w, h, 38, 40, 38 + bar_w, 40, 3.0, col, 0.94)
            # Sweeping target reticle ticks around center
            ang = cyc
            for k in range(4):
                a = ang + k * (math.pi * 0.5)
                r0, r1 = 36.0, 52.0
                _draw_thick_seg(fbuf, w, h, w * 0.5 + math.cos(a) * r0, h * 0.5 + math.sin(a) * r0, w * 0.5 + math.cos(a) * r1, h * 0.5 + math.sin(a) * r1, 1.6, col, 0.65)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "game_low_health":
        gw, gh, dw, dh = 135, 240, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 14.0))
        col = tuple(int(c) for c in params.get("color", [236, 18, 32]))
        us = [(x + 0.5) / gw * 2.0 - 1.0 for x in range(gw)]
        vs = [(y + 0.5) / gh * 2.0 - 1.0 for y in range(gh)]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            # Double-beat lub-dub pulse
            hb = max(0.0, math.sin(cyc)) ** 2 * 0.65 + max(0.0, math.sin(cyc - 0.8)) ** 4 * 0.35
            strength = 0.45 + 0.45 * hb
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for ny in vs:
                for nx in us:
                    ang = math.atan2(ny, nx)
                    ripple = 0.06 * math.sin(ang * 14.0 + cyc) + 0.04 * math.cos(ang * 23.0 - cyc)
                    r = math.hypot(nx * 0.94, ny * 0.86) + ripple
                    t = max(0.0, (r - 0.48) / 0.72)
                    a = min(0.92, (min(1.2, t) ** 1.75) * strength)
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = col[0], col[1], col[2], int(a * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "game_victory_rays":
        gw, gh, dw, dh = 135, 240, 360, 640
        n_frames = int(params.get("frames", 24))
        cols = int(params.get("cols", 6))
        fps = float(params.get("fps", 14.0))
        vpal = {"gold": (255, 214, 72), "cyan": (64, 236, 255), "rainbow": None, "crimson": (255, 68, 96)}
        mode = params.get("palette", "gold")
        base_col = vpal.get(mode, vpal["gold"])
        cy_frac = float(params.get("cy", 0.36))
        n_beams = 12
        rb_cols = [(255, 76, 108), (255, 198, 56), (76, 242, 138), (56, 224, 255), (178, 92, 255), (255, 92, 204)]
        frames = bytearray()
        for f in range(n_frames):
            rot = (2.0 * math.pi / n_beams) * (f / n_frames)
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for y in range(gh):
                dy = (y / gh) - cy_frac
                for x in range(gw):
                    dx = (x / gw) - 0.5
                    dist = math.hypot(dx * 0.9, dy * 1.4)
                    ang = math.atan2(dy, dx) + rot
                    beam = max(0.0, math.sin(ang * n_beams)) ** 2.4
                    halo = math.exp(-(dist * dist) / 0.16) * 0.55
                    radial_fade = min(1.0, max(0.0, 1.0 - dist * 0.45)) * min(1.0, dist * 4.5)
                    a = min(0.76, (beam * radial_fade * 0.62 + halo * 0.48))
                    if mode == "rainbow":
                        rr, gg, bb = rb_cols[int(math.floor(ang * n_beams / (2.0 * math.pi))) % 6]
                    else:
                        rr, gg, bb = base_col
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = rr, gg, bb, int(a * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "frame_themed":
        gw, gh, dw, dh = 540, 960, 1080, 1920
        style = params.get("style", "minimal")
        col = tuple(int(c) for c in params.get("color", [246, 248, 252]))
        buf = bytearray(gw * gh * 4)

        if style == "phone":
            hw, hh = gw * 0.5 - 16.0, gh * 0.5 - 18.0
            for y in range(gh):
                py = y + 0.5
                row = y * gw * 4
                for x in range(gw):
                    px = x + 0.5
                    d_out = _dist_round_rect(px, py, gw * 0.5, gh * 0.5, hw + 10.0, hh + 10.0, 48.0)
                    d_in = _dist_round_rect(px, py, gw * 0.5, gh * 0.5, hw - 10.0, hh - 10.0, 38.0)
                    if d_in < -1.0 and py > 72.0 and py < gh - 40.0:
                        continue
                    if d_in >= -1.0:
                        # Metallic bezel rim
                        edge_hi = 1.0 - min(1.0, abs(d_out + 2.0) / 3.0)
                        c = (120, 130, 148) if edge_hi > 0.3 else (18, 20, 26)
                        cov = max(0.0, min(1.0, 1.0 - d_out / 1.5)) if d_out > -1.0 else max(0.0, min(1.0, (d_in + 1.0) / 1.8))
                        _blend_px(buf, row + x * 4, c[0], c[1], c[2], cov * 0.96)
                    # Top speaker/camera pill cutout + speaker slit
                    d_pill = _dist_round_rect(px, py, gw * 0.5, 48.0, 56.0, 13.0, 13.0)
                    if d_pill <= 1.0:
                        cov = max(0.0, min(1.0, 0.5 - d_pill / 1.2))
                        _blend_px(buf, row + x * 4, 14, 16, 22, cov * 0.96)
                    # Bottom home bar
                    d_home = _dist_round_rect(px, py, gw * 0.5, gh - 24.0, 82.0, 3.0, 3.0)
                    if d_home <= 1.0:
                        cov = max(0.0, min(1.0, 0.5 - d_home / 1.2))
                        _blend_px(buf, row + x * 4, 240, 244, 250, cov * 0.85)
            return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

        if style == "polaroid":
            pad_x, pad_top, pad_bot = 36, 44, 178
            paper = tuple(int(c) for c in params.get("paper", [246, 243, 236]))
            for y in range(gh):
                row = y * gw * 4
                for x in range(gw):
                    if pad_x <= x < gw - pad_x and pad_top <= y < gh - pad_bot:
                        # Thin inner drop-shadow edge inside aperture
                        if x < pad_x + 4 or x >= gw - pad_x - 4 or y < pad_top + 4 or y >= gh - pad_bot - 4:
                            _blend_px(buf, row + x * 4, 28, 24, 20, 0.28)
                        continue
                    buf[row + x * 4 : row + x * 4 + 4] = bytes([paper[0], paper[1], paper[2], 248])
            return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

        if style == "torn_paper":
            paper = tuple(int(c) for c in params.get("paper", [246, 242, 232]))
            top_e = [34.0 + 12.0 * math.sin(x * 0.09) + 6.0 * math.cos(x * 0.23) + 3.0 * math.sin(x * 0.57) for x in range(gw)]
            bot_e = [gh - 34.0 + 12.0 * math.cos(x * 0.08 + 1.0) + 6.0 * math.sin(x * 0.27) for x in range(gw)]
            left_e = [28.0 + 10.0 * math.sin(y * 0.08) + 5.0 * math.cos(y * 0.25) for y in range(gh)]
            right_e = [gw - 28.0 + 10.0 * math.cos(y * 0.09 + 0.7) + 5.0 * math.sin(y * 0.29) for y in range(gh)]
            for y in range(gh):
                row = y * gw * 4
                lx, rx = left_e[y], right_e[y]
                for x in range(gw):
                    d = min(x - lx, rx - x, y - top_e[x], bot_e[x] - y)
                    if d < 0.0:
                        _blend_px(buf, row + x * 4, paper[0], paper[1], paper[2], 0.96)
                    elif d < 5.0:
                        # Deckled paper shadow edge
                        _blend_px(buf, row + x * 4, 34, 28, 22, (1.0 - d / 5.0) * 0.42)
            return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

        if style == "comic":
            # Bold comic panel outer black border + crisp inner keyline + corner halftone dots
            bw = 26
            for y in range(gh):
                row = y * gw * 4
                in_y = bw + 6 <= y < gh - bw - 6
                for x in range(gw):
                    in_x = bw + 6 <= x < gw - bw - 6
                    if not (in_x and in_y):
                        is_key = (bw - 4 <= x < bw and bw - 4 <= y < gh - bw + 4) or (gw - bw <= x < gw - bw + 4 and bw - 4 <= y < gh - bw + 4) or (bw - 4 <= y < bw and bw - 4 <= x < gw - bw + 4) or (gh - bw <= y < gh - bw + 4 and bw - 4 <= x < gw - bw + 4)
                        buf[row + x * 4 : row + x * 4 + 4] = bytes([col[0], col[1], col[2], 250]) if is_key else b"\x0e\x10\x16\xf6"
            # Subtle comic halftone dots in corners
            for gy in range(bw + 14, bw + 96, 16):
                for gx in range(bw + 14, bw + 96, 16):
                    rad = max(1.0, 5.5 - ((gx - bw) + (gy - bw)) * 0.038)
                    _draw_soft_disc(buf, gw, gh, gx, gy, rad, (14, 16, 22), 0.72, power=0.4)
                    _draw_soft_disc(buf, gw, gh, gw - gx, gh - gy, rad, (14, 16, 22), 0.72, power=0.4)
            return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

        # Default "minimal": sleek ultra-clean thin perimeter border with subtle corner bevels
        th = float(params.get("thickness", 6.0))
        hw, hh = gw * 0.5 - 24.0, gh * 0.5 - 28.0
        for y in range(gh):
            py = y + 0.5
            row = y * gw * 4
            for x in range(gw):
                px = x + 0.5
                d = abs(_dist_round_rect(px, py, gw * 0.5, gh * 0.5, hw, hh, 24.0))
                if d < th + 1.5:
                    cov = max(0.0, min(1.0, 1.0 - max(0.0, d - th * 0.45) / (th * 0.55 + 1.0)))
                    _blend_px(buf, row + x * 4, col[0], col[1], col[2], cov * 0.92)
        return _encode_via_ffmpeg(bytes(buf), gw, gh, dw, dh, 1, 1, ffmpeg_bin), dw, dh, None

    if generator == "lightning_arc":
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 16.0))
        lpal = {"electric": (128, 232, 255), "violet": (210, 138, 255), "gold": (255, 224, 96)}
        col = lpal.get(params.get("palette", "electric"), lpal["electric"])
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            # Active bolt flashes periodically around 0.25 and 0.72 of loop
            flash_pow = max(0.0, math.sin(2.0 * cyc - 0.6)) ** 1.8
            fbuf = bytearray(w * h * 4)
            n_bolts = 2 if flash_pow > 0.35 else 1
            for b_i in range(n_bolts):
                alpha = min(0.95, 0.28 + 0.70 * flash_pow)
                left_side = (b_i % 2) == 0
                x_cur = rng.uniform(14, 72) if left_side else rng.uniform(w - 72, w - 14)
                y_cur = rng.uniform(18, 95)
                steps = 11
                for s in range(steps):
                    nx = max(8.0, min(w - 8.0, x_cur + rng.uniform(-34, 42) * (1 if left_side else -1) + rng.uniform(-16, 16)))
                    ny = min(h - 16.0, y_cur + (h * 0.75) / steps + rng.uniform(-10, 18))
                    _draw_thick_seg(fbuf, w, h, x_cur, y_cur, nx, ny, 7.0, col, 0.36 * alpha)
                    _draw_thick_seg(fbuf, w, h, x_cur, y_cur, nx, ny, 2.2, (248, 252, 255), 0.96 * alpha)
                    if rng.random() < 0.45:
                        bx = max(8.0, min(w - 8.0, nx + rng.uniform(18, 52) * (1 if left_side else -1)))
                        by = min(h - 16.0, ny + rng.uniform(18, 56))
                        _draw_thick_seg(fbuf, w, h, nx, ny, bx, by, 4.0, col, 0.26 * alpha)
                        _draw_thick_seg(fbuf, w, h, nx, ny, bx, by, 1.3, (245, 250, 255), 0.85 * alpha)
                    x_cur, y_cur = nx, ny
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "shockwave_ring":
        gw, gh, dw, dh = 180, 320, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 16.0))
        spal = {"cyan": (64, 238, 255), "magenta": (255, 68, 212), "gold": (255, 214, 72)}
        col = spal.get(params.get("palette", "cyan"), spal["cyan"])
        cx, cy = gw * 0.5, gh * 0.5
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(gw * gh * 4)
            t1 = f / n_frames
            t2 = ((f + n_frames // 2) % n_frames) / n_frames
            for t in (t1, t2):
                rad = 12.0 + t * max(gw, gh) * 0.56
                ring_w = 10.0 + t * 14.0
                fade = math.sin(math.pi * t) ** 0.75
                ir_lo, ir_hi = max(0.0, rad - ring_w), rad + ring_w
                for y in range(gh):
                    dy = y + 0.5 - cy
                    row = y * gw * 4
                    for x in range(gw):
                        d = math.hypot(x + 0.5 - cx, dy)
                        if ir_lo <= d <= ir_hi:
                            g_ring = math.exp(-(((d - rad) / (ring_w * 0.36)) ** 2))
                            a = g_ring * fade * 0.88
                            if g_ring > 0.72:
                                _blend_px(fbuf, row + x * 4, 250, 254, 255, a)
                            else:
                                _blend_px(fbuf, row + x * 4, col[0], col[1], col[2], a * 0.85)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "glitch_blocks":
        w, h = 360, 640
        n_frames = int(params.get("frames", 16))
        cols = int(params.get("cols", 4))
        fps = float(params.get("fps", 14.0))
        bpal = {
            "cyber": [(0, 245, 255), (255, 44, 186), (146, 68, 255), (16, 18, 26), (242, 248, 255)],
            "matrix": [(38, 255, 118), (12, 168, 72), (16, 26, 20), (220, 255, 232)],
        }
        gcols = bpal.get(params.get("palette", "cyber"), bpal["cyber"])
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            burst = 0.25 + 0.75 * max(0.0, math.sin(2.0 * cyc)) ** 2
            fbuf = bytearray(w * h * 4)
            n_blk = int(round(8 + 22 * burst))
            for _ in range(n_blk):
                bw = rng.choice([16, 24, 36, 48, 64])
                bh = rng.choice([8, 12, 16, 24, 36])
                x0 = rng.randrange(0, w - bw)
                y0 = rng.randrange(0, h - bh)
                col = rng.choice(gcols)
                a = int((0.42 + 0.46 * burst) * 255.0)
                seg = bytes([col[0], col[1], col[2], a]) * bw
                for yy in range(y0, y0 + bh):
                    idx = (yy * w + x0) * 4
                    fbuf[idx : idx + bw * 4] = seg
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "energy_aura":
        gw, gh, dw, dh = 135, 240, 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 14.0))
        apal = {
            "blue": ((196, 248, 255), (36, 178, 255)),
            "gold": ((255, 248, 186), (255, 192, 24)),
            "crimson": ((255, 212, 212), (242, 36, 62)),
            "violet": ((240, 212, 255), (176, 52, 255)),
        }
        c_core, c_outer = apal.get(params.get("palette", "blue"), apal["blue"])
        us = [x / (gw - 1) for x in range(gw)]
        vs = [y / (gh - 1) for y in range(gh)]
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            fbuf = bytearray(gw * gh * 4)
            idx = 0
            for v in vs:
                for u in us:
                    edge_x = min(u, 1.0 - u)
                    edge_y = min(v, 1.0 - v)
                    edge_d = min(edge_x * 1.15, edge_y * 1.45)
                    wisp = 0.65 + 0.35 * math.sin(v * 24.0 + cyc * 2.0 + math.sin(u * 14.0 - cyc))
                    wisp2 = 0.70 + 0.30 * math.cos(u * 26.0 - v * 18.0 + cyc)
                    reach = 0.16 * wisp * wisp2 + 0.04
                    if edge_d >= reach:
                        fbuf[idx + 3] = 0
                        idx += 4
                        continue
                    t = (1.0 - edge_d / reach) ** 1.35
                    r = int(c_outer[0] + (c_core[0] - c_outer[0]) * (t ** 1.8))
                    g = int(c_outer[1] + (c_core[1] - c_outer[1]) * (t ** 1.8))
                    b = int(c_outer[2] + (c_core[2] - c_outer[2]) * (t ** 1.8))
                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = r, g, b, int(min(0.92, t * 0.92) * 255.0)
                    idx += 4
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "end_screen":
        # Clean, geometric brand-free end-screen callouts (heart, bell, follow +, share arrow, next arrow, live pulse, progress ring)
        w, h = 360, 640
        n_frames = int(params.get("frames", 20))
        cols = int(params.get("cols", 5))
        fps = float(params.get("fps", 12.0))
        style = params.get("style", "like")
        accent = tuple(int(c) for c in params.get("color", [255, 58, 92]))
        cy_pos = int(params.get("cy", int(h * 0.78)))
        cx_pos = int(params.get("cx", int(w * 0.50)))
        frames = bytearray()
        for f in range(n_frames):
            cyc = 2.0 * math.pi * f / n_frames
            pulse = 1.0 + 0.10 * math.sin(cyc)
            glow_a = 0.45 + 0.45 * (0.5 + 0.5 * math.sin(cyc))
            fbuf = bytearray(w * h * 4)
            # Soft dark pill card backdrop
            pw_h = 108.0 * (1.0 + 0.03 * math.sin(cyc))
            ph_h = 34.0 * (1.0 + 0.03 * math.sin(cyc))
            y0, y1 = max(0, cy_pos - 64), min(h, cy_pos + 64)
            x0, x1 = max(0, cx_pos - 136), min(w, cx_pos + 136)
            for y in range(y0, y1):
                row = y * w * 4
                for x in range(x0, x1):
                    d_pill = _dist_round_rect(x + 0.5, y + 0.5, float(cx_pos), float(cy_pos), pw_h, ph_h, ph_h)
                    if d_pill <= 1.2:
                        cov = max(0.0, min(1.0, 0.5 - d_pill / 1.2))
                        _blend_px(buf=fbuf, idx=row + x * 4, r=18, g=20, b=28, a=cov * 0.86)
                    elif d_pill <= 7.0:
                        _blend_px(buf=fbuf, idx=row + x * 4, r=accent[0], g=accent[1], b=accent[2], a=max(0.0, 1.0 - d_pill / 7.0) * 0.45 * glow_a)
                    if abs(d_pill + 2.5) <= 1.4:
                        _blend_px(buf=fbuf, idx=row + x * 4, r=accent[0], g=accent[1], b=accent[2], a=0.92)
            # Iconic left glyph + right clean geometric progress/chevrons (zero logos, zero text dependency)
            gx, gy = cx_pos - 56.0, float(cy_pos)
            if style == "like":
                # Pure implicit heart icon on left + expanding sparkle rings
                for y in range(max(0, cy_pos - 28), min(h, cy_pos + 28)):
                    row = y * w * 4
                    for x in range(max(0, int(gx) - 28), min(w, int(gx) + 28)):
                        hx = (x + 0.5 - gx) / (15.0 * pulse)
                        hy = -(y + 0.5 - gy) / (15.0 * pulse) - 0.12
                        t_v = hx * hx + hy * hy - 1.0
                        if (t_v * t_v * t_v - (hx * hx) * (hy * hy * hy)) <= 0.0:
                            _blend_px(buf=fbuf, idx=row + x * 4, r=accent[0], g=accent[1], b=accent[2], a=0.98)
            elif style == "subscribe":
                # Bell / alert icon: dome + bottom rim + clapper
                _draw_soft_disc(fbuf, w, h, gx, gy - 4.0, 13.0 * pulse, accent, 0.96, power=0.35)
                _draw_thick_seg(fbuf, w, h, gx - 14.0 * pulse, gy + 9.0, gx + 14.0 * pulse, gy + 9.0, 3.2, accent, 0.98)
                _draw_soft_disc(fbuf, w, h, gx, gy + 15.0, 4.5, (255, 255, 255), 0.95, power=0.3)
            elif style == "follow":
                # Stylized person + '+' icon
                _draw_soft_disc(fbuf, w, h, gx - 4.0, gy - 8.0, 8.0 * pulse, accent, 0.98, power=0.3)
                _draw_soft_disc(fbuf, w, h, gx - 4.0, gy + 11.0, 13.0 * pulse, accent, 0.95, power=0.3)
                _draw_thick_seg(fbuf, w, h, gx + 14.0, gy - 5.0, gx + 24.0, gy - 5.0, 2.2, (255, 255, 255), 0.96)
                _draw_thick_seg(fbuf, w, h, gx + 19.0, gy - 10.0, gx + 19.0, gy, 2.2, (255, 255, 255), 0.96)
            elif style == "share":
                # Curved forward share arrow
                _draw_thick_seg(fbuf, w, h, gx - 14.0, gy + 10.0, gx - 2.0, gy - 6.0, 2.8, accent, 0.96)
                _draw_thick_seg(fbuf, w, h, gx - 2.0, gy - 6.0, gx + 16.0, gy - 6.0, 2.8, accent, 0.96)
                _draw_thick_seg(fbuf, w, h, gx + 8.0, gy - 14.0, gx + 18.0, gy - 6.0, 2.6, (255, 255, 255), 0.98)
                _draw_thick_seg(fbuf, w, h, gx + 8.0, gy + 2.0, gx + 18.0, gy - 6.0, 2.6, (255, 255, 255), 0.98)
            else:
                # Upward / next swipe chevron cluster
                _draw_thick_seg(fbuf, w, h, gx - 14.0, gy + 6.0, gx, gy - 8.0, 3.0, accent, 0.98)
                _draw_thick_seg(fbuf, w, h, gx, gy - 8.0, gx + 14.0, gy + 6.0, 3.0, accent, 0.98)
            # Animated chevron waveform / progress bars on right half of CTA pill
            for k in range(4):
                bx = cx_pos - 16.0 + k * 24.0
                active = 0.45 + 0.55 * max(0.0, math.sin(cyc - k * 0.9))
                _draw_thick_seg(fbuf, w, h, bx, cy_pos - 9.0, bx + 9.0, float(cy_pos), 2.5, (245, 248, 255), active)
                _draw_thick_seg(fbuf, w, h, bx + 9.0, float(cy_pos), bx, cy_pos + 9.0, 2.5, (245, 248, 255), active)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    raise BuildError(f"unknown overlay generator: {generator!r}")


def image_dimensions(data: bytes) -> tuple[int, int]:
    """Return (width, height) from PNG IHDR or RIFF WEBPVP8L header."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    if len(data) >= 25 and data[:4] == b"RIFF" and data[8:16] == b"WEBPVP8L" and data[20] == 0x2F:
        bits = struct.unpack("<I", data[21:25])[0]
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    raise BuildError("unsupported or truncated image header")


def png_dimensions(data: bytes) -> tuple[int, int]:
    return image_dimensions(data)


# ---------------------------------------------------------------------------
# 33-point .cube Colour Look Generator
# ---------------------------------------------------------------------------


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp01((x - edge0) / max(1e-6, edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def generate_cube_lut(title: str, params: dict[str, Any]) -> bytes:
    """Generate a smooth, non-clipping 33-point Adobe .cube 3D LUT."""
    size = 33
    contrast = float(params.get("contrast", 0.0))
    sat = float(params.get("saturation", 1.0))
    lift = float(params.get("lift", 0.0))
    gain = float(params.get("gain", 1.0))
    gamma = float(params.get("gamma", 1.0))
    warmth = float(params.get("warmth", 0.0))
    sh_tint = params.get("shadow_tint", [0.0, 0.0, 0.0])
    hi_tint = params.get("highlight_tint", [0.0, 0.0, 0.0])
    mid_tint = params.get("mid_tint", [0.0, 0.0, 0.0])
    bw = bool(params.get("bw", False))
    toe = float(params.get("toe", 0.0))
    shoulder = float(params.get("shoulder", 0.0))
    vibrance = float(params.get("vibrance", 0.0))
    skin_protect = float(params.get("skin_protect", 0.0))
    hue_rot = float(params.get("hue_rot", 0.0))
    ch_gain = params.get("channel_gain", [1.0, 1.0, 1.0])
    mono_w = params.get("mono_weights", [0.26, 0.64, 0.10])
    mono_tint = params.get("mono_tint")

    has_ch_gain = ch_gain != [1.0, 1.0, 1.0]
    has_hue = abs(hue_rot) > 1e-4
    if has_hue:
        h_rad = math.radians(hue_rot)
        h_cos = math.cos(h_rad)
        h_sin = math.sin(h_rad)
        inv_s3 = 1.0 / math.sqrt(3.0)
    sh0, sh1, sh2 = float(sh_tint[0]), float(sh_tint[1]), float(sh_tint[2])
    md0, md1, md2 = float(mid_tint[0]), float(mid_tint[1]), float(mid_tint[2])
    hi0, hi1, hi2 = float(hi_tint[0]), float(hi_tint[1]), float(hi_tint[2])
    cg0, cg1, cg2 = float(ch_gain[0]), float(ch_gain[1]), float(ch_gain[2])
    mw0, mw1, mw2 = float(mono_w[0]), float(mono_w[1]), float(mono_w[2])
    clamp01 = _clamp01
    smoothstep = _smoothstep

    lines = [
        f'TITLE "{title}"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    denom = float(size - 1)
    coords = [i / denom for i in range(size)]
    g_pow = gamma != 1.0
    for b0 in coords:
        for g0 in coords:
            for r0 in coords:
                r, g, b = r0, g0, b0

                if g_pow:
                    r = r ** gamma
                    g = g ** gamma
                    b = b ** gamma
                if has_ch_gain:
                    r *= cg0
                    g *= cg1
                    b *= cg2
                if shoulder > 0.0:
                    sp = 1.0 + shoulder
                    r = r * sp / (1.0 + shoulder * r)
                    g = g * sp / (1.0 + shoulder * g)
                    b = b * sp / (1.0 + shoulder * b)
                if toe != 0.0:
                    r += toe * r * (1.0 - r) * (1.0 - r)
                    g += toe * g * (1.0 - g) * (1.0 - g)
                    b += toe * b * (1.0 - b) * (1.0 - b)
                if contrast != 0.0:
                    r += contrast * (r * (1.0 - r) * (2.0 * r - 1.0) * 1.8)
                    g += contrast * (g * (1.0 - g) * (2.0 * g - 1.0) * 1.8)
                    b += contrast * (b * (1.0 - b) * (2.0 * b - 1.0) * 1.8)

                luma = 0.2126 * r + 0.7152 * g + 0.0722 * b

                if bw:
                    mono = mw0 * r + mw1 * g + mw2 * b
                    if mono_tint is not None:
                        r = mono * (1.0 + float(mono_tint[0]) * (1.0 - mono * 0.5))
                        g = mono * (1.0 + float(mono_tint[1]) * (1.0 - mono * 0.5))
                        b = mono * (1.0 + float(mono_tint[2]) * (1.0 - mono * 0.5))
                    else:
                        r = g = b = mono
                else:
                    skin_w = 0.0
                    if skin_protect > 0.0 and r > g > b:
                        dom = r - b
                        if 0.04 < dom < 0.68:
                            hp = (g - b) / dom
                            if 0.12 < hp < 0.82:
                                skin_w = skin_protect * math.sin(math.pi * (hp - 0.12) / 0.70) * min(1.0, dom / 0.15)
                    sat_eff = sat
                    if vibrance != 0.0:
                        chroma = max(r, g, b) - min(r, g, b)
                        sat_eff += vibrance * max(0.0, 1.0 - chroma * 1.2) * (1.0 - 0.65 * skin_w)
                    if skin_w > 0.0:
                        sat_eff = sat_eff * (1.0 - skin_w) + min(sat_eff, 1.08) * skin_w
                    r = luma + (r - luma) * sat_eff
                    g = luma + (g - luma) * sat_eff
                    b = luma + (b - luma) * sat_eff
                    if has_hue and skin_w < 0.99:
                        hs = h_sin * (1.0 - skin_w)
                        hc = h_cos * (1.0 - skin_w) + skin_w
                        avg = (r + g + b) / 3.0
                        dr, dg, db = r - avg, g - avg, b - avg
                        kxr = (db - dg) * inv_s3
                        kxg = (dr - db) * inv_s3
                        kxb = (dg - dr) * inv_s3
                        r = avg + dr * hc + kxr * hs
                        g = avg + dg * hc + kxg * hs
                        b = avg + db * hc + kxb * hs

                if warmth != 0.0:
                    w_mask = 1.0 - (2.0 * luma - 1.0) ** 2 * 0.4
                    r += warmth * w_mask
                    b -= warmth * w_mask

                sh_w = (1.0 - smoothstep(0.0, 0.55, luma)) * smoothstep(0.0, 0.12, luma + 0.04)
                hi_w = smoothstep(0.45, 0.95, luma) * (1.0 - smoothstep(0.92, 1.0, luma) * 0.65)
                md_w = max(0.0, 1.0 - sh_w - hi_w)
                r += sh0 * sh_w + md0 * md_w + hi0 * hi_w
                g += sh1 * sh_w + md1 * md_w + hi1 * hi_w
                b += sh2 * sh_w + md2 * md_w + hi2 * hi_w

                span = gain - lift
                r = lift + r * span
                g = lift + g * span
                b = lift + b * span

                lines.append(f"{clamp01(r):.6f} {clamp01(g):.6f} {clamp01(b):.6f}")

    return ("\n".join(lines) + "\n").encode("ascii")


# ---------------------------------------------------------------------------
# Downloading, caching, asset resolution, and pack assembly
# ---------------------------------------------------------------------------


def download_cached(url: str, expected_sha: str, cache_path: pathlib.Path, offline: bool) -> bytes:
    validate_pinned_url(url)
    if cache_path.exists():
        data = cache_path.read_bytes()
        if sha256_bytes(data) == expected_sha:
            return data
        if offline:
            raise BuildError(f"cached file {cache_path} SHA-256 mismatch in --offline mode")
    elif offline:
        raise BuildError(f"missing cached file in --offline mode: {cache_path}")

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "ferrocast-reels-pack-builder/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    except Exception as err:
        raise BuildError(f"failed downloading {url}: {err}") from err
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise BuildError(f"download exceeds {MAX_DOWNLOAD_BYTES} byte limit: {url}")
    actual = sha256_bytes(data)
    if actual != expected_sha:
        raise BuildError(f"SHA-256 mismatch for {url}: expected {expected_sha}, got {actual}")
    cache_path.write_bytes(data)
    return data


def cache_key_path(cache_dir: pathlib.Path, url: str) -> pathlib.Path:
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    tail = os.path.basename(urllib.parse.urlparse(url).path) or "blob"
    tail = re.sub(r"[^A-Za-z0-9._-]", "_", tail)
    return cache_dir / "blobs" / f"{h}_{tail}"


def build_asset(
    asset: dict[str, Any],
    cache_dir: pathlib.Path,
    ffmpeg_bin: str,
    offline: bool,
    zip_cache: dict[str, zipfile.ZipFile],
) -> tuple[bytes, dict[str, Any], str]:
    """Resolve/verify or generate one asset -> (file_bytes, pack_entry_meta, licence_text)."""
    path = asset["path"]
    validate_asset_path(path)
    kind = asset["kind"]
    lic_id = asset["licence"]
    if lic_id not in ALLOWED_LICENCES:
        raise BuildError(f"{path}: disallowed licence {lic_id!r}")

    group = asset.get("group")
    if not isinstance(group, str) or group not in CANONICAL_GROUPS.get(kind, frozenset()):
        raise BuildError(f"{path}: invalid or missing canonical group {group!r} for kind {kind!r}")
    raw_tags = list(asset.get("tags", []))
    if not raw_tags or raw_tags[0] != group:
        raise BuildError(f"{path}: tags[0] must match group {group!r}, got {raw_tags!r}")

    src_type = asset["source_type"]
    lic_text = ""
    st_w = st_h = 0
    st_sprite: dict[str, Any] | None = None
    ov_w = ov_h = 0
    ov_sprite: dict[str, Any] | None = None

    if src_type in ("url", "url_audio"):
        url = asset["url"]
        dl_sha = asset.get("source_sha256") or asset["sha256"]
        raw_dl = download_cached(url, dl_sha, cache_key_path(cache_dir, url), offline)
        lic_url = asset["licence_url"]
        lic_bytes = download_cached(lic_url, asset["licence_sha256"], cache_key_path(cache_dir, lic_url), offline)
        lic_text = lic_bytes.decode("utf-8", errors="replace").strip()
        if kind == "sound" and (src_type == "url_audio" or asset.get("source_sha256")):
            data = audio_bytes_to_normalized_wav(raw_dl, ffmpeg_bin)
            if sha256_bytes(data) != asset["sha256"]:
                raise BuildError(f"{path}: normalized WAV SHA-256 mismatch (expected {asset['sha256']}, got {sha256_bytes(data)})")
        else:
            data = raw_dl
        source_ref = url

    elif src_type == "url_music_loop":
        url = asset["url"]
        raw_dl = download_cached(url, asset["source_sha256"], cache_key_path(cache_dir, url), offline)
        lic_url = asset["licence_url"]
        lic_bytes = download_cached(lic_url, asset["licence_sha256"], cache_key_path(cache_dir, lic_url), offline)
        lic_text = lic_bytes.decode("utf-8", errors="replace").strip()
        p_m = asset.get("params", {})
        data = music_bytes_to_loop_m4a(
            raw_dl,
            float(p_m.get("start_s", 0.0)),
            float(p_m.get("dur_s", 24.0)),
            float(p_m.get("fade_s", 0.45)),
            ffmpeg_bin,
        )
        if sha256_bytes(data) != asset["sha256"]:
            raise BuildError(f"{path}: music loop M4A SHA-256 mismatch (expected {asset['sha256']}, got {sha256_bytes(data)})")
        source_ref = url

    elif src_type == "apng_sheet":
        url = asset["url"]
        raw_dl = download_cached(url, asset["source_sha256"], cache_key_path(cache_dir, url), offline)
        lic_url = asset["licence_url"]
        lic_bytes = download_cached(lic_url, asset["licence_sha256"], cache_key_path(cache_dir, lic_url), offline)
        lic_text = lic_bytes.decode("utf-8", errors="replace").strip()
        p_s = asset.get("params", {})
        st_w = int(p_s.get("w", 192))
        st_h = int(p_s.get("h", 192))
        st_frames = int(p_s.get("frames", 20))
        st_cols = int(p_s.get("cols", 5))
        data, st_sprite = apng_to_sprite_sheet(raw_dl, st_w, st_h, st_frames, st_cols, ffmpeg_bin)
        if sha256_bytes(data) != asset["sha256"]:
            raise BuildError(f"{path}: apng sprite sheet SHA-256 mismatch (expected {asset['sha256']}, got {sha256_bytes(data)})")
        source_ref = url

    elif src_type == "zip_member":
        url = asset["url"]
        if url not in zip_cache:
            zbytes = download_cached(url, asset["archive_sha256"], cache_key_path(cache_dir, url), offline)
            zip_cache[url] = zipfile.ZipFile(io.BytesIO(zbytes))
        zf = zip_cache[url]
        member = asset["member"]
        raw = zf.read(member)
        if sha256_bytes(raw) != asset["member_sha256"]:
            raise BuildError(f"{path}: zip member {member} SHA-256 mismatch")
        lic_member = asset["licence_member"]
        lic_raw = zf.read(lic_member)
        if sha256_bytes(lic_raw) != asset["licence_sha256"]:
            raise BuildError(f"{path}: zip licence {lic_member} SHA-256 mismatch")
        lic_text = lic_raw.decode("utf-8", errors="replace").strip()
        if kind == "sound":
            data = audio_bytes_to_normalized_wav(raw, ffmpeg_bin)
            if sha256_bytes(data) != asset["sha256"]:
                raise BuildError(f"{path}: normalized WAV SHA-256 mismatch (expected {asset['sha256']}, got {sha256_bytes(data)})")
        else:
            data = raw
        source_ref = f"{url}#{member}"

    elif src_type == "generated":
        gen = asset["generator"]
        params = asset.get("params", {})
        if kind == "sound":
            data = compose_music_loop(params, ffmpeg_bin) if gen == "music_loop" else synthesize_sound(gen, params)
        elif kind == "sticker":
            data = render_shape_sticker(gen, params)
        elif kind == "overlay":
            data, ov_w, ov_h, ov_sprite = render_overlay(gen, params, ffmpeg_bin)
        elif kind == "look":
            data = generate_cube_lut(asset["title"], params)
        else:
            raise BuildError(f"{path}: unsupported generated kind {kind!r}")
        expected_sha = asset.get("sha256", "")
        if not expected_sha:
            raise BuildError(f"{path}: missing sha256")
        actual = sha256_bytes(data)
        if actual != expected_sha:
            raise BuildError(f"{path}: generated asset SHA-256 mismatch (expected {expected_sha}, got {actual})")
        lic_text = CC0_TEXT.strip()
        source_ref = f"generated:{gen}"

    else:
        raise BuildError(f"{path}: unknown source_type {src_type!r}")

    entry: dict[str, Any] = {
        "path": path,
        "kind": kind,
        "title": asset["title"],
        "tags": raw_tags,
        "licence": lic_id,
        "author": asset["author"],
        "source": source_ref,
        "bytes": len(data),
        "sha256": sha256_bytes(data),
    }

    if kind == "font":
        fmeta = parse_font_metadata(data)
        detected = fmeta["scripts"]
        for sc in asset.get("scripts", ["latin"]):
            if sc not in detected:
                raise BuildError(f"{path}: font missing {sc} glyphs in cmap")
        entry["family"] = fmeta["family"]
        entry["units_per_em"] = fmeta["units_per_em"]
        entry["win_ascent"] = fmeta["win_ascent"]
        entry["win_descent"] = fmeta["win_descent"]
        entry["scripts"] = detected
    elif kind == "sound":
        entry["dur"] = media_duration_ms(data, ffmpeg_bin)
    elif kind == "sticker":
        if st_sprite is not None:
            entry["w"] = st_w
            entry["h"] = st_h
            entry["sprite"] = st_sprite
            entry["dur"] = int(round(st_sprite["frames"] * 1000.0 / st_sprite["fps"]))
        else:
            w, h = png_dimensions(data)
            entry["w"] = w
            entry["h"] = h
    elif kind == "overlay":
        if len(data) > MAX_OVERLAY_BYTES:
            raise BuildError(f"{path}: overlay is {len(data)} bytes (limit <= {MAX_OVERLAY_BYTES})")
        if src_type != "generated":
            ov_w, ov_h = image_dimensions(data)
            ov_sprite = None
        entry["w"] = ov_w
        entry["h"] = ov_h
        if ov_sprite is not None:
            entry["sprite"] = ov_sprite
            entry["dur"] = int(round(ov_sprite["frames"] * 1000.0 / ov_sprite["fps"]))
    elif kind == "look":
        pass
    else:
        raise BuildError(f"{path}: unknown asset kind {kind!r}")

    validate_pack_asset_contract(entry, data)
    return data, entry, lic_text


def build_licenses_txt(pack_id: str, assets: list[dict[str, Any]], lic_texts: dict[str, str]) -> bytes:
    """Build LICENSES.txt containing asset attribution map and full verbatim licence texts."""
    lines = [
        f"Ferrocast Reels Resource Pack: {pack_id}",
        "=" * 60,
        "",
        "ASSET LICENCES",
        "--------------",
    ]
    by_lic_block: dict[str, list[str]] = collections.defaultdict(list)
    for meta in sorted(assets, key=lambda x: x["path"]):
        lines.append(f"- {meta['path']} | {meta['licence']} | {meta['author']} | {meta['source']}")
        txt = lic_texts[meta["path"]]
        by_lic_block[txt].append(meta["path"])

    lines.extend(["", "FULL LICENCE TEXTS", "------------------"])
    for idx, (txt, paths) in enumerate(by_lic_block.items(), start=1):
        lines.append(f"\n[{idx}] Applies to: {', '.join(paths[:6])}" + (f" (+{len(paths) - 6} more)" if len(paths) > 6 else ""))
        lines.append("-" * 60)
        lines.append(txt)
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def write_deterministic_ferroreel(
    out_path: pathlib.Path,
    pack_json_bytes: bytes,
    licenses_bytes: bytes,
    asset_blobs: dict[str, bytes],
) -> bytes:
    """Write a deterministic zip file (.ferroreel) with fixed timestamps and sorted entries."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        entries: list[tuple[str, bytes]] = [
            ("pack.json", pack_json_bytes),
            ("LICENSES.txt", licenses_bytes),
        ]
        for path in sorted(asset_blobs):
            entries.append((path, asset_blobs[path]))
        for name, data in entries:
            zi = zipfile.ZipInfo(filename=name, date_time=FIXED_ZIP_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.create_system = 3  # Unix
            zi.external_attr = 0o100644 << 16
            zf.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    raw = buf.getvalue()
    out_path.write_bytes(raw)
    return raw


# ---------------------------------------------------------------------------
# Preview card generators (480x270 lossless WebP)
# ---------------------------------------------------------------------------


def _draw_rect(buf: bytearray, w: int, h: int, x0: int, y0: int, x1: int, y1: int, col: tuple[int, int, int]) -> None:
    for y in range(max(0, y0), min(h, y1)):
        row = y * w * 4
        for x in range(max(0, x0), min(w, x1)):
            idx = row + x * 4
            buf[idx], buf[idx + 1], buf[idx + 2], buf[idx + 3] = col[0], col[1], col[2], 255


def _new_canvas(w: int, h: int, c0: tuple[int, int, int], c1: tuple[int, int, int]) -> bytearray:
    buf = bytearray(w * h * 4)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(round(c0[0] + (c1[0] - c0[0]) * t))
        g = int(round(c0[1] + (c1[1] - c0[1]) * t))
        b = int(round(c0[2] + (c1[2] - c0[2]) * t))
        row = bytes([r, g, b, 255]) * w
        buf[y * w * 4 : (y + 1) * w * 4] = row
    return buf


def _composite_rgba(dst: bytearray, dw: int, dh: int, src: bytes, sw: int, sh: int, dx: int, dy: int) -> None:
    for y in range(sh):
        ty = dy + y
        if not (0 <= ty < dh):
            continue
        for x in range(sw):
            tx = dx + x
            if not (0 <= tx < dw):
                continue
            si = (y * sw + x) * 4
            a = src[si + 3] / 255.0
            if a <= 0.01:
                continue
            di = (ty * dw + tx) * 4
            dst[di] = int(round(dst[di] * (1.0 - a) + src[si] * a))
            dst[di + 1] = int(round(dst[di + 1] * (1.0 - a) + src[si + 1] * a))
            dst[di + 2] = int(round(dst[di + 2] * (1.0 - a) + src[si + 2] * a))


def _decode_first_frame_rgba(media_bytes: bytes, w: int, h: int, ffmpeg_bin: str) -> bytes:
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", "pipe:0",
        "-vf", f"scale={w}:{h}:flags=area,format=rgba",
        "-frames:v", "1",
        "-f", "rawvideo",
        "pipe:1",
    ]
    return _run_ffmpeg(cmd, media_bytes, "ffmpeg frame decode")


def render_pack_preview_webp(
    pack_id: str,
    assets_meta: list[dict[str, Any]],
    asset_blobs: dict[str, bytes],
    ffmpeg_bin: str,
) -> bytes:
    """Render an informative 480x270 preview WebP for each pack."""
    w, h = 480, 270

    if pack_id in ("fonts-latin", "fonts-india"):
        buf = _new_canvas(w, h, (17, 20, 28), (28, 34, 48))
        fonts = [m for m in assets_meta if m["kind"] == "font"]
        if pack_id == "fonts-latin":
            # Pick 8 diverse fonts
            step = max(1, len(fonts) // 8)
            picks = fonts[::step][:8]
            sample_chars = ["Aa", "Bb", "Gg", "Rr", "Ss", "Qq", "Zz", "58"]
            cols = [(255, 196, 61), (244, 246, 250), (108, 212, 255), (255, 132, 116)]
            for idx, meta in enumerate(picks):
                gx = 24 + (idx % 4) * 112
                gy = 24 + (idx // 4) * 120
                _draw_rect(buf, w, h, gx, gy, gx + 100, gy + 102, (28, 33, 46))
                _draw_rect(buf, w, h, gx, gy, gx + 100, gy + 4, cols[idx % len(cols)])
                x_cur = gx + 14
                for ch in sample_chars[idx]:
                    adv = rasterize_glyph_into(buf, w, h, asset_blobs[meta["path"]], ch, x_cur, gy + 74, 48.0, cols[idx % len(cols)])
                    x_cur += min(40, adv)
        else:
            # Show all 8 Indian scripts!
            script_glyphs = [
                ("devanagari", "अक"),
                ("gurmukhi", "ਅਕ"),
                ("tamil", "அக"),
                ("telugu", "అక"),
                ("bengali", "অক"),
                ("gujarati", "અક"),
                ("kannada", "ಅಕ"),
                ("malayalam", "അക"),
            ]
            cols = [(255, 168, 52), (98, 214, 255), (120, 236, 168), (255, 128, 152)]
            for idx, (sc, glyphs) in enumerate(script_glyphs):
                match = next((m for m in fonts if sc in m["tags"]), fonts[idx % len(fonts)])
                gx = 24 + (idx % 4) * 112
                gy = 24 + (idx // 4) * 120
                _draw_rect(buf, w, h, gx, gy, gx + 100, gy + 102, (28, 33, 46))
                _draw_rect(buf, w, h, gx, gy, gx + 100, gy + 4, cols[idx % len(cols)])
                x_cur = gx + 14
                for ch in glyphs:
                    adv = rasterize_glyph_into(buf, w, h, asset_blobs[match["path"]], ch, x_cur, gy + 74, 44.0, cols[idx % len(cols)])
                    x_cur += min(40, adv)
        return encode_webp_vp8l(bytes(buf), w, h)

    if pack_id in ("sounds", "music"):
        buf = _new_canvas(w, h, (15, 20, 28), (22, 30, 44))
        all_snds = [m for m in assets_meta if m["kind"] == "sound"]
        step = max(1, len(all_snds) // 8)
        snds = [asset_blobs[m["path"]] for m in all_snds[::step][:8]]
        colors = ["0xffa424", "0x33d4ff", "0x72f1b8", "0xff5e7e"] if pack_id == "sounds" else ["0x72f1b8", "0xc084fc", "0x38bdf8", "0xfbbf24"]
        for i, sb in enumerate(snds):
            cw, ch = 212, 54
            cmd = [
                ffmpeg_bin, "-v", "error", "-i", "pipe:0",
                "-filter_complex", f"showwavespic=s={cw}x{ch}:colors={colors[i % len(colors)]}:split_channels=0",
                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
            ]
            wave_rgba = _run_ffmpeg(cmd, sb, "ffmpeg showwavespic")
            gx = 20 + (i % 2) * 228
            gy = 16 + (i // 2) * 62
            _draw_rect(buf, w, h, gx, gy, gx + cw, gy + ch, (24, 32, 46))
            _composite_rgba(buf, w, h, wave_rgba, cw, ch, gx, gy)
        return encode_webp_vp8l(bytes(buf), w, h)

    if pack_id in ("stickers", "stickers-animated"):
        buf = _new_canvas(w, h, (20, 24, 34), (32, 38, 54))
        pngs = [m for m in assets_meta if m["kind"] == "sticker"]
        step = max(1, len(pngs) // 18)
        picks = pngs[::step][:18]
        for idx, m in enumerate(picks):
            sp = m.get("sprite")
            if sp:
                cw_f, ch_f = m["w"], m["h"]
                fidx = min(2, sp["frames"] - 1)
                cx_f = (fidx % sp["cols"]) * cw_f
                cy_f = (fidx // sp["cols"]) * ch_f
                cmd = [
                    ffmpeg_bin, "-v", "error", "-i", "pipe:0",
                    "-vf", f"crop={cw_f}:{ch_f}:{cx_f}:{cy_f}:exact=1,scale=64:64:flags=area,format=rgba",
                    "-frames:v", "1", "-f", "rawvideo", "pipe:1",
                ]
                tile = _run_ffmpeg(cmd, asset_blobs[m["path"]], "ffmpeg animated sticker preview")
            else:
                tile = _decode_first_frame_rgba(asset_blobs[m["path"]], 64, 64, ffmpeg_bin)
            gx = 24 + (idx % 6) * 74
            gy = 24 + (idx // 6) * 76
            _draw_rect(buf, w, h, gx - 4, gy - 4, gx + 68, gy + 68, (30, 36, 50))
            _composite_rgba(buf, w, h, tile, 64, 64, gx, gy)
        return encode_webp_vp8l(bytes(buf), w, h)

    if pack_id in ("overlays", "overlays-2"):
        buf = _new_canvas(w, h, (22, 26, 38), (38, 44, 62))
        all_ovs = [m for m in assets_meta if m["kind"] == "overlay"]
        step = max(1, len(all_ovs) // 8)
        ovs = all_ovs[::step][:8]
        for idx, m in enumerate(ovs):
            gx = 20 + (idx % 4) * 112
            gy = 16 + (idx // 4) * 122
            cw, ch = 104, 112
            # Warm-blue gradient backdrop tile so transparent overlays show visibly
            _draw_rect(buf, w, h, gx, gy, gx + cw, gy + ch, (36, 52, 82))
            _draw_rect(buf, w, h, gx + 18, gy + 24, gx + cw - 18, gy + ch - 24, (74, 108, 152))
            raw = asset_blobs[m["path"]]
            sp = m.get("sprite")
            if sp:
                fidx = min(3, sp["frames"] - 1)
                cols = sp["cols"]
                cw_f, ch_f = m["w"], m["h"]
                cx_f = (fidx % cols) * cw_f
                cy_f = (fidx // cols) * ch_f
                vf = f"crop={cw_f}:{ch_f}:{cx_f}:{cy_f}:exact=1,scale={cw}:{ch}:flags=area,format=rgba"
            else:
                vf = f"scale={cw}:{ch}:flags=area,format=rgba"
            cmd = [
                ffmpeg_bin, "-v", "error", "-i", "pipe:0",
                "-vf", vf,
                "-frames:v", "1", "-f", "rawvideo", "pipe:1",
            ]
            ov_rgba = _run_ffmpeg(cmd, raw, "ffmpeg overlay preview")
            _composite_rgba(buf, w, h, ov_rgba, cw, ch, gx, gy)
        return encode_webp_vp8l(bytes(buf), w, h)

    if pack_id == "looks":
        buf = _new_canvas(w, h, (14, 16, 22), (24, 28, 38))
        # Generate a single colorful 104x112 studio test tile and grade 8 looks via lut3d
        cw, ch = 104, 112
        base_tile = bytearray(cw * ch * 4)
        for y in range(ch):
            for x in range(cw):
                r = int(round(255 * x / (cw - 1)))
                g = int(round(255 * y / (ch - 1)))
                b = int(round(255 * (1.0 - 0.5 * x / (cw - 1) - 0.5 * y / (ch - 1))))
                if 26 <= x < 78 and 28 <= y < 84:
                    # Skin/portrait warm patch + neutral gray strip
                    r, g, b = (214, 162, 128) if y < 58 else (int(255 * (x - 26) / 52),) * 3
                idx = (y * cw + x) * 4
                base_tile[idx : idx + 4] = bytes([r, g, b, 255])
        base_png = encode_png_rgba(bytes(base_tile), cw, ch)
        all_luts = [m for m in assets_meta if m["kind"] == "look"]
        step = max(1, len(all_luts) // 8)
        luts = all_luts[::step][:8]
        with tempfile.TemporaryDirectory() as td:
            tmp_cube = pathlib.Path(td) / "preview.cube"
            for idx, m in enumerate(luts):
                tmp_cube.write_bytes(asset_blobs[m["path"]])
                cmd = [
                    ffmpeg_bin, "-v", "error", "-i", "pipe:0",
                    "-vf", "lut3d=file=preview.cube",
                    "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
                ]
                graded = _run_ffmpeg(cmd, base_png, "ffmpeg lut3d preview", cwd=td)
                gx = 20 + (idx % 4) * 112
                gy = 16 + (idx // 4) * 122
                _composite_rgba(buf, w, h, graded, cw, ch, gx, gy)
        return encode_webp_vp8l(bytes(buf), w, h)

    # essentials: combine top font glyphs + waveform + top stickers!
    buf = _new_canvas(w, h, (16, 20, 30), (28, 34, 52))
    fonts = [m for m in assets_meta if m["kind"] == "font"][:3]
    for i, m in enumerate(fonts):
        gx = 20 + i * 148
        _draw_rect(buf, w, h, gx, 18, gx + 136, 114, (28, 34, 50))
        _draw_rect(buf, w, h, gx, 18, gx + 136, 22, (255, 164, 36))
        xc = gx + 16
        for ch in ("A", "B", "R"):
            xc += min(36, rasterize_glyph_into(buf, w, h, asset_blobs[m["path"]], ch, xc, 92, 50.0, (245, 248, 255)))
    # Middle row: 5 stickers
    stickers = [m for m in assets_meta if m["kind"] == "sticker"][:5]
    for i, m in enumerate(stickers):
        tile = _decode_first_frame_rgba(asset_blobs[m["path"]], 64, 64, ffmpeg_bin)
        _composite_rgba(buf, w, h, tile, 64, 64, 24 + i * 88, 128)
    # Bottom strip: longest sound waveform
    sound_metas = [m for m in assets_meta if m["kind"] == "sound"]
    best_sound = max(sound_metas, key=lambda m: m.get("dur", 0))
    wav = asset_blobs[best_sound["path"]]
    cmd = [
        ffmpeg_bin, "-v", "error", "-i", "pipe:0",
        "-filter_complex", "showwavespic=s=440x52:colors=0x33d4ff:split_channels=0",
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
    ]
    wave_rgba = _run_ffmpeg(cmd, wav, "ffmpeg essentials waveform")
    _draw_rect(buf, w, h, 20, 202, 460, 254, (22, 28, 42))
    _composite_rgba(buf, w, h, wave_rgba, 440, 52, 20, 202)
    return encode_webp_vp8l(bytes(buf), w, h)


def build_all(sources_dir: pathlib.Path, cache_dir: pathlib.Path, out_dir: pathlib.Path, offline: bool) -> dict[str, Any]:
    ffmpeg_bin = find_ffmpeg()
    previews_dir = out_dir / "previews"
    out_dir.mkdir(parents=True, exist_ok=True)
    previews_dir.mkdir(parents=True, exist_ok=True)

    source_files = sorted(sources_dir.glob("*.json"))
    if not source_files:
        raise BuildError(f"no source files found in {sources_dir}")

    order_index = {pid: i for i, pid in enumerate(PACK_ORDER)}
    packs_loaded: list[dict[str, Any]] = []
    for sf in source_files:
        packs_loaded.append(json.loads(sf.read_text(encoding="utf-8")))
    packs_loaded.sort(key=lambda p: (order_index.get(p["pack"], 999), p["pack"]))

    zip_cache: dict[str, zipfile.ZipFile] = {}
    catalog_packs: list[dict[str, Any]] = []
    seen_font_keys: dict[tuple[str, int], tuple[str, str]] = {}
    seen_font_families: dict[str, tuple[str, str]] = {}
    font_var_rows: list[tuple[str, str, dict[str, Any]]] = []
    essentials_paths: set[str] = set()
    other_pack_paths: dict[str, list[str]] = collections.defaultdict(list)

    # Remove old .ferropack files in out/ now that packs use .ferroreel
    for old_fp in sorted(out_dir.glob("*.ferropack")):
        old_fp.unlink()

    try:
        for pack_spec in packs_loaded:
            pack_id = pack_spec["pack"]
            pack_name = pack_spec["name"]
            version = pack_spec["version"]
            about = pack_spec["about"]

            seen_paths_lower: set[str] = set()
            assets_meta: list[dict[str, Any]] = []
            asset_blobs: dict[str, bytes] = {}
            lic_texts: dict[str, str] = {}

            for asset in pack_spec["assets"]:
                p = asset["path"]
                pl = p.lower()
                if pl in seen_paths_lower:
                    raise BuildError(f"{pack_id}: duplicate path (case-insensitive) {p!r}")
                seen_paths_lower.add(pl)
                if pack_id == "essentials":
                    essentials_paths.add(pl)
                else:
                    other_pack_paths[pl].append(pack_id)

                data, meta, lic_txt = build_asset(asset, cache_dir, ffmpeg_bin, offline, zip_cache)
                if meta["kind"] == "font":
                    fmeta = parse_font_metadata(data)
                    fk = (meta["family"].lower(), fmeta["weight"])
                    if fk in seen_font_keys:
                        raise BuildError(f"font family+weight collision {fk}: {seen_font_keys[fk]} vs {(pack_id, p)}")
                    seen_font_keys[fk] = (pack_id, p)
                    fl = meta["family"].lower()
                    if fl in seen_font_families:
                        raise BuildError(f"font family collision {fl!r}: {seen_font_families[fl]} vs {(pack_id, p)}")
                    seen_font_families[fl] = (pack_id, p)
                    if fmeta["var_hits"] or fmeta["has_fvar"] or fmeta["has_stat"] or (fmeta["id16"] and fmeta["id16"] != fmeta["id1"]):
                        font_var_rows.append((pack_id, p, fmeta))

                assets_meta.append(meta)
                asset_blobs[p] = data
                lic_texts[p] = lic_txt

            if len(assets_meta) > MAX_ASSETS_PER_PACK:
                raise BuildError(f"{pack_id} has {len(assets_meta)} assets, exceeds {MAX_ASSETS_PER_PACK}")
            total_bytes = sum(len(b) for b in asset_blobs.values())
            if total_bytes > MAX_PACK_BYTES:
                raise BuildError(f"{pack_id} unpacked size {total_bytes} exceeds {MAX_PACK_BYTES}")

            assets_meta.sort(key=lambda m: m["path"])
            pack_json_obj = {
                "v": 1,
                "id": pack_id,
                "name": pack_name,
                "version": version,
                "assets": assets_meta,
            }
            pack_json_bytes = (json.dumps(pack_json_obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            if len(pack_json_bytes) > MAX_INDEX_BYTES:
                raise BuildError(f"{pack_id} pack.json index is {len(pack_json_bytes)} bytes, exceeds {MAX_INDEX_BYTES}")
            licenses_bytes = build_licenses_txt(pack_id, assets_meta, lic_texts)

            ferroreel_name = f"{pack_id}-{version}.ferroreel"
            ferroreel_path = out_dir / ferroreel_name
            ferroreel_bytes = write_deterministic_ferroreel(ferroreel_path, pack_json_bytes, licenses_bytes, asset_blobs)

            if len(ferroreel_bytes) > MAX_ARCHIVE_BYTES:
                raise BuildError(f"{pack_id} archive is {len(ferroreel_bytes)} bytes, exceeds {MAX_ARCHIVE_BYTES} split limit")
            if pack_id == "essentials" and len(ferroreel_bytes) >= MAX_ESSENTIALS_BYTES:
                raise BuildError(f"essentials pack is {len(ferroreel_bytes)} bytes, must be < {MAX_ESSENTIALS_BYTES}")

            webp_bytes = render_pack_preview_webp(pack_id, assets_meta, asset_blobs, ffmpeg_bin)
            preview_path = previews_dir / f"{pack_id}.webp"
            preview_path.write_bytes(webp_bytes)

            counts: dict[str, int] = collections.Counter()
            for m in assets_meta:
                counts[m["kind"] + "s"] += 1

            catalog_packs.append({
                "id": pack_id,
                "name": pack_name,
                "version": version,
                "file": ferroreel_name,
                "bytes": len(ferroreel_bytes),
                "sha256": sha256_bytes(ferroreel_bytes),
                "counts": dict(sorted(counts.items())),
                "about": about,
                "licences": sorted({m["licence"] for m in assets_meta}),
            })
            print(f"Built {ferroreel_name}: {len(assets_meta)} assets, {len(ferroreel_bytes) / 1024:.1f} KiB, preview {len(webp_bytes) / 1024:.1f} KiB")

        clashes = sorted(p for p in essentials_paths if p in other_pack_paths)
        if clashes:
            raise BuildError(f"essentials path collision with other pack(s): {clashes[0]} in {other_pack_paths[clashes[0]]}")
    finally:
        for zf in zip_cache.values():
            zf.close()

    if font_var_rows:
        print("\nFont SFNT name audit (variable markers / id1 != id16):")
        for pid, path, fm in font_var_rows:
            print(f"  {pid:12s} | {path:34s} | id1={fm['id1']!r} | id16={fm['id16']!r} | fvar={fm['has_fvar']} | stat={fm['has_stat']} | var={fm['var_hits']}")

    catalog = {"v": 1, "packs": catalog_packs}
    (out_dir / "catalog.json").write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    # Old versions go only now, so a build that fails halfway leaves the last good one whole.
    for pack in catalog_packs:
        stale_re = re.compile(rf"{re.escape(pack['id'])}-\d+\.\d+\.\d+\.ferroreel")
        for old_fr in sorted(out_dir.glob("*.ferroreel")):
            if old_fr.name != pack["file"] and stale_re.fullmatch(old_fr.name):
                old_fr.unlink()
    return catalog


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build deterministic Ferrocast Reels resource packs.")
    ap.add_argument("--sources", type=pathlib.Path, default=DEFAULT_SOURCES)
    ap.add_argument("--cache", type=pathlib.Path, default=DEFAULT_CACHE)
    ap.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    ap.add_argument("--offline", action="store_true", help="Fail instead of downloading missing sources")
    args = ap.parse_args(argv)
    try:
        build_all(args.sources, args.cache, args.out, args.offline)
    except BuildError as err:
        print(f"build.py error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
