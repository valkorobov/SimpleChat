"""Only one conditional write to a random staging key is delegated to the client."""

import os
from dataclasses import dataclass
from typing import Any, Self

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .formats import Rejected


@dataclass(slots=True)
class Storage:
    bucket: str
    _objects: Any
    _signer: Any

    @classmethod
    def from_env(cls) -> Self | None:
        endpoint = os.getenv("SIMPLECHAT_S3_ENDPOINT")
        if not endpoint:
            return None
        public = os.getenv("SIMPLECHAT_S3_PUBLIC_ENDPOINT") or endpoint
        config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            connect_timeout=5,
            read_timeout=60,
            retries={"total_max_attempts": 3},
        )
        session = boto3.Session(
            aws_access_key_id=os.environ["SIMPLECHAT_S3_ACCESS_KEY"],
            aws_secret_access_key=os.environ["SIMPLECHAT_S3_SECRET_KEY"],
            region_name="us-east-1",
        )
        return cls(
            os.getenv("SIMPLECHAT_S3_BUCKET", "simplechat-media"),
            session.client("s3", endpoint_url=endpoint, config=config),
            session.client("s3", endpoint_url=public, config=config),
        )

    def init(self) -> None:
        try:
            self._objects.head_bucket(Bucket=self.bucket)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            # S3 and MinIO create private buckets by default.
            try:
                self._objects.create_bucket(Bucket=self.bucket)
            except self._objects.exceptions.BucketAlreadyOwnedByYou:
                pass

    def presign(self, key: str) -> tuple[str, dict[str, str]]:
        url = self._signer.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "IfNoneMatch": "*"},
            ExpiresIn=600,
        )
        return url, {"If-None-Match": "*"}

    def copy(self, source: str, target: str) -> None:
        self._objects.copy_object(
            Bucket=self.bucket, Key=target, CopySource={"Bucket": self.bucket, "Key": source}
        )

    def size(self, key: str) -> int | None:
        try:
            info = self._objects.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return None
            raise
        return int(info["ContentLength"])

    def get(self, key: str, limit: int) -> bytes:
        if limit < 1:
            raise ValueError("invalid_size")
        return self._download(key, limit)

    def open_stream(self, key: str, interval: tuple[int, int] | None) -> tuple[Any, int]:
        options = {"Range": f"bytes={interval[0]}-{interval[1]}"} if interval else {}
        item = self._objects.get_object(Bucket=self.bucket, Key=key, **options)
        body = item["Body"]
        try:
            if interval:
                prefix = f"bytes {interval[0]}-{interval[1]}/"
                if not item.get("ContentRange", "").startswith(prefix):
                    raise OSError("unexpected_object_range")
            return body, item["ContentLength"]
        except Exception:
            body.close()
            raise

    def _download(self, key: str, limit: int) -> bytes:
        response = self._objects.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            if response["ContentLength"] > limit:
                raise Rejected("size_mismatch")
            data: bytes = body.read(limit + 1)
            if len(data) > limit:
                raise Rejected("size_mismatch")
            if len(data) != response["ContentLength"]:
                raise OSError("incomplete_download")
            return data
        finally:
            body.close()

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._objects.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def remove(self, key: str) -> None:
        self._objects.delete_object(Bucket=self.bucket, Key=key)
