# Rejected Sources and Assets

Every external source considered for Ferrocast Reels resource packs had its licence file and distribution format inspected directly. Any source with a disallowed, ambiguous, unpinned, or missing embedded licence was rejected and is recorded below.

## Disallowed or Incompatible Licences

- **Ubuntu Font Family** (`Ubuntu`, `Ubuntu Condensed`, `Ubuntu Mono`, `Ubuntu Sans`, `Ubuntu Sans Mono` — `google/fonts/ufl/*` at commit `d50d12f162efc7bde4ce60f64b03949c56c9f317`)
  - **Reason:** Uses Ubuntu Font License 1.0 (`UFL-1.0`), which is not in the allowed licence set (`CC0-1.0`, `OFL-1.1`, `MIT`, `Apache-2.0`, `BSD`).
- **OpenMoji**
  - **Reason:** Uses `CC-BY-SA-4.0` (ShareAlike), which is disallowed under REELS.md D8 and the pack licence rules.
- **Pixabay, Mixkit, Sonniss, Uppbeat, Freesound non-CC0, popular songs**
  - **Reason:** Excluded per REELS.md D8 and project rules (custom platform licences, non-redistributable bundles, or non-CC0/copyrighted recordings).

## Unclear Embedded Licence or Non-Pinned URLs

- **OpenGameArt `rpg_sound_pack.zip`** (`https://opengameart.org/sites/default/files/rpg_sound_pack.zip`)
  - **Reason:** Inspected archive contents (249 entries); contains no `LICENSE` or `License.txt` file inside the zip verifying terms/authorship alongside the audio files, plus `__MACOSX` resource fork clutter.
- **OpenGameArt `Digital_SFX_Set.zip`** (`https://opengameart.org/sites/default/files/Digital_SFX_Set.zip`)
  - **Reason:** Inspected archive contents (63 MP3s); contains no embedded `LICENSE` / `License.txt` file inside the zip itself. Excluded in favour of official Kenney zips that bundle `License.txt` (CC0 1.0).
- **`kenney.nl/download/...?expires=...` direct site links**
  - **Reason:** Inspected `kenney.nl/download-link/*` responses: the website generates short-lived expiring signed URLs (`?expires=...`, ~5 min TTL), violating the immutable pinned-URL requirement. Replaced with commit-pinned archive mirror `mge372585-png/kenney-audio-packs@72299517d40a4b0f04e2bb9cfc425ad4f9203813` after confirming byte-for-byte SHA-256 identity against the official `kenney.nl` downloads and verifying `License.txt` (CC0 1.0) inside each zip.

## Technical Exclusions (Weight / Format Safety)

- **Google Fonts variable-only `[wght].ttf` files** (e.g., `ofl/montserrat/Montserrat[wght].ttf`, `ofl/rubik/Rubik[wght].ttf`, `ofl/baloo2/Baloo2[wght].ttf`, `ofl/oswald/Oswald[wght].ttf`, `ofl/inter/Inter[wght].ttf`)
  - **Reason:** Excluded in favour of verified static-weight `.ttf` files (`Montserrat-Black.ttf`, `Rubik-Black.ttf`, `Baloo2-ExtraBold.ttf`, and 60 static `fonts-latin` + 25 static `fonts-india` faces) from pinned `google/fonts` and official upstream commits (`JulietaUla/Montserrat`, `googlefonts/rubik`, `EkType/Baloo2-Variable`), ensuring `libass` export renders exact Black/ExtraBold/Bold weights instead of falling back to Regular.
- **OGG Vorbis (`.ogg`) playback format for sound packs**
  - **Reason:** WebKit/Safari support for OGG Vorbis varies by OS/WebKit version. All Kenney CC0 `.ogg` assets are decoded and normalized into canonical 44.1 kHz 16-bit PCM `.wav` (<= -1.5 dBFS) instead.
