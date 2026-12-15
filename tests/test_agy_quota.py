from __future__ import annotations

import asyncio
import subprocess
import sys
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from nyanpasu.config import NyanpasuConfig, ServerConfig
from nyanpasu.transcript.quota import AgyQuotaReader
from nyanpasu.web import create_app


@pytest.mark.anyio
async def test_account_quota_auth_aliases_expiry_and_failures(tmp_path, monkeypatch):
    script = tmp_path / "usage.py"
    script.write_text("""
import json, os, sys
from pathlib import Path
assert sys.argv[1:] == ["--sandbox", "usage", "--json"]
assert "NYANPASU_TOKEN" not in os.environ
with Path("calls").open("a") as calls:
    print(Path.home().name, file=calls)
if Path.home().name == "other" or Path("offline").exists():
    print("login failed: private-account-info", file=sys.stderr)
    sys.exit(1)
groups = [
    {"name":"Gemini Models", "description":"private-account-info", "buckets":[
        {"window":"weekly", "remaining_fraction":0.999, "reset_time":"2026-12-22T09:50:22Z"},
        {"window":"5h", "remaining_fraction":0},
    ]},
    {"name":"Claude and GPT models", "buckets":[{"window":"5h","remaining_fraction":1}]},
]
print(json.dumps({"status":"SUCCESS","response":"private-account-info","command":{"data":{"groups":groups}}}))
""")
    monkeypatch.setenv("NYANPASU_TOKEN", "private-account-info")
    now = 100
    monkeypatch.setattr("nyanpasu.transcript.quota.monotonic", lambda: now)

    def backend(home):
        return {
            "driver": "agy",
            "process": {"command": [sys.executable, str(script), "--sandbox"], "env": {"HOME": str(tmp_path / home)}},
        }

    config = NyanpasuConfig(
        state_dir=tmp_path,
        server=ServerConfig(token=SecretStr("test-token")),
        backends={
            "codex": {"driver": "codex"},
            "google": backend("main"),
            "review": {**backend("main"), "defaults": {"model": "gemini-4-neon-high"}},
            "second": backend("other"),
        },
    )
    calls = tmp_path / "calls"
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://test") as client:
        path = "/api/agy-quota"
        assert (await client.get(path)).status_code == 401
        client.headers["Authorization"] = "Bearer test-token"
        assert (await client.get("/api/model-usage")).status_code == 200
        assert not calls.exists()
        first, concurrent = await asyncio.gather(client.get(path), client.get(path))
        assert first.json() == concurrent.json()
        assert first.headers["Cache-Control"] == "no-store"
        assert sorted(calls.read_text().splitlines()) == ["main", "other"]
        assert "private-account-info" not in first.text
        main, other = first.json()
        assert main["backends"] == ["google", "review"]
        assert main["groups"][0] == {
            "name": "Gemini Models",
            "buckets": [
                {"window": "weekly", "remaining_fraction": 0.999, "reset_time": "2026-12-22T09:50:22Z"},
                {"window": "5h", "remaining_fraction": 0, "reset_time": None},
            ],
        }
        assert main["groups"][1]["buckets"][0]["remaining_fraction"] == 1
        assert other["backends"] == ["second"] and other["groups"] is None
        (tmp_path / "offline").touch()
        now += 59
        assert (await client.get(path)).json() == first.json()
        now += 1
        assert (await client.get(path)).json()[0]["groups"] is None
        assert len(calls.read_text().splitlines()) == 4


@pytest.mark.anyio
@pytest.mark.parametrize(
    "output",
    [
        b"bad json",
        b'{"status":"ERROR"}',
        b'{"status":"SUCCESS","command":null}',
        b'{"status":"SUCCESS","command":{"data":{"groups":['
        b'{"name":"Gemini","buckets":[{"window":"5h","remaining_fraction":1.5}]}]}}}',
    ],
)
async def test_bad_quota_result_is_unavailable(tmp_path, monkeypatch, output):
    config = NyanpasuConfig(state_dir=tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=output))
    monkeypatch.setattr("nyanpasu.transcript.quota.subprocess.run", run)
    assert (await AgyQuotaReader(config).read())[0].groups is None


@pytest.mark.anyio
async def test_quota_timeout_and_optional_cli_absence(tmp_path, monkeypatch):
    config = NyanpasuConfig(state_dir=tmp_path)
    run = Mock(side_effect=subprocess.TimeoutExpired(["agy"], 15))
    monkeypatch.setattr("nyanpasu.transcript.quota.subprocess.run", run)
    assert (await AgyQuotaReader(config).read())[0].groups is None
    run.side_effect = FileNotFoundError()
    assert await AgyQuotaReader(config).read() == []
