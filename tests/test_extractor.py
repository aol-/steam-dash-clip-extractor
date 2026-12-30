#!/usr/bin/env python3
"""
Comprehensive isolated unit & integration tests for steam-dash-clip-extractor.
Runs strictly inside temporary directories with mocked evdev/proc/notifications
and real FFmpeg synthetic DASH clips — zero side effects on live services or user data.
"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
EXTRACTOR_PATH = REPO_ROOT / "steam-extract-clips"
BUTTON_PATH = REPO_ROOT / "steam-clip-button"


def _load_script_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_box(fourcc: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), fourcc) + payload


def _make_valid_init_m4s() -> bytes:
    return _make_box(b"ftyp", b"isom\x00\x00\x02\x00isom") + _make_box(b"moov", b"\x00" * 16)


def _make_valid_chunk_m4s(tag: bytes = b"DATA") -> bytes:
    return _make_box(b"styp", b"msdh") + _make_box(b"moof", b"\x00" * 12) + _make_box(b"mdat", tag * 8)


def _sample_dynamic_mpd(
    timescale: int = 1000,
    duration: int = 3000,
    start: str = "PT42.5S",
    start_number: int = 17,
    media_dur: str | None = "PT120.0S",
    reverse_attrs: bool = False,
) -> str:
    mpd_dur_attr = f' mediaPresentationDuration="{media_dur}"' if media_dur else ""
    if reverse_attrs:
        tpl_attrs = f'duration="{duration}" startNumber="{start_number}" timescale="{timescale}"'
    else:
        tpl_attrs = f'timescale="{timescale}" duration="{duration}" startNumber="{start_number}"'
    return f'''<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"{mpd_dur_attr} minimumUpdatePeriod="PT3S" availabilityStartTime="2026-01-01T00:00:00Z" publishTime="2026-01-01T00:01:00Z">
  <Period id="0" start="{start}">
    <AdaptationSet id="0" contentType="video" mimeType="video/mp4">
      <Representation id="0" codecs="avc1.64002a" width="2560" height="1440" bandwidth="12000000"/>
      <SegmentTemplate {tpl_attrs} initialization="init-stream$RepresentationID$.m4s" media="chunk-stream$RepresentationID$-$Number%05d$.m4s"/>
    </AdaptationSet>
    <AdaptationSet id="1" contentType="audio" mimeType="audio/mp4">
      <Representation id="1" codecs="mp4a.40.2" bandwidth="192000"/>
      <SegmentTemplate timescale="48000" duration="144000" startNumber="{start_number}" initialization="init-stream$RepresentationID$.m4s" media="chunk-stream$RepresentationID$-$Number%05d$.m4s"/>
    </AdaptationSet>
  </Period>
</MPD>
'''


def _generate_real_dash_clip(clip_seg_dir: Path, duration_sec: int = 6, seg_sec: int = 2) -> None:
    """Use real ffmpeg to produce a genuine fragmented DASH session.mpd + init/chunk .m4s files."""
    clip_seg_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc=duration={duration_sec}:size=320x180:rate=30",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}:sample_rate=48000",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", str(30 * seg_sec), "-keyint_min", str(30 * seg_sec),
        "-sc_threshold", "0", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-f", "dash",
        "-seg_duration", str(seg_sec),
        "-init_seg_name", "init-stream$RepresentationID$.m4s",
        "-media_seg_name", "chunk-stream$RepresentationID$-$Number%05d$.m4s",
        str(clip_seg_dir / "session.mpd"),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


class TestDashMpdParsing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ext = _load_script_module("steam_extract_clips_mod", EXTRACTOR_PATH)
        cls.btn = _load_script_module("steam_clip_button_mod", BUTTON_PATH)

    def test_parse_iso8601_durations(self):
        self.assertAlmostEqual(self.ext.parse_iso8601_duration("PT0.0S"), 0.0)
        self.assertAlmostEqual(self.ext.parse_iso8601_duration("PT12.5S"), 12.5)
        self.assertAlmostEqual(self.ext.parse_iso8601_duration("PT2M"), 120.0)
        self.assertAlmostEqual(self.ext.parse_iso8601_duration("PT1H2M3.25S"), 3723.25)
        self.assertIsNone(self.ext.parse_iso8601_duration("PT"))
        self.assertIsNone(self.ext.parse_iso8601_duration("invalid"))
        self.assertIsNone(self.ext.parse_iso8601_duration(None))

    def test_parse_mpd_xml_and_timeline_expansion(self):
        mpd = '''<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT12.0S">
  <Period start="PT2M">
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="0" width="2560" height="1440" bandwidth="15000000"/>
      <SegmentTemplate timescale="90000" startNumber="1" initialization="init-stream0.m4s" media="chunk-stream0-$Number%05d$.m4s">
        <SegmentTimeline>
          <S t="0" d="270000" r="2"/>
          <S d="270000"/>
        </SegmentTimeline>
      </SegmentTemplate>
    </AdaptationSet>
  </Period>
</MPD>'''
        parsed = self.ext.parse_mpd(mpd)
        self.assertTrue(parsed["valid_xml"])
        self.assertEqual(parsed["mpd_type"], "static")
        self.assertAlmostEqual(parsed["media_presentation_duration_sec"], 12.0)
        self.assertAlmostEqual(parsed["period_start_sec"], 120.0)
        self.assertEqual(parsed["video_height"], 1440)
        self.assertAlmostEqual(parsed["segment_duration_sec"], 3.0)
        self.assertEqual(len(parsed["streams"][0]["timeline"]), 4)
        self.assertEqual(parsed["streams"][0]["timeline"][-1]["t"], 810000)

        # Button parser handles SegmentTimeline too
        self.assertAlmostEqual(self.btn.parse_segment_duration_sec(mpd), 3.0)

    def test_parse_mpd_attribute_order_and_malformed_fallback(self):
        mpd_rev = _sample_dynamic_mpd(timescale=1000, duration=2500, reverse_attrs=True)
        self.assertAlmostEqual(self.btn.parse_segment_duration_sec(mpd_rev), 2.5)
        parsed = self.ext.parse_mpd(mpd_rev)
        self.assertTrue(parsed["valid_xml"])
        self.assertAlmostEqual(parsed["segment_duration_sec"], 2.5)

        malformed = '<MPD type="dynamic"><Period start="PT9.5S"><SegmentTemplate duration="4000" timescale="1000" /><Representation height="1080">'
        parsed_bad = self.ext.parse_mpd(malformed)
        self.assertFalse(parsed_bad["valid_xml"])
        self.assertIsNotNone(parsed_bad["error"])
        self.assertAlmostEqual(parsed_bad["segment_duration_sec"], 4.0)
        self.assertEqual(parsed_bad["video_height"], 1080)
        self.assertAlmostEqual(self.btn.parse_segment_duration_sec(malformed), 4.0)

    def test_rewrite_static_mpd_normalizes_all_attributes(self):
        raw = _sample_dynamic_mpd(start="PT3M", start_number=42, media_dur="PT999.0S")
        rewritten = self.btn.rewrite_static_mpd(raw, 12)
        self.assertIn('type="static"', rewritten)
        self.assertIn('start="PT0.0S"', rewritten)
        self.assertIn('mediaPresentationDuration="PT12.0S"', rewritten)
        self.assertNotIn('PT999.0S', rewritten)
        self.assertIn('startNumber="1"', rewritten)
        self.assertNotIn('startNumber="42"', rewritten)
        self.assertNotIn("minimumUpdatePeriod", rewritten)
        self.assertNotIn("availabilityStartTime", rewritten)
        self.assertNotIn("publishTime", rewritten)

        # Also patch_mpd_start_offset handles PT2M (no trailing S)
        self.assertIn('start="PT0.0S"', self.ext.patch_mpd_start_offset('<Period start="PT2M">'))


class TestIsobmffAndTimelineReconstruction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ext = _load_script_module("steam_extract_clips_mod2", EXTRACTOR_PATH)

    def test_isobmff_box_validation_variants(self):
        with tempfile.TemporaryDirectory(prefix="sde_m4s_") as td:
            d = Path(td)

            # Valid init & media chunk
            p_init = d / "init.m4s"
            p_init.write_bytes(_make_valid_init_m4s())
            self.assertEqual(self.ext.validate_m4s_segment(p_init, is_init=True), (True, "ok"))

            p_chunk = d / "chunk.m4s"
            p_chunk.write_bytes(_make_valid_chunk_m4s())
            self.assertEqual(self.ext.validate_m4s_segment(p_chunk, is_init=False), (True, "ok"))

            # Empty file
            p_empty = d / "empty.m4s"
            p_empty.write_bytes(b"")
            ok, err = self.ext.validate_m4s_segment(p_empty, is_init=False)
            self.assertFalse(ok)
            self.assertEqual(err, "empty_file")

            # Truncated box payload (claims 100 bytes mdat, only 10 bytes present)
            p_trunc = d / "trunc.m4s"
            p_trunc.write_bytes(_make_box(b"moof", b"\x00" * 8) + struct.pack(">I4s", 100, b"mdat") + b"\x00" * 10)
            ok, err = self.ext.validate_m4s_segment(p_trunc, is_init=False)
            self.assertFalse(ok)
            self.assertEqual(err, "truncated_box:mdat")

            # Missing mdat (moof only)
            p_nomdat = d / "nomdat.m4s"
            p_nomdat.write_bytes(_make_box(b"moof", b"\x00" * 8))
            ok, err = self.ext.validate_m4s_segment(p_nomdat, is_init=False)
            self.assertFalse(ok)
            self.assertEqual(err, "missing_mdat_box")

            # Extended 64-bit size box (size=1) and size=0 to-EOF box
            ext_payload = b"\x01" * 20
            ext_box = struct.pack(">I4sQ", 1, b"moof", 16 + len(ext_payload)) + ext_payload
            eof_box = struct.pack(">I4s", 0, b"mdat") + b"\x02" * 16
            p_ext = d / "ext.m4s"
            p_ext.write_bytes(ext_box + eof_box)
            self.assertEqual(self.ext.validate_m4s_segment(p_ext, is_init=False), (True, "ok"))

    def test_timeline_numeric_sort_gap_detection_and_av_alignment(self):
        with tempfile.TemporaryDirectory(prefix="sde_tl_") as td:
            seg_dir = Path(td)
            (seg_dir / "session.mpd").write_text(_sample_dynamic_mpd(duration=3000, timescale=1000), encoding="utf-8")
            (seg_dir / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (seg_dir / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())

            # Indices cross digit boundary (99 -> 100 -> 102) with 101 missing and 100 video truncated!
            for idx in (99, 100, 102):
                (seg_dir / f"chunk-stream0-{idx}.m4s").write_bytes(_make_valid_chunk_m4s())
                (seg_dir / f"chunk-stream1-{idx}.m4s").write_bytes(_make_valid_chunk_m4s())
            # Corrupt video chunk 100
            (seg_dir / "chunk-stream0-100.m4s").write_bytes(b"\x00\x00\x00\xffmoof")

            tl = self.ext.reconstruct_segment_timeline(seg_dir)
            self.assertTrue(tl["direct_usable"])
            self.assertTrue(tl["recovered"])
            self.assertEqual(tl["video_indices"], [99, 102])
            self.assertEqual(tl["missing_video_indices"], [101])
            self.assertEqual(len(tl["corrupt_video_chunks"]), 1)
            self.assertEqual(tl["corrupt_video_chunks"][0]["index"], 100)
            # Audio chunks aligned strictly to surviving video indices [99, 102]
            self.assertEqual([Path(p).name for p in tl["audio_chunks"]], [
                "chunk-stream1-99.m4s",
                "chunk-stream1-102.m4s",
            ])

    def test_corrupt_audio_init_falls_back_to_video_only(self):
        with tempfile.TemporaryDirectory(prefix="sde_aerr_") as td:
            seg_dir = Path(td)
            (seg_dir / "session.mpd").write_text(_sample_dynamic_mpd(), encoding="utf-8")
            (seg_dir / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (seg_dir / "init-stream1.m4s").write_bytes(b"corrupt")
            (seg_dir / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())
            (seg_dir / "chunk-stream1-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            tl = self.ext.reconstruct_segment_timeline(seg_dir)
            self.assertTrue(tl["direct_usable"])
            self.assertFalse(tl["audio_usable"])
            self.assertTrue(tl["recovered"])
            self.assertEqual(len(tl["video_chunks"]), 1)
            self.assertEqual(len(tl["audio_chunks"]), 0)


class TestRealFfmpegAtomicExtractionAndRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ext = _load_script_module("steam_extract_clips_mod3", EXTRACTOR_PATH)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_atomic_remux_and_corrupt_chunk_recovery(self):
        with tempfile.TemporaryDirectory(prefix="sde_remux_") as td:
            root = Path(td)
            clips_dir = root / "clips"
            out_dir = root / "exported"
            lock_path = root / "test.lock"
            out_dir.mkdir()

            clip_dir = clips_dir / "clip_282440_20261230_120000"
            seg_dir = clip_dir / "video" / "bg_282440_20261230_115900"
            _generate_real_dash_clip(seg_dir, duration_sec=6, seg_sec=2)
            (clip_dir / ".atomic").touch()

            # Truncate chunk 2 on disk to simulate a mid-write crash / corrupt .m4s
            v_chunks = sorted(seg_dir.glob("chunk-stream0-*.m4s"))
            self.assertGreaterEqual(len(v_chunks), 3)
            raw_bytes = v_chunks[1].read_bytes()
            v_chunks[1].write_bytes(raw_bytes[: len(raw_bytes) // 3])

            # Create an orphaned temp file to verify cleanup
            orphan = out_dir / ".tmp_stale.mp4"
            orphan.write_bytes(b"stale")

            with mock.patch.object(self.ext, "is_game_running", return_value=False), \
                 mock.patch.object(self.ext, "get_game_name", return_value="Quake Live"):
                count = self.ext.run_extraction(
                    str(clips_dir),
                    str(out_dir),
                    max_height=0,
                    force=True,
                    lock_file=str(lock_path),
                    no_notify=True,
                )

            self.assertEqual(count, 1)
            self.assertFalse(orphan.exists())
            mp4s = list(out_dir.glob("Quake_Live_20261230_120000.mp4"))
            self.assertEqual(len(mp4s), 1)
            self.assertGreater(mp4s[0].stat().st_size, 1000)

            # Verify ffprobe sees valid video + audio streams on the recovered MP4
            probe = subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(mp4s[0])],
                text=True,
            )
            types = {s["codec_type"] for s in json.loads(probe)["streams"]}
            self.assertIn("video", types)
            self.assertIn("audio", types)

            # Verify .atomic was removed, .extracted written, and history records recovery
            self.assertFalse((clip_dir / ".atomic").exists())
            self.assertTrue((clip_dir / ".extracted").is_file())
            hist = self.ext.load_history(self.ext.history_file_for(str(out_dir)))
            entry = hist["clip_282440_20261230_120000"]
            self.assertEqual(entry["status"], "extracted")
            self.assertTrue(entry.get("recovered"))
            self.assertGreaterEqual(entry.get("dropped_corrupt_chunks", 0), 1)

            # Deleting exported MP4 keeps it deleted on next run (not re-extracted)
            mp4s[0].unlink()
            with mock.patch.object(self.ext, "is_game_running", return_value=False), \
                 mock.patch.object(self.ext, "get_game_name", return_value="Quake Live"):
                count2 = self.ext.run_extraction(
                    str(clips_dir),
                    str(out_dir),
                    max_height=0,
                    force=True,
                    lock_file=str(lock_path),
                    no_notify=True,
                )
            self.assertEqual(count2, 0)
            self.assertFalse(mp4s[0].exists())
            hist2 = self.ext.load_history(self.ext.history_file_for(str(out_dir)))
            self.assertEqual(hist2["clip_282440_20261230_120000"]["status"], "deleted")

    def test_unrecoverable_corrupt_clip_leaves_no_tmp_file(self):
        with tempfile.TemporaryDirectory(prefix="sde_bad_") as td:
            root = Path(td)
            clips_dir = root / "clips"
            out_dir = root / "exported"
            out_dir.mkdir()
            clip_dir = clips_dir / "clip_282440_20261230_130000"
            seg_dir = clip_dir / "video" / "bg_282440_x"
            seg_dir.mkdir(parents=True)
            (seg_dir / "session.mpd").write_text(_sample_dynamic_mpd(), encoding="utf-8")
            (seg_dir / "init-stream0.m4s").write_bytes(b"broken-init")
            (seg_dir / "chunk-stream0-00001.m4s").write_bytes(b"")
            (clip_dir / ".atomic").touch()

            hist_path = self.ext.history_file_for(str(out_dir))
            ok = self.ext.extract_clip(
                str(clip_dir), str(out_dir), {}, hist_path, max_height=0, no_notify=True
            )
            self.assertFalse(ok)
            self.assertEqual(list(out_dir.glob("*")), [])


class TestEvdevDebounceAndLiveBufferWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.btn = _load_script_module("steam_clip_button_mod2", BUTTON_PATH)

    def test_btn_extra_debouncer_edges(self):
        btn_code = self.btn.resolve_ecode("BTN_EXTRA")
        ev_key = self.btn.ecodes.EV_KEY if self.btn.ecodes else 1
        deb = self.btn.ButtonDebouncer(btn_code, debounce_sec=0.6, ev_key_type=ev_key)

        # Very first press even at t=0.1 (< 0.6s) MUST succeed (fixes last_trigger=0.0 bug)
        self.assertTrue(deb.is_eligible(ev_key, btn_code, 1, 0.1))
        deb.record_trigger(0.1)

        # Within debounce window -> blocked
        self.assertFalse(deb.is_eligible(ev_key, btn_code, 1, 0.5))
        self.assertFalse(deb.is_eligible(ev_key, btn_code, 1, 0.699))

        # Key release (0) and autorepeat (2) ignored even outside debounce
        self.assertFalse(deb.is_eligible(ev_key, btn_code, 0, 2.0))
        self.assertFalse(deb.is_eligible(ev_key, btn_code, 2, 2.0))

        # Wrong button code or event type ignored
        self.assertFalse(deb.is_eligible(ev_key, btn_code - 1, 1, 2.0))
        self.assertFalse(deb.is_eligible(ev_key + 1, btn_code, 1, 2.0))

        # Exact boundary allowed
        self.assertTrue(deb.is_eligible(ev_key, btn_code, 1, 0.7))
        deb.record_trigger(0.7)
        self.assertFalse(deb.is_eligible(ev_key, btn_code, 1, 1.0))

    def test_calculate_buffer_window(self):
        win = self.btn.calculate_buffer_window([10, 11, 12, 13, 14, 15], chunk_sec=3.0, duration_sec=10)
        self.assertEqual(win["requested_chunks"], 4)
        self.assertEqual(win["selected"], [12, 13, 14, 15])
        self.assertAlmostEqual(win["actual_duration_sec"], 12.0)
        self.assertEqual(win["missing_gaps"], [])

        # With a missing chunk inside the trailing window
        win_gap = self.btn.calculate_buffer_window([1, 2, 4, 5], chunk_sec=2.5, duration_sec=8)
        self.assertEqual(win_gap["requested_chunks"], 4)
        self.assertEqual(win_gap["selected"], [1, 2, 4, 5])
        self.assertEqual(win_gap["missing_gaps"], [3])

    def test_capture_live_buffer_skips_corrupt_tail_and_writes_atomic_clip(self):
        with tempfile.TemporaryDirectory(prefix="sde_btn_") as td:
            root = Path(td)
            video_dir = root / "video"
            clips_dir = root / "clips"
            bg_dir = video_dir / "bg_282440_20261230_120000"
            bg_dir.mkdir(parents=True)

            (bg_dir / "session.mpd").write_text(
                _sample_dynamic_mpd(timescale=1000, duration=3000, start="PT99.0S", start_number=5),
                encoding="utf-8",
            )
            (bg_dir / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (bg_dir / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())

            for idx in range(5, 10):
                (bg_dir / f"chunk-stream0-{idx:05d}.m4s").write_bytes(_make_valid_chunk_m4s(f"V{idx}".encode()))
                (bg_dir / f"chunk-stream1-{idx:05d}.m4s").write_bytes(_make_valid_chunk_m4s(f"A{idx}".encode()))
            # Simulate chunk 10 mid-write / truncated on disk
            (bg_dir / "chunk-stream0-00010.m4s").write_bytes(b"\x00\x00\x00\x99moof")
            (bg_dir / "chunk-stream1-00010.m4s").write_bytes(b"")

            out_clip = self.btn.capture_live_buffer_clip(
                video_dir=video_dir,
                clips_dir=clips_dir,
                appid="282440",
                duration_sec=10,
                settle_sec=0.0,
                notify=False,
                max_buffer_age=60.0,
            )
            self.assertIsNotNone(out_clip)
            self.assertTrue((out_clip / ".atomic").is_file())
            out_seg = out_clip / "video" / bg_dir.name
            v_files = sorted(p.name for p in out_seg.glob("chunk-stream0-*.m4s"))
            a_files = sorted(p.name for p in out_seg.glob("chunk-stream1-*.m4s"))
            # 10s / 3s = 4 chunks, renumbered 00001..00004, excluding corrupt chunk 10
            self.assertEqual(v_files, [f"chunk-stream0-{i:05d}.m4s" for i in range(1, 5)])
            self.assertEqual(a_files, [f"chunk-stream1-{i:05d}.m4s" for i in range(1, 5)])

            mpd_out = (out_seg / "session.mpd").read_text(encoding="utf-8")
            self.assertIn('type="static"', mpd_out)
            self.assertIn('start="PT0.0S"', mpd_out)
            self.assertIn('startNumber="1"', mpd_out)
            self.assertIn('mediaPresentationDuration="PT12.0S"', mpd_out)
            # No leftover staging directories
            self.assertEqual(list(clips_dir.glob(".tmp_*")), [])

    def test_single_slot_conflict_detection(self):
        with tempfile.TemporaryDirectory(prefix="sde_conf_") as td:
            video_dir = Path(td) / "video"
            other_bg = video_dir / "bg_730_20261230_120000"
            other_bg.mkdir(parents=True)
            (other_bg / "session.mpd").write_text(_sample_dynamic_mpd(), encoding="utf-8")
            (other_bg / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (other_bg / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())
            (other_bg / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            c_dir, c_appid, _ = self.btn.find_conflicting_active_bg_dir(video_dir, "282440", max_buffer_age=60.0)
            self.assertEqual(c_dir, other_bg)
            self.assertEqual(c_appid, "730")


class TestDiagnosticsCli(unittest.TestCase):
    def test_extractor_status_and_doctor_json_cli(self):
        with tempfile.TemporaryDirectory(prefix="sde_cli_") as td:
            root = Path(td)
            clips_dir = root / "clips"
            out_dir = root / "exported"
            clips_dir.mkdir()
            out_dir.mkdir()

            # Add one healthy synthetic clip
            seg_dir = clips_dir / "clip_282440_20261230_101010" / "video" / "bg_282440_1"
            seg_dir.mkdir(parents=True)
            (seg_dir / "session.mpd").write_text(_sample_dynamic_mpd(), encoding="utf-8")
            (seg_dir / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (seg_dir / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())
            (seg_dir / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())
            (seg_dir / "chunk-stream1-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            env = dict(os.environ, STEAM_EXTRACT_LOCK_FILE=str(root / "lock"), STEAM_CLIPS_NO_NOTIFY="1")

            st_res = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--status", "--json", "--clips-dir", str(clips_dir), "--output-dir", str(out_dir)],
                capture_output=True, text=True, env=env, check=True,
            )
            st_data = json.loads(st_res.stdout)
            self.assertEqual(st_data["tool"], "steam-extract-clips")
            self.assertEqual(st_data["counts"]["total"], 1)
            self.assertEqual(st_data["counts"]["pending"], 1)
            self.assertEqual(st_data["counts"]["unusable"], 0)

            doc_res = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--doctor", "--json", "--height", "0", "--clips-dir", str(clips_dir), "--output-dir", str(out_dir)],
                capture_output=True, text=True, env=env,
            )
            doc_data = json.loads(doc_res.stdout)
            self.assertEqual(doc_res.returncode, 0, doc_res.stdout)
            self.assertTrue(doc_data["healthy"])
            self.assertEqual(doc_data["errors"], 0)

            # Corrupt the init segment and confirm --doctor flags unhealthy (exit 1)
            (seg_dir / "init-stream0.m4s").write_bytes(b"corrupt")
            doc_bad = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--doctor", "--json", "--height", "0", "--clips-dir", str(clips_dir), "--output-dir", str(out_dir)],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(doc_bad.returncode, 1)
            self.assertFalse(json.loads(doc_bad.stdout)["healthy"])

    def test_corrupt_history_keeps_json_stdout_clean_and_readonly_lock(self):
        with tempfile.TemporaryDirectory(prefix="sde_hist_") as td:
            root = Path(td)
            clips_dir = root / "clips"
            out_dir = root / "exported"
            clips_dir.mkdir()
            out_dir.mkdir()
            hist_file = root / ".extracted_history.json"
            hist_file.write_text("{corrupt json", encoding="utf-8")
            lock_file = root / "ro.lock"
            lock_file.write_text("", encoding="utf-8")
            os.chmod(lock_file, 0o444)

            env = dict(os.environ, STEAM_EXTRACT_LOCK_FILE=str(lock_file), STEAM_CLIPS_NO_NOTIFY="1")
            st_res = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--status", "--json", "--clips-dir", str(clips_dir), "--output-dir", str(out_dir)],
                capture_output=True, text=True, env=env, check=True,
            )
            # stdout MUST be pure valid JSON; warning goes to stderr
            st_data = json.loads(st_res.stdout)
            self.assertEqual(st_data["history_entries"], 0)
            self.assertFalse(st_data["lock_active"])
            self.assertIn("Failed to read history file", st_res.stderr)

            doc_res = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--doctor", "--json", "--height", "0", "--clips-dir", str(clips_dir), "--output-dir", str(out_dir)],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(doc_res.returncode, 1)
            doc_data = json.loads(doc_res.stdout)
            self.assertFalse(doc_data["healthy"])

    def test_segment_timeline_huge_repeat_capped_and_invalid_cli_flags_rejected(self):
        ext = _load_script_module("steam_extract_clips_cap", EXTRACTOR_PATH)
        btn = _load_script_module("steam_clip_button_cap", BUTTON_PATH)

        huge_mpd = '''<?xml version="1.0"?>
<MPD type="static"><Period start="PT0S"><AdaptationSet contentType="video">
  <SegmentTemplate timescale="1000"><SegmentTimeline><S t="0" d="3000" r="100000000"/></SegmentTimeline></SegmentTemplate>
</AdaptationSet></Period></MPD>'''
        t0 = time.monotonic()
        parsed = ext.parse_mpd(huge_mpd)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(parsed.get("timeline_truncated"))
        self.assertEqual(len(parsed["streams"][0]["timeline"]), ext.MAX_TIMELINE_ENTRIES)

        # Reject non-finite / negative values cleanly (exit 2)
        for bad_args in (
            [sys.executable, str(BUTTON_PATH), "--debounce", "nan"],
            [sys.executable, str(BUTTON_PATH), "--duration", "-5"],
            [sys.executable, str(BUTTON_PATH), "--rescan", "0"],
            [sys.executable, str(BUTTON_PATH), "--max-buffer-age", "inf"],
            [sys.executable, str(EXTRACTOR_PATH), "--interval", "-5"],
            [sys.executable, str(EXTRACTOR_PATH), "--height", "-1"],
        ):
            r = subprocess.run(bad_args, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, f"Expected exit 2 for {bad_args}, got {r.returncode}")

        with self.assertRaises(ValueError):
            btn.ButtonDebouncer(276, debounce_sec=float("nan"))
        with self.assertRaises(ValueError):
            btn.calculate_buffer_window([1, 2], 3.0, float("nan"))

    def test_button_status_and_doctor_json_cli(self):
        with tempfile.TemporaryDirectory(prefix="sde_bcli_") as td:
            root = Path(td)
            video_dir = root / "video"
            clips_dir = root / "clips"
            bg_dir = video_dir / "bg_282440_20261230_101010"
            bg_dir.mkdir(parents=True)
            clips_dir.mkdir()
            (bg_dir / "session.mpd").write_text(_sample_dynamic_mpd(), encoding="utf-8")
            (bg_dir / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (bg_dir / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())
            (bg_dir / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())
            (bg_dir / "chunk-stream1-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            st_res = subprocess.run(
                [sys.executable, str(BUTTON_PATH), "--status", "--json", "--mode", "buffer", "--appid", "282440", "--video-dir", str(video_dir), "--clips-dir", str(clips_dir)],
                capture_output=True, text=True, check=True,
            )
            st_data = json.loads(st_res.stdout)
            self.assertEqual(st_data["tool"], "steam-clip-button")
            self.assertIsNotNone(st_data["active_buffer"])
            self.assertTrue(st_data["active_buffer"]["fresh"])
            self.assertEqual(st_data["active_buffer"]["valid_common_chunks"], 1)

            doc_res = subprocess.run(
                [sys.executable, str(BUTTON_PATH), "--doctor", "--json", "--mode", "buffer", "--appid", "282440", "--video-dir", str(video_dir), "--clips-dir", str(clips_dir)],
                capture_output=True, text=True,
            )
            doc_data = json.loads(doc_res.stdout)
            self.assertEqual(doc_res.returncode, 0, doc_res.stdout)
            self.assertTrue(doc_data["healthy"])


if __name__ == "__main__":
    unittest.main()
