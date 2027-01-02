"""Measure Go Media JPEG preparation against the archived inputs without S3, ClamAV or Kafka."""

import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path

from compare_media import check, read, stats, write
from media_workload import photo

# Exclude input transfer. Include the same per-file helper and previews as the worker.
VIPS = """
head -1 /sys/fs/cgroup/cpu.stat
i=0
while test "$i" -lt 30; do
    env -i PATH="$PATH" LC_ALL=C TMPDIR=/tmp prlimit --as=2147483648 \
        --fsize=105906176 --cpu=45 -- media-image "/tmp/$i.jpg" .jpg photo
    test -s image.out && test -s preview.jpg
    i=$((i+1))
done
head -1 /sys/fs/cgroup/cpu.stat
"""


def measure(directory, image):
    check(re.fullmatch("sha256:[0-9a-f]{64}", image), "Expected a local pilot image ID")
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--memory=2g",
            "--memory-swap=2g",
            "--read-only",
            "--tmpfs=/tmp:rw,size=256m,mode=1777",
            "-v",
            f"{directory}:/inputs:ro",
            "--entrypoint=sh",
            image,
            "-ec",
            "cp /inputs/*.jpg /tmp/; cd /tmp; " + VIPS,
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=180,
    )
    before, *rows, after = result.stdout.splitlines()
    check(len(rows) == 30, "Missing JPEG conversions")
    for line in rows:
        check(
            json.loads(line) == {"width": 4000, "height": 3000, "alpha": False},
            "Unexpected JPEG result",
        )
    check(before.startswith("usage_usec ") and after.startswith("usage_usec "), "Missing CPU")
    seconds = (int(after.split()[1]) - int(before.split()[1])) / 1e6
    check(seconds > 0, "CPU counter reset")
    return seconds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--image", required=True, help="Go Media image ID (sha256:...)")
    args = parser.parse_args()
    series = read(args.series)
    expected = [x["sha256"] for x in series["inputs"]["batch"] if x["mime"] == "image/jpeg"]
    check(len(expected) == 30, "Unexpected input count")
    cpu = []
    with tempfile.TemporaryDirectory(prefix="sc-media-photos-") as work:
        directory = Path(work)
        directory.chmod(0o755)
        for i, digest in enumerate(expected):
            sample = photo(i)
            check(sample.digest == digest, "Input differs from measured series")
            target = directory / f"{i}.jpg"
            target.write_bytes(sample.data)
            target.chmod(0o644)
        for _ in range(6):
            cpu.append(measure(directory, args.image))
            print("Go Media CPU seconds", cpu[-1], flush=True)
    write(
        args.output,
        {
            "image": args.image,
            "jpeg_sha256": expected,
            "cpu_s_per_30_photos": cpu,
            "summary": stats(cpu),
        },
    )


if __name__ == "__main__":
    main()
