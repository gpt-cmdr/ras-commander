"""``GeomMesh.fix_bc_conflicts`` on the global BC table layout HEC-RAS writes.

HEC-RAS stores 2D BC lines in ``Geometry/Boundary Condition Lines``.
``detect_bc_conflicts`` reads that layout; ``fix_bc_conflicts`` reads and
writes only per-area ``BC Lines`` groups. It previously returned an empty
``BCFixResult`` on real files, which looks like "no conflicts". It must now
refuse explicitly and leave the file unchanged.

Uses the committed real excerpt ``tests/fixtures/bc_conflicts`` (BaldEagleDamBrk
plan 18, HEC-RAS 7.0.1), which has three known conflicts at a 100,000 ft cell
size. Follow-up to closed PR #609 and merged PR #765.
"""
import hashlib
import shutil
from pathlib import Path

import h5py
import pytest

from ras_commander.geom import GeomMesh

FIXTURE = Path(__file__).parent / "fixtures" / "bc_conflicts" / "BaldEagleDamBrk.p18.bclines.hdf"
BC = "Geometry/Boundary Condition Lines"


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def excerpt(tmp_path):
    path = tmp_path / FIXTURE.name
    shutil.copy2(FIXTURE, path)
    return path


def test_excerpt_has_global_layout_and_detected_conflicts(excerpt):
    """Precondition: the global layout holds real conflicts that detection finds."""
    with h5py.File(excerpt, "r") as hdf:
        assert BC in hdf and len(hdf[BC]["Attributes"]) > 0
        assert not any(
            "BC Lines" in hdf[f"Geometry/2D Flow Areas/{name}"]
            for name in hdf["Geometry/2D Flow Areas"]
            if isinstance(hdf[f"Geometry/2D Flow Areas/{name}"], h5py.Group)
        )
    assert len(GeomMesh.detect_bc_conflicts(excerpt, 100000.0)) == 3


@pytest.mark.parametrize("as_string", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_fix_refuses_global_layout_without_modifying(excerpt, dry_run, as_string):
    before = _sha(excerpt)
    argument = str(excerpt) if as_string else excerpt
    with pytest.raises(NotImplementedError, match="Geometry/Boundary Condition Lines") as info:
        GeomMesh.fix_bc_conflicts(argument, cell_size=100000.0, dry_run=dry_run)
    assert "detect_bc_conflicts" in str(info.value)
    assert _sha(excerpt) == before
    assert sorted(p.name for p in excerpt.parent.iterdir()) == [excerpt.name]


def test_fix_refuses_mixed_layout(excerpt):
    """A per-area group must not hide global lines and yield a partial repair."""
    with h5py.File(excerpt, "r+") as hdf:
        feature = hdf.create_group("Geometry/2D Flow Areas/BaldEagleCr/BC Lines/Legacy")
        feature.create_dataset("Coordinates", data=[[0.0, 0.0], [1.0, 1.0]])
        feature.attrs["Type"] = "Normal Depth"
    before = _sha(excerpt)
    with pytest.raises(NotImplementedError, match="Geometry/Boundary Condition Lines"):
        GeomMesh.fix_bc_conflicts(excerpt, cell_size=100000.0)
    assert _sha(excerpt) == before


def test_empty_global_table_is_not_rejected(excerpt):
    """A global table with no BC lines has nothing to repair."""
    with h5py.File(excerpt, "r+") as hdf:
        del hdf[BC]
        hdf.create_group(BC)
    result = GeomMesh.fix_bc_conflicts(excerpt, cell_size=100000.0)
    assert result.conflicts_found == 0 and not result.modified_hdf


def test_detect_unchanged_on_global_layout(excerpt):
    """detect_bc_conflicts keeps #765 behaviour on the same file."""
    conflicts = GeomMesh.detect_bc_conflicts(excerpt, 100000.0)
    assert [c.face_id for c in conflicts] == [61, 670, 745]
