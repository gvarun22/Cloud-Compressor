import unittest
import struct
import tempfile
import subprocess
from pathlib import Path
from unittest.mock import patch

import encode


class EncoderValidationTests(unittest.TestCase):
    def test_dolby_vision_with_hlg_base_layer_encodes_as_hlg(self):
        video = {"codec_name": "hevc", "codec_tag_string": "hvc1",
                 "color_primaries": "bt2020", "color_transfer": "arib-std-b67",
                 "side_data_list": [{"side_data_type": "DOVI configuration record"}]}
        self.assertEqual(encode.color_mode(Path("input.mov"), video), "hlg")

    def test_dolby_vision_without_base_layer_is_skipped(self):
        video = {"codec_name": "hevc", "codec_tag_string": "dvh1"}
        with patch("encode.subprocess.run") as probe:
            probe.return_value.stderr = "type:'dvcC' parent:'stsd'"
            with self.assertRaisesRegex(encode.SkipSource, "Dolby Vision"):
                encode.color_mode(Path("input.mov"), video)

    def test_untagged_hevc_sdr_encodes_as_sdr(self):
        video = {"codec_name": "hevc", "codec_tag_string": "hvc1", "pix_fmt": "yuv420p"}
        with patch("encode.subprocess.run") as probe:
            probe.return_value.stderr = ""
            self.assertEqual(encode.color_mode(Path("input.mov"), video), "sdr")

    def test_mebx_selection_uses_type_not_stream_index_or_track_id(self):
        metadata = {"codec_tag_string": "mebx", "index": 3, "id": "0x12"}
        source = {"streams": [{"codec_tag_string": "mp4a", "index": 2, "id": "0x3"}, metadata]}
        self.assertEqual(encode.mebx(source), [metadata])

    def test_metadata_ids_without_ffprobe_id_and_nonsequential_ids(self):
        def box(kind, payload):
            return struct.pack(">I4s", len(payload) + 8, kind) + payload

        def track(track_id, version, sample):
            header = bytes([version, 0, 0, 0]) + bytes(16 if version else 8)
            header += struct.pack(">I", track_id)
            stsd = box(b"stsd", bytes(4) + struct.pack(">I", 1) + box(sample, bytes(8)))
            return box(b"trak", box(b"tkhd", header) +
                       box(b"mdia", box(b"minf", box(b"stbl", stsd))))

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mov"
            source.write_bytes(box(b"mdat", bytes(32)) + box(b"moov",
                track(1, 0, b"hvc1") + track(18, 0, b"mebx") + track(42, 1, b"mebx")))
            self.assertEqual(encode.metadata_track_ids(source), [18, 42])

    def test_malformed_media_box_fails_without_guessing_track_id(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mov"
            source.write_bytes(struct.pack(">I4s", 999, b"moov"))
            with self.assertRaisesRegex(ValueError, "Invalid ISO media box size"):
                encode.metadata_track_ids(source)

    def test_tool_failure_includes_bounded_stderr_without_download_url(self):
        def failure(*args, **kwargs):
            kwargs["stderr"].write(b"Unsupported codec at https://storage.example/input?sig=secret\n")
            raise subprocess.CalledProcessError(1, args[0])

        with patch("encode.subprocess.run", side_effect=failure):
            with self.assertRaisesRegex(ValueError, "Unsupported codec at \[URL\]") as error:
                encode.run("ffmpeg", "-i", "input.mov")
            self.assertNotIn("secret", str(error.exception))

    def test_dropped_audio_fails_validation_even_with_matching_duration(self):
        source = {"format": {"duration": "10.00"},
                  "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
        output = {"format": source["format"], "streams": [{"codec_type": "video"}]}
        with self.assertRaisesRegex(ValueError, "Audio stream count changed"):
            encode.validate(source, Path("output.mov"), output, {}, "marker")

    def test_large_duration_change_fails_validation(self):
        video = {"codec_type": "video"}
        source = {"format": {"duration": "10.00"}, "streams": [video]}
        output = {"format": {"duration": "9.80"}, "streams": [video]}
        with self.assertRaisesRegex(ValueError, "container duration"):
            encode.validate(source, Path("output.mov"), output, {}, "marker")

    def test_unwritable_apple_key_is_ignored_but_timezone_date_is_enforced(self):
        video = {"codec_type": "video", "codec_tag_string": "hvc1", "width": 1280, "height": 720}
        info = {"format": {"duration": "5.00"}, "streams": [video]}
        original_tags = {
            "Keys:CreationDate": "2026:11:21 18:30:00+05:30",
            "Keys:Full-frame-rate-playback-intent": 1,
        }
        preserved_tags = {
            "Keys:CreationDate": "2026:11:21 18:30:00+05:30",
            "QuickTime:Comment": "cloudcompressor:v1:crf22:2026-12-08T00:00:00Z",
        }
        with patch("encode.tags", return_value=preserved_tags), patch("encode.run"):
            encode.validate(info, Path("output.mov"), info, original_tags,
                            "cloudcompressor:v1:crf22:2026-12-08T00:00:00Z")

        lost_tz_tags = {
            "Keys:CreationDate": "2026:11:21 13:00:00",
            "QuickTime:Comment": "cloudcompressor:v1:crf22:2026-12-08T00:00:00Z",
        }
        with patch("encode.tags", return_value=lost_tz_tags), patch("encode.run"):
            with self.assertRaisesRegex(ValueError, "Keys:CreationDate"):
                encode.validate(info, Path("output.mov"), info, original_tags,
                                "cloudcompressor:v1:crf22:2026-12-08T00:00:00Z")

    def test_track_signature_and_tolerant_timing_match_harmless_remux_rounding(self):
        source_json = '{"packets": [{"pts": 0, "duration": 600, "data_hash": "SHA256:aaa"}, {"pts": 600, "duration": 600, "data_hash": "SHA256:bbb"}]}'
        remux_json = '{"packets": [{"pts": 2, "duration": 998, "data_hash": "SHA256:aaa"}, {"pts": 1005, "duration": 1002, "data_hash": "SHA256:bbb"}]}'
        with patch("encode.run", side_effect=[source_json, remux_json]):
            expected = encode.track_signature(Path("input.mov"), {"index": 2, "time_base": "1/600"})
            actual = encode.track_signature(Path("output.mov"), {"index": 3, "time_base": "1/1000"})
        encode.verify_metadata_tracks([expected], [actual])

    def test_shifted_metadata_timestamps_fail_validation(self):
        expected = [[("SHA256:aaa", 0.0, 1.0), ("SHA256:bbb", 1.0, 1.0)]]
        shifted = [[("SHA256:aaa", 0.5, 1.0), ("SHA256:bbb", 1.5, 1.0)]]
        with self.assertRaisesRegex(ValueError, "lost or shifted"):
            encode.verify_metadata_tracks(expected, shifted)

    def test_changed_metadata_duration_fails_validation(self):
        expected = [[("SHA256:aaa", 0.0, 1.0)]]
        stretched = [[("SHA256:aaa", 0.0, 1.5)]]
        with self.assertRaisesRegex(ValueError, "lost or shifted"):
            encode.verify_metadata_tracks(expected, stretched)

    def test_missing_compression_marker_fails_validation(self):
        video = {"codec_type": "video", "codec_tag_string": "hvc1", "width": 1280, "height": 720}
        info = {"format": {"duration": "5.00"}, "streams": [video]}
        with patch("encode.tags", return_value={"QuickTime:Comment": "unrelated"}), patch("encode.run"):
            with self.assertRaisesRegex(ValueError, "Compression marker missing"):
                encode.validate(info, Path("output.mov"), info, {}, "cloudcompressor:v1:crf22:2026-12-09T00:00:00Z")

    def test_changed_color_transfer_fails_validation(self):
        source = {"format": {"duration": "5.00"},
                  "streams": [{"codec_type": "video", "codec_tag_string": "hvc1", "width": 1280, "height": 720,
                               "color_primaries": "bt2020", "color_transfer": "arib-std-b67"}]}
        output = {"format": {"duration": "5.00"},
                  "streams": [{"codec_type": "video", "codec_tag_string": "hvc1", "width": 1280, "height": 720,
                               "color_primaries": "bt2020", "color_transfer": "bt709"}]}
        with self.assertRaisesRegex(ValueError, "Video color_transfer changed"):
            encode.validate(source, Path("output.mov"), output, {}, "marker")

    def test_wrong_rotated_dimensions_fails_validation(self):
        source = {"format": {"duration": "5.00"},
                  "streams": [{"codec_type": "video", "codec_tag_string": "hvc1", "width": 1920, "height": 1080,
                               "tags": {"rotate": "90"}}]}
        output = {"format": {"duration": "5.00"},
                  "streams": [{"codec_type": "video", "codec_tag_string": "hvc1", "width": 1920, "height": 1080}]}
        with self.assertRaisesRegex(ValueError, "Displayed dimensions or orientation changed"):
            encode.validate(source, Path("output.mov"), output, {}, "marker")

    def test_failed_validation_does_not_write_validation_artifact(self):
        video = {"codec_type": "video", "codec_name": "hevc", "width": 1280, "height": 720,
                 "color_primaries": "bt709", "color_transfer": "bt709"}
        info = {"format": {"duration": "5.00"}, "streams": [video]}
        with tempfile.TemporaryDirectory() as directory:
            inp = Path(directory) / "in.mov"
            out = Path(directory) / "out.mov"
            inp.write_bytes(b"fake")
            out.write_bytes(b"fake")
            with patch("encode.probe", return_value=info), \
                 patch("encode.tags", return_value={}), \
                 patch("encode.run"), \
                 patch("encode.validate", side_effect=ValueError("corrupt decode")):
                with self.assertRaisesRegex(ValueError, "corrupt decode"):
                    encode.encode(inp, out, "22")
            self.assertFalse(out.with_suffix(".validation").exists())

    def test_lost_dolby_vision_metadata_fails_validation(self):
        video = {"codec_type": "video", "codec_name": "hevc", "codec_tag_string": "dvh1",
                 "width": 1280, "height": 720,
                 "color_primaries": "bt2020", "color_transfer": "arib-std-b67"}
        info = {"format": {"duration": "5.00"}, "streams": [video]}
        with patch("encode.has_dolby_vision", return_value=False):
            with self.assertRaisesRegex(ValueError, "Dolby Vision metadata was lost"):
                encode.validate(info, Path("output.mov"), info, {}, "marker", expect_dovi=True)

    def test_hev1_codec_tag_fails_validation_while_dvh1_passes(self):
        bad = {"format": {"duration": "5.00"},
               "streams": [{"codec_type": "video", "codec_tag_string": "hev1", "width": 1280, "height": 720}]}
        with self.assertRaisesRegex(ValueError, "Unsupported Apple HEVC codec tag"):
            encode.validate(bad, Path("output.mov"), bad, {}, "marker")

        dvh1 = {"format": {"duration": "5.00"},
                "streams": [{"codec_type": "video", "codec_tag_string": "dvh1", "width": 1280, "height": 720}]}
        with patch("encode.tags", return_value={"QuickTime:Comment": "marker"}), patch("encode.run"):
            encode.validate(dvh1, Path("output.mov"), dvh1, {}, "marker")

    def test_open_gop_single_keyframe_in_long_clip_fails_seek_validation(self):
        with patch("encode.sync_keyframe_count", return_value=1):
            with self.assertRaisesRegex(ValueError, "lacks seekable IDR keyframes"):
                encode.verify_seekable_keyframes(Path("output.mov"), 8.0)

    def test_align_dovi_rpus_resamples_vfr_rpus_to_match_cfr_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            rpu = Path(directory) / "test.rpu.bin"
            rpu.write_bytes(b"\x00\x00\x00\x01\x19AAA\x00\x00\x00\x01\x19BBB")
            pts_by_path = {Path("in.mov"): [0.0, 1.0], Path("out.mov"): [0.0, 0.2, 0.9]}
            with patch("encode.packet_timestamps", side_effect=pts_by_path.__getitem__):
                encode.align_dovi_rpus(Path("in.mov"), Path("out.mov"), rpu)
            nalus = encode.split_rpu_nalus(rpu.read_bytes())
            self.assertEqual(len(nalus), 3)
            self.assertEqual(nalus[0], b"\x00\x00\x00\x01\x19AAA")
            self.assertEqual(nalus[1], b"\x00\x00\x00\x01\x19AAA")
            self.assertEqual(nalus[2], b"\x00\x00\x00\x01\x19BBB")

    def test_restore_hdr_sample_boxes_injects_amve_flips_dvh1_to_hvc1_and_shifts_faststart_stco(self):
        def box(kind, payload):
            return struct.pack(">I4s", 8 + len(payload), kind) + payload

        amve = struct.pack(">I4sIHH", 16, b"amve", 3140000, 15635, 16450)
        hvcc = box(b"hvcC", b"\x01" * 12)
        vse = box(b"dvh1", bytes(78) + hvcc)
        stsd = box(b"stsd", bytes(4) + struct.pack(">I", 1) + vse)
        # Initially imagine moov starts at 0 and mdat payload sits at offset 300.
        stco = box(b"stco", bytes(4) + struct.pack(">II", 1, 300))
        stbl = box(b"stbl", stsd + stco)
        minf = box(b"minf", box(b"vmhd", bytes(12)) + stbl)
        trak = box(b"trak", box(b"mdia", minf))
        moov = box(b"moov", trak)
        mdat = box(b"mdat", b"\xaa" * 32)

        with tempfile.TemporaryDirectory() as directory:
            mov = Path(directory) / "faststart.mov"
            mov.write_bytes(moov + mdat)
            encode.restore_hdr_sample_boxes(mov, {b"amve": amve}, force_hvc1=True)
            extracted = encode.extract_hdr_sample_boxes(mov)
            self.assertEqual(extracted.get(b"amve"), amve)
            patched_bytes = mov.read_bytes()
            self.assertIn(b"hvc1", patched_bytes)
            self.assertNotIn(b"dvh1", patched_bytes)
            # Chunk offset 300 (> moov_start 0) must shift by +16 (len(amve)).
            stco_idx = patched_bytes.index(b"stco")
            shifted_offset = struct.unpack_from(">I", patched_bytes, stco_idx + 4 + 8)[0]
            self.assertEqual(shifted_offset, 316)

    def test_quicktime_4byte_zero_terminator_in_stsd_is_accepted_and_kept_at_end(self):
        def box(kind, payload):
            return struct.pack(">I4s", 8 + len(payload), kind) + payload

        amve = struct.pack(">I4sIHH", 16, b"amve", 3140000, 15635, 16450)
        clli = struct.pack(">I4sHH", 12, b"clli", 1000, 400)
        hvcc = box(b"hvcC", b"\x01" * 12)
        # Genuine iPhone QuickTime .MOVs append a 4-byte 0x00000000 terminator after extensions.
        vse_qt = box(b"hvc1", bytes(78) + hvcc + amve + b"\x00\x00\x00\x00")
        stsd = box(b"stsd", bytes(4) + struct.pack(">I", 1) + vse_qt)
        stco = box(b"stco", bytes(4) + struct.pack(">II", 1, 400))
        moov = box(b"moov", box(b"trak", box(b"mdia", box(b"minf", box(b"vmhd", bytes(12)) + box(b"stbl", stsd + stco)))))
        mdat = box(b"mdat", b"\xbb" * 32)

        with tempfile.TemporaryDirectory() as directory:
            mov = Path(directory) / "iphone.mov"
            mov.write_bytes(moov + mdat)
            # Extraction must succeed despite the trailing 4-byte QuickTime zero terminator.
            extracted = encode.extract_hdr_sample_boxes(mov)
            self.assertEqual(extracted, {b"amve": amve})
            # Restoring an additional box ('clli') must insert before the 4-byte terminator.
            encode.restore_hdr_sample_boxes(mov, {b"amve": amve, b"clli": clli}, force_hvc1=True)
            extracted_after = encode.extract_hdr_sample_boxes(mov)
            self.assertEqual(extracted_after, {b"amve": amve, b"clli": clli})
            raw = mov.read_bytes()
            self.assertLess(raw.index(b"clli"), raw.index(b"stco") - 4)

    def test_missing_amve_or_wrong_dv84_tag_fails_validation(self):
        amve = struct.pack(">I4sIHH", 16, b"amve", 3140000, 15635, 16450)
        dv84_dvh1 = {
            "format": {"duration": "5.00"},
            "streams": [{"codec_type": "video", "codec_name": "hevc", "codec_tag_string": "dvh1",
                         "width": 1280, "height": 720, "color_primaries": "bt2020",
                         "color_transfer": "arib-std-b67"}],
        }
        with patch("encode.has_dolby_vision", return_value=True):
            with self.assertRaisesRegex(ValueError, "requires hvc1"):
                encode.validate(dv84_dvh1, Path("output.mov"), dv84_dvh1, {}, "marker", expect_dovi=True)

        dv84_hvc1 = {
            "format": {"duration": "5.00"},
            "streams": [{"codec_type": "video", "codec_name": "hevc", "codec_tag_string": "hvc1",
                         "width": 1280, "height": 720, "color_primaries": "bt2020",
                         "color_transfer": "arib-std-b67"}],
        }
        with patch("encode.has_dolby_vision", return_value=True), \
             patch("encode.extract_hdr_sample_boxes", return_value={}):
            with self.assertRaisesRegex(ValueError, "HDR sample box amve was lost"):
                encode.validate(dv84_hvc1, Path("output.mov"), dv84_hvc1, {}, "marker",
                                expect_dovi=True, expected_hdr_boxes={b"amve": amve})


if __name__ == "__main__":
    unittest.main()
