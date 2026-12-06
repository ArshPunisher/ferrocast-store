"""Tests for tools/check_previews.py. The test pictures are PNGs made with ffmpeg (many ffmpeg builds can read WebP but not write it); the real catalog test reads the repository's WebP files."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_previews as cp  # noqa: E402


def make_webp(path: str, filter_graph: str, size: str = "960x540") -> None:
    subprocess.run(
        [cp.ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", f"{filter_graph}", "-frames:v", "1", path],
        check=True,
    )


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed to make and read the test pictures")
class CheckPreviewsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        os.makedirs(os.path.join(self.dir, "assets"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def judge(self, name: str, graph: str):
        path = os.path.join(self.dir, "assets", name)
        make_webp(path, graph)
        return cp.verdict(*cp.score(cp.gray_pixels(path, cp.W, cp.H)))

    def judge_nearly_blank(self):
        # A picture that is a flat colour plus faint noise: bright enough, but nothing to see.
        return self.judge("faint.png", "color=c=0x202830:s=960x540,noise=alls=3:allf=t")

    def test_a_flat_picture_is_refused(self) -> None:
        self.assertIn("flat", self.judge("flat.png", "color=c=0x202830:s=960x540"))

    def test_a_dark_gradient_with_only_edge_labels_is_refused_as_empty_in_the_middle(self) -> None:
        # What an in-game scene looks like: a smooth gradient and a busy webcam frame in a corner.
        graph = (
            "gradients=s=960x540:c0=0x10141c:c1=0x2a3550:x0=0:y0=0:x1=960:y1=540,"
            "drawbox=x=700:y=330:w=240:h=200:color=0x889099:t=fill,"
            "drawbox=x=20:y=20:w=200:h=24:color=0xe0e0e0:t=fill"
        )
        self.assertIn("empty in the middle", self.judge("ingame.png", graph))

    def test_a_nearly_blank_picture_with_faint_noise_is_refused(self) -> None:
        self.assertIsNotNone(self.judge_nearly_blank())

    def test_a_picture_with_detail_in_the_middle_passes(self) -> None:
        graph = "testsrc2=s=960x540:d=1"
        self.assertIsNone(self.judge("scene.png", graph))

    def test_a_file_that_is_not_a_picture_is_refused(self) -> None:
        path = os.path.join(self.dir, "assets", "bad.png")
        with open(path, "wb") as f:
            f.write(b"not a picture")
        with self.assertRaises(cp.PreviewError):
            cp.gray_pixels(path, cp.W, cp.H)

    def test_the_catalog_check_names_every_bad_picture_and_only_those(self) -> None:
        good = os.path.join(self.dir, "assets", "a-good.png")
        bad = os.path.join(self.dir, "assets", "a-bad.png")
        make_webp(good, "testsrc2=s=960x540:d=1")
        make_webp(bad, "color=c=0x101010:s=960x540")
        catalog = {
            "items": [
                {
                    "id": "a",
                    "assets": [
                        {"name": "good.png", "role": "preview", "mime": "image/png", "url": "assets/a-good.png"},
                        {"name": "bad.png", "role": "preview", "mime": "image/png", "url": "assets/a-bad.png"},
                        {"name": "loop.mp4", "role": "media", "mime": "video/mp4", "url": "assets/a-loop.mp4"},
                    ],
                }
            ]
        }
        with open(os.path.join(self.dir, "store-catalog.json"), "w", encoding="utf-8") as f:
            json.dump(catalog, f)
        bad_list = cp.check(self.dir)
        self.assertEqual(len(bad_list), 1, bad_list)
        self.assertTrue(bad_list[0].startswith("a/bad.png"), bad_list)

    # ---- alert shots: every pack with scene shots shows its alert over its own scene -------------

    def alert_catalog(self, *packs: tuple[str, list[str]]) -> dict:
        def asset(i: str, n: str) -> dict:
            return {"name": n, "role": "preview", "mime": "image/png", "url": f"assets/{i}-{n}"}

        return {"items": [{"id": i, "assets": [asset(i, n) for n in names]} for i, names in packs]}

    def test_an_alert_shot_over_the_packs_own_scene_passes(self) -> None:
        scene = "testsrc2=s=960x540:d=1"
        make_webp(os.path.join(self.dir, "assets", "theme-landscape-starting_soon.png"), scene)
        # The alert is a black card over the middle of the same scene.
        make_webp(
            os.path.join(self.dir, "assets", "theme-landscape-alert.png"),
            scene + ",drawbox=x=200:y=300:w=560:h=200:color=black:t=fill",
        )
        cat = self.alert_catalog(("theme", ["landscape-starting_soon.png", "landscape-alert.png"]))
        self.assertEqual(cp.alert_shots_over_scenes(cat, self.dir), [])

    def test_an_alert_on_a_bare_stage_is_refused_next_to_scene_shots(self) -> None:
        make_webp(os.path.join(self.dir, "assets", "theme-landscape-starting_soon.png"), "testsrc2=s=960x540:d=1")
        make_webp(
            os.path.join(self.dir, "assets", "theme-landscape-alert.png"),
            "color=c=0x1d2733:s=960x540,drawbox=x=200:y=300:w=560:h=200:color=0x889099:t=fill",
        )
        cat = self.alert_catalog(("theme", ["landscape-starting_soon.png", "landscape-alert.png"]))
        out = cp.alert_shots_over_scenes(cat, self.dir)
        self.assertEqual(len(out), 1, out)
        self.assertIn("theme/landscape-alert:", out[0])
        self.assertIn("not over the pack's scene", out[0])

    def scene_catalog(self, scenes: list[str], shots: list[str]) -> dict:
        item = {
            "id": "theme",
            "preview": {"design": {"kind": "theme", "content": {"scenes": [{"key": k} for k in scenes]}}},
            "assets": [{"name": n, "role": "preview", "url": f"assets/theme-{n}"} for n in shots],
        }
        return {"items": [item]}

    def test_every_scene_a_theme_pack_counts_has_a_shot_in_each_shape(self) -> None:
        keys = ["starting_soon", "in_game", "brb"]
        ok = [f"landscape-{k}.webp" for k in keys] + [f"vertical-{k}.webp" for k in keys] + ["landscape-alert.webp"]
        self.assertEqual(cp.scene_shots_complete(self.scene_catalog(keys, ok)), [])

    def test_a_scene_without_a_shot_is_named(self) -> None:
        keys = ["starting_soon", "in_game", "brb"]
        shots = [f"landscape-{k}.webp" for k in keys if k != "in_game"] + [
            f"vertical-{k}.webp" for k in keys if k != "brb"
        ]
        out = cp.scene_shots_complete(self.scene_catalog(keys, shots))
        self.assertEqual(
            out,
            [
                "theme: the in_game scene has no landscape shot",
                "theme: the brb scene has no vertical shot",
            ],
        )

    def test_a_pack_with_no_vertical_shots_is_not_asked_for_them(self) -> None:
        self.assertEqual(
            cp.scene_shots_complete(self.scene_catalog(["brb"], ["landscape-brb.webp"])),
            [],
        )

    def test_a_pack_with_a_scene_and_no_shots_at_all_is_left_to_the_other_checks(self) -> None:
        self.assertEqual(cp.scene_shots_complete(self.scene_catalog(["brb"], [])), [])

    def test_a_pack_with_scene_shots_must_have_an_alert_shot(self) -> None:
        make_webp(os.path.join(self.dir, "assets", "theme-landscape-brb.png"), "testsrc2=s=960x540:d=1")
        cat = self.alert_catalog(("theme", ["landscape-brb.png", "vertical-brb.png"]))
        self.assertEqual(cp.alert_shots_over_scenes(cat, self.dir), ["theme: no alert shot over the pack's scene"])

    def test_a_pack_that_is_only_an_alert_keeps_its_stage_alert_shot(self) -> None:
        make_webp(os.path.join(self.dir, "assets", "mascot-landscape-alert.png"), "color=c=0x1d2733:s=960x540")
        cat = self.alert_catalog(("mascot", ["landscape-alert.png"]))
        self.assertEqual(cp.alert_shots_over_scenes(cat, self.dir), [])

    # ---- in-game shots: drawn over the pack's OWN art, never one shared sunset ---------------------

    def write_sunset(self, name: str, w: int = 960, h: int = 540) -> None:
        """The shared sunset as a picture (a binary PGM, which ffmpeg reads), with a webcam frame on it."""
        gw, gh = 96, 54
        small = bytearray(cp.sunset_gray(gw, gh))
        pgm = os.path.join(self.dir, "assets", name + ".pgm")
        with open(pgm, "wb") as f:
            f.write(f"P5 {gw} {gh} 255\n".encode() + bytes(small))
        subprocess.run(
            [cp.ffmpeg(), "-v", "error", "-y", "-i", pgm, "-vf", f"scale={w}:{h}", "-frames:v", "1",
             os.path.join(self.dir, "assets", name)],
            check=True,
        )

    def in_game_catalog(self, shape: str = "landscape") -> dict:
        return self.alert_catalog(("theme", [f"{shape}-starting_soon.png", f"{shape}-in_game.png"]))

    def test_an_in_game_shot_over_a_different_picture_passes(self) -> None:
        art = "testsrc2=s=960x540:d=1"
        make_webp(os.path.join(self.dir, "assets", "theme-landscape-starting_soon.png"), art)
        make_webp(
            os.path.join(self.dir, "assets", "theme-landscape-in_game.png"),
            art + ",drawbox=x=700:y=330:w=240:h=200:color=0x889099:t=fill",
        )
        self.assertEqual(cp.in_game_shots_not_the_shared_sunset(self.in_game_catalog(), self.dir), [])

    def test_an_in_game_shot_over_the_shared_sunset_is_refused(self) -> None:
        make_webp(os.path.join(self.dir, "assets", "theme-landscape-starting_soon.png"), "testsrc2=s=960x540:d=1")
        self.write_sunset("theme-landscape-in_game.png")
        out = cp.in_game_shots_not_the_shared_sunset(self.in_game_catalog(), self.dir)
        self.assertEqual(len(out), 1, out)
        self.assertIn("theme/landscape-in_game:", out[0])
        self.assertIn("shared sunset", out[0])

    def test_the_vertical_in_game_shot_is_checked_too(self) -> None:
        make_webp(os.path.join(self.dir, "assets", "theme-vertical-starting_soon.png"), "testsrc2=s=540x960:d=1")
        self.write_sunset("theme-vertical-in_game.png", 540, 960)
        out = cp.in_game_shots_not_the_shared_sunset(self.in_game_catalog("vertical"), self.dir)
        self.assertEqual(len(out), 1, out)
        self.assertIn("theme/vertical-in_game:", out[0])
        self.assertIn("shared sunset", out[0])

    def test_the_sunset_reference_matches_the_old_shared_backdrop(self) -> None:
        # Sky purple at the top, bright at the horizon (about 61 %), dark sea below.
        gray = cp.sunset_gray(32, 18)
        row = lambda y: sum(gray[y * 32 : (y + 1) * 32]) / 32  # noqa: E731
        self.assertLess(row(0), 60)
        self.assertGreater(row(10), 170)
        self.assertLess(row(17), 50)

    def test_every_real_in_game_shot_is_clear_of_the_sunset_by_a_margin(self) -> None:
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "store-catalog.json"), "rb") as f:
            catalog = json.load(f)
        worst, seen = 0.0, 0
        for item in catalog["items"]:
            for a in item["assets"]:
                if not a["name"].endswith("-in_game.webp"):
                    continue
                w, h = (48, 27) if a["name"].startswith("landscape") else (27, 48)
                fine = cp.gray_pixels(os.path.join(repo, a["url"]), w, h)
                ref = cp.sunset_gray(w, h)
                worst = max(worst, sum(abs(x - y) <= cp.CELL_TOLERANCE for x, y in zip(fine, ref)) / len(fine))
                seen += 1
        self.assertGreaterEqual(seen, 46, "every theme pack has a wide and a vertical in-game shot")
        # Clear of the limit by at least a tenth, so a re-encode cannot flip the result.
        self.assertLessEqual(worst, cp.MAX_SUNSET_CELLS * 0.9)

    # ---- the grey camera stand-in must not show in any shot -------------------------------------

    def camera_picture(self, name: str, base: str = "testsrc2=s=960x540:d=1") -> str:
        """A picture with the old grey camera (slate plate, lighter head and shoulders) drawn on it."""
        graph = (
            f"{base},drawbox=x=600:y=300:w=320:h=200:color=0x3a414d:t=fill,"
            "drawbox=x=730:y=330:w=60:h=60:color=0x9aa3b0:t=fill,"
            "drawbox=x=700:y=400:w=120:h=100:color=0x7d8694:t=fill"
        )
        path = os.path.join(self.dir, "assets", name)
        make_webp(path, graph)
        return path

    def test_the_grey_camera_stand_in_is_found(self) -> None:
        path = self.camera_picture("cam.png")
        self.assertTrue(cp.has_camera_placeholder(cp.rgb_pixels(path, 192, 108), 192, 108))

    def test_a_picture_without_it_is_not_flagged(self) -> None:
        path = os.path.join(self.dir, "assets", "art.png")
        make_webp(path, "testsrc2=s=960x540:d=1")
        self.assertFalse(cp.has_camera_placeholder(cp.rgb_pixels(path, 192, 108), 192, 108))

    def test_the_same_greys_scattered_in_art_are_not_flagged(self) -> None:
        # Many small patches of the stand-in's greys, never one solid block.
        boxes = ",".join(
            f"drawbox=x={20 + 90 * i}:y={30 + 60 * (i % 7)}:w=14:h=14:color={c}:t=fill"
            for i, c in zip(range(10), ["0x3a414d", "0x9aa3b0", "0x7d8694"] * 4)
        )
        path = os.path.join(self.dir, "assets", "scatter.png")
        make_webp(path, f"testsrc2=s=960x540:d=1,{boxes}")
        self.assertFalse(cp.has_camera_placeholder(cp.rgb_pixels(path, 192, 108), 192, 108))

    def test_a_vertical_shot_with_the_stand_in_is_named_by_the_catalog_check(self) -> None:
        graph = (
            "testsrc2=s=540x960:d=1,drawbox=x=60:y=120:w=360:h=480:color=0x3a414d:t=fill,"
            "drawbox=x=200:y=200:w=90:h=90:color=0x9aa3b0:t=fill,drawbox=x=170:y=300:w=150:h=200:color=0x7d8694:t=fill"
        )
        make_webp(os.path.join(self.dir, "assets", "t-vertical-in_game.png"), graph)
        make_webp(os.path.join(self.dir, "assets", "t-landscape-in_game.png"), "testsrc2=s=960x540:d=1")
        cat = {
            "items": [
                {
                    "id": "t",
                    "assets": [
                        {"name": n, "role": "preview", "mime": "image/png", "url": f"assets/t-{n}"}
                        for n in ("vertical-in_game.png", "landscape-in_game.png")
                    ],
                }
            ]
        }
        out = cp.camera_placeholders(cat, self.dir)
        self.assertEqual(len(out), 1, out)
        self.assertTrue(out[0].startswith("t/vertical-in_game.png:"), out)
        self.assertIn("grey camera placeholder", out[0])

    def test_every_real_picture_clears_each_limit_by_at_least_twice(self) -> None:
        # The gate must not sit on the edge of the real pictures: a re-encode or another ffmpeg
        # build moves a score a little, never by half.
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(repo, "store-catalog.json"), "rb") as f:
            catalog = json.load(f)
        scores = [cp.score(cp.gray_pixels(os.path.join(repo, rel), cp.W, cp.H)) for _, _, rel in cp.previews(catalog)]
        self.assertTrue(scores)
        self.assertGreaterEqual(min(s[0] for s in scores), 2 * cp.MIN_CENTER_SHARE * 0.99)
        self.assertGreaterEqual(min(s[1] for s in scores), 2 * cp.MIN_CENTER_EDGE * 0.99)
        self.assertGreaterEqual(min(s[2] for s in scores), 2 * cp.MIN_STD * 0.99)

    def test_the_catalog_in_this_repository_passes(self) -> None:
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        self.assertEqual(cp.check(repo), [])


if __name__ == "__main__":
    unittest.main()
