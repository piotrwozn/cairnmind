"""Release-gate Round 59 regression tests (#844)."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from cairnmind.config import Settings
from cairnmind.storage.arcade import ArcadeClient


@pytest.mark.parametrize(
    "bad_db",
    [
        "",
        "1starts_with_digit",
        "foo bar",
        "foo; drop database bar",
        "foo'bar",
        "foo\nbar",
        "foo/bar",
        "../other",
        "a" * 102,
    ],
)
def test_arcade_client_validates_database_identifier_before_http_requests(
    bad_db: str, tmp_path: Path
) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, json={"result": False})

    client = ArcadeClient(
        Settings(data_dir=tmp_path, arcade_password="Test-password-1", arcade_database="safe_db"),
        transport=httpx.MockTransport(handler),
    )
    try:
        client.database = bad_db
        with pytest.raises(ValueError, match="Unsafe ArcadeDB database identifier"):
            client.database_exists()
        with pytest.raises(ValueError, match="Unsafe ArcadeDB database identifier"):
            client.ensure_database()
        assert requests == []
    finally:
        client.close()
