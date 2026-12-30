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


class TestListSessionsAndVerifyClips(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ext = _load_script_module("steam_extract_clips_v112", EXTRACTOR_PATH)

    def test_list_sessions_readonly_health_duration_and_filtering(self):
        with tempfile.TemporaryDirectory(prefix="sde_sess_") as td:
            root = Path(td)
            rec_root = root / "steam_recordings"
            out_dir = root / "exported"
            out_dir.mkdir()

            # 1. Healthy live background session for app 282440 (3x 3s = 9s)
            bg_ok = rec_root / "video" / "bg_282440_20261230_120000"
            bg_ok.mkdir(parents=True)
            (bg_ok / "session.mpd").write_text(_sample_dynamic_mpd(timescale=1000, duration=3000), encoding="utf-8")
            (bg_ok / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (bg_ok / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())
            for i in (1, 2, 3):
                (bg_ok / f"chunk-stream0-{i:05d}.m4s").write_bytes(_make_valid_chunk_m4s())
                (bg_ok / f"chunk-stream1-{i:05d}.m4s").write_bytes(_make_valid_chunk_m4s())

            # 2. Degraded saved clip for app 282440 (1 corrupt video chunk, 1 valid chunk)
            clip_deg = rec_root / "clips" / "clip_282440_20261230_121000" / "video" / "bg_282440_sub"
            clip_deg.mkdir(parents=True)
            (clip_deg / "session.mpd").write_text(_sample_dynamic_mpd(timescale=1000, duration=2000), encoding="utf-8")
            (clip_deg / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (clip_deg / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())
            (clip_deg / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())
            (clip_deg / "chunk-stream0-00002.m4s").write_bytes(b"\x00\x00\x00\xffmoof")
            (clip_deg / "chunk-stream1-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            # 3. Corrupt background session for app 730 (missing session.mpd)
            bg_bad = rec_root / "video" / "bg_730_20261230_122000"
            bg_bad.mkdir(parents=True)

            env = dict(os.environ, STEAM_EXTRACT_LOCK_FILE=str(root / "lock"), STEAM_CLIPS_NO_NOTIFY="1")
            res = subprocess.run(
                [
                    sys.executable, str(EXTRACTOR_PATH),
                    "--list-sessions", "--json",
                    "--record-root", str(rec_root),
                    "--output-dir", str(out_dir),
                ],
                capture_output=True, text=True, env=env, check=True,
            )
            data = json.loads(res.stdout)
            self.assertTrue(data["ok"])
            self.assertEqual(data["version"], "1.12.0")
            self.assertEqual(data["counts"]["total"], 3)
            self.assertEqual(data["counts"]["background"], 2)
            self.assertEqual(data["counts"]["clips"], 1)
            self.assertEqual(data["counts"]["healthy"], 1)
            self.assertEqual(data["counts"]["degraded"], 1)
            self.assertEqual(data["counts"]["corrupt"], 1)
            self.assertAlmostEqual(data["total_duration_sec"], 11.0, places=2)

            by_id = {s["session_id"]: s for s in data["sessions"]}
            self.assertEqual(by_id["bg_282440_20261230_120000"]["health"], "healthy")
            self.assertEqual(by_id["bg_282440_20261230_120000"]["segments"]["video_valid"], 3)
            self.assertAlmostEqual(by_id["bg_282440_20261230_120000"]["total_duration_sec"], 9.0)
            self.assertEqual(by_id["clip_282440_20261230_121000"]["health"], "degraded")
            self.assertEqual(by_id["clip_282440_20261230_121000"]["segments"]["video_corrupt"], 1)
            self.assertEqual(by_id["bg_730_20261230_122000"]["health"], "corrupt")
            self.assertFalse(by_id["bg_730_20261230_122000"]["mpd_present"])

            # Strictly read-only: zero exported MP4s, zero history file, zero lock file
            self.assertEqual(list(out_dir.glob("*")), [])
            self.assertFalse((root / ".extracted_history.json").exists())
            self.assertFalse((root / "lock").exists())

            # --appid filter narrows enumeration cleanly
            res_f = subprocess.run(
                [
                    sys.executable, str(EXTRACTOR_PATH),
                    "--list-sessions", "--json",
                    "--record-root", str(rec_root),
                    "--appid", "730",
                ],
                capture_output=True, text=True, env=env, check=True,
            )
            fdata = json.loads(res_f.stdout)
            self.assertEqual(fdata["counts"]["total"], 1)
            self.assertEqual(fdata["sessions"][0]["appid"], "730")

            # Also verify human-readable text output works cleanly
            res_txt = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--list-sessions", "--record-root", str(rec_root)],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertIn("Recording Sessions:", res_txt.stdout)
            self.assertIn("bg_282440_20261230_120000", res_txt.stdout)

            # Missing explicit --record-root returns exit 1 with structured JSON error
            res_miss = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--list-sessions", "--json", "--record-root", str(root / "nope")],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(res_miss.returncode, 1)
            self.assertFalse(json.loads(res_miss.stdout)["ok"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_verify_clips_isobmff_streams_drift_and_cli_flags(self):
        with tempfile.TemporaryDirectory(prefix="sde_verify_") as td:
            root = Path(td)
            clips_dir = root / "clips_mp4"
            clips_dir.mkdir()

            # 1. Valid synchronized A/V clip (3.0s video + 3.0s audio)
            good_mp4 = clips_dir / "01_good.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=3:size=160x90:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=48000",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(good_mp4),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )

            # 2. Valid clip with intentional A/V duration drift (4.0s video + 2.0s audio -> ~2.0s drift!)
            drift_mp4 = clips_dir / "02_drift.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=4:size=160x90:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(drift_mp4),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )

            # 3. Video-only clip (missing audio stream)
            vo_mp4 = clips_dir / "03_video_only.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=2:size=160x90:rate=30",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-an", "-movflags", "+faststart", str(vo_mp4),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )

            # 4. Pure-Python fallback check on good_mp4 & drift_mp4 without ffprobe
            fb_good = self.ext.verify_mp4_clip(good_mp4, use_ffprobe=False)
            self.assertTrue(fb_good["ok"])
            self.assertEqual(fb_good["probe_backend"], "isobmff_fallback")
            self.assertEqual(fb_good["streams"]["video"], 1)
            self.assertEqual(fb_good["streams"]["audio"], 1)
            self.assertTrue(fb_good["isobmff"]["faststart"])

            fb_drift = self.ext.verify_mp4_clip(drift_mp4, max_drift_sec=0.5, use_ffprobe=False)
            self.assertTrue(fb_drift["ok"])
            self.assertGreater(fb_drift["streams"]["av_drift_sec"], 1.5)
            self.assertTrue(any(w.startswith("av_duration_drift:") for w in fb_drift["warnings"]))

            # Single-file CLI --verify-clips on good_mp4 exits 0
            r_good = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(good_mp4), "--json"],
                capture_output=True, text=True, check=True,
            )
            gd = json.loads(r_good.stdout)
            self.assertTrue(gd["ok"])
            self.assertEqual(gd["counts"]["valid"], 1)
            self.assertEqual(gd["counts"]["drift_warnings"], 0)

            # Single-file CLI --verify-clips on drift_mp4 exits 0 with drift warning
            r_drift = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(drift_mp4), "--max-drift", "0.5", "--json"],
                capture_output=True, text=True, check=True,
            )
            dd = json.loads(r_drift.stdout)
            self.assertTrue(dd["ok"])
            self.assertEqual(dd["counts"]["drift_warnings"], 1)

            # Video-only clip fails by default (missing_audio_stream), passes with --allow-video-only
            r_vo = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(vo_mp4), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(r_vo.returncode, 1)
            self.assertIn("missing_audio_stream", json.loads(r_vo.stdout)["clips"][0]["errors"])

            r_vo_ok = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(vo_mp4), "--allow-video-only", "--json"],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(r_vo_ok.stdout)["ok"])

            # 5. Add corrupt MP4 missing moov + truncated mdat MP4 and audit entire directory
            no_moov = clips_dir / "04_no_moov.mp4"
            no_moov.write_bytes(_make_box(b"ftyp", b"isom\x00\x00\x02\x00") + _make_box(b"mdat", b"\x00" * 32))
            trunc_mp4 = clips_dir / "05_truncated.mp4"
            trunc_mp4.write_bytes(_make_box(b"ftyp", b"isom\x00\x00\x02\x00") + struct.pack(">I4s", 5000, b"mdat") + b"\x00" * 12)
            # Hidden temp export is reported as orphaned_tmp_files, not audited as an exported clip
            (clips_dir / ".tmp_interrupted.mp4").write_bytes(b"partial")

            # Also verify default target via --output-dir when --verify-clips has no DIR argument
            r_dir = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", "--output-dir", str(clips_dir), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(r_dir.returncode, 1)
            dir_data = json.loads(r_dir.stdout)
            self.assertFalse(dir_data["ok"])
            self.assertEqual(dir_data["counts"]["total"], 5)
            self.assertEqual(dir_data["counts"]["valid"], 2)   # good + drift
            self.assertEqual(dir_data["counts"]["invalid"], 3)  # video_only + no_moov + truncated
            self.assertEqual(dir_data["counts"]["drift_warnings"], 1)
            self.assertEqual(dir_data["orphaned_tmp_files"], [".tmp_interrupted.mp4"])

            by_name = {c["filename"]: c for c in dir_data["clips"]}
            self.assertIn("missing_moov_box", by_name["04_no_moov.mp4"]["errors"])
            self.assertTrue(any("truncated_box:mdat" in e for e in by_name["05_truncated.mp4"]["errors"]))

            # Also verify human-readable text output works cleanly
            r_txt = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(clips_dir)],
                capture_output=True, text=True,
            )
            self.assertEqual(r_txt.returncode, 1)
            self.assertIn("Verify Clips: FAIL", r_txt.stdout)
            self.assertIn("missing_moov_box", r_txt.stdout)

            # Missing target directory exits 1 with valid JSON error
            r_miss = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(root / "missing_dir"), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(r_miss.returncode, 1)
            self.assertFalse(json.loads(r_miss.stdout)["ok"])

            # Mutually exclusive modes, orphan mode-specific flags & invalid --max-drift rejected with exit 2
            for bad_cli in (
                [sys.executable, str(EXTRACTOR_PATH), "--list-sessions", "--status"],
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", "--doctor"],
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", "--max-drift", "nan"],
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", "--max-drift", "-0.1"],
                [sys.executable, str(EXTRACTOR_PATH), "--json"],
                [sys.executable, str(EXTRACTOR_PATH), "--record-root", str(root)],
                [sys.executable, str(EXTRACTOR_PATH), "--max-drift", "0.2"],
                [sys.executable, str(EXTRACTOR_PATH), "--allow-video-only"],
            ):
                rb = subprocess.run(bad_cli, capture_output=True, text=True)
                self.assertEqual(rb.returncode, 2, f"Expected exit 2 for {bad_cli}, got {rb.returncode}")

            # Explicit empty string --verify-clips "" must fail cleanly (NOT silently scan --output-dir)
            r_empty = subprocess.run(
                [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", "", "--output-dir", str(clips_dir), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(r_empty.returncode, 1)
            ed = json.loads(r_empty.stdout)
            self.assertFalse(ed["ok"])
            self.assertIn("empty", ed["error"].lower())

    def test_wave4_cycle2_edge_cases_brackets_permissions_symlinks_and_mdhd(self):
        with tempfile.TemporaryDirectory(prefix="sde_c2_") as td:
            root = Path(td)

            # 1. Glob metacharacters in ancestor path (`rec[1]`) must NOT break clip session discovery
            rec_bracket = root / "rec[1]"
            clip_seg = rec_bracket / "clips" / "clip_282440_20261230_140000" / "video" / "bg_282440_x"
            clip_seg.mkdir(parents=True)
            (clip_seg / "session.mpd").write_text(_sample_dynamic_mpd(timescale=1000, duration=3000), encoding="utf-8")
            (clip_seg / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (clip_seg / "init-stream1.m4s").write_bytes(_make_valid_init_m4s())
            (clip_seg / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())
            (clip_seg / "chunk-stream1-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            # Also test combining distinct --record-root and --clips-dir
            other_root = root / "other_rec"
            other_clip_seg = other_root / "clips" / "clip_730_20261230_140500" / "video" / "bg_730_x"
            other_clip_seg.mkdir(parents=True)
            (other_clip_seg / "session.mpd").write_text(_sample_dynamic_mpd(timescale=1000, duration=3000), encoding="utf-8")
            (other_clip_seg / "init-stream0.m4s").write_bytes(_make_valid_init_m4s())
            (other_clip_seg / "chunk-stream0-00001.m4s").write_bytes(_make_valid_chunk_m4s())

            r_br = subprocess.run(
                [
                    sys.executable, str(EXTRACTOR_PATH),
                    "--list-sessions", "--json",
                    "--record-root", str(rec_bracket),
                    "--clips-dir", str(other_root / "clips"),
                ],
                capture_output=True, text=True, check=True,
            )
            br_data = json.loads(r_br.stdout)
            self.assertTrue(br_data["ok"])
            self.assertEqual(len(br_data["roots_scanned"]), 2)
            by_id = {s["session_id"]: s for s in br_data["sessions"]}
            self.assertTrue(by_id["clip_282440_20261230_140000"]["mpd_present"])
            self.assertEqual(by_id["clip_282440_20261230_140000"]["health"], "healthy")
            self.assertEqual(by_id["clip_282440_20261230_140000"]["root"], str(rec_bracket))
            self.assertEqual(by_id["clip_730_20261230_140500"]["root"], str(other_root))

            # 2. ISO 14496-12 §8.4.2 all-ones mdhd duration (0xFFFFFFFF v0 / 0xFFFFFFFFFFFFFFFF v1) -> None
            def _make_trak(handler: bytes, mdhd_payload: bytes) -> bytes:
                hdlr = _make_box(b"hdlr", b"\x00" * 8 + handler + b"\x00" * 12)
                mdhd = _make_box(b"mdhd", mdhd_payload)
                return _make_box(b"trak", _make_box(b"mdia", mdhd + hdlr))

            mdhd_v0_undet = struct.pack(">BBBBIIII", 0, 0, 0, 0, 0, 0, 1000, 0xFFFFFFFF) + b"\x00\x00\x00\x00"
            mdhd_v1_undet = struct.pack(">BBBBQQIQ", 1, 0, 0, 0, 0, 0, 48000, 0xFFFFFFFFFFFFFFFF) + b"\x00\x00\x00\x00"
            undet_mp4 = root / "undetermined_mdhd.mp4"
            undet_mp4.write_bytes(
                _make_box(b"ftyp", b"isom\x00\x00\x02\x00")
                + _make_box(b"moov", _make_trak(b"vide", mdhd_v0_undet) + _make_trak(b"soun", mdhd_v1_undet))
                + _make_box(b"mdat", b"\x00" * 32)
            )
            undet_res = self.ext.verify_mp4_clip(undet_mp4, use_ffprobe=False)
            self.assertTrue(undet_res["ok"])
            self.assertIsNone(undet_res["streams"]["video_duration_sec"])
            self.assertIsNone(undet_res["streams"]["audio_duration_sec"])
            self.assertIsNone(undet_res["streams"]["av_drift_sec"])
            self.assertEqual(undet_res["warnings"], [])

            # 3. fMP4 with mdhd.duration == 0 + ffprobe stream duration "N/A" & format.duration "5.0"
            mdhd_v0_zero = struct.pack(">BBBBIIII", 0, 0, 0, 0, 0, 0, 1000, 0) + b"\x00\x00\x00\x00"
            zero_mdhd_mp4 = root / "fmp4_zero_mdhd.mp4"
            zero_mdhd_mp4.write_bytes(
                _make_box(b"ftyp", b"isom\x00\x00\x02\x00")
                + _make_box(b"moov", _make_trak(b"vide", mdhd_v0_zero) + _make_trak(b"soun", mdhd_v0_zero))
                + _make_box(b"mdat", b"\x00" * 32)
            )
            fake_probe = mock.Mock(
                returncode=0,
                stdout=json.dumps({
                    "format": {"duration": "5.0"},
                    "streams": [
                        {"index": 0, "codec_type": "video", "duration": "N/A"},
                        {"index": 1, "codec_type": "audio", "duration": "N/A"},
                    ],
                }),
                stderr="",
            )
            with mock.patch.object(self.ext.shutil, "which", return_value="/usr/bin/ffprobe"), \
                 mock.patch.object(self.ext.subprocess, "run", return_value=fake_probe):
                zm_res = self.ext.verify_mp4_clip(zero_mdhd_mp4, use_ffprobe=True)
            self.assertTrue(zm_res["ok"], zm_res)
            self.assertEqual(zm_res["errors"], [])
            self.assertAlmostEqual(zm_res["streams"]["video_duration_sec"], 5.0)
            self.assertAlmostEqual(zm_res["streams"]["audio_duration_sec"], 5.0)

            # 4. Broken .mp4 symlink inside target dir must be flagged invalid (not silently skipped)
            sym_dir = root / "sym_clips"
            sym_dir.mkdir()
            (sym_dir / "dangling.mp4").symlink_to(root / "does_not_exist.mp4")
            sym_rep = self.ext.verify_clips_target(sym_dir, use_ffprobe=False)
            self.assertFalse(sym_rep["ok"])
            self.assertEqual(sym_rep["counts"]["total"], 1)
            self.assertEqual(sym_rep["counts"]["invalid"], 1)
            self.assertIn("broken_symlink", sym_rep["clips"][0]["errors"])

            # 5. Unreadable chmod 000 directories return structured JSON + exit 1 (no traceback)
            if os.geteuid() != 0:
                locked_rec = root / "locked_rec"
                locked_vid = locked_rec / "video"
                locked_vid.mkdir(parents=True)
                locked_clips = root / "locked_clips"
                locked_clips.mkdir()
                os.chmod(locked_vid, 0o000)
                os.chmod(locked_clips, 0o000)
                try:
                    rl1 = subprocess.run(
                        [sys.executable, str(EXTRACTOR_PATH), "--list-sessions", "--json", "--record-root", str(locked_rec)],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(rl1.returncode, 1)
                    ld1 = json.loads(rl1.stdout)
                    self.assertFalse(ld1["ok"])
                    self.assertTrue(ld1["errors"])

                    rl2 = subprocess.run(
                        [sys.executable, str(EXTRACTOR_PATH), "--verify-clips", str(locked_clips), "--json"],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(rl2.returncode, 1)
                    ld2 = json.loads(rl2.stdout)
                    self.assertFalse(ld2["ok"])
                    self.assertIn("Cannot read target directory", ld2["error"])
                finally:
                    os.chmod(locked_vid, 0o755)
                    os.chmod(locked_clips, 0o755)


if __name__ == "__main__":
    unittest.main()
