"""
RasUsgsCore - USGS Data Retrieval for ras-commander

Summary:
    Provides static methods for retrieving USGS gauge data via the modern dataretrieval.waterdata
    module. Supports flow and stage time series retrieval, gauge metadata extraction,
    and data availability checking.

Functions:
    retrieve_flow_data(site_id, start_datetime, end_datetime, data_type='iv'):
        Retrieve flow time series from USGS Water Data APIs for a site.
    retrieve_stage_data(site_id, start_datetime, end_datetime, data_type='iv'):
        Retrieve stage (water level) time series from USGS Water Data APIs for a site.
    get_gauge_metadata(site_id):
        Get comprehensive metadata for a USGS gauge (location, drainage area, etc.).
    check_data_availability(site_id, start_datetime, end_datetime, parameter='flow'):
        Check if data is available for a site and time period without downloading.

Parameter Codes:
    - Flow (discharge): '00060' (cubic feet per second)
    - Stage (gage height): '00065' (feet)

Data Types:
    - 'iv': Instantaneous values (15-min or hourly intervals)
    - 'dv': Daily values (daily mean)

Dependencies:
    Required external package:
        - dataretrieval: pip install dataretrieval

Lazy Loading:
    The dataretrieval package is only imported when USGS methods are called,
    ensuring minimal overhead for users who don't use this functionality.

Usage:
    from ras_commander.usgs import retrieve_flow_data, get_gauge_metadata

    # Get gauge metadata
    metadata = get_gauge_metadata("08074500")
    print(f"Station: {metadata['station_name']}")
    print(f"Drainage Area: {metadata['drainage_area_sqmi']} sq mi")

    # Retrieve flow data
    flow_df = retrieve_flow_data(
        site_id="08074500",
        start_datetime="2017-08-25",
        end_datetime="2017-09-02",
        data_type='iv'
    )
    print(flow_df.head())
"""

import sys
import os
from pathlib import Path
from typing import Optional, Union, Dict, Tuple, List
import logging

# Standard imports always needed
import pandas as pd
import numpy as np
from datetime import datetime

# Import decorator from parent package
from ..Decorators import log_call

logger = logging.getLogger(__name__)

# Module-level rate limiter for USGS API requests
# Default: 2 requests per second with burst of 10 (conservative)
# This helps prevent hitting API limits during sequential calls
_module_rate_limiter = None
_rate_limit_enabled = True  # Can be disabled for testing
_default_rps = 2.0  # Requests per second (conservative default)

def _get_rate_limiter():
    """Get or create the module-level rate limiter."""
    global _module_rate_limiter
    if _module_rate_limiter is None and _rate_limit_enabled:
        from .rate_limiter import UsgsRateLimiter
        _module_rate_limiter = UsgsRateLimiter(
            requests_per_second=_default_rps,
            burst_size=10
        )
        logger.debug(f"Initialized module rate limiter: {_default_rps} req/sec")
    return _module_rate_limiter

def _apply_rate_limit():
    """Apply rate limiting before making an API request."""
    limiter = _get_rate_limiter()
    if limiter:
        limiter.wait_if_needed()

def configure_rate_limit(requests_per_second: float = 2.0, enabled: bool = True):
    """
    Configure the module-level rate limiter for USGS API requests.

    Parameters
    ----------
    requests_per_second : float, default 2.0
        Maximum requests per second (conservative default).
        - 2.0 = very conservative (recommended for batch operations)
        - 5.0 = moderate (USGS recommendation without API key)
        - 10.0 = aggressive (recommended only with API key)
    enabled : bool, default True
        Whether to enable rate limiting. Set to False to disable.

    Example
    -------
    >>> from ras_commander.usgs.core import configure_rate_limit
    >>> configure_rate_limit(requests_per_second=5.0)  # Increase rate
    >>> configure_rate_limit(enabled=False)  # Disable rate limiting
    """
    global _module_rate_limiter, _rate_limit_enabled, _default_rps
    _rate_limit_enabled = enabled
    _default_rps = requests_per_second
    _module_rate_limiter = None  # Reset to create new limiter with new settings
    if enabled:
        logger.info(f"Rate limiting configured: {requests_per_second} requests/sec")
    else:
        logger.info("Rate limiting disabled")


class RasUsgsCore:
    """
    Static class for USGS data retrieval operations.

    Uses the dataretrieval package (lazy-loaded on first use) to access
    USGS National Water Information System (NWIS) web services.

    All methods are static and designed to be used without instantiation.

    Example:
        from ras_commander.usgs import RasUsgsCore

        # Retrieve flow data
        df = RasUsgsCore.retrieve_flow_data("08074500", "2017-08-25", "2017-09-02")
    """

    # Parameter codes for USGS NWIS
    PARAM_FLOW = '00060'  # Discharge, cubic feet per second
    PARAM_STAGE = '00065'  # Gage height, feet

    _dataretrieval_loaded = False
    _waterdata = None

    @staticmethod
    def _ensure_dataretrieval():
        """Ensure dataretrieval package is loaded (lazy loading)."""
        if RasUsgsCore._dataretrieval_loaded:
            return RasUsgsCore._waterdata

        try:
            from ._waterdata_adapter import _WaterDataAdapter as reader, _backend
            _backend()
            RasUsgsCore._waterdata = reader
            RasUsgsCore._dataretrieval_loaded = True
            logger.debug("dataretrieval package loaded successfully")
            return RasUsgsCore._waterdata
        except ImportError:
            raise ImportError(
                "dataretrieval is required for USGS data operations.\n"
                "Install with: pip install dataretrieval"
            )

    @staticmethod
    @log_call
    def retrieve_flow_data(
        site_id: str,
        start_datetime: Union[str, datetime],
        end_datetime: Union[str, datetime],
        data_type: str = 'iv'
    ) -> pd.DataFrame:
        """
        Retrieve flow (discharge) time series from USGS NWIS.

        Parameters
        ----------
        site_id : str
            USGS site number (e.g., "08074500" for Buffalo Bayou at Houston)
        start_datetime : str or datetime
            Start date/time in format "YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS"
        end_datetime : str or datetime
            End date/time in format "YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS"
        data_type : str, optional
            Data type to retrieve:
                - 'iv': Instantaneous values (15-min or hourly), default
                - 'dv': Daily values (daily mean)

        Returns
        -------
        pd.DataFrame
            DataFrame with 'datetime' index and 'value' column containing flow in cfs.
            Additional columns may include qualifiers and data quality codes.

        Raises
        ------
        ImportError
            If dataretrieval package is not installed
        ValueError
            If invalid data_type specified or no data available

        Examples
        --------
        >>> # Get instantaneous flow data for Hurricane Harvey
        >>> flow_df = RasUsgsCore.retrieve_flow_data(
        ...     site_id="08074500",
        ...     start_datetime="2017-08-25",
        ...     end_datetime="2017-09-02",
        ...     data_type='iv'
        ... )
        >>> print(f"Peak flow: {flow_df['value'].max():.0f} cfs")

        >>> # Get daily mean flow
        >>> daily_flow = RasUsgsCore.retrieve_flow_data(
        ...     site_id="08074500",
        ...     start_datetime="2017-08-01",
        ...     end_datetime="2017-09-30",
        ...     data_type='dv'
        ... )

        Notes
        -----
        - Flow units are always cubic feet per second (cfs)
        - Instantaneous data typically has 15-minute or 1-hour intervals
        - Not all sites have instantaneous data; use check_data_availability() first
        - DateTime returned is in UTC; may need timezone conversion for local time
        """
        reader = RasUsgsCore._ensure_dataretrieval()

        logger.debug(f"Retrieving flow data for site {site_id}, {start_datetime} to {end_datetime}")

        # Convert datetime objects to strings if needed
        if isinstance(start_datetime, datetime):
            start_datetime = start_datetime.isoformat()
        if isinstance(end_datetime, datetime):
            end_datetime = end_datetime.isoformat()

        try:
            if data_type.lower() == 'iv':
                # Instantaneous values
                data_df, metadata = reader.get_iv(
                    sites=site_id,
                    parameterCd=RasUsgsCore.PARAM_FLOW,
                    start=start_datetime,
                    end=end_datetime
                )
            elif data_type.lower() == 'dv':
                # Daily values
                data_df, metadata = reader.get_dv(
                    sites=site_id,
                    parameterCd=RasUsgsCore.PARAM_FLOW,
                    start=start_datetime,
                    end=end_datetime
                )
            else:
                raise ValueError(
                    f"Invalid data_type '{data_type}'. Must be 'iv' (instantaneous) or 'dv' (daily)."
                )

            if data_df.empty:
                logger.warning(f"No flow data available for site {site_id} in specified period")
                return pd.DataFrame(columns=['datetime', 'value'])

            # Standardize column names
            # dataretrieval returns columns like '00060_Mean' or '00060'
            value_col = [col for col in data_df.columns if RasUsgsCore.PARAM_FLOW in col][0]

            # Create standardized output
            result_df = pd.DataFrame({
                'datetime': data_df.index,
                'value': data_df[value_col].values
            })

            # Store metadata as dataframe attributes
            result_df.attrs['site_id'] = site_id
            result_df.attrs['parameter'] = 'flow'
            result_df.attrs['parameter_code'] = RasUsgsCore.PARAM_FLOW
            result_df.attrs['units'] = 'cfs'
            result_df.attrs['data_type'] = data_type
            result_df.attrs['metadata'] = metadata

            logger.debug(f"Retrieved {len(result_df)} flow records for site {site_id}")

            return result_df

        except Exception as e:
            logger.error(f"Error retrieving flow data for site {site_id}: {str(e)}")
            raise

    @staticmethod
    @log_call
    def retrieve_stage_data(
        site_id: str,
        start_datetime: Union[str, datetime],
        end_datetime: Union[str, datetime],
        data_type: str = 'iv'
    ) -> pd.DataFrame:
        """
        Retrieve stage (gage height) time series from USGS NWIS.

        Parameters
        ----------
        site_id : str
            USGS site number (e.g., "08074500")
        start_datetime : str or datetime
            Start date/time in format "YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS"
        end_datetime : str or datetime
            End date/time in format "YYYY-MM-DD" or "YYYY-MM-DD HH:MM:SS"
        data_type : str, optional
            Data type to retrieve:
                - 'iv': Instantaneous values (15-min or hourly), default
                - 'dv': Daily values (daily mean)

        Returns
        -------
        pd.DataFrame
            DataFrame with 'datetime' index and 'value' column containing stage in feet.
            Additional columns may include qualifiers and data quality codes.

        Raises
        ------
        ImportError
            If dataretrieval package is not installed
        ValueError
            If invalid data_type specified or no data available

        Examples
        --------
        >>> # Get instantaneous stage data
        >>> stage_df = RasUsgsCore.retrieve_stage_data(
        ...     site_id="08074500",
        ...     start_datetime="2017-08-25",
        ...     end_datetime="2017-09-02",
        ...     data_type='iv'
        ... )
        >>> print(f"Peak stage: {stage_df['value'].max():.2f} ft")

        Notes
        -----
        - Stage units are always feet above gage datum
        - Stage is relative to an arbitrary datum at each gauge
        - Not all flow gauges have stage data; check availability first
        - DateTime returned is in UTC; may need timezone conversion
        """
        reader = RasUsgsCore._ensure_dataretrieval()

        logger.debug(f"Retrieving stage data for site {site_id}, {start_datetime} to {end_datetime}")

        # Convert datetime objects to strings if needed
        if isinstance(start_datetime, datetime):
            start_datetime = start_datetime.isoformat()
        if isinstance(end_datetime, datetime):
            end_datetime = end_datetime.isoformat()

        try:
            if data_type.lower() == 'iv':
                # Instantaneous values
                data_df, metadata = reader.get_iv(
                    sites=site_id,
                    parameterCd=RasUsgsCore.PARAM_STAGE,
                    start=start_datetime,
                    end=end_datetime
                )
            elif data_type.lower() == 'dv':
                # Daily values
                data_df, metadata = reader.get_dv(
                    sites=site_id,
                    parameterCd=RasUsgsCore.PARAM_STAGE,
                    start=start_datetime,
                    end=end_datetime
                )
            else:
                raise ValueError(
                    f"Invalid data_type '{data_type}'. Must be 'iv' (instantaneous) or 'dv' (daily)."
                )

            if data_df.empty:
                logger.warning(f"No stage data available for site {site_id} in specified period")
                return pd.DataFrame(columns=['datetime', 'value'])

            # Standardize column names
            value_col = [col for col in data_df.columns if RasUsgsCore.PARAM_STAGE in col][0]

            # Create standardized output
            result_df = pd.DataFrame({
                'datetime': data_df.index,
                'value': data_df[value_col].values
            })

            # Store metadata as dataframe attributes
            result_df.attrs['site_id'] = site_id
            result_df.attrs['parameter'] = 'stage'
            result_df.attrs['parameter_code'] = RasUsgsCore.PARAM_STAGE
            result_df.attrs['units'] = 'feet'
            result_df.attrs['data_type'] = data_type
            result_df.attrs['metadata'] = metadata

            logger.debug(f"Retrieved {len(result_df)} stage records for site {site_id}")

            return result_df

        except Exception as e:
            logger.error(f"Error retrieving stage data for site {site_id}: {str(e)}")
            raise

    @staticmethod
    def _datum_code(value) -> Optional[str]:
        """Return the service-reported vertical datum code, or None when absent."""
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        text = str(value).strip()
        return text or None

    @staticmethod
    @log_call
    def get_gauge_metadata(site_id: str) -> Dict[str, any]:
        """
        Get comprehensive metadata for a USGS gauge station.

        Parameters
        ----------
        site_id : str
            USGS site number (e.g., "08074500")

        Returns
        -------
        dict
            Dictionary containing gauge metadata with keys:
                - site_id: USGS site number
                - station_name: Official station name
                - latitude: Latitude in decimal degrees (WGS84)
                - longitude: Longitude in decimal degrees (WGS84)
                - drainage_area_sqmi: Drainage area in square miles (if available)
                - gage_datum_ft: Gage datum elevation in feet (if available)
                - gage_datum_code: Vertical datum code of that elevation, e.g.
                  "NAVD88" or "NGVD29" (None when USGS does not record one)
                - state: State code (e.g., "TX")
                - county: County name
                - huc_cd: Hydrologic Unit Code
                - available_parameters: List of available parameter codes

        Raises
        ------
        ImportError
            If dataretrieval package is not installed
        ValueError
            If site_id is invalid or site not found

        Examples
        --------
        >>> metadata = RasUsgsCore.get_gauge_metadata("08074500")
        >>> print(f"Station: {metadata['station_name']}")
        >>> print(f"Location: ({metadata['latitude']}, {metadata['longitude']})")
        >>> print(f"Drainage Area: {metadata['drainage_area_sqmi']} sq mi")
        >>> print(f"Available Parameters: {metadata['available_parameters']}")

        Notes
        -----
        - Returns WGS84 coordinates suitable for use with HEC-RAS project matching
        - Drainage area is useful for comparing gauge representativeness
        - Not all fields may be available for all gauges
        """
        reader = RasUsgsCore._ensure_dataretrieval()

        logger.debug(f"Retrieving metadata for site {site_id}")

        try:
            # Get site information
            # Note: dataretrieval 1.1.0+ returns tuple (DataFrame, metadata_dict)
            result = reader.get_info(sites=site_id)
            if isinstance(result, tuple):
                site_info, _ = result  # Unpack tuple for newer versions
            else:
                site_info = result  # Handle older versions

            if site_info is None or site_info.empty:
                raise ValueError(f"Site {site_id} not found or invalid")

            # Extract first row (should only be one site)
            site = site_info.iloc[0]

            # Build standardized metadata dictionary
            metadata = {
                'site_id': site_id,
                'station_name': site.get('station_nm', 'Unknown'),
                'latitude': float(site.get('dec_lat_va', 0.0)),
                'longitude': float(site.get('dec_long_va', 0.0)),
                'drainage_area_sqmi': float(site.get('drain_area_va', 0.0)) if pd.notna(site.get('drain_area_va')) else None,
                'gage_datum_ft': float(site.get('alt_va', 0.0)) if pd.notna(site.get('alt_va')) else None,
                'gage_datum_code': RasUsgsCore._datum_code(site.get('alt_datum_cd')),
                'state': site.get('state_cd', ''),
                'county': site.get('county_nm', ''),
                'huc_cd': site.get('huc_cd', ''),
                'site_type': site.get('site_tp_cd', ''),
            }

            # Get available parameters by querying data availability
            try:
                # Apply rate limiting before API request

                # Query what data is available (without downloading full dataset)
                availability = reader.what_sites(
                    sites=site_id,
                    service='iv'  # Check instantaneous value availability
                )
                if not availability.empty and 'parm_cd' in availability.columns:
                    metadata['available_parameters'] = list(availability['parm_cd'].unique())
                else:
                    metadata['available_parameters'] = []
            except:
                metadata['available_parameters'] = []

            logger.debug(f"Retrieved metadata for {metadata['station_name']} (drainage area: {metadata['drainage_area_sqmi']} sq mi)")

            return metadata

        except Exception as e:
            logger.error(f"Error retrieving metadata for site {site_id}: {str(e)}")
            raise

    @staticmethod
    @log_call
    def check_data_availability(
        site_id: str,
        start_datetime: Union[str, datetime],
        end_datetime: Union[str, datetime],
        parameter: str = 'flow'
    ) -> Dict[str, any]:
        """
        Check if data is available for a site and time period without downloading full dataset.

        Parameters
        ----------
        site_id : str
            USGS site number (e.g., "08074500")
        start_datetime : str or datetime
            Start date/time in format "YYYY-MM-DD"
        end_datetime : str or datetime
            End date/time in format "YYYY-MM-DD"
        parameter : str, optional
            Parameter to check: 'flow' or 'stage', default 'flow'

        Returns
        -------
        dict
            Dictionary with availability information:
                - available: bool, True if data exists in period
                - site_id: USGS site number
                - parameter: Parameter checked ('flow' or 'stage')
                - parameter_code: USGS parameter code
                - start_date: Start of available data (may differ from request)
                - end_date: End of available data (may differ from request)
                - record_count: Approximate number of records (if available)
                - message: Human-readable status message
                - error: Text of the error if the request failed, otherwise None.
                  After an error, available is False but data may exist.

        Raises
        ------
        ImportError
            If dataretrieval package is not installed
        ValueError
            If invalid parameter specified

        Examples
        --------
        >>> availability = RasUsgsCore.check_data_availability(
        ...     site_id="08074500",
        ...     start_datetime="2017-08-25",
        ...     end_datetime="2017-09-02",
        ...     parameter='flow'
        ... )
        >>> if availability['available']:
        ...     print(f"Data available: {availability['message']}")
        >>> else:
        ...     print("No data available for this period")

        Notes
        -----
        - This method requests only the first and the last day of the period.
          A record that lies entirely between them is not found.
        - Use this before calling retrieve_flow_data() or retrieve_stage_data()
        - Does not guarantee data quality, only presence
        """
        reader = RasUsgsCore._ensure_dataretrieval()

        # Get parameter code
        if parameter.lower() == 'flow':
            param_code = RasUsgsCore.PARAM_FLOW
        elif parameter.lower() == 'stage':
            param_code = RasUsgsCore.PARAM_STAGE
        else:
            raise ValueError(f"Invalid parameter '{parameter}'. Must be 'flow' or 'stage'.")

        logger.debug(f"Checking {parameter} data availability for site {site_id}")

        # Convert datetime objects to strings if needed
        if isinstance(start_datetime, datetime):
            start_datetime = start_datetime.strftime("%Y-%m-%d")
        if isinstance(end_datetime, datetime):
            end_datetime = end_datetime.strftime("%Y-%m-%d")

        try:
            # Request single days to minimize data transfer: the first day, then
            # the last day for a gauge that started later or has a gap.
            for day in dict.fromkeys((start_datetime, end_datetime)):
                test_df, metadata = reader.get_iv(
                    sites=site_id,
                    parameterCd=param_code,
                    start=day,
                    end=day
                )
                if not test_df.empty:
                    break

            result = {
                'available': not test_df.empty,
                'site_id': site_id,
                'parameter': parameter,
                'parameter_code': param_code,
                'start_date': start_datetime,
                'end_date': end_datetime,
                'record_count': None,  # Can't determine without full download
                'error': None,
            }

            if result['available']:
                result['message'] = f"{parameter.capitalize()} data available for site {site_id}"
                logger.debug(result['message'])
            else:
                result['message'] = (
                    f"No {parameter} data for site {site_id} on the first or last day of the period"
                )
                logger.warning(result['message'])

            return result

        except Exception as e:
            logger.error(f"Error checking availability for site {site_id}: {str(e)}")
            return {
                'available': False,
                'site_id': site_id,
                'parameter': parameter,
                'parameter_code': param_code,
                'start_date': start_datetime,
                'end_date': end_datetime,
                'record_count': None,
                'message': f"Error checking availability: {str(e)}",
                'error': str(e)
            }
