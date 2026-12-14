"""Regression coverage for DBNull returned by the isolated RASMapper worker."""

import pandas as pd
import pytest

from ras_commander import _landcover_native as native


@pytest.mark.parametrize(
    "requested,saved,accepted",
    [(-9999.0, None, True), (77.0, None, False),
     (-9999.0, 0.0, False), (-9999.0, -9999.0, True)],
)
def test_null_readback_only_matches_explicit_unset(
    tmp_path, monkeypatch, requested, saved, accepted,
):
    path = tmp_path / "Infiltration.hdf"
    path.write_bytes(b"original")

    def edit_table(install, operation, arguments, *, cwd):
        assert operation == "edit_classification_table"
        assert arguments["updates"] == [{"Name": "A", "Curve Number": requested}]
        path.write_bytes(b"native save")
        return {
            "columns": ["Name", "Curve Number"],
            "after": [{"Name": "A", "Curve Number": saved}],
            "properties": {},
        }

    monkeypatch.setattr(native, "find_hecras_install", lambda version: tmp_path)
    monkeypatch.setattr(native, "run_rasmapper_request", edit_table)
    updates = pd.DataFrame({"Name": ["A"], "Curve Number": [requested]})

    if accepted:
        result = native.set_classification_parameters(
            path, updates, layer_type="infiltration_scs", hecras_version="7.0.1"
        )
        assert result.loc[0, "Curve Number"] == requested
        assert path.read_bytes() == b"native save"
    else:
        with pytest.raises(RuntimeError, match="did not persist"):
            native.set_classification_parameters(
                path, updates, layer_type="infiltration_scs", hecras_version="7.0.1"
            )
        assert path.read_bytes() == b"original"
