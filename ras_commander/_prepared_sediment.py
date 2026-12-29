"""Run the observed Windows 7.0.1 prepared 2D sediment handoff."""

from datetime import datetime
import math
import os
from pathlib import Path
import re
import subprocess

import h5py

from ._preprocess_validation import _event_condition_errors


def _compute_prepared_sediment_701(
    tmp_hdf: Path,
    geometry_token: str,
    runtime: Path,
    *,
    timeout_sec: float,
) -> Path:
    """Run the stock sediment engine on a fresh, disposable solver directory.

    The solver mutates the temporary HDF and may write other files beside it.
    The caller owns the work directory and must retain any original inputs
    elsewhere. This internal route is scoped to the observed 7.0.1 contract.
    """
    if os.name != "nt":
        raise OSError("Prepared 7.0.1 sediment execution requires Windows")
    if not re.fullmatch(r"x[0-9]{2}", geometry_token):
        raise ValueError("Expected x## geometry token")
    if not math.isfinite(timeout_sec) or timeout_sec <= 0:
        raise ValueError("Expected a positive solver timeout")
    runtime = Path(runtime).resolve(strict=True)
    engine = runtime / "x64" / "RasUnsteadySediment.exe"
    if runtime.name != "7.0.1" or not engine.is_file():
        raise FileNotFoundError(f"Missing 7.0.1 Windows sediment engine: {engine}")

    tmp_hdf = Path(tmp_hdf).resolve(strict=True)
    match = re.fullmatch(r"(.+)\.p([0-9]{2})\.tmp\.hdf", tmp_hdf.name)
    if not match:
        raise ValueError("Expected <project>.p##.tmp.hdf")
    project, plan = match.groups()
    folder = tmp_hdf.parent
    boundary = folder / f"{project}.b{plan}"
    execution = folder / f"{project}.{geometry_token}"
    for path in (boundary, execution):
        if not path.is_file() or not path.stat().st_size:
            raise FileNotFoundError(f"Missing or empty sediment solver input: {path}")
    final_hdf = folder / f"{project}.p{plan}.hdf"
    if final_hdf.exists():
        raise FileExistsError(final_hdf)

    with h5py.File(tmp_hdf, "r") as file:
        if file.attrs.get("File Version") != b"HEC-RAS 7.0.1 June 2026":
            raise ValueError("Expected a 7.0.1 plan HDF")
        if "Results" in file or "Sediment" not in file or "Event Conditions/Sediment" not in file:
            raise ValueError("Expected a pre-solve HDF with sediment inputs")
        problems = _event_condition_errors(file)
        if problems:
            raise ValueError("; ".join(problems))
        info = file["Plan Data/Plan Information"].attrs
        if info.get("Plan Filename") != f"{project}.p{plan}".encode("ascii"):
            raise ValueError("Temporary HDF filename does not match its compiled plan")
        if info.get("Geometry Filename") != f"{project}.g{geometry_token[1:]}".encode("ascii"):
            raise ValueError("Execution token does not match plan HDF geometry")
        end_time = datetime.strptime(
            info["Simulation End Time"].decode("ascii"), "%d%b%Y %H:%M:%S",
        )

    log = folder / "sediment-solver.log"
    with log.open("xb") as output:
        result = subprocess.run(
            [str(engine), str(tmp_hdf), geometry_token],
            cwd=folder,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=timeout_sec,
            check=False,
        )
    if result.returncode:
        raise RuntimeError(f"Sediment solver exited {result.returncode}. See {log}")
    output_hdf = final_hdf if final_hdf.is_file() else tmp_hdf

    _validate_sediment_output(output_hdf, end_time)
    if output_hdf == tmp_hdf:
        tmp_hdf.rename(final_hdf)
    return final_hdf



def _validate_sediment_output(result_hdf: Path, end_time: datetime) -> None:
    output = "Results/Unsteady/Output/Output Blocks"
    with h5py.File(result_hdf, "r") as file:
        summary = file.get("Results/Unsteady/Summary")
        if summary is None or summary.attrs.get("Solution") != b"Unsteady Finished Successfully":
            raise RuntimeError("Sediment results do not report successful unsteady completion")
        for role in ("Sediment Bed", "Sediment Transport"):
            stamps = file.get(f"{output}/{role}/Unsteady Time Series/Time Date Stamp")
            if stamps is None or stamps.ndim != 1 or stamps.size == 0:
                raise RuntimeError(f"Missing {role} time axis")
            last = datetime.strptime(stamps[-1].decode("ascii").strip(), "%d%b%Y %H:%M:%S")
            if last != end_time:
                raise RuntimeError(f"{role} ends at {last}, expected {end_time}")
        areas = file.get(f"{output}/Sediment Bed/Unsteady Time Series/2D Flow Areas")
        if areas is None or not len(areas):
            raise RuntimeError("Missing 2D mobile-bed areas")
        for name, area in areas.items():
            for dataset in ("Cell Bed Change", "Cell Bed Elevation"):
                node = area.get(dataset)
                if node is None or node.ndim != 2 or not all(node.shape):
                    raise RuntimeError(f"Missing populated {dataset} for {name}")
