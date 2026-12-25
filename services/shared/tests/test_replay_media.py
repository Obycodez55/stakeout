import hashlib
from pathlib import Path

import pytest

from stakeout_shared.replays import (
    AudioInfo,
    BuildParameters,
    ChatInfo,
    Provenance,
    ReplayManifest,
    ReplayTransferError,
    pull_media,
    push_media,
)
from stakeout_shared.settings import Settings, StorageSettings
from stakeout_shared.storage import create_s3_client

FILES = {
    "media/audio/000000.wav": b"first chunk",
    "media/audio/000001.wav": b"second chunk",
    "media/frames/0.jpg": b"a frame",
}
CHAT = b'{"text": "hello"}\n'


def make_manifest(files: dict[str, bytes] = FILES) -> ReplayManifest:
    return ReplayManifest(
        name="demo",
        duration=10.0,
        audio=AudioInfo(chunk_count=2, total_samples=160_000),
        frames=[],
        sha256={rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()},
        provenance=Provenance(origin="demo.mp4", end_offset=10.0, ffmpeg_version="7.1"),
        build=BuildParameters(scheduled_interval=20.0),
        chat=ChatInfo(platform="youtube", message_count=1, sha256=hashlib.sha256(CHAT).hexdigest()),
    )


def write_media(set_dir: Path) -> None:
    for rel, data in {**FILES, "media/chat.jsonl": CHAT}.items():
        (set_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (set_dir / rel).write_bytes(data)


def read_media(set_dir: Path) -> dict[str, bytes]:
    return {
        path.relative_to(set_dir).as_posix(): path.read_bytes()
        for path in set_dir.rglob("*")
        if path.is_file()
    }


@pytest.fixture
def storage(settings: Settings, bucket: str) -> StorageSettings:
    return settings.storage


@pytest.mark.integration
async def test_pushed_media_pulls_back_byte_for_byte(
    storage: StorageSettings, tmp_path: Path
) -> None:
    source, target = tmp_path / "a" / "demo", tmp_path / "b" / "demo"
    write_media(source)
    async with create_s3_client(storage) as client:
        assert await push_media(client, storage.bucket, source, make_manifest()) == 4
        assert await pull_media(client, storage.bucket, target, make_manifest()) == 4
    assert read_media(target) == {**FILES, "media/chat.jsonl": CHAT}


@pytest.mark.integration
async def test_push_uploads_nothing_when_local_media_differs_from_the_manifest(
    storage: StorageSettings, tmp_path: Path
) -> None:
    set_dir = tmp_path / "demo"
    write_media(set_dir)
    (set_dir / "media/frames/0.jpg").write_bytes(b"edited")
    (set_dir / "media/audio/000001.wav").unlink()
    async with create_s3_client(storage) as client:
        with pytest.raises(ReplayTransferError) as raised:
            await push_media(client, storage.bucket, set_dir, make_manifest())
        listed = await client.list_objects_v2(Bucket=storage.bucket)
    assert "media/frames/0.jpg" in str(raised.value)
    assert "media/audio/000001.wav" in str(raised.value)
    assert listed["KeyCount"] == 0


@pytest.mark.integration
async def test_pull_rejects_an_object_whose_hash_differs(
    storage: StorageSettings, tmp_path: Path
) -> None:
    source, target = tmp_path / "a" / "demo", tmp_path / "b" / "demo"
    write_media(source)
    async with create_s3_client(storage) as client:
        await push_media(client, storage.bucket, source, make_manifest())
        await client.put_object(
            Bucket=storage.bucket, Key="demo/media/frames/0.jpg", Body=b"tampered"
        )
        with pytest.raises(ReplayTransferError, match=r"media/frames/0\.jpg"):
            await pull_media(client, storage.bucket, target, make_manifest())
    assert not (target / "media/frames/0.jpg").exists()
    assert not list(target.rglob("*.part"))


@pytest.mark.integration
async def test_pull_names_the_objects_the_bucket_lacks(
    storage: StorageSettings, tmp_path: Path
) -> None:
    async with create_s3_client(storage) as client:
        with pytest.raises(ReplayTransferError, match=r"media/audio/000000\.wav"):
            await pull_media(client, storage.bucket, tmp_path / "demo", make_manifest())


@pytest.mark.integration
async def test_pull_replaces_stale_files_and_keeps_matching_ones(
    storage: StorageSettings, tmp_path: Path
) -> None:
    source, target = tmp_path / "a" / "demo", tmp_path / "b" / "demo"
    write_media(source)
    write_media(target)
    (target / "media/frames/0.jpg").write_bytes(b"stale")
    async with create_s3_client(storage) as client:
        await push_media(client, storage.bucket, source, make_manifest())
        assert await pull_media(client, storage.bucket, target, make_manifest()) == 1
    assert read_media(target) == {**FILES, "media/chat.jsonl": CHAT}


@pytest.mark.parametrize(
    "rel", ["../outside.wav", "media/../../outside.wav", "/etc/passwd", "labels.json"]
)
async def test_pull_refuses_a_manifest_path_outside_the_media_directory(
    rel: str, tmp_path: Path
) -> None:
    manifest = make_manifest({rel: b"x"})
    with pytest.raises(ReplayTransferError, match="outside"):
        await pull_media(None, "unused", tmp_path / "demo", manifest)
