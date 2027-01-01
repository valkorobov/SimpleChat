"""Prepare the first 12 public Golos test clips in each condition through SimpleChat Media."""

import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from simplechat.media.infrastructure.voice import voice

REVISION = "931f5c412a8045e0b03b9e5584072f0810c41dcc"
SERVER = "https://datasets-server.huggingface.co"


def fetch(url, path):
    command = [
        "curl",
        "-fsSL",
        "--retry",
        "2",
        "--max-filesize",
        "2097152",
        "--max-time",
        "25",
        url,
        "-o",
        str(path),
    ]
    if subprocess.run(command, check=False).returncode:
        # Keep signed dataset URLs out of error reports.
        raise RuntimeError(f"Could not retrieve {path.name}")


def prepare(directory, dest, group):
    meta = directory / "rows.json"
    fetch(f"{SERVER}/first-rows?dataset=Sh1man%2Fgolos_opus&config={group}&split=test", meta)
    rows = json.loads(meta.read_text())["rows"]
    result = {}
    for i in range(12):
        row = rows[i]["row"]
        name = f"{group}-{i:02}"
        src = row["opus"][0]["src"]
        prefix = f"{SERVER}/assets/Sh1man/golos_opus/--/{REVISION}/--/{group}/test/{i}/opus/"
        if rows[i]["row_idx"] != i or not src.startswith(prefix):
            raise ValueError(f"Check the dataset version for {name}")
        audio = directory / (name + ".ogg")
        fetch(src, audio)
        webm = i % 2 == 0
        upload = directory / (name + (".webm" if webm else ".m4a"))
        codec = ["-c:a", "copy"] if webm else ["-c:a", "aac", "-b:a", "64k"]
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-y",
                "-protocol_whitelist",
                "file",
                "-f",
                "ogg",
                "-i",
                audio,
                "-map",
                "0:a:0",
                *codec,
                upload,
            ],
            check=True,
        )
        asset = voice(upload.read_bytes(), "audio/webm" if webm else "audio/mp4")
        (dest / (name + ".m4a")).write_bytes(asset.content)
        result[name] = row["json"]["text"]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder
    folder.mkdir(parents=True, exist_ok=True)
    reference = {}
    with TemporaryDirectory() as temp:
        for group in ("crowd", "farfield"):
            reference.update(prepare(Path(temp), folder, group))
    (folder / "golos-reference.json").write_text(json.dumps(reference, ensure_ascii=False) + "\n")
