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
    "stickers",
    "overlays",
    "looks",
]

MAX_OVERLAY_BYTES = 3 * 1024 * 1024
MAX_OVERLAY_SIDE = 8192
MAX_OVERLAY_PIXELS = 40_000_000
MAX_PACK_BYTES = 200 * 1024 * 1024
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

PLAIN_PATH_RE = re.compile(r"^[A-Za-z0-9 _.-]+(?:/[A-Za-z0-9 _.-]+){0,3}$")
PINNED_GITHUB_RAW_RE = re.compile(
    r"^https://raw\.githubusercontent\.com/[^/]+/[^/]+/[0-9a-f]{40}/.+"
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


def ogg_bytes_to_normalized_wav(ogg_bytes: bytes, ffmpeg_bin: str) -> bytes:
    """Decode an OGG Vorbis file with ffmpeg and enforce peak <= -1.5 dBFS WAV."""
    cmd = [
        ffmpeg_bin,
        "-v", "error",
        "-i", "pipe:0",
        "-f", "s16le",
        "-ac", "1",
        "-ar", str(AUDIO_SAMPLE_RATE),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, input=ogg_bytes, capture_output=True, check=False)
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


def wav_duration_ms(wav_bytes: bytes) -> int:
    if len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        raise BuildError("invalid WAV header")
    sr = struct.unpack("<I", wav_bytes[24:28])[0]
    channels = struct.unpack("<H", wav_bytes[22:24])[0]
    bps = struct.unpack("<H", wav_bytes[34:36])[0]
    data_sz = struct.unpack("<I", wav_bytes[40:44])[0]
    n_frames = data_sz // max(1, channels * (bps // 8))
    return max(1, int(round(n_frames * 1000 / max(1, sr))))


def synthesize_sound(generator: str, params: dict[str, Any]) -> bytes:
    """Deterministic Python DSP sound effect generator (44.1 kHz mono WAV <= -1.5 dBFS)."""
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

    else:
        raise BuildError(f"unknown sound generator: {generator!r}")

    # Smooth 3ms edge fade on every generated SFX to prevent clicks
    fade_n = min(n // 4, int(sr * 0.003))
    for i in range(fade_n):
        w = i / max(1, fade_n)
        floats[i] *= w
        floats[n - 1 - i] *= w
    return pcm_to_wav(normalize_pcm_samples(floats))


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
                # Cyan -> violet -> hot magenta gradient around perimeter
                t = 0.5 * (u + v)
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
        w, h, n_frames, cols, fps = 360, 640, 16, 4, 16.0
        frames = bytearray()
        n_specks = 7200
        for _ in range(n_frames):
            fbuf = bytearray(w * h * 4)
            for _ in range(n_specks):
                x = rng.randrange(w)
                y = rng.randrange(h)
                bright = rng.random() > 0.48
                lum = 246 if bright else 18
                alpha = 74 if rng.random() > 0.4 else 44
                idx = (y * w + x) * 4
                fbuf[idx : idx + 4] = bytes([lum, lum, lum, alpha])
                if x + 1 < w and rng.random() < 0.35:
                    fbuf[idx + 4 : idx + 8] = bytes([lum, lum, lum, alpha // 2])
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "dust_scratches":
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 12.0
        # Organic broken emulsion nicks, soft gate dust, and wispy curved lint
        scratches = [
            (rng.uniform(28, w - 28), rng.uniform(0, h), rng.uniform(24, 72), rng.choice([1, 2]) * (h / n_frames), rng.choice([True, False]))
            for _ in range(14)
        ]
        motes = [
            (rng.uniform(18, w - 18), rng.uniform(18, h - 18), rng.uniform(2.8, 7.0), rng.uniform(0, 2 * math.pi), rng.random() > 0.45)
            for _ in range(44)
        ]
        fibers = [
            (rng.uniform(30, w - 30), rng.uniform(30, h - 30), rng.uniform(0, 2 * math.pi), rng.uniform(10.0, 24.0), rng.uniform(0, 2 * math.pi), rng.random() > 0.45)
            for _ in range(18)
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
                # Subtle wavy broken film nick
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
        gw, gh, dw, dh, n_frames, cols, fps = 120, 214, 360, 640, 16, 4, 12.0
        palette = params.get("palette", "warm")
        if palette == "warm":
            c1, c2, c3 = (255, 212, 96), (255, 108, 28), (228, 36, 72)
        elif palette == "cool":
            c1, c2, c3 = (132, 248, 255), (34, 186, 255), (108, 56, 255)
        else:  # rose
            c1, c2, c3 = (255, 180, 152), (255, 56, 138), (186, 38, 224)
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
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 12.0
        colors = [(255, 64, 88), (255, 206, 42), (42, 214, 134), (48, 166, 255), (196, 86, 255), (255, 136, 40)]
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
            for _ in range(58)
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
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 12.0
        sparks = [
            (
                rng.uniform(16, w - 16),
                rng.uniform(0, h),
                rng.uniform(-14.0, 14.0),
                rng.choice([1, 2]) * (h / n_frames),
                rng.uniform(8.0, 18.0),
                rng.uniform(0, 2 * math.pi),
            )
            for _ in range(44)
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
                    _draw_thick_seg(fbuf, w, h, cx, cy, tail_x, tail_y, rad * 0.22, (235, 58, 10), 0.65)
                ir = int(math.ceil(rad))
                for y in range(max(0, int(cy) - ir), min(h, int(cy) + ir + 1)):
                    row = y * w * 4
                    for x in range(max(0, int(cx) - ir), min(w, int(cx) + ir + 1)):
                        d = math.hypot(x - cx, y - cy) / rad
                        if d < 1.0:
                            glow = (1.0 - d) ** 1.85
                            _blend_px(
                                fbuf,
                                row + x * 4,
                                255,
                                int(64 + 190 * (1.0 - d)),
                                int(14 + 205 * ((1.0 - d) ** 2.4)),
                                glow * 0.96,
                            )
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "speed_lines":
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 16.0
        cx, cy = w * 0.5, h * 0.5
        n_rays = 48
        rays = [
            (2.0 * math.pi * i / n_rays + rng.uniform(-0.022, 0.022), rng.uniform(0.32, 0.46), rng.uniform(0.014, 0.032))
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
                                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = 255, 255, 255, a_val
                            elif fbuf[idx + 3] < 165:
                                a_rim = int(tip_fade * 165)
                                if fbuf[idx + 3] < a_rim:
                                    fbuf[idx], fbuf[idx + 1], fbuf[idx + 2], fbuf[idx + 3] = 16, 18, 28, a_rim
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "snow":
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 12.0
        flakes = [
            (
                rng.uniform(0, w),
                rng.uniform(0, h),
                rng.choice([-1, 0, 1]) * (w / n_frames),
                rng.choice([1, 2]) * (h / n_frames),
                rng.uniform(10.0, 22.0),
                rng.uniform(4.5, 11.5),
                rng.uniform(0, 2 * math.pi),
            )
            for _ in range(56)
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
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 16.0
        # Diagonal velocity aligns drop angle (~-15.7 deg) and wraps modulo (w, h) cleanly
        drops = [
            (
                rng.uniform(0, w),
                rng.uniform(0, h),
                rng.uniform(34.0, 66.0),
                rng.choice([2, 3]),
            )
            for _ in range(72)
        ]
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            for x0, y0, length, mult in drops:
                vx = -mult * (w / n_frames)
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
        gw, gh, w, h, n_frames, cols, fps = 180, 320, 360, 640, 16, 4, 12.0
        palette = [(255, 204, 88), (255, 140, 62), (92, 218, 255), (255, 118, 178), (255, 236, 172)]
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
        w, h, n_frames, cols, fps = 360, 640, 16, 4, 15.0
        frames = bytearray()
        for f in range(n_frames):
            fbuf = bytearray(w * h * 4)
            band_y = (f / n_frames) * h
            jitter = int(round(6.0 * math.sin(2.0 * math.pi * f / n_frames)))
            for y in range(h):
                row = y * w * 4
                dist_bar = min(abs(y - band_y), h - abs(y - band_y))
                if dist_bar < 22:
                    t = 1.0 - dist_bar / 22.0
                    # Chromatic split tracking bar + static snow speckles
                    col = (48, 232, 255) if y % 3 == 0 else ((255, 64, 192) if y % 3 == 1 else (238, 244, 255))
                    a_bar = int(round((0.30 + 0.35 * t) * 255.0))
                    fbuf[row : row + w * 4] = bytes([col[0], col[1], col[2], a_bar]) * w
                    for _ in range(18):
                        sx = (rng.randrange(w) + jitter) % w
                        fbuf[row + sx * 4 : row + sx * 4 + 4] = b"\xff\xff\xff\xd8"
                elif y >= h - 18:
                    # Bottom VHS head-switching tear band
                    fbuf[row : row + w * 4] = bytes([28, 32, 42, 165]) * w
                    for _ in range(28):
                        sx = rng.randrange(w)
                        fbuf[row + sx * 4 : row + sx * 4 + 4] = b"\xe8\xf6\xff\xd0"
                elif y % 4 == 0:
                    fbuf[row : row + w * 4] = bytes([8, 10, 14, 72]) * w
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), w, h, w, h, n_frames, cols, ffmpeg_bin)
        return png, w, h, {"frames": n_frames, "cols": cols, "fps": fps}

    if generator == "glitch_bars":
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 16.0
        # Cyclic smooth bursts around frames 3 and 11, subtle baseline bars around loop wrap (0/15)
        frames = bytearray()
        base_bars = [(180, 12, (0, 240, 255), 140), (540, 10, (255, 42, 185), 140)]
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
            gcols = [(0, 240, 255), (255, 40, 180), (74, 255, 146), (14, 16, 24), (255, 255, 255)]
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
        w, h, n_frames, cols, fps = 450, 800, 16, 4, 12.0
        hearts = [
            (
                rng.uniform(44, w - 44),
                rng.uniform(200, h - 60),
                rng.uniform(-55, 55),
                rng.uniform(160, 320),
                rng.uniform(17.0, 31.0),
                (i / 24.0 + rng.uniform(-0.02, 0.02)) % 1.0,
                rng.uniform(-0.28, 0.28),
                rng.choice([(255, 56, 108), (255, 86, 146), (235, 38, 86)]),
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
        gw, gh, dw, dh, n_frames, cols, fps = 150, 266, 450, 800, 16, 4, 14.0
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
        gw, gh, dw, dh, n_frames, cols, fps = 135, 240, 360, 640, 16, 4, 10.0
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
                fbuf[y * gw * 4 : (y + 1) * gw * 4] = bytes([168, 178, 194, base_a]) * gw
            for x0, y0, rad, sx_a, sy_a, ph, light in puffs:
                cx = x0 + sx_a * math.sin(cyc + ph)
                cy = y0 + sy_a * math.cos(cyc + ph * 1.3)
                col = (224, 232, 242) if light else (68, 78, 96)
                _draw_soft_disc(fbuf, gw, gh, cx, cy, rad, col, 0.22, power=1.7)
            frames.extend(fbuf)
        png = _encode_via_ffmpeg(bytes(frames), gw, gh, dw, dh, n_frames, cols, ffmpeg_bin)
        return png, dw, dh, {"frames": n_frames, "cols": cols, "fps": fps}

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
    """Generate a gentle, usable 33-point Adobe .cube 3D LUT."""
    size = 33
    contrast = float(params.get("contrast", 0.0))      # -0.3 .. +0.3
    sat = float(params.get("saturation", 1.0))         # 0.0 .. 1.3
    lift = float(params.get("lift", 0.0))              # 0.0 .. 0.08
    gain = float(params.get("gain", 1.0))              # 0.9 .. 1.08
    gamma = float(params.get("gamma", 1.0))            # 0.85 .. 1.15
    warmth = float(params.get("warmth", 0.0))          # -0.15 .. +0.15
    sh_tint = params.get("shadow_tint", [0.0, 0.0, 0.0])
    hi_tint = params.get("highlight_tint", [0.0, 0.0, 0.0])
    mid_tint = params.get("mid_tint", [0.0, 0.0, 0.0])
    bw = bool(params.get("bw", False))

    lines = [
        f'TITLE "{title}"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    denom = float(size - 1)
    for bi in range(size):
        b0 = bi / denom
        for gi in range(size):
            g0 = gi / denom
            for ri in range(size):
                r0 = ri / denom
                r, g, b = r0, g0, b0

                # Gentle gamma & S-curve contrast
                r = r ** gamma
                g = g ** gamma
                b = b ** gamma
                if contrast != 0.0:
                    r = r + contrast * (r * (1.0 - r) * (2.0 * r - 1.0) * 1.8)
                    g = g + contrast * (g * (1.0 - g) * (2.0 * g - 1.0) * 1.8)
                    b = b + contrast * (b * (1.0 - b) * (2.0 * b - 1.0) * 1.8)

                # Luminance
                luma = 0.2126 * r + 0.7152 * g + 0.0722 * b

                if bw:
                    # Subtle monochrome weights
                    mono = 0.26 * r + 0.64 * g + 0.10 * b
                    r = g = b = mono
                else:
                    # Saturation
                    r = luma + (r - luma) * sat
                    g = luma + (g - luma) * sat
                    b = luma + (b - luma) * sat

                # White balance warmth
                if warmth != 0.0:
                    w_mask = 1.0 - (2.0 * luma - 1.0) ** 2 * 0.4
                    r += warmth * w_mask
                    b -= warmth * w_mask

                # 3-way split toning (shadows, midtones, highlights)
                sh_w = (1.0 - _smoothstep(0.0, 0.55, luma)) * _smoothstep(0.0, 0.12, luma + 0.04)
                hi_w = _smoothstep(0.45, 0.95, luma) * (1.0 - _smoothstep(0.92, 1.0, luma) * 0.65)
                md_w = max(0.0, 1.0 - sh_w - hi_w)
                r += sh_tint[0] * sh_w + mid_tint[0] * md_w + hi_tint[0] * hi_w
                g += sh_tint[1] * sh_w + mid_tint[1] * md_w + hi_tint[1] * hi_w
                b += sh_tint[2] * sh_w + mid_tint[2] * md_w + hi_tint[2] * hi_w

                # Lift & gain
                r = lift + r * (gain - lift)
                g = lift + g * (gain - lift)
                b = lift + b * (gain - lift)

                lines.append(f"{_clamp01(r):.6f} {_clamp01(g):.6f} {_clamp01(b):.6f}")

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

    src_type = asset["source_type"]
    lic_text = ""

    if src_type == "url":
        url = asset["url"]
        data = download_cached(url, asset["sha256"], cache_key_path(cache_dir, url), offline)
        lic_url = asset["licence_url"]
        lic_bytes = download_cached(lic_url, asset["licence_sha256"], cache_key_path(cache_dir, lic_url), offline)
        lic_text = lic_bytes.decode("utf-8", errors="replace").strip()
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
            data = ogg_bytes_to_normalized_wav(raw, ffmpeg_bin)
            if sha256_bytes(data) != asset["sha256"]:
                raise BuildError(f"{path}: normalized WAV SHA-256 mismatch (expected {asset['sha256']}, got {sha256_bytes(data)})")
        else:
            data = raw
        source_ref = f"{url}#{member}"

    elif src_type == "generated":
        gen = asset["generator"]
        params = asset.get("params", {})
        if kind == "sound":
            data = synthesize_sound(gen, params)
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
        "tags": list(asset.get("tags", [])),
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
        entry["dur"] = wav_duration_ms(data)
    elif kind == "sticker":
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

    if pack_id == "sounds":
        buf = _new_canvas(w, h, (15, 20, 28), (22, 30, 44))
        all_wavs = [m for m in assets_meta if m["kind"] == "sound"]
        step = max(1, len(all_wavs) // 8)
        wavs = [asset_blobs[m["path"]] for m in all_wavs[::step][:8]]
        colors = ["0xffa424", "0x33d4ff", "0x72f1b8", "0xff5e7e"]
        for i, wb in enumerate(wavs):
            cw, ch = 212, 54
            cmd = [
                ffmpeg_bin, "-v", "error", "-i", "pipe:0",
                "-filter_complex", f"showwavespic=s={cw}x{ch}:colors={colors[i % len(colors)]}:split_channels=0",
                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
            ]
            wave_rgba = _run_ffmpeg(cmd, wb, "ffmpeg showwavespic")
            gx = 20 + (i % 2) * 228
            gy = 16 + (i // 2) * 62
            _draw_rect(buf, w, h, gx, gy, gx + cw, gy + ch, (24, 32, 46))
            _composite_rgba(buf, w, h, wave_rgba, cw, ch, gx, gy)
        return encode_webp_vp8l(bytes(buf), w, h)

    if pack_id == "stickers":
        buf = _new_canvas(w, h, (20, 24, 34), (32, 38, 54))
        pngs = [m for m in assets_meta if m["kind"] == "sticker"]
        step = max(1, len(pngs) // 18)
        picks = pngs[::step][:18]
        for idx, m in enumerate(picks):
            tile = _decode_first_frame_rgba(asset_blobs[m["path"]], 64, 64, ffmpeg_bin)
            gx = 24 + (idx % 6) * 74
            gy = 24 + (idx // 6) * 76
            _draw_rect(buf, w, h, gx - 4, gy - 4, gx + 68, gy + 68, (30, 36, 50))
            _composite_rgba(buf, w, h, tile, 64, 64, gx, gy)
        return encode_webp_vp8l(bytes(buf), w, h)

    if pack_id == "overlays":
        buf = _new_canvas(w, h, (22, 26, 38), (38, 44, 62))
        ovs = [m for m in assets_meta if m["kind"] == "overlay"][:8]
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
        luts = [m for m in assets_meta if m["kind"] == "look"][:8]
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
            licenses_bytes = build_licenses_txt(pack_id, assets_meta, lic_texts)

            ferroreel_name = f"{pack_id}-{version}.ferroreel"
            ferroreel_path = out_dir / ferroreel_name
            ferroreel_bytes = write_deterministic_ferroreel(ferroreel_path, pack_json_bytes, licenses_bytes, asset_blobs)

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
