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


if __name__ == "__main__":
    run_smoke_tests()
