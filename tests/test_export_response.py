"""Download ownership lasts through the response, including cancellation/disconnect."""
import asyncio
import os
import time

import pytest

from app.daemons.cleanup.worker import CleanupWorker
from app.routers.lab import ExportFileResponse
from app.services.lab.service import StepDownload
from app.storage import exports


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, OSError("disconnected"), RuntimeError("send failed"), asyncio.CancelledError()])
async def test_response_releases_job_on_all_exits(tmp_path, failure):
    job = exports.allocate(root=tmp_path)
    output = job.file("output.mp4")
    output.write_bytes(b"movie")
    old = time.time() - 3600
    os.utime(job.path / ".lease", (old, old))
    response = ExportFileResponse(StepDownload(output, job))
    messages = []
    scan = CleanupWorker(tmp_path, 7, export_root=tmp_path)
    async def receive():
        return {"type": "http.disconnect"}
    async def send(message):
        assert not job.closed
        assert scan._scan_exports() == 0
        messages.append(message)
        if failure is not None:
            raise failure
    scope = {"type": "http", "method": "GET", "headers": [],
             "extensions": {"http.response.pathsend": {}}}
    if failure is None:
        await response(scope, receive, send)
        assert any(m.get("body") == b"movie" for m in messages)
        assert not any(m["type"] == "http.response.pathsend" for m in messages)
    else:
        with pytest.raises(type(failure)):
            await response(scope, receive, send)
    assert job.closed
    assert output.exists()
    assert (job.path / ".lease").stat().st_mtime > old
