import pytest

from stakeout_shared.settings import Settings
from stakeout_shared.storage import create_s3_client, ensure_bucket


@pytest.mark.integration
async def test_ensure_bucket_is_idempotent(settings: Settings) -> None:
    bucket = settings.storage.bucket
    async with create_s3_client(settings.storage) as client:
        await ensure_bucket(client, bucket)
        await ensure_bucket(client, bucket)
        await client.head_bucket(Bucket=bucket)
