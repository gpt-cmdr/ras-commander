"""Contract checks for third-party notices, packaging, and ORCID metadata."""

from pathlib import Path
import re
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
NOTICES = REPO_ROOT / "THIRD_PARTY_NOTICES.md"

CANONICAL_ORCID = "0009-0009-3288-8204"
RETIRED_ORCID = "0009-0003-2907-1906"  # fails the ISO 7064 mod 11-2 checksum

# Heading fragment -> SPDX license the section must declare.
EXPECTED_LICENSES = {
    "RAS2FIM-2D": "BSD-3-Clause",
    "rashdf": "MIT",
    "pyHMT2D": "MIT",
    "pydsstools": "MIT",
    "rivia": "Apache-2.0",
    "dssrip2": "MIT",
}


def _orcid_checksum_ok(orcid: str) -> bool:
    """ISO 7064 mod 11-2 check used by ORCID iDs."""
    digits = orcid.replace("-", "")
    assert len(digits) == 16
    total = 0
    for char in digits[:-1]:
        total = (total + int(char)) * 2
    check = (12 - total % 11) % 11
    expected = "X" if check == 10 else str(check)
    return digits[-1] == expected


def _sections() -> dict:
    text = NOTICES.read_text(encoding="utf-8")
    parts = re.split(r"^## \d+\. ", text, flags=re.MULTILINE)[1:]
    return {part.splitlines()[0].strip(): part for part in parts}


def _section(fragment: str) -> str:
    matches = [body for title, body in _sections().items() if fragment in title]
    assert len(matches) == 1, f"expected one section for {fragment!r}"
    return matches[0]


def test_notices_file_exists_and_lists_seven_upstream_entries():
    assert NOTICES.is_file()
    sections = _sections()
    assert len(sections) == 7, list(sections)
    for fragment in [*EXPECTED_LICENSES, "FunkShuns"]:
        assert any(fragment in title for title in sections), fragment


@pytest.mark.parametrize("fragment,spdx", sorted(EXPECTED_LICENSES.items()))
def test_each_entry_declares_its_license(fragment, spdx):
    body = _section(fragment)
    assert re.search(rf"\*\*License:\*\*\s*\**{re.escape(spdx)}", body), (fragment, spdx)


def test_license_texts_are_reproduced():
    assert "Permission is hereby granted, free of charge" in _section("rashdf")
    assert "Permission is hereby granted, free of charge" in _section("pyHMT2D")
    assert "Permission is hereby granted, free of charge" in _section("pydsstools")
    assert "Permission is hereby granted, free of charge" in _section("dssrip2")
    assert "Copyright (c) 2024 fema-ffrd" in _section("rashdf")
    assert "Copyright (c) 2023 dssrip2 authors" in _section("dssrip2")
    assert "Neither the name of the copyright holder" in _section("RAS2FIM-2D")

    rivia = _section("rivia")
    assert "Apache License" in rivia and "Version 2.0, January 2004" in rivia
    assert "Copyright 2025 Gyan Basyal and WEST Consultants, Inc." in rivia
    assert "reverse-engineered from HEC-RAS" in rivia  # upstream NOTICE
    assert "not MIT-licensed" in rivia


def test_funkshuns_entry_documents_permission_not_a_license():
    body = _section("FunkShuns")
    assert "no separate license file" in body
    assert "explicit permission" in body
    assert "MIT license" in body
    assert "unByte" in body


def test_source_attributions_point_to_notices():
    rasutils = (REPO_ROOT / "ras_commander" / "RasUtils.py").read_text(encoding="utf-8")
    funk = rasutils.split("# From FunkShuns", 1)[1][:600]
    assert "explicit permission" in funk
    assert "THIRD_PARTY_NOTICES.md" in funk

    monolith = (REPO_ROOT / "ras_commander" / "dss" / "_hec_monolith.py").read_text(
        encoding="utf-8"
    )
    assert "THIRD_PARTY_NOTICES.md" in monolith[:600]


def test_readme_links_notices_and_lists_correct_licenses():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "](THIRD_PARTY_NOTICES.md)" in readme
    assert re.search(r"rivia[^.\n]*\*\*Apache-2\.0\*\*", readme)
    assert not re.search(r"rivia`?\]?(\([^)]*\))?\s*\(MIT", readme)
    assert re.search(r"dssrip2`\]\([^)]*\) \(MIT\)", readme)


def test_notices_are_declared_for_sdist_and_wheel():
    manifest = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    setup_text = (REPO_ROOT / "setup.py").read_text(encoding="utf-8")

    for name in (
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "ras_commander/fim/THIRD_PARTY_NOTICES.md",
    ):
        assert f"include {name}" in manifest, name
        assert f'"{name}"' in setup_text, name
    assert "license_files=[" in setup_text
    compile(setup_text, "setup.py", "exec")  # syntax check only; never executed


def test_notices_have_no_local_paths_or_secrets():
    text = NOTICES.read_text(encoding="utf-8")
    assert not re.search(r"(?<![A-Za-z])[A-Za-z]:[\\/]", text)
    assert not re.search(r"(?i)(api[_-]?key|token|password|secret)\s*[:=]", text)


def test_citation_orcid_is_canonical_and_valid():
    citation = (REPO_ROOT / "CITATION.cff").read_text(encoding="utf-8")
    orcids = re.findall(r"orcid:\s*https://orcid\.org/([0-9X-]{19})", citation)
    assert orcids == [CANONICAL_ORCID]
    assert _orcid_checksum_ok(CANONICAL_ORCID)
    assert not _orcid_checksum_ok(RETIRED_ORCID)  # documents why it was retired
    assert RETIRED_ORCID not in citation


def test_retired_orcid_is_not_tracked_anywhere():
    result = subprocess.run(
        ["git", "grep", "-l", "-F", RETIRED_ORCID, "--", ".", ":!tests/test_third_party_notices.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        pytest.skip("git grep unavailable")
    assert result.stdout.strip() == ""
