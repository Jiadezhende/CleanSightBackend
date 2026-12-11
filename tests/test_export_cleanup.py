"""Export leases and TTL, using isolated paths, controllable clocks and real OS locks."""
import multiprocessing
import os
import time
from pathlib import Path

import pytest

from app.storage import exports
from app.storage.utils import fs
from app.daemons.cleanup.worker import CleanupWorker
from app.daemons.cleanup.config import CleanupConfig


def worker(root, **kwargs):
    return CleanupWorker(root.parent, 7, export_root=root, **kwargs)


def age(path):
    old = time.time() - 3600
    os.utime(path, (old, old))


def test_active_job_survives_and_release_starts_new_ttl(tmp_path, monkeypatch):
    job = exports.allocate(root=tmp_path)
    job.file("output.mp4").write_bytes(b"partial")
    age(job.path / ".lease")
    try:
        assert worker(tmp_path)._scan_exports() == 0
        assert job.path.exists()
    finally:
        job.close()
    released = (job.path / ".lease").stat().st_mtime
    monkeypatch.setattr(time, "time", lambda: released + 1799)
    assert worker(tmp_path)._scan_exports() == 0
    monkeypatch.setattr(time, "time", lambda: released + 1800)
    assert worker(tmp_path)._scan_exports() == 1
    assert not job.path.exists()
    with pytest.raises(RuntimeError):
        job.file("retry.mp4")


def _hold_job(root, pipe):
    job = exports.allocate(root=Path(root))
    pipe.send(str(job.path))
    pipe.recv()  # parent terminates this process without closing the job


def test_process_exit_releases_lock_for_cleanup(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_hold_job, args=(str(tmp_path), child))
    proc.start()
    child.close()
    try:
        assert parent.poll(15), "lease holder failed to start"
        path = Path(parent.recv())
        age(path / ".lease")
        assert worker(tmp_path)._scan_exports() == 0
    finally:
        proc.terminate()
        proc.join(10)
        parent.close()
    assert not proc.is_alive()
    assert worker(tmp_path)._scan_exports() == 1


@pytest.mark.parametrize("root_name", [None, "custom", ".lab_exports"])
def test_export_root_and_legacy_layout(tmp_path, monkeypatch, root_name):
    from app.settings import settings
    custom = tmp_path / (root_name or ".exports")
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))
    monkeypatch.setattr(settings, "export_temp_dir", str(custom) if root_name else "")
    with exports.allocate() as job:
        assert job.path.parent == custom
    age(job.path / ".lease")
    legacy_dir = custom / "012345abcdef"
    legacy_dir.mkdir()
    legacy_file = custom / "step_1_2_raw_nonce.mp4"
    legacy_file.write_bytes(b"x")
    unknown = custom / "do-not-touch"
    unknown.mkdir()
    for path in (legacy_dir, legacy_file, unknown):
        age(path)
    scan = CleanupWorker(tmp_path / "recordings", 7)
    assert scan._scan_exports() == 3
    assert unknown.exists()
    assert (custom / ".trash").exists()
    assert not (tmp_path / "recordings" / ".trash").exists()


def test_failed_delete_retries_next_scan(tmp_path, monkeypatch):
    with exports.allocate(root=tmp_path) as job:
        job.file("output.mp4").write_bytes(b"x")
    age(job.path / ".lease")
    original = fs.remove
    monkeypatch.setattr(fs, "remove", lambda *a, **k: fs.Removed.FAILED)
    assert worker(tmp_path)._scan_exports() == 0
    assert job.path.exists()
    monkeypatch.setattr(fs, "remove", original)
    assert worker(tmp_path)._scan_exports() == 1


def test_incomplete_allocation_can_be_reclaimed(tmp_path):
    path = tmp_path / ("a" * 32)
    path.mkdir()  # process died between mkdir and creating the lease
    age(path)
    assert worker(tmp_path)._scan_exports() == 1


def test_linked_job_is_skipped(tmp_path):
    target = tmp_path / "source"
    target.mkdir()
    link = tmp_path / ("b" * 32)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink permission unavailable")
    age(target)
    assert worker(tmp_path)._scan_exports() == 0
    assert target.exists() and link.is_symlink()


@pytest.mark.parametrize("steps,export_jobs", [(True, False), (False, True), (True, True)])
def test_independent_scan_schedules(tmp_path, monkeypatch, steps, export_jobs):
    clock = [0.0]
    calls = []
    scan = worker(tmp_path, interval_seconds=3600, enable_cleanup=steps,
                  enable_export_cleanup=export_jobs)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scan, "_scan_and_clean", lambda: calls.append(("steps", clock[0])))
    monkeypatch.setattr(scan, "_scan_exports", lambda: calls.append(("exports", clock[0])))
    class Stop:
        def wait(self, seconds):
            clock[0] += seconds
            return clock[0] > 3600
    scan._stop_event = Stop()
    scan._run()
    assert [t for kind, t in calls if kind == "steps"] == ([3600] if steps else [])
    assert len([c for c in calls if c[0] == "exports"]) == (60 if export_jobs else 0)


def test_defaults_enable_export_cleanup_independently():
    config = CleanupConfig.from_dict({})
    assert not config.enable_cleanup and config.enable_export_cleanup
    assert config.export_ttl_seconds == 1800
    assert config.export_cleanup_interval_seconds == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("steps,export_jobs", [(False, False), (True, False), (False, True)])
async def test_lifespan_starts_if_either_cleanup_enabled(monkeypatch, steps, export_jobs):
    from app.daemons import cleanup
    from app.daemons.cleanup import config, instance
    calls = []
    monkeypatch.setattr(config, "get_cleanup_config", lambda: CleanupConfig(
        enable_cleanup=steps, enable_export_cleanup=export_jobs))
    monkeypatch.setattr(instance.cleanup_worker, "start", lambda: calls.append("start"))
    monkeypatch.setattr(instance.cleanup_worker, "stop", lambda **kw: calls.append("stop"))
    async with cleanup.lifespan():
        pass
    assert calls == (["start", "stop"] if steps or export_jobs else [])
