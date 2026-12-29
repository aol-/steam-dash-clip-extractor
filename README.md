# Steam DASH Clip Extractor (`steam-dash-clip-extractor`)

Extracts clean `.mp4` videos from Steam's native Game Recording `clip_*` folders (`session.mpd` / fMP4 DASH chunks) and captures 10-second highlights directly from Steam's live background recording buffer using your mouse's front thumb button (`BTN_EXTRA` / Mouse5).

## Why?

- Steam Game Recording stores clips as fragmented DASH chunks (`init-stream*.m4s` + `chunk-stream*.m4s`) with a non-zero `start="PT..."` attribute inside `session.mpd`.
- When Steam Overlay is disabled (`OverlayAppEnable = "0"`), Steam's built-in `InstantClipKey` hotkey does not fire — even while Steam's background recording buffer (`bg_<appid>_*`) is actively writing lossless 3-second segments.

`steam-extract-clips`:
- Auto-discovers `BackgroundRecordPath` from Steam's `localconfig.vdf` (or `--clips-dir` / `STEAM_CLIPS_DIR`).
- Muxes `init-stream*.m4s` + `chunk-stream*.m4s` directly into clean faststart `.mp4` files (zero FFmpeg DASH warnings) with optional NVENC downscaling (`--height 1440`, `--height 0` for native).
- Runs as a background `--watch` service that suspends while games are running (zero CPU/NVENC contention mid-match), or processes clips immediately on capture (`--watch --live --interval 1` with `Nice=19` / `IOSchedulingClass=idle` and `.atomic` handoff to skip the 3s settle wait for instant lossless 1440p remuxing on modern CPUs), or triggers on demand (`trigger-clip-extraction --force`).
- Maintains `.extracted_history.json` so clips you delete from the export folder are never re-extracted automatically.
- Optional `--mute-ui-chimes` stubbing for Steam toast `.wav` sounds.

`steam-clip-button` (companion daemon):
- Passively listens (read-only `evdev`, no grab, zero input latency) for `BTN_EXTRA` (Mouse5 / small front thumb button) with automatic hotplug rescanning and partial-open recovery.
- **`--mode auto` / `--mode buffer`:** Slices the last `--duration` seconds (default `10`s → 4 × 3s segments, waiting up to `--settle-sec` for the active segment at press time to finish) directly from Steam's live `bg_<appid>_*` buffer into an atomic `clip_<appid>_<UTC>` folder — **works even with Steam Overlay disabled**, zero `ydotool` dependency, zero mid-game CPU/GPU encode.
- **Fullscreen-visible notifications (on by default):** Sends transient `critical` desktop notifications (`--notify-urgency`, `--notify-timeout 2.5`, `--no-notify`, `--notify-sound`) that bypass GNOME/Wayland fullscreen suppression without stealing focus, auto-dismissing cleanly via D-Bus `CloseNotification`.
- **Self-healing recovery, dynamic storage re-discovery & conflict detection:** Re-discovers Steam's `BackgroundRecordPath` dynamically at runtime across late-mounting drives (so neither `steam-clip-button` nor `steam-extract-clips` stays stuck on a fallback directory if storage mounts after login), sweeps orphaned `.tmp_*` staging folders and `.tmp_*.mp4` interrupted exports on startup/lock, checks live buffer freshness via latest chunk mtime (`--max-buffer-age`), retries once if Steam rotates a ring-buffer chunk mid-copy, matches truncated 15-char `/proc/*/comm` or full `cmdline` basenames, tolerates temporary unmounted storage in `--watch` mode without crashing, detects unmounted `BackgroundRecordPath` or Steam sessions launched before storage mounted, and detects when another running Steam game holds Steam's single background-recording slot (resolving the blocking game's title across all Steam libraries in notifications and logs).
- **`--mode hotkey`:** Falls back to emitting `KEY_SCROLLLOCK` (or `--key`) via `ydotoold` when no live buffer is active.
- Diagnostics: `--list-mice` lists physical mouse `evdev` devices and `BTN_EXTRA` support; `--diagnose` inspects active buffers, single-slot Steam recording conflicts, and recent `streaming_log.txt` errors; `--test-capture` tests a live buffer slice immediately.

## Install

```bash
install -Dm755 steam-extract-clips trigger-clip-extraction steam-clip-button ~/.local/bin/
install -Dm644 systemd/steam-extract-clips.service systemd/steam-clip-button.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now steam-extract-clips.service steam-clip-button.service
```

Example Quake Live (`282440`) direct-buffer override:

```bash
steam-clip-button --mode buffer --appid 282440 --process quakelive_steam --button BTN_EXTRA --duration 10
```

## License

GPL-3.0-or-later — [labs.yuup.com](https://yuup.com/labs)
