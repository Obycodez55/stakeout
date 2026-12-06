import asyncio
from contextlib import AbstractAsyncContextManager
from typing import Any

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError

from stakeout_shared.settings import StorageSettings, get_settings

S3Client = Any

NOT_FOUND_CODES = {"404", "NoSuchBucket", "NotFound"}


def create_s3_client(settings: StorageSettings) -> AbstractAsyncContextManager[S3Client]:
    client: AbstractAsyncContextManager[S3Client] = aioboto3.Session().client(
        "s3",
        endpoint_url=settings.endpoint,
        aws_access_key_id=settings.access_key,
        aws_secret_access_key=settings.secret_key.get_secret_value(),
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )
    return client


async def ensure_bucket(client: S3Client, bucket: str) -> None:
    try:
        await client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in NOT_FOUND_CODES:
            raise
        try:
            await client.create_bucket(Bucket=bucket)
        except ClientError as create_exc:
            if create_exc.response["Error"]["Code"] != "BucketAlreadyOwnedByYou":
                raise


async def _ensure_configured_bucket() -> None:
    settings = get_settings().storage
    async with create_s3_client(settings) as client:
        await ensure_bucket(client, settings.bucket)


def main() -> None:
    asyncio.run(_ensure_configured_bucket())


if __name__ == "__main__":
    main()
