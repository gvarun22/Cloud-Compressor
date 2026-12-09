import hashlib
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

        # Synthetic Dolby Vision Profile 8.4 (iPhone HLG HDR + RPU) end-to-end test.
        dv_cfg = root / "dv84.json"
        dv_cfg.write_text('{"cm_version":"V40","length":24,"level6":{"max_display_mastering_luminance":1000,"min_display_mastering_luminance":1,"max_content_light_level":1000,"max_frame_average_light_level":400}}', encoding="ascii")
        dv_rpu = root / "dv84.rpu.bin"
        subprocess.run(["dovi_tool", "-m", "4", "generate", "-j", str(dv_cfg), "-o", str(dv_rpu)], check=True)
        dv_base = root / "dv-base.hevc"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=24:duration=1",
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
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", str(dv_audio),
        ], check=True)
        dv_input = root / "in-dv84.mov"
        subprocess.run([
            "MP4Box", "-add", "{}:fps=24:dvp=8.4".format(dv_hevc),
            "-add", str(dv_audio), "-brand", "qt  ", "-new", str(dv_input),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dv_output = root / "out-dv84.mov"
        encode.encode(dv_input, dv_output, "22")
        dv_validation = dv_output.with_suffix(".validation").read_text(encoding="ascii").split()
        assert dv_validation == ["hlg", hashlib.sha256(dv_output.read_bytes()).hexdigest()], dv_validation
        assert encode.has_dolby_vision(dv_output, encode.single_video(encode.probe(dv_output)))
        print("SMOKE PASS dovi-8.4 (.mov)", flush=True)


if __name__ == "__main__":
    run_smoke_tests()
