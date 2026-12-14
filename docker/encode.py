import bisect
import hashlib
import json
import re
import subprocess
import sys
import struct
import tempfile
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path


class SkipSource(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, capture=False):
    # Keep stderr off the pipe (ffmpeg can emit a lot) and retain a bounded diagnostic.
    with tempfile.TemporaryFile() as diagnostic:
        try:
            return subprocess.run(args, check=True, text=True, encoding="utf-8",
                                  errors="replace", stderr=diagnostic,
                                  stdout=subprocess.PIPE if capture else None).stdout
        except subprocess.CalledProcessError as error:
            diagnostic.seek(0, 2)
            diagnostic.seek(max(0, diagnostic.tell() - 4096))
            detail = diagnostic.read().decode("utf-8", errors="replace")
            detail = re.sub(r"https?://[^\s]+", "[URL]", detail)
            detail = re.sub(r"/tmp/[^\s:]+", "[file]", detail)
            detail = " | ".join(detail.strip().splitlines()[-8:])
            raise ValueError("{} exited with code {}: {}".format(
                args[0], error.returncode, detail or "no diagnostic output")) from error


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


def has_dolby_vision(path, video):
    dolby_tags = ("dvh1", "dvhe", "dva1", "dvav", "dav1")
    if video.get("codec_tag_string") in dolby_tags:
        return True
    if any("dovi" in item.get("side_data_type", "").lower()
           or "dolby vision" in item.get("side_data_type", "").lower()
           for item in video.get("side_data_list", [])):
        return True
    if video.get("codec_name") in ("hevc", "h264", "av1"):
        trace = subprocess.run(
            ["ffprobe", "-v", "trace", "-show_entries", "format=format_name", str(path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        ).stderr
        if re.search(r"type:'(?:dvcC|dvvC|dvwC)'", trace):
            return True
    return False


def color_mode(path, video):
    transfer = video.get("color_transfer")
    if transfer in ("smpte2084", "arib-std-b67"):
        if video.get("color_primaries") != "bt2020":
            raise SkipSource("Unsupported HDR color signaling; keeping the original")
        return "pq" if transfer == "smpte2084" else "hlg"

    if transfer in (None, "unknown", "unspecified"):
        # Only skip Dolby Vision streams that lack an HLG/PQ base layer (e.g. Profile 5 IPTPQc2),
        # since re-encoding those without a Dolby Vision pipeline corrupts colors.
        if has_dolby_vision(path, video):
            raise SkipSource("Dolby Vision without an HLG/PQ base layer is not supported; keeping the original")
        return "sdr"

    if transfer not in ("bt709", "smpte170m", "bt470m", "gamma22", "gamma28",
                        "smpte240m", "iec61966-2-1", "iec61966-2-4", "bt1361e",
                        "bt2020-10", "bt2020-12"):
        raise SkipSource("Unsupported transfer characteristic; keeping the original")
    return "sdr"


def mebx(info):
    return [stream for stream in info["streams"] if stream.get("codec_tag_string") == "mebx"]


def metadata_track_ids(path):
    # Older Ubuntu ffprobe omits MOV track IDs. Read the actual tkhd IDs instead
    # of guessing index + 1; IDs need not be sequential. Walk boxes without loading mdat.
    with path.open("rb") as file:
        def boxes(start, end):
            position = start
            while position < end:
                require(end - position >= 8, "Truncated ISO media box")
                file.seek(position)
                size, kind = struct.unpack(">I4s", file.read(8))
                header = 8
                if size == 1:
                    require(end - position >= 16, "Truncated extended ISO media box")
                    size = struct.unpack(">Q", file.read(8))[0]
                    header = 16
                elif size == 0:
                    size = end - position
                require(header <= size <= end - position, "Invalid ISO media box size")
                yield kind, position + header, position + size
                position += size

        def children(start, end, kind):
            return [(a, b) for tag, a, b in boxes(start, end) if tag == kind]

        ids = []
        for moov_start, moov_end in children(0, path.stat().st_size, b"moov"):
            for start, end in children(moov_start, moov_end, b"trak"):
                headers = children(start, end, b"tkhd")
                metadata = False
                for mdia in children(start, end, b"mdia"):
                    for minf in children(*mdia, b"minf"):
                        for stbl in children(*minf, b"stbl"):
                            for a, b in children(*stbl, b"stsd"):
                                require(b - a >= 8, "Truncated sample description")
                                metadata = any(tag == b"mebx" for tag, _, _ in boxes(a + 8, b))
                if metadata:
                    require(len(headers) == 1, "Metadata track has no unique track header")
                    a, b = headers[0]
                    file.seek(a)
                    version = file.read(1)
                    require(version in (b"\x00", b"\x01"), "Unsupported track header version")
                    offset = 12 if version == b"\x00" else 20
                    require(b - a >= offset + 4, "Truncated track header")
                    file.seek(a + offset)
                    track_id = struct.unpack(">I", file.read(4))[0]
                    require(track_id > 0 and track_id not in ids, "Invalid metadata track ID")
                    ids.append(track_id)
        return ids


def track_signature(path, stream):
    # Capture sample payload hashes and timing in seconds so we can verify sync
    # with a small rounding tolerance without failing on MP4Box extradata or
    # timescale re-serialization.
    info = json.loads(run("ffprobe", "-v", "error", "-select_streams", str(stream["index"]),
                          "-show_packets", "-show_entries", "packet=pts,dts,duration,data_hash",
                          "-show_data_hash", "sha256", "-of", "json", str(path), capture=True))
    time_base = Fraction(stream["time_base"])
    packets = []
    for packet in info.get("packets", []):
        data_hash = packet.get("data_hash")
        timestamp = packet.get("pts", packet.get("dts"))
        require(data_hash and timestamp is not None, "Apple timed metadata sample is incomplete")
        packets.append((
            data_hash,
            float(int(timestamp) * time_base),
            float(int(packet.get("duration", 0)) * time_base),
        ))
    require(packets, "Apple timed metadata track has no readable samples")
    return packets


def verify_metadata_tracks(expected_tracks, actual_tracks, tolerance=0.1):
    require(len(expected_tracks) == len(actual_tracks), "Apple timed metadata track count changed")
    remaining = list(actual_tracks)
    for expected in expected_tracks:
        matched = None
        for index, actual in enumerate(remaining):
            if len(expected) != len(actual):
                continue
            if all(
                exp_hash == act_hash
                and abs(exp_pts - act_pts) <= tolerance
                and abs(exp_dur - act_dur) <= tolerance
                for (exp_hash, exp_pts, exp_dur), (act_hash, act_pts, act_dur) in zip(expected, actual)
            ):
                matched = index
                break
        require(matched is not None, "Apple timed metadata was lost or shifted")
        remaining.pop(matched)


ESSENTIAL_TAGS = (
    "Keys:CreationDate",
    "QuickTime:CreateDate",
    "Keys:GPSCoordinates",
    "UserData:GPSCoordinates",
    "ItemList:GPSCoordinates",
    "Keys:Make",
    "Keys:Model",
    "VideoKeys:LensModel",
    "UserData:Make",
    "UserData:Model",
)


def tags(path):
    values, = json.loads(run("exiftool", "-j", "-G1", "-n", "-Keys:all", "-VideoKeys:all",
                             "-ItemList:all", "-UserData:all", "-QuickTime:CreateDate", "-Comment",
                             str(path), capture=True))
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


def validate(source, result, output_info, original_tags, marker, expect_dovi=False):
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
    codec_tag = encoded.get("codec_tag_string")
    require(codec_tag in ("hvc1", "dvh1"),
            "Unsupported Apple HEVC codec tag: {}".format(codec_tag))
    # FFmpeg bakes the source's display rotation into the encoded pixels.
    rotated = orientation(video) in (90, 270)
    dimensions = (video["width"], video["height"])
    require((encoded["width"], encoded["height"]) == (dimensions[::-1] if rotated else dimensions)
            and orientation(encoded) == 0, "Displayed dimensions or orientation changed")
    for key in ("color_primaries", "color_transfer", "color_space", "color_range"):
        value = video.get(key)
        if value not in (None, "unknown", "unspecified"):
            require(value == encoded.get(key), "Video {} changed".format(key))
    if expect_dovi:
        require(has_dolby_vision(result, encoded), "Dolby Vision metadata was lost")
    source_aspect = pixel_aspect(video)
    require((1 / source_aspect if rotated else source_aspect) == pixel_aspect(encoded),
            "Display aspect ratio changed")

    def chapters(info):
        return [(Fraction(chapter["start_time"]), Fraction(chapter["end_time"]), chapter.get("tags"))
                for chapter in info.get("chapters", [])]
    require(chapters(source) == chapters(output_info), "Chapters changed")

    final_tags = tags(result)
    for key in ESSENTIAL_TAGS:
        if key in original_tags:
            require(final_tags.get(key) == original_tags[key], "Metadata changed: {}".format(key))
    require(any(key.endswith(":Comment") and value == marker for key, value in final_tags.items()),
            "Compression marker missing from the finished file")
    run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
        "-i", str(result), "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-")


def extract_dovi_rpu(input_path, rpu_path):
    annexb = rpu_path.with_suffix(".hevc")
    try:
        run("ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(input_path),
            "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", str(annexb))
        run("dovi_tool", "extract-rpu", str(annexb), "-o", str(rpu_path))
    finally:
        if annexb.exists():
            annexb.unlink()
    require(rpu_path.exists() and rpu_path.stat().st_size > 0, "Failed to extract Dolby Vision RPU")


def packet_timestamps(path):
    info = json.loads(run("ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_streams", "-show_packets", "-show_entries", "stream=time_base:packet=pts,dts",
                          "-of", "json", str(path), capture=True))
    time_base = Fraction(info["streams"][0]["time_base"])
    pts = [float(int(pkt.get("pts", pkt.get("dts", 0))) * time_base) for pkt in info.get("packets", [])]
    pts.sort()
    return pts


def split_rpu_nalus(data):
    # Standalone dovi_tool RPU.bin files prefix each RBSP-escaped RPU with 00 00 00 01 19.
    prefix = b"\x00\x00\x00\x01\x19"
    if not data.startswith(prefix):
        return []
    return [prefix + chunk for chunk in data.split(prefix)[1:]]


def align_dovi_rpus(input_path, encoded_path, rpu_path):
    # FFmpeg converts VFR inputs (iPhone Auto FPS) to CFR, which can change frame count.
    # Resample display-ordered RPUs by nearest timestamp so every encoded frame gets an RPU.
    src_pts = packet_timestamps(input_path)
    enc_pts = packet_timestamps(encoded_path)
    if not enc_pts or len(src_pts) == len(enc_pts):
        return
    nalus = split_rpu_nalus(rpu_path.read_bytes())
    require(nalus, "No Dolby Vision RPU units found")
    if len(src_pts) != len(nalus):
        src_pts = [i * (enc_pts[-1] / max(1, len(nalus) - 1)) for i in range(len(nalus))]

    aligned = []
    for timestamp in enc_pts:
        pos = bisect.bisect_left(src_pts, timestamp)
        if pos <= 0:
            nearest = 0
        elif pos >= len(src_pts):
            nearest = len(src_pts) - 1
        else:
            nearest = pos if abs(src_pts[pos] - timestamp) < abs(timestamp - src_pts[pos - 1]) else pos - 1
        aligned.append(nalus[nearest])
    rpu_path.write_bytes(b"".join(aligned))


def sync_keyframe_count(path):
    info = json.loads(run("ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_packets", "-show_entries", "packet=flags",
                          "-of", "json", str(path), capture=True))
    return sum(1 for packet in info.get("packets", []) if "K" in packet.get("flags", ""))


def verify_seekable_keyframes(path, duration):
    keyframes = sync_keyframe_count(path)
    min_keyframes = 2 if duration >= 3.0 else 1
    require(keyframes >= min_keyframes,
            "Output video lacks seekable IDR keyframes (found {} in {:.1f}s)".format(keyframes, duration))


def inject_dovi_rpu(encoded_path, rpu_path, dv_hevc_path):
    annexb = dv_hevc_path.with_name("encoded.hevc")
    try:
        run("ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(encoded_path),
            "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", str(annexb))
        run("dovi_tool", "inject-rpu", "-i", str(annexb), "--rpu-in", str(rpu_path), "-o", str(dv_hevc_path))
    finally:
        if annexb.exists():
            annexb.unlink()
    require(dv_hevc_path.exists() and dv_hevc_path.stat().st_size > 0, "Failed to inject Dolby Vision RPU")


def encode(input_path, output_path, crf):
    source = probe(input_path)
    video = single_video(source)
    mode = color_mode(input_path, video)
    dovi = mode in ("hlg", "pq") and video.get("codec_name") == "hevc" and has_dolby_vision(input_path, video)
    orientation(video)
    tracks = mebx(source)
    require(all(stream["codec_type"] in ("video", "audio") or stream in tracks
                for stream in source["streams"]), "Source has tracks this encoder cannot preserve")
    track_ids = metadata_track_ids(input_path) if tracks else []
    require(len(track_ids) == len(tracks), "Could not identify every Apple metadata track")
    original_tags = tags(input_path)
    print("Color mode: {}; Dolby Vision: {}; Apple metadata tracks: {}".format(
        mode, dovi, len(tracks)), flush=True)

    options = []
    for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                      ("color_space", "-colorspace"), ("color_range", "-color_range")):
        if video.get(key) not in (None, "unknown", "unspecified"):
            options.extend((flag, video[key]))

    # Closed-GOP IDR keyframes every ~2s ensure MP4Box/QuickTime populate stss sync
    # samples throughout the clip so scrubbing in Apple Photos never freezes video.
    x265_params = ["open-gop=0", "keyint=60", "min-keyint=30"]
    if mode == "pq" and video.get("pix_fmt") in ("yuv420p10le", "yuv420p10be"):
        x265_params.append("hdr-opt=1")
    options.extend(("-x265-params", ":".join(x265_params)))

    rpu_path = output_path.with_suffix(".rpu.bin")
    dv_hevc_path = output_path.with_suffix(".dv.hevc")
    try:
        if dovi:
            print("Extracting Dolby Vision RPU with dovi_tool", flush=True)
            extract_dovi_rpu(input_path, rpu_path)

        run("ffmpeg", "-nostdin", "-v", "warning", "-xerror",
            "-i", str(input_path), "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx265", "-crf", crf, "-preset", "veryfast", "-tag:v", "hvc1",
            "-pix_fmt", "yuv420p10le", *options, "-c:a", "copy",
            "-movflags", "+faststart", str(output_path))

        if dovi:
            print("Injecting Dolby Vision RPU with dovi_tool", flush=True)
            align_dovi_rpus(input_path, output_path, rpu_path)
            inject_dovi_rpu(output_path, rpu_path, dv_hevc_path)
            encoded_info = probe(output_path)
            encoded_video = single_video(encoded_info)
            r_fps = encoded_video.get("r_frame_rate") or "30/1"
            avg_fps = encoded_video.get("avg_frame_rate") or r_fps
            r_rate = Fraction(r_fps) if r_fps not in ("0/0", "0/1") else Fraction(0)
            avg_rate = Fraction(avg_fps) if avg_fps not in ("0/0", "0/1") else r_rate
            fps = r_fps if (0 < r_rate <= 240 and (avg_rate == 0 or abs(r_rate - avg_rate) / avg_rate < 0.05)) else avg_fps
            if fps in ("0/0", "0/1"):
                fps = "30/1"
            dv_profile = "8.4" if mode == "hlg" else "8.1"
            merged = output_path.with_name("merged" + output_path.suffix)
            args = ["MP4Box", "-add", "{}:fps={}:dvp={}".format(dv_hevc_path, fps, dv_profile)]
            for audio_stream in streams(encoded_info, "audio"):
                audio_id = int(audio_stream["id"], 0)
                args.extend(("-add", "{}#{}".format(output_path, audio_id)))
            for track_id in track_ids:
                args.extend(("-add", "{}#{}".format(input_path, track_id)))
            if output_path.suffix.lower() == ".mov":
                args.extend(("-brand", "qt  "))
            run(*args, "-new", str(merged))
            merged.replace(output_path)
        elif tracks:
            print("Restoring Apple timed metadata with MP4Box", flush=True)
            merged = output_path.with_name("merged" + output_path.suffix)
            args = ["MP4Box", "-add", str(output_path)]
            for track_id in track_ids:
                args.extend(("-add", "{}#{}".format(input_path, track_id)))
            if output_path.suffix.lower() == ".mov":
                args.extend(("-brand", "qt  "))
            run(*args, "-new", str(merged))
            merged.replace(output_path)
    finally:
        for temp_file in (rpu_path, dv_hevc_path):
            if temp_file.exists():
                temp_file.unlink()

    run("exiftool", "-overwrite_original", "-TagsFromFile", str(input_path),
        "-Keys:all>Keys:all", "-VideoKeys:all>VideoKeys:all", "-AudioKeys:all>AudioKeys:all",
        "-ItemList:all>ItemList:all", "-UserData:all>UserData:all",
        "-QuickTime:CreateDate", "-QuickTime:ModifyDate",
        "-QuickTime:TrackCreateDate", "-QuickTime:TrackModifyDate",
        "-QuickTime:MediaCreateDate", "-QuickTime:MediaModifyDate",
        str(output_path))
    marker = "cloudcompressor:v1:crf{}:{}".format(
        crf, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    run("exiftool", "-overwrite_original", "-Comment=" + marker, str(output_path))
    final = probe(output_path)
    expected = [track_signature(input_path, track) for track in tracks]
    actual = [track_signature(output_path, track) for track in mebx(final)]
    verify_metadata_tracks(expected, actual)
    validate(source, output_path, final, original_tags, marker, expect_dovi=dovi)
    verify_seekable_keyframes(output_path, float(final["format"]["duration"]))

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
