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


HDR_SAMPLE_BOXES = (b"amve", b"mdcv", b"clli")


def iter_boxes_bytes(buf, start, end):
    position = start
    while position < end:
        require(end - position >= 8, "Truncated ISO media box")
        size, kind = struct.unpack_from(">I4s", buf, position)
        header = 8
        if size == 1:
            require(end - position >= 16, "Truncated extended ISO media box")
            size = struct.unpack_from(">Q", buf, position + 8)[0]
            header = 16
        elif size == 0:
            size = end - position
        require(header <= size <= end - position, "Invalid ISO media box size")
        yield kind, position, position + header, position + size
        position += size


def parse_vse_extensions(buf, start, end):
    # Apple QuickTime video sample descriptions ('stsd') may end with an optional
    # 4-byte 0x00000000 terminator after the extension atoms, unlike ISOBMFF.
    boxes = []
    position = start
    while position < end:
        remaining = end - position
        if remaining % 4 == 0 and bytes(buf[position:end]) == b"\x00" * remaining:
            return boxes, bytes(buf[position:end])
        require(remaining >= 8, "Truncated video sample description extension")
        size, kind = struct.unpack_from(">I4s", buf, position)
        header = 8
        if size == 1:
            require(remaining >= 16, "Truncated extended video sample description extension")
            size = struct.unpack_from(">Q", buf, position + 8)[0]
            header = 16
        require(header <= size <= remaining, "Invalid video sample description extension size")
        boxes.append((kind, position, position + header, position + size))
        position += size
    return boxes, b""


def extract_hdr_sample_boxes(path):
    # Extract Apple/ISOBMFF HDR VisualSampleEntry extension boxes ('amve', 'mdcv', 'clli')
    # without reading mdat into memory (Apple TN3145).
    found = {}
    file_size = path.stat().st_size
    with path.open("rb") as file:
        position = 0
        while position < file_size:
            require(file_size - position >= 8, "Truncated ISO media box")
            file.seek(position)
            size, kind = struct.unpack(">I4s", file.read(8))
            header = 8
            if size == 1:
                require(file_size - position >= 16, "Truncated extended ISO media box")
                size = struct.unpack(">Q", file.read(8))[0]
                header = 16
            elif size == 0:
                size = file_size - position
            require(header <= size <= file_size - position, "Invalid ISO media box size")
            if kind == b"moov":
                file.seek(position + header)
                moov = file.read(size - header)
                for t_kind, _, t_pay, t_end in iter_boxes_bytes(moov, 0, len(moov)):
                    if t_kind != b"trak":
                        continue
                    for m_kind, _, m_pay, m_end in iter_boxes_bytes(moov, t_pay, t_end):
                        if m_kind != b"mdia":
                            continue
                        for i_kind, _, i_pay, i_end in iter_boxes_bytes(moov, m_pay, m_end):
                            if i_kind != b"minf":
                                continue
                            minf_children = list(iter_boxes_bytes(moov, i_pay, i_end))
                            if not any(c[0] == b"vmhd" for c in minf_children):
                                continue
                            for s_kind, _, s_pay, s_end in minf_children:
                                if s_kind != b"stbl":
                                    continue
                                for d_kind, _, d_pay, d_end in iter_boxes_bytes(moov, s_pay, s_end):
                                    if d_kind != b"stsd" or d_end - d_pay < 16:
                                        continue
                                    entry_count = struct.unpack_from(">I", moov, d_pay + 4)[0]
                                    if entry_count < 1:
                                        continue
                                    for _, _, vse_pay, vse_end in iter_boxes_bytes(moov, d_pay + 8, d_end):
                                        if vse_end - vse_pay < 78:
                                            break
                                        ext_boxes, _ = parse_vse_extensions(moov, vse_pay + 78, vse_end)
                                        for c_kind, c_start, _, c_end in ext_boxes:
                                            if c_kind in HDR_SAMPLE_BOXES and c_kind not in found:
                                                found[c_kind] = bytes(moov[c_start:c_end])
                                        break
            position += size
    return found


def restore_hdr_sample_boxes(path, hdr_boxes, force_hvc1=False):
    if not hdr_boxes and not force_hvc1:
        return
    file_size = path.stat().st_size
    moov_loc = None
    with path.open("rb") as file:
        position = 0
        while position < file_size:
            require(file_size - position >= 8, "Truncated ISO media box")
            file.seek(position)
            size, kind = struct.unpack(">I4s", file.read(8))
            header = 8
            if size == 1:
                require(file_size - position >= 16, "Truncated extended ISO media box")
                size = struct.unpack(">Q", file.read(8))[0]
                header = 16
            elif size == 0:
                size = file_size - position
            require(header <= size <= file_size - position, "Invalid ISO media box size")
            if kind == b"moov":
                require(moov_loc is None, "Multiple moov boxes are not supported")
                file.seek(position)
                old_moov = file.read(size)
                moov_loc = (position, header, position + size, old_moov)
            position += size

    require(moov_loc is not None, "Missing moov box in output file")
    moov_start, moov_header, moov_end, old_moov = moov_loc

    def pack_box(kind, payload):
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    def rebuild_stsd(payload):
        require(len(payload) >= 16, "Truncated video stsd box")
        entries_out = bytearray()
        first = True
        for vse_kind, vse_start, vse_pay, vse_end in iter_boxes_bytes(payload, 8, len(payload)):
            if first and vse_end - vse_pay >= 78:
                first = False
                new_kind = b"hvc1" if (force_hvc1 and vse_kind == b"dvh1") else vse_kind
                ext_boxes, terminator = parse_vse_extensions(payload, vse_pay + 78, vse_end)
                existing = {c_kind for c_kind, _, _, _ in ext_boxes}
                extra = b"".join(hdr_boxes[tag] for tag in HDR_SAMPLE_BOXES
                                 if tag in hdr_boxes and tag not in existing)
                ext_end = vse_end - len(terminator)
                entries_out.extend(pack_box(new_kind, payload[vse_pay:ext_end] + extra + terminator))
            else:
                entries_out.extend(payload[vse_start:vse_end])
        return payload[:8] + bytes(entries_out)

    def rebuild_container(buf, start, end, path_tags):
        out = bytearray()
        children = list(iter_boxes_bytes(buf, start, end))
        is_video_minf = path_tags == (b"moov", b"trak", b"mdia", b"minf") and any(
            c[0] == b"vmhd" for c in children
        )
        for kind, b_start, b_pay, b_end in children:
            if path_tags == (b"moov",) and kind == b"trak":
                out.extend(pack_box(kind, rebuild_container(buf, b_pay, b_end, path_tags + (kind,))))
            elif path_tags == (b"moov", b"trak") and kind == b"mdia":
                out.extend(pack_box(kind, rebuild_container(buf, b_pay, b_end, path_tags + (kind,))))
            elif path_tags == (b"moov", b"trak", b"mdia") and kind == b"minf":
                out.extend(pack_box(kind, rebuild_container(buf, b_pay, b_end, path_tags + (kind,))))
            elif is_video_minf and kind == b"stbl":
                stbl_out = bytearray()
                for s_kind, s_start, s_pay, s_end in iter_boxes_bytes(buf, b_pay, b_end):
                    if s_kind == b"stsd":
                        stbl_out.extend(pack_box(s_kind, rebuild_stsd(buf[s_pay:s_end])))
                    else:
                        stbl_out.extend(buf[s_start:s_end])
                out.extend(pack_box(kind, bytes(stbl_out)))
            else:
                out.extend(buf[b_start:b_end])
        return bytes(out)

    rebuilt_payload = rebuild_container(old_moov, moov_header, len(old_moov), (b"moov",))
    new_moov = bytearray(pack_box(b"moov", rebuilt_payload))
    delta = len(new_moov) - len(old_moov)
    if delta == 0 and bytes(new_moov) == old_moov:
        return

    if delta != 0:
        def shift_chunk_offsets(buf, start, end):
            for kind, _, b_pay, b_end in iter_boxes_bytes(buf, start, end):
                if kind in (b"trak", b"mdia", b"minf", b"stbl"):
                    shift_chunk_offsets(buf, b_pay, b_end)
                elif kind == b"stco":
                    require(b_end - b_pay >= 8, "Truncated stco box")
                    count = struct.unpack_from(">I", buf, b_pay + 4)[0]
                    require(b_end - b_pay >= 8 + count * 4, "Truncated stco entries")
                    for idx in range(count):
                        pos = b_pay + 8 + idx * 4
                        val = struct.unpack_from(">I", buf, pos)[0]
                        if val > moov_start:
                            updated = val + delta
                            require(0 <= updated <= 0xFFFFFFFF, "32-bit stco overflow after moov update")
                            struct.pack_into(">I", buf, pos, updated)
                elif kind == b"co64":
                    require(b_end - b_pay >= 8, "Truncated co64 box")
                    count = struct.unpack_from(">I", buf, b_pay + 4)[0]
                    require(b_end - b_pay >= 8 + count * 8, "Truncated co64 entries")
                    for idx in range(count):
                        pos = b_pay + 8 + idx * 8
                        val = struct.unpack_from(">Q", buf, pos)[0]
                        if val > moov_start:
                            updated = val + delta
                            require(updated >= 0, "Invalid co64 offset after moov update")
                            struct.pack_into(">Q", buf, pos, updated)

        shift_chunk_offsets(new_moov, 8, len(new_moov))

    patched = path.with_name("patched" + path.suffix)
    with path.open("rb") as src, patched.open("wb") as dst:
        remaining = moov_start
        while remaining > 0:
            chunk = src.read(min(1024 * 1024, remaining))
            require(chunk, "Unexpected EOF before moov")
            dst.write(chunk)
            remaining -= len(chunk)
        dst.write(new_moov)
        src.seek(moov_end)
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            dst.write(chunk)
    patched.replace(path)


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


def validate(source, result, output_info, original_tags, marker, expect_dovi=False, expected_hdr_boxes=None):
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
        if video.get("color_transfer") == "arib-std-b67":
            require(codec_tag == "hvc1", "Dolby Vision Profile 8.4 requires hvc1 sample entry")
    if expected_hdr_boxes:
        actual_hdr_boxes = extract_hdr_sample_boxes(result)
        for box_tag, raw_box in expected_hdr_boxes.items():
            require(actual_hdr_boxes.get(box_tag) == raw_box,
                    "HDR sample box {} was lost or changed".format(box_tag.decode("ascii")))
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
    hdr_boxes = extract_hdr_sample_boxes(input_path) if mode in ("hlg", "pq") else {}
    original_tags = tags(input_path)
    print("Color mode: {}; Dolby Vision: {}; Apple metadata tracks: {}; HDR sample boxes: {}".format(
        mode, dovi, len(tracks), [k.decode("ascii") for k in hdr_boxes]), flush=True)

    options = []
    for key, flag in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                      ("color_space", "-colorspace"), ("color_range", "-color_range")):
        if video.get(key) not in (None, "unknown", "unspecified"):
            options.extend((flag, video[key]))

    # Closed-GOP IDR keyframes every ~2s ensure MP4Box/QuickTime populate stss sync
    # samples throughout the clip; aq-mode=3 biases bits to dark/shadow regions (e.g.
    # face shadows) and psy-rd=1.0 prevents harsh skin micro-contrast exaggeration.
    x265_params = ["open-gop=0", "keyint=60", "min-keyint=30", "aq-mode=3", "psy-rd=1.0"]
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
    restore_hdr_sample_boxes(output_path, hdr_boxes, force_hvc1=(dovi and mode == "hlg"))
    final = probe(output_path)
    expected = [track_signature(input_path, track) for track in tracks]
    actual = [track_signature(output_path, track) for track in mebx(final)]
    verify_metadata_tracks(expected, actual)
    validate(source, output_path, final, original_tags, marker,
             expect_dovi=dovi, expected_hdr_boxes=hdr_boxes)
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
