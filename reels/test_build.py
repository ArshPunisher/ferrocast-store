#!/usr/bin/env python3
"""Verification suite for Ferrocast Reels resource packs."""

from __future__ import annotations

import json
import math
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

REELS_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(REELS_DIR))

import build  # noqa: E402

INDIAN_SCRIPTS = {
    "devanagari",
    "gurmukhi",
    "tamil",
    "telugu",
    "bengali",
    "gujarati",
    "kannada",
    "malayalam",
}

DEVANAGARI_MATRAS = "ािीुूेैोौ्ंः"


class ReelsPackBuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ffmpeg = build.find_ffmpeg()
        cls.sources_dir = REELS_DIR / "sources"
        cls.cache_dir = REELS_DIR / "cache"
        cls.out_dir = REELS_DIR / "out"
        cls.catalog_path = cls.out_dir / "catalog.json"
        if not cls.catalog_path.exists():
            raise RuntimeError("Run build.py before test_build.py")
        cls.catalog = json.loads(cls.catalog_path.read_text(encoding="utf-8"))
        cls.sources = {
            p.stem: json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(cls.sources_dir.glob("*.json"))
        }

    def test_sources_have_allowed_licences_pinned_urls_and_plain_names(self) -> None:
        self.assertEqual(set(self.sources.keys()), set(build.PACK_ORDER))
        allowed_non_country_flags = {
            "emoji/chequered_flag.png", "emoji/triangular_flag.png", "emoji/white_flag.png", "emoji/pirate_flag.png",
            "animated/chequered_flag.png", "animated/triangular_flag.png", "animated/white_flag.png", "animated/pirate_flag.png",
        }
        for pack_id, spec in self.sources.items():
            seen: set[str] = set()
            for asset in spec["assets"]:
                path = asset["path"]
                self.assertNotIn(path, seen, f"{pack_id}: duplicate path {path}")
                seen.add(path)
                build.validate_asset_path(path)
                kind = asset["kind"]
                group = asset.get("group")
                self.assertIn(group, build.CANONICAL_GROUPS[kind], f"{pack_id}/{path} invalid group {group!r}")
                tags = asset.get("tags", [])
                self.assertTrue(3 <= len(tags) <= 8, f"{pack_id}/{path} tags len={len(tags)}")
                self.assertEqual(len(set(tags)), len(tags), f"{pack_id}/{path} duplicate tags")
                self.assertEqual(tags[0], group, f"{pack_id}/{path} tags[0] != group")
                for t in tags:
                    self.assertRegex(t, build.TAG_RE, f"{pack_id}/{path} bad tag {t!r}")
                if kind == "sticker" and "flag" in path.lower():
                    self.assertIn(path.lower(), allowed_non_country_flags, f"{pack_id}/{path} country flag disallowed")
                self.assertNotIn("Flag:", str(asset.get("url", "")), f"{pack_id}/{path} country flag URL disallowed")
                self.assertIn(asset["licence"], build.ALLOWED_LICENCES, f"{pack_id}/{path}")
                self.assertTrue(asset.get("author"), f"{pack_id}/{path} missing author")
                self.assertTrue(asset.get("licence_url"), f"{pack_id}/{path} missing licence_url")
                self.assertRegex(asset["sha256"], r"^[0-9a-f]{64}$", f"{pack_id}/{path} bad sha256")
                if asset["source_type"] != "generated":
                    build.validate_pinned_url(asset["url"])
                    build.validate_pinned_url(asset["licence_url"])

    def test_security_validators_reject_bad_inputs(self) -> None:
        for bad_path in (
            "../etc/passwd",
            "/abs/path.ttf",
            "a\\b.png",
            "C:evil.png",
            ".hidden/a.png",
            "trailing./a.png",
            "file.",
            "CON.png",
            "sfx/com1.wav",
            "pack.json",
            "",
            "a/b/c/d/e.png",
        ):
            with self.assertRaises(build.BuildError, msg=bad_path):
                build.validate_asset_path(bad_path)
        for bad_contract in (
            {"path": "overlays/old.apng", "kind": "overlay", "title": "Bad", "tags": ["film", "grain", "bad"], "w": 360, "h": 640},
            {"path": "fonts/Bad.ttf", "kind": "font", "title": "Bad", "tags": ["display", "bold", "bad"], "family": "", "units_per_em": 1000, "win_ascent": 800, "win_descent": 200, "scripts": ["latin"]},
            {"path": "fonts/Zero.ttf", "kind": "font", "title": "Zero", "tags": ["display", "bold", "zero"], "family": "Zero", "units_per_em": 0, "win_ascent": 800, "win_descent": 200, "scripts": ["latin"]},
            {"path": "looks/bad.txt", "kind": "look", "title": "Bad", "tags": ["cinema", "lut", "bad"]},
            {"path": "overlays/huge.png", "kind": "overlay", "title": "Huge", "tags": ["film", "lut", "huge"], "w": 2048, "h": 2048, "sprite": {"frames": 25, "cols": 5, "fps": 12.0}},
            {"path": "looks/two_tags.cube", "kind": "look", "title": "Two Tags", "tags": ["cinema", "warm"]},
            {"path": "looks/nine_tags.cube", "kind": "look", "title": "Nine Tags", "tags": ["cinema", "a", "b", "c", "d", "e", "f", "g", "h"]},
            {"path": "looks/bad_tag.cube", "kind": "look", "title": "Bad Tag", "tags": ["cinema", "Bad Tag", "warm"]},
            {"path": "looks/dup_tag.cube", "kind": "look", "title": "Dup Tag", "tags": ["cinema", "warm", "warm"]},
            {"path": "looks/bad_grp.cube", "kind": "look", "title": "Bad Group", "tags": ["unknown-group", "warm", "film"]},
        ):
            with self.assertRaises(build.BuildError, msg=str(bad_contract)):
                build.validate_pack_asset_contract(bad_contract)
        for bad_url in (
            "http://example.com/file.ttf",
            "file:///etc/passwd",
            "https://raw.githubusercontent.com/org/repo/main/file.ttf",
            "https://raw.githubusercontent.com/org/repo/master/file.ttf",
            "https://media.githubusercontent.com/media/org/repo/main/a.png",
            "https://kenney.nl/download/abc/def?expires=12345",
        ):
            with self.assertRaises(build.BuildError, msg=bad_url):
                build.validate_pinned_url(bad_url)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(build.BuildError):
                build.build_asset(
                    {
                        "path": "luts/bad.cube",
                        "kind": "look",
                        "group": "cinema",
                        "title": "Bad",
                        "tags": ["cinema", "bad", "lut"],
                        "licence": "CC0-1.0",
                        "licence_url": "https://creativecommons.org/publicdomain/zero/1.0/",
                        "author": "Ferrocast",
                        "source_type": "generated",
                        "generator": "cube_lut",
                        "params": {},
                        "sha256": "",
                    },
                    pathlib.Path(td),
                    self.ffmpeg,
                    offline=True,
                    zip_cache={},
                )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(build.BuildError):
                build.build_asset(
                    {
                        "path": "luts/mismatch.cube",
                        "kind": "look",
                        "group": "warm",
                        "title": "Mismatch",
                        "tags": ["cinema", "mismatch", "lut"],
                        "licence": "CC0-1.0",
                        "licence_url": "https://creativecommons.org/publicdomain/zero/1.0/",
                        "author": "Ferrocast",
                        "source_type": "generated",
                        "generator": "cube_lut",
                        "params": {},
                        "sha256": "0" * 64,
                    },
                    pathlib.Path(td),
                    self.ffmpeg,
                    offline=True,
                    zip_cache={},
                )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(build.BuildError):
                build.build_asset(
                    {
                        "path": "fonts/Bad.ttf",
                        "kind": "font",
                        "group": "display",
                        "title": "Bad",
                        "tags": ["display", "bad", "font"],
                        "licence": "CC-BY-SA-4.0",
                        "licence_url": "https://example.com/lic",
                        "author": "Bad",
                        "source_type": "generated",
                        "generator": "none",
                        "sha256": "0" * 64,
                    },
                    pathlib.Path(td),
                    self.ffmpeg,
                    offline=True,
                    zip_cache={},
                )

    def test_catalog_and_pack_contents_and_hashes(self) -> None:
        self.assertEqual(self.catalog["v"], 1)
        packs = {p["id"]: p for p in self.catalog["packs"]}
        self.assertEqual(set(packs.keys()), set(build.PACK_ORDER))

        # No stale .ferropack files remain in out/, and every pack file ends in .ferroreel
        self.assertEqual(list(self.out_dir.glob("*.ferropack")), [])

        # Essentials must not share any file path (case-insensitive) with another pack
        ess_paths = {a["path"].lower() for a in self.sources["essentials"]["assets"]}
        for other_id, ospec in self.sources.items():
            if other_id == "essentials":
                continue
            other_paths = {a["path"].lower() for a in ospec["assets"]}
            self.assertEqual(ess_paths & other_paths, set(), f"essentials path clash with {other_id}")

        # Pack count & size expectations
        self.assertLess(packs["essentials"]["bytes"], build.MAX_ESSENTIALS_BYTES)
        self.assertEqual(packs["essentials"]["counts"], {"fonts": 10, "sounds": 24, "stickers": 24})
        self.assertGreaterEqual(packs["fonts-latin"]["counts"]["fonts"], 77)
        self.assertGreaterEqual(packs["fonts-india"]["counts"]["fonts"], 36)
        self.assertGreaterEqual(packs["sounds"]["counts"]["sounds"], 340)
        self.assertGreaterEqual(packs["music"]["counts"]["sounds"], 20)
        self.assertLessEqual(packs["music"]["counts"]["sounds"], 40)
        self.assertGreaterEqual(packs["stickers"]["counts"]["stickers"], 590)
        self.assertGreaterEqual(packs["stickers-animated"]["counts"]["stickers"], 55)
        self.assertGreaterEqual(packs["overlays"]["counts"]["overlays"] + packs["overlays-2"]["counts"]["overlays"], 78)
        self.assertGreaterEqual(packs["looks"]["counts"]["looks"], 78)

        for pack_id, pmeta in packs.items():
            self.assertTrue(pmeta["file"].endswith(".ferroreel"), pmeta["file"])
            fpath = self.out_dir / pmeta["file"]
            self.assertTrue(fpath.exists(), f"missing {fpath}")
            raw = fpath.read_bytes()
            self.assertEqual(len(raw), pmeta["bytes"])
            self.assertLessEqual(len(raw), build.MAX_ARCHIVE_BYTES, f"{pack_id} archive exceeds 40 MB split limit")
            self.assertEqual(build.sha256_bytes(raw), pmeta["sha256"])

            with zipfile.ZipFile(fpath, "r") as zf:
                names = zf.namelist()
                self.assertEqual(names[:2], ["pack.json", "LICENSES.txt"])
                for zi in zf.infolist():
                    self.assertEqual(zi.date_time, build.FIXED_ZIP_TIME, f"{pack_id}:{zi.filename}")

                pack_json_raw = zf.read("pack.json")
                self.assertLessEqual(len(pack_json_raw), build.MAX_INDEX_BYTES, f"{pack_id} pack.json exceeds 4 MB")
                pack_json = json.loads(pack_json_raw)
                self.assertEqual(pack_json["id"], pack_id)
                self.assertEqual(pack_json["version"], pmeta["version"])
                self.assertLessEqual(len(pack_json["assets"]), build.MAX_ASSETS_PER_PACK)
                lic_txt = zf.read("LICENSES.txt").decode("utf-8")
                self.assertIn("FULL LICENCE TEXTS", lic_txt)

                expected_asset_names = sorted(a["path"] for a in pack_json["assets"])
                self.assertEqual(names[2:], expected_asset_names)

                seen_lower: set[str] = set()
                unpacked_total = 0
                src_by_path = {a["path"]: a for a in self.sources[pack_id]["assets"]}
                for entry in pack_json["assets"]:
                    ap = entry["path"]
                    self.assertNotIn(ap.lower(), seen_lower, f"{pack_id}: case-insensitive duplicate {ap}")
                    seen_lower.add(ap.lower())
                    build.validate_asset_path(ap)
                    self.assertIn(entry["licence"], build.ALLOWED_LICENCES)
                    self.assertIn(ap, lic_txt)
                    blob = zf.read(ap)
                    self.assertEqual(len(blob), entry["bytes"])
                    unpacked_total += len(blob)
                    self.assertEqual(build.sha256_bytes(blob), entry["sha256"])
                    self.assertEqual(entry["sha256"], src_by_path[ap]["sha256"])
                    build.validate_pack_asset_contract(entry, blob)
                self.assertLessEqual(unpacked_total, build.MAX_PACK_BYTES)

    def test_no_pack_holds_the_same_file_twice(self) -> None:
        for p in self.catalog["packs"]:
            with zipfile.ZipFile(self.out_dir / p["file"]) as zf:
                seen: dict[str, str] = {}
                for a in json.loads(zf.read("pack.json"))["assets"]:
                    self.assertNotIn(a["sha256"], seen, f"{p['id']}: {a['path']} equals {seen.get(a['sha256'])}")
                    seen[a["sha256"]] = a["path"]

    def test_generated_sounds_follow_their_recipe(self) -> None:
        with self.assertRaises(build.BuildError):
            build.synthesize_sound("notification", {"seed": 1, "notes": [440.0]})
        for name in ("essentials", "sounds"):
            for a in json.loads((self.sources_dir / f"{name}.json").read_text(encoding="utf-8"))["assets"]:
                if a["kind"] == "sound" and a["source_type"] == "generated":
                    data = build.synthesize_sound(a["generator"], a["params"])
                    want = a["params"]["dur_s"] * 1000
                    self.assertAlmostEqual(build.wav_duration_ms(data), want, delta=2, msg=a["path"])

    def test_fonts_open_and_cover_claimed_scripts(self) -> None:
        covered_indian: set[str] = set()
        seen_family_weight: dict[tuple[str, int], str] = {}
        seen_families: dict[str, str] = {}
        for pack_id in ("essentials", "fonts-latin", "fonts-india"):
            pmeta = next(p for p in self.catalog["packs"] if p["id"] == pack_id)
            src_by_path = {a["path"]: a for a in self.sources[pack_id]["assets"]}
            with zipfile.ZipFile(self.out_dir / pmeta["file"], "r") as zf:
                pack_json = json.loads(zf.read("pack.json"))
                for entry in pack_json["assets"]:
                    if entry["kind"] != "font":
                        continue
                    ttf = zf.read(entry["path"])
                    tables = build.parse_sfnt_tables(ttf)
                    self.assertIn("head", tables)
                    self.assertIn("OS/2", tables)
                    self.assertIn("name", tables)
                    self.assertIn("cmap", tables)
                    fmeta = build.parse_font_metadata(ttf)
                    self.assertEqual(entry["family"], fmeta["family"])
                    self.assertEqual(entry["units_per_em"], fmeta["units_per_em"])
                    self.assertEqual(entry["win_ascent"], fmeta["win_ascent"])
                    self.assertEqual(entry["win_descent"], fmeta["win_descent"])
                    self.assertGreater(entry["units_per_em"], 0)
                    self.assertGreater(entry["win_ascent"] + entry["win_descent"], 0)
                    self.assertEqual(entry["scripts"], fmeta["scripts"])
                    self.assertFalse(fmeta["has_fvar"], f"{pack_id}/{entry['path']} unexpectedly contains fvar")
                    self.assertEqual(fmeta["var_hits"], [], f"{pack_id}/{entry['path']} has variable names")

                    fk = (entry["family"].lower(), fmeta["weight"])
                    self.assertNotIn(fk, seen_family_weight, f"family+weight clash {fk} with {seen_family_weight.get(fk)}")
                    seen_family_weight[fk] = f"{pack_id}/{entry['path']}"
                    fl = entry["family"].lower()
                    self.assertNotIn(fl, seen_families, f"family clash {fl!r} with {seen_families.get(fl)}")
                    seen_families[fl] = f"{pack_id}/{entry['path']}"

                    cmap = build.parse_ttf_cmap(ttf)
                    scripts = src_by_path[entry["path"]].get("scripts", ["latin"])
                    self.assertEqual(set(entry["scripts"]), set(scripts), f"{pack_id}/{entry['path']} script mismatch")
                    for sc in scripts:
                        sample = build.SCRIPT_SAMPLES[sc]
                        if sc == "devanagari":
                            sample += DEVANAGARI_MATRAS
                        missing = [ch for ch in sample if ord(ch) not in cmap]
                        self.assertEqual(missing, [], f"{pack_id}/{entry['path']} missing {sc}: {missing}")
                        if sc in INDIAN_SCRIPTS:
                            covered_indian.add(sc)
        self.assertEqual(covered_indian, INDIAN_SCRIPTS)

        # Negative check: Anton must not claim Devanagari
        ess_meta = next(p for p in self.catalog["packs"] if p["id"] == "essentials")
        with zipfile.ZipFile(self.out_dir / ess_meta["file"], "r") as zf:
            anton = zf.read("fonts/Anton-Regular.ttf")
            cmap = build.parse_ttf_cmap(anton)
            self.assertFalse(all(ord(ch) in cmap for ch in build.SCRIPT_SAMPLES["devanagari"]))

    def test_sounds_decode_and_peak_at_or_below_minus_1_dbfs(self) -> None:
        limit_amp = 32767.0 * (10.0 ** (-1.0 / 20.0))
        for pack_id in ("essentials", "sounds", "music"):
            pmeta = next(p for p in self.catalog["packs"] if p["id"] == pack_id)
            with zipfile.ZipFile(self.out_dir / pmeta["file"], "r") as zf:
                pack_json = json.loads(zf.read("pack.json"))
                for entry in pack_json["assets"]:
                    if entry["kind"] != "sound":
                        continue
                    blob = zf.read(entry["path"])
                    if pack_id == "music":
                        self.assertEqual(blob[4:8], b"ftyp", f"{entry['path']} not M4A ftyp")
                        self.assertEqual(blob[8:12], b"M4A ", f"{entry['path']} major brand not M4A")
                        self.assertGreaterEqual(entry["dur"], 10000, f"{entry['path']} shorter than 10s")
                        self.assertLessEqual(entry["dur"], 60000, f"{entry['path']} longer than 60s")
                        self.assertEqual(entry["tags"][0], "music", entry["path"])
                        self.assertTrue(any(t.startswith("bpm-") for t in entry["tags"]), entry["path"])
                    else:
                        self.assertEqual(blob[:4], b"RIFF")
                        self.assertEqual(blob[8:12], b"WAVE")
                    proc = subprocess.run(
                        [self.ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "44100", "pipe:1"],
                        input=blob,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, f"{pack_id}/{entry['path']}: {proc.stderr.decode()}")
                    n = len(proc.stdout) // 2
                    self.assertGreater(n, 0, f"{pack_id}/{entry['path']} empty audio")
                    samples = struct.unpack(f"<{n}h", proc.stdout[: n * 2])
                    peak = max(abs(s) for s in samples)
                    self.assertGreater(peak, 0, f"{pack_id}/{entry['path']} silent")
                    self.assertLessEqual(peak, limit_amp + 1.0, f"{pack_id}/{entry['path']} peak={peak} exceeds -1 dBFS")
                    dbfs = 20.0 * math.log10(peak / 32767.0)
                    self.assertLessEqual(dbfs, -1.0, f"{pack_id}/{entry['path']} {dbfs:.2f} dBFS")

    def test_stickers_overlays_and_looks_are_valid(self) -> None:
        # Static Stickers: >= 70 shapes are 512x512 RGBA with transparency; all decode cleanly
        st_meta = next(p for p in self.catalog["packs"] if p["id"] == "stickers")
        with zipfile.ZipFile(self.out_dir / st_meta["file"], "r") as zf:
            pj = json.loads(zf.read("pack.json"))
            self.assertGreaterEqual(len(pj["assets"]), 590)
            shape_count = 0
            for e in pj["assets"]:
                png = zf.read(e["path"])
                self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                if e["path"].startswith("shapes/"):
                    shape_count += 1
                    self.assertEqual((e["w"], e["h"]), (512, 512))
                    proc = subprocess.run(
                        [self.ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1"],
                        input=png, capture_output=True, check=True,
                    )
                    alphas = proc.stdout[3::4]
                    self.assertIn(0, alphas, f"{e['path']} missing transparent pixels")
                    self.assertGreater(max(alphas), 200, f"{e['path']} missing opaque pixels")
            self.assertGreaterEqual(shape_count, 70)

        # Animated Stickers: 60 sprite sheets <= 4096 px WebGL2-safe, 16..36 frames, valid alpha
        sa_meta = next(p for p in self.catalog["packs"] if p["id"] == "stickers-animated")
        with zipfile.ZipFile(self.out_dir / sa_meta["file"], "r") as zf:
            pj = json.loads(zf.read("pack.json"))
            self.assertGreaterEqual(len(pj["assets"]), 55)
            for e in pj["assets"]:
                png = zf.read(e["path"])
                self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                sp = e.get("sprite")
                self.assertIsNotNone(sp, f"{e['path']} missing sprite")
                frames, cols, fps = sp["frames"], sp["cols"], sp["fps"]
                self.assertTrue(16 <= frames <= 36, f"{e['path']} frames={frames}")
                self.assertGreater(fps, 0.0)
                sw, sh = build.image_dimensions(png)
                rows = (frames + cols - 1) // cols
                self.assertEqual((sw, sh), (cols * e["w"], rows * e["h"]), e["path"])
                self.assertLessEqual(max(sw, sh), 4096, f"{e['path']} sheet exceeds WebGL2 4096px")
                for fidx in (0, frames // 2):
                    cx, cy = (fidx % cols) * e["w"], (fidx // cols) * e["h"]
                    proc = subprocess.run(
                        [
                            self.ffmpeg, "-v", "error", "-i", "pipe:0",
                            "-vf", f"crop={e['w']}:{e['h']}:{cx}:{cy}:exact=1,format=rgba",
                            "-frames:v", "1", "-f", "rawvideo", "pipe:1",
                        ],
                        input=png, capture_output=True, check=True,
                    )
                    alphas = proc.stdout[3::4]
                    self.assertIn(0, alphas, f"{e['path']} frame {fidx} missing transparent bg")
                    self.assertGreater(max(alphas), 160, f"{e['path']} frame {fidx} blank")

        # Overlays (overlays + overlays-2): ~80 items, <= 3 MB, sprite sheets 16..36 frames & <= 4096 px
        total_ov = 0
        sprite_count = 0
        for ov_pack in ("overlays", "overlays-2"):
            ov_meta = next(p for p in self.catalog["packs"] if p["id"] == ov_pack)
            with zipfile.ZipFile(self.out_dir / ov_meta["file"], "r") as zf:
                pj = json.loads(zf.read("pack.json"))
                total_ov += len(pj["assets"])
                for e in pj["assets"]:
                    raw = zf.read(e["path"])
                    self.assertLessEqual(len(raw), build.MAX_OVERLAY_BYTES, e["path"])
                    self.assertFalse(e["path"].lower().endswith(".apng"), e["path"])
                    sw, sh = build.image_dimensions(raw)
                    self.assertLessEqual(max(sw, sh), build.MAX_OVERLAY_SIDE, e["path"])
                    self.assertLessEqual(sw * sh, build.MAX_OVERLAY_PIXELS, e["path"])
                    sp = e.get("sprite")
                    if sp is not None:
                        sprite_count += 1
                        frames, cols, fps = sp["frames"], sp["cols"], sp["fps"]
                        self.assertTrue(16 <= frames <= 36, f"{e['path']} frames={frames}")
                        rows = (frames + cols - 1) // cols
                        self.assertEqual((sw, sh), (cols * e["w"], rows * e["h"]), e["path"])
                        self.assertLessEqual(max(sw, sh), 4096, f"{e['path']} sheet exceeds WebGL2 4096px")
                        self.assertGreaterEqual(cols, 1)
                        self.assertGreater(fps, 0.0)
                        peak_alpha = 0
                        for fidx in (3, frames - 1):
                            cx, cy = (fidx % cols) * e["w"], (fidx // cols) * e["h"]
                            proc = subprocess.run(
                                [
                                    self.ffmpeg, "-v", "error", "-i", "pipe:0",
                                    "-vf", f"crop={e['w']}:{e['h']}:{cx}:{cy}:exact=1,format=rgba",
                                    "-frames:v", "1", "-f", "rawvideo", "pipe:1",
                                ],
                                input=raw, capture_output=True, check=True,
                            )
                            alphas = proc.stdout[3::4]
                            self.assertIn(0, alphas, f"{e['path']} frame {fidx} missing transparent background")
                            peak_alpha = max(peak_alpha, max(alphas))
                        self.assertGreater(peak_alpha, 15, f"{e['path']} blank overlay")
                    else:
                        self.assertEqual((sw, sh), (e["w"], e["h"]), e["path"])
                        proc = subprocess.run(
                            [self.ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1"],
                            input=raw, capture_output=True, check=True,
                        )
                        alphas = proc.stdout[3::4]
                        self.assertIn(0, alphas, f"{e['path']} missing transparent background")
                        self.assertGreater(max(alphas), 15, f"{e['path']} blank overlay")
        self.assertGreaterEqual(total_ov, 78)
        self.assertGreaterEqual(sprite_count, 55)

        # Looks: ~80 x 33^3 .cube files validated with ffmpeg lut3d + distinctness + grey ramp + no clipping
        lk_meta = next(p for p in self.catalog["packs"] if p["id"] == "looks")
        look_samples: list[tuple[str, list[tuple[float, float, float]]]] = []
        with zipfile.ZipFile(self.out_dir / lk_meta["file"], "r") as zf:
            pj = json.loads(zf.read("pack.json"))
            self.assertGreaterEqual(len(pj["assets"]), 78)
            with tempfile.TemporaryDirectory() as td:
                cube_path = pathlib.Path(td) / "test.cube"
                for e in pj["assets"]:
                    txt = zf.read(e["path"]).decode("ascii")
                    lines = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.startswith("#")]
                    self.assertTrue(any(ln == "LUT_3D_SIZE 33" for ln in lines), e["path"])
                    data_lines = [ln for ln in lines if ln[0].isdigit()]
                    self.assertEqual(len(data_lines), 33 ** 3, e["path"])
                    rows = [tuple(float(v) for v in ln.split()) for ln in data_lines]
                    grey = [rows[i * 1089 + i * 33 + i] for i in range(33)]
                    lums = [0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in grey]
                    for k in range(32):
                        self.assertGreaterEqual(lums[k + 1], lums[k] - 1e-5, f"{e['path']} grey reversal at {k}")
                        self.assertLess(lums[k + 1] - lums[k], 0.14, f"{e['path']} grey banding jump at {k}")
                    self.assertGreaterEqual(lums[-1] - lums[0], 0.60, f"{e['path']} collapsed dynamic range")
                    self.assertGreater(lums[5], lums[0] + 0.04, f"{e['path']} shadow range clipped")
                    self.assertGreater(lums[-1], lums[-6] + 0.04, f"{e['path']} highlight range clipped")
                    samp = [rows[bi * 1089 + gi * 33 + ri] for bi in range(0, 33, 8) for gi in range(0, 33, 8) for ri in range(0, 33, 8)]
                    look_samples.append((e["path"], samp))
                    cube_path.write_text(txt, encoding="ascii")
                    proc = subprocess.run(
                        [
                            self.ffmpeg, "-v", "error",
                            "-f", "lavfi", "-i", "testsrc2=s=64x64:d=0.1",
                            "-vf", "lut3d=file=test.cube",
                            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
                        ],
                        cwd=td, capture_output=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 0, f"{e['path']}: {proc.stderr.decode()}")

        for i in range(len(look_samples)):
            pi, si = look_samples[i]
            for j in range(i + 1, len(look_samples)):
                pj_path, sj = look_samples[j]
                rms = math.sqrt(sum((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 for a, b in zip(si, sj)) / (3.0 * len(si)))
                self.assertGreaterEqual(rms, 0.014, f"LUT pair too close: {pi} vs {pj_path} (rms={rms:.4f})")

    def test_previews_decode_and_hold_detail(self) -> None:
        for pack_id in build.PACK_ORDER:
            p = self.out_dir / "previews" / f"{pack_id}.webp"
            self.assertTrue(p.exists(), f"missing preview {p}")
            data = p.read_bytes()
            self.assertEqual(data[:4], b"RIFF")
            self.assertEqual(data[8:16], b"WEBPVP8L")
            proc = subprocess.run(
                [self.ffmpeg, "-v", "error", "-i", str(p), "-vf", "scale=192:108:flags=area,format=gray", "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                capture_output=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{p}: {proc.stderr.decode()}")
            gray = proc.stdout
            self.assertEqual(len(gray), 192 * 108)
            mean = sum(gray) / len(gray)
            std = (sum((v - mean) ** 2 for v in gray) / len(gray)) ** 0.5
            self.assertGreater(std, 11.0, f"{pack_id}.webp too flat: std={std:.2f}")

    def test_build_is_byte_for_byte_repeatable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_out = pathlib.Path(td) / "out"
            cat2 = build.build_all(self.sources_dir, self.cache_dir, tmp_out, offline=True)
            self.assertEqual(cat2, self.catalog)
            self.assertEqual(
                (tmp_out / "catalog.json").read_bytes(),
                (self.out_dir / "catalog.json").read_bytes(),
            )
            for p in self.catalog["packs"]:
                self.assertEqual(
                    (tmp_out / p["file"]).read_bytes(),
                    (self.out_dir / p["file"]).read_bytes(),
                    f"non-deterministic {p['file']}",
                )
                self.assertEqual(
                    (tmp_out / "previews" / f"{p['id']}.webp").read_bytes(),
                    (self.out_dir / "previews" / f"{p['id']}.webp").read_bytes(),
                    f"non-deterministic preview {p['id']}.webp",
                )


if __name__ == "__main__":
    unittest.main()
