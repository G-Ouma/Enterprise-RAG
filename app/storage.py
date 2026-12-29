"""Original files, in a private S3-compatible bucket.

Run "python -m app.storage" to create the bucket if it doesn't exist yet.
"""
import os
from functools import cache
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app import health
from app.config import required, web_address

LINK_SECONDS = 300
CHECK_FILE = "status-check"  # no document has this key, because theirs start with an organisation's ID


class StorageUnavailable(Exception):
    pass


class FileMissing(Exception):
    pass


def make_client(endpoint: str | None):
    return boto3.client(
        "s3", endpoint_url=endpoint, region_name=os.getenv("S3_REGION") or "auto",
        aws_access_key_id=required("S3_ACCESS_KEY_ID"), aws_secret_access_key=required("S3_SECRET_ACCESS_KEY"),
        config=Config(
            signature_version="s3v4", s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=60,
            retries={"max_attempts": 3},
            # Many S3-compatible services don't know AWS's newer checksum headers.
            request_checksum_calculation="when_required", response_checksum_validation="when_required",
        ),
    )


@cache
def client():
    return make_client(web_address("S3_ENDPOINT_URL"))


@cache
def link_client():
    """Links are opened in a browser, which may reach the storage by another address than this server does."""
    return make_client(web_address("S3_PUBLIC_URL") or web_address("S3_ENDPOINT_URL"))


def bucket() -> str:
    return required("S3_BUCKET")


def check_settings() -> None:
    """Creates both clients, which needs every setting but contacts nothing."""
    bucket()
    client()
    link_client()


def key_for(org_id: UUID, document_id: UUID) -> str:
    return f"{org_id}/{document_id}"


def call(method, **arguments):
    """Counted for the Status page. A missing file is an answer too, so the storage works."""
    try:
        result = ask(method, **arguments)
    except StorageUnavailable:
        health.went_wrong("storage", "It couldn't be reached or refused a request")
        raise
    except FileMissing:
        health.went_well("storage")
        raise
    health.went_well("storage")
    return result


def ask(method, **arguments):
    try:
        return method(Bucket=bucket(), **arguments)
    except ClientError as error:
        if error.response["Error"]["Code"] in ("NoSuchKey", "404"):
            raise FileMissing from error
        raise StorageUnavailable from error
    except BotoCoreError as error:
        raise StorageUnavailable from error


def check_access() -> None:
    """Saves a tiny file, always the same one."""
    ask(client().put_object, Key=CHECK_FILE, Body=b"ok", ContentType="text/plain")


def save(key: str, content: bytes, mime_type: str) -> None:
    call(client().put_object, Key=key, Body=content, ContentType=mime_type)


def load(key: str) -> bytes:
    body = call(client().get_object, Key=key)["Body"]
    try:
        return body.read()
    except (BotoCoreError, OSError) as error:
        health.went_wrong("storage", "The connection broke while reading a file")
        raise StorageUnavailable from error


def delete(key: str) -> None:
    """Deleting a file that's already gone is fine."""
    call(client().delete_object, Key=key)


def make_link(key: str, disposition: str) -> str:
    return link_client().generate_presigned_url(
        "get_object", ExpiresIn=LINK_SECONDS,
        Params={"Bucket": bucket(), "Key": key, "ResponseContentDisposition": disposition},
    )


def make_bucket() -> None:
    try:
        client().head_bucket(Bucket=bucket())
        print("The bucket is there already.")
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        client().create_bucket(Bucket=bucket())
        print("Created the bucket.")


if __name__ == "__main__":
    make_bucket()
