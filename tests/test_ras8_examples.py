"""Tests for Ras8Examples.

Offline tests use catalog entries shaped like ``ras sample list --format Json``
output from build 0.1.0.5048 and a fake download. The live test downloads
HEC's 1 MB "Tabletop" sample and runs only with
``RAS_COMMANDER_RUN_RAS8_LIVE=1``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from ras_commander.ras8 import Ras8Cli, Ras8Examples, Ras8Install, Ras8NotFoundError, init_ras8_project
from ras_commander.schemas import DATAFRAME_SCHEMAS

ENTRIES = [
    {
        "Title": "Muncie 2025",
        "Description": "Demo.\n  ",
        "Tags": ["2D"],
        "PublishDate": "2024-09-30T13:36:58.000-04:00",
        "Server": "https://s3.hecdev.net",
        "Bucket": "ras-public-examples",
        "ManifestJSONKey": "Muncie 2025-2024-Sep-30 10-36-58.json",
    },
    {
        "Title": "Muncie 2025",
        "Description": "Demo.",
        "Tags": ["2D"],
        "PublishDate": "2024-09-30T13:37:23.623084-04:00",
        "Server": "https://s3.hecdev.net",
        "Bucket": "ras-public-examples",
        "ManifestJSONKey": "Muncie 2025-2024-Sep-30 10-37-23.json",
    },
    {
        "Title": "Tabletop",
        "Description": None,
        "Tags": ["2D", "Teaching"],
        "PublishDate": "2024-04-23T00:23:37-04:00",
        "Server": "https://s3.hecdev.net",
        "Bucket": "ras-public-examples",
        "ManifestJSONKey": "Tabletop-2024-Apr-22 21-23-37.json",
    },
]

FILES = {"Tabletop.ras": b"<Project />", "Plans/Pl1.h5": b"plan"}


@pytest.fixture
def examples(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Ras8Examples, "examples_dir", tmp_path / "cache_root")
    monkeypatch.setattr(Ras8Examples, "catalog_file", tmp_path / "cache_root" / "catalog.json")
    monkeypatch.setattr(Ras8Examples, "projects_dir", tmp_path / "projects")
    monkeypatch.setattr(Ras8Examples, "_catalog_df", None)
    monkeypatch.setattr(Ras8Examples, "PROJECT_STATUS", {"Tabletop": "fails: boundary condition window"})
    calls = []

    def sample_list(**kwargs):
        calls.append("list")
        return ENTRIES

    def manifest(files):
        return [
            {"Filename": name.replace("/", "\\"), "Length": len(data), "SHA256": hashlib.sha256(data).hexdigest().upper()}
            for name, data in files.items()
        ]

    def run(args, **kwargs):
        calls.append(list(args[:3]))
        info = {"Details": {"ManifestJSONKey": "Tabletop-2024-Apr-22 21-23-37.json"}, "Files": manifest(FILES)}

        class Result:
            def json(self):
                return info

        return Result()

    def sample_pull(title, directory, force=False, **kwargs):
        calls.append(("pull", title))
        for name, data in FILES.items():
            path = Path(directory) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    monkeypatch.setattr(Ras8Cli, "sample_list", staticmethod(sample_list))
    monkeypatch.setattr(Ras8Cli, "run", staticmethod(run))
    monkeypatch.setattr(Ras8Cli, "sample_pull", staticmethod(sample_pull))
    return calls


def test_catalog_keeps_newest_entry_and_caches(examples):
    catalog = Ras8Examples.get_example_projects()
    assert list(catalog["Project"]) == ["Muncie 2025", "Tabletop"]
    muncie = catalog.set_index("Project").loc["Muncie 2025"]
    assert muncie["ManifestKey"] == "Muncie 2025-2024-Sep-30 10-37-23.json"
    assert muncie["Description"] == "Demo."
    assert catalog.set_index("Project").loc["Tabletop", "Status"].startswith("fails")
    assert Ras8Examples.list_categories() == ["2D", "Teaching"]
    assert Ras8Examples.list_projects("teaching") == ["Tabletop"]

    # A second session reads the cached catalog without contacting HEC.
    Ras8Examples._catalog_df = None
    Ras8Examples.get_example_projects()
    assert examples.count("list") == 1

    columns = DATAFRAME_SCHEMAS["ras8_examples_catalog"]["columns"]
    assert list(catalog.columns) == [c["name"] for c in columns]
    assert [str(d) for d in catalog.dtypes] == [c["dtype"] for c in columns]


def test_extract_downloads_once_verifies_and_copies(examples, caplog):
    first = Ras8Examples.extract_project("tabletop")
    assert first == Ras8Examples.projects_dir / "Tabletop"
    assert (first / "Plans" / "Pl1.h5").read_bytes() == b"plan"
    assert not (first / "ras-commander-manifest.json").exists()
    assert "boundary condition window" in caplog.text

    (first / "Plans" / "Pl1.h5").write_bytes(b"edited")
    again = Ras8Examples.extract_project(["Tabletop"], suffix="run 2")
    assert again == [Ras8Examples.projects_dir / "Tabletop_run_2"]
    assert (again[0] / "Plans" / "Pl1.h5").read_bytes() == b"plan"
    assert examples.count(("pull", "Tabletop")) == 1
    assert Ras8Examples.is_project_extracted("Tabletop")

    catalog = Ras8Examples.get_example_projects()
    row = catalog.set_index("Project").loc["Tabletop"]
    assert (row["File_Count"], row["Size_Bytes"]) == (2, sum(len(v) for v in FILES.values()))

    Ras8Examples.clean_projects_directory()
    assert not Ras8Examples.is_project_extracted("Tabletop")


def test_download_rejects_corrupt_files(examples, monkeypatch):
    def bad_pull(title, directory, force=False, **kwargs):
        for name, data in FILES.items():
            path = Path(directory) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data[::-1] + b"x")

    monkeypatch.setattr(Ras8Cli, "sample_pull", staticmethod(bad_pull))
    with pytest.raises(RuntimeError, match="failed verification"):
        Ras8Examples.download_project("Tabletop")
    assert not Ras8Examples._cache_folder("Tabletop-2024-Apr-22 21-23-37.json").exists()


def test_manifest_paths_are_portable_and_contained(tmp_path: Path):
    (tmp_path / "Plans").mkdir()
    (tmp_path / "Plans" / "Pl1.h5").write_bytes(b"plan")
    ok = {"Filename": r"Plans\Pl1.h5", "Length": 4}
    assert Ras8Examples._verify(tmp_path, [ok]) == []
    bad = [{"Filename": r"..\outside.h5", "Length": 1}, {"Filename": r"C:\x.h5", "Length": 1}]
    assert [p.split()[0] for p in Ras8Examples._verify(tmp_path, bad)] == ["unsafe", "unsafe"]


def test_concurrent_download_keeps_the_finished_cache(examples, monkeypatch):
    cache = Ras8Examples._cache_folder("Tabletop-2024-Apr-22 21-23-37.json")
    pull = Ras8Cli.sample_pull

    def racing_pull(title, directory, force=False, **kwargs):
        # Another worker finishes first while this one is still downloading.
        pull(title, cache, force=force)
        (cache / "ras-commander-manifest.json").write_text("{}", encoding="utf-8")
        pull(title, directory, force=force)

    monkeypatch.setattr(Ras8Cli, "sample_pull", staticmethod(racing_pull))
    assert Ras8Examples.download_project("Tabletop") == cache
    assert (cache / "Plans" / "Pl1.h5").read_bytes() == b"plan"
    assert [p.name for p in cache.parent.iterdir() if ".partial" in p.name] == []


def test_unknown_project(examples):
    with pytest.raises(ValueError, match="not found"):
        Ras8Examples.extract_project("Nope")


def _live_install():
    try:
        return Ras8Install.resolve()
    except Ras8NotFoundError:
        return None


@pytest.mark.integration
@pytest.mark.real_ras
@pytest.mark.network
@pytest.mark.skipif(
    os.environ.get("RAS_COMMANDER_RUN_RAS8_LIVE") != "1" or _live_install() is None,
    reason="Set RAS_COMMANDER_RUN_RAS8_LIVE=1 with a Ras8 install to run",
)
def test_live_extract_tabletop(tmp_path: Path):
    assert "Tabletop" in Ras8Examples.list_projects()
    folder = Ras8Examples.extract_project("Tabletop", output_path=tmp_path)
    ras8 = init_ras8_project(folder)
    assert list(ras8.plan_df["plan_name"]) == ["Pl1"]
    assert ras8.plan_df.loc[0, "geometry_name"] == "g2"
