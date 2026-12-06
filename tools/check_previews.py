#!/usr/bin/env python3
"""Fails when a store preview picture is blank, near-empty, or not a usable gallery shot.

The detail view of a pack shows its `preview` pictures one after another. A shot of an empty
scene (a dark gradient with a webcam frame and a small label), a flat colour, or a picture that does not decode
tells the buyer nothing, so it must not ship. The check looks at how much of the middle of the
picture holds detail: the share of small blocks whose pixels differ clearly from each other.

  python3 tools/check_previews.py            # check store-catalog.json, exit 1 on a bad picture
  python3 tools/check_previews.py --list     # print every picture's score

Needs `ffmpeg` on the PATH (it decodes the WebP/PNG/JPEG pictures); the rest is the standard
library.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

# The picture is shrunk to this size before it is judged (a screenshot is 960x540 or 540x960).
W, H = 192, 108
BLOCK = 8
# A block "holds detail" when its gray values spread more than this (0-255 scale, std dev).
BUSY_STD = 6.0

# Three plain tests for "blank or near-empty". Each limit is set at HALF of the weakest real
# picture in the catalog, so a normal re-encode or a different ffmpeg build cannot flip one
# (measured on the 259 real scene pictures: weakest values 0.111, 0.94 and 11.4; the 0.111 is
# Paper Cut Spring's vertical in-game shot, soft paper hills over a light sky).
#  - the share of blocks holding detail in the middle half of the picture (real: 0.111 or more)
MIN_CENTER_SHARE = 0.055
#  - how sharp the middle is: mean gray step between neighbouring pixels (real: 0.94 or more)
MIN_CENTER_EDGE = 0.47
#  - how much the brightness varies over the whole picture: a flat colour is near 0 (real: 11.4 or more)
MIN_STD = 5.5
# Of the 46 in-game shots dropped from the first 26 packs (a dark gradient, a webcam frame in a
# corner, one small label), the first limits flagged 40; the other 6 were dropped by hand. Since
# then the real pictures changed (art-only in-game and just-chatting shots, no camera), so the
# limits were lowered to stay at half of the weakest real picture: share 0.07 to 0.055, edge 0.58
# to 0.47, spread 6 to 5.5. The check is a guard against a blank or empty picture shipping again,
# not a judge of taste.


class PreviewError(Exception):
    pass


def ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise PreviewError("ffmpeg is needed to look at the pictures but was not found on the PATH")
    return path


def gray_pixels(path: str, width: int, height: int) -> bytes:
    """The picture as `width*height` gray bytes, shrunk with area averaging."""
    cmd = [
        ffmpeg(), "-v", "error", "-i", path,
        "-vf", f"scale={width}:{height}:flags=area,format=gray",
        "-frames:v", "1", "-f", "rawvideo", "-",
    ]
    out = subprocess.run(cmd, capture_output=True, check=False)
    if out.returncode != 0 or len(out.stdout) != width * height:
        raise PreviewError(f"{path}: can't be decoded ({out.stderr.decode(errors='replace').strip()[:120]})")
    return out.stdout


def score(pixels: bytes, width: int = W, height: int = H) -> tuple[float, float, float]:
    """(share of the middle's blocks holding detail, mean pixel step in the middle, brightness spread).

    The middle is the central half of the picture in each direction.
    """
    n = len(pixels)
    mean = sum(pixels) / n
    std = (sum((p - mean) ** 2 for p in pixels) / n) ** 0.5
    x0, x1, y0, y1 = width // 4, width * 3 // 4, height // 4, height * 3 // 4
    busy = total = 0
    for by in range(y0, y1 - BLOCK + 1, BLOCK):
        for bx in range(x0, x1 - BLOCK + 1, BLOCK):
            vals = [pixels[(by + y) * width + bx + x] for y in range(BLOCK) for x in range(BLOCK)]
            m = sum(vals) / len(vals)
            s = (sum((v - m) ** 2 for v in vals) / len(vals)) ** 0.5
            total += 1
            busy += s > BUSY_STD
    steps = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            p = pixels[y * width + x]
            steps += abs(p - pixels[y * width + x + 1]) + abs(p - pixels[(y + 1) * width + x])
    edge = steps / ((y1 - y0) * (x1 - x0)) / 2
    return busy / total, edge, std


def verdict(share: float, edge: float, std: float) -> str | None:
    """Why the picture is not fit for a gallery, or None."""
    if std < MIN_STD:
        return f"flat (brightness spread {std:.1f}, needs {MIN_STD:g})"
    if share < MIN_CENTER_SHARE:
        return f"empty in the middle (detail in {share:.0%} of it, needs {MIN_CENTER_SHARE:.0%})"
    if edge < MIN_CENTER_EDGE:
        return f"empty in the middle (no sharp detail: {edge:.2f}, needs {MIN_CENTER_EDGE:g})"
    return None


def previews(catalog: dict) -> list[tuple[str, str, str]]:
    """(item id, asset name, relative path) of every preview picture."""
    out = []
    for item in catalog.get("items", []):
        for a in item.get("assets", []):
            if a.get("role") == "preview" and str(a.get("mime", "")).startswith("image/"):
                out.append((item["id"], a["name"], a["url"]))
    return out


# An alert shot is judged on a coarse grid: the alert covers a part of the scene, the rest of the
# picture must still be that scene. Measured on the 23 real alert-over-scene shots: 0.46 to 0.90.
# The same alerts on a bare stage, against the same scenes (6 tried): -0.26 to 0.34. The limit
# sits between the two. The reference is always the starting-soon shot (the one the alert shots are
# drawn over), not "any scene": a bare stage scored 0.49 against Still Pond's in-game shot, so
# accepting the best of all scenes would let it pass.
SAME_W, SAME_H = 32, 18
MIN_SAME_SCENE = 0.4


def correlation(a: bytes, b: bytes) -> float:
    """Pearson correlation of two equally long gray pictures; 0 when either is flat."""
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va == 0 or vb == 0:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb) ** 0.5


def alert_shots_over_scenes(catalog: dict, store_dir: str) -> list[str]:
    """A pack with scene shots shows its alert drawn over its own scene (what it looks like on a
    stream), never on a bare stage, which tells a buyer little next to the theme's scenes. A pack
    that is only an alert has no scene to draw it over and keeps its stage shot."""
    out = []
    for item in catalog.get("items", []):
        shots = {
            os.path.splitext(a["name"])[0]: a["url"]
            for a in item.get("assets", [])
            if a.get("role") == "preview"
        }
        scenes = sorted(k for k in shots if k.startswith("landscape-") and k != "landscape-alert")
        if not scenes:
            continue
        if "landscape-alert" not in shots:
            out.append(f"{item['id']}: no alert shot over the pack's scene")
            continue
        ref = "landscape-starting_soon" if "landscape-starting_soon" in shots else scenes[0]
        try:
            alert = gray_pixels(os.path.join(store_dir, shots["landscape-alert"]), SAME_W, SAME_H)
            scene = gray_pixels(os.path.join(store_dir, shots[ref]), SAME_W, SAME_H)
        except PreviewError as err:
            out.append(f"{item['id']}/landscape-alert: {err}")
            continue
        same = correlation(alert, scene)
        if same < MIN_SAME_SCENE:
            out.append(
                f"{item['id']}/landscape-alert: not over the pack's scene (it matches the {ref[10:]} shot "
                f"{same:.2f}, needs {MIN_SAME_SCENE:g})"
            )
    return out


# The in-game shot is drawn over the pack's OWN art (its starting-soon backdrop), so every pack
# looks like itself. It once used one shared sunset behind every pack, which made all 23 in-game
# thumbnails look alike. The check fails a shot that matches that sunset, wide or vertical: most
# of its cells are within a few gray levels of the sunset's (the webcam frame and labels covered
# part of the old pictures, so it never reached 1; the 46 sunset shots scored 0.36 to 0.58, the
# 46 own-art shots 0.27 at most). The sunset's overall shape is not used: soft vertical
# gradients (a pastel sky over green hills) correlate with it without being it.
# A shot is not compared with the starting-soon picture: that one carries a big title card and
# dimming, and the match between the two proved too weak to judge (0.03 to 0.9 on real packs).
MAX_SUNSET_CELLS = 0.32
CELL_TOLERANCE = 14
# The shared sunset, as it was drawn (a vertical gradient with a warm glow behind the horizon),
# as gray values on a w x h grid.
_SUNSET_STOPS = [
    (0.0, (0x24, 0x1A, 0x55)), (0.26, (0x5F, 0x3A, 0x9A)), (0.50, (0xDF, 0x6F, 0x68)),
    (0.61, (0xF7, 0xC3, 0x7A)), (0.614, (0x1F, 0x7A, 0x80)), (0.78, (0x0F, 0x3F, 0x4F)),
    (1.0, (0x07, 0x1D, 0x2A)),
]


def sunset_gray(width: int, height: int) -> bytes:
    out = bytearray()
    for y in range(height):
        t = (y + 0.5) / height
        for (t0, c0), (t1, c1) in zip(_SUNSET_STOPS, _SUNSET_STOPS[1:]):
            if t0 <= t <= t1:
                f = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
                rgb = [c0[i] + (c1[i] - c0[i]) * f for i in range(3)]
                break
        for x in range(width):
            glow = max(0.0, 1.0 - (((x + 0.5) / width - 0.5) / 0.46) ** 2 - ((t - 0.44) / 0.38) ** 2)
            a = 0.62 * glow
            r = rgb[0] * (1 - a) + 255 * a
            g = rgb[1] * (1 - a) + 240 * a
            b = rgb[2] * (1 - a) + 190 * a
            out.append(int(0.299 * r + 0.587 * g + 0.114 * b))
    return bytes(out)


def in_game_shots_not_the_shared_sunset(catalog: dict, store_dir: str) -> list[str]:
    """No in-game shot is drawn over the shared sunset that once sat behind every pack."""
    out = []
    for item in catalog.get("items", []):
        shots = {
            os.path.splitext(a["name"])[0]: a["url"]
            for a in item.get("assets", [])
            if a.get("role") == "preview"
        }
        for shape, (gw, gh) in (("landscape", (48, 27)), ("vertical", (27, 48))):
            name = f"{shape}-in_game"
            if name not in shots:
                continue
            try:
                fine = gray_pixels(os.path.join(store_dir, shots[name]), gw, gh)
            except PreviewError as err:
                out.append(f"{item['id']}/{name}: {err}")
                continue
            ref = sunset_gray(gw, gh)
            cells = sum(abs(x - y) <= CELL_TOLERANCE for x, y in zip(fine, ref)) / len(fine)
            if cells > MAX_SUNSET_CELLS:
                out.append(
                    f"{item['id']}/{name}: drawn over the shared sunset, not the pack's own art "
                    f"({cells:.0%} of it matches the sunset; the limit is {MAX_SUNSET_CELLS:.0%})"
                )
    return out


# The preview tool once drew a grey "camera" (a flat slate plate with a lighter head and
# shoulders) behind every webcam frame. Owner, 6 Dec: it looks bad, the store shots show the
# theme's art and bars only. The picture is searched for that stand-in: a solid block made only of
# the three greys it used, filled almost completely, with the head colour in it. Real art can hold
# some of those greys here and there, but never as one solid block.
CAM_PLATE = (0x3A, 0x41, 0x4D)
CAM_HEAD = (0x9A, 0xA3, 0xB0)
CAM_BODY = (0x7D, 0x86, 0x94)
CAM_TOLERANCE = 9
CAM_MIN_AREA = 0.01  # of the whole picture
CAM_MIN_FILL = 0.88  # of the block's own box
CAM_MIN_HEAD = 12  # head-coloured pixels inside the block (on the 192x108 grid)


def rgb_pixels(path: str, width: int, height: int) -> bytes:
    """The picture as `width*height*3` RGB bytes, shrunk with area averaging."""
    cmd = [
        ffmpeg(), "-v", "error", "-i", path,
        "-vf", f"scale={width}:{height}:flags=area,format=rgb24",
        "-frames:v", "1", "-f", "rawvideo", "-",
    ]
    out = subprocess.run(cmd, capture_output=True, check=False)
    if out.returncode != 0 or len(out.stdout) != width * height * 3:
        raise PreviewError(f"{path}: can't be decoded ({out.stderr.decode(errors='replace').strip()[:120]})")
    return out.stdout


def has_camera_placeholder(rgb: bytes, width: int, height: int) -> bool:
    """True when the picture holds the grey stand-in for a camera (see above)."""
    def near(i: int, c: tuple[int, int, int]) -> bool:
        return (
            abs(rgb[i] - c[0]) <= CAM_TOLERANCE
            and abs(rgb[i + 1] - c[1]) <= CAM_TOLERANCE
            and abs(rgb[i + 2] - c[2]) <= CAM_TOLERANCE
        )

    n = width * height
    kind = bytearray(n)  # 1 plate, 2 head or body
    for p in range(n):
        i = p * 3
        if near(i, CAM_PLATE):
            kind[p] = 1
        elif near(i, CAM_HEAD):
            kind[p] = 3
        elif near(i, CAM_BODY):
            kind[p] = 2
    seen = bytearray(n)
    for start in range(n):
        if not kind[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        count = heads = 0
        x0 = x1 = start % width
        y0 = y1 = start // width
        while stack:
            p = stack.pop()
            count += 1
            heads += kind[p] == 3
            x, y = p % width, p // width
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
            for q in (p - 1 if x else -1, p + 1 if x < width - 1 else -1, p - width, p + width):
                if 0 <= q < n and kind[q] and not seen[q]:
                    seen[q] = 1
                    stack.append(q)
        box = (x1 - x0 + 1) * (y1 - y0 + 1)
        if count >= CAM_MIN_AREA * n and count / box >= CAM_MIN_FILL and heads >= CAM_MIN_HEAD:
            return True
    return False


def camera_placeholders(catalog: dict, store_dir: str) -> list[str]:
    """No preview picture shows the grey camera stand-in."""
    out = []
    for item_id, name, rel in previews(catalog):
        w, h = (108, 192) if name.startswith("vertical-") else (192, 108)
        try:
            found = has_camera_placeholder(rgb_pixels(os.path.join(store_dir, rel), w, h), w, h)
        except PreviewError as err:
            out.append(f"{item_id}/{name}: {err}")
            continue
        if found:
            out.append(f"{item_id}/{name}: shows the grey camera placeholder (shots show the art and bars only)")
    return out


def scene_shots_complete(catalog: dict) -> list[str]:
    """The Store window says "N scenes" and shows a thumbnail per scene: every scene of a theme pack
    must have a wide shot, and a vertical one when the pack ships vertical shots at all."""
    out = []
    for item in catalog.get("items", []):
        design = (item.get("preview") or {}).get("design") or {}
        if design.get("kind") != "theme":
            continue
        keys = [s.get("key") for s in (design.get("content") or {}).get("scenes", []) if s.get("key")]
        shots = {
            os.path.splitext(a["name"])[0] for a in item.get("assets", []) if a.get("role") == "preview"
        }
        if not shots:
            continue
        for shape in ("landscape", "vertical"):
            if shape == "vertical" and not any(k.startswith("vertical-") for k in shots):
                continue
            for key in keys:
                if f"{shape}-{key}" not in shots:
                    out.append(f"{item['id']}: the {key} scene has no {shape} shot")
    return out


def check(store_dir: str, list_all: bool = False) -> list[str]:
    with open(os.path.join(store_dir, "store-catalog.json"), "rb") as f:
        catalog = json.load(f)
    bad = (
        scene_shots_complete(catalog)
        + alert_shots_over_scenes(catalog, store_dir)
        + in_game_shots_not_the_shared_sunset(catalog, store_dir)
        + camera_placeholders(catalog, store_dir)
    )
    for item_id, name, rel in previews(catalog):
        path = os.path.join(store_dir, rel)
        try:
            share, edge, std = score(gray_pixels(path, W, H))
        except PreviewError as err:
            bad.append(f"{item_id}/{name}: {err}")
            continue
        why = verdict(share, edge, std)
        if list_all:
            print(f"{share:5.2f} {edge:5.2f} {std:6.1f} {item_id}/{name}{'  <- ' + why if why else ''}")
        if why:
            bad.append(f"{item_id}/{name}: {why}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    ap.add_argument("--list", action="store_true", help="print every picture's score")
    args = ap.parse_args()
    try:
        bad = check(args.repo, args.list)
    except PreviewError as err:
        print(f"check_previews: {err}", file=sys.stderr)
        return 2
    for line in bad:
        print(f"BAD PREVIEW  {line}")
    if bad:
        print(f"\n{len(bad)} preview problem(s): a picture is blank or empty, is missing for a scene, or is an "
              "alert on a bare stage. Fix the picture with `store-add.py add --preview`, or drop a bad one with "
              "`store-add.py curate --drop-asset ITEM:NAME`.", file=sys.stderr)
        return 1
    print("All preview pictures hold enough detail.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
