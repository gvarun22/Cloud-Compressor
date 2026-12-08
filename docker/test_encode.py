import unittest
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
