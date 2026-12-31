# OrcaSlicer Plugin — KeyGen EU Studio

Single-file OrcaSlicer / OrcaMCP 2.5+ Hub Pages plugin for **[KeyGen EU Studio](https://github.com/noweheere/keygen-eu-studio)** & **[Key Copier EU](https://github.com/noweheere/KeyCopier-EU)** (Flipper Zero).

## Features

- Embeds **KeyGen EU Studio** (38 US & DACH/EU key profiles) directly as a tab inside OrcaSlicer.
- **Direct Flipper Zero USB Import inside OrcaSlicer:** Zero-dependency Python serial bridge automatically detects your connected Flipper Zero (`VID_0483&PID_5740`) and lists/reads `.keycopy` files from `/ext/apps_data/key_copier_eu` and `/ext/apps_data/key_copier`.
- **One-Click Build Plate Handoff:** Clicking **Send STL to Plate** saves the generated `.stl` and loads it straight onto the active OrcaSlicer Prepare build plate.
- **Cloudflare Pages Auto-Update + Offline Fallback:** Pulls updates automatically via `version.json` from `https://keygen-eu.pages.dev/` (configurable in plugin settings) and includes a bundled offline copy in `assets/KeyGen-EU.html`.

## Installation

Copy `keygen_eu_studio.py` (and optionally `assets/KeyGen-EU.html`) into your OrcaSlicer plugins directory:
- **Windows:** `%APPDATA%\OrcaSlicer\orca_plugins\keygen_eu_studio\`
- **Linux:** `~/.config/OrcaSlicer/orca_plugins/keygen_eu_studio/`
- **macOS:** `~/Library/Application Support/OrcaSlicer/orca_plugins/keygen_eu_studio/`

Restart OrcaSlicer and open the **KeyGen EU Studio** tab.
