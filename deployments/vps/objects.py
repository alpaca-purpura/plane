# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Stream the Plane bucket through the backend image's S3 client."""

import json
import os
import sys
import tarfile

import boto3
from botocore.config import Config


def export_bucket(client, bucket, output):
    with tarfile.open(fileobj=output, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        count = 0
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for item in page.get("Contents", []):
                response = client.get_object(
                    Bucket=bucket, Key=item["Key"], IfMatch=item["ETag"]
                )
                keys = (
                    "Metadata",
                    "ContentType",
                    "ContentEncoding",
                    "CacheControl",
                    "ContentDisposition",
                    "ContentLanguage",
                )
                info = tarfile.TarInfo(str(count))
                info.size = response["ContentLength"]
                info.pax_headers["plane.object"] = json.dumps(
                    {
                        "Key": item["Key"],
                        **{key: response[key] for key in keys if key in response},
                    }
                )
                with response["Body"] as body:
                    archive.addfile(info, body)
                count += 1
    print(f"Exported {count} objects", file=sys.stderr)


class Reader:
    """Expose only read() so boto3 never seeks in the streaming tar archive."""

    def __init__(self, stream):
        self.read = stream.read


def import_bucket(client, bucket, source):
    if client.list_objects_v2(Bucket=bucket, MaxKeys=1).get("KeyCount", 0):
        raise ValueError("Restore requires an empty bucket")
    with tarfile.open(fileobj=source, mode="r|") as archive:
        for item in archive:
            options = json.loads(item.pax_headers["plane.object"])
            client.upload_fileobj(
                Reader(archive.extractfile(item)),
                bucket,
                options.pop("Key"),
                ExtraArgs=options,
            )


if __name__ == "__main__":
    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["AWS_S3_ENDPOINT_URL"],
        region_name=os.environ.get("AWS_REGION") or "us-east-1",
        config=Config(signature_version="s3v4"),
    )
    target = os.environ["AWS_S3_BUCKET_NAME"]
    if sys.argv[1] == "export":
        export_bucket(s3, target, sys.stdout.buffer)
    elif sys.argv[1] == "restore":
        import_bucket(s3, target, sys.stdin.buffer)
    else:
        raise ValueError("Unknown operation")
