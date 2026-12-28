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
        for pack_id, spec in self.sources.items():
            seen: set[str] = set()
            for asset in spec["assets"]:
                path = asset["path"]
                self.assertNotIn(path, seen, f"{pack_id}: duplicate path {path}")
                seen.add(path)
                build.validate_asset_path(path)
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
            {"path": "overlays/old.apng", "kind": "overlay", "w": 360, "h": 640},
            {"path": "fonts/Bad.ttf", "kind": "font", "family": "", "units_per_em": 1000, "win_ascent": 800, "win_descent": 200, "scripts": ["latin"]},
            {"path": "fonts/Zero.ttf", "kind": "font", "family": "Zero", "units_per_em": 0, "win_ascent": 800, "win_descent": 200, "scripts": ["latin"]},
            {"path": "looks/bad.txt", "kind": "look"},
            {"path": "overlays/huge.png", "kind": "overlay", "w": 2048, "h": 2048, "sprite": {"frames": 25, "cols": 5, "fps": 12.0}},
        ):
            with self.assertRaises(build.BuildError, msg=str(bad_contract)):
                build.validate_pack_asset_contract(bad_contract)
        for bad_url in (
            "http://example.com/file.ttf",
            "file:///etc/passwd",
            "https://raw.githubusercontent.com/org/repo/main/file.ttf",
            "https://raw.githubusercontent.com/org/repo/master/file.ttf",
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
                        "title": "Bad",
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
                        "path": "fonts/Bad.ttf",
                        "kind": "font",
                        "title": "Bad",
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
        self.assertEqual(packs["fonts-latin"]["counts"], {"fonts": 60})
        self.assertEqual(packs["fonts-india"]["counts"], {"fonts": 25})
        self.assertGreaterEqual(packs["sounds"]["counts"]["sounds"], 120)
        self.assertGreaterEqual(packs["stickers"]["counts"]["stickers"], 220)
        self.assertEqual(packs["overlays"]["counts"], {"overlays": 24})
        self.assertEqual(packs["looks"]["counts"], {"looks": 24})

        for pack_id, pmeta in packs.items():
            self.assertTrue(pmeta["file"].endswith(".ferroreel"), pmeta["file"])
            fpath = self.out_dir / pmeta["file"]
            self.assertTrue(fpath.exists(), f"missing {fpath}")
            raw = fpath.read_bytes()
            self.assertEqual(len(raw), pmeta["bytes"])
            self.assertEqual(build.sha256_bytes(raw), pmeta["sha256"])

            with zipfile.ZipFile(fpath, "r") as zf:
                names = zf.namelist()
                self.assertEqual(names[:2], ["pack.json", "LICENSES.txt"])
                for zi in zf.infolist():
                    self.assertEqual(zi.date_time, build.FIXED_ZIP_TIME, f"{pack_id}:{zi.filename}")

                pack_json = json.loads(zf.read("pack.json"))
                self.assertEqual(pack_json["id"], pack_id)
                self.assertEqual(pack_json["version"], pmeta["version"])
                self.assertLessEqual(len(pack_json["assets"]), 2000)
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
        for pack_id in ("essentials", "sounds"):
            pmeta = next(p for p in self.catalog["packs"] if p["id"] == pack_id)
            with zipfile.ZipFile(self.out_dir / pmeta["file"], "r") as zf:
                pack_json = json.loads(zf.read("pack.json"))
                for entry in pack_json["assets"]:
                    if entry["kind"] != "sound":
                        continue
                    wav = zf.read(entry["path"])
                    self.assertEqual(wav[:4], b"RIFF")
                    self.assertEqual(wav[8:12], b"WAVE")
                    proc = subprocess.run(
                        [self.ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "44100", "pipe:1"],
                        input=wav,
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
        # Stickers: shapes are 512x512 RGBA with transparency; all decode cleanly
        st_meta = next(p for p in self.catalog["packs"] if p["id"] == "stickers")
        with zipfile.ZipFile(self.out_dir / st_meta["file"], "r") as zf:
            pj = json.loads(zf.read("pack.json"))
            for e in pj["assets"]:
                png = zf.read(e["path"])
                self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                if e["path"].startswith("shapes/"):
                    self.assertEqual((e["w"], e["h"]), (512, 512))
                    proc = subprocess.run(
                        [self.ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1"],
                        input=png, capture_output=True, check=True,
                    )
                    alphas = proc.stdout[3::4]
                    self.assertIn(0, alphas, f"{e['path']} missing transparent pixels")
                    self.assertGreater(max(alphas), 200, f"{e['path']} missing opaque pixels")

        # Overlays: 24 items, <= 3 MB, sprite sheets verify cols*w by rows*h, <= 8192 px, no APNG
        ov_meta = next(p for p in self.catalog["packs"] if p["id"] == "overlays")
        with zipfile.ZipFile(self.out_dir / ov_meta["file"], "r") as zf:
            pj = json.loads(zf.read("pack.json"))
            self.assertEqual(len(pj["assets"]), 24)
            sprite_count = 0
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
                    rows = (frames + cols - 1) // cols
                    self.assertEqual((sw, sh), (cols * e["w"], rows * e["h"]), e["path"])
                    self.assertGreaterEqual(frames, 2)
                    self.assertGreaterEqual(cols, 1)
                    self.assertGreater(fps, 0.0)
                    # Verify mid-animation frame (e.g. frame 3) crops cleanly via ffmpeg as in graph.rs
                    cx, cy = (3 % cols) * e["w"], (3 // cols) * e["h"]
                    proc = subprocess.run(
                        [
                            self.ffmpeg, "-v", "error", "-i", "pipe:0",
                            "-vf", f"crop={e['w']}:{e['h']}:{cx}:{cy}:exact=1,format=rgba",
                            "-frames:v", "1", "-f", "rawvideo", "pipe:1",
                        ],
                        input=raw, capture_output=True, check=True,
                    )
                else:
                    self.assertEqual((sw, sh), (e["w"], e["h"]), e["path"])
                    proc = subprocess.run(
                        [self.ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1"],
                        input=raw, capture_output=True, check=True,
                    )
                alphas = proc.stdout[3::4]
                self.assertIn(0, alphas, f"{e['path']} missing transparent background")
                self.assertGreater(max(alphas), 15, f"{e['path']} blank overlay")
            self.assertEqual(sprite_count, 17)

        # Looks: 24 x 33^3 .cube files validated with ffmpeg lut3d
        lk_meta = next(p for p in self.catalog["packs"] if p["id"] == "looks")
        with zipfile.ZipFile(self.out_dir / lk_meta["file"], "r") as zf:
            pj = json.loads(zf.read("pack.json"))
            self.assertEqual(len(pj["assets"]), 24)
            with tempfile.TemporaryDirectory() as td:
                cube_path = pathlib.Path(td) / "test.cube"
                for e in pj["assets"]:
                    txt = zf.read(e["path"]).decode("ascii")
                    lines = [ln.strip() for ln in txt.splitlines() if ln.strip() and not ln.startswith("#")]
                    self.assertTrue(any(ln == "LUT_3D_SIZE 33" for ln in lines), e["path"])
                    data_lines = [ln for ln in lines if ln[0].isdigit()]
                    self.assertEqual(len(data_lines), 33 ** 3, e["path"])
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
