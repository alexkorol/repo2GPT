"""Tests for the REST job flow documented in the README."""
from __future__ import annotations

import asyncio
import base64
import importlib
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from fastapi import BackgroundTasks

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def server(tmp_path, monkeypatch):
    # The module opens its job store on import, so point it at tmp_path first.
    monkeypatch.setenv("REPO2GPT_STORAGE_ROOT", str(tmp_path / "jobs"))
    monkeypatch.delitem(sys.modules, "api.server", raising=False)
    return importlib.import_module("api.server")


def _zip_base64() -> str:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("src/app.py", "def greet():\n    return 'hi'\n")
    return base64.b64encode(buffer.getvalue()).decode()


def _run_job(server, source):
    """Submit a job the way POST /jobs does and wait for it to finish."""

    async def scenario():
        background = BackgroundTasks()
        response = await server.submit_job(server.JobCreateRequest(source=source), background)
        await background()  # Starlette runs these once the response is sent
        while True:
            record = await server.job_store.get_job(response.id)
            if record.status in (server.JobStatus.COMPLETED, server.JobStatus.FAILED):
                return record
            await asyncio.sleep(0.01)

    async def with_timeout():
        return await asyncio.wait_for(scenario(), timeout=30)

    return asyncio.run(with_timeout())


def test_uploaded_archive_runs_to_completion(server):
    record = _run_job(
        server, {"type": "archive_upload", "filename": "repo.zip", "content_base64": _zip_base64()}
    )
    assert record.status is server.JobStatus.COMPLETED, record.error

    response = asyncio.run(server.get_job_artifacts(record.id))
    artifacts = json.loads(response.body)
    assert "app.py" in artifacts["repomap"]
    assert "def greet" in artifacts["chunks"][0]["content"]


def test_git_url_request_can_be_stored_as_json(server):
    request = server.JobCreateRequest(source={"type": "git", "url": "https://example.com/repo.git"})
    response = asyncio.run(server.submit_job(request, BackgroundTasks()))
    stored = json.loads((server.job_store.job_path(response.id) / "request.json").read_text())
    assert stored["source"]["url"] == "https://example.com/repo.git"


@pytest.mark.parametrize("name", ["{outside}", "../../../../escaped.zip"])
def test_upload_filename_cannot_leave_the_job_folder(server, tmp_path, name):
    outside = tmp_path / "escaped.zip"
    _run_job(
        server,
        {"type": "archive_upload", "filename": name.format(outside=outside), "content_base64": _zip_base64()},
    )
    assert not outside.exists()


def test_tar_symlink_cannot_write_outside_the_job_folder(server, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        link = tarfile.TarInfo("link")
        link.type, link.linkname = tarfile.SYMTYPE, str(victim)
        archive.addfile(link)
        planted = tarfile.TarInfo("link/planted.txt")
        planted.size = 4
        archive.addfile(planted, io.BytesIO(b"boo\n"))
    record = _run_job(
        server,
        {
            "type": "archive_upload",
            "filename": "repo.tar.gz",
            "content_base64": base64.b64encode(buffer.getvalue()).decode(),
        },
    )
    assert record.status is server.JobStatus.FAILED
    assert not list(victim.iterdir())


@pytest.mark.parametrize(
    "origin, allowed", [("http://localhost:5173", True), ("https://example.com", False)]
)
def test_web_panel_origin_passes_the_browser_preflight(server, origin, allowed):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "OPTIONS",
        "path": "/jobs",
        "query_string": b"",
        "headers": [
            (b"origin", origin.encode()),
            (b"access-control-request-method", b"POST"),
            (b"access-control-request-headers", b"content-type,x-api-key"),
        ],
    }
    asyncio.run(server.app(scope, receive, send))
    headers = dict(sent[0]["headers"])
    assert (sent[0]["status"] == 200) is allowed
    assert (headers.get(b"access-control-allow-origin") == origin.encode()) is allowed
