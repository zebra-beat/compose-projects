# arr-import-fixer (+ WebUI + Dolby Vision)

Self-contained Docker Compose stack for Sonarr v4 / Radarr v5 **"Import Using Script"** plus a built-in WebUI for browsing, inspecting, auditioning, and fixing media files on disk.

Built on `cryptochrome/dovi_convert:latest`, which ships pre-installed with `python3`, `mkvtoolnix`, `ffmpeg`, `ffprobe`, `mediainfo`, `dovi_tool`, and `dovi_convert`.

## What It Does
1. **Stage 1 — Remux to MKV on NVMe SSD:** Losslessly remuxes non-MKV containers (`.mp4`, `.m4v`, `.m2ts`, `.mts`, `.ts`, `.avi`, `.mov`, `.mpg`, `.mpeg`, `.vob`, `.webm`, `.wmv`, `.asf`, `.flv`, `.ogm`, `.ogv`, `.divx`) into `.mkv` on scratch storage, preserving Blu-ray `BDMV/CLIPINF/*.clpi` language tags when present.
2. **Stage 2 — Dolby Vision + Track Fixing on SSD:**
   - Detects HDR/DoVi profiles (`DV P7 MEL`, `Simple FEL`, `Complex FEL`, `Profile 8.1`, `Profile 5`, `HDR10+`, `HDR10`, `HLG`, `SDR`) using scratch-isolated RPU probing.
   - When `AUTO_DOVI_CONVERT=1`, automatically converts safe Profile 7 (`MEL` / `Simple FEL`) to Profile 8.1 (skipping `Complex FEL` to avoid losing brightness expansion).
   - Moves the highest-quality native-language audio track to Track #1 (`default=True`), keeps all other audio tracks (`default=False`), and applies the subtitle policy (off for native-English; preserves English subs for non-English originals).
3. **Stage 3 — Atomic Copy to Media Array:** Copies the verified `.mkv` into the media directory (`nobody:users`, `664`), renames any matching `.trickplay` folder on manual fixes, and cleans up scratch files.
4. **Built-in WebUI (`http://<host>:9876/`):** Browse/search library folders, scan for container/audio/subtitle/DoVi issues, audition any audio track with 10s browser playback, manually reorder/retag/drop tracks, run **Deep RPU Inspect**, create or restore `.dovi` Enhancement Layer backups, monitor live job progress, and view logs.

## Files in This Folder
- `import-fixer-compose.yaml` — Compose stack mounting `./:/fixer:ro` directly from this folder.
- `arr-import-server.py` — HTTP microservice + DoVi/MKV engine + WebUI backend.
- `webui.html` — Single-file, dependency-free WebUI.
- `arr-import-fix-tracks.sh` — Lightweight `bash`/`curl`/`jq` hook script for Sonarr v4 / Radarr v5.

## Quick Deploy Anywhere
```bash
git clone https://github.com/zebra-beat/compose-projects.git
cd compose-projects/import-fixer
# Optional: create a .env file to override default MiniPC paths/bind IP
docker compose -f import-fixer-compose.yaml up -d
```

### Optional `.env` Overrides
| Variable | Default | Description |
|---|---|---|
| `FIXER_BIND_IP` | `192.168.70.156` | Host IP to bind port `9876` on (`0.0.0.0` for all interfaces) |
| `FIXER_PORT` | `9876` | Host port mapped to container port `9876` |
| `DOWNLOADS_PATH` | `/mnt/disk1/downloads` | Legacy/array downloads mount (`/downloads`) |
| `DOWNLOADS_COMPLETE_PATH` | `/mnt/ssd/downloads-complete` | Completed downloads SSD mount (`/downloads-complete`) |
| `MEDIA_FILES_PATH` | `/mnt/disk1/media-files` | Media library root (`/media-files`) |
| `SCRATCH_PATH` | `/mnt/ssd/.arr_import_scratch` | Fast NVMe/SSD scratch directory (`/scratch`) |
| `AUTO_DOVI_CONVERT` | `1` | Set to `0` to disable automatic DoVi P7→P8.1 conversion on `/import` |
| `TZ` | `Australia/Sydney` | Container timezone |

## Connect Sonarr v4 / Radarr v5
1. Copy `arr-import-fix-tracks.sh` to a path readable by Sonarr/Radarr and run `chmod +x arr-import-fix-tracks.sh`.
2. In **Settings → Media Management** (enable **Show Advanced**), enable **Import Using Script** and point to `arr-import-fix-tracks.sh`.
3. If your server is not at `http://192.168.70.156:9876`, set `ARR_FIXER_URL=http://<host>:<port>/import` in the Sonarr/Radarr environment (or edit the default inside `arr-import-fix-tracks.sh`).
