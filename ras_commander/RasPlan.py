"""
RasPlan - Operations for handling plan files in HEC-RAS projects

This module is part of the ras-commander library and uses a centralized logging configuration.

Logging Configuration:
- The logging is set up in the logging_config.py file.
- A @log_call decorator is available to automatically log function calls.
- Log levels: DEBUG, INFO, WARNING, ERROR, CRITICAL
- Logs are written to both console and a rotating file handler.
- The default log file is 'ras_commander.log' in the 'logs' directory.
- The default log level is INFO.

To use logging in this module:
1. Use the @log_call decorator for automatic function call logging.
2. For additional logging, use logger.[level]() calls (e.g., logger.info(), logger.debug()).
3. Obtain the logger using: logger = logging.getLogger(__name__)

Example:
    @log_call
    def my_function():
        logger = logging.getLogger(__name__)
        logger.debug("Additional debug information")
        # Function logic here
        
        
-----

All of the methods in this class are static and are designed to be used without instantiation.

List of Functions in RasPlan:
- set_geom(): Set the geometry for a specified plan
- set_steady(): Apply a steady flow file to a plan file
- set_unsteady(): Apply an unsteady flow file to a plan file
- set_num_cores(): Update the maximum number of cores to use
- set_geom_preprocessor(): Update geometry preprocessor settings
- clone_plan(): Create a new plan file based on a template
- clone_unsteady(): Copy unsteady flow files from a template
- clone_steady(): Copy steady flow files from a template
- clone_geom(): Copy geometry files from a template
- get_next_number(): Determine the next available number from a list
- get_plan_value(): Retrieve a specific value from a plan file
- get_results_path(): Get the results file path for a plan
- get_plan_path(): Get the full path for a plan number
- get_flow_path(): Get the full path for a flow number
- get_unsteady_path(): Get the full path for an unsteady number
- get_geom_path(): Get the full path for a geometry number
- update_run_flags(): Update various run flags in a plan file
- update_plan_intervals(): Update computation/output/detailed/mapping intervals (validated)
- get_plan_intervals(): Read the four plan intervals
- validate_plan_intervals(): Check interval strings and HEC-RAS relationships
- interval_to_seconds(): Convert an interval string to seconds
- get_hdf_compression() / set_hdf_compression(): HDF5 compression level and chunk size
- update_plan_description(): Update the description in a plan file
- read_plan_description(): Read the description from a plan file
- read_geom_description(): Read the description from a geometry file
- update_geom_description(): Update the description in a geometry file
- read_flow_description(): Read the description from a steady flow file
- update_flow_description(): Update the description in a steady flow file
- update_simulation_date(): Update simulation start and end dates
- get_restart_output_settings(): Parse restart/Hot Start output settings
- set_restart_output_settings(): Configure restart/Hot Start output settings
- get_shortid(): Get the Short Identifier from a plan file
- set_shortid(): Set the Short Identifier in a plan file
- get_plan_title(): Get the Plan Title from a plan file
- set_plan_title(): Set the Plan Title in a plan file
- delete_plan(): Delete a plan and its associated files
- renumber_plan(): Renumber a plan file and update references
- delete_geom(): Delete a geometry file and its associated files
- renumber_geom(): Renumber a geometry file and update references
- delete_unsteady(): Delete an unsteady flow file
- renumber_unsteady(): Renumber an unsteady flow file and update references
- delete_steady(): Delete a steady flow file
- renumber_steady(): Renumber a steady flow file and update references
- screen_flow_roughness_table(): Screen a Flow Roughness Factor table for rating-curve fold risk
- get_flow_roughness_factors(): Read 1D plan-level Flow Roughness Factor curves
- set_flow_roughness_factors(): Write/upsert a 1D plan-level Flow Roughness Factor curve
- remove_flow_roughness_factors(): Remove 1D plan-level Flow Roughness Factor curve(s)


        
"""
import os
import re
import logging
from pathlib import Path, PureWindowsPath
import shutil
from typing import Union, Optional, List, Dict, Any, Tuple
from numbers import Integral, Number
from math import isfinite
import pandas as pd
from .RasPrj import RasPrj, _matching_copied_prj_file, ras
from .RasUtils import RasUtils
from pathlib import Path
from datetime import datetime

import logging
import re
from .LoggingConfig import get_logger
from .fast_hdf import release_native_sessions
from .Decorators import log_call
from ._ras_text import _replace_ras_bytes, _split_ras_records, _write_ras_text
from ._single_plan_project import ensure_project_available

logger = get_logger(__name__)

def _read_plan_text(path):
    """Return the text of a plan file and its encoding, without losing a character.

    HEC-RAS writes plan text in the Windows code page. Decoding that as UTF-8
    with replacement characters would destroy a degree sign or a dash.
    """
    data = Path(path).read_bytes()
    for encoding in ("utf-8", "cp1252"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), "latin-1"  # decodes any byte


def _iter_plan_key_lines(lines):
    """
    Yield ``(index, key, raw_value)`` for ``Key=Value`` lines of a plan file.

    The key is the exact text before the first ``=`` (no stripping), so it only
    matches at the start of a line, and lines inside a ``Begin DESCRIPTION`` ...
    ``END DESCRIPTION`` block are skipped. Callers compare ``key`` for equality.
    """
    in_description = False
    for i, line in enumerate(lines):
        marker = line.strip().upper()
        if in_description:
            if marker.startswith("END DESCRIPTION"):
                in_description = False
            continue
        if marker.startswith("BEGIN DESCRIPTION"):
            in_description = "END DESCRIPTION" not in marker
            continue
        if "=" not in line:
            continue
        key, raw = line.split("=", 1)
        yield i, key, raw


class RasPlan:
    """
    A class for operations on HEC-RAS plan files.
    """

    HDF_WRITE_PARAMETER_KEYS = {
        "write_warmup": "HDF Write Warmup",
        "write_time_slices": "HDF Write Time Slices",
        "hdf_flush": "HDF Flush",
        "compression": "HDF Compression",
        "chunk_size_mb": "HDF Chunk Size",
        "spatial_parts": "HDF Spatial Parts",
        "use_max_rows": "HDF Use Max Rows",
        "fixed_rows": "HDF Fixed Rows",
    }

    HDF_OUTPUT_SETTING_PROFILES = {
        "balanced": {
            "write_warmup": True,
            "write_time_slices": False,
            "hdf_flush": False,
            "compression": 4,
            "chunk_size_mb": 4,
            "spatial_parts": 1,
            "use_max_rows": True,
            "fixed_rows": 1,
        },
        "speed": {
            "write_warmup": True,
            "write_time_slices": False,
            "hdf_flush": False,
            "compression": 1,
            "chunk_size_mb": 4,
            "spatial_parts": 1,
            "use_max_rows": True,
            "fixed_rows": 1,
        },
        "size": {
            "write_warmup": True,
            "write_time_slices": False,
            "hdf_flush": False,
            "compression": 6,
            "chunk_size_mb": 4,
            "spatial_parts": 1,
            "use_max_rows": True,
            "fixed_rows": 1,
        },
        "nas": {
            "write_warmup": True,
            "write_time_slices": False,
            "hdf_flush": False,
            "compression": 6,
            "chunk_size_mb": 2,
            "spatial_parts": 1,
            "use_max_rows": True,
            "fixed_rows": 1,
        },
    }

    TWO_D_EQUATION_SET_ALIASES = {
        "0": 0,
        "DWE": 0,
        "DW": 0,
        "DIFFUSION": 0,
        "DIFFUSION WAVE": 0,
        "DIFFUSION WAVE EQUATIONS": 0,
        "DIFFUSION WAVE EQUATION": 0,
        "1": 1,
        "SWE": 1,
        "SWE-ELM": 1,
        "SWE ELM": 1,
        "SWE-ELM (ORIGINAL/FASTER)": 1,
        "SHALLOW WATER": 1,
        "SHALLOW WATER EQUATIONS": 1,
        "SHALLOW WATER EQUATION": 1,
        "FULL MOMENTUM": 1,
        "2": 2,
        "SWE-EM": 2,
        "SWE EM": 2,
        "SWE-EM (STRICTER MOMENTUM)": 2,
    }

    TWO_D_EQUATION_CODE_TO_NAME = {
        0: "DWE",
        1: "SWE-ELM",
        2: "SWE-EM",
    }

    TWO_D_FLOW_AREA_OPTION_KEYS = {
        "theta": {"plan_key": "UNET D2 Theta", "type": "float", "min_version": 5.0},
        "theta_warmup": {"plan_key": "UNET D2 Theta Warmup", "type": "float", "min_version": 5.0},
        "water_surface_tolerance": {"plan_key": "UNET D2 Z Tol", "type": "float", "min_version": 5.0},
        "volume_tolerance": {"plan_key": "UNET D2 Volume Tol", "type": "float", "min_version": 5.0},
        "max_iterations": {"plan_key": "UNET D2 Max Iterations", "type": "int", "min_version": 5.0},
        "equation_set": {"plan_key": "UNET D2 Equation", "type": "equation", "min_version": 5.0},
        "initial_conditions_time_hours": {"plan_key": "UNET D2 TotalICTime", "type": "float", "min_version": 5.0},
        "ramp_up_fraction": {"plan_key": "UNET D2 RampUpFraction", "type": "float", "min_version": 5.0},
        "time_slices": {"plan_key": "UNET D2 TimeSlices", "type": "int", "min_version": 5.0},
        "eddy_viscosity": {"plan_key": "UNET D2 Eddy Viscosity", "type": "float", "min_version": 5.0},
        "transverse_eddy_viscosity": {"plan_key": "UNET D2 Transverse Eddy Viscosity", "type": "float", "min_version": 5.0},
        "smagorinsky_mixing": {"plan_key": "UNET D2 Smagorinsky Mixing", "type": "float", "min_version": 5.0},
        "boundary_condition_volume_check": {"plan_key": "UNET D2 BCVolumeCheck", "type": "bool", "min_version": 5.0},
        "latitude": {"plan_key": "UNET D2 Latitude", "type": "float", "min_version": 5.0},
        "cores": {"plan_key": "UNET D2 Cores", "type": "int", "min_version": 5.0},
        "solver_type": {"plan_key": "UNET D2 SolverType", "type": "str", "min_version": 5.0},
        "coriolis": {"plan_key": "UNET D2 Coriolis", "type": "bool", "min_version": 5.0},
    }

    TWO_D_FLOW_AREA_OPTION_ORDER = [
        "UNET D2 Name",
        "UNET D2 Coriolis",
        "UNET D2 Theta",
        "UNET D2 Theta Warmup",
        "UNET D2 Z Tol",
        "UNET D2 Volume Tol",
        "UNET D2 Max Iterations",
        "UNET D2 Equation",
        "UNET D2 TotalICTime",
        "UNET D2 RampUpFraction",
        "UNET D2 TimeSlices",
        "UNET D2 Eddy Viscosity",
        "UNET D2 Transverse Eddy Viscosity",
        "UNET D2 Smagorinsky Mixing",
        "UNET D2 BCVolumeCheck",
        "UNET D2 Latitude",
        "UNET D2 Cores",
        "UNET D2 SolverType",
    ]

    # Per-area 2D records that get_2d_flow_options reads but set_2d_flow_options
    # does not write. HEC-RAS 6.6 example plans write them after
    # "UNET D2 Advanced Convergence"; the plan HDF stores them as
    # "2D WS Max Tolerance", "2D WS RMS Tolerance" and "2D WS Stalling Tolerance".
    TWO_D_FLOW_AREA_READ_ONLY_OPTION_KEYS = {
        "water_surface_max_tolerance": {"plan_key": "UNET D2 WS Max Tol", "type": "float", "min_version": 5.0},
        "water_surface_rms_tolerance": {"plan_key": "UNET D2 WS RMS Tol", "type": "float", "min_version": 5.0},
        "water_surface_stalling_tolerance": {"plan_key": "UNET D2 WS Stall Tol", "type": "float", "min_version": 5.0},
    }

    # Plan records that end a named 2D flow area option section.
    _TWO_D_SECTION_FOLLOWER_PREFIXES = ("UNET D1D2 ", "PS ")

    # 1D unsteady computation options (plan-level "UNET" records). The plan HDF
    # stores the same settings under "Plan Data/Plan Parameters" with the
    # attribute names in "hdf_key".
    ONE_D_UNSTEADY_OPTION_KEYS = {
        "water_surface_tolerance": {
            "plan_key": "UNET ZTol", "type": "float",
            "hdf_key": "1D Water Surface Elevation Tolerance",
        },
        "storage_area_tolerance": {
            "plan_key": "UNET ZSATol", "type": "float",
            "hdf_key": "1D Storage Area Elevation Tolerance",
        },
        "flow_tolerance": {
            "plan_key": "UNET QTol", "type": "float",
            "hdf_key": "1D Flow Tolerance",
        },
        "max_iterations": {
            "plan_key": "UNET MxIter", "type": "int",
            "hdf_key": "1D Maximum Iterations",
        },
        "max_iterations_without_improvement": {
            "plan_key": "UNET Max Iter WO Improvement", "type": "int",
            "hdf_key": "1D Maximum Iterations Without Improvement",
        },
        "theta": {
            "plan_key": "UNET Theta", "type": "float",
            "hdf_key": "1D Theta",
        },
        "theta_warmup": {
            "plan_key": "UNET Theta Warmup", "type": "float",
            "hdf_key": "1D Theta Warmup",
        },
    }

    # 1D-2D coupling iteration options (plan-level "UNET D1D2" records).
    ONE_D_TWO_D_COUPLING_OPTION_KEYS = {
        "water_surface_tolerance": {
            "plan_key": "UNET D1D2 ZTol", "type": "float",
            "hdf_key": "1D-2D Water Surface Tolerance",
        },
        "flow_tolerance": {
            "plan_key": "UNET D1D2 QTol", "type": "float",
            "hdf_key": "1D-2D Flow Tolerance",
        },
        "min_flow_tolerance": {
            "plan_key": "UNET D1D2 MinQTol", "type": "float",
            "hdf_key": "1D-2D Minimum Flow Tolerance",
        },
        "max_iterations": {
            "plan_key": "UNET D1D2 MaxIter", "type": "int",
            "hdf_key": "1D-2D Maximum Iterations",
        },
    }

    TWO_D_PLAN_OPTION_KEYS = {
        "computation_interval": {"plan_key": "Computation Interval", "type": "interval", "min_version": 5.0},
        "time_step_use_courant": {"plan_key": "Computation Time Step Use Courant", "type": "bool", "min_version": 5.0},
        "time_step_use_time_series": {"plan_key": "Computation Time Step Use Time Series", "type": "bool", "min_version": 5.0},
        "time_step_max_courant": {"plan_key": "Computation Time Step Max Courant", "type": "float", "min_version": 5.0},
        "time_step_min_courant": {"plan_key": "Computation Time Step Min Courant", "type": "float", "min_version": 5.0},
        "time_step_count_to_double": {"plan_key": "Computation Time Step Count To Double", "type": "int", "min_version": 5.0},
        "time_step_max_doubling": {"plan_key": "Computation Time Step Max Doubling", "type": "int", "min_version": 5.0},
        "time_step_max_halving": {"plan_key": "Computation Time Step Max Halving", "type": "int", "min_version": 5.0},
        "time_step_residence_courant": {"plan_key": "Computation Time Step Residence Courant", "type": "bool", "min_version": 5.0},
    }

    # Baseline 2D results, observed in both 6.6 and 7.0.1 pilot runs. Requests
    # for these names are accepted no-ops, not additional-output UI labels.
    HDF_DEFAULT_OUTPUT_VARIABLES = frozenset({"Water Surface", "Face Velocity"})

    # These labels first appear in HEC-RAS 7.0 and require secondary-flow physics.
    HDF_OUTPUT_VARIABLE_MIN_VERSIONS = {
        "Cell Dispersion Terms": 7.0,
        "Cell Effective Flow Curvature": 7.0,
        "Cell Effective Radius of Curvature": 7.0,
        "Cell Equilibrium Spiral Intensity": 7.0,
        "Cell Flow Curvature": 7.0,
        "Cell Momentum Dispersive Stresses": 7.0,
        "Cell Radius of Curvature": 7.0,
        "Cell Spiral Intensity": 7.0,
        "Cell Spiral Intensity Adaptation Length": 7.0,
        "Face Momentum Dispersion": 7.0,
        "Face Near-bed Velocity": 7.0,
        "Face Spiral Intensity Diffusion Coefficient": 7.0,
        "Face Spiral Velocity": 7.0,
        "Face Surface Velocity": 7.0,
    }

    HDF_ADDITIONAL_OUTPUT_VARIABLES = [
        "Cell Cumulative Excess Depth",
        "Cell Cumulative Infiltration Depth",
        "Cell Cumulative Percolation Depth",
        "Cell Cumulative Precipitation Depth",
        "Cell Eddy Viscosity",
        "Cell Cumulative Evapotranspiration Depth",
        "Cell Evapotranspiration Potential Rate",
        "Cell Evapotranspiration Rate",
        "Cell Excess Rate",
        "Cell Flow Balance (inflows - outflows)",
        "Cell Hydraulic Depth",
        "Cell Infiltration Rate",
        "Cell Invert Depth (WSE - Cell Min Elev)",
        "Cell Percolation Rate",
        "Cell Potential Infiltration Rate",
        "Cell Precipitation Rate",
        "Cell Saturated Wetting Front Depth",
        "Cell Soil Moisture Deficit",
        "Cell Unsaturated Water Content",
        "Cell Unsaturated Wetting Front Depth",
        "Cell Velocity",
        "Cell Volume",
        "Cell Volume Error",
        "Cell Water Surface Error",
        "Cell Courant",
        "Face Courant",
        "Face Manning's n",
        "Face Air Density",
        "Face Dispersive Stress",
        "Face Eddy Viscosity",
        "Face Flow",
        "Face Period-Average Flow",
        "Face Cumulative Volume",
        "Face Area",
        "Face Mixture Dynamic Viscosity",
        "Face Point (Node) Velocities*",
        "Face Shear Stress",
        "Face Tangential Velocity (Both sides of each face)",
        "Face Viscous Stress",
        "Face Water Surface",
        "Face Wind Shear Stress",
        "Face Wind Velocity",
        "Face Yield Stress",
        "Governing Equation Terms",
        *HDF_OUTPUT_VARIABLE_MIN_VERSIONS,
    ]

    # Short tokens that the default (normalizing) path rewrites as their full
    # UI labels, with a warning.
    HDF_OUTPUT_VARIABLE_ALIASES = {
        "Cell Flow Balance": "Cell Flow Balance (inflows - outflows)",
        "Cell Invert Depth": "Cell Invert Depth (WSE - Cell Min Elev)",
        "Face Tangential Velocity": "Face Tangential Velocity (Both sides of each face)",
        "Cell Cumulative Precipitation": "Cell Cumulative Precipitation Depth",
    }

    # Short forms that HEC-RAS example plan files store in place of a full
    # label, mapped to that label. Only ``literal=True`` writes them as given.
    # Source: a scan of every plan file in the HEC-RAS 6.6 and 7.0 example
    # project archives. The key appears only in
    # 2D Unsteady Flow Hydraulics/BaldEagleCrkMulti2D/BaldEagleDamBrk.p06
    # (lines 142-150 in both releases); these four of its nine names are short.
    # This table records what plan files hold; which form HEC-RAS honours when
    # writing output is not established here.
    HDF_OUTPUT_VARIABLE_SHORT_FORMS = {
        "Cell Invert Depth": "Cell Invert Depth (WSE - Cell Min Elev)",
        "Cell Flow Balance": "Cell Flow Balance (inflows - outflows)",
        "Face Tangential Velocity": "Face Tangential Velocity (Both sides of each face)",
        "Face Point (Node) Velocities": "Face Point (Node) Velocities*",
    }

    # Observed label -> one/many dataset basenames in Base Output/Unsteady Time
    # Series/2D Flow Areas/<area> (6.6 and 7.0.1 pilot). This is a partial map,
    # not a guarantee of output: physics/version/plan settings control presence.
    # Unlisted labels have no qualified mapping here. The empty node tuple
    # records that the pilot produced no dataset; its working token is unresolved.
    HDF_OUTPUT_VARIABLE_DATASETS = {
        "Cell Courant": ("Cell Courant",),
        "Cell Eddy Viscosity": ("Cell Eddy Viscosity - Eddy Viscosity X", "Cell Eddy Viscosity - Eddy Viscosity Y"),
        "Cell Flow Balance (inflows - outflows)": ("Cell Flow Balance",),
        "Cell Hydraulic Depth": ("Cell Hydraulic Depth",),
        "Cell Invert Depth (WSE - Cell Min Elev)": ("Cell Invert Depth",),
        "Cell Velocity": ("Cell Velocity - Velocity X", "Cell Velocity - Velocity Y"),
        "Cell Volume": ("Cell Volume",),
        "Cell Volume Error": ("Cell Volume Error",),
        "Cell Water Surface Error": ("Cell Water Surface Error",),
        "Face Area": ("Face Area",),
        "Face Courant": ("Face Courant",),
        "Face Cumulative Volume": ("Face Cumulative Volume",),
        "Face Eddy Viscosity": ("Face Eddy Viscosity",),
        "Face Flow": ("Face Flow",),
        "Face Period-Average Flow": ("Face Flow Period Average",),
        "Face Manning's n": ("Face Manning's n",),
        # Also produces Summary Output/.../Maximum Face Shear Stress.
        "Face Shear Stress": ("Face Shear Stress",),
        "Face Tangential Velocity (Both sides of each face)": ("Face Tangential Velocity",),
        "Face Water Surface": ("Face Water Surface",),
        "Governing Equation Terms": (
            "Cell Divergence Term", "Cell Storage Term", "Cell Water Source Term",
            "Face Friction Term", "Face Pressure Gradient Term", "Face Wind Term",
        ),
        "Face Point (Node) Velocities*": (),
    }

    RESTART_OUTPUT_PARAMETER_KEYS = {
        "enabled": "Write IC File",
        "save_at_fixed_datetime": "Write IC File at Fixed DateTime",
        "save_time": "IC Time",
        "recurrence_interval_hours": "Write IC File Reoccurance",
        "write_at_sim_end": "Write IC File at Sim End",
    }

    RESTART_OUTPUT_FILE_PATTERN = "ProjectName.p##.DDMMMYYYY hhmm.rst"

    RESTART_OUTPUT_COMPATIBILITY_NOTE = (
        "HEC-RAS labels restart output as Initial Conditions or Hot Start files. "
        "In HEC-RAS 5.x through 7.0 these output-save settings are stored in the "
        "plan file using Write IC File keys. Restart-file usage remains separate "
        "in the unsteady-flow file as Use Restart and Restart Filename."
    )

    @staticmethod
    def _replace_reference_in_lines(lines, key: str, value: str):
        """Replace exactly one top-level ``key=value`` plan-file record."""
        updated_lines = list(lines)
        matches = []
        in_description = False

        for index, line in enumerate(updated_lines):
            stripped = line.strip()
            if re.match(r'^BEGIN DESCRIPTION:?$', stripped, re.IGNORECASE):
                in_description = True
                continue
            if re.match(r'^END DESCRIPTION$', stripped, re.IGNORECASE):
                in_description = False
                continue
            if not in_description and line.startswith(f"{key}="):
                matches.append(index)

        if len(matches) != 1:
            raise ValueError(
                f"Expected exactly one top-level {key}= record; found {len(matches)}"
            )

        index = matches[0]
        original = updated_lines[index]
        if original.endswith('\r\n'):
            newline = '\r\n'
        elif original.endswith('\n'):
            newline = '\n'
        elif original.endswith('\r'):
            newline = '\r'
        else:
            newline = ''
        updated_lines[index] = f"{key}={value}{newline}"
        return updated_lines

    @staticmethod
    def _replace_top_level_plan_reference(
        plan_file_path: Union[str, Path],
        key: str,
        value: str,
    ) -> None:
        """Rewrite and verify one plan reference without touching descriptions."""
        plan_file_path = Path(plan_file_path)
        with open(
            plan_file_path,
            'r',
            encoding='utf-8',
            errors='replace',
            newline='',
        ) as handle:
            lines = handle.readlines()

        updated_lines = RasPlan._replace_reference_in_lines(lines, key, value)
        _write_ras_text(
            plan_file_path, "".join(updated_lines), encoding="utf-8", errors="replace"
        )

        with open(
            plan_file_path,
            'r',
            encoding='utf-8',
            errors='replace',
            newline='',
        ) as handle:
            verified_lines = handle.readlines()

        RasPlan._replace_reference_in_lines(verified_lines, key, value)
        actual = []
        in_description = False
        for line in verified_lines:
            stripped = line.strip()
            if re.match(r'^BEGIN DESCRIPTION:?$', stripped, re.IGNORECASE):
                in_description = True
                continue
            if re.match(r'^END DESCRIPTION$', stripped, re.IGNORECASE):
                in_description = False
                continue
            if not in_description and line.startswith(f"{key}="):
                actual.append(line.rstrip('\r\n'))
        if actual != [f"{key}={value}"]:
            raise IOError(
                f"Plan reference verification failed for {plan_file_path}: "
                f"expected {key}={value}, found {actual}"
            )
        logger.debug(
            "Updated %s in plan file %s to %s",
            key,
            plan_file_path.name,
            value,
        )

    @staticmethod
    def _refresh_classification(ras_obj, *, refresh_flows: bool = False) -> None:
        """Refresh DataFrames in dependency order after a plan mutation."""
        ras_obj.geom_df = ras_obj.get_geom_entries()
        if refresh_flows:
            ras_obj.flow_df = ras_obj.get_flow_entries()
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
        ras_obj.plan_df = ras_obj.get_plan_entries()
    
    @staticmethod
    @log_call
    def set_geom(plan_number: Union[str, Number], new_geom: Union[str, Number], ras_object=None) -> pd.DataFrame:
        """
        Set the geometry for the specified plan by updating only the plan file.

        Parameters:
            plan_number (Union[str, Number]): The plan number to update (accepts int, float, numpy types, etc.).
            new_geom (Union[str, Number]): The new geometry number to set (accepts int, float, numpy types, etc.).
            ras_object (RasPrj, optional): An optional RAS object instance.

        Returns:
            pd.DataFrame: The updated geometry DataFrame.

        Example:
            updated_geom_df = RasPlan.set_geom('02', '03')

        Note:
            This function updates the Geom File= line in the plan file and 
            updates the ras object's dataframes without modifying the PRJ file.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize plan and geometry numbers to two-digit format
        plan_number = RasUtils.normalize_ras_number(plan_number)
        new_geom = RasUtils.normalize_ras_number(new_geom)

        # Refresh geometry inventory before validating the new reference.
        ras_obj.geom_df = ras_obj.get_geom_entries()
        
        if new_geom not in ras_obj.geom_df['geom_number'].values:
            logger.error(f"Geometry {new_geom} not found in project.")
            raise ValueError(f"Geometry {new_geom} not found in project.")

        # Get the plan file path
        plan_file_path = ras_obj.project_folder / f"{ras_obj.project_name}.p{plan_number}"
        if not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_file_path}")
            raise ValueError(f"Plan file not found: {plan_file_path}")
        
        try:
            RasPlan._replace_top_level_plan_reference(
                plan_file_path,
                'Geom File',
                f"g{new_geom}",
            )
            RasPlan._refresh_classification(ras_obj)
        except Exception as e:
            logger.error(f"Error updating plan file: {e}")
            raise

        logger.info("Set geometry for plan p%s to g%s", plan_number, new_geom)
        logger.debug("Updated plan DataFrame:")
        logger.debug(ras_obj.plan_df)

        return ras_obj.plan_df

    @staticmethod
    @log_call
    def set_steady(plan_number: Union[str, Number], new_steady_flow_number: Union[str, Number], ras_object=None):
        """
        Apply a steady flow file to a plan file.

        Parameters:
        plan_number (Union[str, Number]): Plan number (e.g., '02', 2, or 2.0)
        new_steady_flow_number (Union[str, Number]): Steady flow number to apply (e.g., '01', 1, or 1.0)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        
        Returns:
        None

        Raises:
        ValueError: If the specified steady flow number is not found in the project file
        FileNotFoundError: If the specified plan file is not found

        Example:
        >>> RasPlan.set_steady('02', '01')

        Note:
            This function updates the ras object's dataframes after modifying the project structure.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize plan and flow numbers to two-digit format
        plan_number = RasUtils.normalize_ras_number(plan_number)
        new_steady_flow_number = RasUtils.normalize_ras_number(new_steady_flow_number)

        ras_obj.flow_df = ras_obj.get_flow_entries()

        if new_steady_flow_number not in ras_obj.flow_df['flow_number'].values:
            raise ValueError(f"Steady flow number {new_steady_flow_number} not found in project file.")
        
        plan_file_path = RasPlan.get_plan_path(plan_number, ras_obj)
        if not plan_file_path:
            raise FileNotFoundError(
                f"Plan file not found: {plan_number}. "
                f"See: https://rascommander.info/ras/user-guide/plan-execution/"
            )
        
        try:
            RasPlan._replace_top_level_plan_reference(
                plan_file_path,
                'Flow File',
                f"f{new_steady_flow_number}",
            )
            RasPlan._refresh_classification(ras_obj, refresh_flows=True)
        except Exception as e:
            raise IOError(f"Failed to update steady flow file: {e}")

    @staticmethod
    def _update_steady_in_file(lines, new_steady_flow_number):
        return RasPlan._replace_reference_in_lines(
            lines,
            'Flow File',
            f"f{new_steady_flow_number}",
        )

    @staticmethod
    @log_call
    def set_unsteady(plan_number: Union[str, Number], new_unsteady_flow_number: Union[str, Number], ras_object=None):
        """
        Apply an unsteady flow file to a plan file.

        Parameters:
        plan_number (Union[str, Number]): Plan number (e.g., '04', 4, or 4.0)
        new_unsteady_flow_number (Union[str, Number]): Unsteady flow number to apply (e.g., '01', 1, or 1.0)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        
        Returns:
        None

        Raises:
        ValueError: If the specified unsteady number is not found in the project file
        FileNotFoundError: If the specified plan file is not found

        Example:
        >>> RasPlan.set_unsteady('04', '01')

        Note:
            This function updates the ras object's dataframes after modifying the project structure.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize plan and unsteady flow numbers to two-digit format
        plan_number = RasUtils.normalize_ras_number(plan_number)
        new_unsteady_flow_number = RasUtils.normalize_ras_number(new_unsteady_flow_number)

        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

        if new_unsteady_flow_number not in ras_obj.unsteady_df['unsteady_number'].values:
            raise ValueError(f"Unsteady number {new_unsteady_flow_number} not found in project file.")
        
        plan_file_path = RasPlan.get_plan_path(plan_number, ras_obj)
        if not plan_file_path:
            raise FileNotFoundError(
                f"Plan file not found: {plan_number}. "
                f"See: https://rascommander.info/ras/user-guide/plan-execution/"
            )
        
        try:
            RasPlan._replace_top_level_plan_reference(
                plan_file_path,
                'Flow File',
                f"u{new_unsteady_flow_number}",
            )
            RasPlan._refresh_classification(ras_obj, refresh_flows=True)
        except Exception as e:
            raise IOError(f"Failed to update unsteady flow file: {e}")

    @staticmethod
    def _update_unsteady_in_file(lines, new_unsteady_flow_number):
        return RasPlan._replace_reference_in_lines(
            lines,
            'Flow File',
            f"u{new_unsteady_flow_number}",
        )
    
    @staticmethod
    @log_call
    def set_num_cores(
        plan_number: Union[str, Number],
        num_cores: int,
        ras_object=None,
        *,
        refresh_dataframes: bool = True,
    ):
        """
        Update the maximum number of cores to use in the HEC-RAS plan file.

        Parameters:
        plan_number (Union[str, Number]): Plan number (e.g., '02', 2, or 2.0) or full path to the plan file
        num_cores (int): Maximum number of cores to use
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        refresh_dataframes (bool, optional): Refresh project dataframes after updating the plan.
            Defaults to True. Set to False when modifying an isolated plan copy: with
            an explicit plan path, no initialized project is then required.
        
        Returns:
        None

        Number of cores is controlled by the following parameters in the plan file corresponding to 1D, 2D, Pipe Systems and Pump Stations:
        UNET D1 Cores=  
        UNET D2 Cores=
        PS Cores=

        A value of "0" uses "All Available" cores, and values of 1 or more
        specify an explicit number of cores.
        For complex 1D/2D models with pipe systems, a more complex approach may be needed to optimize performance.  (Suggest writing a custom function based on this code).
        Sets all existing instances of these parameters and inserts missing
        controls in the default plan scope. An omitted core key must not leave
        an explicit request using the native runtime's default core count.


        Notes on setting num_cores in HEC-RAS:
        The recommended setting for num_cores is 2 (most efficient) to 8 (most performant)
        More details in the HEC-Commander Repository Blog "Benchmarking is All You Need"
        https://github.com/billk-FM/HEC-Commander/blob/main/Blog/7._Benchmarking_Is_All_You_Need.md
        
        Microsoft Windows has a maximum of 64 cores that can be allocated to a single Ras.exe process. 

        Example:
        >>> # Using plan number
        >>> RasPlan.set_num_cores('02', 4)
        >>> # Using full path to plan file
        >>> RasPlan.set_num_cores('/path/to/project.p02', 4)
        >>> # Update an isolated copy without refreshing source project metadata
        >>> RasPlan.set_num_cores('/staging/project.p02', 4, refresh_dataframes=False)

        Note:
            By default, this function updates the ras object's dataframes after modifying the plan.
        """
        if isinstance(num_cores, bool) or not isinstance(num_cores, Integral) or num_cores < 0:
            raise ValueError("num_cores must be a nonnegative integer")
        num_cores = int(num_cores)

        ras_obj = ras_object or ras
        if refresh_dataframes:
            ras_obj.check_initialized()

        # An explicit plan path needs no initialized project; a plan number
        # is resolved against the project.
        plan_file_path = RasPlan._resolve_plan_file_path(plan_number, ras_obj)
        if not plan_file_path:
            raise FileNotFoundError(
                f"Plan file not found: {plan_number}. Please provide a valid plan number or path. "
                f"See: https://rascommander.info/ras/user-guide/plan-execution/"
            )
        
        def update_num_cores(lines):
            core_keys = ("UNET D1 Cores", "UNET D2 Cores", "PS Cores")
            updated_lines = list(lines)
            seen = set()
            default_seen = set()
            default_end = len(lines)
            for index, key, _ in _iter_plan_key_lines(lines):
                if key == "UNET D2 Name" and default_end == len(lines):
                    default_end = index
                if key in core_keys:
                    updated_lines[index] = f"{key}= {num_cores}\n"
                    seen.add(key)
                    if index < default_end:
                        default_seen.add(key)
            missing_lines = [
                f"{key}= {num_cores}\n" for key in core_keys
                if key not in seen or (key == "UNET D2 Cores" and key not in default_seen)
            ]
            if missing_lines:
                # A missing D2 default belongs before any named mesh section,
                # rather than accidentally overriding only the final mesh.
                if default_end and not updated_lines[default_end - 1].endswith(("\n", "\r")):
                    updated_lines[default_end - 1] += "\n"
                updated_lines[default_end:default_end] = missing_lines
            return updated_lines
        
        try:
            RasUtils.update_file(plan_file_path, update_num_cores)
        except Exception as e:
            raise IOError(f"Failed to update number of cores in plan file: {e}")
        
        if refresh_dataframes:
            ras_obj.plan_df = ras_obj.get_plan_entries()
            ras_obj.geom_df = ras_obj.get_geom_entries()
            ras_obj.flow_df = ras_obj.get_flow_entries()
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

    # Values HEC-RAS 7.0.x writes for ``UNET 1D Methodology=``.
    _1D_METHODOLOGIES = ("Finite Difference", "Finite Volume")
    # ``Computation Reproducibility Mode=`` values, in GUI order.
    _REPRODUCIBILITY_MODES = {
        0: "Hydraulics Accurate (fastest)",
        1: "More Reproducible (medium)",
        2: "Most Reproducible (slowest)",
    }

    @staticmethod
    def _set_default_scope_plan_key(lines, key: str, value_text: str):
        """Set every ``key=`` line, or insert one before the first named 2D area.

        Lines inside a description block are left alone. A missing key goes
        before the first ``UNET D2 Name=`` section, so it applies to the plan
        default rather than to one 2D area, or at the end of the file.
        """
        updated = list(lines)
        found = False
        insert_at = len(lines)
        for index, line_key, _ in _iter_plan_key_lines(lines):
            if line_key == "UNET D2 Name" and insert_at == len(lines):
                insert_at = index
            if line_key == key:
                updated[index] = f"{key}={value_text}\n"
                found = True
        if not found:
            if insert_at and not updated[insert_at - 1].endswith(("\n", "\r")):
                updated[insert_at - 1] += "\n"
            updated.insert(insert_at, f"{key}={value_text}\n")
        return updated

    @staticmethod
    def _write_default_scope_plan_key(
        plan_number: Union[str, Number, Path],
        key: str,
        value_text: str,
        ras_object,
        refresh_dataframes: bool,
    ) -> None:
        ras_obj = ras_object or ras
        if refresh_dataframes:
            ras_obj.check_initialized()
        # An explicit plan path needs no initialized project; a plan number
        # is resolved against the project.
        plan_file_path = RasPlan._resolve_plan_file_path(plan_number, ras_obj)
        if not plan_file_path:
            raise FileNotFoundError(
                f"Plan file not found: {plan_number}. Please provide a valid plan number or path. "
                f"See: https://rascommander.info/ras/user-guide/plan-execution/"
            )
        try:
            RasUtils.update_file(
                plan_file_path,
                RasPlan._set_default_scope_plan_key,
                key,
                value_text,
            )
        except Exception as e:
            raise IOError(f"Failed to update '{key}' in plan file: {e}")
        if refresh_dataframes:
            ras_obj.plan_df = ras_obj.get_plan_entries()

    @staticmethod
    @log_call
    def set_1d_methodology(
        plan_number: Union[str, Number, Path],
        methodology: str,
        ras_object=None,
        *,
        refresh_dataframes: bool = True,
    ) -> None:
        """
        Select the 1D unsteady solution method in a plan file.

        Writes ``UNET 1D Methodology=Finite Difference`` or
        ``UNET 1D Methodology=Finite Volume``, the values HEC-RAS 7.0 example
        plans and the Unsteady Flow Analysis options use.

        Parameters:
        plan_number (Union[str, Number, Path]): Plan number (e.g., '02') or full path to the plan file
        methodology (str): ``"Finite Difference"`` or ``"Finite Volume"`` (case-insensitive)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        refresh_dataframes (bool, optional): Refresh ``plan_df`` after updating the plan. Defaults to True.
            With False and an explicit plan path, no initialized project is required.

        Returns:
        None

        Raises:
        ValueError: If ``methodology`` is not one of the two supported values.
        FileNotFoundError: If the plan file cannot be found.

        Notes:
        HEC-RAS 7.0.2 rejects a finite volume plan whose upstream flow
        hydrograph has no energy slope. It writes ``<project>.p##.data_errors.txt``
        and computes nothing. Set the slope with
        ``RasUnsteady.set_flow_hydrograph_slope()`` before computing.

        Example:
        >>> RasPlan.set_1d_methodology('04', 'Finite Volume')
        """
        if not isinstance(methodology, str):
            raise ValueError(
                f"methodology must be one of {RasPlan._1D_METHODOLOGIES}"
            )
        normalized = " ".join(methodology.split()).lower()
        matches = [
            value for value in RasPlan._1D_METHODOLOGIES
            if value.lower() == normalized
        ]
        if not matches:
            raise ValueError(
                f"methodology must be one of {RasPlan._1D_METHODOLOGIES}, "
                f"got {methodology!r}"
            )
        RasPlan._write_default_scope_plan_key(
            plan_number,
            "UNET 1D Methodology",
            matches[0],
            ras_object,
            refresh_dataframes,
        )

    @staticmethod
    @log_call
    def set_computation_reproducibility_mode(
        plan_number: Union[str, Number, Path],
        mode: int,
        ras_object=None,
        *,
        refresh_dataframes: bool = True,
    ) -> None:
        """
        Set the plan's ``Computation Reproducibility Mode=`` option.

        HEC-RAS 7.0.2 offers three choices, stored as 0, 1 and 2 in GUI order:

        - ``0``: Hydraulics Accurate (fastest), the default
        - ``1``: More Reproducible (medium)
        - ``2``: Most Reproducible (slowest)

        Parameters:
        plan_number (Union[str, Number, Path]): Plan number (e.g., '02') or full path to the plan file
        mode (int): 0, 1 or 2
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        refresh_dataframes (bool, optional): Refresh ``plan_df`` after updating the plan. Defaults to True.
            With False and an explicit plan path, no initialized project is required.

        Returns:
        None

        Raises:
        ValueError: If ``mode`` is not 0, 1 or 2.
        FileNotFoundError: If the plan file cannot be found.

        Notes:
        With mode 2, HEC-RAS 7.0.2 logs "Conditional Numerical Reproducibility
        mode enabled" and records ``Reproducibility Mode=2`` in the plan HDF
        ``Plan Data/Plan Parameters`` attributes. The plan's core count still
        applies; use ``set_num_cores()`` to fix it.

        Example:
        >>> RasPlan.set_computation_reproducibility_mode('19', 2)
        """
        if (
            isinstance(mode, bool)
            or not isinstance(mode, Integral)
            or int(mode) not in RasPlan._REPRODUCIBILITY_MODES
        ):
            raise ValueError(
                "mode must be 0 (Hydraulics Accurate), 1 (More Reproducible) "
                f"or 2 (Most Reproducible), got {mode!r}"
            )
        RasPlan._write_default_scope_plan_key(
            plan_number,
            "Computation Reproducibility Mode",
            str(int(mode)),
            ras_object,
            refresh_dataframes,
        )

    @staticmethod
    @log_call
    def get_use_existing_ib_tables(
        plan_number_or_path: Union[str, Number, Path], ras_object=None,
    ) -> Optional[bool]:
        """Read the unsteady plan's internal-boundary rating-curve reuse setting.

        Args:
            plan_number_or_path: Plan number or path to a .p## file.
            ras_object: Project used to resolve a plan number. Defaults to the active project.

        Returns:
            True if reuse is allowed, False to recompute all tables, or None
            if the plan omits the setting.

        Raises:
            FileNotFoundError: The plan could not be resolved.
            ValueError: The stored value is unrecognized.
        """
        path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_object)
        if path is None:
            raise FileNotFoundError(f"Plan not found: {plan_number_or_path}")
        lines = _split_ras_records(path.read_bytes().decode("latin-1"))
        for _, key, raw in _iter_plan_key_lines(lines):
            if key.strip() == "UNET Use Existing IB Tables":
                value = raw.strip()
                if value in {"-1", "1", "0"}:
                    return value != "0"
                raise ValueError(f"Invalid UNET Use Existing IB Tables value in {path.name}: {value!r}")
        return None

    @staticmethod
    @log_call
    def set_use_existing_ib_tables(
        plan_number_or_path: Union[str, Number, Path], use_existing: bool, ras_object=None,
    ) -> None:
        """Write the unsteady plan's internal-boundary rating-curve reuse setting.

        Adds the plan setting if it is absent.

        Args:
            plan_number_or_path: Plan number or path to a .p## file.
            use_existing: True selects “Use existing internal boundary tables
                when possible” (-1). False selects “Recompute at all internal
                boundaries” (0).
            ras_object: Project used to resolve a plan number. Defaults to the active project.

        Raises:
            FileNotFoundError: The plan could not be resolved.
            TypeError: use_existing is not a boolean.
        """
        if not isinstance(use_existing, bool):
            raise TypeError("use_existing must be a bool")
        path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_object)
        if path is None:
            raise FileNotFoundError(f"Plan not found: {plan_number_or_path}")
        RasPlan._write_preprocessor_flags(path, {"UNET Use Existing IB Tables": -1 if use_existing else 0})

    @staticmethod
    @log_call
    def set_geom_preprocessor(file_path, run_htab, use_ib_tables, ras_object=None):
        """
        Update the simulation plan file to modify the `Run HTab` and `UNET Use Existing IB Tables` settings.
        
        Parameters:
        file_path (str): Path to the simulation plan file (.p06 or similar) that you want to modify.
        run_htab (int): Value for the `Run HTab` setting:
            - `0` : Do not run the geometry preprocessor, use existing geometry tables.
            - `-1`: Run the geometry preprocessor.
        use_ib_tables (int): Value for the `UNET Use Existing IB Tables` setting:
            - `0`: Recompute at all internal boundaries.
            - `-1`: Use existing internal boundary tables when possible.
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        
        Returns:
        None

        Raises:
        ValueError: If `run_htab` or `use_ib_tables` are not integers or not within the accepted values (`0` or `-1`).
        FileNotFoundError: If the specified file does not exist.
        IOError: If there is an error reading or writing the file.

        Example:
        >>> RasPlan.set_geom_preprocessor('/path/to/project.p06', run_htab=-1, use_ib_tables=0)

        Note:
            This function updates the ras object's dataframes after modifying the project structure.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        RasPlan._update_geom_preprocessor_file(
            file_path,
            run_htab=run_htab,
            use_ib_tables=use_ib_tables,
        )

        # Update the ras object's dataframes
        ras_obj.plan_df = ras_obj.get_plan_entries()
        ras_obj.geom_df = ras_obj.get_geom_entries()
        ras_obj.flow_df = ras_obj.get_flow_entries()
        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

    @staticmethod
    def _update_geom_preprocessor_file(file_path, run_htab, use_ib_tables):
        """Update preprocessor flags without requiring project initialization."""
        if run_htab not in [-1, 0]:
            raise ValueError("Invalid value for `Run HTab`. Expected `0` or `-1`.")
        if use_ib_tables not in [-1, 0]:
            raise ValueError("Invalid value for `UNET Use Existing IB Tables`. Expected `0` or `-1`.")
        
        RasPlan._write_preprocessor_flags(
            Path(file_path), {"Run HTab": run_htab, "UNET Use Existing IB Tables": use_ib_tables},
        )

    @staticmethod
    def _write_preprocessor_flags(path: Path, settings: Dict[str, int]) -> None:
        """Write top-level flags without decoding or rewriting unrelated records."""
        original = path.read_bytes().decode("latin-1")
        lines = _split_ras_records(original)
        missing = settings.copy()
        for i, key, raw in _iter_plan_key_lines(lines):
            if key.strip() in settings:
                value = settings[key.strip()]
                ending = raw[len(raw.rstrip("\r\n")):]
                lines[i] = f"{key}= {value} {ending}"
                missing.pop(key.strip(), None)
        if missing:
            RasPlan._terminate_line_before(lines, len(lines))
            lines.extend(f"{key}= {value} \r\n" for key, value in missing.items())
        updated = "".join(lines)
        if updated != original:
            _replace_ras_bytes(path, updated.encode("latin-1"))

    @staticmethod
    @log_call
    def get_results_path(plan_number: Union[str, Number], ras_object=None) -> Optional[Path]:
        """
        Retrieve the results file path for a given HEC-RAS plan number.

        Args:
            plan_number (Union[str, Number]): The HEC-RAS plan number for which to find the results path (e.g., '02', 2, or 2.0).
            ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
            Optional[Path]: The full path to the results file if found and the file exists, or None if not found.

        Raises:
            RuntimeError: If the project is not initialized.

        Example:
            >>> ras_plan = RasPlan()
            >>> results_path = ras_plan.get_results_path('01')
            >>> if results_path:
            ...     print(f"Results file found at: {results_path}")
            ... else:
            ...     print("Results file not found.")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        
        # Update the plan dataframe in the ras instance to ensure it is current
        ras_obj.plan_df = ras_obj.get_plan_entries()

        # Normalize plan number to two-digit format
        plan_number = RasUtils.normalize_ras_number(plan_number)
        
        plan_entry = ras_obj.plan_df[ras_obj.plan_df['plan_number'] == plan_number]
        if not plan_entry.empty:
            results_path = plan_entry['HDF_Results_Path'].iloc[0]
            if results_path and Path(results_path).exists():
                return Path(results_path)
            else:
                return None
        else:
            return None

    @staticmethod
    @log_call
    def get_plan_path(plan_number: Union[str, Number], ras_object=None) -> Optional[Path]:
        """
        Return the full path for a given plan number.

        This method ensures that the latest plan entries are included by refreshing
        the plan dataframe before searching for the requested plan number.

        Args:
        plan_number (Union[str, Number]): The plan number to search for (e.g., '01', 1, or 1.0).
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        Optional[Path]: The full path of the plan file if found, None otherwise.

        Raises:
        RuntimeError: If the project is not initialized.

        Example:
        >>> ras_plan = RasPlan()
        >>> plan_path = ras_plan.get_plan_path('01')
        >>> if plan_path:
        ...     print(f"Plan file found at: {plan_path}")
        ... else:
        ...     print("Plan file not found.")
        >>> # Integer input also works
        >>> plan_path = ras_plan.get_plan_path(1)
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize plan number to two-digit format
        plan_number = RasUtils.normalize_ras_number(plan_number)
        
        plan_df = ras_obj.get_plan_entries()
        
        plan_path = plan_df[plan_df['plan_number'] == plan_number]

        if not plan_path.empty:
            if 'full_path' in plan_path.columns and not pd.isna(plan_path['full_path'].iloc[0]):
                return Path(plan_path['full_path'].iloc[0])
            else:
                # Fallback to constructing path
                return ras_obj.project_folder / f"{ras_obj.project_name}.p{plan_number}"
        return None

    @staticmethod
    @log_call
    def get_flow_path(flow_number: Union[str, Number], ras_object=None) -> Optional[Path]:
        """
        Return the full path for a given flow number.

        Args:
        flow_number (Union[str, Number]): The flow number to search for (e.g., '01', 1, or 1.0).
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        Optional[Path]: The full path of the flow file if found, None otherwise.

        Raises:
        RuntimeError: If the project is not initialized.

        Example:
        >>> ras_plan = RasPlan()
        >>> flow_path = ras_plan.get_flow_path('01')
        >>> if flow_path:
        ...     print(f"Flow file found at: {flow_path}")
        ... else:
        ...     print("Flow file not found.")
        >>> # Integer input also works
        >>> flow_path = ras_plan.get_flow_path(1)
        """
        return RasPlan._get_component_path(
            component_number=flow_number,
            df_attr='flow_df',
            number_column='flow_number',
            prj_entry_type='Flow',
            file_prefix='f',
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def get_unsteady_path(unsteady_number: Union[str, Number], ras_object=None) -> Optional[Path]:
        """
        Return the full path for a given unsteady number.

        Args:
        unsteady_number (Union[str, Number]): The unsteady number to search for (e.g., '01', 1, or 1.0).
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        Optional[Path]: The full path of the unsteady file if found, None otherwise.

        Raises:
        RuntimeError: If the project is not initialized.

        Example:
        >>> ras_plan = RasPlan()
        >>> unsteady_path = ras_plan.get_unsteady_path('01')
        >>> if unsteady_path:
        ...     print(f"Unsteady file found at: {unsteady_path}")
        ... else:
        ...     print("Unsteady file not found.")
        >>> # Integer input also works
        >>> unsteady_path = ras_plan.get_unsteady_path(1)
        """
        return RasPlan._get_component_path(
            component_number=unsteady_number,
            df_attr='unsteady_df',
            number_column='unsteady_number',
            prj_entry_type='Unsteady',
            file_prefix='u',
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def get_geom_path(geom_number: Union[str, Number], ras_object=None) -> Optional[Path]:
        """
        Return the full path for a given geometry number.

        Args:
        geom_number (Union[str, Number]): The geometry number to search for (e.g., '01', 1, or 1.0).
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        Optional[Path]: The full path of the geometry file if found, None otherwise.

        Raises:
        RuntimeError: If the project is not initialized.

        Example:
        >>> ras_plan = RasPlan()
        >>> geom_path = ras_plan.get_geom_path('01')
        >>> if geom_path:
        ...     print(f"Geometry file found at: {geom_path}")
        ... else:
        ...     print("Geometry file not found.")
        >>> # Integer input also works
        >>> geom_path = ras_plan.get_geom_path(1)
        """
        _logger = get_logger(__name__)

        if geom_number is None:
            _logger.warning("Provided geometry number is None")
            return None

        try:
            result = RasPlan._get_component_path(
                component_number=geom_number,
                df_attr='geom_df',
                number_column='geom_number',
                prj_entry_type='Geom',
                file_prefix='g',
                ras_object=ras_object,
            )
            if result is not None:
                _logger.debug("Found geometry path: %s", result)
            else:
                _logger.warning(f"No geometry file found with number: {geom_number}")
            return result
        except Exception as e:
            _logger.error(f"Error in get_geom_path: {str(e)}")
            return None

    # Clone Functions to copy unsteady, flow, and geometry files from templates

    @staticmethod
    @log_call
    def clone_plan(
        template_plan: Union[str, Number],
        new_shortid=None,
        new_plan_shortid=None,
        new_title=None,
        geometry: Union[str, Number] = None,
        unsteady_flow: Union[str, Number] = None,
        steady_flow: Union[str, Number] = None,
        num_cores: int = None,
        intervals: Dict = None,
        run_flags: Dict = None,
        description: str = None,
        ras_object=None
    ) -> str:
        """
        Create a new plan file based on a template and optionally configure it.

        This function clones a plan file and can optionally configure multiple
        settings in one call, reducing the need for separate function calls.

        Parameters:
        template_plan (Union[str, Number]): Plan number to use as template (e.g., '01', 1, or 1.0)
        new_shortid (str, optional): New short identifier for the plan file (max 24 chars).
                                     If not provided, appends '_copy' to original.
                                     Alias: new_plan_shortid (for improved clarity)
        new_plan_shortid (str, optional): Alias for new_shortid. If both are provided,
                                          new_plan_shortid takes precedence.
        new_title (str, optional): New plan title (max 32 chars, updates "Plan Title=" line).
                                   If not provided, keeps original title.
        geometry (Union[str, Number], optional): Geometry file number to assign to the new plan.
        unsteady_flow (Union[str, Number], optional): Unsteady flow file number to assign.
        steady_flow (Union[str, Number], optional): Steady flow file number to assign.
        num_cores (int, optional): Number of compute cores to use.
        intervals (Dict, optional): Plan intervals to set. Keys can include:
            - 'computation' or 'computation_interval': e.g., '5SEC', '1MIN'
            - 'output' or 'output_interval': e.g., '15MIN', '1HOUR'
            - 'mapping' or 'mapping_interval': e.g., '1HOUR'
            - 'hydrograph' or 'hydrograph_output_interval': e.g., '15MIN'
        run_flags (Dict, optional): Run flags to set. Keys can include:
            - 'geometry_preprocessor': bool
            - 'unsteady_flow_simulation': bool
            - 'post_processor': bool
            - 'floodplain_mapping': bool
            - 'sediment': bool
            - 'water_quality': bool
        description (str, optional): Plan description text.
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        str: New plan number

        Example:
        >>> # Simple clone (original behavior)
        >>> new_plan = RasPlan.clone_plan('01')
        >>>
        >>> # Clone with full configuration in one call
        >>> new_plan = RasPlan.clone_plan(
        ...     '01',
        ...     new_plan_shortid='Sensitivity_01',
        ...     geometry='01',
        ...     unsteady_flow='02',
        ...     num_cores=4,
        ...     intervals={'computation': '5SEC', 'output': '1MIN'},
        ...     run_flags={'geometry_preprocessor': True, 'unsteady_flow_simulation': True},
        ...     description='Sensitivity run with modified Manning\'s n'
        ... )

        Note:
            Both new_shortid and new_title are optional.
            new_plan_shortid is an alias for new_shortid for improved clarity.
            Configuration parameters are applied after the clone is created.
            This function updates the ras object's dataframes after modifying the project structure.
        """
        # Handle parameter aliasing: new_plan_shortid takes precedence if both provided
        if new_plan_shortid is not None:
            new_shortid = new_plan_shortid

        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize plan number to two-digit format
        template_plan = RasUtils.normalize_ras_number(template_plan)

        # Validate new_title length if provided
        if new_title is not None and len(new_title) > 32:
            raise ValueError(
                f"Plan title must be 32 characters or less. "
                f"Got {len(new_title)} characters: '{new_title}'"
            )

        ensure_project_available(ras_obj.prj_file)  # before any file changes

        # Update plan entries without reinitializing the entire project
        ras_obj.plan_df = ras_obj.get_prj_entries('Plan')

        new_plan_num = RasPlan.get_next_number(ras_obj.plan_df['plan_number'])
        template_plan_path = ras_obj.project_folder / f"{ras_obj.project_name}.p{template_plan}"
        new_plan_path = ras_obj.project_folder / f"{ras_obj.project_name}.p{new_plan_num}"

        def update_plan_metadata(lines):
            """Update both Plan Title and Short Identifier"""
            title_pattern = re.compile(r'^Plan Title=(.*)$', re.IGNORECASE)
            shortid_pattern = re.compile(r'^Short Identifier=(.*)$', re.IGNORECASE)

            for i, line in enumerate(lines):
                # Update Plan Title if new_title provided
                title_match = title_pattern.match(line.strip())
                if title_match and new_title is not None:
                    lines[i] = f"Plan Title={new_title[:32]}\n"
                    continue

                # Update Short Identifier
                shortid_match = shortid_pattern.match(line.strip())
                if shortid_match:
                    current_shortid = shortid_match.group(1)
                    if new_shortid is None:
                        new_shortid_value = (current_shortid + "_copy")[:24]
                    else:
                        new_shortid_value = new_shortid[:24]
                    lines[i] = f"Short Identifier={new_shortid_value}\n"

            return lines

        # Use RasUtils to clone the file and update metadata
        RasUtils.clone_file(template_plan_path, new_plan_path, update_plan_metadata)

        # Use RasUtils to update the project file
        RasUtils.update_project_file(ras_obj.prj_file, 'Plan', new_plan_num, ras_object=ras_obj)

        # Re-initialize the ras global object
        ras_obj.initialize(
            ras_obj.project_folder,
            ras_obj.ras_exe_path,
            suppress_logging=getattr(ras_obj, "suppress_logging", True),
            prj_file=_matching_copied_prj_file(
                ras_obj.project_folder, ras_obj.prj_file
            ),
            load_results_summary=getattr(
                ras_obj, "load_results_summary", True
            ),
            load_hdf_metadata=getattr(ras_obj, "load_hdf_metadata", True),
        )

        ras_obj.plan_df = ras_obj.get_plan_entries()
        ras_obj.geom_df = ras_obj.get_geom_entries()
        ras_obj.flow_df = ras_obj.get_flow_entries()
        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

        # Apply optional configuration parameters
        if geometry is not None:
            RasPlan.set_geom(new_plan_num, geometry, ras_object=ras_obj)

        if unsteady_flow is not None:
            RasPlan.set_unsteady(new_plan_num, unsteady_flow, ras_object=ras_obj)

        if steady_flow is not None:
            RasPlan.set_steady(new_plan_num, steady_flow, ras_object=ras_obj)

        if num_cores is not None:
            RasPlan.set_num_cores(new_plan_num, num_cores, ras_object=ras_obj)

        if intervals is not None:
            # Map flexible keys to actual parameter names
            interval_kwargs = {}
            key_mapping = {
                'computation': 'computation_interval',
                'computation_interval': 'computation_interval',
                'output': 'output_interval',
                'output_interval': 'output_interval',
                'mapping': 'mapping_interval',
                'mapping_interval': 'mapping_interval',
                'hydrograph': 'output_interval',
                'hydrograph_output_interval': 'output_interval',
                'instantaneous': 'instantaneous_interval',
                'instantaneous_interval': 'instantaneous_interval',
                'detailed': 'instantaneous_interval',
                'detailed_output_interval': 'instantaneous_interval',
            }
            for key, value in intervals.items():
                mapped_key = key_mapping.get(key.lower().replace(' ', '_'))
                if mapped_key:
                    interval_kwargs[mapped_key] = value
            if interval_kwargs:
                RasPlan.update_plan_intervals(new_plan_num, ras_object=ras_obj, **interval_kwargs)

        if run_flags is not None:
            RasPlan.update_run_flags(new_plan_num, ras_object=ras_obj, **run_flags)

        if description is not None:
            RasPlan.update_plan_description(new_plan_num, description, ras_object=ras_obj)

        return new_plan_num

    @staticmethod
    @log_call
    def clone_unsteady(template_unsteady: Union[str, Number], new_title=None, ras_object=None):
        """
        Copy unsteady flow files from a template, find the next unsteady number,
        and update the project file accordingly.

        Parameters:
        template_unsteady (Union[str, Number]): Unsteady flow number to use as template (e.g., '01', 1, or 1.0)
        new_title (str, optional): New flow title (max 32 chars, updates "Flow Title=" line)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        str: New unsteady flow number (e.g., '03')

        Example:
        >>> # String input
        >>> new_unsteady_num = RasPlan.clone_unsteady('01',
        ...                                           new_title='Unsteady - HEC-RAS 4.1')
        >>> print(f"New unsteady flow file created: u{new_unsteady_num}")
        >>> # Integer input also works
        >>> new_unsteady_num = RasPlan.clone_unsteady(1)

        Note:
            This function updates the ras object's dataframes after modifying the project structure.
        """
        return RasPlan._clone_component(
            template_number=template_unsteady,
            component_type='Unsteady',
            file_prefix='u',
            df_attr='unsteady_df',
            number_column='unsteady_number',
            new_title=new_title,
            title_keyword='Flow Title',
            copy_hdf=True,
            ras_object=ras_object,
        )


    @staticmethod
    @log_call
    def clone_steady(template_flow: Union[str, Number], new_title=None, ras_object=None):
        """
        Copy steady flow files from a template, find the next flow number,
        and update the project file accordingly.

        Parameters:
        template_flow (Union[str, Number]): Flow number to use as template (e.g., '01', 1, or 1.0)
        new_title (str, optional): New flow title (max 32 chars, updates "Flow Title=" line)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        str: New flow number (e.g., '03')

        Example:
        >>> # String input
        >>> new_flow_num = RasPlan.clone_steady('01',
        ...                                      new_title='Steady Flow - HEC-RAS 4.1')
        >>> print(f"New steady flow file created: f{new_flow_num}")
        >>> # Integer input also works
        >>> new_flow_num = RasPlan.clone_steady(1)

        Note:
            This function updates the ras object's dataframes after modifying the project structure.
        """
        return RasPlan._clone_component(
            template_number=template_flow,
            component_type='Flow',
            file_prefix='f',
            df_attr='flow_df',
            number_column='flow_number',
            new_title=new_title,
            title_keyword='Flow Title',
            copy_hdf=False,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def clone_geom(template_geom: Union[str, Number], ras_object=None) -> str:
        """
        Copy geometry files from a template, find the next geometry number,
        and update the project file accordingly.

        .. deprecated::
            Use :meth:`RasGeo.clone_geom` instead, which supports
            ``new_title`` and ``description`` parameters.

        Parameters:
        template_geom (Union[str, Number]): Geometry number to use as template (e.g., '01', 1, or 1.0)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        str: New geometry number (e.g., '03')

        Example:
        >>> # String input
        >>> new_geom_num = RasPlan.clone_geom('01')
        >>> # Integer input also works
        >>> new_geom_num = RasPlan.clone_geom(1)

        Note:
            This function updates the ras object's dataframes after modifying the project structure.
        """
        from .RasGeo import RasGeo
        return RasGeo.clone_geom(template_geom, ras_object=ras_object)

    @staticmethod
    @log_call
    def get_next_number(existing_numbers):
        """
        Determine the next available number from a list of existing numbers.
        
        Parameters:
        existing_numbers (list): List of existing numbers as strings
        
        Returns:
        str: Next available number as a zero-padded string
        
        Example:
        >>> existing_numbers = ['01', '02', '04']
        >>> RasPlan.get_next_number(existing_numbers)
        '03'
        >>> existing_numbers = ['01', '02', '03']
        >>> RasPlan.get_next_number(existing_numbers)
        '04'
        """
        existing_numbers = sorted(int(num) for num in existing_numbers)
        next_number = 1
        for num in existing_numbers:
            if num == next_number:
                next_number += 1
            else:
                break
        return f"{next_number:02d}"

    @staticmethod
    @log_call
    def get_plan_value(
        plan_number_or_path: Union[str, Path],
        key: str,
        ras_object=None
    ) -> Any:
        """
        Retrieve a specific value from a HEC-RAS plan file.

        Parameters:
        plan_number_or_path (Union[str, Path]): The plan number (1 to 99) or full path to the plan file
        key (str): The key to retrieve from the plan file
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Returns:
        Any: The value associated with the specified key

        Raises:
        ValueError: If the plan file is not found
        IOError: If there's an error reading the plan file

        Available keys and their expected types:
        - 'Computation Interval' (str): Time value for computational time step (e.g., '5SEC', '2MIN')
        - 'DSS File' (str): Name of the DSS file used
        - 'Flow File' (str): Name of the flow input file
        - 'Friction Slope Method' (int): Method selection for friction slope (e.g., 1, 2)
        - 'Geom File' (str): Name of the geometry input file
        - 'Mapping Interval' (str): Time interval for mapping output
        - 'Plan File' (str): Name of the plan file
        - 'Plan Title' (str): Title of the simulation plan
        - 'Program Version' (str): Version number of HEC-RAS
        - 'Run HTab' (int): Flag to run HTab module (-1 or 1)
        - 'Run Post Process' (int): Flag to run post-processing (-1 or 1)
        - 'Run Sediment' (int): Flag to run sediment transport module (0 or 1)
        - 'Run UNET' (int): Flag to run unsteady network module (-1 or 1)
        - 'Run WQNET' (int): Flag to run water quality module (0 or 1)
        - 'Short Identifier' (str): Short name or ID for the plan
        - 'Simulation Date' (str): Start and end dates/times for simulation
        - 'UNET D1 Cores' (int): Number of cores used in 1D calculations
        - 'UNET D2 Cores' (int): Number of cores used in 2D calculations
        - 'PS Cores' (int): Number of cores used in parallel simulation
        - 'UNET Use Existing IB Tables' (int): Flag for using existing internal boundary tables (-1, 0, or 1)
        - 'UNET 1D Methodology' (str): 1D calculation methodology
        - 'UNET D2 Solver Type' (str): 2D solver type
        - 'UNET D2 Name' (str): Name of the 2D area
        - 'Run RASMapper' (int): Flag to run RASMapper for floodplain mapping (-1 for on, 0 for off)
        
        Note: 
        Writing Multi line keys like 'Description' are not supported by this function.

        Example:
        >>> computation_interval = RasPlan.get_plan_value("01", "Computation Interval")
        >>> print(f"Computation interval: {computation_interval}")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        supported_plan_keys = {
            'Description', 'Computation Interval', 'DSS File', 'Flow File', 'Friction Slope Method',
            'Geom File', 'Mapping Interval', 'Plan File', 'Plan Title', 'Program Version',
            'Run HTab', 'Run Post Process', 'Run Sediment', 'Run UNet', 'Run UNET', 'Run WQNET',
            'Short Identifier', 'Simulation Date', 'UNET D1 Cores', 'UNET D2 Cores', 'PS Cores',
            'UNET Use Existing IB Tables', 'UNET 1D Methodology', 'UNET D2 Solver Type', 
            'UNET D2 Name', 'Run RASMapper', 'Run HTab', 'Run UNET',
            'Write IC File', 'Write IC File at Fixed DateTime', 'IC Time',
            'Write IC File Reoccurance', 'Write IC File at Sim End',
            'Output Interval', 'Instantaneous Interval', 'Write Detailed',
            'HDF Write Warmup', 'HDF Write Time Slices', 'HDF Flush', 'HDF Compression',
            'HDF Chunk Size', 'HDF Spatial Parts', 'HDF Use Max Rows', 'HDF Fixed Rows'
        }

        if key not in supported_plan_keys:
            logger = logging.getLogger(__name__)
            logger.warning("Unknown plan key requested: %s", key)
            logger.debug(
                "Supported plan keys for get_plan_value(): %s",
                ", ".join(sorted(supported_plan_keys)),
            )

        plan_file_path = Path(plan_number_or_path)
        if not plan_file_path.is_file():
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object=ras_obj)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found: {plan_file_path}")

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                content = file.read()
        except IOError as e:
            logger = logging.getLogger(__name__)
            logger.error(f"Error reading plan file {plan_file_path}: {e}")
            raise

        # Handle core settings specially to convert to integers
        core_keys = {'UNET D1 Cores', 'UNET D2 Cores', 'PS Cores'}
        found_value = None
        if key != 'Description':
            for _, line_key, raw in _iter_plan_key_lines(content.splitlines()):
                if line_key == key:
                    found_value = raw.strip()
                    break
        if key in core_keys:
            if found_value is not None:
                try:
                    return int(found_value)
                except ValueError:
                    logger = logging.getLogger(__name__)
                    logger.error(f"Could not convert {key} value to integer")
                    return None
            else:
                logger = logging.getLogger(__name__)
                logger.debug(f"Key '{key}' not found in the plan file.")
                return None
        elif key == 'Description':
            match = re.search(r'Begin DESCRIPTION(.*?)END DESCRIPTION', content, re.DOTALL)
            return match.group(1).strip() if match else None
        else:
            if found_value is not None:
                return found_value
            else:
                logger = logging.getLogger(__name__)
                logger.debug(f"Key '{key}' not found in the plan file.")
                return None





    @staticmethod
    @log_call
    def update_run_flags(
        plan_number_or_path: Union[str, Path],
        geometry_preprocessor: bool = None,
        unsteady_flow_simulation: bool = None,
        run_sediment: bool = None,
        post_processor: bool = None,
        floodplain_mapping: bool = None,
        ras_object=None
    ) -> None:
        """
        Update the run flags in a HEC-RAS plan file.

        Parameters:
        plan_number_or_path (Union[str, Path]): The plan number (1 to 99) or full path to the plan file
        geometry_preprocessor (bool, optional): Set Geometry Preprocessor (Run HTab, -1 = ON, 0 = OFF)
        unsteady_flow_simulation (bool, optional): Set Unsteady Flow (Run UNet, -1 = ON, 0 = OFF)
        run_sediment (bool, optional): Set Run Sediment (Run Sediment, -1 = ON, 0 = OFF)
        post_processor (bool, optional): Set Post Processor (Run PostProcess, -1 = ON, 0 = OFF)
        floodplain_mapping (bool, optional): Set Floodplain Mapping (Run RASMapper, -1 = ON, 0 = OFF)
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Raises:
        ValueError: If the plan file is not found
        IOError: If there's an error reading or writing the plan file

        Notes:
        - -1 is ON, 0 is OFF
        - Lines affected in plan file:
            Run HTab= -1           # geometry_preprocessor
            Run UNet= -1           # unsteady_flow_simulation
            Run Sediment= 0        # run_sediment
            Run PostProcess= -1    # post_processor
            Run RASMapper= 0       # floodplain_mapping

        Example:
        >>> RasPlan.update_run_flags("01", geometry_preprocessor=True, unsteady_flow_simulation=True, run_sediment=False, post_processor=True, floodplain_mapping=False)
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = Path(plan_number_or_path)
        if not plan_file_path.is_file():
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object=ras_obj)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found: {plan_file_path}")

        # Map arguments to plan keys (string in file : argument, ON=-1, OFF=0)
        flag_map = [
            ("Run HTab", geometry_preprocessor),
            ("Run UNet", unsteady_flow_simulation),
            ("Run Sediment", run_sediment),
            ("Run PostProcess", post_processor),
            ("Run RASMapper", floodplain_mapping)
        ]

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Annotate which flags got edited for logger
            updated_lines = 0

            for flag, value in flag_map:
                if value is not None:
                    # Find and update the line
                    found = False
                    for idx, line in enumerate(lines):
                        if line.strip().startswith(f"{flag}="):
                            lines[idx] = f"{flag}= {-1 if value else 0}\n"
                            updated_lines += 1
                            found = True
                            break
                    if not found:
                        # If not present, add the line at end (optional; original HEC-RAS behavior retains missing as OFF)
                        lines.append(f"{flag}= {-1 if value else 0}\n")
                        updated_lines += 1

            _write_ras_text(
                plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
            )

            logger = get_logger(__name__)
            logger.info(
                "Updated run flags in plan file: %s (flags modified: %d)",
                plan_file_path.name,
                updated_lines,
            )
            logger.debug("Updated run flags in plan file path: %s", plan_file_path)

        except IOError as e:
            logger = get_logger(__name__)
            logger.error(f"Error updating run flags in plan file {plan_file_path}: {e}")
            raise


    # ------------------------------------------------------------------
    # Output / mapping interval support
    # ------------------------------------------------------------------

    # Plan-file keys controlling the unsteady output cadence, keyed by the
    # ras-commander argument name. HEC-RAS GUI names are in the comments.
    PLAN_INTERVAL_KEYS = {
        "computation": "Computation Interval",      # Computation Interval
        "output": "Output Interval",                # Hydrograph Output Interval
        "instantaneous": "Instantaneous Interval",  # Detailed Output Interval
        "mapping": "Mapping Interval",              # Mapping Output Interval
    }

    # Interval strings offered by the HEC-RAS 5.0.7 - 7.0 unsteady-flow
    # editor drop-downs (verified against the string tables in Ras.exe for
    # 5.0.7, 6.3.1, 6.6 and 7.0).
    VALID_PLAN_INTERVALS = (
        '0.1SEC', '0.2SEC', '0.3SEC', '0.4SEC', '0.5SEC',
        '1SEC', '2SEC', '3SEC', '4SEC', '5SEC', '6SEC', '10SEC', '12SEC',
        '15SEC', '20SEC', '30SEC',
        '1MIN', '2MIN', '3MIN', '4MIN', '5MIN', '6MIN', '10MIN', '12MIN',
        '15MIN', '20MIN', '30MIN',
        '1HOUR', '2HOUR', '3HOUR', '4HOUR', '6HOUR', '8HOUR', '12HOUR',
        '1DAY', '1WEEK', '1MON', '1YEAR',
    )

    # MON and YEAR are calendar based; nominal 30/365 day lengths are used only
    # for ordering, never for multiple checks.
    _INTERVAL_UNIT_SECONDS = {
        "SEC": 1.0, "MIN": 60.0, "HOUR": 3600.0, "DAY": 86400.0,
        "WEEK": 604800.0, "MON": 2592000.0, "YEAR": 31536000.0,
    }

    @staticmethod
    def interval_to_seconds(interval: str) -> float:
        """
        Convert a HEC-RAS interval string (e.g. ``'15MIN'``) to seconds.

        Raises:
            ValueError: If the string is not a valid HEC-RAS interval.
        """
        text = str(interval).strip().upper()
        if text not in RasPlan.VALID_PLAN_INTERVALS:
            raise ValueError(
                f"Invalid HEC-RAS interval '{interval}'. "
                f"Must be one of {list(RasPlan.VALID_PLAN_INTERVALS)}"
            )
        match = re.fullmatch(r"([\d.]+)(SEC|MIN|HOUR|DAY|WEEK|MON|YEAR)", text)
        return float(match.group(1)) * RasPlan._INTERVAL_UNIT_SECONDS[match.group(2)]

    @staticmethod
    def _is_multiple(value_s: float, base_s: float, text: str = "") -> bool:
        if str(text).upper().endswith(("MON", "YEAR")):
            return True  # calendar based; not comparable to a fixed step
        ratio = value_s / base_s
        return abs(ratio - round(ratio)) < 1e-9

    @staticmethod
    def validate_plan_intervals(
        computation_interval: Optional[str] = None,
        output_interval: Optional[str] = None,
        instantaneous_interval: Optional[str] = None,
        mapping_interval: Optional[str] = None,
        simulation_start_time: Optional[str] = None,
    ) -> List[str]:
        """
        Check interval strings and their relationships against HEC-RAS rules.

        Rules (HEC-RAS 6.x unsteady-flow editor; messages taken from the Ras.exe
        string table and the HEC-RAS User's Manual "Unsteady Flow Computation
        Settings"):

        - every value must be one of ``VALID_PLAN_INTERVALS``;
        - the Hydrograph (``output``), Detailed (``instantaneous``) and Mapping
          intervals must each be >= the computation interval and an even multiple
          of it ("... needs to be an even interval of the computation time step");
        - a Detailed interval smaller than the Hydrograph interval logs a warning
          only ("The interval for detailed output is less than the hydrograph
          output interval" exists in Ras.exe, but it was not confirmed to block a
          compute, so it is not returned as a problem);
        - when ``simulation_start_time`` (``'HH:MM'``) is given, it must fall on a
          multiple of the Hydrograph output interval (HEC-RAS: "change the
          simulation Starting Time to an even interval of the selected Hydrograph
          Output Interval").

        Pass only the values you know; relationships are checked only when both
        sides are supplied.

        Returns:
            List[str]: Human-readable problems (empty when everything is valid);
            advisory conditions are logged as warnings instead.
        """
        problems: List[str] = []
        supplied = {
            'Computation Interval': computation_interval,
            'Output Interval': output_interval,
            'Instantaneous Interval': instantaneous_interval,
            'Mapping Interval': mapping_interval,
        }
        seconds: Dict[str, float] = {}
        for key, value in supplied.items():
            if value is None:
                continue
            try:
                seconds[key] = RasPlan.interval_to_seconds(value)
            except ValueError:
                problems.append(
                    f"Invalid {key}: {value!r}. Must be one of {list(RasPlan.VALID_PLAN_INTERVALS)}"
                )

        comp = seconds.get('Computation Interval')
        if comp is not None:
            for key in ('Output Interval', 'Instantaneous Interval', 'Mapping Interval'):
                value_s = seconds.get(key)
                if value_s is None:
                    continue
                if value_s < comp:
                    problems.append(
                        f"{key} ({supplied[key]}) is less than the Computation Interval ({computation_interval})"
                    )
                elif not RasPlan._is_multiple(value_s, comp, supplied[key]):
                    problems.append(
                        f"{key} ({supplied[key]}) must be an even multiple of the "
                        f"Computation Interval ({computation_interval})"
                    )

        out_s, det_s = seconds.get('Output Interval'), seconds.get('Instantaneous Interval')
        if out_s is not None and det_s is not None and det_s < out_s:
            # Ras.exe contains this message, but no source (manual or compute)
            # shows that HEC-RAS refuses to run, so it is advisory only.
            logger.warning(
                "Instantaneous (detailed) Interval (%s) is less than the Output "
                "(hydrograph) Interval (%s); HEC-RAS reports this as a problem in the "
                "unsteady flow editor but it was not confirmed to block a compute",
                instantaneous_interval, output_interval,
            )

        if simulation_start_time and out_s is not None and out_s < 86400.0:
            match = re.match(r"\s*(\d{1,2}):?(\d{2})", str(simulation_start_time))
            if match:
                start_s = int(match.group(1)) * 3600 + int(match.group(2)) * 60
                if not RasPlan._is_multiple(start_s, out_s):
                    problems.append(
                        f"Simulation start time {simulation_start_time} is not an even multiple of "
                        f"the Output Interval ({output_interval}); HEC-RAS will refuse to compute"
                    )
        return problems

    @staticmethod
    @log_call
    def get_plan_intervals(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Optional[str]]:
        """
        Read the computation, output, detailed and mapping intervals from a plan file.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            ras_object: Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Optional[str]]: Keys ``computation``, ``output`` (Hydrograph
            Output Interval), ``instantaneous`` (Detailed Output Interval) and
            ``mapping``; values are the raw plan strings (e.g. ``'15MIN'``) or None
            when the key is absent.

        Raises:
            ValueError: If the plan file cannot be found.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not Path(plan_file_path).exists():
            raise ValueError(f"Plan file not found: {plan_number_or_path}")

        key_to_name = {v: k for k, v in RasPlan.PLAN_INTERVAL_KEYS.items()}
        values: Dict[str, Optional[str]] = {name: None for name in RasPlan.PLAN_INTERVAL_KEYS}
        with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
            lines = file.readlines()
        for _, key, raw in _iter_plan_key_lines(lines):
            name = key_to_name.get(key)
            if name and values[name] is None:
                values[name] = raw.strip()
        return values

    @staticmethod
    @log_call
    def update_plan_intervals(
        plan_number_or_path: Union[str, Path],
        computation_interval: Optional[str] = None,
        output_interval: Optional[str] = None,
        instantaneous_interval: Optional[str] = None,
        mapping_interval: Optional[str] = None,
        ras_object=None,
        *,
        validate: bool = True
    ) -> None:
        """
        Update the computation, output, detailed and mapping intervals in a plan file.

        Parameters:
        plan_number_or_path (Union[str, Path]): The plan number (1 to 99) or full path to the plan file
        computation_interval (Optional[str]): New computation interval. Valid entries are
            ``RasPlan.VALID_PLAN_INTERVALS`` ('0.1SEC' ... '1SEC' ... '1MIN' ... '1HOUR' ...
            '1DAY', '1WEEK', '1MON', '1YEAR').
        output_interval (Optional[str]): Hydrograph Output Interval (``Output Interval=``).
        instantaneous_interval (Optional[str]): Detailed Output Interval (``Instantaneous Interval=``).
        mapping_interval (Optional[str]): Mapping Output Interval (``Mapping Interval=``).
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.
        validate (bool): Keyword-only. Check the relationships described in
            ``validate_plan_intervals`` against the *resulting* plan (new values merged
            with those already in the file, including values you did not change, plus
            the simulation start time). Default True.

        Raises:
        ValueError: If the plan file is not found or if an invalid/inconsistent interval is provided
        IOError: If there's an error reading or writing the plan file

        Notes:
            Lines that are not intervals are written back untouched (line endings are
            normalised to CRLF like every other ras-commander writer). A missing
            interval key is inserted after the last existing interval key.
            Short output/mapping intervals enlarge the plan HDF; see
            ``set_hdf_compression``.

        Example:
        >>> RasPlan.update_plan_intervals("01", computation_interval="30SEC", output_interval="15MIN", instantaneous_interval="1HOUR", mapping_interval="15MIN")
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = Path(plan_number_or_path)
        if not plan_file_path.is_file():
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object=ras_obj)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found: {plan_file_path}")

        requested = {
            'Computation Interval': computation_interval,
            'Output Interval': output_interval,
            'Instantaneous Interval': instantaneous_interval,
            'Mapping Interval': mapping_interval,
        }
        requested = {
            key: str(value).strip().upper() for key, value in requested.items() if value is not None
        }
        if not requested:
            return

        # Value validity is always enforced; relationships only when validate=True.
        for key, value in requested.items():
            if value not in RasPlan.VALID_PLAN_INTERVALS:
                raise ValueError(
                    f"Invalid {key}: {value}. Must be one of {list(RasPlan.VALID_PLAN_INTERVALS)}"
                )

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()
        except IOError as e:
            logger.error(f"Error reading plan file {plan_file_path}: {e}")
            raise

        interval_keys = set(RasPlan.PLAN_INTERVAL_KEYS.values())

        if validate:
            effective: Dict[str, str] = {}
            start_time = None
            for _, key, raw in _iter_plan_key_lines(lines):
                if key in interval_keys:
                    effective.setdefault(key, raw.strip().upper())
                elif key == "Simulation Date" and start_time is None:
                    parts = [p.strip() for p in raw.split(",")]
                    if len(parts) >= 2:
                        start_time = parts[1]
            effective.update(requested)
            # Hand-edited values already in the file that are not valid strings are
            # ignored rather than blamed on this call.
            for key in list(effective):
                if key not in requested and effective[key] not in RasPlan.VALID_PLAN_INTERVALS:
                    del effective[key]
            problems = RasPlan.validate_plan_intervals(
                computation_interval=effective.get('Computation Interval'),
                output_interval=effective.get('Output Interval'),
                instantaneous_interval=effective.get('Instantaneous Interval'),
                mapping_interval=effective.get('Mapping Interval'),
                simulation_start_time=start_time,
            )
            if problems:
                raise ValueError("Inconsistent plan intervals: " + "; ".join(problems))

        present_keys = set()
        last_interval_index = None
        for i, key, _raw in _iter_plan_key_lines(lines):
            if key in interval_keys:
                last_interval_index = i
                if key in requested:
                    # HEC-RAS updates every occurrence when a hand-edited plan
                    # contains duplicate interval records. Keep reads first-wins
                    # and restore that single effective value on every write.
                    lines[i] = f"{key}={requested[key]}\n"
                    present_keys.add(key)

        missing_keys = set(requested) - present_keys
        if missing_keys:
            if last_interval_index is None:
                for i, key, _raw in _iter_plan_key_lines(lines):
                    if key in {"Encroach Param", "Geom File", "Flow File"}:
                        last_interval_index = i
                if last_interval_index is None:
                    # Append after a complete Description block rather than using
                    # a raw-line index that could point inside one.
                    last_interval_index = len(lines) - 1
            new_lines = [
                f"{key}={requested[key]}\n"
                for key in RasPlan.PLAN_INTERVAL_KEYS.values() if key in missing_keys
            ]
            if lines and not lines[last_interval_index].endswith("\n"):
                lines[last_interval_index] += "\n"
            lines[last_interval_index + 1:last_interval_index + 1] = new_lines

        _write_ras_text(
            plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
        )
        if hasattr(ras_obj, "get_plan_entries"):
            ras_obj.plan_df = ras_obj.get_plan_entries()

        logger.info("Updated intervals in plan file: %s", Path(plan_file_path).name)
        logger.debug("Updated intervals in plan file path: %s", plan_file_path)


    @staticmethod
    @log_call
    def read_plan_description(plan_number_or_path: Union[str, Path], ras_object: Optional['RasPrj'] = None) -> str:
        """
        Read the description from the plan file.

        Args:
            plan_number_or_path (Union[str, Path]): The plan number or path to the plan file.
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Returns:
            str: The description from the plan file.

        Raises:
            ValueError: If the plan file is not found.
            IOError: If there's an error reading from the plan file.
        """
        logger = logging.getLogger(__name__)

        # Resolve to a plan file path. Accept str/Path (file path) or a plan
        # number (str/int/float). Avoid calling Path() on a numeric plan number
        # (Path(1) raises TypeError) by routing non-file inputs to get_plan_path,
        # which normalizes plan numbers via RasUtils.normalize_ras_number.
        plan_file_path = None
        if isinstance(plan_number_or_path, (str, Path)):
            candidate = Path(plan_number_or_path)
            if candidate.is_file():
                plan_file_path = candidate
            elif isinstance(plan_number_or_path, Path) or '/' in str(plan_number_or_path) or '\\' in str(plan_number_or_path):
                # An explicit path that does not exist.
                raise ValueError(f"Plan file not found: {plan_number_or_path}")
        if plan_file_path is None:
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found for plan number: {plan_number_or_path!r}")

        try:
            text, _ = _read_plan_text(plan_file_path)
        except IOError as e:
            logger.error(f"Error reading plan file {plan_file_path}: {e}")
            raise
        lines = _split_ras_records(text, keepends=False)

        description_lines = []
        in_description = False
        description_found = False
        for line in lines:
            stripped_upper = line.strip().upper()
            if stripped_upper in ('BEGIN DESCRIPTION:', 'BEGIN DESCRIPTION'):
                in_description = True
                description_found = True
            elif stripped_upper in ('END DESCRIPTION:', 'END DESCRIPTION'):
                break
            elif in_description:
                description_lines.append(line)

        if not description_found:
            logger.debug("No description found in plan file: %s", plan_file_path.name)
            logger.debug("Plan file path without description: %s", plan_file_path)
            return ""

        description = '\n'.join(description_lines)
        logger.debug("Read description from plan file: %s", plan_file_path)
        return description


    @staticmethod
    @log_call
    def update_plan_description(
        plan_number: Union[str, Number],
        description: str,
        ras_object=None,
        *,
        keep_trailing_space: bool = False,
    ):
        """
        Update or insert plan description in the correct location within a plan file.

        The description block will be placed after initial plan parameters
        (Plan Title, Program Version, Short Identifier, Simulation Date, Geom File,
        Flow File, and flow type) but before the Computation Interval line.

        Parameters:
        -----------
        plan_number : Union[str, Number]
            Plan number to update (e.g., '01', 1, or 1.0)
        description : str
            Description text to insert. Will be automatically wrapped in
            BEGIN DESCRIPTION/END DESCRIPTION blocks.
        ras_object : RasPrj, optional
            RAS project object. If None, uses global 'ras' object.
        keep_trailing_space : bool, optional
            Keep spaces and blank lines at the end of ``description``, which
            are removed by default. For text from ``read_plan_description``.
        
        Returns:
        --------
        bool : True if successful, False otherwise
        
        Examples:
        ---------
        >>> RasPlan.update_plan_description('02', 
        ...     'Atlas 14 Uncertainty Analysis\\n' +
        ...     'AEP: 100 years\\n' +
        ...     'Duration: 24 hours\\n' +
        ...     'Confidence Level: upper')
        True
        """
        logger = get_logger(__name__)
        try:
            # Get the RAS object
            if ras_object is None:
                ras_obj = ras
            else:
                ras_obj = ras_object
            
            # Get plan path
            plan_path = RasPlan.get_plan_path(plan_number, ras_object=ras_obj)
            
            # Read the plan file
            text, encoding = _read_plan_text(plan_path)
            lines = _split_ras_records(text)
            
            # Find existing description block if it exists
            desc_start_idx = None
            desc_end_idx = None
            
            for i, line in enumerate(lines):
                if line.strip().upper().startswith('BEGIN DESCRIPTION'):
                    desc_start_idx = i
                elif line.strip().upper().startswith('END DESCRIPTION'):
                    desc_end_idx = i
                    break
            
            # Find the correct insertion point (before Computation Interval)
            insertion_idx = None
            
            # Primary method: Find Computation Interval line
            for i, line in enumerate(lines):
                if line.strip().startswith('Computation Interval='):
                    insertion_idx = i
                    break
            
            # Fallback method 1: Look for common parameter lines that come after description
            if insertion_idx is None:
                fallback_markers = [
                    'K Sum by GR=',
                    'Std Step Tol=',
                    'Critical Tol=',
                    'Num of Std Step Trials=',
                    'Max Error Tol=',
                    'Flow Tol Ratio=',
                    'Split Flow NTrial=',
                    'Split Flow Tol=',
                    'Split Flow Ratio=',
                    'Log Output Level=',
                    'Friction Slope Method=',
                    'Unsteady Friction Slope Method='
                ]
                
                for i, line in enumerate(lines):
                    for marker in fallback_markers:
                        if line.strip().startswith(marker):
                            insertion_idx = i
                            break
                    if insertion_idx is not None:
                        break
            
            # Fallback method 2: Insert after initial parameters and flow type
            if insertion_idx is None:
                # Find the last of the initial parameters
                initial_params = [
                    'Plan Title=',
                    'Program Version=',
                    'Short Identifier=',
                    'Simulation Date=',
                    'Geom File=',
                    'Flow File='
                ]
                
                last_param_idx = 0
                for i, line in enumerate(lines):
                    for param in initial_params:
                        if line.strip().startswith(param):
                            last_param_idx = max(last_param_idx, i)
                
                # Check for flow type lines after Flow File
                flow_types = ['Subcritical Flow', 'Mixed Flow', 'Supercritical Flow']
                for i in range(last_param_idx + 1, min(last_param_idx + 5, len(lines))):
                    if i < len(lines) and lines[i].strip() in flow_types:
                        last_param_idx = i
                
                insertion_idx = last_param_idx + 1
            
            # Prepare the new description block
            # Ensure description doesn't have trailing newline for proper formatting
            description_clean = (
                description if keep_trailing_space else description.rstrip()
            )

            description_block = [
                'BEGIN DESCRIPTION:\n',
                description_clean + '\n',
                'END DESCRIPTION:\n'
            ]
            
            # Build the new file content
            if desc_start_idx is not None and desc_end_idx is not None:
                # Replace existing description block
                # Keep it in its current location if it's already in the right place
                # Otherwise move it to the correct location
                if desc_start_idx < insertion_idx:
                    # Description is already before insertion point, replace in place
                    new_lines = lines[:desc_start_idx] + description_block + lines[desc_end_idx + 1:]
                else:
                    # Description is after insertion point, need to move it
                    # Remove old description
                    lines_without_desc = lines[:desc_start_idx] + lines[desc_end_idx + 1:]
                    # Insert at correct location
                    new_lines = lines_without_desc[:insertion_idx] + description_block + lines_without_desc[insertion_idx:]
            else:
                # No existing description, insert new one
                new_lines = lines[:insertion_idx] + description_block + lines[insertion_idx:]
            
            # Write the modified content back to the file. Text that its code page
            # does not have needs UTF-8, or it would turn into question marks.
            content = "".join(new_lines)
            try:
                content.encode(encoding)
            except UnicodeEncodeError:
                encoding = "utf-8"
            _write_ras_text(plan_path, content, encoding=encoding)
            
            # Validate the result (optional debug check)
            if __debug__:  # Only in debug mode
                with open(plan_path, 'r', encoding='utf-8', errors='replace') as f:
                    content = f.read()
                
                # Check that description comes before Computation Interval
                if 'Begin DESCRIPTION' in content and 'Computation Interval=' in content:
                    desc_pos = content.find('Begin DESCRIPTION')
                    comp_pos = content.find('Computation Interval=')
                    if desc_pos > comp_pos:
                        logger.warning(
                            "Description block may be in wrong position in plan %s",
                            plan_number,
                        )
            
            return True
            
        except FileNotFoundError:
            logger.error("Plan file not found for plan %s", plan_number)
            return False
        except IOError as e:
            logger.error("IO error updating plan %s: %s", plan_number, e)
            return False
        except Exception as e:
            logger.error("Unexpected error updating plan %s: %s", plan_number, e)
            logger.debug("Unexpected error updating plan description", exc_info=True)
            return False

    @staticmethod
    @log_call
    def read_geom_description(geom_number_or_path: Union[str, Number, Path], ras_object=None) -> str:
        """
        Read the description from a geometry file (.g##).

        Args:
            geom_number_or_path (Union[str, Number, Path]): The geometry number (e.g., '01')
                or path to the geometry file.
            ras_object (RasPrj, optional): RAS project object. If None, uses global 'ras' object.

        Returns:
            str: The description text, or empty string if not found.

        Raises:
            ValueError: If the geometry file is not found.
        """
        geom_file_path = Path(geom_number_or_path)
        if not geom_file_path.is_file():
            geom_file_path = RasPlan.get_geom_path(geom_number_or_path, ras_object)
            if geom_file_path is None or not Path(geom_file_path).exists():
                raise ValueError(f"Geometry file not found: {geom_number_or_path}")

        return RasUtils._read_description_block(geom_file_path)

    @staticmethod
    @log_call
    def update_geom_description(geom_number_or_path: Union[str, Number, Path], description: str, ras_object=None) -> bool:
        """
        Update or insert the description in a geometry file (.g##).

        Args:
            geom_number_or_path (Union[str, Number, Path]): The geometry number (e.g., '01')
                or path to the geometry file.
            description (str): Description text to write.
            ras_object (RasPrj, optional): RAS project object. If None, uses global 'ras' object.

        Returns:
            bool: True if successful, False otherwise.

        Raises:
            ValueError: If the geometry file is not found.
        """
        geom_file_path = Path(geom_number_or_path)
        if not geom_file_path.is_file():
            geom_file_path = RasPlan.get_geom_path(geom_number_or_path, ras_object)
            if geom_file_path is None or not Path(geom_file_path).exists():
                raise ValueError(f"Geometry file not found: {geom_number_or_path}")

        return RasUtils._write_description_block(geom_file_path, description, 'Geom Title')

    @staticmethod
    @log_call
    def read_flow_description(flow_number_or_path: Union[str, Number, Path], ras_object=None) -> str:
        """
        Read the description from a steady flow file (.f##).

        Args:
            flow_number_or_path (Union[str, Number, Path]): The flow number (e.g., '01')
                or path to the flow file.
            ras_object (RasPrj, optional): RAS project object. If None, uses global 'ras' object.

        Returns:
            str: The description text, or empty string if not found.

        Raises:
            ValueError: If the flow file is not found.
        """
        flow_file_path = Path(flow_number_or_path)
        if not flow_file_path.is_file():
            flow_file_path = RasPlan.get_flow_path(flow_number_or_path, ras_object)
            if flow_file_path is None or not Path(flow_file_path).exists():
                raise ValueError(f"Flow file not found: {flow_number_or_path}")

        return RasUtils._read_description_block(flow_file_path)

    @staticmethod
    @log_call
    def update_flow_description(flow_number_or_path: Union[str, Number, Path], description: str, ras_object=None) -> bool:
        """
        Update or insert the description in a steady flow file (.f##).

        Args:
            flow_number_or_path (Union[str, Number, Path]): The flow number (e.g., '01')
                or path to the flow file.
            description (str): Description text to write.
            ras_object (RasPrj, optional): RAS project object. If None, uses global 'ras' object.

        Returns:
            bool: True if successful, False otherwise.

        Raises:
            ValueError: If the flow file is not found.
        """
        flow_file_path = Path(flow_number_or_path)
        if not flow_file_path.is_file():
            flow_file_path = RasPlan.get_flow_path(flow_number_or_path, ras_object)
            if flow_file_path is None or not Path(flow_file_path).exists():
                raise ValueError(f"Flow file not found: {flow_number_or_path}")

        return RasUtils._write_description_block(flow_file_path, description, 'Flow Title')



    




    @staticmethod
    @log_call
    def update_simulation_date(plan_number_or_path: Union[str, Number, Path], start_date: datetime, end_date: datetime, ras_object: Optional['RasPrj'] = None) -> None:
        """
        Update the simulation date for a given plan.

        Args:
            plan_number_or_path (Union[str, Number, Path]): The plan number (str, int, or float)
                or path to the plan file.
            start_date (datetime): The start date and time for the simulation.
            end_date (datetime): The end date and time for the simulation.
            ras_object (Optional['RasPrj']): The RAS project object. Defaults to None.

        Raises:
            ValueError: If the plan file is not found or if there's an error updating the file.
        """

        # Get the plan file path
        # Resolve to a plan file path. Accept str/Path (file path) or a plan
        # number (str/int/float). Avoid calling Path() on a numeric plan number
        # (Path(1) raises TypeError) by routing non-file inputs to get_plan_path,
        # which normalizes plan numbers via RasUtils.normalize_ras_number.
        plan_file_path = None
        if isinstance(plan_number_or_path, (str, Path)):
            candidate = Path(plan_number_or_path)
            if candidate.is_file():
                plan_file_path = candidate
            elif isinstance(plan_number_or_path, Path) or '/' in str(plan_number_or_path) or '\\' in str(plan_number_or_path):
                # An explicit path that does not exist.
                raise ValueError(f"Plan file not found: {plan_number_or_path}")
        if plan_file_path is None:
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found for plan number: {plan_number_or_path!r}")

        try:
            # Keep unrelated native bytes intact; only newline serialization
            # changes when the validated record is written with CRLF.
            original = Path(plan_file_path).read_bytes()
            lines = original.splitlines(keepends=True)

            # Update the Simulation Date line
            updated = False
            for i, line in enumerate(lines):
                if line.startswith(b"Simulation Date="):
                    if line.endswith(b"\r\n"):
                        line_ending = b"\r\n"
                    elif line.endswith(b"\n"):
                        line_ending = b"\n"
                    elif line.endswith(b"\r"):
                        line_ending = b"\r"
                    else:
                        line_ending = b""
                    body = line[: len(line) - len(line_ending)] if line_ending else line
                    fields = body.removeprefix(b"Simulation Date=").split(b",")
                    if len(fields) != 4:
                        raise ValueError(
                            "Malformed 'Simulation Date=' line in plan file: "
                            f"{plan_file_path}. "
                            "Expected four comma-separated fields."
                        )

                    start_time_token = fields[1]
                    end_time_token = fields[3]
                    time_formats = []
                    for label, token in (
                        ("start", start_time_token),
                        ("end", end_time_token),
                    ):
                        if re.fullmatch(br"[0-9]{4}", token):
                            time_formats.append("%H%M")
                        elif re.fullmatch(br"[0-9]{2}:[0-9]{2}", token):
                            time_formats.append("%H:%M")
                        else:
                            raise ValueError(
                                f"Malformed {label} time {token.decode('ascii', errors='replace')!r} in "
                                "'Simulation Date=' line in plan file: "
                                f"{plan_file_path}. Expected HHMM or HH:MM."
                            )

                    formatted_date = (
                        f"{start_date.strftime('%d%b%Y').upper()},"
                        f"{start_date.strftime(time_formats[0])},"
                        f"{end_date.strftime('%d%b%Y').upper()},"
                        f"{end_date.strftime(time_formats[1])}"
                    )
                    lines[i] = (
                        f"Simulation Date={formatted_date}".encode("ascii")
                        + line_ending
                    )
                    updated = True
                    break

            # If Simulation Date line not found, raise instead of silently appending
            if not updated:
                raise ValueError(
                    f"'Simulation Date=' line not found in plan file: {plan_file_path}. "
                    "Cannot update simulation date."
                )

            # Write only after the complete target record has been validated.
            _write_ras_text(
                plan_file_path, b"".join(lines).decode("latin-1"), encoding="latin-1"
            )

            logger.info("Updated simulation date in plan file: %s", plan_file_path.name)
            logger.debug("Updated simulation date in plan file path: %s", plan_file_path)

        except OSError as e:
            logger.error(f"Error updating simulation date in plan file {plan_file_path}: {e}")
            raise

        # Refresh RasPrj dataframes
        if ras_object:
            ras_object.plan_df = ras_object.get_plan_entries()
            ras_object.unsteady_df = ras_object.get_unsteady_entries()

    @staticmethod
    @log_call
    def get_sediment_output_variables(plan_number_or_path: Union[str, Number, Path],
                                      ras_object: Optional['RasPrj'] = None) -> dict:
        """
        Read the sediment output configuration from a plan file.

        HEC-RAS only writes optional per-cell 2D sediment results (e.g. active-layer
        gradation ``Cell Active Layer Percentile Diameters - D50``) when the plan
        requests them via ``Sediment Output Variables=`` lines. This returns the
        current requests so they can be inspected or extended.

        Args:
            plan_number_or_path (Union[str, Number, Path]): The plan number (str, int,
                or float) or path to the plan file.
            ras_object (Optional['RasPrj']): The RAS project object. Defaults to None.

        Returns:
            dict: ``{"output_level": Optional[int], "variables": List[str]}``.

        Raises:
            ValueError: If the plan file is not found.
        """
        # Resolve to a plan file path. Accept str/Path (file path) or a plan
        # number (str/int/float). Avoid calling Path() on a numeric plan number
        # (Path(1) raises TypeError) by routing non-file inputs to get_plan_path,
        # which normalizes plan numbers via RasUtils.normalize_ras_number.
        plan_file_path = None
        if isinstance(plan_number_or_path, (str, Path)):
            candidate = Path(plan_number_or_path)
            if candidate.is_file():
                plan_file_path = candidate
            elif isinstance(plan_number_or_path, Path) or '/' in str(plan_number_or_path) or '\\' in str(plan_number_or_path):
                # An explicit path that does not exist.
                raise ValueError(f"Plan file not found: {plan_number_or_path}")
        if plan_file_path is None:
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found for plan number: {plan_number_or_path!r}")

        output_level = None
        variables = []
        with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
            for line in file:
                if line.startswith("Sediment Output Level="):
                    try:
                        output_level = int(line.split('=', 1)[1].strip())
                    except ValueError:
                        output_level = None
                elif line.startswith("Sediment Output Variables="):
                    variables.append(line.split('=', 1)[1].strip())
        return {"output_level": output_level, "variables": variables}

    @staticmethod
    @log_call
    def set_sediment_output_variables(plan_number_or_path: Union[str, Number, Path],
                                      variables: List[str],
                                      output_level: Optional[int] = None,
                                      append: bool = True,
                                      ras_object: Optional['RasPrj'] = None) -> None:
        """
        Request per-cell sediment output variables in a plan file.

        HEC-RAS only writes optional 2D sediment results when the plan asks for
        them. For example, to make HEC-RAS write the active-layer gradation
        datasets (read by ``HdfResultsSediment.get_active_layer_grain_class``),
        request the ``d50``/``d10``/``d90`` tokens::

            RasPlan.set_sediment_output_variables(
                plan, ["2D Cell d50 Active", "2D Cell d10 Active", "2D Cell d90 Active"],
                output_level=6, ras_object=ras)

        Existing ``Sediment Output Variables=`` lines are normalized to sit
        directly beneath the ``Sediment Output Level=`` line.

        Args:
            plan_number_or_path (Union[str, Number, Path]): The plan number (str, int,
                or float) or path to the plan file.
            variables (List[str]): Sediment output variable tokens to request (verbatim
                HEC-RAS strings, e.g. ``"2D Cell d50 Active"``).
            output_level (Optional[int]): If provided, set ``Sediment Output Level=`` to
                this value (gradation outputs typically require level 6).
            append (bool): If True (default), keep existing requested variables and add
                the new ones (order-preserving dedupe). If False, replace them.
            ras_object (Optional['RasPrj']): The RAS project object. Defaults to None.

        Raises:
            ValueError: If the plan file is not found, ``variables`` is empty, or the
                plan has no ``Sediment Output Level=`` line (not a sediment plan).
        """
        if not variables:
            raise ValueError("variables must be a non-empty list of output tokens.")

        # Resolve to a plan file path. Accept str/Path (file path) or a plan
        # number (str/int/float). Avoid calling Path() on a numeric plan number
        # (Path(1) raises TypeError) by routing non-file inputs to get_plan_path,
        # which normalizes plan numbers via RasUtils.normalize_ras_number.
        plan_file_path = None
        if isinstance(plan_number_or_path, (str, Path)):
            candidate = Path(plan_number_or_path)
            if candidate.is_file():
                plan_file_path = candidate
            elif isinstance(plan_number_or_path, Path) or '/' in str(plan_number_or_path) or '\\' in str(plan_number_or_path):
                # An explicit path that does not exist.
                raise ValueError(f"Plan file not found: {plan_number_or_path}")
        if plan_file_path is None:
            plan_file_path = RasPlan.get_plan_path(plan_number_or_path, ras_object)
            if plan_file_path is None or not Path(plan_file_path).exists():
                raise ValueError(f"Plan file not found for plan number: {plan_number_or_path!r}")

        with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
            lines = file.readlines()

        level_idx = next((i for i, l in enumerate(lines)
                          if l.startswith("Sediment Output Level=")), None)
        if level_idx is None:
            raise ValueError(
                f"'Sediment Output Level=' line not found in {plan_file_path}; "
                "the plan does not appear to be a sediment plan.")

        existing = [l.split('=', 1)[1].strip() for l in lines
                    if l.startswith("Sediment Output Variables=")]
        merged = (existing + list(variables)) if append else list(variables)
        # order-preserving dedupe
        seen = set()
        final_vars = [v for v in merged if not (v in seen or seen.add(v))]

        # drop all existing variable lines, then update the level line
        new_lines = [l for l in lines if not l.startswith("Sediment Output Variables=")]
        level_idx = next(i for i, l in enumerate(new_lines)
                         if l.startswith("Sediment Output Level="))
        if output_level is not None:
            new_lines[level_idx] = f"Sediment Output Level= {output_level}\n"
        insert = [f"Sediment Output Variables={v}\n" for v in final_vars]
        new_lines[level_idx + 1:level_idx + 1] = insert

        _write_ras_text(
            plan_file_path, "".join(new_lines), encoding="utf-8", errors="replace"
        )
        logger.info(f"Set {len(final_vars)} sediment output variable(s) in {plan_file_path}")

        if ras_object:
            ras_object.plan_df = ras_object.get_plan_entries()

    @staticmethod
    @log_call
    def get_shortid(plan_number_or_path: Union[str, Number, Path], ras_object=None) -> str:
        """
        Get the Short Identifier from a HEC-RAS plan file.

        Args:
            plan_number_or_path (Union[str, Path]): The plan number or path to the plan file.
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Returns:
            str: The Short Identifier from the plan file.

        Raises:
            ValueError: If the plan file is not found.
            IOError: If there's an error reading from the plan file.

        Example:
            >>> shortid = RasPlan.get_shortid('01')
            >>> print(f"Plan's Short Identifier: {shortid}")
        """
        logger = get_logger(__name__)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Get the Short Identifier using get_plan_value
        shortid = RasPlan.get_plan_value(plan_number_or_path, "Short Identifier", ras_obj)
        
        if shortid is None:
            logger.warning(f"Short Identifier not found in plan: {plan_number_or_path}")
            return ""
        
        logger.debug("Retrieved Short Identifier: %s", shortid)
        return shortid

    @staticmethod
    @log_call
    def set_shortid(plan_number_or_path: Union[str, Number, Path], new_shortid: str, ras_object=None) -> None:
        """
        Set the Short Identifier in a HEC-RAS plan file.

        Args:
            plan_number_or_path (Union[str, Path]): The plan number or path to the plan file.
            new_shortid (str): The new Short Identifier to set (max 24 characters).
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Raises:
            ValueError: If the plan file is not found or if new_shortid is too long.
            IOError: If there's an error updating the plan file.

        Example:
            >>> RasPlan.set_shortid('01', 'NewShortIdentifier')
        """
        logger = get_logger(__name__)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Ensure new_shortid is not too long (HEC-RAS limits short identifiers to 24 characters)
        if len(new_shortid) > 24:
            logger.warning(
                "Short Identifier exceeds 24 characters (received %d); truncating",
                len(new_shortid),
            )
            logger.debug("Original Short Identifier before truncation: %s", new_shortid)
            new_shortid = new_shortid[:24]

        # Get the plan file path
        plan_file_path = Path(plan_number_or_path)
        if not plan_file_path.is_file():
            plan_file_path = RasUtils.get_plan_path(plan_number_or_path, ras_obj)
            if not plan_file_path.exists():
                logger.error(f"Plan file not found: {plan_file_path}")
                raise ValueError(f"Plan file not found: {plan_file_path}")

        try:
            # Read the file
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()

            # Update the Short Identifier line
            updated = False
            for i, line in enumerate(lines):
                if line.startswith("Short Identifier="):
                    lines[i] = f"Short Identifier={new_shortid}\n"
                    updated = True
                    break

            # If Short Identifier line not found, add it after Plan Title
            if not updated:
                for i, line in enumerate(lines):
                    if line.startswith("Plan Title="):
                        lines.insert(i+1, f"Short Identifier={new_shortid}\n")
                        updated = True
                        break
                
                # If Plan Title not found either, add at the beginning
                if not updated:
                    lines.insert(0, f"Short Identifier={new_shortid}\n")

            # Write the updated content back to the file
            _write_ras_text(
                plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
            )

            logger.info("Updated Short Identifier in plan file to: %s", new_shortid)
            logger.debug("Updated Short Identifier in plan file path: %s", plan_file_path)

        except IOError as e:
            logger.error(f"Error updating Short Identifier in plan file {plan_file_path}: {e}")
            raise ValueError(f"Error updating Short Identifier: {e}")

        # Refresh RasPrj dataframes if ras_object provided
        if ras_object:
            ras_object.plan_df = ras_object.get_plan_entries()

    @staticmethod
    @log_call
    def get_plan_title(plan_number_or_path: Union[str, Number, Path], ras_object=None) -> str:
        """
        Get the Plan Title from a HEC-RAS plan file.

        Args:
            plan_number_or_path (Union[str, Path]): The plan number or path to the plan file.
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Returns:
            str: The Plan Title from the plan file.

        Raises:
            ValueError: If the plan file is not found.
            IOError: If there's an error reading from the plan file.

        Example:
            >>> title = RasPlan.get_plan_title('01')
            >>> print(f"Plan Title: {title}")
        """
        logger = get_logger(__name__)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Get the Plan Title using get_plan_value
        title = RasPlan.get_plan_value(plan_number_or_path, "Plan Title", ras_obj)
        
        if title is None:
            logger.warning(f"Plan Title not found in plan: {plan_number_or_path}")
            return ""
        
        logger.debug("Retrieved Plan Title: %s", title)
        return title

    @staticmethod
    @log_call
    def set_plan_title(plan_number_or_path: Union[str, Number, Path], new_title: str, ras_object=None) -> None:
        """
        Set the Plan Title in a HEC-RAS plan file.

        Args:
            plan_number_or_path (Union[str, Path]): The plan number or path to the plan file.
            new_title (str): The new Plan Title to set.
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Raises:
            ValueError: If the plan file is not found.
            IOError: If there's an error updating the plan file.

        Example:
            >>> RasPlan.set_plan_title('01', 'Updated Plan Scenario')
        """
        logger = get_logger(__name__)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Get the plan file path
        plan_file_path = Path(plan_number_or_path)
        if not plan_file_path.is_file():
            plan_file_path = RasUtils.get_plan_path(plan_number_or_path, ras_obj)
            if not plan_file_path.exists():
                logger.error(f"Plan file not found: {plan_file_path}")
                raise ValueError(f"Plan file not found: {plan_file_path}")

        try:
            # Read the file
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()

            # Update the Plan Title line
            updated = False
            for i, line in enumerate(lines):
                if line.startswith("Plan Title="):
                    lines[i] = f"Plan Title={new_title}\n"
                    updated = True
                    break

            # If Plan Title line not found, add it at the beginning
            if not updated:
                lines.insert(0, f"Plan Title={new_title}\n")

            # Write the updated content back to the file
            _write_ras_text(
                plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
            )

            logger.debug("Updated Plan Title in plan file to: %s", new_title)
            logger.debug("Updated Plan Title in plan file path: %s", plan_file_path)

        except IOError as e:
            logger.error(f"Error updating Plan Title in plan file {plan_file_path}: {e}")
            raise ValueError(f"Error updating Plan Title: {e}")

        # Refresh RasPrj dataframes if ras_object provided
        if ras_object:
            ras_object.plan_df = ras_object.get_plan_entries()

    @staticmethod
    def _split_plan_key_value(line: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Split a HEC-RAS text-file key/value line without losing empty values.
        """
        if "=" not in line:
            return None, None
        key, value = line.rstrip("\r\n").split("=", 1)
        return key.strip(), value.strip()

    @staticmethod
    def _parse_plan_program_version(lines: List[str]) -> Optional[str]:
        """
        Return the Program Version value from plan-file lines when present.
        """
        for line in lines:
            key, value = RasPlan._split_plan_key_value(line)
            if key == "Program Version":
                return value
        return None

    @staticmethod
    def _version_to_float(version: Optional[str]) -> Optional[float]:
        """
        Convert a HEC-RAS version string to a major.minor float for capability gates.
        """
        if not version:
            return None
        match = re.search(r"(\d+)(?:\.(\d+))?", str(version))
        if not match:
            return None
        major = match.group(1)
        minor = match.group(2) or "0"
        return float(f"{major}.{minor}")

    @staticmethod
    def _normalize_2d_equation_set(equation_set: Any) -> int:
        """
        Normalize a 2D equation-set value to the plan-file integer code.
        """
        if pd.api.types.is_bool(equation_set):
            raise ValueError("equation_set must be DWE, SWE-ELM, SWE-EM, 0, 1, or 2")
        if isinstance(equation_set, Number):
            try:
                code = int(equation_set)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("equation_set must be DWE, SWE-ELM, SWE-EM, 0, 1, or 2") from exc
            if equation_set == code and code in RasPlan.TWO_D_EQUATION_CODE_TO_NAME:
                return code
        normalized = str(equation_set).strip().upper().replace("_", "-")
        normalized = re.sub(r"\s+", " ", normalized)
        if normalized in RasPlan.TWO_D_EQUATION_SET_ALIASES:
            return RasPlan.TWO_D_EQUATION_SET_ALIASES[normalized]
        valid = ", ".join(sorted({"DWE", "SWE-ELM", "SWE-EM", "Diffusion Wave", "Shallow Water"}))
        raise ValueError(f"Unknown 2D equation set '{equation_set}'. Valid values include: {valid}")

    @staticmethod
    def _parse_bool_like(value: Any) -> Optional[bool]:
        """
        Parse HEC-RAS boolean encodings such as -1/0 and True/False.
        """
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, Number):
            if pd.isna(value):
                return None
            return int(value) != 0
        normalized = str(value).strip().upper()
        if normalized == "":
            return None
        if normalized in {"TRUE", "T", "YES", "Y", "-1", "1"}:
            return True
        if normalized in {"FALSE", "F", "NO", "N", "0"}:
            return False
        raise ValueError(f"Cannot parse boolean value: {value}")

    @staticmethod
    def _parse_2d_bool_option(api_key: str, value: Any) -> Optional[bool]:
        """Accept boolean aliases and the native -1/0/1 numeric encodings."""
        if isinstance(value, Number):
            try:
                numeric_value = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{api_key} must be boolean or -1, 0, or 1") from exc
            if not isfinite(numeric_value) or numeric_value not in {-1, 0, 1}:
                raise ValueError(f"{api_key} must be boolean or -1, 0, or 1")
        return RasPlan._parse_bool_like(value)

    @staticmethod
    def _coerce_2d_option_value(api_key: str, raw_value: Any) -> Any:
        """
        Convert raw plan/HDF option values to Python types.
        """
        meta = (
            RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.get(api_key)
            or RasPlan.TWO_D_PLAN_OPTION_KEYS.get(api_key)
            or RasPlan.TWO_D_FLOW_AREA_READ_ONLY_OPTION_KEYS.get(api_key)
        )
        if not meta:
            raise ValueError(f"Unknown 2D flow option '{api_key}'")

        if raw_value is None:
            return None
        if isinstance(raw_value, float) and pd.isna(raw_value):
            return None
        if isinstance(raw_value, str) and raw_value.strip() == "":
            return None

        value_type = meta["type"]
        if value_type == "equation":
            code = RasPlan._normalize_2d_equation_set(raw_value)
            return RasPlan.TWO_D_EQUATION_CODE_TO_NAME[code]
        if value_type == "bool":
            return RasPlan._parse_2d_bool_option(api_key, raw_value)
        if value_type == "int":
            numeric_value = float(str(raw_value).strip())
            if not isfinite(numeric_value) or not numeric_value.is_integer():
                raise ValueError(f"{api_key} must be a finite integer")
            return int(numeric_value)
        if value_type == "float":
            numeric_value = float(str(raw_value).strip())
            if not isfinite(numeric_value):
                raise ValueError(f"{api_key} must be finite")
            return numeric_value
        if value_type == "interval":
            interval = str(raw_value).strip().upper()
            if interval and interval not in RasPlan.VALID_PLAN_INTERVALS:
                raise ValueError(
                    f"Invalid computation_interval: {raw_value}. "
                    f"Must be one of {RasPlan.VALID_PLAN_INTERVALS}"
                )
            return interval
        return str(raw_value).strip()

    @staticmethod
    def _format_2d_option_value(api_key: str, value: Any) -> str:
        """
        Convert Python option values to HEC-RAS plan-file strings.
        """
        meta = (
            RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.get(api_key)
            or RasPlan.TWO_D_PLAN_OPTION_KEYS.get(api_key)
        )
        if not meta:
            raise ValueError(f"Unknown 2D flow option '{api_key}'")

        if value is None:
            return ""

        value_type = meta["type"]
        if value_type == "equation":
            return str(RasPlan._normalize_2d_equation_set(value))
        if value_type == "bool":
            return "-1" if RasPlan._parse_2d_bool_option(api_key, value) else "0"
        if value_type == "int":
            if pd.api.types.is_bool(value):
                raise ValueError(f"{api_key} must be a finite integer, not boolean")
            try:
                int_value = int(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{api_key} must be a finite integer") from exc
            if not isinstance(value, (str, bytes)) and value != int_value:
                raise ValueError(f"{api_key} must be a finite integer")
            if int_value < 0:
                raise ValueError(f"{api_key} must be >= 0")
            return str(int_value)
        if value_type == "float":
            float_value = float(value)
            if not isfinite(float_value):
                raise ValueError(f"{api_key} must be finite")
            if api_key in {
                "initial_conditions_time_hours",
                "time_step_max_courant",
                "time_step_min_courant",
            } and float_value < 0:
                raise ValueError(f"{api_key} must be >= 0")
            if api_key == "ramp_up_fraction" and not 0 <= float_value <= 1:
                raise ValueError("ramp_up_fraction must be between 0 and 1")
            return f"{float_value:g}"
        if value_type == "interval":
            return RasPlan._coerce_2d_option_value(api_key, value)
        return str(value)

    @staticmethod
    def _format_2d_plan_line(plan_key: str, value: str) -> str:
        """
        Format one HEC-RAS plan-file option line.
        """
        if value == "":
            return f"{plan_key}=\n"
        if plan_key.startswith("Computation Time Step Use"):
            return f"{plan_key}=        {value}\n"
        if plan_key in {
            "Computation Interval",
            "UNET D2 RampUpFraction",
            "UNET D2 BCVolumeCheck",
        }:
            return f"{plan_key}={value}\n"
        return f"{plan_key}= {value} \n"

    @staticmethod
    def _collect_2d_sections(lines: List[str]) -> List[Dict[str, Any]]:
        """
        Identify default and named 2D option sections in plan-file lines.

        The default section holds the ``UNET D2`` records before the first
        ``UNET D2 Name=`` line. A named section is the name line and the
        records after it; it ends at the next ``UNET D2 Name=`` line, at the
        end of the file, or at the first ``UNET D1D2``/``PS`` record.
        ``UNET D2`` records after a named section has ended belong to no
        section.

        Each section maps every table key to the list of line indices that
        hold it, so duplicated keys keep all their copies, and lists the line
        indices of ``UNET D2`` keys outside the option table in
        ``"unmodeled"``. ``start`` and ``end`` bound the section (end
        exclusive).
        """
        default_section = {
            "name": None,
            "name_index": None,
            "start": 0,
            "end": None,
            "indices": {},
            "last_index": None,
            "unmodeled": [],
        }
        sections = [default_section]
        current = default_section
        area_plan_keys = {
            meta["plan_key"]
            for meta in RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.values()
        }

        for index, line in enumerate(lines):
            key, value = RasPlan._split_plan_key_value(line)
            if key == "UNET D2 Name":
                if current is not None:
                    current["end"] = index
                if default_section["end"] is None:
                    default_section["end"] = index
                current = {
                    "name": value.strip(),
                    "name_index": index,
                    "start": index,
                    "end": None,
                    "indices": {"UNET D2 Name": [index]},
                    "last_index": index,
                    "unmodeled": [],
                }
                sections.append(current)
                continue
            if current is None or key is None:
                continue
            if current is not default_section and key.startswith(
                RasPlan._TWO_D_SECTION_FOLLOWER_PREFIXES
            ):
                current["end"] = index
                current = None
                continue
            if key in area_plan_keys:
                current["indices"].setdefault(key, []).append(index)
                current["last_index"] = index
            elif key.startswith("UNET D2 "):
                current["unmodeled"].append(index)

        for section in sections:
            if section["end"] is None:
                section["end"] = len(lines)
        return sections

    @staticmethod
    def _collect_plan_option_indices(lines: List[str]) -> Dict[str, int]:
        """
        Locate plan-level 2D computation option lines.
        """
        plan_keys = {
            meta["plan_key"]
            for meta in RasPlan.TWO_D_PLAN_OPTION_KEYS.values()
        }
        indices = {}
        for index, line in enumerate(lines):
            key, _ = RasPlan._split_plan_key_value(line)
            if key in plan_keys and key not in indices:
                indices[key] = index
        return indices

    @staticmethod
    def _find_plan_option_insert_index(lines: List[str], plan_key: str) -> int:
        """
        Find a stable insertion point for plan-level 2D options.
        """
        ordered_keys = [
            meta["plan_key"]
            for meta in RasPlan.TWO_D_PLAN_OPTION_KEYS.values()
        ]
        target_index = ordered_keys.index(plan_key)
        for previous_key in reversed(ordered_keys[:target_index]):
            for index, line in enumerate(lines):
                key, _ = RasPlan._split_plan_key_value(line)
                if key == previous_key:
                    return index + 1

        insert_index = len(lines)
        for index, line in enumerate(lines):
            key, _ = RasPlan._split_plan_key_value(line)
            if key in {"Output Interval", "Instantaneous Interval", "Mapping Interval"}:
                insert_index = index + 1
            elif key == "Run HTab":
                return index
        return insert_index

    @staticmethod
    def _find_area_option_insert_index(section: Dict[str, Any], plan_key: str) -> int:
        """
        Find a stable insertion point within a 2D flow-area option section.
        """
        ordered_keys = RasPlan.TWO_D_FLOW_AREA_OPTION_ORDER
        target_index = ordered_keys.index(plan_key)
        for previous_key in reversed(ordered_keys[:target_index]):
            if previous_key in section["indices"]:
                return max(section["indices"][previous_key]) + 1
        if section.get("name_index") is not None:
            return section["name_index"] + 1
        if section.get("last_index") is not None:
            return section["last_index"] + 1
        return 0

    @staticmethod
    def _shift_2d_section_indices(
        sections: List[Dict[str, Any]],
        plan_indices: Dict[str, int],
        insert_index: int
    ) -> None:
        """
        Adjust cached line indices after inserting one line.
        """
        def shifted(index):
            return index + 1 if index is not None and index >= insert_index else index

        for section in sections:
            for field in ("name_index", "last_index"):
                section[field] = shifted(section.get(field))
            if section.get("name_index") is not None:
                section["start"] = section["name_index"]
            # An insertion at the end of a section extends it.
            section["end"] = shifted(section.get("end"))
            for key, indices in section["indices"].items():
                section["indices"][key] = [shifted(index) for index in indices]
            section["unmodeled"] = [shifted(index) for index in section.get("unmodeled", [])]
        for key, index in list(plan_indices.items()):
            if index >= insert_index:
                plan_indices[key] = index + 1

    @staticmethod
    def _validate_2d_option_compatibility(
        updates: Dict[str, Any],
        program_version: Optional[str]
    ) -> None:
        """
        Validate option availability against the plan Program Version.
        """
        version_value = RasPlan._version_to_float(program_version)
        for api_key in updates:
            meta = (
                RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.get(api_key)
                or RasPlan.TWO_D_PLAN_OPTION_KEYS.get(api_key)
            )
            if not meta:
                raise ValueError(f"Unknown 2D flow option '{api_key}'")
            min_version = meta.get("min_version")
            if version_value is not None and min_version is not None and version_value < min_version:
                raise ValueError(
                    f"Option '{api_key}' requires HEC-RAS {min_version:g}+; "
                    f"plan Program Version is {program_version}"
                )

    @staticmethod
    def _normalize_2d_option_updates(
        options: Optional[Dict[str, Any]] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Merge explicit keyword options with an option dictionary and validate keys.
        """
        valid_keys = set(RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS) | set(RasPlan.TWO_D_PLAN_OPTION_KEYS)
        updates = {}
        if options:
            unknown = sorted(set(options) - valid_keys)
            if unknown:
                valid = ", ".join(sorted(valid_keys))
                raise ValueError(f"Unknown 2D flow option(s): {unknown}. Valid options: {valid}")
            updates.update(options)

        for key, value in kwargs.items():
            if value is not None:
                updates[key] = value

        unknown = sorted(set(updates) - valid_keys)
        if unknown:
            valid = ", ".join(sorted(valid_keys))
            raise ValueError(f"Unknown 2D flow option(s): {unknown}. Valid options: {valid}")
        return updates

    @staticmethod
    def _resolve_2d_target_sections(
        sections: List[Dict[str, Any]],
        mesh_name: Optional[str],
        include_default: bool
    ) -> List[Dict[str, Any]]:
        """
        Select named/default 2D sections to update.
        """
        default_sections = [section for section in sections if section["name"] is None]
        named_sections = [section for section in sections if section["name"] is not None]

        if mesh_name is None:
            targets = list(named_sections)
            if include_default:
                targets = default_sections + targets
            if not targets and default_sections:
                targets = default_sections
            return targets

        normalized = mesh_name.strip().lower()
        targets = [
            section for section in named_sections
            if section["name"].strip().lower() == normalized
        ]
        if include_default:
            targets = default_sections + targets
        if not targets:
            available = ", ".join(section["name"].strip() for section in named_sections) or "none"
            raise ValueError(f"2D flow area '{mesh_name}' not found. Available areas: {available}")
        return targets

    @staticmethod
    @log_call
    def list_2d_flow_option_names() -> Dict[str, str]:
        """
        List public 2D flow option names and their HEC-RAS plan-file keys.

        Returns:
            Dict[str, str]: ras-commander option names mapped to plan-file keys.
        """
        options = {}
        for api_key, meta in RasPlan.TWO_D_PLAN_OPTION_KEYS.items():
            options[api_key] = meta["plan_key"]
        for api_key, meta in RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.items():
            options[api_key] = meta["plan_key"]
        return options

    @staticmethod
    def _read_typed_plan_options(
        plan_number_or_path: Union[str, Number, Path],
        option_keys: Dict[str, Dict[str, Any]],
        ras_obj,
    ) -> Dict[str, Any]:
        """
        Read plan-level ``Key=Value`` records named in ``option_keys`` as typed values.

        Blank and absent records return ``None``. Records inside a
        ``Begin DESCRIPTION`` block are ignored. When a record appears more
        than once, the first copy is returned, as in :meth:`get_plan_value`;
        a warning lists the copies when they disagree.
        """
        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not Path(plan_file_path).exists():
            raise ValueError(f"Plan file not found: {plan_number_or_path}")
        plan_file_path = Path(plan_file_path)

        with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
            lines = file.read().splitlines()

        plan_key_to_api_key = {meta["plan_key"]: api_key for api_key, meta in option_keys.items()}
        found: Dict[str, List[Tuple[int, str]]] = {}
        for index, key, raw in _iter_plan_key_lines(lines):
            if key in plan_key_to_api_key:
                found.setdefault(key, []).append((index, raw.strip()))

        options: Dict[str, Any] = {}
        for api_key, meta in option_keys.items():
            plan_key = meta["plan_key"]
            copies = found.get(plan_key, [])
            if not copies:
                options[api_key] = None
                continue
            values = []
            for index, raw in copies:
                if raw == "":
                    values.append(None)
                    continue
                try:
                    number = float(raw)
                except ValueError as exc:
                    raise ValueError(
                        f"{plan_file_path.name} line {index + 1}: {plan_key} value "
                        f"{raw!r} is not a number"
                    ) from exc
                if not isfinite(number):
                    raise ValueError(
                        f"{plan_file_path.name} line {index + 1}: {plan_key} value "
                        f"{raw!r} is not finite"
                    )
                if meta["type"] == "int":
                    if not number.is_integer():
                        raise ValueError(
                            f"{plan_file_path.name} line {index + 1}: {plan_key} value "
                            f"{raw!r} is not an integer"
                        )
                    number = int(number)
                values.append(number)
            if any(value != values[0] for value in values[1:]):
                listing = ", ".join(
                    f"line {index + 1}: {value!r}" for (index, _), value in zip(copies, values)
                )
                logger.warning(
                    "%s holds %s %d times with different values (%s); returning the "
                    "first copy.",
                    plan_file_path.name, plan_key, len(copies), listing,
                )
            options[api_key] = values[0]
        return options

    @staticmethod
    @log_call
    def get_1d_unsteady_options(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Any]:
        """
        Read the 1D unsteady computation options from a plan file as typed values.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Any]: One entry per key of ``ONE_D_UNSTEADY_OPTION_KEYS``:

                - ``water_surface_tolerance`` (float): ``UNET ZTol``.
                - ``storage_area_tolerance`` (float): ``UNET ZSATol``.
                - ``flow_tolerance`` (float): ``UNET QTol``.
                - ``max_iterations`` (int): ``UNET MxIter``.
                - ``max_iterations_without_improvement`` (int):
                  ``UNET Max Iter WO Improvement``.
                - ``theta`` (float): ``UNET Theta``, the implicit weighting factor.
                - ``theta_warmup`` (float): ``UNET Theta Warmup``.

            A blank or absent record returns ``None``. Tolerances are in the
            project's units (ft and ft³/s, or m and m³/s).

        Raises:
            ValueError: If the plan file is not found or a record holds a
                non-numeric value.

        Notes:
            The plan HDF stores the same settings under
            ``Plan Data/Plan Parameters``; the ``hdf_key`` entries of
            ``ONE_D_UNSTEADY_OPTION_KEYS`` give the attribute names, and
            :meth:`HdfPlan.get_plan_parameters_typed` reads them. The HDF
            holds float32 values, so compare tolerances with float32 rounding.

        Example:
            >>> options = RasPlan.get_1d_unsteady_options("03", ras_object=ras)
            >>> options["water_surface_tolerance"]
            0.01
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        return RasPlan._read_typed_plan_options(
            plan_number_or_path, RasPlan.ONE_D_UNSTEADY_OPTION_KEYS, ras_obj
        )

    @staticmethod
    @log_call
    def get_1d_2d_coupling_options(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Any]:
        """
        Read the 1D-2D coupling iteration options from a plan file as typed values.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Any]: One entry per key of ``ONE_D_TWO_D_COUPLING_OPTION_KEYS``:

                - ``water_surface_tolerance`` (float): ``UNET D1D2 ZTol``.
                - ``flow_tolerance`` (float): ``UNET D1D2 QTol``.
                - ``min_flow_tolerance`` (float): ``UNET D1D2 MinQTol``.
                - ``max_iterations`` (int): ``UNET D1D2 MaxIter``.

            A blank or absent record returns ``None``. Tolerances are in the
            project's units.

        Raises:
            ValueError: If the plan file is not found or a record holds a
                non-numeric value.

        Notes:
            The plan HDF attribute names are the ``hdf_key`` entries of
            ``ONE_D_TWO_D_COUPLING_OPTION_KEYS``.

        Example:
            >>> RasPlan.get_1d_2d_coupling_options("03", ras_object=ras)["max_iterations"]
            0
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        return RasPlan._read_typed_plan_options(
            plan_number_or_path, RasPlan.ONE_D_TWO_D_COUPLING_OPTION_KEYS, ras_obj
        )

    @staticmethod
    @log_call
    def get_2d_flow_options(
        plan_number_or_path: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        ras_object=None
    ) -> Dict[str, Any]:
        """
        Parse 2D unsteady computation options from a HEC-RAS plan file.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            mesh_name: Optional 2D flow area name to filter the returned areas.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Any]: Parsed options with ``plan``, ``default``, and
                ``areas`` sections. Equation-set values are normalized to
                ``"DWE"``, ``"SWE-ELM"``, or ``"SWE-EM"``.

        Notes:
            ``default`` holds the ``UNET D2`` records before the first
            ``UNET D2 Name=`` line. A named area's section ends at the next
            ``UNET D2 Name=`` line, at the end of the file, or at the first
            ``UNET D1D2``/``PS`` record.

            Only the keys in ``TWO_D_FLOW_AREA_OPTION_KEYS`` and
            ``TWO_D_FLOW_AREA_READ_ONLY_OPTION_KEYS`` are returned. The
            read-only keys are the 2D water-surface maximum, RMS and stalling
            tolerances (``water_surface_max_tolerance``,
            ``water_surface_rms_tolerance``,
            ``water_surface_stalling_tolerance``); they appear in a section
            only when the plan file holds them, and
            :meth:`set_2d_flow_options` does not write them.
            Other ``UNET D2`` keys in a section (for example the iterative
            solver records HEC-RAS 6.x writes) are listed in
            one INFO log message with their line numbers. ``UNET D2``
            records after a section has ended belong to no area and are
            logged as a warning.

            When a section holds the same key more than once, the last copy
            is returned. If the copies disagree, a warning lists every copy
            and its line. Which copy HEC-RAS uses has not been tested.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            raise ValueError(f"Plan file not found: {plan_number_or_path}")

        with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
            lines = file.readlines()

        area_key_to_api_key = {
            meta["plan_key"]: api_key
            for api_key, meta in RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS.items()
        }
        plan_key_to_api_key = {
            meta["plan_key"]: api_key
            for api_key, meta in RasPlan.TWO_D_PLAN_OPTION_KEYS.items()
        }

        plan_options = {}
        for line in lines:
            key, raw_value = RasPlan._split_plan_key_value(line)
            if key in plan_key_to_api_key:
                api_key = plan_key_to_api_key[key]
                plan_options[api_key] = RasPlan._coerce_2d_option_value(api_key, raw_value)

        sections = RasPlan._collect_2d_sections(lines)
        if mesh_name is not None:
            normalized = mesh_name.strip().lower()
            returned = [sections[0]] + [
                section for section in sections[1:]
                if section["name"].strip().lower() == normalized
            ]
            if len(returned) == 1:
                raise ValueError(f"2D flow area '{mesh_name}' not found in {plan_file_path.name}")
        else:
            returned = sections

        read_only_key_to_api_key = {
            meta["plan_key"]: api_key
            for api_key, meta in RasPlan.TWO_D_FLOW_AREA_READ_ONLY_OPTION_KEYS.items()
        }
        area_key_to_api_key.update(read_only_key_to_api_key)

        file_name = plan_file_path.name
        default_options = {}
        areas = []
        unmodeled = []
        for section in returned:
            label = "default" if section["name"] is None else repr(section["name"])
            options = {} if section["name"] is None else {"name": section["name"]}
            # Read-only keys sit among the section's unmodeled records; the
            # section bounds (and so the setter) do not depend on them.
            section_indices = dict(section["indices"])
            section_unmodeled = []
            for index in section["unmodeled"]:
                plan_key = RasPlan._split_plan_key_value(lines[index])[0]
                if plan_key in read_only_key_to_api_key:
                    section_indices.setdefault(plan_key, []).append(index)
                else:
                    section_unmodeled.append(index)
            for plan_key, indices in section_indices.items():
                if plan_key == "UNET D2 Name":
                    continue
                api_key = area_key_to_api_key[plan_key]
                values = [
                    RasPlan._coerce_2d_option_value(
                        api_key, RasPlan._split_plan_key_value(lines[index])[1]
                    )
                    for index in indices
                ]
                options[api_key] = values[-1]
                if len(indices) > 1 and any(value != values[0] for value in values[1:]):
                    copies = ", ".join(
                        f"line {index + 1}: {value!r}" for index, value in zip(indices, values)
                    )
                    logger.warning(
                        "%s: the %s 2D section holds %s %d times with different values "
                        "(%s); returning the last copy. Which copy HEC-RAS uses has "
                        "not been tested.",
                        file_name, label, plan_key, len(indices), copies,
                    )
            if section["name"] is None:
                default_options = options
            else:
                areas.append(options)
            unmodeled.extend(
                f"{label} line {index + 1}: {RasPlan._split_plan_key_value(lines[index])[0]}"
                for index in section_unmodeled
            )

        if unmodeled:
            logger.info(
                "%s: get_2d_flow_options does not model %d UNET D2 record(s), which are "
                "not returned: %s",
                file_name, len(unmodeled), "; ".join(unmodeled),
            )
        inside = set()
        for section in sections:
            inside.update(range(section["start"], section["end"]))
        outside = [
            f"line {index + 1}: {key}"
            for index, key in (
                (index, RasPlan._split_plan_key_value(line)[0]) for index, line in enumerate(lines)
            )
            if index not in inside and key is not None and key.startswith("UNET D2 ")
        ]
        if outside:
            logger.warning(
                "%s: UNET D2 record(s) after a 2D section ended (at a UNET D1D2 or PS "
                "record) belong to no section and are not returned: %s",
                file_name, "; ".join(outside),
            )

        return {
            "source": "plan",
            "plan_path": str(plan_file_path),
            "program_version": RasPlan._parse_plan_program_version(lines),
            "plan": plan_options,
            "default": default_options,
            "areas": areas,
        }

    @staticmethod
    @log_call
    def set_2d_flow_options(
        plan_number_or_path: Union[str, Number, Path],
        mesh_name: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
        equation_set: Optional[Union[str, int]] = None,
        initial_conditions_time_hours: Optional[float] = None,
        theta: Optional[float] = None,
        theta_warmup: Optional[float] = None,
        water_surface_tolerance: Optional[float] = None,
        volume_tolerance: Optional[float] = None,
        max_iterations: Optional[int] = None,
        ramp_up_fraction: Optional[float] = None,
        time_slices: Optional[int] = None,
        eddy_viscosity: Optional[float] = None,
        transverse_eddy_viscosity: Optional[float] = None,
        smagorinsky_mixing: Optional[float] = None,
        boundary_condition_volume_check: Optional[bool] = None,
        latitude: Optional[float] = None,
        cores: Optional[int] = None,
        solver_type: Optional[str] = None,
        coriolis: Optional[bool] = None,
        computation_interval: Optional[str] = None,
        time_step_use_courant: Optional[bool] = None,
        time_step_use_time_series: Optional[bool] = None,
        time_step_max_courant: Optional[float] = None,
        time_step_min_courant: Optional[float] = None,
        time_step_count_to_double: Optional[int] = None,
        time_step_max_doubling: Optional[int] = None,
        time_step_max_halving: Optional[int] = None,
        time_step_residence_courant: Optional[bool] = None,
        include_default: bool = False,
        ras_object=None
    ) -> bool:
        """
        Set typed 2D unsteady computation options in a HEC-RAS plan file.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            mesh_name: Optional 2D flow area name. If omitted, all named
                2D flow-area sections are updated.
            options: Optional mapping of public option names to values.
            equation_set: ``"DWE"``/``0``, ``"SWE-ELM"``/``1``, or ``"SWE-EM"``/``2``.
            initial_conditions_time_hours: 2D initial conditions ramp-up time.
            include_default: Also update the default unnamed 2D settings block.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            bool: True when the plan file was written or already matched.

        Notes:
            Sections are bounded as in :meth:`get_2d_flow_options`. When a
            targeted section holds an option key more than once, every copy
            is rewritten with the new value, so no stale copy remains. A
            missing key is inserted inside its section.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        updates = RasPlan._normalize_2d_option_updates(
            options=options,
            equation_set=equation_set,
            initial_conditions_time_hours=initial_conditions_time_hours,
            theta=theta,
            theta_warmup=theta_warmup,
            water_surface_tolerance=water_surface_tolerance,
            volume_tolerance=volume_tolerance,
            max_iterations=max_iterations,
            ramp_up_fraction=ramp_up_fraction,
            time_slices=time_slices,
            eddy_viscosity=eddy_viscosity,
            transverse_eddy_viscosity=transverse_eddy_viscosity,
            smagorinsky_mixing=smagorinsky_mixing,
            boundary_condition_volume_check=boundary_condition_volume_check,
            latitude=latitude,
            cores=cores,
            solver_type=solver_type,
            coriolis=coriolis,
            computation_interval=computation_interval,
            time_step_use_courant=time_step_use_courant,
            time_step_use_time_series=time_step_use_time_series,
            time_step_max_courant=time_step_max_courant,
            time_step_min_courant=time_step_min_courant,
            time_step_count_to_double=time_step_count_to_double,
            time_step_max_doubling=time_step_max_doubling,
            time_step_max_halving=time_step_max_halving,
            time_step_residence_courant=time_step_residence_courant,
        )
        if not updates:
            logger.debug("No 2D flow options requested")
            return True

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            raise ValueError(f"Plan file not found: {plan_number_or_path}")

        with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
            lines = file.readlines()
        original_lines = list(lines)

        program_version = RasPlan._parse_plan_program_version(lines)
        RasPlan._validate_2d_option_compatibility(updates, program_version)

        sections = RasPlan._collect_2d_sections(lines)
        plan_indices = RasPlan._collect_plan_option_indices(lines)

        area_updates = {
            key: value
            for key, value in updates.items()
            if key in RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS
        }
        plan_updates = {
            key: value
            for key, value in updates.items()
            if key in RasPlan.TWO_D_PLAN_OPTION_KEYS
        }

        for api_key, value in plan_updates.items():
            plan_key = RasPlan.TWO_D_PLAN_OPTION_KEYS[api_key]["plan_key"]
            formatted_value = RasPlan._format_2d_option_value(api_key, value)
            new_line = RasPlan._format_2d_plan_line(plan_key, formatted_value)
            if plan_key in plan_indices:
                lines[plan_indices[plan_key]] = new_line
            else:
                insert_index = RasPlan._find_plan_option_insert_index(lines, plan_key)
                lines.insert(insert_index, new_line)
                RasPlan._shift_2d_section_indices(sections, plan_indices, insert_index)
                plan_indices[plan_key] = insert_index

        if area_updates:
            target_sections = RasPlan._resolve_2d_target_sections(
                sections,
                mesh_name=mesh_name,
                include_default=include_default,
            )
            if not target_sections:
                raise ValueError(f"No 2D flow-area sections found in {plan_file_path.name}")

            area_plan_key_order = {
                plan_key: index
                for index, plan_key in enumerate(RasPlan.TWO_D_FLOW_AREA_OPTION_ORDER)
            }
            ordered_area_updates = sorted(
                area_updates.items(),
                key=lambda item: area_plan_key_order[
                    RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS[item[0]]["plan_key"]
                ],
            )

            for section in target_sections:
                for api_key, value in ordered_area_updates:
                    plan_key = RasPlan.TWO_D_FLOW_AREA_OPTION_KEYS[api_key]["plan_key"]
                    formatted_value = RasPlan._format_2d_option_value(api_key, value)
                    new_line = RasPlan._format_2d_plan_line(plan_key, formatted_value)
                    if plan_key in section["indices"]:
                        # Write every copy so no stale value is left behind.
                        copies = section["indices"][plan_key]
                        for index in copies:
                            lines[index] = new_line
                        if len(copies) > 1:
                            logger.info(
                                "%s: wrote %s to all %d copies in the %s 2D section (lines %s)",
                                plan_file_path.name, plan_key, len(copies),
                                "default" if section["name"] is None else repr(section["name"]),
                                ", ".join(str(index + 1) for index in copies),
                            )
                    else:
                        insert_index = RasPlan._find_area_option_insert_index(section, plan_key)
                        lines.insert(insert_index, new_line)
                        RasPlan._shift_2d_section_indices(sections, plan_indices, insert_index)
                        section["indices"][plan_key] = [insert_index]
                        section["last_index"] = max(section.get("last_index") or insert_index, insert_index)

        if lines == original_lines:
            logger.debug("2D flow options already current in plan file: %s", plan_file_path.name)
            return True

        _write_ras_text(
            plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
        )

        logger.info(f"Updated 2D flow options in plan file: {plan_file_path.name}")
        return True

    @staticmethod
    @log_call
    def set_2d_equation_set(
        plan_number_or_path: Union[str, Number, Path],
        equation_set: Union[str, int],
        mesh_name: Optional[str] = None,
        computation_interval: Optional[str] = None,
        initial_conditions_time_hours: Optional[float] = None,
        include_default: bool = False,
        ras_object=None
    ) -> bool:
        """
        Switch a plan's 2D equation set between DWE, SWE-ELM, and SWE-EM.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            equation_set: ``"DWE"``/``0``, ``"SWE-ELM"``/``1``, or ``"SWE-EM"``/``2``.
            mesh_name: Optional 2D flow area name. If omitted, all named areas
                are updated.
            computation_interval: Optional plan computation interval to update
                with the equation-set change.
            initial_conditions_time_hours: Optional 2D initial conditions time.
            include_default: Also update the default unnamed 2D settings block.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            bool: True when the plan file was updated or already matched.
        """
        return RasPlan.set_2d_flow_options(
            plan_number_or_path,
            mesh_name=mesh_name,
            equation_set=equation_set,
            computation_interval=computation_interval,
            initial_conditions_time_hours=initial_conditions_time_hours,
            include_default=include_default,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def list_available_hdf_output_variables() -> List[str]:
        """
        List additional 2D HDF output variables known to HEC-RAS plan files.

        Baseline results ``Water Surface`` and ``Face Velocity`` are excluded
        from this additional-output catalogue. Enabling them is an accepted
        no-op: they are always written for computed 2D results, an INFO message
        explains this, and existing plan text is preserved.

        The catalogue includes 14 secondary-flow labels requiring HEC-RAS 7.0+
        (``HDF_OUTPUT_VARIABLE_MIN_VERSIONS``). Writers check the plan's declared
        Program Version; an unknown version warns. Required physics must also
        be active. ``HDF_OUTPUT_VARIABLE_DATASETS`` documents observed one-to-many
        dataset basenames, including the six Governing Equation Terms arrays;
        presence and compatible time axes must be checked in the results.

        ``Face Point (Node) Velocities*`` remains for compatibility, but writes
        no dataset in the 6.6/7.0.1 pilot (recorded as ``Face Point  Velocities``).
        Its working token is unresolved; enabling it warns instead of promising
        node velocities. Unmapped labels have no qualified dataset mapping here.

        Returns:
            List[str]: Variable names accepted by
                ``HDF Additional Output Variable=...`` plan-file entries.
        """
        return list(RasPlan.HDF_ADDITIONAL_OUTPUT_VARIABLES)

    @staticmethod
    def _literal_hdf_output_variable(variable: str) -> Tuple[str, str]:
        """Validate a name for ``literal=True``; return ``(as_given, catalogue_label)``.

        Accepted: a catalogue label or baseline result name, written as is, or a
        short form in ``HDF_OUTPUT_VARIABLE_SHORT_FORMS``, written as given.
        The name is not trimmed: leading or trailing whitespace is refused.
        Anything else raises ``ValueError`` before any write.
        """
        if not isinstance(variable, str):
            raise ValueError("HDF output variable must be a string")
        if variable != variable.strip():
            raise ValueError(
                f"HDF output variable {variable!r} has leading or trailing "
                "whitespace; literal=True writes names exactly as given and does "
                "not trim them"
            )
        if variable in RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS:
            return variable, RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS[variable]
        if (variable in RasPlan.HDF_ADDITIONAL_OUTPUT_VARIABLES
                or variable in RasPlan.HDF_DEFAULT_OUTPUT_VARIABLES):
            return variable, variable
        known = ", ".join(repr(name) for name in RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS)
        raise ValueError(
            f"HDF output variable {variable!r} is neither a full label from "
            "RasPlan.list_available_hdf_output_variables() nor a short form found in "
            f"HEC-RAS plan files ({known}); refusing to write it literally"
        )

    @staticmethod
    def _hdf_output_line_label(raw_value: str) -> str:
        """Catalogue label that a stored plan value stands for.

        Stored short forms (``HDF_OUTPUT_VARIABLE_SHORT_FORMS``) and default
        aliases (``HDF_OUTPUT_VARIABLE_ALIASES``) both resolve to their full
        label whatever mode is writing, so a line is found in any spelling.
        """
        value = raw_value.strip()
        if value in RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS:
            return RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS[value]
        return RasPlan.HDF_OUTPUT_VARIABLE_ALIASES.get(value, value)

    @staticmethod
    def _warn_unresolved_node_velocity_label(label: str) -> None:
        """Warn when the resolved label is the node-velocity token with no pilot output."""
        if label == 'Face Point (Node) Velocities*':
            logger.warning(
                "HDF output label %r produced no node velocity datasets in the "
                "HEC-RAS 6.6/7.0.1 pilot; the working token is unresolved", label
            )

    @staticmethod
    def _normalize_hdf_output_variable(variable: str) -> str:
        """Validate an additional-output label or recognized baseline result name."""
        if not isinstance(variable, str):
            raise ValueError("HDF output variable must be a full UI label string")
        variable = variable.strip()
        canonical = RasPlan.HDF_OUTPUT_VARIABLE_ALIASES.get(variable, variable)
        if canonical != variable:
            logger.warning("Normalizing HDF output variable %r to full label %r", variable, canonical)
        if (canonical not in RasPlan.HDF_ADDITIONAL_OUTPUT_VARIABLES
                and canonical not in RasPlan.HDF_DEFAULT_OUTPUT_VARIABLES):
            raise ValueError(
                f"Unknown HDF output variable {variable!r}; use a full label from "
                "RasPlan.list_available_hdf_output_variables()"
            )
        RasPlan._warn_unresolved_node_velocity_label(canonical)
        return canonical

    # A versioned HEC-RAS install folder name, e.g. "6.6", "7.0.1", "6.7 Beta 5".
    _RAS_VERSION_FOLDER_RE = re.compile(r"\d{1,2}\.\d+(?:\.\d+)?(?: Beta \d+)?", re.IGNORECASE)

    @staticmethod
    def _target_ras_version_to_float(
        target_ras_version: Optional[Union[str, float, Path]],
    ) -> Optional[float]:
        """
        Convert a target HEC-RAS version to a major.minor float for HDF label gates.

        Accepts a version string (``"7.0"``, ``"7.0.1"``, ``"6.7 Beta 5"``), a
        compact version (``"70"``, ``"701"``, ``"66"``), a number (``7.0``), or a
        path to ``Ras.exe`` inside a versioned install folder
        (``.../HEC-RAS/7.0/Ras.exe``; backslash paths are read as Windows
        paths on any host). The whole value, or the exe's parent folder name,
        must match one of those forms; anything else (``.../x86/Ras.exe``,
        ``"1000"``, ``"latest"``) returns None.
        """
        if target_ras_version is None or isinstance(target_ras_version, bool):
            return None
        text = str(target_ras_version).strip()
        if text.lower().endswith(".exe"):
            exe_path = PureWindowsPath(text) if "\\" in text else Path(text)
            folder = exe_path.parent.name.strip()
            if not RasPlan._RAS_VERSION_FOLDER_RE.fullmatch(folder):
                return None
            return RasPlan._version_to_float(folder)
        if re.fullmatch(r"\d{2,3}", text):
            text = f"{text[0]}.{text[1]}"
        elif not (
            re.fullmatch(r"\d{1,2}", text)
            or RasPlan._RAS_VERSION_FOLDER_RE.fullmatch(text)
        ):
            return None
        return RasPlan._version_to_float(text)

    @staticmethod
    def _engine_hdf_target_version(plan_path: Union[str, Path], ras_exe_path: Any) -> Optional[str]:
        """
        Return the executing engine version to use as an HDF label gate, or None.

        Used by ``RasCmdr.compute_plan`` where the HEC-RAS version that will
        run is known. The engine version is returned only when it parses and is
        NEWER than the plan's declared Program Version (HEC-RAS upgrades older
        plans on open). Otherwise None keeps the declared-version gate, so this
        never rejects a request the declared-version gate would accept.
        """
        engine = RasPlan._target_ras_version_to_float(ras_exe_path)
        if engine is None:
            return None
        try:
            lines = Path(plan_path).read_text(encoding='utf-8', errors='replace').splitlines(True)
        except (IOError, OSError, TypeError):
            return None
        declared = RasPlan._version_to_float(RasPlan._declared_program_version(lines))
        if declared is None or engine <= declared:
            return None
        return str(engine)

    @staticmethod
    def _declared_program_version(lines: List[str]) -> Optional[str]:
        """Plan ``Program Version=`` value, ignoring Description text."""
        program_version = next(
            (value for _, key, value in _iter_plan_key_lines(lines) if key == 'Program Version'),
            None,
        )
        return program_version.strip() if program_version is not None else None

    @staticmethod
    def _check_hdf_output_versions(
        variables: List[str],
        lines: List[str],
        target_ras_version: Optional[Union[str, float, Path]] = None,
    ) -> None:
        """
        Gate version-limited labels, ignoring Description text.

        With ``target_ras_version=None`` the plan's declared Program Version is
        the gate (unknown versions warn). An explicit target replaces the
        declared version as the gate; a target older than a label's minimum
        raises, and an unparseable target raises ValueError.
        """
        program_version = RasPlan._declared_program_version(lines)
        version = RasPlan._version_to_float(program_version)
        if target_ras_version is not None:
            target = RasPlan._target_ras_version_to_float(target_ras_version)
            if target is None:
                raise ValueError(
                    f"Could not determine a HEC-RAS version from target_ras_version={target_ras_version!r}"
                )
            for variable in variables:
                minimum = RasPlan.HDF_OUTPUT_VARIABLE_MIN_VERSIONS.get(variable)
                if minimum is None:
                    continue
                if target < minimum:
                    raise ValueError(
                        f"HDF output variable {variable!r} requires HEC-RAS {minimum:g}+; "
                        f"target HEC-RAS version is {target_ras_version}"
                    )
                if version is None or version < minimum:
                    logger.info(
                        "Allowing HDF output variable %r for target HEC-RAS %s "
                        "(plan Program Version is %s); it still requires active "
                        "secondary flow", variable, target_ras_version, program_version
                    )
            return
        for variable in variables:
            minimum = RasPlan.HDF_OUTPUT_VARIABLE_MIN_VERSIONS.get(variable)
            if minimum is None:
                continue
            if version is None:
                logger.warning(
                    "HDF output variable %r requires HEC-RAS %g+ and secondary flow; "
                    "plan Program Version is unknown", variable, minimum
                )
            elif version < minimum:
                raise ValueError(
                    f"HDF output variable {variable!r} requires HEC-RAS {minimum:g}+; "
                    f"plan Program Version is {program_version}. If HEC-RAS "
                    f"{minimum:g}+ will run this plan, pass target_ras_version "
                    f"(for example '7.0')"
                )

    @staticmethod
    @log_call
    def list_hdf_output_setting_profiles() -> Dict[str, Dict[str, Any]]:
        """
        List named HDF write-parameter profiles.

        Returns:
            Dict[str, Dict[str, Any]]: Profile names mapped to write parameters.
        """
        return {
            name: dict(settings)
            for name, settings in RasPlan.HDF_OUTPUT_SETTING_PROFILES.items()
        }

    @staticmethod
    def _resolve_plan_file_path(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Optional[Path]:
        """
        Resolve a plan number or explicit path to a plan file path.

        An explicit path (a ``Path``, a string with a directory separator,
        or a ``*.p##`` file name) that does not exist resolves to ``None``.
        It is never reinterpreted as a plan number, which could select a
        different project's plan with the same number.
        """
        if isinstance(plan_number_or_path, (str, Path)):
            plan_file_path = Path(plan_number_or_path)
            if plan_file_path.is_file():
                return plan_file_path
            text = str(plan_number_or_path)
            if (
                isinstance(plan_number_or_path, Path)
                or "/" in text
                or "\\" in text
                or re.search(r"\.p\d{2}$", text, re.IGNORECASE)
            ):
                return None

        ras_obj = ras_object or ras
        return RasPlan.get_plan_path(plan_number_or_path, ras_obj)

    @staticmethod
    def _format_hdf_parameter_value(value: Any) -> str:
        """
        Convert Python values to HEC-RAS plan-file HDF parameter values.
        """
        if isinstance(value, bool):
            return "-1" if value else "0"
        return str(value)

    @staticmethod
    def _terminate_line_before(lines: List[str], index: int) -> None:
        """Ensure the line before ``index`` ends with a newline before inserting."""
        if 0 < index <= len(lines) and not lines[index - 1].endswith(("\n", "\r")):
            lines[index - 1] += "\n"

    @staticmethod
    def _find_hdf_insert_index(lines: List[str]) -> int:
        """
        Find a stable, Description-aware insertion point for HDF write parameters.
        """
        key_lines = list(_iter_plan_key_lines(lines))
        for i, key, _raw in key_lines:
            if key == "Calibration Method":
                return i

        insert_index = None
        for i, key, _raw in key_lines:
            if key.startswith("HDF "):
                insert_index = i + 1

        if insert_index is not None:
            return insert_index

        for i, key, _raw in key_lines:
            if key == "Write HDF5 File":
                return i
            if key.startswith("UNET "):
                insert_index = i + 1

        return insert_index if insert_index is not None else len(lines)

    @staticmethod
    def _parse_restart_flag(raw_value: Optional[str]) -> Optional[bool]:
        """
        Parse HEC-RAS integer/string flags used by restart-output settings.
        """
        if raw_value is None:
            return None
        value = str(raw_value).strip().lower()
        if value in {"-1", "1", "true"}:
            return True
        if value in {"0", "false"}:
            return False
        return None

    @staticmethod
    def _coerce_restart_number(raw_value: Optional[Any]) -> Optional[Any]:
        """
        Convert numeric restart-output values while preserving nonnumeric text.
        """
        if raw_value is None:
            return None
        value = str(raw_value).strip()
        if value == "":
            return None
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if number.is_integer() else number

    @staticmethod
    def _format_restart_number(value: Any) -> str:
        """
        Format restart-output hour values without unnecessary decimals.
        """
        if value is None:
            return ""
        if isinstance(value, bool):
            raise ValueError("Restart hour values must be numeric, not boolean")
        if isinstance(value, Number):
            number = float(value)
            return str(int(number)) if number.is_integer() else str(number)
        return str(value).strip()

    @staticmethod
    def _parse_restart_ic_time(raw_value: Optional[str]) -> Dict[str, Optional[Any]]:
        """
        Parse the HEC-RAS IC Time line into relative-hour and fixed-date parts.
        """
        result = {
            "save_time_hours": None,
            "save_date": None,
            "save_time": None,
            "save_datetime": None,
        }
        if raw_value is None:
            return result

        parts = [part.strip() for part in str(raw_value).strip().split(",")]
        while len(parts) < 3:
            parts.append("")

        hours, save_date, save_time = parts[:3]
        result["save_time_hours"] = RasPlan._coerce_restart_number(hours)
        result["save_date"] = save_date or None
        result["save_time"] = save_time or None
        if result["save_date"] and result["save_time"]:
            result["save_datetime"] = f"{result['save_date']},{result['save_time']}"
        return result

    @staticmethod
    def _format_restart_datetime(value: Union[str, Tuple[str, str], datetime]) -> Tuple[str, str]:
        """
        Format a fixed restart-save datetime as HEC-RAS date and hhmm strings.
        """
        if isinstance(value, datetime):
            return value.strftime("%d%b%Y").upper(), value.strftime("%H%M")

        if isinstance(value, (tuple, list)) and len(value) == 2:
            save_date, save_time = value
            return str(save_date).strip().upper(), str(save_time).strip()

        if isinstance(value, str):
            raw = value.strip().lstrip(",")
            parts = [part for part in re.split(r"[,\s]+", raw) if part]
            if len(parts) == 2:
                return parts[0].upper(), parts[1]

        raise ValueError(
            "save_datetime must be a datetime, a (date, time) pair, or "
            "a 'DDMMMYYYY,hhmm' string"
        )

    @staticmethod
    def _find_restart_output_insert_index(lines: List[str]) -> int:
        """
        Find a stable insertion point for restart-output plan settings.
        """
        for i, line in enumerate(lines):
            if line.startswith("DSS File="):
                return i + 1

        for i, line in enumerate(lines):
            if (
                line.startswith("Echo Input=")
                or line.startswith("Echo Parameters=")
                or line.startswith("Echo Output=")
                or line.startswith("Write Detailed=")
                or line.startswith("HDF ")
                or line.startswith("Calibration Method=")
                or line.startswith("Met Data")
                or line.startswith("Sim Duration")
            ):
                return i

        return len(lines)

    @staticmethod
    def _expected_restart_filename(plan_file_path: Path, save_date: Optional[str], save_time: Optional[str]) -> Optional[str]:
        """
        Return the HEC-RAS restart filename for a fixed date/time save.
        """
        if not save_date or not save_time:
            return None
        return f"{plan_file_path.name}.{save_date} {save_time}.rst"

    @staticmethod
    @log_call
    def get_restart_output_settings(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Optional[Any]]:
        """
        Get restart/Hot Start output settings from a HEC-RAS plan file.

        HEC-RAS stores restart-file creation settings in the plan file using
        ``Write IC File`` keys. These settings control writing restart files.
        They do not control whether a subsequent unsteady-flow file uses a
        restart file; use ``RasUnsteady.get_restart_settings()`` and
        ``RasUnsteady.set_restart_settings()`` for that separate usage setting.

        Args:
            plan_number_or_path: Plan number or explicit plan-file path.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Optional[Any]]: Parsed restart-output settings, including
                raw HEC-RAS keys for auditability.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        raw_values = {
            plan_key: None
            for plan_key in RasPlan.RESTART_OUTPUT_PARAMETER_KEYS.values()
        }
        if not plan_file_path or not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_number_or_path}")
            return {
                "enabled": None,
                "save_at_fixed_datetime": None,
                "save_time_hours": None,
                "save_date": None,
                "save_time": None,
                "save_datetime": None,
                "recurrence_interval_hours": None,
                "write_at_sim_end": None,
                "expected_filename": None,
                "output_filename_pattern": RasPlan.RESTART_OUTPUT_FILE_PATTERN,
                "raw": raw_values,
                "compatibility_note": RasPlan.RESTART_OUTPUT_COMPATIBILITY_NOTE,
            }

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                for line in file:
                    if "=" not in line:
                        continue
                    key, raw_value = line.split("=", 1)
                    key = key.strip()
                    if key in raw_values:
                        raw_values[key] = raw_value.strip()

            ic_time = RasPlan._parse_restart_ic_time(raw_values["IC Time"])
            expected_filename = RasPlan._expected_restart_filename(
                plan_file_path,
                ic_time["save_date"],
                ic_time["save_time"],
            )

            return {
                "enabled": RasPlan._parse_restart_flag(raw_values["Write IC File"]),
                "save_at_fixed_datetime": RasPlan._parse_restart_flag(
                    raw_values["Write IC File at Fixed DateTime"]
                ),
                "save_time_hours": ic_time["save_time_hours"],
                "save_date": ic_time["save_date"],
                "save_time": ic_time["save_time"],
                "save_datetime": ic_time["save_datetime"],
                "recurrence_interval_hours": RasPlan._coerce_restart_number(
                    raw_values["Write IC File Reoccurance"]
                ),
                "write_at_sim_end": RasPlan._parse_restart_flag(
                    raw_values["Write IC File at Sim End"]
                ),
                "expected_filename": expected_filename,
                "output_filename_pattern": RasPlan.RESTART_OUTPUT_FILE_PATTERN,
                "raw": raw_values,
                "compatibility_note": RasPlan.RESTART_OUTPUT_COMPATIBILITY_NOTE,
            }
        except IOError as e:
            logger.error(f"Error reading restart output settings from {plan_file_path}: {e}")
            raise

    @staticmethod
    @log_call
    def set_restart_output_settings(
        plan_number_or_path: Union[str, Number, Path],
        enabled: bool = True,
        save_time_hours: Optional[Union[int, float, str]] = None,
        save_datetime: Optional[Union[str, Tuple[str, str], datetime]] = None,
        recurrence_interval_hours: Optional[Union[int, float, str]] = None,
        write_at_sim_end: bool = False,
        ras_object=None
    ) -> bool:
        """
        Configure a plan to write HEC-RAS restart/Hot Start files.

        HEC-RAS stores these output-save settings in the plan file as
        ``Write IC File`` keys. A restart file written by a run is named by
        HEC-RAS from the project name, plan number, and save time
        (``ProjectName.p##.DDMMMYYYY hhmm.rst``); the output filename itself is
        not an independent plan-file field in HEC-RAS 5.x through 7.0.

        Args:
            plan_number_or_path: Plan number or explicit plan-file path.
            enabled: Enable restart output. False clears save timing settings.
            save_time_hours: First save time in hours from simulation start.
            save_datetime: First save as ``datetime``, ``(DDMMMYYYY, hhmm)``,
                or ``"DDMMMYYYY,hhmm"``.
            recurrence_interval_hours: Hours between subsequent restart writes.
            write_at_sim_end: Also write a restart file at the final time step.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            bool: True when the plan file was updated or already current.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        if save_time_hours is not None and save_datetime is not None:
            raise ValueError("Specify either save_time_hours or save_datetime, not both")
        if recurrence_interval_hours is not None and save_time_hours is None and save_datetime is None:
            raise ValueError("recurrence_interval_hours requires save_time_hours or save_datetime")
        if enabled and save_time_hours is None and save_datetime is None and not write_at_sim_end:
            raise ValueError(
                "Enable restart output with save_time_hours, save_datetime, "
                "or write_at_sim_end=True"
            )

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_number_or_path}")
            return False

        if not enabled:
            line_values = {
                "Write IC File": " 0 ",
                "Write IC File at Fixed DateTime": "0",
                "IC Time": ",,",
                "Write IC File Reoccurance": "",
                "Write IC File at Sim End": "0",
            }
        else:
            fixed_datetime = save_datetime is not None
            if fixed_datetime:
                save_date, save_time = RasPlan._format_restart_datetime(save_datetime)
                ic_time = f",{save_date},{save_time}"
            elif save_time_hours is not None:
                ic_time = f"{RasPlan._format_restart_number(save_time_hours)},,"
            else:
                ic_time = ",,"

            line_values = {
                "Write IC File": " 1 ",
                "Write IC File at Fixed DateTime": "-1" if fixed_datetime else "0",
                "IC Time": ic_time,
                "Write IC File Reoccurance": RasPlan._format_restart_number(
                    recurrence_interval_hours
                ),
                "Write IC File at Sim End": "-1" if write_at_sim_end else "0",
            }

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()
            original_lines = list(lines)

            managed_keys = set(line_values)
            existing_indexes = [
                i for i, line in enumerate(lines)
                if "=" in line and line.split("=", 1)[0].strip() in managed_keys
            ]
            insert_index = (
                min(existing_indexes)
                if existing_indexes
                else RasPlan._find_restart_output_insert_index(lines)
            )

            retained_lines = []
            adjusted_insert_index = 0
            for i, line in enumerate(lines):
                key = line.split("=", 1)[0].strip() if "=" in line else None
                if i < insert_index and key not in managed_keys:
                    adjusted_insert_index += 1
                if key in managed_keys:
                    continue
                retained_lines.append(line)

            new_block = [
                f"{key}={line_values[key]}\n"
                for key in RasPlan.RESTART_OUTPUT_PARAMETER_KEYS.values()
            ]
            retained_lines[adjusted_insert_index:adjusted_insert_index] = new_block
            lines = retained_lines

            if lines == original_lines:
                logger.debug(
                    "Restart output settings already current in plan file: %s",
                    plan_file_path.name,
                )
                return True

            _write_ras_text(
                plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
            )

            if hasattr(ras_obj, "get_plan_entries"):
                ras_obj.plan_df = ras_obj.get_plan_entries()

            logger.info(f"Updated restart output settings in plan file: {plan_file_path.name}")
            return True
        except IOError as e:
            logger.error(f"Error updating restart output settings in {plan_file_path}: {e}")
            return False

    @staticmethod
    @log_call
    def get_hdf_write_parameters(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Optional[Any]]:
        """
        Get HDF write parameters configured in a HEC-RAS plan file.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            Dict[str, Optional[Any]]: HDF write settings keyed by ras-commander
                parameter name. Missing settings are returned as None.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            raise ValueError(f"Plan file not found: {plan_number_or_path}")

        values = {key: None for key in RasPlan.HDF_WRITE_PARAMETER_KEYS}
        plan_key_to_api_key = {
            plan_key: api_key
            for api_key, plan_key in RasPlan.HDF_WRITE_PARAMETER_KEYS.items()
        }

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                for _, key, raw_value in _iter_plan_key_lines(file.readlines()):
                    api_key = plan_key_to_api_key.get(key)
                    if not api_key:
                        continue
                    if values[api_key] is not None:
                        continue
                    raw_value = raw_value.strip()
                    if api_key in {"write_warmup", "write_time_slices", "hdf_flush", "use_max_rows"}:
                        values[api_key] = raw_value == "-1"
                    else:
                        try:
                            values[api_key] = int(raw_value)
                        except ValueError:
                            values[api_key] = raw_value
            return values
        except IOError as e:
            logger.error(f"Error reading HDF write parameters from {plan_file_path}: {e}")
            return values

    @staticmethod
    @log_call
    def get_hdf_output_options(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Optional[Any]]:
        """
        Get HDF output options configured in a HEC-RAS plan file.

        Alias for ``get_hdf_write_parameters()`` using output-control naming.
        """
        return RasPlan.get_hdf_write_parameters(
            plan_number_or_path,
            ras_object=ras_object
        )

    @staticmethod
    @log_call
    def set_hdf_write_parameters(
        plan_number_or_path: Union[str, Number, Path],
        write_warmup: Optional[bool] = None,
        write_time_slices: Optional[bool] = None,
        hdf_flush: Optional[bool] = None,
        compression: Optional[int] = None,
        chunk_size_mb: Optional[int] = None,
        spatial_parts: Optional[int] = None,
        use_max_rows: Optional[bool] = None,
        fixed_rows: Optional[int] = None,
        ras_object=None
    ) -> bool:
        """
        Set HEC-RAS HDF5 write parameters in a plan file.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            write_warmup: Write warmup time steps to output file.
            write_time_slices: Write time-sliced steps in addition to basic time steps.
            hdf_flush: Commit writes every time step for crash diagnostics.
            compression: Gzip/deflate compression level, 0 (off, no chunking) to 9.
            chunk_size_mb: Maximum chunk size in MB.
            spatial_parts: Number of spatial column groups.
            use_max_rows: Use maximum possible time rows per chunk.
            fixed_rows: Fixed number of time rows when ``use_max_rows`` is False.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.

        Returns:
            bool: True when the plan file was updated, False on error.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        if compression is not None and not 0 <= compression <= 9:
            raise ValueError("compression must be between 0 (off) and 9")
        if chunk_size_mb is not None and chunk_size_mb < 1:
            raise ValueError("chunk_size_mb must be >= 1")
        if spatial_parts is not None and spatial_parts < 1:
            raise ValueError("spatial_parts must be >= 1")
        if fixed_rows is not None and fixed_rows < 1:
            raise ValueError("fixed_rows must be >= 1")

        requested = {
            "write_warmup": write_warmup,
            "write_time_slices": write_time_slices,
            "hdf_flush": hdf_flush,
            "compression": compression,
            "chunk_size_mb": chunk_size_mb,
            "spatial_parts": spatial_parts,
            "use_max_rows": use_max_rows,
            "fixed_rows": fixed_rows,
        }
        requested = {
            key: value for key, value in requested.items()
            if value is not None
        }
        if not requested:
            logger.debug("No HDF write parameters requested")
            return True

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_number_or_path}")
            return False

        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()
            original_lines = list(lines)

            updated_keys = set()
            for i, line_key, _raw in _iter_plan_key_lines(lines):
                for api_key, plan_key in RasPlan.HDF_WRITE_PARAMETER_KEYS.items():
                    if line_key == plan_key and api_key in requested:
                        value = RasPlan._format_hdf_parameter_value(requested[api_key])
                        lines[i] = f"{plan_key}= {value} \n"
                        updated_keys.add(api_key)

            missing_keys = [key for key in requested if key not in updated_keys]
            if missing_keys:
                insert_index = RasPlan._find_hdf_insert_index(lines)
                new_lines = []
                for api_key in RasPlan.HDF_WRITE_PARAMETER_KEYS:
                    if api_key not in missing_keys:
                        continue
                    plan_key = RasPlan.HDF_WRITE_PARAMETER_KEYS[api_key]
                    value = RasPlan._format_hdf_parameter_value(requested[api_key])
                    new_lines.append(f"{plan_key}= {value} \n")
                RasPlan._terminate_line_before(lines, insert_index)
                lines[insert_index:insert_index] = new_lines

            if lines == original_lines:
                logger.debug("HDF write parameters already current in plan file: %s", plan_file_path.name)
                return True

            _write_ras_text(
                plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
            )

            if hasattr(ras_obj, "get_plan_entries"):
                ras_obj.plan_df = ras_obj.get_plan_entries()

            logger.info(f"Updated HDF write parameters in plan file: {plan_file_path.name}")
            return True

        except IOError as e:
            logger.error(f"Error updating HDF write parameters in {plan_file_path}: {e}")
            return False

    @staticmethod
    @log_call
    def set_hdf_output_options(
        plan_number_or_path: Union[str, Number, Path],
        write_warmup: Optional[bool] = None,
        write_time_slices: Optional[bool] = None,
        hdf_flush: Optional[bool] = None,
        compression: Optional[int] = None,
        chunk_size_mb: Optional[int] = None,
        spatial_parts: Optional[int] = None,
        use_max_rows: Optional[bool] = None,
        fixed_rows: Optional[int] = None,
        ras_object=None
    ) -> bool:
        """
        Set HDF output options in a HEC-RAS plan file.

        Alias for ``set_hdf_write_parameters()`` using output-control naming.
        """
        return RasPlan.set_hdf_write_parameters(
            plan_number_or_path,
            write_warmup=write_warmup,
            write_time_slices=write_time_slices,
            hdf_flush=hdf_flush,
            compression=compression,
            chunk_size_mb=chunk_size_mb,
            spatial_parts=spatial_parts,
            use_max_rows=use_max_rows,
            fixed_rows=fixed_rows,
            ras_object=ras_object
        )

    # HEC-RAS defaults when an "HDF ..." key is absent from the plan file. Source:
    # the HDF5 Write Parameters help text in Ras.exe 6.x ("A compression level of 1 is
    # the default ..."; "... the default value of 1MB") and plans saved by 5.0.7-6.6.
    HDF_COMPRESSION_DEFAULTS = {
        "level": 1,
        "chunk_size_mb": 1,
        "spatial_parts": 1,
        "use_max_rows": False,
        "fixed_rows": 1,
    }

    # Oldest plan "Program Version" (as written in the plan, e.g. 5.07 = 5.0.7) for
    # which the HDF-key set below is confirmed present in Ras.exe.
    HDF_COMPRESSION_MIN_PROGRAM_VERSION = 5.07

    @staticmethod
    @log_call
    def get_hdf_compression(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> Dict[str, Any]:
        """
        Get the HDF5 compression/chunking settings of a plan file.

        Returns a dict with the raw plan values (None when the key is absent) under
        ``level`` (``HDF Compression``; 0 = off, 1-9 = gzip level), ``chunk_size_mb``
        (``HDF Chunk Size``), ``spatial_parts`` (``HDF Spatial Parts``), ``use_max_rows``
        (``HDF Use Max Rows``) and ``fixed_rows`` (``HDF Fixed Rows``), plus:

        - ``effective``: the same five settings with HEC-RAS defaults filled in for
          absent keys (``HDF_COMPRESSION_DEFAULTS``);
        - ``enabled``: whether datasets will be gzip-compressed (effective level > 0).
          Per the Ras.exe help text, compression off writes contiguous (unchunked)
          datasets.
        """
        options = RasPlan.get_hdf_write_parameters(plan_number_or_path, ras_object=ras_object)
        raw = {
            "level": options.get("compression"),
            "chunk_size_mb": options.get("chunk_size_mb"),
            "spatial_parts": options.get("spatial_parts"),
            "use_max_rows": options.get("use_max_rows"),
            "fixed_rows": options.get("fixed_rows"),
        }
        effective = {
            key: RasPlan.HDF_COMPRESSION_DEFAULTS[key] if value is None else value
            for key, value in raw.items()
        }
        raw["effective"] = effective
        raw["enabled"] = bool(effective["level"])
        return raw

    @staticmethod
    @log_call
    def set_hdf_compression(
        plan_number_or_path: Union[str, Number, Path],
        level: int,
        chunk_size_mb: Optional[int] = None,
        ras_object=None
    ) -> bool:
        """
        Set the HDF5 gzip compression level (and optionally chunk size) in a plan file.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            level: ``HDF Compression`` value. 0 turns compression (and chunking) off;
                1-9 is the gzip/deflate level. HEC-RAS defaults to 1 because "higher
                compression levels only minimally reduce the file size while slowing
                the disk writes" (HDF5 Write Parameters help, Ras.exe 6.x).
            chunk_size_mb: Optional ``HDF Chunk Size`` (maximum chunk size in MB;
                HEC-RAS default 1).
            ras_object: Optional RAS project object. If None, uses global ``ras``.

        Returns:
            bool: True when the plan file was updated (or already current).

        Raises:
            ValueError: If ``level`` is not an integer 0-9 or ``chunk_size_mb`` < 1.

        Notes:
            The keys exist in HEC-RAS 5.0.7 through 7.0 (checked in Ras.exe). A warning is
            logged when the plan's ``Program Version`` is older than 5.07. ``plan_df``
            is refreshed after the write. The effect of these keys on a computed HDF
            (compression filter, chunk shape) was not confirmed in a HEC-RAS compute
            when this helper was written; check with ``HdfPlan.get_hdf_output_settings``.
        """
        if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 9:
            raise ValueError("level must be an integer 0 (off) to 9")
        if level > 1:
            logger.warning(
                "HDF compression level %s: HEC-RAS notes levels above 1 only minimally reduce "
                "file size while slowing disk writes", level
            )

        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if plan_file_path and Path(plan_file_path).exists():
            try:
                with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                    for line in file:
                        if line.startswith("Program Version="):
                            version = float(line.split("=", 1)[1].strip())
                            if version < RasPlan.HDF_COMPRESSION_MIN_PROGRAM_VERSION:
                                logger.warning(
                                    "Plan Program Version %s predates HDF compression keys "
                                    "verified for >= 5.0.7", version
                                )
                            break
            except (ValueError, OSError):
                pass

        return RasPlan.set_hdf_write_parameters(
            plan_number_or_path,
            compression=level,
            chunk_size_mb=chunk_size_mb,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def apply_hdf_output_profile(
        plan_number_or_path: Union[str, Number, Path],
        profile: str = "balanced",
        additional_variables: Optional[List[str]] = None,
        ras_object=None,
        *,
        target_ras_version: Optional[Union[str, float, Path]] = None,
    ) -> bool:
        """
        Apply a named HDF write-parameter profile and optional output variables.

        All requested labels and version gates are checked before any writes;
        see ``add_hdf_output_variable`` for normalization and physics limits.

        Args:
            plan_number_or_path: Plan number or path to the plan file.
            profile: One of ``balanced``, ``speed``, ``size``, or ``nas``.
            additional_variables: Optional additional HDF output variables to enable.
            ras_object (RasPrj, optional): Optional RAS project object. If None, uses global ``ras``.
            target_ras_version (str, float, or Path, optional): HEC-RAS version
                that will run the plan (``"7.0"``, ``"7.0.1"``, ``"70"``, or a
                versioned ``Ras.exe`` path). When given, it replaces the plan's
                declared Program Version for the version-limited labels in
                ``HDF_OUTPUT_VARIABLE_MIN_VERSIONS``. None (default) keeps the
                declared-version gate.

        Returns:
            bool: True when all requested updates succeeded.
        """
        profile_key = profile.lower()
        if profile_key not in RasPlan.HDF_OUTPUT_SETTING_PROFILES:
            valid = ", ".join(sorted(RasPlan.HDF_OUTPUT_SETTING_PROFILES))
            raise ValueError(f"Unknown HDF output profile '{profile}'. Valid profiles: {valid}")

        settings = RasPlan.HDF_OUTPUT_SETTING_PROFILES[profile_key]
        # Validate the entire request before changing either options or labels.
        additional_variables = [
            RasPlan._normalize_hdf_output_variable(v) for v in additional_variables or []
        ]
        if additional_variables:
            ras_obj = ras_object or ras
            ras_obj.check_initialized()
            plan_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
            if not plan_path or not plan_path.exists():
                return False
            try:
                lines = plan_path.read_text(encoding='utf-8', errors='replace').splitlines(True)
            except IOError as exc:
                logger.error("Error reading HDF output plan %s: %s", plan_path, exc)
                return False
            RasPlan._check_hdf_output_versions(
                additional_variables, lines, target_ras_version=target_ras_version
            )
        success = RasPlan.set_hdf_write_parameters(
            plan_number_or_path,
            ras_object=ras_object,
            **settings
        )

        for variable in additional_variables or []:
            success = (
                RasPlan.set_hdf_output_variable(
                    plan_number_or_path,
                    variable,
                    enabled=True,
                    ras_object=ras_object,
                    target_ras_version=target_ras_version,
                )
                and success
            )

        return success

    @staticmethod
    @log_call
    def use_optimal_hdf_settings(
        plan_number_or_path: Union[str, Number, Path],
        profile: str = "balanced",
        additional_variables: Optional[List[str]] = None,
        ras_object=None,
        *,
        target_ras_version: Optional[Union[str, float, Path]] = None,
    ) -> bool:
        """
        Apply ras-commander's recommended HDF write settings to a plan file.

        This is an alias for ``apply_hdf_output_profile()`` using the balanced
        profile by default. ``target_ras_version`` is passed through; see
        ``apply_hdf_output_profile()``.
        """
        return RasPlan.apply_hdf_output_profile(
            plan_number_or_path,
            profile=profile,
            additional_variables=additional_variables,
            ras_object=ras_object,
            target_ras_version=target_ras_version,
        )

    @staticmethod
    @log_call
    def set_hdf_output_variable(
        plan_number_or_path: Union[str, Number, Path],
        variable: str,
        enabled: bool = True,
        ras_object=None,
        *,
        target_ras_version: Optional[Union[str, float, Path]] = None,
        literal: bool = False,
    ) -> bool:
        """
        Enable or disable one additional HDF output variable in a plan file.

        Enabling follows ``add_hdf_output_variable`` label/version validation
        (including ``target_ras_version`` and the ``literal`` opt-in); disabling
        follows ``remove_hdf_output_variable`` legacy-token cleanup and ignores
        both.
        """
        if enabled:
            return RasPlan.add_hdf_output_variable(
                plan_number_or_path,
                variable,
                ras_object=ras_object,
                target_ras_version=target_ras_version,
                literal=literal,
            )
        return RasPlan.remove_hdf_output_variable(
            plan_number_or_path,
            variable,
            ras_object=ras_object
        )

    @staticmethod
    @log_call
    def enable_hdf_output_variable(
        plan_number_or_path: Union[str, Number, Path],
        variable_name: str,
        ras_object=None,
        *,
        target_ras_version: Optional[Union[str, float, Path]] = None,
    ) -> bool:
        """
        Enable one additional HDF output variable in a plan file.

        ``target_ras_version`` is passed through to ``add_hdf_output_variable``.
        """
        return RasPlan.add_hdf_output_variable(
            plan_number_or_path,
            variable_name,
            ras_object=ras_object,
            target_ras_version=target_ras_version,
        )

    @staticmethod
    @log_call
    def disable_hdf_output_variable(
        plan_number_or_path: Union[str, Number, Path],
        variable_name: str,
        ras_object=None
    ) -> bool:
        """
        Disable one additional HDF output variable in a plan file.
        """
        return RasPlan.remove_hdf_output_variable(
            plan_number_or_path,
            variable_name,
            ras_object=ras_object
        )

    @staticmethod
    @log_call
    def set_hdf_output_variables(
        plan_number_or_path: Union[str, Number, Path],
        variables: List[str],
        enabled: bool = True,
        ras_object=None,
        *,
        target_ras_version: Optional[Union[str, float, Path]] = None,
        literal: bool = False,
    ) -> bool:
        """
        Enable or disable multiple additional HDF output variables in a plan file.

        Enabling prevalidates all labels and version gates before any writes.
        Known short tokens normalize with a warning; unknown labels raise
        ValueError. Disabling also accepts literal legacy labels for cleanup.
        Enabling baseline ``Water Surface`` or ``Face Velocity`` is a no-op
        with an INFO message; it preserves any existing lines for those names.

        Version gate: the 14 HEC-RAS 7.0 secondary-flow labels are gated on the
        plan's declared ``Program Version`` by default. Shipped example plans
        declare 5.x/6.x even when HEC-RAS 7.0+ will run them, so pass
        ``target_ras_version`` (e.g. ``"7.0"``, ``"7.0.1"``, or a versioned
        ``Ras.exe`` path) to gate on the version that will actually run.
        Disabling ignores ``target_ras_version``.

        Literal names (opt-in): by default, short tokens such as
        ``Cell Invert Depth`` are rewritten as their full labels. Pass
        ``literal=True`` to write each name exactly as given. Each name must be
        a catalogue label or one of the short forms in
        ``HDF_OUTPUT_VARIABLE_SHORT_FORMS`` (``Cell Invert Depth``,
        ``Cell Flow Balance``, ``Face Tangential Velocity`` and
        ``Face Point (Node) Velocities``), which are the short forms found in
        the HEC-RAS 6.6 and 7.0 example plan
        ``BaldEagleCrkMulti2D/BaldEagleDamBrk.p06``. Any other name, and any
        name with leading or trailing whitespace (names are not trimmed),
        raises ValueError before any write. An existing line for the same label, in
        short or full form, is replaced at its position, so writing a plan's
        own names back leaves the file unchanged. Disabling ignores ``literal``.
        The version gate uses the full label a short form stands for. Writing
        a short name does not mean HEC-RAS will produce that output; the
        default full label is the safe choice unless an existing plan must be
        kept as is.

        Example:
            >>> RasPlan.set_hdf_output_variables(
            ...     "03", ["Cell Vorticity"], target_ras_version="7.0.1")
            >>> RasPlan.set_hdf_output_variables(
            ...     "06", ["Cell Invert Depth", "Face Flow"], literal=True)
        """
        if enabled:
            if literal:
                labels = [RasPlan._literal_hdf_output_variable(v)[1] for v in variables]
            else:
                variables = labels = [
                    RasPlan._normalize_hdf_output_variable(v) for v in variables
                ]
            if variables:
                ras_obj = ras_object or ras
                ras_obj.check_initialized()
                plan_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
                if not plan_path or not plan_path.exists():
                    return False
                try:
                    lines = plan_path.read_text(encoding='utf-8', errors='replace').splitlines(True)
                except IOError as exc:
                    logger.error("Error reading HDF output plan %s: %s", plan_path, exc)
                    return False
                RasPlan._check_hdf_output_versions(
                    labels, lines, target_ras_version=target_ras_version
                )
        success = True
        for variable in variables:
            success = (
                RasPlan.set_hdf_output_variable(
                    plan_number_or_path,
                    variable,
                    enabled=enabled,
                    ras_object=ras_object,
                    target_ras_version=target_ras_version if enabled else None,
                    literal=literal and enabled,
                )
                and success
            )
        return success

    @staticmethod
    @log_call
    def add_hdf_output_variable(
        plan_number_or_path: Union[str, Number, Path],
        variable: str,
        ras_object=None,
        *,
        target_ras_version: Optional[Union[str, float, Path]] = None,
        literal: bool = False,
    ) -> bool:
        """
        Add an HDF output variable to a HEC-RAS plan file.

        This enables additional output variables in the HDF results file, such as
        Face Flow, which is needed for discharge-weighted velocity calculations.

        Args:
            plan_number_or_path (Union[str, Number, Path]): The plan number or path to the plan file.
            variable (str): The variable name to add (e.g., "Face Flow", "Face Shear Stress").
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.
            target_ras_version (str, float, or Path, optional): HEC-RAS version
                that will run the plan (``"7.0"``, ``"7.0.1"``, ``"70"``, or a
                versioned ``Ras.exe`` path). When given, it replaces the plan's
                declared Program Version for the version-limited labels in
                ``HDF_OUTPUT_VARIABLE_MIN_VERSIONS``. None (default) keeps the
                declared-version gate.
            literal (bool): Opt-in, default False. Write ``variable`` exactly as
                given instead of normalizing it. Accepted names are catalogue
                labels and the short forms in ``HDF_OUTPUT_VARIABLE_SHORT_FORMS``,
                which were found in HEC-RAS example plan files; anything else
                raises ValueError before writing. Names are not trimmed: a name
                with leading or trailing whitespace raises ValueError. An
                existing line for the same label, in either form, is replaced
                at its position. Writing a
                short name does not mean HEC-RAS will produce that output; the
                default full label is the safe choice unless an existing plan
                must be kept as is.

        Returns:
            bool: True if added, already present, or an always-written default;
                False on error.

        Supported Variables:
            - "Face Flow" - Flow rate across each face (needed for discharge-weighted velocity)
            - "Face Shear Stress" - Shear stress at each face
            - "Face Cumulative Volume" - Cumulative volume through each face
            - "Cell Cumulative Precipitation Depth" - Cumulative precipitation per cell
            - "Cell Courant" - Courant number per cell

        Notes:
            Catalogue labels and the baseline result names ``Water Surface``
            and ``Face Velocity`` are accepted. Enabling either baseline name
            logs at INFO that it is always written for computed 2D results and
            leaves the plan unchanged, including any existing line for that
            name. Known legacy short tokens are
            normalized to full labels with a warning, including existing matching
            short-token records. Unknown labels raise ValueError before writing.
            The 14 spiral/curvature labels require a declared Program Version of
            7.0+ (unknown versions warn) unless ``target_ras_version`` names the
            version that will run, in which case that version is the gate.
            Required physics still controls output.
            See ``HDF_OUTPUT_VARIABLE_DATASETS`` for observed dataset basenames.
            ``Face Point (Node) Velocities*`` is retained with a warning: the
            6.6/7.0.1 pilot wrote no node data, and its working token is unresolved.

        Example:
            >>> # Enable Face Flow output before running a plan
            >>> RasPlan.add_hdf_output_variable('02', 'Face Flow')
            >>> RasCmdr.compute_plan('02')
        """
        logger = get_logger(__name__)
        if literal:
            variable, label = RasPlan._literal_hdf_output_variable(variable)
            RasPlan._warn_unresolved_node_velocity_label(label)
        else:
            variable = label = RasPlan._normalize_hdf_output_variable(variable)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_number_or_path}")
            return False

        if label in RasPlan.HDF_DEFAULT_OUTPUT_VARIABLES:
            logger.info(
                "Default 2D HDF result %r is always written for computed 2D results; "
                "leaving the plan unchanged", variable
            )
            return True

        try:
            # Read the file
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()

            RasPlan._check_hdf_output_versions(
                [label], lines, target_ras_version=target_ras_version
            )

            # Check only real plan keys; a Description block may contain an
            # illustrative HDF Additional Output Variable line. Any stored form
            # of the same label is replaced in place by the requested text.
            target_key = "HDF Additional Output Variable"
            target_line = f"{target_key}={variable}"
            matches = [
                i for i, key, raw_value in _iter_plan_key_lines(lines)
                if key == target_key
                and RasPlan._hdf_output_line_label(raw_value) == label
            ]
            if len(matches) == 1 and lines[matches[0]].strip() == target_line:
                logger.debug("HDF output variable %r already exists in plan", variable)
                return True

            # Reuse the Description-aware placement used for HDF write keys.
            insert_index = matches[0] if matches else RasPlan._find_hdf_insert_index(lines)
            if matches:
                lines = [line for i, line in enumerate(lines) if i not in matches]

            # Insert the new variable
            RasPlan._terminate_line_before(lines, insert_index)
            lines.insert(insert_index, f"{target_line}\n")

            # Write the updated content back to the file
            _write_ras_text(
                plan_file_path, "".join(lines), encoding="utf-8", errors="replace"
            )

            logger.info(f"Added HDF output variable '{variable}' to plan file: {plan_file_path.name}")
            return True

        except IOError as e:
            logger.error(f"Error adding HDF output variable to plan file {plan_file_path}: {e}")
            return False

    @staticmethod
    @log_call
    def get_hdf_output_variables(
        plan_number_or_path: Union[str, Number, Path],
        ras_object=None
    ) -> List[str]:
        """
        Get list of additional HDF output variables configured in a plan file.

        Args:
            plan_number_or_path (Union[str, Number, Path]): The plan number or path to the plan file.
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Returns:
            List[str]: List of variable names configured for HDF output.

        Example:
            >>> vars = RasPlan.get_hdf_output_variables('02')
            >>> print(vars)  # ['Face Flow', 'Face Shear Stress']
        """
        logger = get_logger(__name__)
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_number_or_path}")
            return []

        variables = []
        try:
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                for _, key, raw_value in _iter_plan_key_lines(file.readlines()):
                    if key == "HDF Additional Output Variable":
                        var_name = raw_value.strip()
                        variables.append(var_name)

            logger.debug("Found %d HDF output variables in plan", len(variables))
            return variables

        except IOError as e:
            logger.error(f"Error reading plan file {plan_file_path}: {e}")
            return []

    @staticmethod
    @log_call
    def get_plan_flow_type(plan_number: str, ras_object=None) -> str:
        """
        Get flow type for a plan from plan metadata (fast, no HDF required).

        Args:
            plan_number: Plan number (e.g., "01", "08")
            ras_object (RasPrj, optional): Optional RAS object instance

        Returns:
            str: 'Steady', 'Unsteady', or 'Unknown'

        Notes:
            - Uses plan file metadata (already parsed by ras-commander)
            - Deterministic: plans with unsteady_number are Unsteady, others are Steady
            - Does NOT require HDF file to exist
            - Much faster than HDF inspection (reads from memory)
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        try:
            plan_num = RasUtils.normalize_ras_number(plan_number)
            plan_row = ras_obj.plan_df[ras_obj.plan_df['plan_number'] == plan_num]

            if plan_row.empty:
                logger.debug(f"Plan {plan_num} not found in plan_df")
                return 'Unknown'

            # Use flow_type column if available (preferred)
            if 'flow_type' in plan_row.columns:
                flow_type = plan_row.iloc[0]['flow_type']
                if pd.notna(flow_type) and flow_type in {
                    'Steady', 'Unsteady', 'Quasi-Unsteady', 'Unknown'
                }:
                    logger.debug(f"Plan {plan_num}: {flow_type} (from plan_df)")
                    return flow_type

            if 'unsteady_number' not in plan_row.columns:
                logger.debug(
                    "plan_df missing unsteady_number column for plan %s",
                    plan_num,
                )
            flow_type = RasPrj._classify_plan_flow(plan_row.iloc[0])
            logger.debug(f"Plan {plan_num}: {flow_type} (from flow references)")
            return flow_type

        except Exception:
            logger.debug("Could not determine flow type for plan %s", plan_number, exc_info=True)
            return 'Unknown'

    @staticmethod
    @log_call
    def is_plan_steady_state(plan_number: str, ras_object=None) -> bool:
        """
        Check if a plan is steady state.

        Args:
            plan_number: Plan number (e.g., "01", "08")
            ras_object (RasPrj, optional): Optional RAS object instance

        Returns:
            bool: True if steady state, False otherwise
        """
        flow_type = RasPlan.get_plan_flow_type(plan_number, ras_object)
        return flow_type == 'Steady'

    @staticmethod
    @log_call
    def remove_hdf_output_variable(
        plan_number_or_path: Union[str, Number, Path],
        variable: str,
        ras_object=None
    ) -> bool:
        """
        Remove an HDF output variable from a HEC-RAS plan file.

        Known short aliases and short forms found in plan files
        (``HDF_OUTPUT_VARIABLE_SHORT_FORMS``), and their full labels, remove
        either stored form. Unknown literal labels remain removable without
        catalogue/version checks.

        Args:
            plan_number_or_path (Union[str, Number, Path]): The plan number or path to the plan file.
            variable (str): The variable name to remove.
            ras_object (Optional[RasPrj]): The RAS project object. If None, uses the global 'ras' object.

        Returns:
            bool: True if variable was removed, False if not found or on error.

        Example:
            >>> RasPlan.remove_hdf_output_variable('02', 'Face Flow')
        """
        logger = get_logger(__name__)
        # Cleanup must remain possible for unknown/obsolete literal tokens.
        variable = RasPlan.HDF_OUTPUT_VARIABLE_SHORT_FORMS.get(
            variable, RasPlan.HDF_OUTPUT_VARIABLE_ALIASES.get(variable, variable)
        )
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        plan_file_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_obj)
        if not plan_file_path or not plan_file_path.exists():
            logger.error(f"Plan file not found: {plan_number_or_path}")
            return False

        try:
            # Read the file
            with open(plan_file_path, 'r', encoding='utf-8', errors='replace') as file:
                lines = file.readlines()

            # Do not alter matching text inside a Description block.
            target_key = "HDF Additional Output Variable"
            remove_indices = {
                i for i, key, raw_value in _iter_plan_key_lines(lines)
                if key == target_key
                and RasPlan._hdf_output_line_label(raw_value) == variable
            }
            removed = bool(remove_indices)
            new_lines = [line for i, line in enumerate(lines) if i not in remove_indices]

            if not removed:
                logger.debug("HDF output variable %r not found in plan", variable)
                return False

            # Write the updated content back to the file
            _write_ras_text(
                plan_file_path, "".join(new_lines), encoding="utf-8", errors="replace"
            )

            logger.info(
                "Removed HDF output variable %r from plan file: %s",
                variable,
                plan_file_path.name,
            )
            return True

        except IOError as e:
            logger.error(f"Error removing HDF output variable from plan file {plan_file_path}: {e}")
            return False

    # -------------------------------------------------------------------------
    # Delete and Renumber Operations
    # NOTE: These methods are awaiting maintainer review and testing before release
    # -------------------------------------------------------------------------

    # -------------------------------------------------------------------------
    # Private helpers for deduplication
    # -------------------------------------------------------------------------

    @staticmethod
    def _get_component_path(
        component_number: Union[str, Number],
        df_attr: str,
        number_column: str,
        prj_entry_type: str,
        file_prefix: str,
        ras_object=None,
    ) -> Optional[Path]:
        """
        Generic path resolution helper for flow, unsteady, and geometry components.

        Resolves a component number to its full filesystem path by looking up the
        component DataFrame on the ras object.

        Parameters:
            component_number: The component number (e.g., '01', 1)
            df_attr: Name of the DataFrame attribute on ras_obj (e.g., 'flow_df')
            number_column: Column name for the number (e.g., 'flow_number')
            prj_entry_type: PRJ entry type for get_prj_entries() (e.g., 'Flow')
            file_prefix: File prefix letter (e.g., 'f', 'u', 'g')
            ras_object (RasPrj, optional): Optional RAS object instance.

        Returns:
            Optional[Path]: Full path if found, None otherwise.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        component_number = RasUtils.normalize_ras_number(component_number)

        # Refresh the relevant DataFrame
        setattr(ras_obj, df_attr, ras_obj.get_prj_entries(prj_entry_type))
        df = getattr(ras_obj, df_attr)

        matching = df[df[number_column] == component_number]
        if not matching.empty:
            full_path = matching['full_path'].iloc[0]
            if full_path:
                return Path(full_path)
            # No fallback here - callers (e.g., get_geom_path) add their own if needed
            return None
        else:
            return None

    @staticmethod
    def _clone_component(
        template_number: Union[str, Number],
        component_type: str,
        file_prefix: str,
        df_attr: str,
        number_column: str,
        new_title: Optional[str] = None,
        title_keyword: str = 'Flow Title',
        copy_hdf: bool = False,
        ras_object=None,
    ) -> str:
        """
        Generic clone helper for unsteady, steady, and geometry components.

        Clones a component file, optionally updates its title, optionally copies
        the companion HDF file, updates the PRJ file, and refreshes DataFrames.

        Parameters:
            template_number: Number of the template to clone (e.g., '01')
            component_type: PRJ entry type (e.g., 'Flow', 'Unsteady', 'Geom')
            file_prefix: File prefix letter (e.g., 'f', 'u', 'g')
            df_attr: DataFrame attribute name (e.g., 'flow_df')
            number_column: Column for the component number (e.g., 'flow_number')
            new_title: Optional new title (max 32 chars). None keeps original.
            title_keyword: Keyword in file for title line (e.g., 'Flow Title')
            copy_hdf: Whether to copy the companion .hdf file.
            ras_object (RasPrj, optional): Optional RAS object instance.

        Returns:
            str: The new component number.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        template_number = RasUtils.normalize_ras_number(template_number)

        # Validate new_title length if provided
        if new_title is not None and len(new_title) > 32:
            raise ValueError(
                f"{title_keyword} must be 32 characters or less. "
                f"Got {len(new_title)} characters: '{new_title}'"
            )

        ensure_project_available(ras_obj.prj_file)  # before any file changes

        # Refresh the relevant DataFrame
        setattr(ras_obj, df_attr, ras_obj.get_prj_entries(component_type))
        df = getattr(ras_obj, df_attr)

        new_num = RasPlan.get_next_number(df[number_column])
        template_path = ras_obj.project_folder / f"{ras_obj.project_name}.{file_prefix}{template_number}"
        new_path = ras_obj.project_folder / f"{ras_obj.project_name}.{file_prefix}{new_num}"

        def update_title(lines):
            """Update title line in cloned file."""
            title_pattern = re.compile(rf'^{re.escape(title_keyword)}=(.*)$', re.IGNORECASE)
            for i, line in enumerate(lines):
                if title_pattern.match(line.strip()):
                    lines[i] = f"{title_keyword}={new_title[:32]}\n"
                    break
            return lines

        # Clone the file (with optional title update)
        if new_title is not None:
            RasUtils.clone_file(template_path, new_path, update_title)
        else:
            RasUtils.clone_file(template_path, new_path)

        # Copy companion HDF if requested
        if copy_hdf:
            template_hdf = ras_obj.project_folder / f"{ras_obj.project_name}.{file_prefix}{template_number}.hdf"
            new_hdf = ras_obj.project_folder / f"{ras_obj.project_name}.{file_prefix}{new_num}.hdf"
            if template_hdf.is_file():
                if file_prefix == 'g':
                    RasUtils.clone_file(template_hdf, new_hdf)
                else:
                    shutil.copy(template_hdf, new_hdf)

        # Update .prj file
        RasUtils.update_project_file(ras_obj.prj_file, component_type, new_num, ras_object=ras_obj)

        # Re-initialize and refresh DataFrames
        ras_obj.initialize(
            ras_obj.project_folder,
            ras_obj.ras_exe_path,
            suppress_logging=getattr(ras_obj, "suppress_logging", True),
            prj_file=_matching_copied_prj_file(
                ras_obj.project_folder, ras_obj.prj_file
            ),
            load_results_summary=getattr(
                ras_obj, "load_results_summary", True
            ),
            load_hdf_metadata=getattr(ras_obj, "load_hdf_metadata", True),
        )
        ras_obj.plan_df = ras_obj.get_plan_entries()
        ras_obj.geom_df = ras_obj.get_geom_entries()
        ras_obj.flow_df = ras_obj.get_flow_entries()
        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()

        return new_num

    @staticmethod
    def _delete_component(
        component_number: Union[str, Number],
        component_type: str,
        file_prefix: str,
        df_attr: str,
        number_column: str,
        associated_suffixes: List[str],
        reference_check_fn=None,
        force: bool = False,
        permanent_delete: bool = False,
        ras_object=None,
    ) -> Optional[Path]:
        """
        Generic delete helper for geometry, unsteady, and steady components.

        Verifies the component exists, optionally checks for referencing plans,
        removes the component files (backing up or permanently deleting),
        removes the PRJ entry, and refreshes all DataFrames.

        Parameters:
            component_number: Number to delete (e.g., '06')
            component_type: PRJ entry type (e.g., 'Geom', 'Unsteady', 'Flow')
            file_prefix: File prefix letter (e.g., 'g', 'u', 'f')
            df_attr: DataFrame attribute name (e.g., 'geom_df')
            number_column: Column for the component number (e.g., 'geom_number')
            associated_suffixes: List of file suffixes to delete (e.g., ['.hdf', ''] where
                '' means the base file itself). Each suffix is appended to
                "{project_name}.{prefix}{number}".
            reference_check_fn: Optional callable(ras_obj, number) -> pd.DataFrame.
                If it returns a non-empty DataFrame, deletion is blocked unless force=True.
            force: If True, skip reference checks.
            permanent_delete: If True, permanently delete files. If False (default),
                move files to {project_folder}/Backup/{timestamp}_{label}/.
            ras_object (RasPrj, optional): Optional RAS object instance.

        Returns:
            Optional[Path]: Path to backup folder if files were backed up, None if
                permanently deleted or no files existed.

        Raises:
            ValueError: If component doesn't exist or is referenced and force=False.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        component_number = RasUtils.normalize_ras_number(component_number)

        ensure_project_available(ras_obj.prj_file)  # before any file changes

        # Refresh and verify existence
        if component_type in ('Flow', 'Unsteady', 'Geom'):
            if component_type == 'Geom':
                ras_obj.geom_df = ras_obj.get_geom_entries()
            elif component_type == 'Unsteady':
                ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
            elif component_type == 'Flow':
                ras_obj.flow_df = ras_obj.get_flow_entries()

        df = getattr(ras_obj, df_attr)
        if component_number not in df[number_column].values:
            raise ValueError(f"{component_type} {component_number} does not exist in the project")

        # Check for referencing plans
        if not force and reference_check_fn is not None:
            referencing = reference_check_fn(ras_obj, component_number)
            if not referencing.empty:
                plan_nums = referencing['plan_number'].tolist()
                raise ValueError(
                    f"Cannot delete {component_type.lower()} {component_number}: "
                    f"referenced by plan(s) {plan_nums}. Use force=True to delete anyway."
                )

        # Build list of files to remove
        base = ras_obj.project_folder / f"{ras_obj.project_name}"
        files_to_remove = [
            Path(f"{base}.{file_prefix}{component_number}{suffix}")
            for suffix in associated_suffixes
        ]

        if permanent_delete:
            backup_dir = None
            for file_path in files_to_remove:
                if file_path.exists():
                    file_path.unlink()
                    logger.debug(f"Permanently deleted {file_path.name}")
        else:
            label = f"deleted_{file_prefix}{component_number}"
            backup_dir = RasUtils.backup_files(
                files_to_remove, ras_obj.project_folder, label
            )

        # Remove from .prj
        RasUtils.remove_prj_entry(ras_obj.prj_file, component_type, component_number, ras_object=ras_obj)

        # Refresh all DataFrames
        RasPlan._refresh_all_dataframes(ras_obj)

        return backup_dir

    @staticmethod
    def _renumber_component(
        old_number: Union[str, Number],
        new_number: Union[str, Number],
        component_type: str,
        file_prefix: str,
        df_attr: str,
        number_column: str,
        companion_extensions: List[str],
        plan_ref_key: str,
        plan_ref_column: str,
        plan_ref_filter_fn=None,
        ras_object=None,
    ) -> str:
        """
        Generic renumber helper for geometry, unsteady, and steady components.

        Renames files, updates the PRJ entry, and updates all plan files that
        reference this component.

        Parameters:
            old_number: Current component number (e.g., '06')
            new_number: New component number (e.g., '02')
            component_type: PRJ entry type (e.g., 'Geom', 'Unsteady', 'Flow')
            file_prefix: File prefix letter (e.g., 'g', 'u', 'f')
            df_attr: DataFrame attribute name (e.g., 'geom_df')
            number_column: Column for the component number (e.g., 'geom_number')
            companion_extensions: Additional file extensions to rename (e.g., ['.hdf'] for .g01.hdf).
                The base file (no extension) is always included.
            plan_ref_key: Key in plan files to update (e.g., 'Geom File', 'Flow File')
            plan_ref_column: Column in plan_df to match against old_number
                (e.g., 'Geom File', 'unsteady_number', 'Flow File')
            plan_ref_filter_fn: Optional callable(row) -> bool for additional filtering
                of which plan rows should be updated. If None, all matching rows are updated.
            ras_object (RasPrj, optional): Optional RAS object instance.

        Returns:
            str: The new component number.

        Raises:
            ValueError: If old doesn't exist or new already exists.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        old_number = RasUtils.normalize_ras_number(old_number)
        new_number = RasUtils.normalize_ras_number(new_number)

        ensure_project_available(ras_obj.prj_file)  # before any file changes

        # Refresh and verify
        if component_type == 'Geom':
            ras_obj.geom_df = ras_obj.get_geom_entries()
        elif component_type == 'Unsteady':
            ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
        elif component_type == 'Flow':
            ras_obj.flow_df = ras_obj.get_flow_entries()

        df = getattr(ras_obj, df_attr)
        if old_number not in df[number_column].values:
            raise ValueError(f"{component_type} {old_number} does not exist in the project")
        if new_number in df[number_column].values:
            raise ValueError(f"{component_type} {new_number} already exists in the project")

        # Rename files: base file + companion extensions
        base = ras_obj.project_folder / f"{ras_obj.project_name}"
        rename_pairs = [
            (Path(f"{base}.{file_prefix}{old_number}"), Path(f"{base}.{file_prefix}{new_number}")),
        ]
        for ext in companion_extensions:
            rename_pairs.append(
                (Path(f"{base}.{file_prefix}{old_number}{ext}"), Path(f"{base}.{file_prefix}{new_number}{ext}"))
            )

        for old_path, new_path in rename_pairs:
            if old_path.exists():
                release_native_sessions(old_path, new_path)
                old_path.rename(new_path)
                logger.debug(f"Renamed {old_path.name} -> {new_path.name}")

        # Update .prj entry
        RasUtils.rename_prj_entry(ras_obj.prj_file, component_type, old_number, new_number, ras_object=ras_obj)

        # Update plan files that reference this component
        ras_obj.plan_df = ras_obj.get_plan_entries()
        for _, row in ras_obj.plan_df.iterrows():
            should_update = (row.get(plan_ref_column) == old_number)
            if should_update and plan_ref_filter_fn is not None:
                should_update = plan_ref_filter_fn(row)
            if should_update:
                plan_path = Path(row['full_path'])
                if plan_path.exists():
                    RasPlan._update_plan_file_reference(
                        plan_path, plan_ref_key, f'{file_prefix}{old_number}', f'{file_prefix}{new_number}'
                    )

        # Refresh all DataFrames
        RasPlan._refresh_all_dataframes(ras_obj)
        return new_number

    # -------------------------------------------------------------------------
    # Private helpers (original)
    # -------------------------------------------------------------------------

    @staticmethod
    def _refresh_all_dataframes(ras_obj) -> None:
        """
        Refresh all project DataFrames after structural changes.

        Refreshes plan_df, geom_df, flow_df, unsteady_df, and boundaries_df
        to ensure all state is current after delete/renumber operations.

        This matches the clone_* pattern but without the heavy initialize() call.
        """
        ras_obj.plan_df = ras_obj.get_plan_entries()
        ras_obj.geom_df = ras_obj.get_geom_entries()
        ras_obj.flow_df = ras_obj.get_flow_entries()
        ras_obj.unsteady_df = ras_obj.get_unsteady_entries()
        ras_obj.boundaries_df = ras_obj.get_boundary_conditions()

    @staticmethod
    def _update_plan_file_reference(plan_path: Path, key: str, old_value: str, new_value: str) -> bool:
        """
        Update a key=value reference inside a plan file.

        Parameters:
        plan_path (Path): Path to the .pXX file
        key (str): Key to find (e.g., 'Geom File', 'Flow File')
        old_value (str): Current value (e.g., 'g06')
        new_value (str): New value (e.g., 'g02')

        Returns:
        bool: True if file was modified, False if key/value not found.
        """
        try:
            with open(plan_path, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            target = f"{key}={old_value}"
            replacement = f"{key}={new_value}"
            modified = False

            for i, line in enumerate(lines):
                if line.strip() == target:
                    lines[i] = replacement + '\n'
                    modified = True
                    break

            if modified:
                _write_ras_text(
                    plan_path, "".join(lines), encoding="utf-8", errors="replace"
                )
                logger.debug(
                    "Updated %s from %s to %s in %s",
                    key,
                    old_value,
                    new_value,
                    plan_path.name,
                )

            return modified
        except Exception as e:
            logger.error(f"Error updating reference in {plan_path}: {e}")
            return False

    # -------------------------------------------------------------------------
    # Delete and Renumber operations
    # -------------------------------------------------------------------------

    @staticmethod
    @log_call
    def delete_plan(plan_number: Union[str, Number], permanent_delete: bool = False, ras_object=None) -> None:
        """
        Delete a plan and its associated files from the project.

        By default, moves the .pXX file and any associated .pXX.hdf, .pXX.computeMsgs.txt,
        and .pXX.comp_msgs.txt files to a timestamped Backup folder, then removes the
        entry from the .prj file.

        Parameters:
        plan_number (Union[str, Number]): Plan number to delete (e.g., '05', 5)
        permanent_delete (bool): If True, permanently delete files. If False (default),
            move files to {project_folder}/Backup/{timestamp}_deleted_p{number}/.
        ras_object (RasPrj, optional): Specific RAS object to use. If None, uses the global ras instance.

        Raises:
        ValueError: If the plan doesn't exist.

        Note:
        If deleting the Current Plan, a warning is logged but deletion proceeds.
        HEC-RAS will open without errors, but no plan will be active.

        Example:
        >>> RasPlan.delete_plan("05")  # Backs up to Backup/ folder
        >>> RasPlan.delete_plan("05", permanent_delete=True)  # Permanently deletes
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        plan_number = RasUtils.normalize_ras_number(plan_number)

        ensure_project_available(ras_obj.prj_file)  # before any file changes

        # Verify plan exists
        ras_obj.plan_df = ras_obj.get_plan_entries()
        if plan_number not in ras_obj.plan_df['plan_number'].values:
            raise ValueError(f"Plan {plan_number} does not exist in the project")

        # Check if this is the current plan - warn but allow deletion
        with open(ras_obj.prj_file, 'r', encoding='utf-8', errors='replace') as f:
            prj_content = f.read()
        if f"Current Plan=p{plan_number}" in prj_content:
            logger.warning(
                f"Deleting Current Plan {plan_number}. HEC-RAS will open without errors, "
                f"but no plan will be active until a new Current Plan is set."
            )

        # Build list of files to remove
        base = ras_obj.project_folder / f"{ras_obj.project_name}.p{plan_number}"
        files_to_remove = [
            base,
            Path(str(base) + '.hdf'),
            Path(str(base) + '.computeMsgs.txt'),
            Path(str(base) + '.comp_msgs.txt'),
        ]

        if permanent_delete:
            for f in files_to_remove:
                if f.exists():
                    f.unlink()
                    logger.debug(f"Permanently deleted {f.name}")
        else:
            label = f"deleted_p{plan_number}"
            RasUtils.backup_files(files_to_remove, ras_obj.project_folder, label)

        # Remove from .prj
        RasUtils.remove_prj_entry(ras_obj.prj_file, 'Plan', plan_number, ras_object=ras_obj)

        # Remove Current Plan line if it references this plan
        with open(ras_obj.prj_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        new_lines = [line for line in lines if line.strip() != f"Current Plan=p{plan_number}"]
        if len(new_lines) < len(lines):
            _write_ras_text(
                ras_obj.prj_file, "".join(new_lines), encoding="utf-8", errors="replace"
            )
            logger.debug("Removed Current Plan=p%s line from .prj", plan_number)

        # Refresh all DataFrames
        RasPlan._refresh_all_dataframes(ras_obj)

    @staticmethod
    @log_call
    def renumber_plan(old_number: Union[str, Number], new_number: Union[str, Number], ras_object=None) -> str:
        """
        Renumber a plan file and update all project references.

        Renames the .pXX file and associated files (.hdf, .computeMsgs.txt, .comp_msgs.txt),
        updates the .prj file entry, and updates Current Plan if applicable.

        Parameters:
        old_number (Union[str, Number]): Current plan number (e.g., '05', 5)
        new_number (Union[str, Number]): New plan number (e.g., '02', 2)
        ras_object (RasPrj, optional): Specific RAS object to use.

        Returns:
        str: The new plan number.

        Raises:
        ValueError: If old plan doesn't exist or new plan number already exists.

        Example:
        >>> RasPlan.renumber_plan("13", "01")
        '01'
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()
        old_number = RasUtils.normalize_ras_number(old_number)
        new_number = RasUtils.normalize_ras_number(new_number)

        ensure_project_available(ras_obj.prj_file)  # before any file changes

        # Verify old exists, new doesn't
        ras_obj.plan_df = ras_obj.get_plan_entries()
        if old_number not in ras_obj.plan_df['plan_number'].values:
            raise ValueError(f"Plan {old_number} does not exist in the project")
        if new_number in ras_obj.plan_df['plan_number'].values:
            raise ValueError(f"Plan {new_number} already exists in the project")

        # Build rename pairs
        base_old = ras_obj.project_folder / f"{ras_obj.project_name}.p{old_number}"
        base_new = ras_obj.project_folder / f"{ras_obj.project_name}.p{new_number}"
        rename_pairs = [
            (base_old, base_new),
            (Path(str(base_old) + '.hdf'), Path(str(base_new) + '.hdf')),
            (Path(str(base_old) + '.computeMsgs.txt'), Path(str(base_new) + '.computeMsgs.txt')),
            (Path(str(base_old) + '.comp_msgs.txt'), Path(str(base_new) + '.comp_msgs.txt')),
        ]

        for old_path, new_path in rename_pairs:
            if old_path.exists():
                release_native_sessions(old_path, new_path)
                old_path.rename(new_path)
                logger.debug(f"Renamed {old_path.name} -> {new_path.name}")

        # Update .prj entry
        RasUtils.rename_prj_entry(ras_obj.prj_file, 'Plan', old_number, new_number, ras_object=ras_obj)

        # Update Current Plan if it references the old number
        with open(ras_obj.prj_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        for i, line in enumerate(lines):
            if line.strip() == f"Current Plan=p{old_number}":
                lines[i] = f"Current Plan=p{new_number}\n"
                _write_ras_text(
                    ras_obj.prj_file, "".join(lines), encoding="utf-8", errors="replace"
                )
                logger.debug("Updated Current Plan from p%s to p%s", old_number, new_number)
                break

        # Refresh all DataFrames
        RasPlan._refresh_all_dataframes(ras_obj)
        return new_number

    @staticmethod
    @log_call
    def delete_geom(geom_number: Union[str, Number], force: bool = False, permanent_delete: bool = False, ras_object=None) -> None:
        """
        Delete a geometry file and its associated files from the project.

        By default, moves the .gXX, .gXX.hdf, and .cXX files to a timestamped Backup
        folder, then removes the entry from the .prj file.

        Parameters:
        geom_number (Union[str, Number]): Geometry number to delete (e.g., '06', 6)
        force (bool): If True, allow deletion even if plans reference this geometry. Default False.
        permanent_delete (bool): If True, permanently delete files. If False (default),
            move files to {project_folder}/Backup/{timestamp}_deleted_g{number}/.
        ras_object (RasPrj, optional): Specific RAS object to use.

        Raises:
        ValueError: If the geometry doesn't exist, or if plans reference it and force=False.

        Example:
        >>> RasPlan.delete_geom("06")  # Backs up to Backup/ folder
        >>> RasPlan.delete_geom("06", force=True, permanent_delete=True)  # Permanently deletes
        """
        def _geom_ref_check(ras_obj, number):
            ras_obj.plan_df = ras_obj.get_plan_entries()
            return ras_obj.plan_df[ras_obj.plan_df['Geom File'] == number]

        backup_dir = RasPlan._delete_component(
            component_number=geom_number,
            component_type='Geom',
            file_prefix='g',
            df_attr='geom_df',
            number_column='geom_number',
            associated_suffixes=['', '.hdf'],
            reference_check_fn=_geom_ref_check,
            force=force,
            permanent_delete=permanent_delete,
            ras_object=ras_object,
        )
        # Also handle .cXX preprocessor file
        ras_obj = ras_object or ras
        number = RasUtils.normalize_ras_number(geom_number)
        c_file = ras_obj.project_folder / f"{ras_obj.project_name}.c{number}"
        if c_file.exists():
            if permanent_delete:
                c_file.unlink()
                logger.debug(f"Permanently deleted {c_file.name}")
            elif backup_dir:
                shutil.move(str(c_file), str(backup_dir / c_file.name))
                logger.debug(f"Backed up {c_file.name} to {backup_dir}")
            else:
                label = f"deleted_g{number}"
                RasUtils.backup_files([c_file], ras_obj.project_folder, label)

    @staticmethod
    @log_call
    def renumber_geom(old_number: Union[str, Number], new_number: Union[str, Number], ras_object=None) -> str:
        """
        Renumber a geometry file and update all project references.

        Renames .gXX, .gXX.hdf, and .cXX files, updates the .prj file, and updates
        all plan files that reference this geometry.

        Parameters:
        old_number (Union[str, Number]): Current geometry number (e.g., '06', 6)
        new_number (Union[str, Number]): New geometry number (e.g., '02', 2)
        ras_object (RasPrj, optional): Specific RAS object to use.

        Returns:
        str: The new geometry number.

        Raises:
        ValueError: If old geometry doesn't exist or new number already exists.

        Example:
        >>> RasPlan.renumber_geom("06", "02")
        '02'
        """
        result = RasPlan._renumber_component(
            old_number=old_number,
            new_number=new_number,
            component_type='Geom',
            file_prefix='g',
            df_attr='geom_df',
            number_column='geom_number',
            companion_extensions=['.hdf'],
            plan_ref_key='Geom File',
            plan_ref_column='Geom File',
            ras_object=ras_object,
        )
        # Also rename the .cXX preprocessor file
        ras_obj = ras_object or ras
        old_num = RasUtils.normalize_ras_number(old_number)
        new_num = RasUtils.normalize_ras_number(new_number)
        base = ras_obj.project_folder / f"{ras_obj.project_name}"
        c_old = Path(f"{base}.c{old_num}")
        c_new = Path(f"{base}.c{new_num}")
        if c_old.exists():
            c_old.rename(c_new)
            logger.debug("Renamed %s -> %s", c_old.name, c_new.name)
        return result

    @staticmethod
    @log_call
    def delete_unsteady(unsteady_number: Union[str, Number], force: bool = False, permanent_delete: bool = False, ras_object=None) -> None:
        """
        Delete an unsteady flow file from the project.

        By default, moves the .uXX file and its .hdf companion to a timestamped Backup
        folder, then removes the entry from the .prj file.

        Parameters:
        unsteady_number (Union[str, Number]): Unsteady number to delete (e.g., '07', 7)
        force (bool): If True, allow deletion even if plans reference it. Default False.
        permanent_delete (bool): If True, permanently delete files. If False (default),
            move files to {project_folder}/Backup/{timestamp}_deleted_u{number}/.
        ras_object (RasPrj, optional): Specific RAS object to use.

        Raises:
        ValueError: If the unsteady file doesn't exist, or if plans reference it and force=False.

        Example:
        >>> RasPlan.delete_unsteady("07")  # Backs up to Backup/ folder
        >>> RasPlan.delete_unsteady("07", permanent_delete=True)  # Permanently deletes
        """
        def _unsteady_ref_check(ras_obj, number):
            ras_obj.plan_df = ras_obj.get_plan_entries()
            return ras_obj.plan_df[ras_obj.plan_df['unsteady_number'] == number]

        RasPlan._delete_component(
            component_number=unsteady_number,
            component_type='Unsteady',
            file_prefix='u',
            df_attr='unsteady_df',
            number_column='unsteady_number',
            associated_suffixes=['', '.hdf'],
            reference_check_fn=_unsteady_ref_check,
            force=force,
            permanent_delete=permanent_delete,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def renumber_unsteady(old_number: Union[str, Number], new_number: Union[str, Number], ras_object=None) -> str:
        """
        Renumber an unsteady flow file and update all project references.

        Renames .uXX and .uXX.hdf files, updates the .prj file, and updates
        all plan files that reference this unsteady flow.

        Parameters:
        old_number (Union[str, Number]): Current unsteady number (e.g., '07', 7)
        new_number (Union[str, Number]): New unsteady number (e.g., '02', 2)
        ras_object (RasPrj, optional): Specific RAS object to use.

        Returns:
        str: The new unsteady number.

        Raises:
        ValueError: If old unsteady doesn't exist or new number already exists.

        Example:
        >>> RasPlan.renumber_unsteady("07", "02")
        '02'
        """
        return RasPlan._renumber_component(
            old_number=old_number,
            new_number=new_number,
            component_type='Unsteady',
            file_prefix='u',
            df_attr='unsteady_df',
            number_column='unsteady_number',
            companion_extensions=['.hdf'],
            plan_ref_key='Flow File',
            plan_ref_column='unsteady_number',
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def delete_steady(flow_number: Union[str, Number], force: bool = False, permanent_delete: bool = False, ras_object=None) -> None:
        """
        Delete a steady flow file from the project.

        By default, moves the .fXX file to a timestamped Backup folder, then removes
        the entry from the .prj file.

        Parameters:
        flow_number (Union[str, Number]): Flow number to delete (e.g., '01', 1)
        force (bool): If True, allow deletion even if plans reference it. Default False.
        permanent_delete (bool): If True, permanently delete files. If False (default),
            move files to {project_folder}/Backup/{timestamp}_deleted_f{number}/.
        ras_object (RasPrj, optional): Specific RAS object to use.

        Raises:
        ValueError: If the flow file doesn't exist, or if plans reference it and force=False.

        Example:
        >>> RasPlan.delete_steady("01")  # Backs up to Backup/ folder
        >>> RasPlan.delete_steady("01", permanent_delete=True)  # Permanently deletes
        """
        def _steady_ref_check(ras_obj, number):
            ras_obj.plan_df = ras_obj.get_plan_entries()
            return ras_obj.plan_df[
                (ras_obj.plan_df['unsteady_number'].isna()) &
                (ras_obj.plan_df['Flow File'] == number)
            ]

        RasPlan._delete_component(
            component_number=flow_number,
            component_type='Flow',
            file_prefix='f',
            df_attr='flow_df',
            number_column='flow_number',
            associated_suffixes=[''],
            reference_check_fn=_steady_ref_check,
            force=force,
            permanent_delete=permanent_delete,
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def renumber_steady(old_number: Union[str, Number], new_number: Union[str, Number], ras_object=None) -> str:
        """
        Renumber a steady flow file and update all project references.

        Renames the .fXX file, updates the .prj file, and updates all plan files
        that reference this steady flow.

        Parameters:
        old_number (Union[str, Number]): Current flow number (e.g., '01', 1)
        new_number (Union[str, Number]): New flow number (e.g., '02', 2)
        ras_object (RasPrj, optional): Specific RAS object to use.

        Returns:
        str: The new flow number.

        Raises:
        ValueError: If old flow doesn't exist or new number already exists.

        Example:
        >>> RasPlan.renumber_steady("01", "02")
        '02'
        """
        return RasPlan._renumber_component(
            old_number=old_number,
            new_number=new_number,
            component_type='Flow',
            file_prefix='f',
            df_attr='flow_df',
            number_column='flow_number',
            companion_extensions=[],
            plan_ref_key='Flow File',
            plan_ref_column='Flow File',
            plan_ref_filter_fn=lambda row: pd.isna(row.get('unsteady_number')),
            ras_object=ras_object,
        )

    @staticmethod
    @log_call
    def create_plan_variants(
        base_plan: Union[str, Number],
        variants: pd.DataFrame,
        naming_template: str = "{variant_name}",
        ras_object=None
    ) -> pd.DataFrame:
        """
        Create multiple plan variants from a base plan driven by a DataFrame.

        Wraps clone_plan() in a loop, applying per-variant settings from the
        variants DataFrame. Each row creates one new plan.

        Parameters
        ----------
        base_plan : str or Number
            Plan number to use as template (e.g., '01' or 1)
        variants : pd.DataFrame
            DataFrame with variant specifications. Required column:
            - variant_name: str — name/title for the new plan
            Optional columns (applied if present):
            - unsteady_flow: str or Number — unsteady flow file number
            - steady_flow: str or Number — steady flow file number
            - geometry: str or Number — geometry file number
            - num_cores: int — number of computation cores
            - computation_interval: str — e.g., '5MIN', '1MIN'
            - output_interval: str — e.g., '15MIN', '1HOUR'
            - description: str — plan description text
        naming_template : str, default '{variant_name}'
            Template for plan title. Supports {variant_name}, {index},
            {base_plan} substitutions.
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        pd.DataFrame
            Report with columns:
            - variant_name: Name from input DataFrame
            - plan_number: New plan number assigned
            - plan_path: Full path to created plan file
            - status: 'created' or 'error'
            - message: Details or error message

        Example
        -------
        >>> import pandas as pd
        >>> from ras_commander import RasPlan
        >>> variants = pd.DataFrame({
        ...     'variant_name': ['6hr Storm', '12hr Storm', '24hr Storm'],
        ...     'unsteady_flow': ['01', '02', '03'],
        ...     'description': ['6-hour design storm', '12-hour design storm', '24-hour design storm']
        ... })
        >>> report = RasPlan.create_plan_variants('01', variants)
        >>> print(report[['variant_name', 'plan_number', 'status']])

        Notes
        -----
        Plans are created sequentially to ensure proper numbering. After all
        variants are created, DataFrames are refreshed once via plan_df.
        """
        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        base_plan = RasUtils.normalize_ras_number(base_plan)
        report_rows = []

        for idx, row in variants.iterrows():
            variant_name = str(row.get('variant_name', f'Variant_{idx}'))

            # Build title from template
            title = naming_template.format(
                variant_name=variant_name,
                index=idx,
                base_plan=base_plan
            )
            # Truncate to 32 chars (HEC-RAS limit)
            if len(title) > 32:
                original_title = title
                title = title[:32]
                logger.warning(
                    "Plan title exceeds 32 characters (received %d); truncating",
                    len(original_title),
                )
                logger.debug("Original plan title before truncation: %s", original_title)

            # Build clone_plan kwargs from variant row
            clone_kwargs = {
                'new_title': title,
            }

            if 'geometry' in row.index and pd.notna(row.get('geometry')):
                clone_kwargs['geometry'] = row['geometry']
            if 'unsteady_flow' in row.index and pd.notna(row.get('unsteady_flow')):
                clone_kwargs['unsteady_flow'] = row['unsteady_flow']
            if 'steady_flow' in row.index and pd.notna(row.get('steady_flow')):
                clone_kwargs['steady_flow'] = row['steady_flow']
            if 'num_cores' in row.index and pd.notna(row.get('num_cores')):
                clone_kwargs['num_cores'] = int(row['num_cores'])
            if 'description' in row.index and pd.notna(row.get('description')):
                clone_kwargs['description'] = str(row['description'])

            # Build intervals dict if interval columns present
            intervals = {}
            if 'computation_interval' in row.index and pd.notna(row.get('computation_interval')):
                intervals['computation_interval'] = row['computation_interval']
            if 'output_interval' in row.index and pd.notna(row.get('output_interval')):
                intervals['output_interval'] = row['output_interval']
            if intervals:
                clone_kwargs['intervals'] = intervals

            try:
                new_plan_num = RasPlan.clone_plan(
                    template_plan=base_plan,
                    ras_object=ras_obj,
                    **clone_kwargs
                )

                # Get the plan path
                plan_path = ras_obj.project_folder / f"{ras_obj.project_name}.p{new_plan_num}"

                report_rows.append({
                    'variant_name': variant_name,
                    'plan_number': new_plan_num,
                    'plan_path': str(plan_path),
                    'status': 'created',
                    'message': f"Created from plan {base_plan}"
                })
                logger.debug("Created variant %r as plan p%s", variant_name, new_plan_num)

            except Exception as e:
                report_rows.append({
                    'variant_name': variant_name,
                    'plan_number': None,
                    'plan_path': None,
                    'status': 'error',
                    'message': str(e)
                })
                logger.error(f"Failed to create variant '{variant_name}': {e}")

        report = pd.DataFrame(report_rows)
        n_created = len(report[report['status'] == 'created'])
        logger.info(f"Created {n_created}/{len(variants)} plan variants from plan p{base_plan}")
        return report

    # ==================== FLOW ROUGHNESS FACTORS (1D PLAN-LEVEL) ====================

    @staticmethod
    def _require_plan_file_path(
        plan_number_or_path: Union[str, Number, Path],
        ras_object: Optional['RasPrj'] = None,
    ) -> Path:
        """Resolve a plan number or path as ``_resolve_plan_file_path``, or raise."""
        plan_path = RasPlan._resolve_plan_file_path(plan_number_or_path, ras_object)
        if plan_path is None or not Path(plan_path).is_file():
            raise FileNotFoundError(f"Plan file not found: {plan_number_or_path}")
        return Path(plan_path)

    @staticmethod
    @log_call
    def screen_flow_roughness_table(table: Any) -> pd.DataFrame:
        """
        Screen a Flow Roughness Factor table for rating-curve fold risk.

        Evaluates each piecewise-linear segment ``(Q_i, f_i) -> (Q_j, f_j)`` against
        the exact monotonicity criterion ``f_j + s * Q_j >= 0`` (equivalently
        zero-crossing ``Z_j = Q_j + f_j / |s| >= 2 * Q_j`` and end elasticity
        ``epsilon(Q_j^-) >= -1``). Segments violating this threshold fold the steady
        Manning balance ``G(Q) = Q * f(Q)`` and can cause rising/falling hysteresis,
        multiple steady states, or constant-inflow limit cycles in HEC-RAS.

        Args:
            table: DataFrame (with Flow / Roughness Factor columns or 2 columns),
                mapping ``{flow: factor}``, or sequence of ``(flow, factor)`` pairs.

        Returns:
            pd.DataFrame: Segment-by-segment screening table with ``Monotone`` and
                ``Status`` (``'PASS'``, ``'MARGINAL'``, ``'VIOLATES'``) columns and
                ``df.attrs['is_monotone']`` / ``df.attrs['violating_segments']``.
        """
        from ._flow_roughness import screen_flow_roughness_table

        return screen_flow_roughness_table(table)

    @staticmethod
    @log_call
    def get_flow_roughness_factors(
        plan_number_or_path: Union[str, Number, Path],
        ras_object: Optional['RasPrj'] = None,
    ) -> pd.DataFrame:
        """
        Read 1D plan-level Flow Roughness Factor curves from a ``.p##`` file.

        Parses ``Roughness Change=<river>,<reach>,<rs_up>,<rs_down>,<N>`` blocks
        outside ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION``.

        Args:
            plan_number_or_path: Plan number (e.g., ``"01"``) or path to ``.p##``.
            ras_object: Optional ``RasPrj`` object for plan-number resolution.

        Returns:
            pd.DataFrame: Columns ``['River', 'Reach', 'Upstream RS', 'Downstream RS',
                'Flow', 'Roughness Factor', 'Block Index']``. Empty DataFrame with
                those columns when no 1D curves are present.
        """
        import io

        from ._flow_roughness import parse_roughness_change_blocks

        plan_path = RasPlan._require_plan_file_path(plan_number_or_path, ras_object)
        text = plan_path.read_bytes().decode("utf-8", errors="surrogateescape")
        lines = io.StringIO(text, newline="").readlines()
        blocks = [
            b
            for b in parse_roughness_change_blocks(lines)
            if b["kind"] == "1d_reach"
        ]

        columns = [
            "River",
            "Reach",
            "Upstream RS",
            "Downstream RS",
            "Flow",
            "Roughness Factor",
            "Block Index",
        ]
        rows = []
        for idx, block in enumerate(blocks):
            for q_val, f_val in block["pairs"]:
                rows.append(
                    {
                        "River": block["river"],
                        "Reach": block["reach"],
                        "Upstream RS": block["upstream_rs"],
                        "Downstream RS": block["downstream_rs"],
                        "Flow": q_val,
                        "Roughness Factor": f_val,
                        "Block Index": idx,
                    }
                )
        return pd.DataFrame(rows, columns=columns)

    @staticmethod
    @log_call
    def set_flow_roughness_factors(
        plan_number_or_path: Union[str, Number, Path],
        river: str,
        reach: str,
        upstream_rs: Union[str, Number],
        downstream_rs: Union[str, Number],
        table: Any,
        *,
        screen: bool = True,
        allow_non_monotone: bool = True,
        create_backup: bool = True,
        ras_object: Optional['RasPrj'] = None,
    ) -> Path:
        """
        Write or update a 1D plan-level Flow Roughness Factor curve in a ``.p##`` file.

        Upserts the ``Roughness Change=`` block matching ``(river, reach, upstream_rs,
        downstream_rs)`` while preserving unrelated lines and line endings byte-for-byte.
        When ``screen=True``, checks each falling segment against the exact
        monotonicity threshold (``Z_j >= 2 * Q_j`` / ``epsilon >= -1``) and logs a
        warning (or raises ``ValueError`` when ``allow_non_monotone=False``).
        Validation and screening use the values as stored, after rounding to
        8-character fields.

        Args:
            plan_number_or_path: Plan number (e.g., ``"01"``) or path to ``.p##``.
            river: HEC-RAS river name (up to 16 chars in fixed-width header).
            reach: HEC-RAS reach name (up to 16 chars in fixed-width header).
            upstream_rs: Upstream river station (str or numeric).
            downstream_rs: Downstream river station (str or numeric).
            table: DataFrame, mapping ``{flow: factor}``, or sequence of ``(flow, factor)``.
            screen: If True (default), screen segments for rating-curve fold risk.
            allow_non_monotone: If False, raise ``ValueError`` when any segment fails
                the monotonicity screening check. Defaults to True (warn only).
            create_backup: If True (default), write a ``.bak`` backup beside ``.p##``.
            ras_object: Optional ``RasPrj`` object for plan-number resolution.

        Returns:
            Path: Path to the updated ``.p##`` file.

        Raises:
            FileNotFoundError: If the plan file does not exist. A missing file
                name such as ``other.p01`` is never read as a plan number.
            ValueError: If the reach identifiers are empty, or the table is
                invalid as given or as stored.
        """
        import io

        from ._flow_roughness import (
            format_roughness_change_block,
            parse_roughness_change_blocks,
            stored_flow_roughness_pairs,
            upsert_roughness_change_block,
            warn_or_raise_non_monotone,
        )
        from ._ras_text import _replace_ras_bytes

        river_str = str(river).strip()
        reach_str = str(reach).strip()
        up_str = str(upstream_rs).strip()
        down_str = str(downstream_rs).strip()
        if not river_str or not reach_str or not up_str or not down_str:
            raise ValueError("river, reach, upstream_rs, and downstream_rs must be non-empty.")

        pairs = stored_flow_roughness_pairs(table)
        warn_or_raise_non_monotone(
            pairs,
            context=f"1D reach ({river_str}, {reach_str}, RS {up_str}..{down_str})",
            screen=screen,
            allow_non_monotone=allow_non_monotone,
        )

        plan_path = RasPlan._require_plan_file_path(plan_number_or_path, ras_object)
        raw_bytes = plan_path.read_bytes()
        newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
        text = raw_bytes.decode("utf-8", errors="surrogateescape")
        lines = io.StringIO(text, newline="").readlines()

        new_block = format_roughness_change_block(
            pairs=pairs,
            river=river_str,
            reach=reach_str,
            upstream_rs=up_str,
            downstream_rs=down_str,
            newline=newline,
        )

        blocks = [
            b
            for b in parse_roughness_change_blocks(lines)
            if b["kind"] == "1d_reach"
        ]
        target_key = (river_str, reach_str, up_str, down_str)
        matching = [
            b
            for b in blocks
            if (b["river"], b["reach"], b["upstream_rs"], b["downstream_rs"]) == target_key
        ]

        # A new curve goes after the last existing 1D Roughness Change block,
        # or before XS Output Flag= / Specific Gage Flag=, or at EOF.
        insert_idx = len(lines)
        if blocks:
            insert_idx = blocks[-1]["end_idx"]
        else:
            for idx, key, _ in _iter_plan_key_lines(lines):
                if key in ("XS Output Flag", "Specific Gage Flag"):
                    insert_idx = idx
                    break
        out_lines = upsert_roughness_change_block(
            lines, matching, new_block, insert_idx=insert_idx, newline=newline
        )

        if create_backup:
            from .geom.GeomParser import GeomParser

            GeomParser.create_backup(plan_path)

        _replace_ras_bytes(
            plan_path,
            "".join(out_lines).encode("utf-8", errors="surrogateescape"),
        )
        logger.info(
            "Updated 1D Flow Roughness Factor (%d pairs) for (%s, %s, RS %s..%s) in %s",
            len(pairs),
            river_str,
            reach_str,
            up_str,
            down_str,
            plan_path.name,
        )
        return plan_path

    @staticmethod
    @log_call
    def remove_flow_roughness_factors(
        plan_number_or_path: Union[str, Number, Path],
        river: Optional[str] = None,
        reach: Optional[str] = None,
        upstream_rs: Optional[Union[str, Number]] = None,
        downstream_rs: Optional[Union[str, Number]] = None,
        *,
        create_backup: bool = True,
        ras_object: Optional['RasPrj'] = None,
    ) -> int:
        """
        Remove matching 1D ``Roughness Change=`` block(s) from a ``.p##`` file.

        Any filter left as ``None`` matches all values for that field (so passing no
        filters removes all 1D Flow Roughness Factor curves in the plan).

        Returns:
            int: Number of 1D ``Roughness Change=`` blocks removed.
        """
        import io

        from ._flow_roughness import parse_roughness_change_blocks
        from ._ras_text import _replace_ras_bytes

        plan_path = RasPlan._require_plan_file_path(plan_number_or_path, ras_object)
        text = plan_path.read_bytes().decode("utf-8", errors="surrogateescape")
        lines = io.StringIO(text, newline="").readlines()

        blocks = [
            b
            for b in parse_roughness_change_blocks(lines)
            if b["kind"] == "1d_reach"
        ]
        river_f = str(river).strip() if river is not None else None
        reach_f = str(reach).strip() if reach is not None else None
        up_f = str(upstream_rs).strip() if upstream_rs is not None else None
        down_f = str(downstream_rs).strip() if downstream_rs is not None else None

        to_remove = [
            b
            for b in blocks
            if (river_f is None or b["river"] == river_f)
            and (reach_f is None or b["reach"] == reach_f)
            and (up_f is None or b["upstream_rs"] == up_f)
            and (down_f is None or b["downstream_rs"] == down_f)
        ]
        if not to_remove:
            return 0

        out_lines = list(lines)
        for block in reversed(to_remove):
            del out_lines[block["start_idx"] : block["end_idx"]]

        if create_backup:
            from .geom.GeomParser import GeomParser

            GeomParser.create_backup(plan_path)

        _replace_ras_bytes(
            plan_path,
            "".join(out_lines).encode("utf-8", errors="surrogateescape"),
        )
        logger.info(
            "Removed %d 1D Flow Roughness Factor block(s) from %s",
            len(to_remove),
            plan_path.name,
        )
        return len(to_remove)
