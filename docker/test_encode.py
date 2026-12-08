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


if __name__ == "__main__":
    unittest.main()
