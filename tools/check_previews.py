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
# What a shot must show is in the middle of the picture. An in-game scene is a dark gradient
# with a webcam frame and a label at the edges: its middle holds detail in 0-12% of its blocks
# (the 46 of them in the first 26 packs), while every real scene (starting soon, brb, ending,
# chatting, an alert) holds detail in at least 14%. 13% sits between the two.
MIN_CENTER_SHARE = 0.13
# And its brightness must vary: a flat picture has a standard deviation near 0.
MIN_STD = 10.0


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


def score(pixels: bytes, width: int = W, height: int = H) -> tuple[float, float]:
    """(share of the middle's blocks holding detail, standard deviation of the whole picture).

    The middle is the central half of the picture in each direction.
    """
    n = len(pixels)
    mean = sum(pixels) / n
    std = (sum((p - mean) ** 2 for p in pixels) / n) ** 0.5
    busy = total = 0
    for by in range(height // 4, height * 3 // 4 - BLOCK + 1, BLOCK):
        for bx in range(width // 4, width * 3 // 4 - BLOCK + 1, BLOCK):
            vals = [pixels[(by + y) * width + bx + x] for y in range(BLOCK) for x in range(BLOCK)]
            m = sum(vals) / len(vals)
            s = (sum((v - m) ** 2 for v in vals) / len(vals)) ** 0.5
            total += 1
            busy += s > BUSY_STD
    return busy / total, std


def verdict(share: float, std: float) -> str | None:
    """Why the picture is not fit for a gallery, or None."""
    if std < MIN_STD:
        return f"flat (brightness spread {std:.1f}, needs {MIN_STD:g})"
    if share < MIN_CENTER_SHARE:
        return f"empty in the middle (detail in {share:.0%} of it, needs {MIN_CENTER_SHARE:.0%})"
    return None


def previews(catalog: dict) -> list[tuple[str, str, str]]:
    """(item id, asset name, relative path) of every preview picture."""
    out = []
    for item in catalog.get("items", []):
        for a in item.get("assets", []):
            if a.get("role") == "preview" and str(a.get("mime", "")).startswith("image/"):
                out.append((item["id"], a["name"], a["url"]))
    return out


def check(store_dir: str, list_all: bool = False) -> list[str]:
    with open(os.path.join(store_dir, "store-catalog.json"), "rb") as f:
        catalog = json.load(f)
    bad = []
    for item_id, name, rel in previews(catalog):
        path = os.path.join(store_dir, rel)
        try:
            share, std = score(gray_pixels(path, W, H))
        except PreviewError as err:
            bad.append(f"{item_id}/{name}: {err}")
            continue
        why = verdict(share, std)
        if list_all:
            print(f"{share:5.2f} {std:6.1f} {item_id}/{name}{'  <- ' + why if why else ''}")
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
        print(f"\n{len(bad)} preview picture(s) are blank or empty in the middle. Drop them with "
              "`store-add.py curate --drop-asset ITEM:NAME`.", file=sys.stderr)
        return 1
    print("All preview pictures hold enough detail.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
