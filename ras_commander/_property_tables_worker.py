"""Internal native-only process for RASMapperLib calls.

Execute this file directly, never through ``python -m ras_commander``: package
initialization imports h5py, whose same-name HDF5 DLL can capture HDF.PInvoke.
The parent validates the results with h5py after this process exits. This
process must not import ras_commander or any Python GIS/HDF library.

Command forms (the HEC-RAS installation directory is always first):

- ``<install> <geometry.hdf>`` computes native property tables.
- ``<install> <geometry.hdf> <source.hdf>`` copies Manning region mappings.
- ``<install> <geometry.hdf> --bc-types <receipt.json>`` sets BC line types.
- ``<install> --request <request.json>`` runs one operation from
  ``_REQUEST_OPERATIONS`` and writes a JSON response.
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import sys
import traceback
from pathlib import Path


def _loaded_hdf5_modules() -> dict[int, Path]:
    """Inspect every loaded module; basename lookup alone is ambiguous."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.EnumProcessModules.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    psapi.EnumProcessModules.restype = ctypes.c_int
    kernel.GetModuleFileNameW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_ulong,
    ]
    kernel.GetModuleFileNameW.restype = ctypes.c_ulong
    capacity = 256
    while True:
        modules = (ctypes.c_void_p * capacity)()
        needed = ctypes.c_ulong()
        if not psapi.EnumProcessModules(
            kernel.GetCurrentProcess(),
            modules,
            ctypes.sizeof(modules),
            ctypes.byref(needed),
        ):
            raise RuntimeError("Cannot inspect loaded HDF5 DLLs; refusing native work.")
        if needed.value <= ctypes.sizeof(modules):
            break
        capacity = needed.value // ctypes.sizeof(ctypes.c_void_p) + 1
    result = {}
    for handle in modules[: needed.value // ctypes.sizeof(ctypes.c_void_p)]:
        filename = ctypes.create_unicode_buffer(32768)
        length = kernel.GetModuleFileNameW(handle, filename, len(filename))
        if not length or length >= len(filename):
            raise RuntimeError("Cannot identify a loaded DLL; refusing native work.")
        path = Path(filename.value)
        if path.name.lower() in {"hdf5.dll", "hdf5_hl.dll"}:
            result[handle] = path
    return result


def _check_hdf5_modules(runtime: Path) -> dict[int, Path]:
    """Reject foreign HDF5 instances before opening a model."""
    modules = _loaded_hdf5_modules()
    for path in modules.values():
        if not path.samefile(runtime / path.name.lower()):
            raise RuntimeError(
                f"Foreign HDF5 DLL already loaded: {path}; "
                f"expected {runtime / path.name.lower()}. Refusing native work."
            )
    return modules


def _verify_managed_hdf5_identity(library, managed) -> None:
    """Verify shared object state, including reference changes in both directions."""
    for name, args, result in (
        ("H5open", [], ctypes.c_int),
        ("H5Pcreate", [ctypes.c_longlong], ctypes.c_longlong),
        ("H5Pclose", [ctypes.c_longlong], ctypes.c_int),
        ("H5Iget_ref", [ctypes.c_longlong], ctypes.c_int),
        ("H5Iinc_ref", [ctypes.c_longlong], ctypes.c_int),
    ):
        function = getattr(library, name)
        function.argtypes, function.restype = args, result
    if library.H5open() < 0:
        raise RuntimeError("Cannot initialize the selected HEC-RAS HDF5 DLL.")
    cls = ctypes.c_longlong.in_dll(library, "H5P_CLS_FILE_ACCESS_ID_g").value
    probe = library.H5Pcreate(cls)
    if probe < 0:
        raise RuntimeError("Cannot create the HDF5 DLL identity probe.")
    try:
        if (
            managed.is_valid(probe) != 1
            or managed.get_ref(probe) != 1
            or managed.inc_ref(probe) != 2
            or library.H5Iget_ref(probe) != 2
            or library.H5Iinc_ref(probe) != 3
            or managed.get_ref(probe) != 3
        ):
            raise RuntimeError(
                "HDF.PInvoke DLL identity check failed: managed calls do not share "
                "object state with the explicitly loaded HEC-RAS bin64 hdf5.dll."
            )
    finally:
        for _ in range(max(0, library.H5Iget_ref(probe))):
            if library.H5Pclose(probe) < 0:
                raise RuntimeError("Cannot close the HDF5 DLL identity probe.")


def _verify_hdf5_metadata(library, managed) -> None:
    """Check runtime compatibility separately from the DLL identity proof."""
    bundled_version = [ctypes.c_uint() for _ in range(3)]
    if library.H5get_libversion(*(ctypes.byref(v) for v in bundled_version)) != 0:
        raise RuntimeError("Cannot inspect the bundled HEC-RAS HDF5 runtime.")
    managed_version = managed.get_libversion(0, 0, 0)
    if managed_version[0] != 0 or tuple(managed_version[1:]) != tuple(
        v.value for v in bundled_version
    ):
        raise RuntimeError("HDF.PInvoke did not bind the bundled HEC-RAS HDF5 runtime.")
    threadsafe = managed.is_library_threadsafe(0)
    if threadsafe[0] != 0 or threadsafe[1] != 1:
        raise RuntimeError("RASMapper requires the thread-safe HEC-RAS HDF5 runtime.")


def _initialize_runtime(install: Path) -> tuple[list, list]:
    """Load and verify the native-only runtime; retain DLL loader handles."""
    # pythonnet's loaded clr module has no __spec__; find_spec would raise on reentry.
    if "clr" not in sys.modules and importlib.util.find_spec("clr") is None:
        raise ImportError(
            "Native RASMapper requires pythonnet>=3.0.5. "
            "Install ras-commander[mesh] in this Windows Python environment."
        )
    runtime = install / "bin64"
    if not (runtime / "hdf5.dll").is_file():
        raise FileNotFoundError(f"HEC-RAS native HDF5 runtime not found: {runtime}")
    _check_hdf5_modules(runtime)
    handles = []
    directories = (install, runtime, install / "GDAL" / "bin64")
    for directory in directories:
        if hasattr(os, "add_dll_directory"):
            handles.append(os.add_dll_directory(str(directory)))
    os.environ["PATH"] = ";".join(map(str, directories)) + ";" + os.environ["PATH"]
    os.environ["GDAL_DATA"] = str(install / "GDAL" / "common" / "data")
    os.environ["PROJ_LIB"] = os.environ["GDAL_DATA"]
    # Retain absolute loader handles and verify the managed object's state;
    # equal version/thread-safety values cannot establish DLL identity.
    libraries = [
        ctypes.WinDLL(str(runtime / name)) for name in ("hdf5.dll", "hdf5_hl.dll")
    ]
    import clr

    sys.path.insert(0, str(install))
    for name in (
        "Utility.Core",
        "Geospatial.Core",
        "H5Assist",
        "RasMapperLib",
        "HDF.PInvoke",
    ):
        clr.AddReference(str(install / f"{name}.dll"))
    from HDF.PInvoke import H5, H5I

    _verify_managed_hdf5_identity(libraries[0], H5I)
    modules = _check_hdf5_modules(runtime)
    for library in libraries:
        if library._handle not in modules:
            raise RuntimeError("Selected HEC-RAS HDF5 module handle was not found.")
    _verify_hdf5_metadata(libraries[0], H5)
    print(
        f"HDF.PInvoke identity verified: {modules[libraries[0]._handle]} "
        f"(module {libraries[0]._handle:#x}; shared object/reference state)",
        flush=True,
    )
    return handles, libraries


def _require_net45_sort_semantics() -> None:
    """Refuse pre-4.5 .NET quirks; HEC-RAS's own hosts target 4.7.2.

    Without a 4.5+ target, Array.Sort and List<T>.Sort use the legacy
    quicksort, which orders equal-station face profile samples differently
    from HEC-RAS plan compute. The parent sets COMPlus_TargetFrameworkMoniker.
    """
    from System import Object
    from System.Reflection import BindingFlags

    compatibility = Object().GetType().Assembly.GetType(
        "System.Runtime.Versioning.BinaryCompatibility"
    )
    flag = (
        compatibility.GetProperty(
            "TargetsAtLeast_Desktop_V4_5", BindingFlags.NonPublic | BindingFlags.Static
        )
        if compatibility is not None
        else None
    )
    if flag is None or not bool(flag.GetValue(None)):
        raise RuntimeError(
            "RasMapperLib host runs with pre-4.5 .NET Framework compatibility; "
            "its sort order would differ from HEC-RAS. Launch this worker through "
            "ras-commander, which sets COMPlus_TargetFrameworkMoniker. "
            "Refusing native work."
        )


def _json_value(value):
    """Convert one native DataTable cell to a JSON value; DBNull becomes None."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    get_type = getattr(value, "GetType", None)
    if get_type is not None and str(get_type().FullName) == "System.DBNull":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def _table_records(table) -> tuple[list[str], list[dict]]:
    columns = [str(table.Columns[i].ColumnName) for i in range(table.Columns.Count)]
    records = [
        {column: _json_value(row[column]) for column in columns}
        for row in table.Rows
    ]
    return columns, records


def _edit_classification_table(arguments: dict) -> dict:
    """Edit a classification sidecar through RASMapper's table API.

    Rows are matched by ``Name``; IDs and membership are preserved. Return the
    native rows before editing and after reloading the saved layer, so the
    parent can verify persistence.
    """
    from RasMapperLib import LandCoverLayer  # type: ignore

    path = str(Path(arguments["layer_hdf_path"]).absolute())
    label = str(arguments["label"])
    native_type = getattr(LandCoverLayer.LandCoverType, arguments["layer_type"])
    loaded, layer, error = LandCoverLayer.TryLoadLayer(path, None, "", native_type)
    if not loaded or layer is None:
        raise RuntimeError(
            f"RASMapper could not load the {label} layer for editing: "
            f"{error or '<no diagnostic>'}"
        )
    table = LandCoverLayer.GetClassificationVariablesAsDataTable(
        layer.Classification, layer.Parameters
    )
    columns, before = _table_records(table)
    updates = arguments.get("updates") or []
    parameter_columns = sorted({key for row in updates for key in row if key != "Name"})
    unknown = sorted(set(parameter_columns).difference(columns))
    if unknown:
        raise ValueError(
            "Parameters are not present in the native layer schema: "
            + ", ".join(unknown)
        )
    rows = {}
    for row in table.Rows:
        name = str(row["Name"]).strip()
        if name in rows and arguments.get("reject_duplicate_names"):
            raise RuntimeError(f"RASMapper returned duplicate {label} class {name!r}.")
        rows[name] = row
    missing = sorted({row["Name"] for row in updates}.difference(rows))
    if missing:
        raise ValueError(
            f"Class names not found in the native {label} table: " + ", ".join(missing)
        )
    for update in updates:
        native_row = rows[update["Name"]]
        for column, value in update.items():
            if column != "Name":
                native_row[column] = float(value)
    # The public method name is misspelled in RasMapperLib itself.
    if parameter_columns and not bool(
        layer.TryAssigningNewParamtersUsingTable(table, True)
    ):
        raise RuntimeError(f"RASMapper rejected the updated {label} parameter table.")
    properties = arguments.get("properties") or {}
    for name, value in properties.items():
        if not bool(layer.TrySetPropertyValue(name, float(value))):
            raise ValueError(f"Native layer does not expose property {name!r}.")
    if properties:
        save_result = layer.Save()
        if save_result is not None and not bool(save_result):
            raise RuntimeError(f"RASMapper rejected the {label}-layer save.")

    loaded, saved_layer, error = LandCoverLayer.TryLoadLayer(
        path, None, "", native_type
    )
    if not loaded or saved_layer is None:
        raise RuntimeError(
            f"RASMapper could not reload its saved {label} layer: "
            f"{error or '<no diagnostic>'}"
        )
    saved_columns, after = _table_records(
        LandCoverLayer.GetClassificationVariablesAsDataTable(
            saved_layer.Classification, saved_layer.Parameters
        )
    )
    readback = {}
    for name in properties:
        try:
            property_loaded, observed = saved_layer.TryGetPropertyValue(name, 0.0)
        except Exception as exc:
            raise RuntimeError(f"RASMapper could not reload property {name!r}.") from exc
        readback[name] = {"loaded": bool(property_loaded), "value": float(observed)}
    return {
        "columns": saved_columns,
        "before": before,
        "after": after,
        "properties": readback,
    }


def _create_infiltration_layer(arguments: dict) -> dict:
    """Create an infiltration sidecar from one or two classification layers."""
    from RasMapperLib import LandCoverLayer  # type: ignore
    from System import Single  # type: ignore
    from System.Collections.Generic import Dictionary  # type: ignore

    properties = Dictionary[str, Single]()
    for name, value in (arguments.get("properties") or {}).items():
        properties[name] = Single(float(value))
    layer_type = getattr(LandCoverLayer.LandCoverType, arguments["layer_type"])
    output = str(Path(arguments["output_hdf_path"]).absolute())
    inputs = [
        LandCoverLayer(str(Path(path).absolute())) for path in arguments["input_paths"]
    ]
    if len(inputs) == 2:
        LandCoverLayer.CreateMerged(inputs[0], inputs[1], output, layer_type, properties)
    elif len(inputs) == 1:
        LandCoverLayer.CreateCopy(inputs[0], output, layer_type, properties)
    else:
        raise ValueError("An infiltration layer needs one or two input layers.")
    created = LandCoverLayer(output)
    return {
        "ids": [int(value) for value in created.GetIDs()],
        "names": [str(value) for value in created.GetNames()],
    }


_ASSOCIATION_PROPERTIES = frozenset(
    {"TerrainFilename", "NValueFilename", "InfiltrationFilename", "SedimentSoilsFilename"}
)


def _set_geometry_association(arguments: dict) -> dict:
    """Run SetGeometryAssociationCommand on an existing geometry HDF."""
    from RasMapperLib.Scripting import SetGeometryAssociationCommand  # type: ignore

    geometry = Path(arguments["geometry_hdf_path"]).absolute()
    command = SetGeometryAssociationCommand()
    command.GeometryFilename = str(geometry)
    for name, value in arguments["properties"].items():
        if name not in _ASSOCIATION_PROPERTIES:
            raise ValueError(f"Unknown geometry association property {name!r}.")
        setattr(command, name, str(Path(value).absolute()))
    try:
        command.Execute(None)
    except Exception as exc:
        raise RuntimeError(
            f"SetGeometryAssociationCommand failed for {geometry.name}: {exc}"
        ) from exc
    return {"geometry_hdf_path": str(geometry)}


# Associations that SetGeometryAssociationCommand has no property for; only
# RASGeometry exposes them, as land-cover layers.
_GEOMETRY_LAYER_PROPERTIES = frozenset({"PercentImperviousLayer"})


def _set_geometry_layers(arguments: dict) -> dict:
    """Assign land-cover layers through ``RASGeometry`` on a geometry HDF.

    Each setter calls ``RASGeometry.WriteParameters()``, which rewrites the
    ``/Geometry`` associations and reports write errors only to the RAS
    Mapper status bar, so the parent reads the attributes back. The process
    exits after the request, which releases the HDF handles ``RASGeometry``
    keeps until .NET finalizers run.
    """
    geometry = Path(arguments["geometry_hdf_path"]).absolute()
    layers = arguments["layers"]
    for name in layers:
        if name not in _GEOMETRY_LAYER_PROPERTIES:
            raise ValueError(f"Unknown geometry layer property {name!r}.")
    from RasMapperLib import LandCoverLayer, RASGeometry  # type: ignore

    try:
        target = RASGeometry(str(geometry))
        for name, value in layers.items():
            setattr(target, name, LandCoverLayer(str(Path(value).absolute())))
    except Exception as exc:
        raise RuntimeError(
            f"RASGeometry association update failed for {geometry.name}: {exc}"
        ) from exc
    return {"geometry_hdf_path": str(geometry)}


def _complete_reference_lines(arguments: dict) -> dict:
    import runpy

    from RasMapperLib import PointMs, Polyline, RASGeometry

    path = arguments["geometry_hdf_path"]
    suppress = runpy.run_path(
        str(Path(__file__).with_name("dotnet") / "geometry_save.py")
    )["suppress_feature_table_reloads"]
    geometry = RASGeometry(path)
    layer = geometry.ReferenceLines
    repairs = {
        (line["name"], line["storage_area"]): line["coordinates"]
        for line in arguments["polylines"]
    }
    with suppress(geometry):
        for index in range(layer.FeatureCount()):
            key = (str(layer.GetFeatureName(index)).strip(),
                   str(layer.GetSA2DName(index)).strip())
            if key not in repairs:
                continue
            native_line = layer.Polyline(index)
            if native_line is not None and native_line.IsValid():
                continue
            # Rehydrate only a lost polyline from its exact geometry-text record.
            points = PointMs()
            for x, y in repairs[key]:
                points.Add(float(x), float(y))
            polyline = Polyline(points)
            if not polyline.IsValid():
                raise ValueError(f"Invalid reference-line polyline for {key[0]!r}")
            layer.SetFeature(index, polyline)
        if not layer.ComputeConnectivity(None):
            raise RuntimeError("RAS Mapper could not compute reference-line connectivity")
    return {"completed": True}


_REQUEST_OPERATIONS = {
    "edit_classification_table": _edit_classification_table,
    "create_infiltration_layer": _create_infiltration_layer,
    "set_geometry_association": _set_geometry_association,
    "set_geometry_layers": _set_geometry_layers,
    "complete_reference_lines": _complete_reference_lines,
}


def _run_request(install: Path, request_path: Path) -> None:
    """Run one JSON request; record a typed error before re-raising it."""
    request = json.loads(request_path.read_text(encoding="utf-8"))
    response_path = Path(request["response_path"])
    try:
        operation = _REQUEST_OPERATIONS[request["operation"]]
        handles, libraries = _initialize_runtime(install)
        _require_net45_sort_semantics()
        result = operation(request["arguments"])
        # Keep DLL handles alive through all native operations.
        del libraries, handles
    except BaseException as exc:
        response_path.write_text(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                    "traceback": traceback.format_exc(),
                }
            ),
            encoding="utf-8",
        )
        raise
    response_path.write_text(
        json.dumps({"status": "ok", "result": result}), encoding="utf-8"
    )


def _suppress_crash_dialogs() -> None:
    """Let a native crash end this process instead of showing a modal.

    The parent waits without a time limit for this process to exit. Windows
    Error Reporting and critical-error dialogs would keep a crashed worker
    alive indefinitely, especially in a non-interactive session.
    """
    if os.name != "nt":
        return
    sem_failcriticalerrors = 0x0001
    sem_nogpfaulterrorbox = 0x0002
    sem_noopenfileerrorbox = 0x8000
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.SetErrorMode(
            sem_failcriticalerrors | sem_nogpfaulterrorbox | sem_noopenfileerrorbox
        )
    except (AttributeError, OSError):
        pass


def main() -> None:
    """Run the native operation selected by the command-line arguments."""
    _suppress_crash_dialogs()
    if importlib.util.find_spec("clr") is None:
        raise ImportError(
            "Native RASMapper requires pythonnet>=3.0.5. "
            "Install ras-commander[mesh] in this Windows Python environment."
        )
    install = Path(sys.argv[1]).absolute()
    if len(sys.argv) == 4 and sys.argv[2] == "--request":
        _run_request(install, Path(sys.argv[3]).absolute())
        return
    geometry = Path(sys.argv[2]).absolute()
    handles, libraries = _initialize_runtime(install)
    _require_net45_sort_semantics()
    if len(sys.argv) == 5 and sys.argv[3] == "--bc-types":
        from RasMapperLib import RASGeometry

        target = RASGeometry(str(geometry))
        lines = target.BoundaryConditionLines
        lines.LoadFeatureTable()
        requested = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))[
            "line_types"
        ]
        changes = []
        for index in range(lines.FeatureCount()):
            before = str(lines.GetConnectionType(index))
            name = str(lines.GetFeatureName(index))
            after = requested.get(name, before)
            if before != after:
                lines.SetConnectionType(index, after)
            changes.append(
                {"index": index, "name": name, "before": before, "after": after}
            )
        if not lines.SaveFeatureTable():
            raise RuntimeError("Native BC classification save failed.")
        Path(sys.argv[4]).write_text(
            json.dumps({"lines": changes}, indent=2) + "\n", encoding="utf-8"
        )
        return
    if len(sys.argv) == 4:
        from RasMapperLib import RASGeometry

        source = RASGeometry(str(Path(sys.argv[3]).absolute()))
        target = RASGeometry(str(geometry))
        source_regions = source.LandCoverRegions
        target_regions = target.LandCoverRegions
        if source_regions.FeatureCount() != target_regions.FeatureCount():
            raise RuntimeError("Native Manning region counts differ.")
        source_regions.LoadFeatureTable()
        target_regions.LoadFeatureTable()
        for index in range(source_regions.FeatureCount()):
            target_regions.SetLandCoverMapping(
                index, source_regions.GetLandCoverMapping(index)
            )
        if not target_regions.SaveFeatureTable():
            raise RuntimeError("Native Manning region mapping save failed.")
        return
    from RasMapperLib.Scripting import ComputePropertyTablesCommand

    ComputePropertyTablesCommand(str(geometry)).Execute(None)
    # Keep DLL handles alive through all native operations.
    del libraries, handles


if __name__ == "__main__":
    main()
