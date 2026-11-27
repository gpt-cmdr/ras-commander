"""Regression coverage for precompute HDF comparison semantics."""

import h5py
import numpy as np

from ras_commander._precompute_compare import compare_hdf


def test_exact_values_metadata_exceptions_and_storage(tmp_path):
    native, rust = (tmp_path / name for name in ("native.hdf", "rust.hdf"))
    for path, current in ((native, False), (rust, True)):
        with h5py.File(path, "w") as f:
            d = f.create_dataset("flow", data=[-0.0, 2.0], chunks=True if current else None)
            d.attrs["Date Processed"] = "different timestamp" if current else "timestamp"
            d.attrs["Names"] = np.asarray(["PÃ©rimÃ¨tre", "Reach"], dtype=h5py.string_dtype())
            d.attrs.create("Units", b"cfs", dtype="S8")
            f["hard link"] = d
            f["same soft link"] = h5py.SoftLink("/flow")
            f["empty"] = h5py.Empty("f4")
    assert not compare_hdf(native, rust)["equivalent"]
    report = compare_hdf(native, rust, ignored_attributes=[("/flow", "Date Processed")])
    assert report["equivalent"]
    assert report["ignored_attribute_differences"] == [
        {"attribute": ["/flow", "Date Processed"], "reason": "value"}
    ]
    assert "layout" in report["storage_differences"]["/flow"]

    with h5py.File(rust, "r+") as f:
        f["flow"][0] = 0.0
        f.attrs["Date Processed"] = "root attribute stays subject to parity"
        del f["hard link"]
        f["hard link"] = h5py.SoftLink("/flow")
    report = compare_hdf(native, rust, ignored_attributes=[("/flow", "Date Processed")])
    assert not report["equivalent"]
    assert report["payload_differences"]["/flow"]["first_indexes"] == [[0]]
    assert report["attribute_differences"][0]["attribute"] == ["/", "Date Processed"]
    assert report["link_differences"][0]["path"] == "/hard link"


def test_multidimensional_tiles_and_compound_fields(tmp_path, monkeypatch):
    from ras_commander import _precompute_compare

    monkeypatch.setattr(_precompute_compare, "_BLOCK_BYTES", 28)
    native, rust = (tmp_path / name for name in ("native.hdf", "rust.hdf"))
    dtype = np.dtype({"names": ["tag", "face"], "formats": ["S4", ("<f4", (2,))],
                      "offsets": [0, 8], "itemsize": 20})
    for path, current in ((native, False), (rust, True)):
        values = np.zeros((2, 5), dtype=dtype)
        values[1, 4]["face"] = [1.0, -0.0 if current else 0.0]
        with h5py.File(path, "w") as f:
            f["/Results/Faces"] = values
    report = compare_hdf(native, rust, subtree="/Results")
    assert report["payload_differences"]["/Results/Faces"] == {
        "differing_values": 1, "first_indexes": [[1, 4]], "max_finite_abs_difference": None
    }


def test_scalar_vlen_and_dataset_attribute_type_comparisons(tmp_path):
    native, rust = (tmp_path / name for name in ("native.hdf", "rust.hdf"))
    for path, current in ((native, False), (rust, True)):
        with h5py.File(path, "w") as f:
            d = f.create_dataset("series", shape=(), dtype=h5py.vlen_dtype(np.dtype("i4")))
            d[()] = np.arange(3 if current else 2, dtype="i4")
            d.attrs["N"] = np.int64(2) if current else np.int32(2)
            f["variable names"] = np.asarray(["A", "C" if current else "B"], dtype=h5py.string_dtype())
    report = compare_hdf(native, rust)
    assert report["attribute_differences"] == [
        {"attribute": ["/series", "N"], "reason": "type_or_shape"}
    ]
    assert report["payload_differences"]["/series"]["first_indexes"] == [[]]
    assert report["payload_differences"]["/variable names"]["first_indexes"] == [[1]]


def test_hard_group_cycles_and_external_links(tmp_path):
    native, rust = (tmp_path / name for name in ("native.hdf", "rust.hdf"))
    for path in (native, rust):
        with h5py.File(path, "w") as f:
            grp = f.create_group("g")
            grp["self"] = grp
            f["g alias"] = grp
            grp["dependency"] = h5py.ExternalLink("missing.hdf", "/target")
    matching = compare_hdf(native, rust)
    assert not matching["equivalent"]
    assert not matching["link_differences"]
    assert matching["unsupported"]
    with h5py.File(rust, "r+") as f:
        del f["g/dependency"]
        f["g/dependency"] = h5py.ExternalLink("other.hdf", "/target")
    assert not compare_hdf(native, rust)["equivalent"]
