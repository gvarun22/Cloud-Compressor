import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path


class SkipSource(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, capture=False):
    try:
        return subprocess.run(args, check=True, text=True, encoding="utf-8",
                              errors="replace", stdout=subprocess.PIPE if capture else None).stdout
    except subprocess.CalledProcessError as error:
        raise ValueError("{} exited with code {}".format(args[0], error.returncode)) from error


def probe(path):
    return json.loads(run("ffprobe", "-v", "error", "-show_streams", "-show_format",
                          "-show_chapters", "-show_data_hash", "sha256",
                          "-of", "json", str(path), capture=True))


def streams(info, kind):
    return [stream for stream in info["streams"] if stream["codec_type"] == kind]


def single_video(info):
    video = streams(info, "video")
    require(len(video) == 1 and not video[0].get("disposition", {}).get("attached_pic"),
            "Expected exactly one playable video stream")
    return video[0]


def color_mode(path, video):
    # Older ffprobe builds may trace Dolby Vision configuration boxes without
    # exposing them as structured stream side data.
    dolby_tags = ("dvh1", "dvhe", "dva1", "dvav", "dav1")
    if (video["codec_name"] in ("hevc", "h264", "av1") or
            video.get("codec_tag_string") in dolby_tags):
        trace = subprocess.run(
            ["ffprobe", "-v", "trace", "-show_entries", "format=format_name", str(path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        ).stderr
        if (video.get("codec_tag_string") in dolby_tags
                or re.search(r"type:'(?:dvcC|dvvC|dvwC)'", trace)
                or any("dovi" in item.get("side_data_type", "").lower()
                       or "dolby vision" in item.get("side_data_type", "").lower()
                       for item in video.get("side_data_list", []))):
            raise SkipSource("Dolby Vision is not supported; keeping the original")

    transfer = video.get("color_transfer")
    if transfer in ("smpte2084", "arib-std-b67"):
        if video.get("color_primaries") != "bt2020":
            raise SkipSource("Unsupported HDR color signaling; keeping the original")
        return "pq" if transfer == "smpte2084" else "hlg"
    if transfer in (None, "unknown", "unspecified"):
        if (video["codec_name"] in ("hevc", "av1") or video.get("color_primaries") == "bt2020"
                or video.get("pix_fmt") in ("yuv420p10le", "yuv420p10be")):
            raise SkipSource("Ambiguous HDR/SDR signaling; keeping the original")
    elif transfer not in ("bt709", "smpte170m", "bt470m", "gamma22", "gamma28",
                          "smpte240m", "iec61966-2-1", "iec61966-2-4", "bt1361e",
                          "bt2020-10", "bt2020-12"):
        raise SkipSource("Unsupported transfer characteristic; keeping the original")
    return "sdr"


def mebx(info):
    return [stream for stream in info["streams"] if stream.get("codec_tag_string") == "mebx"]


def track_signature(path, stream):
    # Compare sample bytes and timing rather than track IDs, which MP4Box may renumber.
    info = json.loads(run("ffprobe", "-v", "error", "-select_streams", str(stream["index"]),
                          "-show_packets", "-show_entries", "packet=pts,duration,data_hash",
                          "-show_data_hash", "sha256", "-of", "json", str(path), capture=True))
    time_base = Fraction(stream["time_base"])
    packets = [(packet["data_hash"], int(packet["pts"]) * time_base,
                int(packet.get("duration", 0)) * time_base) for packet in info.get("packets", [])]
    require(packets, "Apple timed metadata track has no readable samples")
    return stream.get("extradata_hash", ""), packets


def tags(path):
    values, = json.loads(run("exiftool", "-j", "-G1", "-n", "-Keys:all", "-ItemList:all",
                             "-UserData:all", "-QuickTime:CreateDate", "-Comment", str(path),
                             capture=True))
    require("ExifTool:Error" not in values, "ExifTool could not read metadata")
    return values


def orientation(video):
    matrices = [tuple(int(value) for line in item["displaymatrix"].splitlines() if ":" in line
                      for value in line.split(":", 1)[1].split())
                for item in video.get("side_data_list", []) if "displaymatrix" in item]
    if not matrices:
        angle = int(video.get("tags", {}).get("rotate", 0)) % 360
        require(angle in (0, 90, 180, 270), "Unsupported video orientation")
        return angle
    require(len(matrices) == 1 and len(matrices[0]) == 9, "Unsupported video transform")
    a, b, u, c, d, v, _, _, w = matrices[0]
    angles = {(65536, 0, 0, 65536): 0, (0, 65536, -65536, 0): 90,
              (-65536, 0, 0, -65536): 180, (0, -65536, 65536, 0): 270}
    angle = angles.get((a, b, c, d))
    require(angle is not None and u == v == 0 and w == 1073741824, "Unsupported video transform")
    return angle


def pixel_aspect(video):
    ratio = video.get("sample_aspect_ratio")
    return Fraction(ratio.replace(":", "/")) if ratio not in (None, "N/A", "0:1") else Fraction(1)


def validate(source, result, output_info, original_tags, marker):
    source_audio, output_audio = streams(source, "audio"), streams(output_info, "audio")
    require(len(source_audio) == len(output_audio), "Audio stream count changed")
    for before, after, label in [
        (source["format"], output_info["format"], "container"),
        (single_video(source), single_video(output_info), "video"),
        *((a, b, "audio") for a, b in zip(source_audio, output_audio)),
    ]:
        # Stream duration can be absent in some formats; the container must report it.
        if label != "container" and "duration" not in before:
            continue
        expected, actual = float(before["duration"]), float(after["duration"])
        require(expected > 0 and actual > 0 and abs(expected - actual) <= 0.1,
                "{} duration changed by more than 100 ms".format(label))

    video, encoded = single_video(source), single_video(output_info)
    # FFmpeg bakes the source's display rotation into the encoded pixels.
    rotated = orientation(video) in (90, 270)
    dimensions = (video["width"], video["height"])
    require((encoded["width"], encoded["height"]) == (dimensions[::-1] if rotated else dimensions)
            and orientation(encoded) == 0, "Displayed dimensions or orientation changed")
    for key in ("color_primaries", "color_transfer", "color_space", "color_range"):
        value = video.get(key)
        if value not in (None, "unknown", "unspecified"):
            require(value == encoded.get(key), "Video {} changed".format(key))
    source_aspect = pixel_aspect(video)
    require((1 / source_aspect if rotated else source_aspect) == pixel_aspect(encoded),
            "Display aspect ratio changed")

    def chapters(info):
        return [(Fraction(chapter["start_time"]), Fraction(chapter["end_time"]), chapter.get("tags"))
                for chapter in info.get("chapters", [])]
    require(chapters(source) == chapters(output_info), "Chapters changed")

    final_tags = tags(result)
    for key, value in original_tags.items():
        if key != "SourceFile" and not (key.endswith(":Comment") and
                                        str(value).startswith("cloudcompressor:")):
            require(final_tags.get(key) == value, "Metadata changed: {}".format(key))
    require(any(key.endswith(":Comment") and value == marker for key, value in final_tags.items()),
            "Compression marker missing from the finished file")
    run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
        "-i", str(result), "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-")


def encode(input_path, output_path, crf):
    source = probe(input_path)
    video = single_video(source)
    mode = color_mode(input_path, video)
    orientation(video)
    tracks = mebx(source)
    require(all(stream["codec_type"] in ("video", "audio") or stream in tracks
                for stream in source["streams"]), "Source has tracks this encoder cannot preserve")
    original_tags = tags(input_path)
    print("Color mode: {}; Apple metadata tracks: {}".format(mode, len(tracks)), flush=True)

    options = []
    for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                      ("color_space", "-colorspace"), ("color_range", "-color_range")):
        if video.get(key) not in (None, "unknown", "unspecified"):
            options.extend((flag, video[key]))
    if mode == "pq" and video.get("pix_fmt") in ("yuv420p10le", "yuv420p10be"):
        options.extend(("-x265-params", "hdr-opt=1"))

    run("ffmpeg", "-nostdin", "-v", "warning", "-xerror",
        "-i", str(input_path), "-map", "0:v:0", "-map", "0:a?", "-vsync", "0",
        "-c:v", "libx265", "-crf", crf, "-preset", "veryfast", "-tag:v", "hvc1",
        "-pix_fmt", "yuv420p10le", *options, "-c:a", "copy", str(output_path))
    if tracks:
        print("Restoring Apple timed metadata with MP4Box", flush=True)
        merged = output_path.with_name("merged" + output_path.suffix)
        args = ["MP4Box", "-add", str(output_path)]
        for track in tracks:
            track_id = int(track["id"], 0)
            require(track_id > 0, "Invalid Apple metadata track ID")
            args.extend(("-add", "{}#{}".format(input_path, track_id)))
        run(*args, "-new", str(merged))
        merged.replace(output_path)

    run("exiftool", "-overwrite_original", "-TagsFromFile", str(input_path),
        "-Keys:all", "-ItemList:all", "-UserData:all", "-QuickTime:CreateDate", str(output_path))
    marker = "cloudcompressor:v1:crf{}:{}".format(
        crf, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    run("exiftool", "-overwrite_original", "-Comment=" + marker, str(output_path))
    final = probe(output_path)
    expected = [track_signature(input_path, track) for track in tracks]
    actual = [track_signature(output_path, track) for track in mebx(final)]
    require(sorted(expected) == sorted(actual),
            "Apple timed metadata was lost or changed")
    validate(source, output_path, final, original_tags, marker)

    digest = hashlib.sha256()
    with output_path.open("rb") as encoded:
        for block in iter(lambda: encoded.read(1024 * 1024), b""):
            digest.update(block)
    output_path.with_suffix(".validation").write_text(
        "{} {}\n".format(mode, digest.hexdigest()), encoding="ascii")
    print("Finished output passed validation", flush=True)


if __name__ == "__main__":
    try:
        encode(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
    except SkipSource as error:
        print("Encoder skipped: {}".format(error), file=sys.stderr)
        sys.exit(20)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print("Encoder failed: {}".format(error), file=sys.stderr)
        sys.exit(1)
