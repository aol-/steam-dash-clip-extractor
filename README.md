# Steam DASH Clip Extractor (`steam-dash-clip-extractor`)

Extracts clean `.mp4` videos from Steam's native Game Recording `clip_*` folders (`session.mpd` / fMP4 DASH chunks) and captures 10-second highlights directly from Steam's live background recording buffer using your mouse's front thumb button (`BTN_EXTRA` / Mouse5).

## Why?

- Steam Game Recording stores clips as fragmented DASH chunks (`init-stream*.m4s` + `chunk-stream*.m4s`) with a non-zero `start="PT..."` attribute inside `session.mpd`.
- When Steam Overlay is disabled (`OverlayAppEnable = "0"`), Steam's built-in `InstantClipKey` hotkey does not fire — even while Steam's background recording buffer (`bg_<appid>_*`) is actively writing lossless 3-second segments.

## Components

`steam-extract-clips`:
- Auto-discovers `BackgroundRecordPath` from Steam's `localconfig.vdf` (or `--clips-dir` / `STEAM_CLIPS_DIR`).
- **XML-aware DASH MPD parsing & ISOBMFF `.m4s` integrity recovery (`v1.11.0`):** Parses `session.mpd` (`SegmentTemplate`, `SegmentTimeline`, ISO-8601 `PT*` durations), sorts segments numerically across digit boundaries, validates every `init-stream*.m4s` (`moov`) and `chunk-stream*.m4s` (`moof` + `mdat`) box structure, drops zero-byte/truncated/corrupt chunks while keeping audio/video aligned, and degrades cleanly to video-only if an audio init is damaged.
- Muxes valid `init-stream*.m4s` + `chunk-stream*.m4s` directly into clean faststart `.mp4` files (zero FFmpeg DASH warnings) with atomic `os.replace` finalization and optional NVENC downscaling (`--height 1440`, `--height 0` for native).
- Runs as a background `--watch` service that suspends while games are running (zero CPU/NVENC contention mid-match), or processes clips immediately on capture (`--watch --live --interval 1` with `Nice=19` / `IOSchedulingClass=idle` and `.atomic` handoff to skip the 3s settle wait), or triggers on demand (`trigger-clip-extraction --force`).
- Maintains `.extracted_history.json` atomically (`fsync` + `os.replace`) so clips you delete from the export folder stay deleted.
- Built-in diagnostics (`v1.12.0`):
  - `--list-sessions [--record-root <dir>] [--appid <id>] [--json]`: strictly read-only enumeration of discoverable Steam `BackgroundRecordPath` recording sessions (`video/bg_*` background buffers and `clips/clip_*` saved clips) reporting AppID, video/audio segment counts, total duration, and MPD/segment health (`healthy` / `degraded` / `corrupt`) without extracting.
  - `--verify-clips [<dir>] [--max-drift 0.5] [--allow-video-only] [--json]`: audits extracted `.mp4` clips (defaulting to `--output-dir`, or a single `.mp4` file) for valid ISOBMFF `moov`/`mdat` boxes (O(1)-RAM stream walk), non-zero video/audio stream presence (`ffprobe` with pure-Python `moov`/`trak`/`mdhd`/`hdlr` fallback), and A/V duration drift warnings.
  - `--status [--json]` reports pending/extracted/deleted/degraded clip counts, history state, locks, and orphaned temp files; `--doctor [--json]` runs full pre-flight checks on `ffmpeg`/`ffprobe`/NVENC, storage paths, history JSON, and `.m4s` segment integrity.
- Optional `--mute-ui-chimes` stubbing for Steam toast `.wav` sounds and `--no-notify` / `STEAM_CLIPS_NO_NOTIFY=1` for headless operation.

`steam-clip-button` (companion daemon):
- Passively listens (read-only `evdev`, no grab, zero input latency) for `BTN_EXTRA` (Mouse5 / small front thumb button) with stateful `ButtonDebouncer` handling, automatic hotplug rescanning, and partial-open recovery.
- **`--mode auto` / `--mode buffer`:** Slices the last `--duration` seconds (default `10`s → 4 × 3s segments, waiting up to `--settle-sec` for the active segment at press time to finish) directly from Steam's live `bg_<appid>_*` buffer into an atomic `clip_<appid>_<UTC>` folder — validates `.m4s` init/media chunks before and after copying, skips incomplete/truncated segments, and rewrites static `session.mpd` (`type="static"`, `start="PT0.0S"`, `startNumber="1"`, exact `mediaPresentationDuration`) — **works even with Steam Overlay disabled**, zero `ydotool` dependency, zero mid-game CPU/GPU encode.
- **Fullscreen-visible notifications (on by default):** Sends transient `critical` desktop notifications (`--notify-urgency`, `--notify-timeout 2.5`, `--no-notify`, `--notify-sound`) that bypass GNOME/Wayland fullscreen suppression without stealing focus, auto-dismissing cleanly via D-Bus `CloseNotification`.
- **Self-healing recovery, dynamic storage re-discovery & conflict detection:** Re-discovers Steam's `BackgroundRecordPath` dynamically at runtime across late-mounting drives, sweeps orphaned `.tmp_*` staging folders and `.tmp_*.mp4` interrupted exports on startup/lock, checks live buffer freshness via numerically latest chunk mtime (`--max-buffer-age`), retries once if Steam rotates or truncates a ring-buffer chunk mid-copy, matches truncated 15-char `/proc/*/comm` or full `cmdline` basenames, tolerates temporary unmounted storage in `--watch` mode without crashing, and detects single-slot Steam recording conflicts.
- **`--mode hotkey`:** Falls back to emitting `KEY_SCROLLLOCK` (or `--key`) via `ydotoold` when no live buffer is active.
- Diagnostics: `--list-mice`, `--diagnose [--json]`, `--status [--json]`, `--doctor [--json]`, and `--test-capture`.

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

## Diagnostics & Testing

```bash
# Machine-readable status, pre-flight doctor, session listing & clip integrity verification
steam-extract-clips --status --json
steam-extract-clips --doctor --json
steam-extract-clips --list-sessions --json
steam-extract-clips --verify-clips --json
steam-extract-clips --verify-clips ~/Videos/SteamClips --max-drift 0.25 --json
steam-clip-button --status --json
steam-clip-button --doctor --json

# Run isolated automated test suite (uses /tmp fixtures only, zero live side effects)
python3 -m unittest discover -s tests -v
```

## License

GPL-3.0-or-later — [labs.yuup.com](https://labs.yuup.com)
