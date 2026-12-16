import json

import pytest

from stakeout_api.main import print_openapi


def test_openapi_needs_no_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: str
) -> None:
    for name in ("DATABASE_URL", "REDIS_URL", "S3_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)

    print_openapi()

    assert "/v1/streams" in json.loads(capsys.readouterr().out)["paths"]
