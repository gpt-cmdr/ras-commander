"""
CheckProfiles - Multiple profile consistency validation.

Extracted from RasCheck.py for modular organization.
"""

from pathlib import Path
from typing import Dict, List, Optional, Union

import pandas as pd
import numpy as np
import h5py

from ..Decorators import standardize_input, log_call
from ..LoggingConfig import get_logger
from ..fast_hdf import reraise_required
from .types import Severity, FlowType, CheckMessage, CheckResults
from .thresholds import ValidationThresholds, get_default_thresholds
from .messages import get_message_template, get_help_text, format_message
from . import _utils

logger = get_logger(__name__)


class CheckProfiles:
    """Multiple profile consistency validation."""

    @staticmethod
    @log_call
    def check_profiles(
        plan_hdf: Path,
        profiles: List[str],
        thresholds: Optional[ValidationThresholds] = None
    ) -> CheckResults:
        """
        Check multiple profile consistency.

        Validates:
        - MP_WS_01/02: Water surface elevation ordering between profiles
        - MP_Q_01: Discharge ordering between profiles
        - MP_TW_01: Top width ordering between profiles
        - PF_TW_01: Top width significant decrease (>20%) between profiles
        - PF_VEL_01: Velocity ordering between profiles
        - PF_EG_01: Energy grade line ordering between profiles

        Args:
            plan_hdf: Path to plan HDF file
            profiles: List of profile names to compare, in any order
            thresholds: Custom ValidationThresholds (uses defaults if None)

        Returns:
            CheckResults with profiles check messages and summary DataFrame

        Notes:
            - Profiles are ordered from most to least severe before comparison,
              using the return period or exceedance percentage in their names, or
              median discharge when a name states neither
            - Lower frequency (more severe) events should have:
              - Higher WSE
              - Higher discharge
              - Wider top width
              - Higher velocity (typically)
              - Higher energy grade elevation
        """
        from ..hdf.HdfResultsPlan import HdfResultsPlan

        results = CheckResults()
        messages = []

        if thresholds is None:
            thresholds = get_default_thresholds()

        p_thresholds = thresholds.profiles

        if len(profiles) < 2:
            # Need at least 2 profiles to compare
            results.messages = messages
            results.profiles_summary = pd.DataFrame()
            return results

        # Get steady results
        try:
            plan_hdf = Path(plan_hdf)
            steady_results = HdfResultsPlan.get_steady_results(plan_hdf)
        except Exception as e:
            reraise_required(e)
            logger.error("Failed to read steady results for profile checks")
            logger.debug("Profile steady-results read failure for %s: %s", plan_hdf, e)
            msg = CheckMessage(
                message_id="SYS_002",
                severity=Severity.ERROR,
                check_type="SYSTEM",
                message=f"Failed to read steady results for profiles check: {e}"
            )
            results.messages.append(msg)
            return results

        if steady_results.empty:
            results.messages = messages
            results.profiles_summary = pd.DataFrame()
            return results

        # Compare from most severe to least severe, whatever order was given
        profiles = _utils.order_profiles_by_severity(profiles, steady_results)

        # Filter to only requested profiles
        steady_results = steady_results[steady_results['profile'].isin(profiles)]

        # Get unique cross sections
        xs_list = steady_results[['river', 'reach', 'node_id']].drop_duplicates()

        summary_data = []

        for _, xs_row in xs_list.iterrows():
            river = xs_row['river']
            reach = xs_row['reach']
            station = xs_row['node_id']

            # Get results for this XS across all profiles
            xs_results = steady_results[
                (steady_results['river'] == river) &
                (steady_results['reach'] == reach) &
                (steady_results['node_id'] == station)
            ].set_index('profile')

            xs_summary = {
                'River': river,
                'Reach': reach,
                'RS': station,
                'issues': []
            }

            # Compare consecutive profiles
            for i in range(len(profiles) - 1):
                profile_low = profiles[i]      # Lower frequency (more severe)
                profile_high = profiles[i + 1]  # Higher frequency (less severe)

                if profile_low not in xs_results.index or profile_high not in xs_results.index:
                    continue

                # Get values
                wse_low = xs_results.loc[profile_low, 'wsel']
                wse_high = xs_results.loc[profile_high, 'wsel']
                flow_low = xs_results.loc[profile_low, 'flow']
                flow_high = xs_results.loc[profile_high, 'flow']
                tw_low = xs_results.loc[profile_low, 'top_width']
                tw_high = xs_results.loc[profile_high, 'top_width']

                # MP_WS_01: WSE ordering check (lower frequency should have higher WSE)
                if not pd.isna(wse_low) and not pd.isna(wse_high):
                    wse_diff = wse_low - wse_high
                    if wse_diff < -p_thresholds.wse_order_tolerance_ft:
                        # Higher frequency profile has higher WSE - unusual
                        msg = CheckMessage(
                            message_id="MP_WS_01",
                            severity=Severity.WARNING,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("MP_WS_01",
                                profile_low=profile_low,
                                profile_high=profile_high,
                                station=station),
                            help_text=get_help_text("MP_WS_01"),
                            value=wse_diff
                        )
                        messages.append(msg)
                        xs_summary['issues'].append("MP_WS_01")

                    # MP_WS_02: WSE nearly equal
                    elif abs(wse_diff) < p_thresholds.wse_order_tolerance_ft:
                        msg = CheckMessage(
                            message_id="MP_WS_02",
                            severity=Severity.INFO,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("MP_WS_02",
                                profile_low=profile_low,
                                profile_high=profile_high,
                                station=station),
                            help_text=get_help_text("MP_WS_02"),
                            value=wse_diff
                        )
                        messages.append(msg)

                # MP_Q_01: Discharge ordering check
                if not pd.isna(flow_low) and not pd.isna(flow_high):
                    if flow_low < flow_high * 0.99:  # Allow 1% tolerance
                        msg = CheckMessage(
                            message_id="MP_Q_01",
                            severity=Severity.WARNING,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("MP_Q_01",
                                profile_low=profile_low,
                                profile_high=profile_high,
                                station=station),
                            help_text=get_help_text("MP_Q_01"),
                            value=flow_low - flow_high
                        )
                        messages.append(msg)
                        xs_summary['issues'].append("MP_Q_01")

                # MP_TW_01: Top width ordering check
                if not pd.isna(tw_low) and not pd.isna(tw_high):
                    if tw_low < tw_high * 0.95:  # Allow 5% tolerance
                        msg = CheckMessage(
                            message_id="MP_TW_01",
                            severity=Severity.INFO,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("MP_TW_01",
                                profile_low=profile_low,
                                profile_high=profile_high,
                                station=station),
                            help_text=get_help_text("MP_TW_01"),
                            value=tw_low - tw_high
                        )
                        messages.append(msg)
                        xs_summary['issues'].append("MP_TW_01")

                # PF_TW_01: Top width significant decrease check (>20%)
                if not pd.isna(tw_low) and not pd.isna(tw_high) and tw_high > 0:
                    tw_decrease_pct = (tw_high - tw_low) / tw_high * 100
                    if tw_decrease_pct > 20.0:  # More than 20% decrease
                        msg = CheckMessage(
                            message_id="PF_TW_01",
                            severity=Severity.WARNING,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("PF_TW_01",
                                pct=tw_decrease_pct,
                                profile_low=profile_low,
                                tw_low=tw_low,
                                profile_high=profile_high,
                                tw_high=tw_high,
                                station=station),
                            help_text=get_help_text("PF_TW_01"),
                            value=tw_decrease_pct
                        )
                        messages.append(msg)
                        xs_summary['issues'].append("PF_TW_01")

                # Get velocity and energy data if available
                vel_low = xs_results.loc[profile_low, 'velocity'] if 'velocity' in xs_results.columns else np.nan
                vel_high = xs_results.loc[profile_high, 'velocity'] if 'velocity' in xs_results.columns else np.nan
                eg_low = xs_results.loc[profile_low, 'energy'] if 'energy' in xs_results.columns else np.nan
                eg_high = xs_results.loc[profile_high, 'energy'] if 'energy' in xs_results.columns else np.nan

                # PF_VEL_01: Velocity ordering check
                # Lower frequency (more severe) events should typically have higher velocity
                if not pd.isna(vel_low) and not pd.isna(vel_high):
                    if vel_low < vel_high * 0.95:  # Lower frequency has lower velocity (5% tolerance)
                        msg = CheckMessage(
                            message_id="PF_VEL_01",
                            severity=Severity.WARNING,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("PF_VEL_01",
                                profile_low=profile_low,
                                vel_low=vel_low,
                                profile_high=profile_high,
                                vel_high=vel_high,
                                station=station),
                            help_text=get_help_text("PF_VEL_01"),
                            value=vel_low - vel_high
                        )
                        messages.append(msg)
                        xs_summary['issues'].append("PF_VEL_01")

                # PF_EG_01: Energy grade ordering check
                # Lower frequency (more severe) events should have higher energy grade
                if not pd.isna(eg_low) and not pd.isna(eg_high):
                    if eg_low < eg_high - p_thresholds.wse_order_tolerance_ft:
                        msg = CheckMessage(
                            message_id="PF_EG_01",
                            severity=Severity.WARNING,
                            check_type="PROFILES",
                            river=river,
                            reach=reach,
                            station=station,
                            message=format_message("PF_EG_01",
                                profile_low=profile_low,
                                eg_low=eg_low,
                                profile_high=profile_high,
                                eg_high=eg_high,
                                station=station),
                            help_text=get_help_text("PF_EG_01"),
                            value=eg_low - eg_high
                        )
                        messages.append(msg)
                        xs_summary['issues'].append("PF_EG_01")

            summary_data.append(xs_summary)

        # =====================================================================
        # Starting WSE Method Validation Checks
        # NOTE: Only applicable to unsteady flow plans. For steady flow,
        # boundary conditions are per-profile and stored in the .f## file,
        # not in the HDF. The "starting WSE" concept applies to unsteady
        # flow initial conditions at simulation start time.
        # =====================================================================
        from ..hdf.HdfPlan import HdfPlan

        # Detect flow type - only run starting WSE checks for unsteady plans
        flow_type = _utils.detect_flow_type(plan_hdf)

        # Skip starting WSE validation for steady flow plans
        if flow_type == FlowType.STEADY:
            logger.debug("Skipping starting WSE validation for steady flow plan (BCs are per-profile in .f## file)")
        elif flow_type == FlowType.GEOMETRY_ONLY:
            logger.debug("Skipping starting WSE validation for geometry-only plan (no results)")
        else:
            # Unsteady flow - run starting WSE validation
            try:
                # Initialization decides the unsteady method; each boundary is screened.
                wse_method_info = HdfPlan.get_starting_wse_method(plan_hdf)
                messages.extend(CheckProfiles._starting_condition_messages(wse_method_info))

            except Exception as e:
                reraise_required(e)
                logger.debug(f"Could not validate starting WSE method: {e}")

        results.messages = messages
        if summary_data:
            summary_df = pd.DataFrame(summary_data)
            summary_df['issues'] = summary_df['issues'].apply(lambda x: ', '.join(x) if x else '')
            results.profiles_summary = summary_df

        return results

    @staticmethod
    def _starting_condition_messages(info: dict) -> List[CheckMessage]:
        """PF_IC_* messages from :meth:`HdfPlan.get_starting_wse_method`.

        - PF_IC_00 (WARNING): ``method`` is ``"Unknown"``/``"Error"``, i.e. the
          initialization (unsteady ``Startup Mode``) could not be determined.
          A known initialization (``"Computed"``, ``"Restart File"``) does not
          need a water-surface boundary.
        - Every entry of ``boundaries`` is screened on its own, with its
          river/reach/station and location: PF_IC_02 (normal-depth slope below
          0.0001 or above 0.1), PF_IC_01 (Known WS outside -100..10000),
          PF_IC_03 (critical depth, INFO).
        """
        messages: List[CheckMessage] = []
        method = info.get('method', 'Unknown')
        if method in ('Unknown', 'Error'):
            reason = info.get('note') or info.get('error') or 'Unknown reason'
            messages.append(CheckMessage(
                message_id="PF_IC_00",
                severity=Severity.WARNING,
                check_type="PROFILES",
                message=f"Starting WSE method could not be determined: {reason}",
                help_text="Verify the unsteady initial conditions (restart file or initial flows) "
                          "are defined in the unsteady flow file."
            ))

        for boundary in info.get('boundaries') or []:
            river = boundary.get('river') or ''
            reach = boundary.get('reach') or ''
            station = boundary.get('rs') or boundary.get('bc_line') or ''
            label = boundary.get('location')
            if not label:
                label = f"{river}/{reach}"
                if boundary.get('profile_name'):
                    label += f" profile {boundary['profile_name']}"
            kind = boundary.get('type')

            if kind == 'Normal Depth' and boundary.get('slope') is not None:
                slope = float(boundary['slope'])
                problem = None
                if abs(slope) < 0.0001:
                    problem = ("may be too flat for convergence",
                               "Very flat slopes (< 0.0001) may cause convergence issues. "
                               "Verify slope is appropriate for channel.", "0.0001")
                elif abs(slope) > 0.1:
                    problem = ("may be too steep",
                               "Very steep slopes (> 0.1) are unusual. "
                               "Verify slope is appropriate for channel.", "0.1")
                if problem:
                    messages.append(CheckMessage(
                        message_id="PF_IC_02",
                        severity=Severity.WARNING,
                        check_type="PROFILES",
                        river=river,
                        reach=reach,
                        station=station,
                        message=f"Normal depth slope ({slope:.6f}) at {label} {problem[0]}",
                        help_text=problem[1],
                        value=abs(slope),
                        threshold=problem[2]
                    ))

            elif kind == 'Known WS' and boundary.get('wse') is not None:
                known_wse = float(boundary['wse'])
                if known_wse < -100 or known_wse > 10000:
                    messages.append(CheckMessage(
                        message_id="PF_IC_01",
                        severity=Severity.WARNING,
                        check_type="PROFILES",
                        river=river,
                        reach=reach,
                        station=station,
                        message=f"Known WSE ({known_wse:.2f} ft) at {label} may be unreasonable "
                                "for starting water surface",
                        help_text="Known WSE should be within realistic elevation range for the project area.",
                        value=known_wse
                    ))

            elif kind == 'Critical Depth':
                messages.append(CheckMessage(
                    message_id="PF_IC_03",
                    severity=Severity.INFO,
                    check_type="PROFILES",
                    river=river,
                    reach=reach,
                    station=station,
                    message=f"Critical depth boundary at {label} - appropriate for steep slopes "
                            "and supercritical flow",
                    help_text="Critical depth is appropriate when Froude number > 1.0 (supercritical flow). "
                              "Verify flow regime is supercritical."
                ))
        return messages
