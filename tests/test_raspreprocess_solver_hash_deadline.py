"""Bound solver-creation handoff hashing by the deadline and owned cancellation."""

import hashlib
import io
import math
import time
from pathlib import Path

import pytest

from ras_commander import RasPreprocess


class _SlowReader(io.BytesIO):
    """A file whose every read takes ``delay`` seconds."""

    def __init__(self, data: bytes, delay: float):
        super().__init__(data)
        self.delay = delay
        self.reads = 0

    def read(self, size=-1):
        self.reads += 1
        time.sleep(self.delay)
        return super().read(size)


def _patch_slow_open(monkeypatch, delay):
    readers = []

    def fake_open(self, mode="r", *args, **kwargs):
        reader = _SlowReader(b"x" * (64 * 1024), delay)
        readers.append(reader)
        return reader

    monkeypatch.setattr(Path, "open", fake_open)
    return readers


def test_bounded_hash_matches_hashlib_when_unlimited(tmp_path):
    path = tmp_path / "artifact.bin"
    data = bytes(range(256)) * 9000
    path.write_bytes(data)
    digest = RasPreprocess._file_sha256_bounded(path, math.inf, chunk_size=4096)
    assert digest == hashlib.sha256(data).hexdigest()


def test_bounded_hash_stops_between_chunks_at_deadline(monkeypatch):
    readers = _patch_slow_open(monkeypatch, delay=0.05)
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="hashing the solver handoff"):
        RasPreprocess._file_sha256_bounded(
            Path("slow.hdf"), started + 0.2, chunk_size=1024,
        )
    elapsed = time.monotonic() - started
    # 64 chunks would take 3.2 s; the deadline stops it after ~4 reads.
    assert elapsed < 1.0
    assert 1 <= readers[0].reads < 64


def test_bounded_hash_stops_between_chunks_when_cancelled(monkeypatch):
    readers = _patch_slow_open(monkeypatch, delay=0.01)
    cancelled = iter([False, False, True])
    with pytest.raises(InterruptedError, match="cancelled"):
        RasPreprocess._file_sha256_bounded(
            Path("slow.hdf"), math.inf, lambda: next(cancelled), chunk_size=1024,
        )
    # One check before open, one before the single completed read, then cancel.
    assert readers[0].reads == 1


def test_handoff_hash_honors_deadline_between_files(tmp_path, monkeypatch):
    paths = tuple(tmp_path / name for name in ("Demo.p03.tmp.hdf", "Demo.b03", "Demo.x03"))
    for path in paths:
        path.write_bytes(b"data")
    monkeypatch.setattr(RasPreprocess, "_preprocessing_artifacts_ready", staticmethod(lambda *a, **k: True))
    monkeypatch.setattr(RasPreprocess, "_wait_stopped_artifacts_quiet", staticmethod(lambda *a, **k: True))
    hashed = []
    now = 0
    deadline = 15
    monkeypatch.setattr(time, "monotonic", lambda: now)

    def slow_hash(path, deadline_arg, cancelled=None):
        nonlocal now
        assert deadline_arg == deadline
        if time.monotonic() >= deadline_arg:
            raise TimeoutError("Preprocessing timed out while hashing the solver handoff")
        hashed.append(path.name)
        now += 10
        return "0" * 64

    monkeypatch.setattr(RasPreprocess, "_file_sha256_bounded", staticmethod(slow_hash))
    with pytest.raises(TimeoutError):
        RasPreprocess._hash_solver_creation_handoff(paths, {}, deadline)
    assert hashed == ["Demo.p03.tmp.hdf", "Demo.b03"]


def test_handoff_hash_returns_promptly_when_cancelled(tmp_path, monkeypatch):
    paths = tuple(tmp_path / name for name in ("Demo.p03.tmp.hdf", "Demo.b03", "Demo.x03"))
    for path in paths:
        path.write_bytes(b"data")
    monkeypatch.setattr(RasPreprocess, "_preprocessing_artifacts_ready", staticmethod(lambda *a, **k: True))
    readers = _patch_slow_open(monkeypatch, delay=0.05)
    started = time.monotonic()
    with pytest.raises(InterruptedError):
        RasPreprocess._hash_solver_creation_handoff(paths, {}, math.inf, lambda: True)
    # Cancellation stops the 10 s quiescence wait and every hash read at once.
    assert time.monotonic() - started < 1.0
    assert all(reader.reads == 0 for reader in readers)


@pytest.mark.parametrize("stop", ["cancelled", "deadline"])
def test_bounded_hash_never_opens_after_stop(monkeypatch, stop):
    opened = []

    def fake_open(self, *args, **kwargs):
        opened.append(self)
        raise AssertionError("opened a file after cancellation or deadline")

    monkeypatch.setattr(Path, "open", fake_open)
    if stop == "cancelled":
        expected, deadline, cancelled = InterruptedError, math.inf, (lambda: True)
    else:
        expected, deadline, cancelled = TimeoutError, time.monotonic() - 1, None
    with pytest.raises(expected):
        RasPreprocess._file_sha256_bounded(Path("slow.hdf"), deadline, cancelled)
    assert opened == []
