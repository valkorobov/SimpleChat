"""S3 side of the offline cutover. Run inside a container, never log object names."""

import hashlib
import json
import sys
import tarfile
from io import BytesIO

from simplechat.media.infrastructure.storage import Storage


def main() -> None:
    storage = Storage.from_env()
    if not storage:
        raise ValueError("S3 must be configured")
    client = storage._objects
    if sys.argv[1] == "restore":
        storage.init()
        if client.list_objects_v2(Bucket=storage.bucket, MaxKeys=1)["KeyCount"]:
            raise ValueError("Restore requires a new bucket")
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
            for entry in archive:
                stream = archive.extractfile(entry)
                if stream is None or not entry.isfile():
                    raise ValueError("Invalid snapshot")
                storage.put(entry.name, stream.read(), entry.pax_headers["content_type"])
        return

    def keys():
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=storage.bucket):
            for item in page.get("Contents", []):
                yield item["Key"]

    def read(key):
        response = client.get_object(Bucket=storage.bucket, Key=key)
        with response["Body"] as body:
            return body.read(), response["ContentType"]

    if sys.argv[1] == "capture":
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            for key in keys():
                data, kind = read(key)
                info = tarfile.TarInfo(key)
                info.size = len(data)
                info.pax_headers["content_type"] = kind
                archive.addfile(info, BytesIO(data))
    elif sys.argv[1] == "audit":
        result = {}
        for key in keys():
            data, kind = read(key)
            result[key] = [len(data), hashlib.sha256(data).hexdigest(), kind]
        print(json.dumps(result))


if __name__ == "__main__":
    main()
