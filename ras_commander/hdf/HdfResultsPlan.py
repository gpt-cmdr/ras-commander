"""
HdfResultsPlan: A module for extracting and analyzing HEC-RAS plan HDF file results.

Attribution:
    Substantial code sourced/derived from https://github.com/fema-ffrd/rashdf
    Copyright (c) 2024 fema-ffrd, MIT license

Description:
    Provides static methods for extracting both unsteady and steady flow results,
    volume accounting, and reference data from HEC-RAS plan HDF files.

Available Functions:
    Unsteady Flow:
        - get_unsteady_info: Extract unsteady attributes
        - get_unsteady_summary: Extract unsteady summary data
        - get_volume_accounting: Extract volume accounting data
        - get_runtime_data: Extract runtime and compute time data
        - get_reference_timeseries: Extract reference line/point timeseries
        - get_reference_summary: Extract reference line/point summary
        - get_calibration_region_timeseries: Extract 2D calibration region timeseries (Flow Roughness Factor, perimeter flows, WSE Avg, Volume)

    Steady Flow:
        - is_steady_plan: Check if HDF contains steady state results
        - get_steady_profile_names: Extract steady state profile names
        - get_steady_encroachment_stations: Read exact-profile station pairs
        - get_steady_wse: Extract WSE data for steady state profiles
        - get_steady_info: Extract steady flow attributes and metadata
        - get_steady_results: Extract profile/XS hydraulics and channel length

    Computation Messages:
        - get_compute_messages: Extract computation messages from HDF (with .txt fallback)

Note:
    All methods are static and designed to be used without class instantiation.
"""

from typing import Any, Dict, List, Optional, Tuple, Union
from pathlib import Path
import h5py
import pandas as pd
from ..Decorators import standardize_input, log_call
from .HdfBase import HdfBase
from .HdfUtils import HdfUtils
from ._stored_data import _stored_label, _observation_datetime
from ..LoggingConfig import get_logger
from ..fast_hdf import read_attrs, read_typed, reraise_required
import numpy as np
from datetime import datetime

logger = get_logger(__name__)


class HdfResultsPlan:
    """
    Handles extraction of results data from HEC-RAS plan HDF files.

    This class provides static methods for accessing and analyzing:
        - Unsteady flow results
        - Volume accounting data
        - Runtime statistics
        - Reference line/point time series outputs

    All methods use:
        - @standardize_input decorator for consistent file path handling
        - @log_call decorator for operation logging
        - HdfUtils class for common HDF operations

    Note:
        No instantiation required - all methods are static.
    """

    @staticmethod
    @log_call
    @standardize_input(file_type="plan_hdf")
    def get_observed_timeseries(
        hdf_path: Union[str, Path],
        variable: Optional[str] = None,
        site_name: Optional[str] = None,
        *,
        ras_object=None,
    ) -> pd.DataFrame:
        """Read stored observation samples without aligning or deduplicating sites.

        Args:
            hdf_path: Plan HDF path or supported plan selector.
            variable: Exact ``Flow`` or ``Stage``; None reads both when present.
            site_name: Exact stored site dataset name, including its type prefix.
            ras_object: Optional project context for plan selectors.

        Returns:
            Long DataFrame with variable, site_name, sample_index, date_text,
            time, simulation_time and value. Sample ordinals are zero-based per
            dataset. Stored order and duplicate dates remain unchanged. Parsed
            times have no inferred timezone; simulation_time is the literal stored
            value, not a clock borrowed from simulation output. Per-dataset HDF
            paths and unmodified attribute evidence are in attrs['sites'].
            Missing optional groups return an empty frame with the same columns.

        Raises:
            KeyError: An explicitly selected site is absent.
            ValueError: Variable or a present observation schema is invalid.
            FileNotFoundError: The input file is absent.
        """
        if variable not in (None, "Flow", "Stage"):
            raise ValueError("variable must be 'Flow', 'Stage', or None")
        frames, metadata = [], {}
        columns = [
            "variable",
            "site_name",
            "sample_index",
            "date_text",
            "time",
            "simulation_time",
            "value",
        ]
        found = False
        with h5py.File(hdf_path, "r") as hdf:
            for kind in [variable] if variable is not None else ["Flow", "Stage"]:
                group = hdf.get(f"Event Conditions/Observed Data/{kind}")
                if group is None:
                    continue
                if not isinstance(group, h5py.Group):
                    raise ValueError(f"{group.name}: expected observation group")
                for name in group:
                    if name == "Attributes" or (
                        site_name is not None and name != site_name
                    ):
                        continue
                    dataset = group[name]
                    if not isinstance(dataset, h5py.Dataset) or dataset.ndim != 1:
                        raise ValueError(
                            f"{dataset.name}: expected rank-one observation table"
                        )
                    fields = dataset.dtype.fields or {}
                    if not {"Date", "Value"} <= fields.keys():
                        raise ValueError(
                            f"{dataset.name}: Date and Value fields required"
                        )
                    if fields["Date"][0].kind != "S" or fields["Value"][0].kind != "f":
                        raise ValueError(
                            f"{dataset.name}: fixed Date text and floating Value required"
                        )
                    if (
                        "Simulation Time" in fields
                        and fields["Simulation Time"][0].kind != "f"
                    ):
                        raise ValueError(
                            f"{dataset.name}: Simulation Time must be floating"
                        )
                    data = read_typed(dataset)
                    dates = [
                        value.decode("utf-8").rstrip("\x00") for value in data["Date"]
                    ]
                    times = [_observation_datetime(value) for value in dates]
                    if any(not isinstance(value, datetime) for value in times):
                        raise ValueError(
                            f"{dataset.name}: invalid stored observation date"
                        )
                    frame = pd.DataFrame(
                        {
                            "variable": kind,
                            "site_name": name,
                            "sample_index": np.arange(len(data), dtype=np.int64),
                            "date_text": dates,
                            "time": HdfUtils._datetime_index(times),
                            "simulation_time": data["Simulation Time"]
                            if "Simulation Time" in fields
                            else np.full(len(data), np.nan),
                            "value": data["Value"],
                        }
                    )
                    frames.append(frame)
                    metadata[dataset.name] = read_attrs(dataset)
                    found = True
        if site_name is not None and not found:
            raise KeyError(f"Observed site {site_name!r} not found")
        result = (
            pd.concat(frames, ignore_index=True)
            if frames
            else pd.DataFrame(
                {
                    "variable": pd.Series(dtype="str"),
                    "site_name": pd.Series(dtype="str"),
                    "sample_index": pd.Series(dtype="int64"),
                    "date_text": pd.Series(dtype="str"),
                    "time": pd.Series(dtype="datetime64[us]"),
                    "simulation_time": pd.Series(dtype="float64"),
                    "value": pd.Series(dtype="float64"),
                }
            )
        )
        result = result[columns]
        result.attrs["sites"] = metadata
        return result

    @staticmethod
    @log_call
    @standardize_input(file_type="plan_hdf")
    def get_steady_cross_section_results(
        hdf_path: Union[str, Path],
        variable: str,
        profile_index: Optional[int] = None,
        profile_name: Optional[str] = None,
        *,
        ras_object=None,
    ) -> pd.DataFrame:
        """Read one literal steady XS variable with profile and section identities.

        Args:
            hdf_path: Plan HDF path or supported plan selector.
            variable: Dataset name relative to Cross Sections, for example
                ``Water Surface`` or ``Additional Variables/Velocity Total``.
                Exact paths avoid ambiguity between primary and additional data.
            profile_index: Optional zero-based stored profile ordinal.
            profile_name: Optional exact profile name; must uniquely match and
                agree with profile_index when both are supplied.
            ras_object: Optional project context for plan selectors.

        Returns:
            DataFrame with river, reach, node_id, xs_id, profile, profile_index,
            variable and value. Values retain stored numeric dtype and precision.
            Dataset path and stored attribute evidence are in attrs. No quantity
            substitution, rounding, unit conversion or geometry is performed.

        Raises:
            KeyError: The named dataset or profile is absent.
            ValueError: A selector, stored identity or array axis is invalid.
            FileNotFoundError: The input file is absent.
        """
        if (
            not isinstance(variable, str)
            or not variable
            or any(
                part in ("", ".", "..") or "\\" in part for part in variable.split("/")
            )
        ):
            raise ValueError("variable must be an exact relative dataset path")
        if profile_index is not None and (
            isinstance(profile_index, (bool, np.bool_))
            or not isinstance(profile_index, (int, np.integer))
        ):
            raise ValueError("profile_index must be an integer")
        base = "Results/Steady/Output/Output Blocks/Base Output/Steady Profiles"
        with h5py.File(hdf_path, "r") as hdf:
            profile_dataset = hdf[f"{base}/Profile Names"]
            if (
                not isinstance(profile_dataset, h5py.Dataset)
                or profile_dataset.ndim != 1
                or profile_dataset.dtype.kind not in "SO"
            ):
                raise ValueError("Profile Names must be a rank-one string array")
            profiles = [_stored_label(value) for value in read_typed(profile_dataset)]
            if profile_name is not None:
                matches = [i for i, name in enumerate(profiles) if name == profile_name]
                if not matches:
                    raise KeyError(f"Profile {profile_name!r} not found")
                if len(matches) != 1 or (
                    profile_index is not None and profile_index != matches[0]
                ):
                    raise ValueError("Profile selectors are ambiguous or disagree")
                profile_index = matches[0]
            if profile_index is not None and not 0 <= profile_index < len(profiles):
                raise ValueError("profile_index outside stored profile axis")
            dataset = hdf[f"{base}/Cross Sections/{variable}"]
            if (
                not isinstance(dataset, h5py.Dataset)
                or dataset.ndim != 2
                or dataset.dtype.kind not in "iuf"
            ):
                raise ValueError(
                    f"{dataset.name}: expected numeric profile-by-XS array"
                )
            for attribute_path in [
                "Results/Steady/Output/Geometry Info/Cross Section Attributes",
                "Geometry/Cross Sections/Attributes",
            ]:
                if attribute_path in hdf:
                    table = hdf[attribute_path]
                    if not isinstance(table, h5py.Dataset) or table.ndim != 1:
                        raise ValueError(
                            f"{attribute_path}: expected rank-one XS identity table"
                        )
                    names = {name.lower() for name in (table.dtype.names or ())}
                    if not {"river", "reach"} <= names or not names & {"station", "rs"}:
                        raise ValueError(
                            f"{attribute_path}: XS identity table lacks River, Reach "
                            "and Station or RS fields"
                        )
            attributes, fields = HdfResultsPlan._get_steady_cross_section_attributes(
                hdf, dataset.shape[1]
            )
            if dataset.shape[0] != len(profiles):
                raise ValueError(f"{dataset.name}: profile count mismatch")
            indices = range(len(profiles)) if profile_index is None else [profile_index]
            frames = []
            # Read all profiles once; a single profile keeps the profile dimension
            # during selection for typed result readers.
            all_values = read_typed(dataset) if profile_index is None else None
            for index in indices:
                values = (
                    all_values[index]
                    if all_values is not None
                    else read_typed(dataset, (slice(index, index + 1), slice(None)))[0]
                )
                frame = pd.DataFrame(
                    {
                        "river": [
                            _stored_label(value)
                            for value in attributes[fields["river"]]
                        ],
                        "reach": [
                            _stored_label(value)
                            for value in attributes[fields["reach"]]
                        ],
                        "node_id": [
                            _stored_label(value)
                            for value in attributes[fields["station"]]
                        ],
                        "xs_id": np.arange(dataset.shape[1], dtype=np.int64),
                        "profile": profiles[index],
                        "profile_index": index,
                        "variable": variable,
                        "value": values,
                    }
                )
                frames.append(frame)
            result = (
                pd.concat(frames, ignore_index=True)
                if frames
                else pd.DataFrame(
                    columns=[
                        "river",
                        "reach",
                        "node_id",
                        "xs_id",
                        "profile",
                        "profile_index",
                        "variable",
                        "value",
                    ]
                )
            )
            if not frames:
                result = result.astype(
                    {
                        "river": "str",
                        "reach": "str",
                        "node_id": "str",
                        "xs_id": "int64",
                        "profile": "str",
                        "profile_index": "int64",
                        "variable": "str",
                        "value": dataset.dtype,
                    }
                )
            result.attrs.update(
                hdf_path=dataset.name, dataset_attributes=read_attrs(dataset)
            )
            return result

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_unsteady_info(hdf_path: Path) -> pd.DataFrame:
        """
        Get unsteady attributes from a HEC-RAS HDF plan file.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to the HEC-RAS plan HDF file.

        Returns:
            pd.DataFrame: A DataFrame containing the decoded unsteady attributes.

        Raises:
            FileNotFoundError: If the specified HDF file is not found.
            KeyError: If the "Results/Unsteady" group is not found in the HDF file.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                if "Results/Unsteady" not in hdf_file:
                    raise KeyError("Results/Unsteady group not found in the HDF file.")
                
                # Create dictionary from attributes and decode byte strings
                attrs_dict = {}
                for key, value in read_attrs(hdf_file["Results/Unsteady"]).items():
                    if isinstance(value, bytes):
                        attrs_dict[key] = value.decode('utf-8')
                    else:
                        attrs_dict[key] = value
                
                # Create DataFrame with a single row index
                return pd.DataFrame(attrs_dict, index=[0])
                
        except FileNotFoundError:
            raise FileNotFoundError(
                f"HDF file not found: {hdf_path}. "
                f"See: https://rascommander.info/ras/user-guide/hdf-data-extraction/"
            )
        except Exception as e:
            reraise_required(e)
            raise RuntimeError(f"Error reading unsteady attributes: {str(e)}")
        
    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_unsteady_summary(hdf_path: Path) -> pd.DataFrame:
        """
        Get results unsteady summary attributes from a HEC-RAS HDF plan file.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to the HEC-RAS plan HDF file.

        Returns:
            pd.DataFrame: A DataFrame containing the decoded results unsteady summary attributes.

        Raises:
            FileNotFoundError: If the specified HDF file is not found.
            KeyError: If the "Results/Unsteady/Summary" group is not found in the HDF file.
        """
        try:           
            with h5py.File(hdf_path, 'r') as hdf_file:
                if "Results/Unsteady/Summary" not in hdf_file:
                    raise KeyError("Results/Unsteady/Summary group not found in the HDF file.")
                
                # Create dictionary from attributes and decode byte strings
                attrs_dict = {}
                for key, value in read_attrs(hdf_file["Results/Unsteady/Summary"]).items():
                    if isinstance(value, bytes):
                        attrs_dict[key] = value.decode('utf-8')
                    else:
                        attrs_dict[key] = value
                
                # Create DataFrame with a single row index
                return pd.DataFrame(attrs_dict, index=[0])
                
        except FileNotFoundError:
            raise FileNotFoundError(
                f"HDF file not found: {hdf_path}. "
                f"See: https://rascommander.info/ras/user-guide/hdf-data-extraction/"
            )
        except Exception as e:
            reraise_required(e)
            raise RuntimeError(f"Error reading unsteady summary attributes: {str(e)}")
        
    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_volume_accounting(hdf_path: Path) -> Optional[pd.DataFrame]:
        """
        Get volume accounting attributes from a HEC-RAS HDF plan file.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to the HEC-RAS plan HDF file.

        Returns:
            Optional[pd.DataFrame]: DataFrame containing the decoded volume accounting attributes,
                                  or None if the group is not found.

        Raises:
            FileNotFoundError: If the specified HDF file is not found.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                if "Results/Unsteady/Summary/Volume Accounting" not in hdf_file:
                    return None
                
                # Get attributes and decode byte strings
                attrs_dict = {}
                for key, value in read_attrs(hdf_file["Results/Unsteady/Summary/Volume Accounting"]).items():
                    if isinstance(value, bytes):
                        attrs_dict[key] = value.decode('utf-8')
                    else:
                        attrs_dict[key] = value
                
                return pd.DataFrame(attrs_dict, index=[0])
                
        except FileNotFoundError:
            raise FileNotFoundError(
                f"HDF file not found: {hdf_path}. "
                f"See: https://rascommander.info/ras/user-guide/hdf-data-extraction/"
            )
        except Exception as e:
            reraise_required(e)
            raise RuntimeError(f"Error reading volume accounting attributes: {str(e)}")

    @staticmethod
    @standardize_input(file_type='plan_hdf')
    def get_runtime_data(hdf_path: Path) -> Optional[pd.DataFrame]:
        """
        Extract detailed runtime and computational performance metrics from HDF file.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file

        Returns:
            Optional[pd.DataFrame]: DataFrame containing runtime statistics or None if data cannot be extracted

        Notes:
            - Times are reported in multiple units (ms, s, hours)
            - Compute speeds are calculated as simulation-time/compute-time ratios
            - Process times include: geometry, preprocessing, event conditions, 
                and unsteady flow computations
        """
        try:
            if hdf_path is None:
                logger.error("Could not find HDF file for input")
                return None

            with h5py.File(hdf_path, 'r') as hdf_file:
                logger.debug(f"Extracting Plan Information from: {Path(hdf_file.filename).name}")
                plan_info = hdf_file.get('/Plan Data/Plan Information')
                if plan_info is None:
                    logger.debug(
                        "Runtime metadata group '/Plan Data/Plan Information' "
                        "not found in %s.",
                        Path(hdf_file.filename).name,
                    )
                    return None

                # Extract plan information
                plan_attrs = read_attrs(plan_info)
                plan_name = HdfUtils.convert_ras_string(plan_attrs.get('Plan Name', 'Unknown'))
                start_time_str = HdfUtils.convert_ras_string(plan_attrs.get('Simulation Start Time', 'Unknown'))
                end_time_str = HdfUtils.convert_ras_string(plan_attrs.get('Simulation End Time', 'Unknown'))

                try:
                    # Check if times are already datetime objects
                    if isinstance(start_time_str, datetime):
                        start_time = start_time_str
                    else:
                        start_time = datetime.strptime(start_time_str, "%d%b%Y %H:%M:%S")
                        
                    if isinstance(end_time_str, datetime):
                        end_time = end_time_str
                    else:
                        end_time = datetime.strptime(end_time_str, "%d%b%Y %H:%M:%S")
                        
                    simulation_duration = end_time - start_time
                    simulation_hours = simulation_duration.total_seconds() / 3600
                except ValueError as e:
                    logger.debug(
                        "Runtime metadata unavailable for %s: could not parse simulation times (%s)",
                        Path(hdf_file.filename).name,
                        e,
                    )
                    return None

                logger.debug(f"Plan Name: {plan_name}")
                logger.debug(f"Simulation Duration (hours): {simulation_hours}")

                # Extract compute processes data
                compute_processes = hdf_file.get('/Results/Summary/Compute Processes')
                if compute_processes is None:
                    logger.warning("Dataset '/Results/Summary/Compute Processes' not found.")
                    return None

                # Process compute times
                # One typed read of the whole table (plan_metadata family), then fields.
                compute_table = read_typed(compute_processes, slice(None))
                process_names = [HdfUtils.convert_ras_string(name) for name in compute_table['Process']]
                filenames = [HdfUtils.convert_ras_string(filename) for filename in compute_table['Filename']]
                completion_times = compute_table['Compute Time (ms)']

                compute_processes_df = pd.DataFrame({
                    'Process': process_names,
                    'Filename': filenames,
                    'Compute Time (ms)': completion_times,
                    'Compute Time (s)': completion_times / 1000,
                    'Compute Time (hours)': completion_times / (1000 * 3600)
                })

                # Create summary DataFrame
                compute_processes_summary = {
                    'Plan Name': [plan_name],
                    'File Name': [Path(hdf_file.filename).name],
                    'Simulation Start Time': [start_time_str],
                    'Simulation End Time': [end_time_str],
                    'Simulation Duration (s)': [simulation_duration.total_seconds()],
                    'Simulation Time (hr)': [simulation_hours]
                }

                # Add process-specific times
                process_types = {
                    'Completing Geometry': 'Completing Geometry (hr)',
                    'Preprocessing Geometry': 'Preprocessing Geometry (hr)',
                    'Completing Event Conditions': 'Completing Event Conditions (hr)',
                    'Unsteady Flow Computations': 'Unsteady Flow Computations (hr)'
                }

                for process, column in process_types.items():
                    time_value = compute_processes_df[
                        compute_processes_df['Process'] == process
                    ]['Compute Time (hours)'].values[0] if process in process_names else 'N/A'
                    compute_processes_summary[column] = [time_value]

                # Add total process time
                total_time = compute_processes_df['Compute Time (hours)'].sum()
                compute_processes_summary['Complete Process (hr)'] = [total_time]

                # Calculate speeds. A run that stored no compute time has no speed.
                def speed(hours):
                    return simulation_hours / hours if hours > 0 else np.nan

                if compute_processes_summary['Unsteady Flow Computations (hr)'][0] != 'N/A':
                    compute_processes_summary['Unsteady Flow Speed (hr/hr)'] = [
                        speed(compute_processes_summary['Unsteady Flow Computations (hr)'][0])
                    ]
                else:
                    compute_processes_summary['Unsteady Flow Speed (hr/hr)'] = ['N/A']

                compute_processes_summary['Complete Process Speed (hr/hr)'] = [
                    speed(total_time)
                ]

                return pd.DataFrame(compute_processes_summary)

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error in get_runtime_data: {str(e)}")
            return None

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_reference_timeseries(hdf_path: Path, reftype: str) -> pd.DataFrame:
        """
        Get reference-line or reference-point time series as a tidy DataFrame.

        Modern HEC-RAS HDF files store a ``Name`` vector plus shared
        ``(time, feature)`` matrices such as Flow, Velocity, and Water Surface.
        This compatibility method delegates schema handling to
        :class:`HdfResultsXsec` and converts its native xarray Dataset to one
        row per time/feature pair. It therefore supports all numeric variables
        present in the HDF instead of assuming one dataset per feature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file
            reftype (str): Type of reference data ('lines' or 'points')

        Returns:
            pd.DataFrame: Tidy frame containing time, reference ID/name, mesh
                name, and every numeric native result variable. Returns an
                empty frame when the requested reference output is absent or
                an error is caught, including an invalid reftype. Inspect log
                diagnostics; an empty result is not a zero-valued hydrograph.
        """
        try:
            from .HdfResultsXsec import HdfResultsXsec

            normalized = str(reftype).strip().lower()
            if normalized == "lines":
                dataset = HdfResultsXsec.get_ref_lines_timeseries(hdf_path)
            elif normalized == "points":
                dataset = HdfResultsXsec.get_ref_points_timeseries(hdf_path)
            else:
                raise ValueError("reftype must be 'lines' or 'points'")

            if not dataset.data_vars:
                logger.debug(
                    "Reference %s data not found in %s",
                    normalized,
                    Path(hdf_path).name,
                )
                return pd.DataFrame()
            return dataset.to_dataframe().reset_index()

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading reference {reftype} timeseries: {str(e)}")
            return pd.DataFrame()

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_reference_summary(hdf_path: Path, reftype: str) -> pd.DataFrame:
        """
        Summarize reference line or point results from their stored time series.

        HEC-RAS writes no reference summary table: ``Base Output/Summary
        Output`` holds only groups such as ``2D Flow Areas``, ``Cross
        Sections``, ``Storage Areas`` and ``Pipe Networks``, and no
        ``Reference Lines``/``Reference Points`` group (checked on 6.3.1, 6.6,
        7.0 and 7.0.1 plans). Reference results are stored only as time series
        under ``Base Output/Unsteady Time Series/Reference Lines|Points``
        (``Name`` = ``"<name>|<2D area>"`` plus one ``(time, feature)`` dataset
        per variable). The per-area copies under ``2D Flow Areas/<area>/
        Reference Lines|Points`` hold a subset of the same variables with
        identical values, so they are not read.

        This method derives the summary from exactly the series
        :meth:`get_reference_timeseries` returns (the same native-capable
        reader, Base Output time axis and variable selection: numeric
        ``(time, feature)`` datasets except names containing ``Unit``,
        ``Index`` or ``String``, so e.g. ``Depth Unit`` is omitted). For every
        reference feature and variable it reports the largest stored value
        (``Statistic='Maximum'``) and the smallest (``'Minimum'``), each with
        the stored timestamp of its first occurrence. Values are stored
        samples, never interpolated; a peak between output times is not
        represented. Non-finite samples are ignored; a series with no finite
        sample gets NaN and NaT.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file
            reftype (str): Type of reference data ('lines' or 'points')

        Returns:
            pd.DataFrame: One row per feature, variable and statistic, in
                stored feature order, then stored variable order, then
                Maximum before Minimum, with columns:

                - Reference: feature name (text before ``|``)
                - Mesh Name: 2D flow area name (text after ``|``; ``''`` if absent)
                - Variable: stored dataset name (e.g. Flow, Water Surface)
                - Statistic: ``'Maximum'`` or ``'Minimum'``
                - Value: the stored extreme value (float64)
                - Time: stored timestamp of its first occurrence
                - Units: the dataset's stored ``Units`` attribute (``''`` if absent)

                Returns an empty DataFrame when the plan has no global
                reference time-series group of that type, or when an error is
                caught (including an invalid reftype); inspect log diagnostics.
        """
        try:
            from .HdfResultsXsec import HdfResultsXsec

            normalized = str(reftype).strip().lower()
            if normalized == "lines":
                dataset = HdfResultsXsec.get_ref_lines_timeseries(hdf_path)
                prefix = "refln"
            elif normalized == "points":
                dataset = HdfResultsXsec.get_ref_points_timeseries(hdf_path)
                prefix = "refpt"
            else:
                raise ValueError("reftype must be 'lines' or 'points'")

            if not dataset.data_vars:
                logger.debug(
                    "Reference %s summary not derived: no stored reference %s "
                    "time series in %s",
                    normalized,
                    normalized,
                    Path(hdf_path).name,
                )
                return pd.DataFrame()

            names = [str(v) for v in dataset[f"{prefix}_name"].values]
            meshes = [str(v) for v in dataset["mesh_name"].values]
            times = pd.DatetimeIndex(dataset["time"].values)
            variables = list(dataset.data_vars)
            stats = {}
            for var in variables:
                values = np.asarray(dataset[var].values, dtype=np.float64)
                finite = np.isfinite(values)
                has_value = finite.any(axis=0)
                for label, pick, fill in (
                    ("Maximum", np.argmax, -np.inf),
                    ("Minimum", np.argmin, np.inf),
                ):
                    idx = pick(np.where(finite, values, fill), axis=0)
                    picked = values[idx, np.arange(values.shape[1])]
                    stats[(var, label)] = (
                        np.where(has_value, picked, np.nan),
                        times[idx].where(has_value, pd.NaT),
                    )

            records = []
            for feature, (name, mesh) in enumerate(zip(names, meshes)):
                for var in variables:
                    units = str(dataset[var].attrs.get("units", ""))
                    for label in ("Maximum", "Minimum"):
                        values, value_times = stats[(var, label)]
                        records.append({
                            "Reference": name,
                            "Mesh Name": mesh,
                            "Variable": var,
                            "Statistic": label,
                            "Value": values[feature],
                            "Time": value_times[feature],
                            "Units": units,
                        })
            df = pd.DataFrame(records)
            df["Value"] = df["Value"].astype("float64")
            df["Time"] = pd.to_datetime(df["Time"])
            return df

        except Exception as e:
            reraise_required(e)
            logger.error(f"Error reading reference {reftype} summary: {str(e)}")
            return pd.DataFrame()

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_calibration_region_timeseries(
        hdf_path: Path,
        region_name: Optional[str] = None,
        variables: Optional[List[str]] = None,
        *,
        drop_startup_records: bool = False,
    ) -> pd.DataFrame:
        """
        Extract 2D Calibration Region unsteady time series from a plan HDF file.

        Reads datasets under
        ``Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series/Calibration Regions``
        (such as ``Flow Roughness Factor``, ``Outflow - Perimeter``,
        ``Inflow - Perimeter``, ``Net Inflow - Perimeter``, ``WSE Avg``, and ``Volume``)
        and joins region names from ``Geometry/Land Cover (Manning's n)/Attributes``.

        Note:
            - The input decorator accepts keyword-only ``ras_object`` for
              project-number resolution; it is not in the underlying signature.
            - In HEC-RAS 2D, ``Flow Roughness Factor`` is reported even when a
              region's base Manning's n exceeds ``0.09`` and the factor is not
              applied hydraulically; compare hydraulics against a no-curve run.
            - Set ``drop_startup_records=True`` to drop the first two output
              records, where HEC-RAS 6.6 can write spurious perimeter-flow values.

        Args:
            hdf_path (Path): Path to the HEC-RAS plan HDF file (or plan number).
            region_name (Optional[str]): Filter to a single calibration region name.
            variables (Optional[List[str]]): Subset of dataset names to extract.
                Defaults to all 2D numeric datasets in the Calibration Regions group.
            drop_startup_records (bool): If True, omit the first 2 time steps per
                region. Defaults to False.

        Returns:
            pd.DataFrame: Tidy DataFrame with columns ``['Time', 'Region Name', ...]``.
                ``Time`` uses ``Time Date Stamp (ms)`` when the file has it. Returns
                an empty DataFrame if the Calibration Regions output group is absent
                or has no datasets.

        Raises:
            KeyError: If a requested variable is not in the output group.
            ValueError: If the output group is present but cannot be read, for
                example because a timestamp is malformed.
        """
        try:
            with h5py.File(hdf_path, "r") as hdf_file:
                ts_base = "Results/Unsteady/Output/Output Blocks/Base Output/Unsteady Time Series"
                cr_path = f"{ts_base}/Calibration Regions"
                if cr_path not in hdf_file:
                    logger.debug(
                        "Calibration Regions time series not found in %s",
                        Path(hdf_path).name,
                    )
                    return pd.DataFrame()

                cr_group = hdf_file[cr_path]
                available_vars = [
                    name
                    for name, obj in cr_group.items()
                    if isinstance(obj, h5py.Dataset)
                    and obj.ndim == 2
                    and np.issubdtype(obj.dtype, np.number)
                ]
                if not available_vars and not variables:
                    if len(cr_group):
                        raise ValueError(f"no 2D numeric datasets in '{cr_path}'")
                    return pd.DataFrame()

                if variables is not None:
                    missing = [v for v in variables if v not in available_vars]
                    if missing:
                        raise KeyError(
                            f"Calibration Region variable(s) not found: {missing}. "
                            f"Available: {available_vars}"
                        )
                    selected_vars = list(variables)
                else:
                    selected_vars = available_vars

                first_shape = cr_group[selected_vars[0]].shape
                n_times, n_regions = int(first_shape[0]), int(first_shape[1])

                # Resolve timestamps (millisecond clock, then seconds, else numeric Time days)
                time_values: Any
                if any(
                    f"{ts_base}/{name}" in hdf_file
                    for name in ("Time Date Stamp (ms)", "Time Date Stamp")
                ):
                    time_values = pd.to_datetime(HdfBase.get_unsteady_timestamps(hdf_file))
                elif f"{ts_base}/Time" in hdf_file:
                    time_values = hdf_file[f"{ts_base}/Time"][:].astype("float64")
                else:
                    time_values = np.arange(n_times, dtype=np.int64)

                # Resolve calibration region names from Geometry/Land Cover attributes
                region_names: List[str] = []
                attrs_path = "Geometry/Land Cover (Manning's n)/Attributes"
                if attrs_path in hdf_file:
                    attrs = hdf_file[attrs_path][()]
                    if attrs.dtype.names and "Name" in attrs.dtype.names:
                        candidate_names = [_stored_label(n) for n in attrs["Name"]]
                        if len(candidate_names) == n_regions:
                            region_names = candidate_names
                if not region_names:
                    region_names = [f"Region {i}" for i in range(n_regions)]

                start_row = 2 if drop_startup_records else 0
                target_region = str(region_name).strip() if region_name is not None else None

                frames = []
                for reg_idx, reg_label in enumerate(region_names):
                    if target_region is not None and reg_label != target_region:
                        continue
                    data: Dict[str, Any] = {
                        "Time": time_values[start_row:],
                        "Region Name": reg_label,
                    }
                    for var in selected_vars:
                        data[var] = cr_group[var][start_row:, reg_idx].astype("float64")
                    frames.append(pd.DataFrame(data))

                if not frames:
                    return pd.DataFrame(columns=["Time", "Region Name", *selected_vars])
                return pd.concat(frames, ignore_index=True)

        except KeyError:
            raise
        except Exception as e:
            reraise_required(e)
            message = (
                f"Could not read Calibration Regions output from {Path(hdf_path).name}: {e}"
            )
            logger.error(message)
            raise ValueError(message) from e

    # ==================== STEADY STATE METHODS ====================

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def is_steady_plan(hdf_path: Path) -> bool:
        """
        Check if HDF file contains steady state results.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file

        Returns:
            bool: True if the HDF contains steady state results, False otherwise

        Notes:
            - Checks for existence of Results/Steady group
            - Does not guarantee results are complete or valid
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                return "Results/Steady" in hdf_file
        except Exception as e:
            logger.debug(f"Error checking if plan is steady: {str(e)}")
            return False

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_steady_profile_names(hdf_path: Path) -> List[str]:
        """
        Extract profile names from steady state results.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file

        Returns:
            List[str]: List of profile names (e.g., ['50Pct', '10Pct', '1Pct'])

        Raises:
            FileNotFoundError: If the specified HDF file is not found
            KeyError: If steady state results or profile names are not found
            ValueError: If the plan is not a steady state plan

        Example:
            >>> from ras_commander import HdfResultsPlan, init_ras_project
            >>> init_ras_project(Path('/path/to/project'), '6.6')
            >>> profiles = HdfResultsPlan.get_steady_profile_names('01')
            >>> print(profiles)
            ['50Pct', '20Pct', '10Pct', '4Pct', '2Pct', '1Pct', '0.2Pct']
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                # Check if this is a steady state plan
                if "Results/Steady" not in hdf_file:
                    raise ValueError(f"HDF file does not contain steady state results: {hdf_path.name}")

                # Path to profile names
                profile_names_path = "Results/Steady/Output/Output Blocks/Base Output/Steady Profiles/Profile Names"

                if profile_names_path not in hdf_file:
                    raise KeyError(f"Profile names not found at: {profile_names_path}")

                # Read profile names dataset
                profile_names_ds = hdf_file[profile_names_path]
                profile_names_raw = read_typed(profile_names_ds)

                # Decode byte strings to regular strings
                profile_names = []
                for name in profile_names_raw:
                    if isinstance(name, bytes):
                        profile_names.append(name.decode('utf-8').strip())
                    else:
                        profile_names.append(str(name).strip())

                logger.debug(f"Found {len(profile_names)} steady state profiles: {profile_names}")
                return profile_names

        except FileNotFoundError:
            raise FileNotFoundError(
                f"HDF file not found: {hdf_path}. "
                f"See: https://rascommander.info/ras/user-guide/hdf-data-extraction/"
            )
        except KeyError as e:
            raise KeyError(f"Error accessing steady state profile names: {str(e)}")
        except Exception as e:
            reraise_required(e)
            raise RuntimeError(f"Error reading steady state profile names: {str(e)}")

    @staticmethod
    def _get_steady_cross_section_attributes(
        hdf_file: h5py.File,
        expected_count: Optional[int] = None,
    ) -> Tuple[np.ndarray, Dict[str, str]]:
        """Return steady cross-section identifiers across HEC-RAS HDF versions.

        Newer plan HDFs write identifiers beside steady output.  Several
        HEC-RAS 6.x files instead retain the equivalent table in geometry,
        where river station is named ``RS`` rather than ``Station``.
        """
        attribute_paths = (
            "Results/Steady/Output/Geometry Info/Cross Section Attributes",
            "Geometry/Cross Sections/Attributes",
        )
        for attribute_path in attribute_paths:
            if attribute_path not in hdf_file:
                continue

            attributes = read_typed(hdf_file[attribute_path])
            field_names = attributes.dtype.names or ()
            field_lookup = {name.lower(): name for name in field_names}
            station_field = field_lookup.get("station") or field_lookup.get("rs")
            required_fields = {
                "river": field_lookup.get("river"),
                "reach": field_lookup.get("reach"),
                "station": station_field,
            }
            missing_fields = [name for name, field in required_fields.items() if field is None]
            if missing_fields:
                logger.debug(
                    "Ignoring steady cross-section attributes at %s because fields are missing: %s",
                    attribute_path,
                    ", ".join(missing_fields),
                )
                continue
            if expected_count is not None and len(attributes) != expected_count:
                raise ValueError(
                    "Steady cross-section identifier count does not match result values: "
                    f"{attribute_path} has {len(attributes)} rows; results have {expected_count}."
                )
            return attributes, required_fields

        paths = " or ".join(attribute_paths)
        raise KeyError(f"Cross section attributes not found at: {paths}")

    @staticmethod
    def _get_steady_channel_lengths(
        hdf_file: h5py.File,
        result_attributes: np.ndarray,
        result_fields: Dict[str, str],
    ) -> np.ndarray:
        """Join geometry channel reach lengths to ordered result cross sections.

        HEC-RAS stores the downstream channel reach length on geometry cross
        sections, not in the steady output block. Result rows use ``Station``
        while geometry rows use ``RS`` in the supported 6.x layouts, so the
        join is performed on the complete river/reach/station identity.

        Non-finite and HEC-RAS sentinel lengths are normalized to zero, matching
        the value returned by established Controller-based ras2fim workflows.
        """
        geometry_path = "Geometry/Cross Sections/Attributes"
        if geometry_path not in hdf_file:
            return np.full(len(result_attributes), np.nan, dtype=float)

        geometry_attributes = read_typed(hdf_file[geometry_path])
        field_names = geometry_attributes.dtype.names or ()
        field_lookup = {name.strip().lower(): name for name in field_names}
        geometry_fields = {
            "river": field_lookup.get("river"),
            "reach": field_lookup.get("reach"),
            "station": field_lookup.get("rs") or field_lookup.get("station"),
            "length": (
                field_lookup.get("len channel")
                or field_lookup.get("length channel")
                or field_lookup.get("channel length")
            ),
        }
        missing = [name for name, field in geometry_fields.items() if field is None]
        if missing:
            logger.debug(
                "Geometry cross-section attributes do not expose channel lengths; "
                "missing fields: %s",
                ", ".join(missing),
            )
            return np.full(len(result_attributes), np.nan, dtype=float)

        def decode(value) -> str:
            if isinstance(value, (bytes, np.bytes_)):
                return value.decode("utf-8", errors="replace").rstrip("\x00").strip()
            return str(value).rstrip("\x00").strip()

        lengths_by_identity = {}
        for item in geometry_attributes:
            identity = tuple(
                decode(item[geometry_fields[name]])
                for name in ("river", "reach", "station")
            )
            if identity in lengths_by_identity:
                raise ValueError(
                    "Duplicate geometry cross-section identity while joining "
                    f"channel lengths: {identity}"
                )
            value = float(item[geometry_fields["length"]])
            if not np.isfinite(value) or abs(value) > 1e20:
                value = 0.0
            lengths_by_identity[identity] = value

        ordered_lengths = []
        for item in result_attributes:
            identity = tuple(
                decode(item[result_fields[name]])
                for name in ("river", "reach", "station")
            )
            if identity not in lengths_by_identity:
                raise ValueError(
                    "Steady result cross section is absent from geometry "
                    f"attributes: {identity}"
                )
            ordered_lengths.append(lengths_by_identity[identity])
        return np.asarray(ordered_lengths, dtype=float)

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_steady_encroachment_stations(
        hdf_path: Union[str, Path],
        profile_name: str,
    ) -> Optional[pd.DataFrame]:
        """Read stored steady encroachment stations for an exact profile name.

        Args:
            hdf_path: Computed steady plan HDF path or project plan number.
            profile_name: Exact, unique stored profile name.

        Returns:
            DataFrame with ``river``, ``reach``, ``station``, ``encr_sta_l``
            and ``encr_sta_r``, preserving result-owned identities and stored
            NaNs. Returns None when no station dataset exists; this means
            unavailable evidence, not a successful floodway validation.
            Station values retain the native model's length units.

        Raises:
            ValueError: Present data has missing paired arrays, malformed or
                ambiguous axes/identities, non-real station dtypes, infinite
                station values, or a missing/nonunique profile.

        Notes:
            Supports paired Additional Variables arrays and qualified legacy
            combined layouts. Does not infer encroachment methods, hydraulic
            acceptance, or stations for structures absent from these arrays.
        """
        base = 'Results/Steady/Output/Output Blocks/Base Output/Steady Profiles'
        result_attrs = 'Results/Steady/Output/Geometry Info/Cross Section Attributes'
        geometry_attrs = 'Geometry/Cross Sections/Attributes'

        def decode(value):
            return value.decode('utf-8').strip() if isinstance(value, bytes) else str(value).strip()

        try:
            with h5py.File(hdf_path, 'r') as hdf:
                def read_dataset(path):
                    dataset = hdf[path]
                    if not isinstance(dataset, h5py.Dataset):
                        raise ValueError(f'expected a dataset at {path}')
                    return np.asarray(read_typed(dataset))

                def validate_stations(values, path):
                    if values.dtype.kind not in 'fiu':
                        raise ValueError(f'stations must have real numeric dtype at {path}')
                    if np.isinf(values).any():
                        raise ValueError(f'infinite encroachment stations at {path}')

                paired = f'{base}/Cross Sections/Additional Variables'
                left_path = f'{paired}/Encroachment Station Left'
                right_path = f'{paired}/Encroachment Station Right'
                has_left, has_right = left_path in hdf, right_path in hdf
                combined_path = next((path for path in (
                    f'{base}/Cross Sections/Encroachment Stations',
                    'Results/Steady/Output/Cross Sections/Encroachment Stations',
                    'Geometry/Cross Sections/Encroachment Stations',
                ) if path in hdf), None)
                if not has_left and not has_right and combined_path is None:
                    logger.debug("No encroachment station datasets in %s", hdf_path)
                    return None
                if has_left != has_right:
                    raise ValueError('missing paired Encroachment Station Left/Right dataset')

                profile_path = f'{base}/Profile Names'
                if profile_path not in hdf:
                    raise ValueError('missing steady profile names')
                names = read_dataset(profile_path)
                if names.ndim != 1 or names.dtype.kind not in 'SU':
                    raise ValueError('steady profile names must be a one-dimensional string dataset')
                profiles = [decode(name) for name in names]
                if profiles.count(profile_name) != 1:
                    raise ValueError(f'profile {profile_name!r} must occur exactly once')
                profile_idx = profiles.index(profile_name)

                # Result arrays must use result-owned identifiers. Equal row
                # counts do not prove alignment with the geometry table.
                attrs_path = (geometry_attrs if not has_left and
                              combined_path.startswith('Geometry/') else result_attrs)
                if attrs_path not in hdf:
                    raise ValueError(f'missing cross-section identifiers: {attrs_path}')
                xs_attrs = read_dataset(attrs_path)
                fields = {name.lower(): name for name in (xs_attrs.dtype.names or ())}
                station_field = fields.get('station') or fields.get('rs')
                if (xs_attrs.ndim != 1 or not station_field or
                        'river' not in fields or 'reach' not in fields):
                    raise ValueError(f'invalid cross-section identifiers: {attrs_path}')
                if any(xs_attrs.dtype.fields[field][0].kind not in 'SU'
                       for field in (fields['river'], fields['reach'], station_field)):
                    raise ValueError(f'cross-section identifier fields must have string dtype: {attrs_path}')
                identifiers = [
                    (decode(xs[fields['river']]), decode(xs[fields['reach']]),
                     decode(xs[station_field])) for xs in xs_attrs
                ]
                if len(set(identifiers)) != len(identifiers):
                    raise ValueError('duplicate cross-section identifiers')
                count = len(xs_attrs)

                if has_left:
                    left = read_dataset(left_path)
                    right = read_dataset(right_path)
                    validate_stations(left, left_path)
                    validate_stations(right, right_path)
                    expected = (len(profiles), count)
                    if left.shape != expected or right.shape != expected:
                        raise ValueError(
                            f'paired station shapes must be {expected}; '
                            f'got {left.shape} and {right.shape}'
                        )
                    left, right = left[profile_idx], right[profile_idx]
                else:
                    combined = read_dataset(combined_path)
                    validate_stations(combined, combined_path)
                    if combined.shape == (count, len(profiles), 2):
                        left, right = combined[:, profile_idx, 0], combined[:, profile_idx, 1]
                    elif len(profiles) == 1 and combined.shape == (count, 2):
                        left, right = combined[:, 0], combined[:, 1]
                    else:
                        raise ValueError(f'unsupported or ambiguous combined station shape {combined.shape}')

                records = [
                    {'river': river, 'reach': reach, 'station': station,
                     'encr_sta_l': float(left[i]), 'encr_sta_r': float(right[i])}
                    for i, (river, reach, station) in enumerate(identifiers)
                ]
                return pd.DataFrame(records, columns=[
                    'river', 'reach', 'station', 'encr_sta_l', 'encr_sta_r'
                ]).astype({'encr_sta_l': 'float64', 'encr_sta_r': 'float64'})
        except (OSError, KeyError, ValueError, TypeError) as exc:
            raise ValueError(
                f"Could not extract encroachment stations from {hdf_path} "
                f"for profile {profile_name!r}: {exc}"
            ) from exc

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_steady_wse(
        hdf_path: Path,
        profile_index: Optional[int] = None,
        profile_name: Optional[str] = None
    ) -> pd.DataFrame:
        """
        Extract water surface elevation (WSE) data for steady state profiles.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file
            profile_index (int, optional): Index of profile to extract (0-based). If None, extracts all profiles.
            profile_name (str, optional): Name of profile to extract (e.g., '1Pct'). If specified, overrides profile_index.

        Returns:
            pd.DataFrame: DataFrame containing WSE data with columns:
                - River: River name
                - Reach: Reach name
                - Station: Cross section river station
                - Profile: Profile name (if multiple profiles)
                - WSE: Water surface elevation (ft)

        Raises:
            FileNotFoundError: If the specified HDF file is not found
            KeyError: If steady state results or WSE data are not found
            ValueError: If profile_index or profile_name is invalid

        Example:
            >>> # Extract single profile by index
            >>> wse_df = HdfResultsPlan.get_steady_wse('01', profile_index=5)  # 100-year profile

            >>> # Extract single profile by name
            >>> wse_df = HdfResultsPlan.get_steady_wse('01', profile_name='1Pct')

            >>> # Extract all profiles
            >>> wse_df = HdfResultsPlan.get_steady_wse('01')
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                # Check if this is a steady state plan
                if "Results/Steady" not in hdf_file:
                    raise ValueError(f"HDF file does not contain steady state results: {hdf_path.name}")

                # Paths to data
                wse_path = "Results/Steady/Output/Output Blocks/Base Output/Steady Profiles/Cross Sections/Water Surface"
                profile_names_path = "Results/Steady/Output/Output Blocks/Base Output/Steady Profiles/Profile Names"

                # Check required paths exist
                if wse_path not in hdf_file:
                    raise KeyError(f"WSE data not found at: {wse_path}")
                # Get WSE dataset (shape: num_profiles × num_cross_sections)
                wse_ds = hdf_file[wse_path]
                wse_data = read_typed(wse_ds)
                num_profiles, num_xs = wse_data.shape

                # Get profile names
                if profile_names_path in hdf_file:
                    profile_names_raw = hdf_file[profile_names_path][()]
                    profile_names = [
                        name.decode('utf-8').strip() if isinstance(name, bytes) else str(name).strip()
                        for name in profile_names_raw
                    ]
                else:
                    # Fallback to numbered profiles
                    profile_names = [f"Profile_{i+1}" for i in range(num_profiles)]

                # Get cross section attributes
                xs_attrs, xs_fields = HdfResultsPlan._get_steady_cross_section_attributes(
                    hdf_file,
                    expected_count=num_xs,
                )

                # Determine which profiles to extract
                if profile_name is not None:
                    # Find profile by name
                    try:
                        profile_idx = profile_names.index(profile_name)
                    except ValueError:
                        raise ValueError(
                            f"Profile name '{profile_name}' not found. "
                            f"Available profiles: {profile_names}"
                        )
                    profiles_to_extract = [(profile_idx, profile_name)]

                elif profile_index is not None:
                    # Validate profile index
                    if profile_index < 0 or profile_index >= num_profiles:
                        raise ValueError(
                            f"Profile index {profile_index} out of range. "
                            f"Valid range: 0 to {num_profiles-1}"
                        )
                    profiles_to_extract = [(profile_index, profile_names[profile_index])]

                else:
                    # Extract all profiles
                    profiles_to_extract = list(enumerate(profile_names))

                # Build DataFrame
                rows = []
                for prof_idx, prof_name in profiles_to_extract:
                    wse_values = wse_data[prof_idx, :]

                    for xs_idx in range(num_xs):
                        river = xs_attrs[xs_idx][xs_fields['river']]
                        reach = xs_attrs[xs_idx][xs_fields['reach']]
                        station = xs_attrs[xs_idx][xs_fields['station']]

                        # Decode byte strings
                        river = river.decode('utf-8') if isinstance(river, bytes) else str(river)
                        reach = reach.decode('utf-8') if isinstance(reach, bytes) else str(reach)
                        station = station.decode('utf-8') if isinstance(station, bytes) else str(station)

                        row = {
                            'River': river.strip(),
                            'Reach': reach.strip(),
                            'Station': station.strip(),
                            'WSE': float(wse_values[xs_idx])
                        }

                        # Only add Profile column if extracting multiple profiles
                        if len(profiles_to_extract) > 1:
                            row['Profile'] = prof_name

                        rows.append(row)

                df = pd.DataFrame(rows)

                # Reorder columns
                if 'Profile' in df.columns:
                    df = df[['River', 'Reach', 'Station', 'Profile', 'WSE']]
                else:
                    df = df[['River', 'Reach', 'Station', 'WSE']]

                logger.debug(
                    f"Extracted WSE data for {len(profiles_to_extract)} profile(s), "
                    f"{num_xs} cross sections"
                )

                return df

        except FileNotFoundError:
            raise FileNotFoundError(
                f"HDF file not found: {hdf_path}. "
                f"See: https://rascommander.info/ras/user-guide/hdf-data-extraction/"
            )
        except KeyError as e:
            raise KeyError(f"Error accessing steady state WSE data: {str(e)}")
        except Exception as e:
            reraise_required(e)
            raise RuntimeError(f"Error reading steady state WSE data: {str(e)}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_steady_info(hdf_path: Path) -> pd.DataFrame:
        """
        Get steady flow attributes and metadata from HEC-RAS HDF plan file.

        Note:
            The input decorator accepts keyword-only ``ras_object`` for
            project-number resolution; it is not in the underlying signature.

        Args:
            hdf_path (Path): Path to HEC-RAS plan HDF file

        Returns:
            pd.DataFrame: DataFrame containing steady flow attributes including:
                - Program Name
                - Program Version
                - Type of Run
                - Run Time Window
                - Solution status
                - And other metadata attributes

        Raises:
            FileNotFoundError: If the specified HDF file is not found
            KeyError: If steady state results are not found
            ValueError: If the plan is not a steady state plan

        Example:
            >>> info_df = HdfResultsPlan.get_steady_info('01')
            >>> print(info_df['Solution'].values[0])
            'Steady Finished Successfully'
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                # Check if this is a steady state plan
                if "Results/Steady" not in hdf_file:
                    raise ValueError(f"HDF file does not contain steady state results: {hdf_path.name}")

                attrs_dict = {}

                # Get attributes from Results/Steady/Output
                output_path = "Results/Steady/Output"
                if output_path in hdf_file:
                    output_group = hdf_file[output_path]
                    for key, value in read_attrs(output_group).items():
                        if isinstance(value, bytes):
                            attrs_dict[key] = value.decode('utf-8')
                        else:
                            attrs_dict[key] = value

                # Get attributes from Results/Steady/Summary
                summary_path = "Results/Steady/Summary"
                if summary_path in hdf_file:
                    summary_group = hdf_file[summary_path]
                    for key, value in read_attrs(summary_group).items():
                        if isinstance(value, bytes):
                            attrs_dict[key] = value.decode('utf-8')
                        else:
                            attrs_dict[key] = value

                # Add flow file information from Plan Data
                plan_info_path = "Plan Data/Plan Information"
                if plan_info_path in hdf_file:
                    plan_info = read_attrs(hdf_file[plan_info_path])
                    for key in ['Flow Filename', 'Flow Title']:
                        if key in plan_info:
                            value = plan_info[key]
                            if isinstance(value, bytes):
                                attrs_dict[key] = value.decode('utf-8')
                            else:
                                attrs_dict[key] = value

                if not attrs_dict:
                    logger.warning("No steady state attributes found in HDF file")
                    return pd.DataFrame()

                logger.debug(f"Extracted {len(attrs_dict)} steady state attributes")
                return pd.DataFrame(attrs_dict, index=[0])

        except FileNotFoundError:
            raise FileNotFoundError(
                f"HDF file not found: {hdf_path}. "
                f"See: https://rascommander.info/ras/user-guide/hdf-data-extraction/"
            )
        except KeyError as e:
            raise KeyError(f"Error accessing steady state info: {str(e)}")
        except Exception as e:
            reraise_required(e)
            raise RuntimeError(f"Error reading steady state info: {str(e)}")

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_compute_messages(hdf_path: Path) -> str:
        """
        Read computation messages from HDF file with fallback to .txt file.

        Extracts computation messages from the HDF Results/Summary structure.
        This includes detailed information about the computation process,
        warnings, errors, convergence information, and performance metrics.

        If HDF path not found, falls back to .txt file extraction using RasControl.

        Args:
            hdf_path: Path to plan HDF file (or plan number string if using
                     standardize_input decorator, which resolves to HDF path)

        Returns:
            String containing computation messages, or empty string if unavailable

        Example:
            >>> from ras_commander import init_ras_project, HdfResultsPlan
            >>> init_ras_project(r"/path/to/project", "6.5")
            >>> msgs = HdfResultsPlan.get_compute_messages("01")
            >>> print(msgs)

        Note:
            Modern HEC-RAS versions (6.x+) store computation messages in HDF:
            /Results/Summary/Compute Messages (text)

            Older versions (pre-6.x) use .txt files which are accessed via
            fallback to RasControl.get_comp_msgs()

            Function naming follows HDF structure conventions (get_compute_messages)
            vs RasControl legacy naming (get_comp_msgs) to reflect technological lineage.
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                # Define HDF path for compute messages
                compute_msgs_path = "Results/Summary/Compute Messages (text)"

                # Check if path exists in HDF
                if compute_msgs_path not in hdf_file:
                    logger.debug(
                        f"Compute Messages not found in HDF at '{compute_msgs_path}', "
                        f"falling back to .txt file extraction"
                    )

                    # Fallback to .txt file using RasControl
                    try:
                        # Late import to avoid circular dependency
                        from ..RasControl import RasControl

                        # Extract plan info from HDF path
                        # e.g., "C:/path/BaldEagle.p10.hdf" -> use path for RasControl
                        txt_contents = RasControl.get_comp_msgs(hdf_path)
                        if txt_contents:
                            logger.debug(f"Successfully retrieved {len(txt_contents)} characters from .txt file")
                            return txt_contents
                    except Exception as e:
                        logger.debug(f".txt file fallback failed: {e}")

                    # Both methods failed
                    logger.debug(
                        f"No computation messages found in HDF or .txt sources for {hdf_path.name}"
                    )
                    return ""

                # Read dataset from HDF
                logger.debug(f"Reading computation messages from HDF: {hdf_path.name}")
                dataset = hdf_file[compute_msgs_path]
                data = read_typed(dataset)

                # Decode byte string to UTF-8
                if isinstance(data, bytes):
                    contents = data.decode('utf-8', errors='ignore')
                elif isinstance(data, np.ndarray) and len(data) > 0:
                    # Handle array of byte strings
                    if isinstance(data[0], bytes):
                        contents = data[0].decode('utf-8', errors='ignore')
                    else:
                        contents = str(data[0])
                else:
                    contents = str(data)

                logger.debug(f"Successfully extracted {len(contents)} characters from HDF")
                return contents

        except FileNotFoundError:
            logger.debug(f"HDF file not found: {hdf_path}")

            # Try .txt fallback
            try:
                from ..RasControl import RasControl
                txt_contents = RasControl.get_comp_msgs(hdf_path)
                if txt_contents:
                    logger.debug(
                        "HDF file not found, successfully retrieved computation messages from .txt file"
                    )
                    return txt_contents
            except Exception as e:
                logger.debug(f".txt file fallback failed: {e}")

            logger.debug(f"No computation messages found for {hdf_path.name}")
            return ""

        except Exception as e:
            reraise_required(e)
            logger.debug(f"Error reading computation messages from HDF: {str(e)}")

            # Try .txt fallback on any HDF error
            try:
                from ..RasControl import RasControl
                txt_contents = RasControl.get_comp_msgs(hdf_path)
                if txt_contents:
                    logger.debug(
                        "HDF extraction failed, successfully retrieved computation messages from .txt file"
                    )
                    return txt_contents
            except Exception as fallback_error:
                logger.debug(f".txt file fallback failed: {fallback_error}")

            logger.debug(f"No computation messages found for {hdf_path.name}")
            return ""

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_compute_messages_hdf_only(hdf_path: Path) -> str:
        """
        Extract compute messages from HDF file or .txt files (no RasControl fallback).

        This method reads computation messages without using RasControl/COM interface,
        making it suitable for automated workflows where COM locking is problematic.

        Args:
            hdf_path: Path to plan HDF file (or plan number string if using
                     standardize_input decorator, which resolves to HDF path)

        Returns:
            str: Compute messages text, or empty string if unavailable

        Example:
            >>> from ras_commander import init_ras_project, HdfResultsPlan
            >>> init_ras_project(r"/path/to/project", "6.5")
            >>> msgs = HdfResultsPlan.get_compute_messages_hdf_only("01")
            >>> print(msgs)

        Note:
            Falls back to .txt files on disk but NEVER uses RasControl.
            Order of attempts:
            1. HDF Results/Summary/Compute Messages (text)
            2. {plan_file}.computeMsgs.txt (HEC-RAS 6.x+)
            3. {plan_file}.comp_msgs.txt (HEC-RAS 5.x)
        """
        # Attempt 1: Read from HDF file
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                compute_msgs_path = "Results/Summary/Compute Messages (text)"

                if compute_msgs_path in hdf_file:
                    logger.debug(f"Reading computation messages from HDF: {hdf_path.name}")
                    dataset = hdf_file[compute_msgs_path]
                    data = read_typed(dataset)

                    # Decode byte string to UTF-8
                    if isinstance(data, bytes):
                        contents = data.decode('utf-8', errors='ignore')
                    elif isinstance(data, np.ndarray) and len(data) > 0:
                        # Handle array of byte strings
                        if isinstance(data[0], bytes):
                            contents = data[0].decode('utf-8', errors='ignore')
                        else:
                            contents = str(data[0])
                    else:
                        contents = str(data)

                    logger.debug(f"Successfully extracted {len(contents)} characters from HDF")
                    return contents
                else:
                    logger.debug(
                        f"Compute Messages not found in HDF at '{compute_msgs_path}', "
                        f"trying .txt file fallbacks"
                    )
        except FileNotFoundError:
            logger.debug(f"HDF file not found: {hdf_path}")
        except Exception as e:
            reraise_required(e)
            logger.debug(f"Error reading computation messages from HDF: {str(e)}")

        # Attempt 2: Read .computeMsgs.txt file (HEC-RAS 6.x+)
        try:
            # Convert HDF path to .computeMsgs.txt path
            # e.g., "plan.p01.hdf" -> "plan.p01.computeMsgs.txt"
            txt_path_6x = Path(str(hdf_path).replace('.hdf', '.computeMsgs.txt'))
            if txt_path_6x.exists():
                contents = txt_path_6x.read_text(encoding='utf-8', errors='ignore')
                logger.debug(f"Successfully read {len(contents)} characters from {txt_path_6x.name}")
                return contents
            else:
                logger.debug(f".computeMsgs.txt file not found: {txt_path_6x}")
        except Exception as e:
            logger.debug(f"Error reading .computeMsgs.txt file: {str(e)}")

        # Attempt 3: Read .comp_msgs.txt file (HEC-RAS 5.x)
        try:
            # Convert HDF path to .comp_msgs.txt path
            # e.g., "plan.p01.hdf" -> "plan.p01.comp_msgs.txt"
            txt_path_5x = Path(str(hdf_path).replace('.hdf', '.comp_msgs.txt'))
            if txt_path_5x.exists():
                contents = txt_path_5x.read_text(encoding='utf-8', errors='ignore')
                logger.debug(f"Successfully read {len(contents)} characters from {txt_path_5x.name}")
                return contents
            else:
                logger.debug(f".comp_msgs.txt file not found: {txt_path_5x}")
        except Exception as e:
            logger.debug(f"Error reading .comp_msgs.txt file: {str(e)}")

        # All methods failed - return empty string (no RasControl fallback)
        logger.debug(f"No computation messages found for {hdf_path.name} (HDF-only mode)")
        return ""

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def get_steady_results(hdf_path: Path) -> pd.DataFrame:
        """
        Extract steady state profile results from HEC-RAS HDF file.

        This function extracts all key hydraulic results for steady state
        profiles in a single call, matching the schema of RasControl.get_steady_results()
        for consistency between COM and HDF-based workflows.

        Parameters
        ----------
        hdf_path : Path
            Path to HEC-RAS plan HDF file (.p##.hdf)

        Returns
        -------
        pd.DataFrame
            Steady state results with one row per cross-section per profile.

            **Schema:**

            +----------------+----------+---------------------------------------+
            | Column         | Type     | Description                           |
            +================+==========+=======================================+
            | river          | str      | River name                            |
            +----------------+----------+---------------------------------------+
            | reach          | str      | Reach name                            |
            +----------------+----------+---------------------------------------+
            | node_id        | str      | Cross section river station           |
            +----------------+----------+---------------------------------------+
            | profile        | str      | Profile name (e.g., "PF 1", "1Pct")   |
            +----------------+----------+---------------------------------------+
            | wsel           | float    | Water surface elevation (ft or m)     |
            +----------------+----------+---------------------------------------+
            | velocity       | float    | Channel velocity (ft/s or m/s)        |
            +----------------+----------+---------------------------------------+
            | flow           | float    | Total flow (cfs or cms)               |
            +----------------+----------+---------------------------------------+
            | froude         | float    | Channel Froude number (dimensionless) |
            +----------------+----------+---------------------------------------+
            | energy         | float    | Energy grade elevation (ft or m)      |
            +----------------+----------+---------------------------------------+
            | max_depth      | float    | Maximum total depth (ft or m)         |
            +----------------+----------+---------------------------------------+
            | hydraulic_depth| float    | Channel hydraulic depth (ft or m)     |
            +----------------+----------+---------------------------------------+
            | channel_length | float    | Downstream channel reach length       |
            +----------------+----------+---------------------------------------+
            | min_ch_el      | float    | Minimum channel elevation (ft or m)   |
            +----------------+----------+---------------------------------------+
            | top_width      | float    | Total top width (ft or m)             |
            +----------------+----------+---------------------------------------+
            | area           | float    | Total flow area (sq ft or sq m)       |
            +----------------+----------+---------------------------------------+
            | eg_slope       | float    | Energy grade slope (ft/ft or m/m)     |
            +----------------+----------+---------------------------------------+
            | friction_slope | float    | Friction slope (ft/ft or m/m)         |
            +----------------+----------+---------------------------------------+

        Raises
        ------
        ValueError
            If the HDF file does not contain steady state results.

        Notes
        -----
        **Comparison with RasControl.get_steady_results():**

        This HDF-based method provides the same schema as the COM-based
        RasControl.get_steady_results(), plus channel reach length and
        additional hydraulic variables (hydraulic_depth, top_width, area,
        eg_slope, friction_slope) that are readily available in the HDF file.

        ``max_depth`` is read from HEC-RAS ``Maximum Depth Total``. Older HDFs
        without that dataset fall back to ``Hydraulic Depth Channel`` and
        record the selected dataset in ``df.attrs['max_depth_source']``.

        ``energy`` uses the primary Cross Sections/Energy Grade dataset, with
        Additional Variables/Energy Grade as a fallback only when the primary
        dataset is absent. Optional profile outputs, including ``froude`` and
        ``min_ch_el``, remain NaN when their datasets are not stored. No Froude
        number or minimum channel elevation is inferred from other quantities.

        ``df.attrs['column_sources']`` maps optional profile-output columns to
        their selected HDF dataset paths, or None when no source is available.
        ``df.attrs['unavailable_columns']`` lists those columns with no source;
        one summarized warning names the missing datasets. A stored array that
        contains only NaNs still has a source and is not listed as unavailable.
        Existing ``max_depth_source`` and ``channel_length_source`` attributes
        are retained. Present datasets with incorrect shapes raise ValueError.

        **Performance:**

        This method is significantly faster than COM-based extraction
        since it reads directly from the HDF file without opening HEC-RAS.

        Examples
        --------
        Extract all steady results:

        >>> from ras_commander import init_ras_project, HdfResultsPlan
        >>> init_ras_project("/path/to/project", "7.0")
        >>> df = HdfResultsPlan.get_steady_results("01")
        >>> df.to_csv('steady_results.csv', index=False)

        Filter by profile:

        >>> profile_1 = df[df['profile'] == 'PF 1']

        Plot water surface profile:

        >>> import matplotlib.pyplot as plt
        >>> plt.plot(profile_1['node_id'].astype(float), profile_1['wsel'])
        >>> plt.xlabel('Station')
        >>> plt.ylabel('Water Surface Elevation (ft)')

        See Also
        --------
        RasControl.get_steady_results : COM-based steady results extraction
        is_steady_plan : Check if plan contains steady results
        get_steady_profile_names : Get list of profile names
        """
        try:
            with h5py.File(hdf_path, 'r') as hdf_file:
                if "Results/Steady" not in hdf_file:
                    raise ValueError(
                        f"HDF file does not contain steady state results: {hdf_path.name}\n"
                        "Ensure this is a steady flow plan that has been computed."
                    )

                # Paths
                base_path = "Results/Steady/Output/Output Blocks/Base Output/Steady Profiles"
                xs_path = f"{base_path}/Cross Sections"
                add_vars_path = f"{xs_path}/Additional Variables"
                profile_names_path = f"{base_path}/Profile Names"

                # Get profile names
                if profile_names_path in hdf_file:
                    profile_names_raw = read_typed(hdf_file[profile_names_path])
                    profile_names = [
                        name.decode('utf-8').strip() if isinstance(name, bytes) else str(name).strip()
                        for name in profile_names_raw
                    ]
                else:
                    raise ValueError("Profile names not found in HDF file")

                # Get main variables (WSE, Flow)
                wse_data = np.asarray(
                    read_typed(hdf_file[f"{xs_path}/Water Surface"])
                )
                flow_data = np.asarray(read_typed(hdf_file[f"{xs_path}/Flow"]))
                if wse_data.ndim != 2:
                    raise ValueError(
                        "Steady Water Surface dataset must be a 2D "
                        "profile-by-cross-section array"
                    )
                if flow_data.shape != wse_data.shape:
                    raise ValueError(
                        "Steady Flow dataset shape does not match Water Surface: "
                        f"{flow_data.shape} != {wse_data.shape}"
                    )
                num_profiles, num_xs = wse_data.shape
                if len(profile_names) != num_profiles:
                    raise ValueError(
                        "Steady profile-name count does not match result rows: "
                        f"{len(profile_names)} != {num_profiles}"
                    )
                xs_attrs, xs_fields = HdfResultsPlan._get_steady_cross_section_attributes(
                    hdf_file,
                    expected_count=num_xs,
                )
                channel_length_data = HdfResultsPlan._get_steady_channel_lengths(
                    hdf_file,
                    xs_attrs,
                    xs_fields,
                )

                # Missing optional variables are returned as null values. Do
                # not infer a cross-section join from legacy packed arrays;
                # their axis ordering and row coverage vary by HEC-RAS version.
                column_sources = {}
                optional_paths = {}

                def get_optional_var(column, var_name, paths=None):
                    paths = paths or [f"{add_vars_path}/{var_name}"]
                    optional_paths[column] = paths
                    column_sources[column] = None
                    for path in paths:
                        # Absence and shape are metadata; only a present,
                        # correctly shaped dataset is read (natively when
                        # selected). A malformed present dataset raises here in
                        # every backend mode and is never replaced by a
                        # fallback path; a native refusal propagates unchanged.
                        if path not in hdf_file:
                            continue
                        dataset = hdf_file[path]
                        expected_shape = (num_profiles, num_xs)
                        if dataset.shape != expected_shape:
                            raise ValueError(
                                f"Steady variable {var_name!r} has shape "
                                f"{dataset.shape}; expected {expected_shape}"
                            )
                        values = np.asarray(read_typed(dataset))
                        if values.shape != expected_shape:
                            raise ValueError(
                                f"Steady variable {var_name!r} has shape "
                                f"{values.shape}; expected {expected_shape}"
                            )
                        column_sources[column] = path
                        return values
                    return np.full((num_profiles, num_xs), np.nan)

                velocity_data = get_optional_var('velocity', 'Velocity Channel')
                energy_data = get_optional_var('energy', 'Energy Grade', paths=[
                    f"{xs_path}/Energy Grade",
                    f"{add_vars_path}/Energy Grade",
                ])
                froude_data = get_optional_var('froude', 'Froude # Channel')
                hydraulic_depth_data = get_optional_var('hydraulic_depth', 'Hydraulic Depth Channel')
                maximum_depth_path = f"{add_vars_path}/Maximum Depth Total"
                if maximum_depth_path in hdf_file:
                    max_depth_data = get_optional_var('max_depth', 'Maximum Depth Total')
                    max_depth_source = 'Maximum Depth Total'
                else:
                    max_depth_data = hydraulic_depth_data
                    max_depth_source = 'Hydraulic Depth Channel (legacy fallback)'
                    column_sources['max_depth'] = column_sources['hydraulic_depth']
                    optional_paths['max_depth'] = [maximum_depth_path] + optional_paths['hydraulic_depth']
                min_ch_el_data = get_optional_var('min_ch_el', 'Min Ch El')
                top_width_data = get_optional_var('top_width', 'Top Width Total')
                area_data = get_optional_var('area', 'Area Flow Total')
                eg_slope_data = get_optional_var('eg_slope', 'EG Slope')
                friction_slope_data = get_optional_var('friction_slope', 'Friction Slope')

                # Build results DataFrame
                rows = []
                for prof_idx, prof_name in enumerate(profile_names):
                    for xs_idx in range(num_xs):
                        river = xs_attrs[xs_idx][xs_fields['river']]
                        reach = xs_attrs[xs_idx][xs_fields['reach']]
                        station = xs_attrs[xs_idx][xs_fields['station']]

                        # Decode byte strings
                        river = river.decode('utf-8').strip() if isinstance(river, bytes) else str(river).strip()
                        reach = reach.decode('utf-8').strip() if isinstance(reach, bytes) else str(reach).strip()
                        station = station.decode('utf-8').strip() if isinstance(station, bytes) else str(station).strip()

                        rows.append({
                            'river': river,
                            'reach': reach,
                            'node_id': station,
                            'profile': prof_name,
                            'wsel': float(wse_data[prof_idx, xs_idx]),
                            'velocity': float(velocity_data[prof_idx, xs_idx]),
                            'flow': float(flow_data[prof_idx, xs_idx]),
                            'froude': float(froude_data[prof_idx, xs_idx]),
                            'energy': float(energy_data[prof_idx, xs_idx]),
                            'max_depth': float(max_depth_data[prof_idx, xs_idx]),
                            'hydraulic_depth': float(hydraulic_depth_data[prof_idx, xs_idx]),
                            'channel_length': float(channel_length_data[xs_idx]),
                            'min_ch_el': float(min_ch_el_data[prof_idx, xs_idx]),
                            'top_width': float(top_width_data[prof_idx, xs_idx]),
                            'area': float(area_data[prof_idx, xs_idx]),
                            'eg_slope': float(eg_slope_data[prof_idx, xs_idx]),
                            'friction_slope': float(friction_slope_data[prof_idx, xs_idx]),
                        })

                df = pd.DataFrame(rows)
                df.attrs['max_depth_source'] = max_depth_source
                df.attrs['channel_length_source'] = (
                    'unavailable'
                    if np.isnan(channel_length_data).all()
                    else 'Geometry/Cross Sections/Attributes/Len Channel'
                )
                df.attrs['column_sources'] = column_sources
                unavailable = [
                    column for column in df.columns
                    if column in column_sources and column_sources[column] is None
                ]
                df.attrs['unavailable_columns'] = unavailable
                if unavailable:
                    logger.warning(
                        "Optional steady result datasets unavailable; columns remain NaN: %s",
                        "; ".join(
                            f"{column} ({' or '.join(path.rsplit('/', 1)[-1] for path in optional_paths[column])})"
                            for column in unavailable
                        ),
                    )
                logger.debug(f"Extracted steady results: {len(df)} rows "
                            f"({num_profiles} profiles x {num_xs} cross sections)")
                return df

        except Exception as e:
            logger.error(f"Error reading steady results: {str(e)}")
            raise

    @staticmethod
    @log_call
    @standardize_input(file_type='plan_hdf')
    def list_steady_variables(hdf_path: Path) -> Dict[str, List[str]]:
        """
        List all available steady state variables in the HDF file.

        This is a diagnostic function useful for exploring what data
        is available in a particular steady state results file.

        Parameters
        ----------
        hdf_path : Path
            Path to HEC-RAS plan HDF file

        Returns
        -------
        Dict[str, List[str]]
            Dictionary with keys:
            - 'cross_sections': Variables in Cross Sections group
            - 'additional': Variables in Additional Variables group
            - 'structures': Variables in Structures group (if present)

        Example
        -------
        >>> vars = HdfResultsPlan.list_steady_variables('01')
        >>> print(vars['additional'])
        ['Area Flow Channel', 'Velocity Channel', 'Top Width Total', ...]
        """
        try:
            result = {
                'cross_sections': [],
                'additional': [],
                'structures': []
            }

            with h5py.File(hdf_path, 'r') as hdf_file:
                if "Results/Steady" not in hdf_file:
                    logger.debug("No steady state results in this file")
                    return result

                base_path = "Results/Steady/Output/Output Blocks/Base Output/Steady Profiles"

                # Cross Sections variables
                xs_path = f"{base_path}/Cross Sections"
                if xs_path in hdf_file:
                    xs_group = hdf_file[xs_path]
                    for key in xs_group.keys():
                        if isinstance(xs_group[key], h5py.Dataset):
                            result['cross_sections'].append(key)

                # Additional Variables
                add_path = f"{xs_path}/Additional Variables"
                if add_path in hdf_file:
                    add_group = hdf_file[add_path]
                    for key in add_group.keys():
                        if isinstance(add_group[key], h5py.Dataset):
                            result['additional'].append(key)

                # Structures
                struct_path = f"{base_path}/Structures"
                if struct_path in hdf_file:
                    struct_group = hdf_file[struct_path]
                    for key in struct_group.keys():
                        if isinstance(struct_group[key], h5py.Dataset):
                            result['structures'].append(key)

                logger.debug(f"Found {len(result['cross_sections'])} XS vars, "
                            f"{len(result['additional'])} additional vars, "
                            f"{len(result['structures'])} structure vars")

                return result

        except Exception as e:
            logger.error(f"Error listing steady variables: {str(e)}")
            return {'cross_sections': [], 'additional': [], 'structures': []}
