"""Prints the sound a browser has put on a stream: one [seq, samples, loudness] per segment.

Usage: segments.py <stream_id>
"""

import array
import asyncio
import io
import json
import math
import sys
import wave

from stakeout_contracts import MediaSegment
from stakeout_shared.bus import CAPTURE_SEGMENT, read_history
from stakeout_shared.redis import create_redis
from stakeout_shared.settings import get_settings
from stakeout_shared.storage import create_s3_client


async def main(stream_id: str) -> None:
    settings = get_settings()
    redis = create_redis(settings.redis)
    found = []
    async with create_s3_client(settings.storage) as s3:
        for segment in await read_history(redis, CAPTURE_SEGMENT, MediaSegment):
            if segment.stream_id != stream_id:
                continue
            bucket = settings.storage.bucket
            key = segment.audio.uri.removeprefix(f"s3://{bucket}/")
            response = await s3.get_object(Bucket=bucket, Key=key)
            async with response["Body"] as body:
                data = await body.read()
            with wave.open(io.BytesIO(data)) as sound:
                pcm = array.array("h", sound.readframes(sound.getnframes()))
            loudness = math.sqrt(sum(v * v for v in pcm) / len(pcm))
            found.append([segment.seq, len(pcm), round(loudness)])
    await redis.aclose()
    print(json.dumps(found))


asyncio.run(main(sys.argv[1]))
