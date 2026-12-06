# Ferrocast Theme Store

The signed list of overlay themes, alerts and widgets that Ferrocast shows in its Theme Store.
Ferrocast reads `store-catalog.json` (and checks `store-catalog.json.sig`) from this repo, so
adding or removing a pack here reaches every user without a new app release.

- `store-catalog.json`: the list (signed after every change).
- `packages/`: the packs (`.ferrodesign`, `.ferroalert`).
- `assets/`: preview pictures.

Packs here are original work only: no game characters, logos or art from games.

## Checks

`tools/check_previews.py` fails when a preview picture is blank or empty in the middle (an in-game
scene is a dark gradient with a webcam frame, nothing to show a buyer), or when a pack with scene
shots has no `landscape-alert` shot drawn over its own scene (an alert on a bare stage tells a buyer
little). A pack that is only an alert keeps its stage shot. The blank-picture limits sit at half of
the weakest real picture, and a test keeps it that way. It also fails an in-game shot drawn over the old shared sunset: each pack's in-game shot must sit on that pack's own art. It fails a shot that shows the grey camera stand-in too: shots show the art and the bars (follower bar, goal, link bar, chat) with no camera frame. It runs in CI
(`.github/workflows/previews.yml`) and by hand: `python3 tools/check_previews.py` (needs
`ffmpeg`). Drop a bad picture with `store-add.py curate --drop-asset ITEM:NAME` (in the Ferrocast
repository's `tools/`), which also features packs: `--feature ID` lists a pack first.
