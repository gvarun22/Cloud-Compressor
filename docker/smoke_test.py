import hashlib
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/usr/local/bin")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import encode


def run_smoke_tests():
    # Verify MP4Box and dovi_tool are present and executable in the container image.
    subprocess.run(["MP4Box", "-version"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["dovi_tool", "--version"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        cases = [
            ("sdr", ".mov", "bt709", "bt709", "bt709", "yuv420p", False, True),
            ("sdr", ".mp4", "bt709", "bt709", "bt709", "yuv420p", True, False),
            ("hlg", ".mov", "bt2020", "arib-std-b67", "bt2020nc", "yuv420p10le", False, False),
            ("pq", ".mov", "bt2020", "smpte2084", "bt2020nc", "yuv420p10le", True, False),
        ]

        for idx, (mode, suffix, primaries, transfer, matrix, pix_fmt, audio, rotate) in enumerate(cases):
            original = root / "in-{}-{}{}".format(idx, mode, suffix)
            output = root / "out-{}-{}{}".format(idx, mode, suffix)
            vf = "format={},setparams=color_primaries={}:color_trc={}:colorspace={}".format(
                pix_fmt, primaries, transfer, matrix)

            cmd = [
                "ffmpeg", "-nostdin", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=24:duration=1",
            ]
            if audio:
                cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac"]
            cmd += [
                "-vf", vf,
                "-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1",
                "-pix_fmt", pix_fmt,
                "-color_primaries", primaries, "-color_trc", transfer, "-colorspace", matrix,
                "-movflags", "+write_colr",
                str(original),
            ]
            subprocess.run(cmd, check=True)

            if rotate:
                subprocess.run(
                    ["exiftool", "-overwrite_original", "-Rotation#=90",
                     "-Keys:CreationDate=2026:11:21 18:30:00+05:30",
                     "-Keys:Make=Apple",
                     "-VideoKeys:LensModel=iPhone 15 Pro back triple camera 6.765mm f/1.78",
                     str(original)],
                    check=True, stdout=subprocess.DEVNULL,
                )

            encode.encode(original, output, "22")
            validation = output.with_suffix(".validation").read_text(encoding="ascii").split()
            expected_sha = hashlib.sha256(output.read_bytes()).hexdigest()
            assert validation == [mode, expected_sha], "Unexpected validation output: {}".format(validation)

            if rotate:
                final_tags = encode.tags(output)
                assert final_tags.get("Keys:CreationDate") == "2026:11:21 18:30:00+05:30", final_tags
                assert final_tags.get("Keys:Make") == "Apple", final_tags
                assert final_tags.get("VideoKeys:LensModel") == "iPhone 15 Pro back triple camera 6.765mm f/1.78", final_tags

            print("SMOKE PASS {} ({})".format(mode, suffix), flush=True)

        # Synthetic 3-second Dolby Vision Profile 8.4 (iPhone HLG HDR + RPU) end-to-end test.
        # 72 frames @ 24fps with keyint=60 guarantees >= 2 closed-GOP IDR sync samples in stss.
        dv_cfg = root / "dv84.json"
        dv_cfg.write_text('{"cm_version":"V40","length":72,"level6":{"max_display_mastering_luminance":1000,"min_display_mastering_luminance":1,"max_content_light_level":1000,"max_frame_average_light_level":400}}', encoding="ascii")
        dv_rpu = root / "dv84.rpu.bin"
        subprocess.run(["dovi_tool", "-m", "4", "generate", "-j", str(dv_cfg), "-o", str(dv_rpu)], check=True)
        assert len(encode.split_rpu_nalus(dv_rpu.read_bytes())) == 72
        dv_base = root / "dv-base.hevc"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=24:duration=3",
            "-vf", "format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc",
            "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
            "-color_primaries", "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc",
            "-f", "hevc", str(dv_base),
        ], check=True)
        dv_hevc = root / "dv-input.hevc"
        subprocess.run(["dovi_tool", "inject-rpu", "-i", str(dv_base), "--rpu-in", str(dv_rpu), "-o", str(dv_hevc)], check=True)
        dv_audio = root / "dv-audio.m4a"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:a", "aac", str(dv_audio),
        ], check=True)
        dv_input = root / "in-dv84.mov"
        subprocess.run([
            "MP4Box", "-add", "{}:fps=24:dvp=8.4".format(dv_hevc),
            "-add", str(dv_audio), "-brand", "qt  ", "-new", str(dv_input),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Attach Apple TN3145 16-byte 'amve' box + QuickTime 4-byte 0x00000000 stsd
        # terminator (matching genuine iPhone .MOV layout) to input.
        amve_box = struct.pack(">I4sIHH", 16, b"amve", 3140000, 15635, 16450)
        encode.restore_hdr_sample_boxes(dv_input, {b"amve": amve_box + b"\x00\x00\x00\x00"}, force_hvc1=True)
        assert encode.extract_hdr_sample_boxes(dv_input).get(b"amve") == amve_box

        dv_output = root / "out-dv84.mov"
        encode.encode(dv_input, dv_output, "22")
        dv_validation = dv_output.with_suffix(".validation").read_text(encoding="ascii").split()
        assert dv_validation == ["hlg", hashlib.sha256(dv_output.read_bytes()).hexdigest()], dv_validation
        dv_video = encode.single_video(encode.probe(dv_output))
        assert dv_video.get("codec_tag_string") == "hvc1", dv_video.get("codec_tag_string")
        assert encode.extract_hdr_sample_boxes(dv_output).get(b"amve") == amve_box
        assert encode.has_dolby_vision(dv_output, dv_video)
        assert encode.sync_keyframe_count(dv_output) >= 2
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
            "-ss", "2.5", "-i", str(dv_output), "-frames:v", "5", "-f", "null", "-",
        ], check=True)
        print("SMOKE PASS dovi-8.4 (.mov, hvc1 + amve + closed-GOP seekable)", flush=True)


if __name__ == "__main__":
    run_smoke_tests()
