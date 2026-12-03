"""Exercise example-cache transfers with real ZIP files and a loopback server.

These tests cover file-cache behavior, not HEC-RAS model semantics or execution.
"""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import io
from pathlib import Path
import subprocess
import sys
import threading
import time
import zipfile

import pytest

from ras_commander import RasExamples


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(RasExamples, "_user_data_dir", tmp_path)
    monkeypatch.setattr(RasExamples, "csv_file_path", tmp_path / "index.csv")
    monkeypatch.setattr(RasExamples, "_zip_file_path", None)
    monkeypatch.setattr(RasExamples, "_folder_df", None)
    return tmp_path / "Example_Projects_7_0.zip"


def archive_bytes():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            zipfile.ZipInfo("Category/Project/example.prj"), "synthetic cache fixture"
        )
    return stream.getvalue()


@contextmanager
def serve_archive(payload, *, pause=False, status=200, advertised_size=None):
    started = threading.Event()
    release = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(status)
            self.send_header("Content-Length", str(
                len(payload) if advertised_size is None else advertised_size
            ))
            self.end_headers()
            split = len(payload) // 2
            try:
                self.wfile.write(payload[:split])
                self.wfile.flush()
                started.set()
                if pause:
                    release.wait(20)
                self.wfile.write(payload[split:])
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", requests, started, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_download_publishes_a_complete_archive_and_reuses_it(cache, monkeypatch):
    payload = archive_bytes()
    with serve_archive(payload) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        RasExamples.get_example_projects()
        RasExamples.get_example_projects()
    assert cache.read_bytes() == payload
    assert len(requests) == 1
    assert RasExamples.list_categories() == ["Category"]
    assert not list(cache.parent.glob("*.part"))


@pytest.mark.parametrize("failure", ["http", "truncated", "invalid", "crc"])
def test_failed_transfer_leaves_no_final_archive_and_can_retry(cache, monkeypatch, failure):
    payload = archive_bytes()
    kwargs = {}
    if failure == "http":
        kwargs["status"] = 503
    elif failure == "truncated":
        kwargs["advertised_size"] = len(payload)
        payload = payload[:len(payload) // 2]
    elif failure == "invalid":
        payload = b"This is not a ZIP archive"
    else:
        payload = payload.replace(b"synthetic cache fixture", b"corrupted cache fixture")
    with serve_archive(payload, **kwargs) as (url, _, __, ___):
        monkeypatch.setattr(RasExamples, "base_url", url)
        with pytest.raises(Exception):
            RasExamples.get_example_projects()
    assert not cache.exists()
    assert not list(cache.parent.glob("*.part"))
    with serve_archive(archive_bytes()) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        RasExamples.get_example_projects()
    assert len(requests) == 1
    assert zipfile.is_zipfile(cache)


def test_replaces_an_incomplete_legacy_cache(cache, monkeypatch):
    cache.write_bytes(archive_bytes()[:30])
    with serve_archive(archive_bytes()) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        RasExamples.get_example_projects()
    assert len(requests) == 1
    assert zipfile.is_zipfile(cache)
    assert RasExamples.list_categories() == ["Category"]


def test_valid_cache_needs_no_writable_lock_or_requests(cache, monkeypatch):
    cache.write_bytes(archive_bytes())
    sidecar = cache.with_suffix(".zip.lock")
    sidecar.write_text("retained sidecar", encoding="utf-8")
    sidecar.chmod(0o444)
    module = importlib.import_module("ras_commander.RasExamples")
    monkeypatch.setattr(module, "requests", None)
    try:
        RasExamples.get_example_projects()
        assert RasExamples.list_categories() == ["Category"]
        assert sidecar.read_text(encoding="utf-8") == "retained sidecar"
    finally:
        sidecar.chmod(0o666)


_WORKER = """
from pathlib import Path
import sys
from ras_commander import RasExamples
root = Path(sys.argv[1])
RasExamples._user_data_dir = root
RasExamples.csv_file_path = root / 'index.csv'
RasExamples.base_url = sys.argv[2]
Path(sys.argv[3]).touch()
RasExamples.get_example_projects()
assert RasExamples.list_categories() == ['Category']
"""


def wait_for_file(path):
    deadline = time.monotonic() + 20
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists(), "Download worker did not reach the cache call"


def test_parallel_processes_wait_for_one_complete_download(cache):
    workers = []
    with serve_archive(archive_bytes(), pause=True) as (url, requests, started, release):
        try:
            for index in range(2):
                ready = cache.parent / f"ready-{index}"
                worker = subprocess.Popen(
                    [sys.executable, "-c", _WORKER, str(cache.parent), url, str(ready)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                workers.append(worker)
                wait_for_file(ready)
                if index == 0:
                    assert started.wait(20), "First transfer did not start"
            # The second caller must wait while the first response is incomplete.
            with pytest.raises(subprocess.TimeoutExpired):
                workers[1].wait(timeout=0.5)
            assert not cache.exists()
            release.set()
            for worker in workers:
                stdout, stderr = worker.communicate(timeout=20)
                assert worker.returncode == 0, stdout + stderr
            assert len(requests) == 1
            assert cache.read_bytes() == archive_bytes()
        finally:
            release.set()
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=20)


def test_process_exit_releases_lock_and_retry_ignores_partial_file(cache):
    with serve_archive(archive_bytes(), pause=True) as (url, requests, started, release):
        ready = cache.parent / "ready"
        worker = subprocess.Popen(
            [sys.executable, "-c", _WORKER, str(cache.parent), url, str(ready)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert started.wait(20), "Interrupted transfer did not start"
            worker.kill()
            worker.communicate(timeout=20)
            assert not cache.exists()
            release.set()
            result = subprocess.run(
                [sys.executable, "-c", _WORKER, str(cache.parent), url, str(ready)],
                capture_output=True, text=True, timeout=20,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert cache.read_bytes() == archive_bytes()
            assert len(requests) == 2
        finally:
            release.set()
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=20)
