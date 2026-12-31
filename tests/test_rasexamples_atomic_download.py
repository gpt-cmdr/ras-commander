"""Exercise example-cache transfers with real ZIP files and a loopback server.

These tests cover file-cache behavior, not HEC-RAS model semantics or execution.
"""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import io
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import zipfile

import pytest

from ras_commander import RasExamples


@pytest.fixture(autouse=True)
def download_dependencies(request):
    filesystem_tests = (
        "test_valid_cache_needs_no_writable_lock_or_requests",
        "test_dangling_cache_link_",
        "test_valid_cache_directory_link_",
        "test_cache_directory_blocked_",
    )
    if not request.node.name.startswith(filesystem_tests):
        pytest.importorskip("requests")


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(RasExamples, "_user_data_dir", tmp_path)
    monkeypatch.setattr(RasExamples, "csv_file_path", tmp_path / "index.csv")
    monkeypatch.setattr(RasExamples, "_zip_file_path", None)
    monkeypatch.setattr(RasExamples, "_folder_df", None)
    return tmp_path / "Example_Projects_7_0.zip"


def archive_bytes(project="Project", padding=0):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            zipfile.ZipInfo(f"Category/{project}/example.prj"),
            "synthetic cache fixture" + "x" * padding,
        )
    return stream.getvalue()


@pytest.fixture
def filesystem_cache(cache, monkeypatch):
    """Keep filesystem checks independent of installed archives and downloads."""
    examples_module = importlib.import_module("ras_commander.RasExamples")
    monkeypatch.setattr(RasExamples, "_legacy_dir", cache.parent / "no-legacy-cache")

    def unexpected_download(*args, **kwargs):
        pytest.fail("Filesystem cache checks must not download an archive")

    monkeypatch.setattr(examples_module, "_download_example_archive", unexpected_download)
    return cache


@pytest.fixture(params=["symlink", "junction"])
def cache_link(filesystem_cache, monkeypatch, request):
    """Create a real directory link without touching the user's cache."""
    target = filesystem_cache.parent / "target"
    target.mkdir()
    link = filesystem_cache.parent / "examples"
    if request.param == "junction":
        if sys.platform != "win32":
            pytest.skip("NTFS junctions require Windows")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            if sys.platform == "win32" and exc.winerror == 1314:
                pytest.skip("Creating Windows directory symlinks requires a privilege")
            raise
    monkeypatch.setattr(RasExamples, "_user_data_dir", link)
    monkeypatch.setattr(RasExamples, "csv_file_path", link / "index.csv")
    try:
        yield link, target
    finally:
        if request.param == "junction":
            os.rmdir(link)
        else:
            link.unlink()


@pytest.mark.parametrize("operation", ["download", "extract"])
def test_dangling_cache_link_reports_target_and_preserves_link(cache_link, operation):
    link, target = cache_link
    target.rmdir()
    original_target = link.readlink()

    with pytest.raises(FileNotFoundError) as caught:
        if operation == "download":
            RasExamples.get_example_projects()
        else:
            RasExamples.extract_project("Project")

    message = str(caught.value)
    assert str(link) in message
    assert str(original_target) in message
    assert "Restore the target" in message
    assert "remove only the link" in message
    assert link.readlink() == original_target
    assert not target.exists()

    target.mkdir()
    (target / "Example_Projects_7_0.zip").write_bytes(archive_bytes())
    RasExamples.get_example_projects()
    assert RasExamples.list_categories() == ["Category"]
    assert link.readlink() == original_target


def test_valid_cache_directory_link_is_reused(cache_link):
    link, target = cache_link
    payload = archive_bytes()
    (target / "Example_Projects_7_0.zip").write_bytes(payload)
    RasExamples.get_example_projects()
    assert RasExamples.list_categories() == ["Category"]
    assert (link / "Example_Projects_7_0.zip").read_bytes() == payload
    assert not list(target.glob("*.lock"))


def test_cache_directory_blocked_by_regular_file_keeps_original_error(filesystem_cache, monkeypatch):
    obstruction = filesystem_cache.parent / "examples"
    obstruction.write_text("keep this file", encoding="utf-8")
    monkeypatch.setattr(RasExamples, "_user_data_dir", obstruction)
    with pytest.raises(FileExistsError):
        RasExamples.get_example_projects()
    assert obstruction.read_text(encoding="utf-8") == "keep this file"


@contextmanager
def serve_archive(payload, *, pause=False, status=200, advertised_size=None, pause_timeout=20):
    started = threading.Event()
    release = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = payload(self.path) if callable(payload) else payload
            self.send_response(status)
            self.send_header("Content-Length", str(
                len(body) if advertised_size is None else advertised_size
            ))
            self.end_headers()
            split = len(body) // 2
            try:
                self.wfile.write(body[:split])
                self.wfile.flush()
                started.set()
                if pause:
                    release.wait(pause_timeout)
                self.wfile.write(body[split:])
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


@pytest.mark.parametrize("damage", ["truncated", "bad-directory"])
def test_replaces_an_incomplete_legacy_cache(cache, monkeypatch, damage):
    payload = archive_bytes()
    cache.write_bytes(payload[:30] if damage == "truncated" else payload.replace(b"PK\x01\x02", b"NOPE"))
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


def test_stalled_transfer_times_out_cleans_up_and_allows_retry(cache, monkeypatch):
    module = importlib.import_module("ras_commander.RasExamples")
    monkeypatch.setattr(module, "_EXAMPLE_DOWNLOAD_TIMEOUT", (0.5, 0.1), raising=False)
    requests_module = pytest.importorskip("requests")
    with serve_archive(archive_bytes(), pause=True, pause_timeout=1) as (url, _, __, release):
        monkeypatch.setattr(RasExamples, "base_url", url)
        try:
            with pytest.raises(requests_module.exceptions.RequestException):
                RasExamples.get_example_projects()
        finally:
            release.set()
    assert not cache.exists()
    assert not list(cache.parent.glob("*.part"))
    with serve_archive(archive_bytes()) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        RasExamples.get_example_projects()
    assert len(requests) == 1
    assert zipfile.is_zipfile(cache)


def test_concurrent_versions_keep_their_own_archive_and_index(cache, monkeypatch):
    module = importlib.import_module("ras_commander.RasExamples")
    lock = module._example_archive_lock
    first_locked = threading.Event()
    second_transfer = threading.Event()
    selected = []

    @contextmanager
    def scheduled_lock(path):
        with lock(path):
            if path.name == cache.name:
                first_locked.set()
                # Before the fix, the second version can replace the active
                # class path while the first call still holds its own ZIP lock.
                second_transfer.wait(1)
            yield

    original_load = RasExamples._load_project_data

    def record_index(cls):
        original_load()
        selected.append((cls._zip_file_path.name, cls.list_projects("Category")))

    def payload(path):
        if path.endswith("Example_Projects_6_6.zip"):
            second_transfer.set()
            return archive_bytes("Version66")
        return archive_bytes("Version70")

    monkeypatch.setattr(module, "_example_archive_lock", scheduled_lock)
    monkeypatch.setattr(RasExamples, "_load_project_data", classmethod(record_index))
    with serve_archive(payload) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(RasExamples.get_example_projects, "7.0")
            assert first_locked.wait(5)
            second = pool.submit(RasExamples.get_example_projects, "6.6")
            first.result(timeout=10)
            second.result(timeout=10)
    assert cache.read_bytes() == archive_bytes("Version70")
    assert (cache.parent / "Example_Projects_6_6.zip").read_bytes() == archive_bytes("Version66")
    assert set((path, tuple(projects)) for path, projects in selected) == {
        (cache.name, ("Version70",)), ("Example_Projects_6_6.zip", ("Version66",))
    }
    assert len(requests) == 2


def test_extract_project_repairs_incomplete_discovered_cache(cache, monkeypatch):
    cache.write_bytes(archive_bytes()[:30])
    monkeypatch.setattr(RasExamples, "_legacy_dir", cache.parent / "no-legacy-cache")
    with serve_archive(archive_bytes()) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        project = RasExamples.extract_project("Project", output_path=cache.parent / "extracted")
    assert (project / "example.prj").read_text() == "synthetic cache fixture"
    assert len(requests) == 1


@pytest.mark.parametrize("entry_point", ["download", "extract"])
def test_unreadable_cached_filenames_are_replaced(cache, monkeypatch, entry_point):
    cache.write_bytes(archive_bytes("Café").replace("é".encode("utf-8"), b"\xff\xff"))
    # The fixture has an intact ZIP end record but an undecodable UTF-8 name.
    assert zipfile.is_zipfile(cache)
    with pytest.raises(UnicodeDecodeError):
        zipfile.ZipFile(cache)
    monkeypatch.setattr(RasExamples, "_legacy_dir", cache.parent / "no-legacy-cache")
    with serve_archive(archive_bytes()) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        if entry_point == "download":
            RasExamples.get_example_projects()
        else:
            project = RasExamples.extract_project("Project", output_path=cache.parent / "extracted")
            assert (project / "example.prj").read_text() == "synthetic cache fixture"
    assert len(requests) == 1
    assert cache.read_bytes() == archive_bytes()


def test_extraction_initialization_waits_for_active_download(cache, monkeypatch):
    module = importlib.import_module("ras_commander.RasExamples")
    lock = module._example_archive_lock
    find = RasExamples._find_zip_file
    acquired = threading.Event()
    release = threading.Event()
    discovered = threading.Event()

    @contextmanager
    def paused_lock(path):
        with lock(path):
            acquired.set()
            assert release.wait(5), "Download was not released by the test"
            yield

    def observe_discovery(cls):
        find()
        discovered.set()

    monkeypatch.setattr(module, "_example_archive_lock", paused_lock)
    monkeypatch.setattr(RasExamples, "_find_zip_file", classmethod(observe_discovery))
    monkeypatch.setattr(RasExamples, "_legacy_dir", cache.parent / "no-legacy-cache")
    with serve_archive(archive_bytes()) as (url, requests, _, __):
        monkeypatch.setattr(RasExamples, "base_url", url)
        with ThreadPoolExecutor(max_workers=2) as pool:
            getter = pool.submit(RasExamples.get_example_projects)
            try:
                assert acquired.wait(5)
                extractor = pool.submit(
                    RasExamples.extract_project, "Project", output_path=cache.parent / "extracted"
                )
                # Discovery must not reset the selected path while the getter
                # is paused between lock acquisition and temporary-file creation.
                premature_discovery = discovered.wait(0.5)
            finally:
                release.set()
            getter.result(timeout=10)
            project = extractor.result(timeout=10)
    assert not premature_discovery
    assert (project / "example.prj").read_text() == "synthetic cache fixture"
    assert RasExamples._zip_file_path == cache
    assert RasExamples.list_projects("Category") == ["Project"]
    assert len(requests) == 1


_WORKER = """
from pathlib import Path
import os, sys
from ras_commander import RasExamples
root = Path(sys.argv[1])
RasExamples._user_data_dir = root
RasExamples.csv_file_path = root / 'index.csv'
RasExamples.base_url = sys.argv[2]
blocked = Path(sys.argv[3] + '.blocked')
if os.name == 'nt':
    import errno, msvcrt
    original_lock = msvcrt.locking
    def observe_lock(fd, operation, size):
        try:
            return original_lock(fd, operation, size)
        except OSError as exc:
            if operation == msvcrt.LK_NBLCK and exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                blocked.touch()
            raise
    msvcrt.locking = observe_lock
else:
    import fcntl
    original_lock = fcntl.flock
    def observe_lock(fd, operation):
        if operation == fcntl.LOCK_EX:
            try:
                return original_lock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                blocked.touch()
        return original_lock(fd, operation)
    fcntl.flock = observe_lock
Path(sys.argv[3]).touch()
RasExamples.get_example_projects()
assert RasExamples.list_categories() == ['Category']
"""


def wait_for_file(path):
    deadline = time.monotonic() + 20
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists(), "Download worker did not reach the cache call"


def wait_for_partial_file(cache):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if any(path.stat().st_size > 0 for path in cache.parent.glob("*.part")):
            return
        time.sleep(0.02)
    pytest.fail("Download worker did not write a temporary archive")


def test_parallel_processes_wait_for_one_complete_download(cache):
    workers = []
    payload = archive_bytes(padding=4 * 1024 * 1024)
    with serve_archive(payload, pause=True) as (url, requests, started, release):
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
                    wait_for_partial_file(cache)
            wait_for_file(cache.parent / "ready-1.blocked")
            # The second caller must wait while the first response is incomplete.
            with pytest.raises(subprocess.TimeoutExpired):
                workers[1].wait(timeout=0.5)
            assert not cache.exists()
            release.set()
            for worker in workers:
                stdout, stderr = worker.communicate(timeout=20)
                assert worker.returncode == 0, stdout + stderr
            assert len(requests) == 1
            assert cache.read_bytes() == payload
        finally:
            release.set()
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                worker.communicate(timeout=20)


def test_process_exit_releases_lock_and_retry_ignores_partial_file(cache):
    payload = archive_bytes(padding=4 * 1024 * 1024)
    with serve_archive(payload, pause=True) as (url, requests, started, release):
        ready = cache.parent / "ready"
        worker = subprocess.Popen(
            [sys.executable, "-c", _WORKER, str(cache.parent), url, str(ready)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            assert started.wait(20), "Interrupted transfer did not start"
            wait_for_partial_file(cache)
            assert not cache.exists()
            worker.kill()
            worker.communicate(timeout=20)
            assert not cache.exists()
            release.set()
            result = subprocess.run(
                [sys.executable, "-c", _WORKER, str(cache.parent), url, str(ready)],
                capture_output=True, text=True, timeout=20,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert cache.read_bytes() == payload
            assert len(requests) == 2
        finally:
            release.set()
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=20)
