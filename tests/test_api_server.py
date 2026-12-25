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


def _asgi_call(app, method: str, path: str, *, headers=None, body: bytes = b""):
    sent = []
    body_sent = False
    disconnect = asyncio.Event()

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers or [],
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))
    status = sent[0]["status"]
    resp_headers = dict(sent[0]["headers"])
    resp_body = b"".join(msg.get("body", b"") for msg in sent if msg["type"] == "http.response.body")
    return status, resp_headers, resp_body


def test_safe_extract_zip_rejects_sibling_prefix_and_symlinks(server, tmp_path):
    dest = tmp_path / "extracted"
    dest.mkdir()

    sibling_buf = io.BytesIO()
    with zipfile.ZipFile(sibling_buf, "w") as zf:
        zf.writestr("../extracted_evil/pwn.txt", "evil")
    sibling_buf.seek(0)
    with zipfile.ZipFile(sibling_buf, "r") as zf:
        with pytest.raises(ValueError, match="invalid paths"):
            server._safe_extract_zip(zf, dest)

    symlink_buf = io.BytesIO()
    with zipfile.ZipFile(symlink_buf, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.create_system = 3
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "/etc/passwd")
    symlink_buf.seek(0)
    with zipfile.ZipFile(symlink_buf, "r") as zf:
        with pytest.raises(ValueError, match="symlink"):
            server._safe_extract_zip(zf, dest)


def test_safe_extract_tar_rejects_sibling_prefix(server, tmp_path):
    dest = tmp_path / "extracted"
    dest.mkdir()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("../extracted_evil/pwn.txt")
        info.size = 4
        tf.addfile(info, io.BytesIO(b"evil"))
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tf:
        with pytest.raises(ValueError, match="invalid paths"):
            server._safe_extract_tar(tf, dest)


def test_http_auth_get_job_and_sse_terminal_close(server, monkeypatch):
    monkeypatch.setenv("REPO2GPT_API_KEY", "test-secret")
    payload = json.dumps(
        {"source": {"type": "archive_upload", "filename": "repo.zip", "content_base64": _zip_base64()}}
    ).encode()

    # Missing or wrong API key -> 401
    status, _, _ = _asgi_call(
        server.app, "POST", "/jobs", headers=[(b"content-type", b"application/json")], body=payload
    )
    assert status == 401

    status, _, _ = _asgi_call(
        server.app,
        "POST",
        "/jobs",
        headers=[(b"content-type", b"application/json"), (b"x-api-key", b"wrong")],
        body=payload,
    )
    assert status == 401

    # Run a job to completion, then verify GET /jobs/{id} and SSE terminal close over HTTP
    record = _run_job(
        server, {"type": "archive_upload", "filename": "repo.zip", "content_base64": _zip_base64()}
    )
    assert record.status is server.JobStatus.COMPLETED

    status, _, _ = _asgi_call(server.app, "GET", f"/jobs/{record.id}")
    assert status == 401

    auth_headers = [(b"x-api-key", b"test-secret")]
    status, _, body = _asgi_call(server.app, "GET", f"/jobs/{record.id}", headers=auth_headers)
    assert status == 200
    job_data = json.loads(body)
    assert job_data["id"] == record.id
    assert job_data["status"] == "completed"

    # SSE stream for an already-completed job must replay events and close cleanly (not hang).
    status, resp_headers, sse_body = _asgi_call(
        server.app, "GET", f"/jobs/{record.id}/events", headers=auth_headers
    )
    assert status == 200
    assert resp_headers.get(b"content-type", b"").startswith(b"text/event-stream")
    text = sse_body.decode("utf-8")
    assert "event: status" in text
    assert '"completed"' in text


def test_schedule_job_tracks_and_discards_background_task(server, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run_job(job_id: str) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(server, "_run_job", fake_run_job)

    async def scenario():
        await server._schedule_job("job-123")
        await started.wait()
        assert len(server._background_tasks) == 1
        release.set()
        await asyncio.gather(*list(server._background_tasks))
        await asyncio.sleep(0)
        assert len(server._background_tasks) == 0

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))
