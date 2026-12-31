# OrcaSlicer Plugin — KeyGen EU Studio

Single-file OrcaSlicer / OrcaMCP 2.5+ Hub Pages plugin for **[KeyGen EU Studio](https://github.com/noweheere/keygen-eu-studio)** & **[Key Copier EU](https://github.com/noweheere/KeyCopier-EU)** (Flipper Zero).

## Features

- Embeds **KeyGen EU Studio** (77 fixed profiles and 13 adjustable templates) directly as a tab inside OrcaSlicer.
- **Direct Flipper Zero USB Import inside OrcaSlicer:** The Python serial bridge automatically detects your connected Flipper Zero (`VID_0483&PID_5740`) and lists/reads `.keycopy` files from `/ext/apps_data/key_copier_eu` and `/ext/apps_data/key_copier`.
- **One-Click Build Plate Handoff:** Clicking **Send STL to Plate** saves the generated `.stl` and loads it straight onto the active OrcaSlicer Prepare build plate.
- **Cloudflare Pages Auto-Update + Offline Fallback:** Pulls updates automatically via `version.json` from `https://keygen-eu.pages.dev/` (configurable in plugin settings) and includes a bundled offline copy in `assets/KeyGen-EU.html`.

Studio v1.3.0 reads .keycopy v1 and v2 from Key Copier EU v1.1. Templates require your own measurements. Camera and photo analysis runs locally. Save models and measurement files in a private folder. The plugin checks updates against the published SHA-256 digest and falls back to the bundled studio offline. Only configure a Pages project you control and trust.

Use **Local references** to remember familiar key heads. A match suggests a brand. Check the actual model and dimensions yourself. Export your library to retain changes across plugin sessions. On Windows, you can place the exported file at `%LOCALAPPDATA%\KeyGenEUStudio\heads.json` to load it at startup. The plugin reads it only for the local Studio tab when the running build matches the bundled HTML. If Studio has updated independently, import the file manually or install the matching plugin release. Keep this file private.

The Windows USB bridge uses built-in APIs. Other platforms require pyserial for direct serial access. File import also works without USB.

## Installation

Copy `keygen_eu_studio.py` (and optionally `assets/KeyGen-EU.html`) into your OrcaSlicer plugins directory:
- **Windows:** `%APPDATA%\OrcaSlicer\orca_plugins\keygen_eu_studio\`
- **Linux:** `~/.config/OrcaSlicer/orca_plugins/keygen_eu_studio/`
- **macOS:** `~/Library/Application Support/OrcaSlicer/orca_plugins/keygen_eu_studio/`

Restart OrcaSlicer and open the **KeyGen EU Studio** tab.
