"""Check synthetic fixtures against the recorded Media contract in an offline Go container."""

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageStat
from pillow_heif import register_heif_opener

REFERENCE = Path(__file__).with_name("media_formats_results.json")


def sandbox(work, binary):
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--tmpfs=/tmp",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{work}:/work",
        "--workdir=/work",
        "--entrypoint=" + binary,
    ]


def video_or_voice(image, target, *args):
    # The reference AAC waveform depends on the FFmpeg encoder. Use Media's
    # actual build to generate the fixtures, even when running from macOS.
    command = [*sandbox(target.parent, "ffmpeg"), image] if image else ["ffmpeg"]
    subprocess.run(
        [
            *command,
            "-v",
            "error",
            "-nostdin",
            *args,
            "-fflags",
            "+bitexact",
            target.name,
        ],
        cwd=target.parent,
        check=True,
        timeout=60,
    )
    return target.read_bytes()


def fixtures(image):
    register_heif_opener()

    def encode(target, *args):
        return video_or_voice(image, target, *args)

    def picture(fmt, size=(640, 320), alpha=False, animated=False):
        img = Image.new("RGBA" if alpha else "RGB", size, (0, 0, 0, 0) if alpha else "#80472C")
        draw = ImageDraw.Draw(img)
        w, h = img.size
        draw.rectangle((w // 3, 0, w * 2 // 3, h // 2), fill="#EFD953")
        draw.ellipse((w // 3, h // 4, w * 3 // 4, h), fill="#334C8B")
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = "Synthetic Author"
        kw = (
            {
                "save_all": True,
                "append_images": [img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)],
            }
            if animated
            else {}
        )
        out = io.BytesIO()
        img.save(out, fmt, exif=exif, **kw)
        return out.getvalue()

    jpg = picture("JPEG")
    yield "exif", "photo", "JPG", "image/jpeg", jpg
    yield "resize", "photo", "jpg", "image/jpeg", picture("JPEG", (4200, 2100))
    yield "oversized", "photo", "jpg", "image/jpeg", picture("JPEG", (10001, 5000))
    yield "avatar", "avatar", "jpeg", "image/jpeg", jpg
    for ext, fmt in (
        ("png", "PNG"),
        ("webp", "WEBP"),
        ("heic", "HEIF"),
        ("heif", "HEIF"),
    ):
        yield ext, "photo", ext, "image/" + ext, picture(fmt)
        yield ext + "-alpha", "avatar", ext, "image/" + ext, picture(fmt, alpha=True)
    for ext in ("png", "webp"):
        yield (
            ext + "-animated",
            "photo",
            ext,
            "image/" + ext,
            picture(ext.upper(), animated=True),
        )
    yield "wide", "photo", "png", "image/png", picture("PNG", (16385, 5))
    yield "disguised", "photo", "png", "image/png", jpg
    yield "wrong-mime", "photo", "jpg", "image/webp", jpg
    yield "truncated", "photo", "jpg", "image/jpeg", jpg[: len(jpg) // 2]
    yield "original", "file", "JPG", "image/jpeg", jpg
    yield "empty", "file", "bin", "application/octet-stream", b""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(zipfile.ZipInfo("message.txt"), "hello")
    raw = buf.getvalue()
    yield "zip", "file", "bin", "application/octet-stream", raw
    encrypted = bytearray(raw)
    encrypted[6] |= 1
    encrypted[raw.index(b"PK\x01\x02") + 8] |= 1
    yield "encrypted", "file", "bin", "application/octet-stream", bytes(encrypted)
    over = bytearray(raw)
    offset = raw.index(b"PK\x01\x02") + 24
    over[offset : offset + 4] = (151 << 20).to_bytes(4, "little")
    yield "expanded", "file", "bin", "application/octet-stream", bytes(over)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for label, src in (
            ("webm", "sine=frequency=413:duration=1.5"),
            ("silence", "anullsrc=r=24000:cl=mono:d=1"),
            ("short", "anullsrc=r=24000:cl=mono:d=0.25"),
            ("max-length", "anullsrc=r=24000:cl=mono:d=300"),
            ("long", "anullsrc=r=24000:cl=mono:d=301"),
        ):
            data = encode(base / (label + ".webm"), "-f", "lavfi", "-i", src, "-c:a", "libopus")
            yield label, "voice", "webm", "audio/webm", data
        audio = ["-f", "lavfi", "-i", "sine=frequency=510:duration=1.25"]
        m4a = encode(base / "voice.m4a", *audio, "-c:a", "aac")
        yield "aac", "voice", "m4a", "audio/mp4", m4a
        yield "broken", "voice", "webm", "audio/webm", m4a
        clip = ["-f", "lavfi", "-i", "testsrc2=s=192x128:d=1.25"]
        mov = encode(
            base / "phone.mov",
            *clip,
            *audio,
            "-c:v",
            "libx265",
            "-x265-params",
            "pools=none:log-level=error",
            "-c:a",
            "aac",
        )
        yield "hevc", "video", "mov", "video/quicktime", mov
        yield "voice-video", "voice", "m4a", "audio/mp4", mov
        encode(base / "clip.mp4", *clip, "-c:v", "libx264", "-threads", "2")
        portrait = encode(
            base / "portrait.mp4",
            "-i",
            "clip.mp4",
            "-map_metadata",
            "-1",
            "-metadata:s:v:0",
            "rotate=90",
            "-c",
            "copy",
        )
        yield "portrait", "video", "mp4", "video/mp4", portrait


def generate(work, image):
    expected = {c["id"]: c for c in json.loads(REFERENCE.read_text())["cases"]}
    cases = []
    for label, kind, extension, mime, data in fixtures(image):
        path = work / label
        path.mkdir()
        (path / "input").write_bytes(data)
        case = expected.pop(label)
        if (case["name"], case["kind"], case["mime"]) != ("sample." + extension, kind, mime):
            raise ValueError(f"{label}: different fixture")
        cases.append(
            {
                "id": label,
                "name": case["name"],
                "kind": kind,
                "mime": mime,
                "sha256": hashlib.sha256(data).hexdigest(),
                "expected": case["expected"],
            }
        )
    if expected:
        raise ValueError("Missing tests for " + ", ".join(sorted(expected)))
    (work / "cases.json").write_text(json.dumps(cases))


def check_photo(actual, reference, fmt="JPEG"):
    with Image.open(actual) as img:
        if img.size != reference.size or img.mode != reference.mode or img.format != fmt:
            raise ValueError(f"Unexpected image {img.size} {img.mode} {img.format}")
        if (
            img.getexif()
            or img.info.get("icc_profile")
            or b"Synthetic Author" in actual.read_bytes()
        ):
            raise ValueError("metadata leak")
        max_mean_diff = max(ImageStat.Stat(ImageChops.difference(img, reference)).mean)
        if max_mean_diff > 5:
            raise ValueError(f"mean channel difference {max_mean_diff:.3f} > 5")
        return round(max_mean_diff, 3)


def check_images(case, source, actual, preview):
    # Compare decoded pixels with independent geometry from the synthetic input.
    expected = case["expected"]
    alpha = expected["MIME"] == "image/png"
    size = (expected["Width"], expected["Height"])
    with Image.open(source) as raw:
        upright = ImageOps.exif_transpose(raw).convert("RGBA" if alpha else "RGB")
    pixels = ImageOps.fit(upright, size, method=Image.Resampling.LANCZOS)
    case["channel_error"] = check_photo(actual, pixels, "PNG" if alpha else "JPEG")
    pixels.thumbnail((512, 512), Image.Resampling.LANCZOS)
    white = Image.new("RGB", pixels.size, "white")
    white.paste(pixels, mask=pixels.getchannel("A") if alpha else None)
    case["preview_channel_error"] = check_photo(preview, white)


def inspect_tracks(path):
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,codec_type,width,height,channels,sample_rate",
            "-of",
            "json",
            str(path),
        ],
        timeout=15,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(path),
            "-f",
            "null",
            "-",
        ],
        timeout=30,
        check=True,
    )
    return json.loads(raw)["streams"]


def check_tracks(case, actual, preview):
    tracks = inspect_tracks(actual)
    if case["kind"] == "voice":
        if tracks != [
            {"codec_type": "audio", "codec_name": "aac", "channels": 1, "sample_rate": "24000"}
        ]:
            raise ValueError("Expected mono AAC at 24 kHz")
        return
    codecs = ["h264", "aac"] if case["id"] == "hevc" else ["h264"]
    if [t["codec_name"] for t in tracks] != codecs:
        raise ValueError("Unexpected video tracks")
    dims = (case["expected"]["Width"], case["expected"]["Height"])
    if (tracks[0]["width"], tracks[0]["height"]) != dims:
        raise ValueError("Wrong video dimensions or rotation")
    with Image.open(preview) as poster:
        poster.load()
        w, h = poster.size
        if poster.format != "JPEG" or max(w, h) != 512 or abs(w / h - dims[0] / dims[1]) > 0.01:
            raise ValueError("Unexpected video poster")


def verify(work):
    cases = json.loads((work / "cases.json").read_text())
    for case in cases:
        path = work / case["id"]
        out = json.loads((path / "go.json").read_text())
        try:
            for field, expected in case["expected"].items():
                if field == "Duration" and case["kind"] == "video" and out[field] is not None:
                    if abs(out[field] - expected) <= 1 / 25:
                        continue
                if out[field] != expected:
                    raise ValueError(f"{field}={out[field]!r}, expected {expected!r}")
            if out["Rejected"]:
                continue
            actual = path / Path(out["Content"]).name
            case["size"] = actual.stat().st_size
            has_preview = case["kind"] in ("avatar", "photo", "video")
            if bool(out["Preview"]) != has_preview or not case["size"]:
                raise ValueError("Missing content or unexpected preview")
            preview = path / Path(out["Preview"]).name
            if case["kind"] in ("avatar", "photo"):
                check_images(case, path / "input", actual, preview)
            elif case["kind"] in ("voice", "video"):
                check_tracks(case, actual, preview)
            elif actual.read_bytes() != (path / "input").read_bytes():
                raise ValueError("Different original")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            case["error"] = str(exc)
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--go-image", help="Run the codec checks inside this local worker image")
    mode.add_argument("--test-binary", type=Path, help="Prebuilt Go formats test in Compose dev")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    image = arch = None
    if args.go_image:
        image, arch = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}} {{.Architecture}}", args.go_image],
            text=True,
        ).split()
    with tempfile.TemporaryDirectory(prefix="sc-media-formats-") as work:
        generate(Path(work), image)
        if args.test_binary:
            command = [args.test_binary]
            corpus = work
        else:
            subprocess.run(
                [
                    "go",
                    "test",
                    "-mod=readonly",
                    "-c",
                    "-o",
                    work + "/formats.test",
                    "./internal/formats",
                ],
                cwd=Path(__file__).resolve().parents[2] / "backend/media-go",
                env=dict(os.environ, GOOS="linux", GOARCH=arch, CGO_ENABLED="0"),
                check=True,
            )
            command = [
                *sandbox(work, "/work/formats.test"),
                "-e",
                "SIMPLECHAT_FORMAT_CORPUS",
                image,
            ]
            corpus = "/work"
        subprocess.run(
            [*command, "-test.run=^TestCorpus$"],
            env=dict(os.environ, SIMPLECHAT_FORMAT_CORPUS=corpus),
            check=True,
            timeout=240,
        )
        report = verify(Path(work))
    errors = [case for case in report if case.get("error")]
    if args.output:
        result = {
            "image": image,
            "arch": arch,
            "passed": len(report) - len(errors),
            "cases": report,
        }
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    for case in errors:
        print(case["id"], case["error"], file=sys.stderr)
    print(f"Media format checks: {len(report) - len(errors)}/{len(report)} passed")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
