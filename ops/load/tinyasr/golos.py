"""Prepare the first 12 public Golos test clips in each condition through SimpleChat Media."""

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

MEDIA = Path(__file__).resolve().parents[3] / "backend/media-go"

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


def normalize(directory, dest, cases):
    # Reuse the Go format harness. No worker credentials, network or application data.
    (directory / "cases.json").write_text(json.dumps(cases))
    subprocess.run(
        ["go", "test", "-count=1", "-run", "^TestCorpus$", "./internal/formats"],
        cwd=MEDIA,
        env={**os.environ, "SIMPLECHAT_FORMAT_CORPUS": str(directory.resolve())},
        check=True,
    )
    for sample in cases:
        name = sample["id"]
        result = json.loads((directory / name / "go.json").read_text())
        if result["Rejected"] or result["MIME"] != "audio/mp4":
            raise ValueError(f"Media rejected {name}")
        shutil.copyfile(directory / name / "voice.m4a", dest / (name + ".m4a"))


def prepare(directory, cases, group):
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
        (directory / name).mkdir()
        upload.replace(directory / name / "input")
        cases.append(
            {
                "id": name,
                "kind": "voice",
                "name": upload.name,
                "mime": "audio/webm" if webm else "audio/mp4",
            }
        )
        result[name] = row["json"]["text"]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder
    folder.mkdir(parents=True, exist_ok=True)
    reference = {}
    with TemporaryDirectory() as temp:
        cases = []
        for group in ("crowd", "farfield"):
            reference.update(prepare(Path(temp), cases, group))
        normalize(Path(temp), folder, cases)
    (folder / "golos-reference.json").write_text(json.dumps(reference, ensure_ascii=False) + "\n")
