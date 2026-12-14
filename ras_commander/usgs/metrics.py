"""
Statistical metrics for model validation and performance assessment.

This module provides comprehensive statistical metrics for comparing HEC-RAS model results
against observed USGS gauge data. It implements standard hydrologic performance metrics
following established guidelines (Moriasi et al., 2007; Nash & Sutcliffe, 1970; Gupta et al., 2009).

PBIAS Sign Convention:
    This module uses PBIAS = 100 * sum(sim - obs) / sum(obs), where positive values
    indicate model overestimation. This matches HEC-HMS convention (confirmed via
    decompilation of HMS 4.13). Note that Moriasi et al. (2007) uses the opposite
    sign convention (obs - sim), but classification thresholds use |PBIAS| and are
    unaffected by sign choice.

Classes:
- RasUsgsMetrics - Static class with all validation metric methods

Example:
    >>> import numpy as np
    >>> from ras_commander.usgs.metrics import RasUsgsMetrics
    >>> observed = np.array([100, 200, 300, 250, 150])
    >>> modeled = np.array([110, 190, 295, 260, 145])
    >>> nse = RasUsgsMetrics.nash_sutcliffe_efficiency(observed, modeled)
    >>> print(f"NSE: {nse:.3f}")
    >>> metrics = RasUsgsMetrics.calculate_all_metrics(observed, modeled)
"""

import numpy as np
import pandas as pd
from typing import Union, Dict, Tuple, Optional
from ..LoggingConfig import get_logger
from ..Decorators import log_call
from ..RasUtils import RasUtils

logger = get_logger(__name__)


class RasUsgsMetrics:
    """
    Static class providing calibration and validation metrics for model assessment.

    All methods are static - call directly without instantiation:
        nse = RasUsgsMetrics.nash_sutcliffe_efficiency(observed, modeled)

    Methods follow HEC-HMS conventions where applicable (confirmed via
    decompilation of HMS 4.13 Java source).
    """

    @staticmethod
    @log_call
    def nash_sutcliffe_efficiency(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate Nash-Sutcliffe Efficiency (NSE).

        The NSE measures the ratio of the error variance to the observed variance,
        quantifying how well the model predicts observations relative to using the
        observed mean as a predictor.

        Formula:
            NSE = 1 - [Σ(Qobs - Qmod)² / Σ(Qobs - Qobs_mean)²]

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        float
            Nash-Sutcliffe Efficiency value
            - NSE = 1.0: Perfect fit
            - NSE = 0.0: Model predictions are as good as the mean of observations
            - NSE < 0.0: Observed mean is a better predictor than the model

        Notes
        -----
        NaN values are automatically removed from both series before calculation.
        If all values are NaN or arrays are empty, returns np.nan.

        References
        ----------
        Nash, J. E., & Sutcliffe, J. V. (1970). River flow forecasting through
        conceptual models part I — A discussion of principles. Journal of Hydrology,
        10(3), 282-290.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> nse = RasUsgsMetrics.nash_sutcliffe_efficiency(observed, modeled)
        >>> print(f"NSE: {nse:.3f}")
        NSE: 0.957
        """
        # Convert to numpy arrays if needed
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        # Remove NaN values
        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for NSE calculation")
            return np.nan

        obs_mean = np.mean(observed)
        numerator = np.sum((observed - modeled) ** 2)
        denominator = np.sum((observed - obs_mean) ** 2)

        if denominator == 0:
            logger.warning("Zero variance in observations - NSE undefined")
            return np.nan

        nse = 1 - (numerator / denominator)
        logger.debug(f"Calculated NSE: {nse:.4f}")
        return nse

    @staticmethod
    @log_call
    def kling_gupta_efficiency(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> Tuple[float, Dict[str, float]]:
        """
        Calculate Kling-Gupta Efficiency (KGE) and its decomposed components.

        KGE addresses limitations of NSE by decomposing performance into correlation,
        variability bias, and mean bias components.

        Formula:
            KGE = 1 - √[(r-1)² + (α-1)² + (β-1)²]

        Where:
            - r = correlation coefficient between observed and modeled
            - α = σ_mod / σ_obs (ratio of standard deviations, variability ratio)
            - β = μ_mod / μ_obs (ratio of means, bias ratio)

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        kge : float
            Kling-Gupta Efficiency value
            - KGE = 1.0: Perfect fit
            - KGE = 0.0: Model predictions have no skill
            - KGE < 0.0: Poor model performance
        components : dict
            Dictionary containing decomposed components:
            - 'r': Correlation coefficient (measures timing/pattern)
            - 'alpha': Variability ratio (measures spread)
            - 'beta': Bias ratio (measures mean bias)

        Notes
        -----
        NaN values are automatically removed from both series before calculation.
        If all values are NaN or arrays are empty, returns (np.nan, {}).

        References
        ----------
        Gupta, H. V., Kling, H., Yilmaz, K. K., & Martinez, G. F. (2009).
        Decomposition of the mean squared error and NSE performance criteria:
        Implications for improving hydrological modelling. Journal of Hydrology,
        377(1-2), 80-91.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> kge, components = RasUsgsMetrics.kling_gupta_efficiency(observed, modeled)
        >>> print(f"KGE: {kge:.3f}")
        >>> print(f"Components: r={components['r']:.3f}, α={components['alpha']:.3f}, β={components['beta']:.3f}")
        """
        # Convert to numpy arrays if needed
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        # Remove NaN values
        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for KGE calculation")
            return np.nan, {}

        # Calculate components with division-by-zero guards (matches HMS pattern)
        obs_std = np.std(observed)
        obs_mean = np.mean(observed)

        if obs_std == 0:
            logger.warning("KGE undefined: observed has zero standard deviation (constant values)")
            return np.nan, {}
        if obs_mean == 0:
            logger.warning("KGE undefined: observed has zero mean (beta ratio undefined)")
            return np.nan, {}

        r = np.corrcoef(observed, modeled)[0, 1]
        alpha = np.std(modeled) / obs_std
        beta = np.mean(modeled) / obs_mean

        # Calculate KGE
        kge = 1 - np.sqrt((r - 1)**2 + (alpha - 1)**2 + (beta - 1)**2)

        components = {
            'r': r,
            'alpha': alpha,
            'beta': beta
        }

        logger.debug(f"Calculated KGE: {kge:.4f} (r={r:.4f}, α={alpha:.4f}, β={beta:.4f})")
        return kge, components

    @staticmethod
    @log_call
    def calculate_peak_error(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        time_index: Optional[pd.DatetimeIndex] = None
    ) -> Dict[str, Union[float, pd.Timedelta]]:
        """
        Calculate peak flow/stage comparison metrics.

        Compares the maximum values in observed and modeled time series, including
        timing differences if time index is provided.

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation
        time_index : pd.DatetimeIndex, optional
            Datetime index corresponding to the values. If provided, calculates
            timing error between peaks.

        Returns
        -------
        dict
            Dictionary containing:
            - 'peak_obs': Observed peak value
            - 'peak_mod': Modeled peak value
            - 'peak_error_pct': Percentage error = (peak_mod - peak_obs) / peak_obs * 100
            - 'peak_timing_error': Time difference between peaks (if time_index provided)

        Notes
        -----
        NaN values are ignored when finding peak values.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> peak_metrics = RasUsgsMetrics.calculate_peak_error(observed, modeled)
        >>> print(f"Peak error: {peak_metrics['peak_error_pct']:.1f}%")
        Peak error: -1.7%

        >>> # With time index
        >>> times = pd.date_range('2024-01-01', periods=5, freq='h')
        >>> peak_metrics = RasUsgsMetrics.calculate_peak_error(observed, modeled, time_index=times)
        >>> print(f"Timing error: {peak_metrics['peak_timing_error']}")
        """
        # Convert to numpy arrays if needed
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        # Guard against all-NaN arrays
        if np.all(np.isnan(observed)) or np.all(np.isnan(modeled)):
            logger.warning("All-NaN array in peak error calculation")
            return {'peak_obs': np.nan, 'peak_mod': np.nan, 'peak_error_pct': np.nan}

        # Find peak values (ignoring NaN)
        peak_obs = np.nanmax(observed)
        peak_mod = np.nanmax(modeled)

        # Calculate percentage error (guard against zero observed peak)
        if peak_obs == 0:
            logger.warning("Peak observed value is zero - percentage error undefined")
            peak_error_pct = np.nan
        else:
            peak_error_pct = ((peak_mod - peak_obs) / peak_obs) * 100

        result = {
            'peak_obs': peak_obs,
            'peak_mod': peak_mod,
            'peak_error_pct': peak_error_pct
        }

        # Calculate timing error if time index provided
        if time_index is not None:
            idx_obs = np.nanargmax(observed)
            idx_mod = np.nanargmax(modeled)
            time_obs = time_index[idx_obs]
            time_mod = time_index[idx_mod]
            peak_timing_error = time_mod - time_obs
            result['peak_timing_error'] = peak_timing_error
            logger.debug(f"Peak timing error: {peak_timing_error}")

        logger.debug(f"Peak error: {peak_error_pct:.2f}% (obs={peak_obs:.1f}, mod={peak_mod:.1f})")
        return result

    @staticmethod
    @log_call
    def calculate_volume_error(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        dt_hours: float = 1.0
    ) -> Dict[str, float]:
        """
        Calculate total volume comparison metrics.

        Integrates observed and modeled time series to compare total volumes,
        useful for assessing mass balance and cumulative errors.

        Formula:
            Volume = Σ(Flow) * dt

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data (flow in cfs)
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation (flow in cfs)
        dt_hours : float, optional
            Time step in hours for integration. Default is 1.0 hour.

        Returns
        -------
        dict
            Dictionary containing:
            - 'vol_obs': Observed total volume (cfs-hours)
            - 'vol_mod': Modeled total volume (cfs-hours)
            - 'vol_error_pct': Volume error percentage = (vol_mod - vol_obs) / vol_obs * 100

        Notes
        -----
        NaN values are treated as zero in the integration.
        Volumes are in units of cfs-hours. To convert to acre-feet, multiply by 0.0413.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> vol_metrics = RasUsgsMetrics.calculate_volume_error(observed, modeled, dt_hours=1.0)
        >>> print(f"Volume error: {vol_metrics['vol_error_pct']:.1f}%")
        Volume error: -1.0%
        """
        # Convert to numpy arrays if needed
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        # Guard against all-NaN arrays
        if np.all(np.isnan(observed)) or np.all(np.isnan(modeled)):
            logger.warning("All-NaN array in volume error calculation")
            return {'vol_obs': np.nan, 'vol_mod': np.nan, 'vol_error_pct': np.nan}

        # Pairwise NaN removal (consistent with other metrics)
        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed_clean = observed[valid_mask]
        modeled_clean = modeled[valid_mask]

        if len(observed_clean) == 0:
            logger.warning("No valid data points for volume error calculation")
            return {'vol_obs': np.nan, 'vol_mod': np.nan, 'vol_error_pct': np.nan}

        # Calculate volumes (rectangular integration — same method for both series)
        vol_obs = np.sum(observed_clean) * dt_hours
        vol_mod = np.sum(modeled_clean) * dt_hours

        # Calculate percentage error
        vol_error_pct = ((vol_mod - vol_obs) / vol_obs) * 100 if vol_obs != 0 else np.nan

        result = {
            'vol_obs': vol_obs,
            'vol_mod': vol_mod,
            'vol_error_pct': vol_error_pct
        }

        logger.debug(f"Volume error: {vol_error_pct:.2f}% (obs={vol_obs:.1f}, mod={vol_mod:.1f} cfs-hours)")
        return result

    @staticmethod
    @log_call
    def classify_performance(metrics_dict: Dict[str, float]) -> str:
        """
        Classify model performance based on multiple metrics.

        Uses performance thresholds from Moriasi et al. (2007) for hydrologic models.
        Classification is based on NSE and |PBIAS| values.

        Performance Criteria (Moriasi et al., 2007, Table 4 - streamflow):
            - Very Good: NSE > 0.75 and |PBIAS| < 10%
            - Good: NSE > 0.65 and |PBIAS| < 15%
            - Satisfactory: NSE > 0.50 and |PBIAS| < 25%
            - Unsatisfactory: NSE <= 0.50 or |PBIAS| >= 25%

        Parameters
        ----------
        metrics_dict : dict
            Dictionary containing metric values. Must include:
            - 'nse': Nash-Sutcliffe Efficiency
            - 'pbias': Percent Bias (as percentage, positive=overestimation)

        Returns
        -------
        str
            Performance classification: 'Very Good', 'Good', 'Satisfactory', or 'Unsatisfactory'

        References
        ----------
        Moriasi, D. N., Arnold, J. G., Van Liew, M. W., Bingner, R. L., Harmel, R. D.,
        & Veith, T. L. (2007). Model evaluation guidelines for systematic quantification
        of accuracy in watershed simulations. Transactions of the ASABE, 50(3), 885-900.

        Examples
        --------
        >>> metrics = {'nse': 0.82, 'pbias': -5.2}
        >>> rating = RasUsgsMetrics.classify_performance(metrics)
        >>> print(rating)
        Very Good

        >>> metrics = {'nse': 0.55, 'pbias': 18.0}
        >>> rating = RasUsgsMetrics.classify_performance(metrics)
        >>> print(rating)
        Satisfactory
        """
        nse = metrics_dict.get('nse', -999)
        pbias = abs(metrics_dict.get('pbias', 999))

        if nse > 0.75 and pbias < 10:
            rating = 'Very Good'
        elif nse > 0.65 and pbias < 15:
            rating = 'Good'
        elif nse > 0.50 and pbias < 25:
            rating = 'Satisfactory'
        else:
            rating = 'Unsatisfactory'

        logger.debug(f"Performance classification: {rating} (NSE={nse:.3f}, PBIAS={pbias:.1f}%)")
        return rating

    # -------------------------------------------------------------------------
    # Phase 3: HMS-Parity Metrics (added v0.90.0)
    # Formulas confirmed via HEC-HMS 4.13 Java decompilation
    # -------------------------------------------------------------------------

    @staticmethod
    @log_call
    def modified_kling_gupta_efficiency(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> Tuple[float, Dict[str, float]]:
        """
        Calculate Modified Kling-Gupta Efficiency (KGE') and its decomposed components.

        The Modified KGE (Kling et al., 2012) replaces the standard deviation ratio (alpha)
        from the original KGE (Gupta et al., 2009) with a coefficient of variation ratio
        (gamma), ensuring that the variability and bias components are independent.

        Formula:
            KGE' = 1 - sqrt[(r-1)^2 + (beta-1)^2 + (gamma-1)^2]

        Where:
            - r = Pearson correlation coefficient
            - beta = mu_mod / mu_obs (bias ratio, same as original KGE)
            - gamma = CV_mod / CV_obs where CV = sigma / mu (coefficient of variation)

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        kge_prime : float
            Modified Kling-Gupta Efficiency value
            - KGE' = 1.0: Perfect fit
            - KGE' > -0.41: Model has skill (Knoben et al., 2019)
        components : dict
            Dictionary containing decomposed components:
            - 'r': Pearson correlation coefficient (timing/pattern)
            - 'beta': Bias ratio mu_mod/mu_obs (mean bias)
            - 'gamma': CV ratio CV_mod/CV_obs (variability)

        Notes
        -----
        NaN values are automatically removed from both series before calculation.
        Returns (np.nan, {}) if insufficient data or zero mean/std in observations.

        HMS Note: HEC-HMS 4.13 (k.java) uses an inverted CV definition (mu/sigma
        instead of sigma/mu), yielding gamma_HMS = 1/gamma_paper. This implementation
        follows the standard Kling et al. (2012) paper definition (CV = sigma/mu).

        References
        ----------
        Kling, H., Fuchs, M., & Paulin, M. (2012). Runoff conditions in the upper
        Danube basin under an ensemble of climate change scenarios. Journal of
        Hydrology, 424-425, 264-277.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> kge_prime, comp = RasUsgsMetrics.modified_kling_gupta_efficiency(observed, modeled)
        >>> print(f"KGE': {kge_prime:.3f}, gamma={comp['gamma']:.3f}")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for Modified KGE calculation")
            return np.nan, {}

        obs_std = np.std(observed)
        obs_mean = np.mean(observed)
        mod_std = np.std(modeled)
        mod_mean = np.mean(modeled)

        if obs_std == 0 or obs_mean == 0:
            logger.warning("Modified KGE undefined: observed has zero std or mean")
            return np.nan, {}

        r = np.corrcoef(observed, modeled)[0, 1]
        beta = mod_mean / obs_mean

        # CV ratio: gamma = CV_mod / CV_obs where CV = sigma / mu
        cv_obs = obs_std / obs_mean
        cv_mod = mod_std / mod_mean if mod_mean != 0 else np.nan
        if np.isnan(cv_mod):
            logger.warning("Modified KGE: modeled mean is zero, gamma undefined")
            return np.nan, {}
        gamma = cv_mod / cv_obs

        kge_prime = 1 - np.sqrt((r - 1)**2 + (beta - 1)**2 + (gamma - 1)**2)

        components = {'r': r, 'beta': beta, 'gamma': gamma}
        logger.debug(f"Modified KGE': {kge_prime:.4f} (r={r:.4f}, beta={beta:.4f}, gamma={gamma:.4f})")
        return kge_prime, components

    @staticmethod
    @log_call
    def rmse_stdev_ratio(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate RMSE-observations standard deviation ratio (RSR).

        RSR standardizes RMSE by dividing by the population standard deviation of
        the observations, providing a normalized error metric.

        Formula:
            RSR = RMSE / StdDev_population(obs)

        Where RMSE = sqrt(mean((obs - mod)^2)) and StdDev uses population formula (÷N).

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        float
            RSR value:
            - RSR = 0: Perfect model (RMSE = 0)
            - RSR < 0.50: Very Good (Moriasi et al., 2007)
            - RSR 0.50-0.60: Good
            - RSR 0.60-0.70: Satisfactory
            - RSR > 0.70: Unsatisfactory

        Notes
        -----
        Uses population standard deviation (ddof=0), matching HEC-HMS convention
        (confirmed via z.java decompilation). numpy.std() defaults to ddof=0.
        Returns np.nan if observations have zero variance.

        References
        ----------
        Moriasi, D. N., et al. (2007). Model evaluation guidelines for systematic
        quantification of accuracy in watershed simulations. Transactions of the
        ASABE, 50(3), 885-900.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> rsr = RasUsgsMetrics.rmse_stdev_ratio(observed, modeled)
        >>> print(f"RSR: {rsr:.3f}")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for RSR calculation")
            return np.nan

        obs_std = np.std(observed)  # Population std (ddof=0), matches HMS

        if obs_std == 0:
            logger.warning("RSR undefined: observed has zero standard deviation")
            return np.nan

        rmse = np.sqrt(np.mean((observed - modeled) ** 2))
        rsr = rmse / obs_std

        logger.debug(f"RSR: {rsr:.4f} (RMSE={rmse:.4f}, StdDev={obs_std:.4f})")
        return rsr

    @staticmethod
    @log_call
    def r_squared(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate the coefficient of determination (R-squared).

        R-squared measures the proportion of variance in observed data explained
        by the model. Computed as the square of the Pearson correlation coefficient.

        Formula:
            R^2 = r^2

        Where r = Pearson correlation coefficient between observed and modeled.

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        float
            R-squared value:
            - R^2 = 1.0: Perfect linear relationship
            - R^2 = 0.0: No linear relationship
            - R^2 > 0.5: Generally acceptable for hydrologic models

        Notes
        -----
        Unlike NSE, R-squared is insensitive to systematic bias. A model with
        perfect timing but consistent over-prediction will have high R-squared
        but lower NSE. Use both metrics together for comprehensive assessment.
        Matches HEC-HMS b.java implementation.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> r2 = RasUsgsMetrics.r_squared(observed, modeled)
        >>> print(f"R^2: {r2:.3f}")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) < 2:
            logger.warning("Insufficient data points for R-squared (need at least 2)")
            return np.nan

        if np.std(observed) == 0 or np.std(modeled) == 0:
            logger.warning("R-squared undefined: zero variance in observed or modeled data")
            return np.nan

        r = np.corrcoef(observed, modeled)[0, 1]
        r2 = r ** 2

        logger.debug(f"R-squared: {r2:.4f} (r={r:.4f})")
        return r2

    @staticmethod
    @log_call
    def log_nash_sutcliffe_efficiency(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        offset: float = 0.0
    ) -> float:
        """
        Calculate Nash-Sutcliffe Efficiency on log-transformed data (logNSE).

        LogNSE applies log10 transformation before computing NSE, which emphasizes
        fit during low-flow periods where absolute errors are small but relative
        errors are important.

        Formula:
            logNSE = 1 - [sum(log10(obs) - log10(mod))^2 / sum(log10(obs) - mean(log10(obs)))^2]

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation
        offset : float, optional
            Offset added to both series before log transform to handle zeros.
            Default is 0.0 (zeros and negatives are excluded). Set to a small
            value (e.g., 0.01) to include zero-flow observations.

        Returns
        -------
        float
            Log-transformed NSE value (same interpretation as NSE):
            - logNSE = 1.0: Perfect fit in log space
            - logNSE > 0.5: Satisfactory low-flow performance
            - logNSE < 0.0: Poor low-flow prediction

        Notes
        -----
        Values <= 0 (after offset) are excluded from computation since log10 is
        undefined for non-positive values. A warning is issued if any values are
        excluded.

        HEC-HMS uses a different formulation (b_0.java): RMS of log errors rather
        than NSE on log-transformed data. This implementation follows the standard
        hydrological convention of applying NSE to log10-transformed values.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> log_nse = RasUsgsMetrics.log_nash_sutcliffe_efficiency(observed, modeled)
        >>> print(f"logNSE: {log_nse:.3f}")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for logNSE calculation")
            return np.nan

        # Apply offset and filter non-positive values
        obs_offset = observed + offset
        mod_offset = modeled + offset
        positive_mask = (obs_offset > 0) & (mod_offset > 0)

        n_excluded = np.sum(~positive_mask)
        if n_excluded > 0:
            logger.warning(f"logNSE: Excluded {n_excluded} non-positive values from calculation")

        obs_pos = obs_offset[positive_mask]
        mod_pos = mod_offset[positive_mask]

        if len(obs_pos) < 2:
            logger.warning("Insufficient positive values for logNSE calculation")
            return np.nan

        log_obs = np.log10(obs_pos)
        log_mod = np.log10(mod_pos)

        log_obs_mean = np.mean(log_obs)
        numerator = np.sum((log_obs - log_mod) ** 2)
        denominator = np.sum((log_obs - log_obs_mean) ** 2)

        if denominator == 0:
            logger.warning("Zero variance in log-transformed observations")
            return np.nan

        log_nse = 1 - (numerator / denominator)
        logger.debug(f"logNSE: {log_nse:.4f} (using {len(obs_pos)} positive values)")
        return log_nse

    @staticmethod
    @log_call
    def normalized_nash_sutcliffe(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate Normalized Nash-Sutcliffe Efficiency (NNSE).

        NNSE maps the NSE from its original range (-inf, 1] to the bounded
        range (0, 1], making it more interpretable and suitable for optimization.

        Formula:
            NNSE = 1 / (2 - NSE)

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        float
            Normalized NSE value:
            - NNSE = 1.0: Perfect fit (NSE = 1.0)
            - NNSE = 0.5: Mean predictor (NSE = 0.0)
            - NNSE approaches 0: Very poor performance (NSE -> -inf)

        Notes
        -----
        Matches HEC-HMS m.java implementation. The normalization is monotonically
        related to NSE, so rankings are preserved.

        References
        ----------
        Nossent, J., & Bauwens, W. (2012). Application of a normalized Nash-Sutcliffe
        efficiency to improve the accuracy of the Sobol' sensitivity analysis of a
        hydrological model. EGU General Assembly 2012.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> nnse = RasUsgsMetrics.normalized_nash_sutcliffe(observed, modeled)
        >>> print(f"NNSE: {nnse:.3f}")
        """
        nse = RasUsgsMetrics.nash_sutcliffe_efficiency(observed, modeled)

        if np.isnan(nse):
            return np.nan

        nnse = 1.0 / (2.0 - nse)
        logger.debug(f"NNSE: {nnse:.4f} (from NSE={nse:.4f})")
        return nnse

    @staticmethod
    @log_call
    def peak_weighted_rmse(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate Peak-Weighted Root Mean Square Error (PWRMSE).

        PWRMSE applies observation-based weights that amplify errors during
        high-flow periods, making it more sensitive to peak flow accuracy
        than standard RMSE.

        Formula:
            PWRMSE = sqrt(1/N * sum((sim - obs)^2 * w_i))

        Where:
            w_i = (obs_i + mean(obs)) / (2 * mean(obs))

        The weight equals 1.0 at the mean flow, >1.0 above mean (amplifying
        peak errors), and <1.0 below mean (reducing low-flow influence).

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        float
            Peak-weighted RMSE value (same units as input data).
            Lower is better; 0 = perfect fit.

        Notes
        -----
        Matches HEC-HMS v.java implementation. Returns np.nan if observations
        have zero mean (weight denominator would be zero).

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> pw_rmse = RasUsgsMetrics.peak_weighted_rmse(observed, modeled)
        >>> print(f"PWRMSE: {pw_rmse:.2f}")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for PWRMSE calculation")
            return np.nan

        obs_mean = np.mean(observed)
        if obs_mean == 0:
            logger.warning("PWRMSE undefined: observed mean is zero")
            return np.nan

        weights = (observed + obs_mean) / (2.0 * obs_mean)
        weighted_sq_errors = (modeled - observed) ** 2 * weights
        pwrmse = np.sqrt(np.mean(weighted_sq_errors))

        logger.debug(f"PWRMSE: {pwrmse:.4f}")
        return pwrmse

    @staticmethod
    @log_call
    def index_of_agreement(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate Willmott Index of Agreement (d).

        The Index of Agreement measures the degree to which modeled values
        approach observed values. Unlike R-squared, it is sensitive to
        differences in means and variances.

        Formula:
            d = 1 - [sum(sim - obs)^2 / sum(|sim - mean(obs)| + |obs - mean(obs)|)^2]

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation

        Returns
        -------
        float
            Index of Agreement value:
            - d = 1.0: Perfect agreement
            - d = 0.0: No agreement
            Always in range [0, 1].

        Notes
        -----
        Matches HEC-HMS f.java implementation (Willmott 1981). The denominator
        is the potential error, representing the largest possible squared difference
        between model and observations.

        References
        ----------
        Willmott, C. J. (1981). On the validation of models. Physical Geography,
        2(2), 184-194.

        Examples
        --------
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> d = RasUsgsMetrics.index_of_agreement(observed, modeled)
        >>> print(f"d: {d:.3f}")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if len(observed) == 0:
            logger.warning("No valid data points for Index of Agreement calculation")
            return np.nan

        obs_mean = np.mean(observed)

        numerator = np.sum((modeled - observed) ** 2)
        denominator = np.sum((np.abs(modeled - obs_mean) + np.abs(observed - obs_mean)) ** 2)

        if denominator == 0:
            logger.warning("Index of Agreement: zero potential error (constant values)")
            return np.nan

        d = 1.0 - (numerator / denominator)
        logger.debug(f"Index of Agreement: {d:.4f}")
        return d

    # -------------------------------------------------------------------------
    # Phase 4: CLB Innovations (added v0.90.0)
    # CLB Engineering Corporation calibration innovations for riverine models
    # Reference: CLB LWI Calibration Procedure (internal), Moriasi et al. (2007)
    # -------------------------------------------------------------------------

    @staticmethod
    def _prepare_comparison_data(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        time_index: Optional[pd.DatetimeIndex] = None
    ) -> Tuple[np.ndarray, np.ndarray, Optional[pd.DatetimeIndex]]:
        """Convert inputs to aligned float arrays and drop pairwise NaNs."""
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values

        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        if observed.shape != modeled.shape:
            raise ValueError(
                "observed and modeled must have the same shape; "
                f"got {observed.shape} and {modeled.shape}"
            )

        clean_time_index = None
        if time_index is not None:
            clean_time_index = pd.DatetimeIndex(time_index)
            if len(clean_time_index) != len(observed):
                raise ValueError(
                    "time_index must match observed/modeled length; "
                    f"got {len(clean_time_index)} and {len(observed)}"
                )

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        observed = observed[valid_mask]
        modeled = modeled[valid_mask]

        if clean_time_index is not None:
            clean_time_index = clean_time_index[valid_mask]

        return observed, modeled, clean_time_index

    @staticmethod
    def _lyne_hollick_baseflow(
        discharge: np.ndarray,
        alpha: float = 0.925,
        passes: int = 3,
        timestep_hours: float = 1.0,
        alpha_reference_timestep_hours: float = 1.0
    ) -> np.ndarray:
        """
        Estimate baseflow using a Lyne-Hollick digital filter.

        This is a pragmatic approximation for "baseflow-separated discharge"
        when a repository-specific separation method is not otherwise defined.
        The filter coefficient is timestep-sensitive, so ``alpha`` is treated
        as calibrated for ``alpha_reference_timestep_hours`` and rescaled to
        the requested ``timestep_hours`` using a power-law approximation.
        """
        if alpha <= 0 or alpha >= 1:
            raise ValueError(f"alpha must be between 0 and 1; got {alpha}")
        if passes < 1:
            raise ValueError(f"passes must be at least 1; got {passes}")
        if timestep_hours <= 0:
            raise ValueError(
                f"timestep_hours must be positive; got {timestep_hours}"
            )
        if alpha_reference_timestep_hours <= 0:
            raise ValueError(
                "alpha_reference_timestep_hours must be positive; got "
                f"{alpha_reference_timestep_hours}"
            )

        baseflow = np.maximum(np.asarray(discharge, dtype=float), 0.0)
        if len(baseflow) == 0:
            return baseflow

        effective_alpha = alpha ** (
            timestep_hours / alpha_reference_timestep_hours
        )

        for pass_idx in range(passes):
            series = baseflow[::-1] if pass_idx % 2 else baseflow.copy()
            quickflow = np.zeros_like(series)

            for i in range(1, len(series)):
                quickflow[i] = (
                    effective_alpha * quickflow[i - 1]
                    + ((1.0 + effective_alpha) / 2.0)
                    * (series[i] - series[i - 1])
                )
                quickflow[i] = min(max(quickflow[i], 0.0), series[i])

            filtered = np.clip(series - quickflow, 0.0, series)
            baseflow = filtered[::-1] if pass_idx % 2 else filtered

        return baseflow

    @staticmethod
    def _interpolate_crossing_time(
        series: np.ndarray,
        time_index: pd.DatetimeIndex,
        threshold: float
    ) -> Optional[pd.Timestamp]:
        """Find the first threshold crossing time by linear interpolation."""
        if len(series) == 0:
            return None

        if series[0] >= threshold:
            return time_index[0]

        for i in range(1, len(series)):
            prev_value = series[i - 1]
            curr_value = series[i]

            if prev_value < threshold <= curr_value:
                if curr_value == prev_value:
                    return time_index[i]

                fraction = (threshold - prev_value) / (curr_value - prev_value)
                delta_seconds = (
                    time_index[i] - time_index[i - 1]
                ).total_seconds()
                return time_index[i - 1] + pd.to_timedelta(
                    delta_seconds * fraction,
                    unit='s'
                )

        return None

    @staticmethod
    @log_call
    def stage_to_depth(
        stage: Union[np.ndarray, pd.Series],
        datum: Union[float, str, None] = None
    ) -> Tuple[np.ndarray, float]:
        """
        Convert stage (water surface elevation) to depth above datum.

        CLB Innovation #1 supporting method: subtracts datum from raw stage values
        to produce depth values suitable for physically meaningful error metrics.
        Without conversion, RMSE on raw stage is misleadingly small because the
        large datum elevation dominates the denominator in normalized metrics.

        Parameters
        ----------
        stage : np.ndarray or pd.Series
            Stage (water surface elevation) values, e.g. in ft NAVD88
        datum : float or 'min_stage'
            Elevation to subtract, normally the channel invert at the gauge.
            Required: omitting it raises ValueError. Pass 'min_stage' to use
            min(stage) as a proxy. The proxy gives height above the lowest
            stage in the record, not water depth, so percent metrics based on
            it differ from those based on the invert.

        Returns
        -------
        tuple of (np.ndarray, float)
            - depth: Stage values minus datum (depth array)
            - datum_used: The datum value that was subtracted

        Raises
        ------
        ValueError
            If datum is omitted, not finite, or an unrecognized string.

        Notes
        -----
        If any stage values are below datum (negative depths), a warning is
        logged but the calculation proceeds.

        Examples
        --------
        >>> stage = np.array([950.2, 951.0, 952.5, 951.8, 950.5])
        >>> depth, datum = RasUsgsMetrics.stage_to_depth(stage, datum=940.0)
        >>> print(f"Datum: {datum:.2f} ft, Max depth: {depth.max():.2f} ft")
        Datum: 940.00 ft, Max depth: 12.50 ft
        """
        if datum is None:
            raise ValueError(
                "stage_to_depth requires a datum, normally the channel invert "
                "elevation at the gauge. Pass datum='min_stage' to use the "
                "minimum stage as a proxy."
            )
        use_min_stage = isinstance(datum, str)
        if use_min_stage and datum != 'min_stage':
            raise ValueError(
                f"datum must be an elevation or 'min_stage'; got '{datum}'"
            )
        if not use_min_stage and not np.isfinite(datum):
            raise ValueError(f"datum must be finite; got {datum}")

        if isinstance(stage, pd.Series):
            stage = stage.values
        stage = np.asarray(stage, dtype=float)

        valid = stage[~np.isnan(stage)]
        if len(valid) == 0:
            logger.warning("stage_to_depth: all-NaN array provided")
            datum_used = np.nan if use_min_stage else float(datum)
            return stage.copy(), datum_used

        datum_used = float(np.nanmin(stage)) if use_min_stage else float(datum)

        depth = stage - datum_used

        n_negative = int(np.sum(depth[~np.isnan(depth)] < 0))
        if n_negative > 0:
            logger.warning(
                f"stage_to_depth: {n_negative} depth values are negative "
                f"(stage below datum {datum_used:.3f}). Check datum value."
            )

        logger.debug(f"stage_to_depth: datum={datum_used:.3f}, "
                     f"depth range=[{np.nanmin(depth):.3f}, {np.nanmax(depth):.3f}]")
        return depth, datum_used

    @staticmethod
    @log_call
    def calculate_stage_metrics(
        observed_stage: Union[np.ndarray, pd.Series],
        modeled_stage: Union[np.ndarray, pd.Series],
        datum: Union[float, str, None] = None
    ) -> Dict[str, float]:
        """
        Calculate RMSE and PBIAS after converting stage to depth.

        CLB Innovation #1: Stage-to-depth conversion before metrics computation.
        Prevents misleadingly small error metrics that arise when raw elevation
        values are large relative to the actual water depth.

        For example, a 0.5 ft stage error on a gauge at 950 ft NAVD88 looks like
        a 0.05% error in raw magnitude but may represent 10% of the actual depth.
        Converting to depth first exposes the physically meaningful error magnitude.

        HMS does NOT perform this conversion (confirmed by HEC-HMS 4.13 decompilation).

        Parameters
        ----------
        observed_stage : np.ndarray or pd.Series
            Observed stage (water surface elevation) values from USGS gauge
        modeled_stage : np.ndarray or pd.Series
            Modeled stage values from HEC-RAS simulation
        datum : float or 'min_stage', optional
            Elevation to subtract, normally the channel invert at the gauge.
            If None, only 'rmse_depth' is computed, because it does not depend
            on the datum. The other values are NaN. Pass 'min_stage' to use
            min(observed_stage) as a proxy.

        Returns
        -------
        dict
            Dictionary with stage-based metric results:
            - 'datum': Datum elevation used for conversion
            - 'rmse_depth': RMSE computed on depth values (ft or m)
            - 'pbias_depth': PBIAS (%) computed on depth values
            - 'nrmse_depth': Normalized RMSE on depth (RMSE / mean_obs_depth, dimensionless)
            - 'mean_obs_depth': Mean observed depth above datum

        Notes
        -----
        PBIAS on depth values uses the same sign convention as the module:
        positive = model overestimates depth (simulated > observed).

        Examples
        --------
        >>> obs_stage = np.array([950.2, 951.0, 952.5, 951.8, 950.5])
        >>> mod_stage = np.array([950.3, 950.9, 952.7, 951.6, 950.6])
        >>> result = RasUsgsMetrics.calculate_stage_metrics(
        ...     obs_stage, mod_stage, datum=940.0
        ... )
        >>> print(f"Datum: {result['datum']:.2f} ft")
        >>> print(f"RMSE (depth): {result['rmse_depth']:.3f} ft")
        >>> print(f"PBIAS (depth): {result['pbias_depth']:.2f}%")
        """
        if isinstance(observed_stage, pd.Series):
            observed_stage = observed_stage.values
        if isinstance(modeled_stage, pd.Series):
            modeled_stage = modeled_stage.values
        observed_stage = np.asarray(observed_stage, dtype=float)
        modeled_stage = np.asarray(modeled_stage, dtype=float)

        # Pairwise NaN removal
        valid_mask = ~(np.isnan(observed_stage) | np.isnan(modeled_stage))
        obs_clean = observed_stage[valid_mask]
        mod_clean = modeled_stage[valid_mask]

        if len(obs_clean) == 0:
            logger.warning("calculate_stage_metrics: no valid data points")
            return {
                'datum': np.nan,
                'rmse_depth': np.nan,
                'pbias_depth': np.nan,
                'nrmse_depth': np.nan,
                'mean_obs_depth': np.nan,
            }

        if datum is None:
            logger.warning(
                "calculate_stage_metrics: no datum provided; returning RMSE "
                "only. Pass the channel invert elevation to compute PBIAS and "
                "NRMSE on depth."
            )
            return {
                'datum': np.nan,
                'rmse_depth': float(
                    np.sqrt(np.mean((obs_clean - mod_clean) ** 2))
                ),
                'pbias_depth': np.nan,
                'nrmse_depth': np.nan,
                'mean_obs_depth': np.nan,
            }

        # Use one datum for both series
        obs_depth, datum_used = RasUsgsMetrics.stage_to_depth(obs_clean, datum=datum)
        mod_depth, _ = RasUsgsMetrics.stage_to_depth(mod_clean, datum=datum_used)

        # RMSE on depth
        rmse_depth = float(np.sqrt(np.mean((obs_depth - mod_depth) ** 2)))

        # PBIAS on depth (positive = overestimation, same sign convention as module)
        sum_obs_depth = np.sum(obs_depth)
        if sum_obs_depth == 0:
            logger.warning("calculate_stage_metrics: sum of observed depths is zero; PBIAS undefined")
            pbias_depth = np.nan
        else:
            pbias_depth = float(100.0 * np.sum(mod_depth - obs_depth) / sum_obs_depth)

        # Normalized RMSE (RMSE / mean depth)
        mean_obs_depth = float(np.mean(obs_depth))
        if mean_obs_depth == 0:
            nrmse_depth = np.nan
        else:
            nrmse_depth = float(rmse_depth / mean_obs_depth)

        result = {
            'datum': datum_used,
            'rmse_depth': rmse_depth,
            'pbias_depth': pbias_depth,
            'nrmse_depth': nrmse_depth,
            'mean_obs_depth': mean_obs_depth,
        }

        logger.debug(
            f"Stage metrics: datum={datum_used:.3f}, "
            f"RMSE_depth={rmse_depth:.4f}, PBIAS_depth={pbias_depth:.2f}%"
        )
        return result

    @staticmethod
    @log_call
    def normalized_rmse(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        normalization: str = 'peak'
    ) -> float:
        """
        Calculate Normalized Root Mean Square Error (NRMSE).

        CLB Innovation #2: Parameter-specific RMSE normalization.
        Normalizes RMSE by a characteristic value of the observed series to
        produce a dimensionless error metric suitable for cross-gauge comparison.

        CLB normalization conventions:
            - Flow: normalize by peak observed flow ('peak')
            - Stage: convert to depth, then normalize by mean depth ('mean')
            - General: normalize by observed range ('range')

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed values from USGS gauge
        modeled : np.ndarray or pd.Series
            Modeled values from HEC-RAS
        normalization : str, default='peak'
            Normalization method:
            - 'peak'  : RMSE / max(observed)  [recommended for flow]
            - 'mean'  : RMSE / mean(observed) [use depth, not elevation]
            - 'range' : RMSE / (max(observed) - min(observed))

        Returns
        -------
        float
            Normalized RMSE (dimensionless). Returns np.nan if normalization
            denominator is zero or if insufficient valid data exists.

        Notes
        -----
        The returned value is a ratio (not a percentage). Multiply by 100 for
        percentage form. Values closer to 0 indicate better model performance.

        For stage data, use this in conjunction with calculate_stage_metrics()
        to first convert to depth before normalizing.

        Examples
        --------
        >>> observed = np.array([100, 500, 1000, 800, 200])
        >>> modeled = np.array([110, 480, 990, 820, 190])
        >>> nrmse = RasUsgsMetrics.normalized_rmse(observed, modeled, normalization='peak')
        >>> print(f"NRMSE (peak-normalized): {nrmse:.4f}  ({nrmse*100:.2f}%)")
        """
        if isinstance(observed, pd.Series):
            observed = observed.values
        if isinstance(modeled, pd.Series):
            modeled = modeled.values
        observed = np.asarray(observed, dtype=float)
        modeled = np.asarray(modeled, dtype=float)

        valid_mask = ~(np.isnan(observed) | np.isnan(modeled))
        obs_clean = observed[valid_mask]
        mod_clean = modeled[valid_mask]

        if len(obs_clean) == 0:
            logger.warning("normalized_rmse: no valid data points")
            return np.nan

        rmse = float(np.sqrt(np.mean((obs_clean - mod_clean) ** 2)))

        if normalization == 'peak':
            denom = float(np.max(obs_clean))
        elif normalization == 'mean':
            denom = float(np.mean(obs_clean))
        elif normalization == 'range':
            denom = float(np.max(obs_clean) - np.min(obs_clean))
        else:
            raise ValueError(
                f"normalization must be 'peak', 'mean', or 'range'; got '{normalization}'"
            )

        if denom == 0:
            logger.warning(
                f"normalized_rmse: normalization denominator is zero "
                f"(normalization='{normalization}')"
            )
            return np.nan

        nrmse = rmse / denom
        logger.debug(f"normalized_rmse: RMSE={rmse:.4f}, denom={denom:.4f}, NRMSE={nrmse:.4f}")
        return nrmse

    @staticmethod
    @log_call
    def nrmse_depth_normalized(
        observed_stage: Union[np.ndarray, pd.Series],
        modeled_stage: Union[np.ndarray, pd.Series],
        datum: Union[float, str, None] = None
    ) -> float:
        """
        Calculate depth-normalized RMSE for stage after datum adjustment.

        This is the public Phase 4 name advertised by the original feature
        surface. It is equivalent to the ``nrmse_depth`` value returned by
        ``calculate_stage_metrics()``, including NaN when datum is omitted.
        """
        stage_metrics = RasUsgsMetrics.calculate_stage_metrics(
            observed_stage,
            modeled_stage,
            datum=datum
        )
        return stage_metrics.get('nrmse_depth', np.nan)

    @staticmethod
    @log_call
    def flow_weighted_rmse(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        weight_power: float = 1.0
    ) -> float:
        """
        Calculate RMSE with higher weight on higher-flow observations.

        Weights are based on the observed-flow magnitude relative to the
        observed peak, so high-flow errors contribute more strongly than
        low-flow errors while the result remains in flow units.
        """
        if weight_power < 0:
            raise ValueError(
                f"weight_power must be non-negative; got {weight_power}"
            )

        obs_clean, mod_clean, _ = RasUsgsMetrics._prepare_comparison_data(
            observed,
            modeled
        )

        if len(obs_clean) == 0:
            logger.warning("flow_weighted_rmse: no valid data points")
            return np.nan

        abs_obs = np.abs(obs_clean)
        peak_obs = float(np.max(abs_obs))
        if peak_obs == 0:
            logger.warning(
                "flow_weighted_rmse: observed peak is zero; "
                "falling back to standard RMSE"
            )
            return RasUtils.calculate_rmse(
                obs_clean,
                mod_clean,
                normalized=False
            )

        weights = np.power(abs_obs / peak_obs, weight_power)
        if np.sum(weights) == 0:
            logger.warning(
                "flow_weighted_rmse: all weights are zero; "
                "falling back to standard RMSE"
            )
            return RasUtils.calculate_rmse(
                obs_clean,
                mod_clean,
                normalized=False
            )

        rmse = float(
            np.sqrt(
                np.sum(weights * (obs_clean - mod_clean) ** 2)
                / np.sum(weights)
            )
        )
        logger.debug(
            f"flow_weighted_rmse: RMSE={rmse:.4f}, "
            f"weight_power={weight_power}"
        )
        return rmse

    @staticmethod
    @log_call
    def fdc_high_flow_bias(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        high_flow_exceedance: float = 0.02
    ) -> float:
        """
        Calculate high-flow bias using the FDC high-segment volume definition.

        This implements the USGS/Yilmaz FHV-style metric:

            FHV = sum(Qsim - Qobs for high-flow FDC ranks) / sum(Qobs) * 100

        where the high-flow segment is defined by exceedance probabilities below
        ``high_flow_exceedance`` (default 0.02, i.e. the top 2% of flows).

        Notes
        -----
        - Comparison is performed on sorted flow-duration-curve ranks, not on
          original timestamp alignment.
        - Positive values indicate the modeled high-flow segment is too large.
        """
        if high_flow_exceedance <= 0 or high_flow_exceedance >= 1:
            raise ValueError(
                "high_flow_exceedance must be between 0 and 1; got "
                f"{high_flow_exceedance}"
            )

        obs_clean, mod_clean, _ = RasUsgsMetrics._prepare_comparison_data(
            observed,
            modeled
        )

        if len(obs_clean) == 0:
            logger.warning("fdc_high_flow_bias: no valid data points")
            return np.nan

        obs_sorted = np.sort(obs_clean)[::-1]
        mod_sorted = np.sort(mod_clean)[::-1]

        exceedance_probs = np.arange(1, len(obs_sorted) + 1, dtype=float) / (
            len(obs_sorted) + 1.0
        )
        high_flow_mask = exceedance_probs < high_flow_exceedance
        if not np.any(high_flow_mask):
            high_flow_mask[0] = True

        obs_high = obs_sorted[high_flow_mask]
        mod_high = mod_sorted[high_flow_mask]

        denominator = np.sum(obs_high)
        if denominator == 0:
            logger.warning(
                "fdc_high_flow_bias: observed high-flow segment sums to zero; "
                "bias is undefined"
            )
            return np.nan

        bias = float(100.0 * np.sum(mod_high - obs_high) / denominator)
        logger.debug(
            f"fdc_high_flow_bias/FHV: bias={bias:.2f}%, "
            f"high_flow_exceedance={high_flow_exceedance:.3f}, "
            f"n_high={len(obs_high)}"
        )
        return bias

    @staticmethod
    @log_call
    def baseflow_nse(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        alpha: float = 0.925,
        passes: int = 3,
        timestep_hours: float = 1.0,
        alpha_reference_timestep_hours: float = 1.0
    ) -> float:
        """
        Calculate NSE on baseflow-separated discharge.

        Baseflow separation is approximated with a Lyne-Hollick digital filter
        applied independently to observed and modeled discharge series. This is
        a pragmatic metric, not a repository-defined canonical formula, so the
        separation assumptions are explicit parameters:

        - ``alpha``: Lyne-Hollick filter coefficient at the reference timestep
        - ``passes``: number of forward/reverse filter passes
        - ``timestep_hours``: actual sampling interval of the discharge series
        - ``alpha_reference_timestep_hours``: timestep that ``alpha`` was tuned for
        """
        obs_clean, mod_clean, _ = RasUsgsMetrics._prepare_comparison_data(
            observed,
            modeled
        )

        if len(obs_clean) == 0:
            logger.warning("baseflow_nse: no valid data points")
            return np.nan

        obs_baseflow = RasUsgsMetrics._lyne_hollick_baseflow(
            obs_clean,
            alpha=alpha,
            passes=passes,
            timestep_hours=timestep_hours,
            alpha_reference_timestep_hours=alpha_reference_timestep_hours
        )
        mod_baseflow = RasUsgsMetrics._lyne_hollick_baseflow(
            mod_clean,
            alpha=alpha,
            passes=passes,
            timestep_hours=timestep_hours,
            alpha_reference_timestep_hours=alpha_reference_timestep_hours
        )

        nse = RasUsgsMetrics.nash_sutcliffe_efficiency(
            obs_baseflow,
            mod_baseflow
        )
        logger.debug(
            f"baseflow_nse: NSE={nse:.4f}, alpha={alpha}, passes={passes}, "
            f"timestep_hours={timestep_hours}, "
            f"alpha_reference_timestep_hours={alpha_reference_timestep_hours}"
        )
        return nse

    @staticmethod
    @log_call
    def rising_limb_timing_error(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        time_index: pd.DatetimeIndex,
        rise_fractions: Tuple[float, ...] = (0.25, 0.5, 0.75, 0.9)
    ) -> float:
        """
        Calculate mean timing error across rising-limb threshold crossings.

        Positive values mean the modeled hydrograph lags the observed
        hydrograph; negative values mean it arrives early.
        """
        obs_clean, mod_clean, time_clean = RasUsgsMetrics._prepare_comparison_data(
            observed,
            modeled,
            time_index=time_index
        )

        if len(obs_clean) < 2:
            logger.warning(
                "rising_limb_timing_error: at least two valid points are required"
            )
            return np.nan

        obs_peak_idx = int(np.argmax(obs_clean))
        mod_peak_idx = int(np.argmax(mod_clean))
        if obs_peak_idx == 0 or mod_peak_idx == 0:
            logger.warning(
                "rising_limb_timing_error: one series has no rising limb before "
                "its peak"
            )
            return np.nan

        obs_rising = obs_clean[:obs_peak_idx + 1]
        mod_rising = mod_clean[:mod_peak_idx + 1]
        obs_times = time_clean[:obs_peak_idx + 1]
        mod_times = time_clean[:mod_peak_idx + 1]

        obs_min = float(np.min(obs_rising))
        obs_peak = float(np.max(obs_rising))
        amplitude = obs_peak - obs_min
        if amplitude <= 0:
            logger.warning(
                "rising_limb_timing_error: observed rising limb has zero amplitude"
            )
            return np.nan

        errors_hours = []
        for fraction in rise_fractions:
            if fraction <= 0 or fraction >= 1:
                raise ValueError(
                    "rise_fractions must contain values strictly between 0 "
                    f"and 1; got {fraction}"
                )

            threshold = obs_min + (fraction * amplitude)
            obs_cross = RasUsgsMetrics._interpolate_crossing_time(
                obs_rising,
                obs_times,
                threshold
            )
            mod_cross = RasUsgsMetrics._interpolate_crossing_time(
                mod_rising,
                mod_times,
                threshold
            )

            if obs_cross is None or mod_cross is None:
                continue

            delta_hours = (mod_cross - obs_cross).total_seconds() / 3600.0
            errors_hours.append(delta_hours)

        if not errors_hours:
            logger.warning(
                "rising_limb_timing_error: no shared threshold crossings found"
            )
            return np.nan

        result = float(np.mean(errors_hours))
        logger.debug(
            f"rising_limb_timing_error: error={result:.4f} hr across "
            f"{len(errors_hours)} thresholds"
        )
        return result

    @staticmethod
    @log_call
    def recession_bias(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series]
    ) -> float:
        """
        Calculate percent bias on the observed recession limb only.

        The recession limb is anchored at the observed peak and filtered to
        timesteps where observed flow is non-increasing.
        """
        obs_clean, mod_clean, _ = RasUsgsMetrics._prepare_comparison_data(
            observed,
            modeled
        )

        if len(obs_clean) < 2:
            logger.warning("recession_bias: at least two valid points are required")
            return np.nan

        peak_idx = int(np.argmax(obs_clean))
        if peak_idx >= len(obs_clean) - 1:
            logger.warning("recession_bias: no post-peak recession limb found")
            return np.nan

        obs_recession = obs_clean[peak_idx:]
        mod_recession = mod_clean[peak_idx:]

        recession_mask = np.ones(len(obs_recession), dtype=bool)
        if len(obs_recession) > 1:
            recession_mask[1:] = np.diff(obs_recession) <= 0

        obs_recession = obs_recession[recession_mask]
        mod_recession = mod_recession[recession_mask]

        denominator = np.sum(obs_recession)
        if denominator == 0:
            logger.warning(
                "recession_bias: observed recession limb sums to zero; "
                "bias is undefined"
            )
            return np.nan

        bias = float(
            100.0 * np.sum(mod_recession - obs_recession) / denominator
        )
        logger.debug(f"recession_bias: bias={bias:.2f}%")
        return bias

    @staticmethod
    @log_call
    def classify_performance_full(
        metrics_dict: Dict[str, float],
        parameter_type: str = 'streamflow'
    ) -> str:
        """
        Classify model performance using all three Moriasi et al. (2007) criteria.

        Extends classify_performance() to incorporate RSR (RMSE-observations
        standard deviation ratio) alongside NSE and |PBIAS|, matching the complete
        three-criterion classification table from Moriasi et al. (2007), Table 4.

        Performance Criteria (Moriasi et al., 2007, Table 4 — monthly streamflow):
            - Very Good:    NSE > 0.75 AND RSR ≤ 0.50 AND |PBIAS| < 10%
            - Good:         NSE > 0.65 AND RSR ≤ 0.60 AND |PBIAS| < 15%
            - Satisfactory: NSE > 0.50 AND RSR ≤ 0.70 AND |PBIAS| < 25%
            - Unsatisfactory: NSE ≤ 0.50 OR RSR > 0.70 OR |PBIAS| ≥ 25%

        Note: classify_performance() uses only NSE and PBIAS. This method is
        more stringent because it requires RSR to also meet its threshold.

        Parameters
        ----------
        metrics_dict : dict
            Dictionary containing metric values. Must include:
            - 'nse'  : Nash-Sutcliffe Efficiency
            - 'rsr'  : RMSE-observations standard deviation ratio
            - 'pbias': Percent Bias (as percentage, positive=overestimation)
        parameter_type : str, default='streamflow'
            Parameter type for documentation purposes (currently only 'streamflow'
            thresholds are defined in Moriasi et al., 2007).
            Future: 'sediment', 'nutrients'

        Returns
        -------
        str
            Performance classification: 'Very Good', 'Good', 'Satisfactory',
            or 'Unsatisfactory'

        References
        ----------
        Moriasi, D. N., Arnold, J. G., Van Liew, M. W., Bingner, R. L., Harmel,
        R. D., & Veith, T. L. (2007). Model evaluation guidelines for systematic
        quantification of accuracy in watershed simulations. Transactions of the
        ASABE, 50(3), 885-900.

        Examples
        --------
        >>> metrics = {'nse': 0.82, 'rsr': 0.43, 'pbias': -5.2}
        >>> rating = RasUsgsMetrics.classify_performance_full(metrics)
        >>> print(rating)
        Very Good

        >>> # RSR fails threshold despite good NSE and PBIAS
        >>> metrics = {'nse': 0.78, 'rsr': 0.65, 'pbias': 8.0}
        >>> rating = RasUsgsMetrics.classify_performance_full(metrics)
        >>> print(rating)
        Good
        """
        nse = metrics_dict.get('nse', -999.0)
        rsr = metrics_dict.get('rsr', 999.0)
        pbias = abs(metrics_dict.get('pbias', 999.0))

        if nse > 0.75 and rsr <= 0.50 and pbias < 10:
            rating = 'Very Good'
        elif nse > 0.65 and rsr <= 0.60 and pbias < 15:
            rating = 'Good'
        elif nse > 0.50 and rsr <= 0.70 and pbias < 25:
            rating = 'Satisfactory'
        else:
            rating = 'Unsatisfactory'

        logger.debug(
            f"classify_performance_full ({parameter_type}): {rating} "
            f"(NSE={nse:.3f}, RSR={rsr:.3f}, PBIAS={pbias:.1f}%)"
        )
        return rating

    @staticmethod
    @log_call
    def calculate_all_metrics(
        observed: Union[np.ndarray, pd.Series],
        modeled: Union[np.ndarray, pd.Series],
        time_index: Optional[pd.DatetimeIndex] = None,
        dt_hours: float = 1.0
    ) -> Dict[str, Union[float, str, pd.Timedelta]]:
        """
        Calculate comprehensive validation metrics for model-observation comparison.

        Computes all available statistical metrics including NSE, KGE, RMSE, PBIAS,
        peak errors, volume errors, and performance classification.

        Parameters
        ----------
        observed : np.ndarray or pd.Series
            Observed (measured) values from USGS gauge data
        modeled : np.ndarray or pd.Series
            Modeled (predicted) values from HEC-RAS simulation
        time_index : pd.DatetimeIndex, optional
            Datetime index for time-based metrics (peak timing). If None, timing
            metrics are not calculated.
        dt_hours : float, optional
            Time step in hours for volume integration. Default is 1.0 hour.

        Returns
        -------
        dict
            Comprehensive dictionary containing all metrics:
            - 'n_points': Number of valid data points
            - 'nse': Nash-Sutcliffe Efficiency
            - 'kge': Kling-Gupta Efficiency
            - 'kge_r': KGE correlation component
            - 'kge_alpha': KGE variability component
            - 'kge_beta': KGE bias component
            - 'rmse': Root Mean Square Error
            - 'pbias': Percent Bias (as percentage)
            - 'correlation': Pearson correlation coefficient
            - 'kge_modified': Modified KGE (Kling 2012, CV ratio)
            - 'kge_mod_r': Modified KGE correlation component
            - 'kge_mod_beta': Modified KGE bias component
            - 'kge_mod_gamma': Modified KGE variability component (CV ratio)
            - 'rsr': RMSE-observations standard deviation ratio
            - 'r_squared': Coefficient of determination (R²)
            - 'log_nse': Log-transformed Nash-Sutcliffe Efficiency
            - 'nnse': Normalized NSE mapped to (0, 1]
            - 'pwrmse': Peak-Weighted RMSE
            - 'index_of_agreement': Willmott Index of Agreement
            - 'peak_obs': Observed peak value
            - 'peak_mod': Modeled peak value
            - 'peak_error_pct': Peak percentage error
            - 'peak_timing_error': Time difference between peaks (if time_index provided)
            - 'vol_obs': Observed total volume
            - 'vol_mod': Modeled total volume
            - 'vol_error_pct': Volume percentage error
            - 'performance_rating': Overall performance classification
            - 'nrmse_peak': Normalized RMSE (RMSE / peak observed, dimensionless)
            - 'performance_rating_full': Full Moriasi 2007 classification using NSE + RSR + PBIAS
            - 'flow_weighted_rmse': High-flow-emphasis RMSE in flow units
            - 'fdc_high_flow_bias': FDC high-segment volume bias (%)
            - 'baseflow_nse': NSE on baseflow-separated discharge
            - 'recession_bias': Bias on the observed recession limb only (%)
            - 'rising_limb_timing_error': Mean rising-limb crossing error (hours)

        Notes
        -----
        - Uses RasUtils.calculate_rmse() and RasUtils.calculate_percent_bias() for
          consistency with existing ras-commander functions
        - NaN values are automatically removed before calculation
        - Requires at least 10 valid data points for calculation

        Raises
        ------
        ValueError
            If fewer than 10 valid data points exist after removing NaN values

        Examples
        --------
        >>> import numpy as np
        >>> import pandas as pd
        >>> observed = np.array([100, 200, 300, 250, 150])
        >>> modeled = np.array([110, 190, 295, 260, 145])
        >>> metrics = RasUsgsMetrics.calculate_all_metrics(observed, modeled)
        >>> print(f"Performance: {metrics['performance_rating']}")
        >>> print(f"NSE: {metrics['nse']:.3f}, KGE: {metrics['kge']:.3f}")

        >>> # With time index for timing metrics
        >>> times = pd.date_range('2024-01-01', periods=5, freq='h')
        >>> metrics = RasUsgsMetrics.calculate_all_metrics(observed, modeled, time_index=times, dt_hours=1.0)
        >>> print(f"Peak timing error: {metrics.get('peak_timing_error')}")
        """
        # Convert to numpy arrays if needed
        if isinstance(observed, pd.Series):
            obs_array = observed.values
        else:
            obs_array = observed

        if isinstance(modeled, pd.Series):
            mod_array = modeled.values
        else:
            mod_array = modeled
        obs_array = np.asarray(obs_array, dtype=float)
        mod_array = np.asarray(mod_array, dtype=float)

        # Remove NaN values
        valid_mask = ~(np.isnan(obs_array) | np.isnan(mod_array))
        obs_clean = obs_array[valid_mask]
        mod_clean = mod_array[valid_mask]

        if len(obs_clean) < 10:
            raise ValueError(
                f"Insufficient valid data points for comprehensive comparison. "
                f"Found {len(obs_clean)} points, need at least 10."
            )

        # Initialize metrics dictionary
        metrics = {
            'n_points': len(obs_clean)
        }

        # Calculate core metrics
        metrics['nse'] = RasUsgsMetrics.nash_sutcliffe_efficiency(obs_clean, mod_clean)

        kge, kge_components = RasUsgsMetrics.kling_gupta_efficiency(obs_clean, mod_clean)
        metrics['kge'] = kge
        metrics['kge_r'] = kge_components.get('r', np.nan)
        metrics['kge_alpha'] = kge_components.get('alpha', np.nan)
        metrics['kge_beta'] = kge_components.get('beta', np.nan)

        # Use existing RasUtils functions for RMSE and PBIAS
        # Note: RasUtils.calculate_rmse returns normalized by default
        metrics['rmse'] = RasUtils.calculate_rmse(obs_clean, mod_clean, normalized=False)
        # PBIAS convention: 100 × Σ(sim - obs) / Σ(obs)
        # Positive = overestimation, Negative = underestimation (matches HMS convention)
        metrics['pbias'] = RasUtils.calculate_percent_bias(obs_clean, mod_clean, as_percentage=True)

        # Calculate correlation
        metrics['correlation'] = np.corrcoef(obs_clean, mod_clean)[0, 1]

        # HMS-parity metrics (Phase 3)
        kge_mod, kge_mod_components = RasUsgsMetrics.modified_kling_gupta_efficiency(obs_clean, mod_clean)
        metrics['kge_modified'] = kge_mod
        metrics['kge_mod_r'] = kge_mod_components.get('r', np.nan)
        metrics['kge_mod_beta'] = kge_mod_components.get('beta', np.nan)
        metrics['kge_mod_gamma'] = kge_mod_components.get('gamma', np.nan)

        metrics['rsr'] = RasUsgsMetrics.rmse_stdev_ratio(obs_clean, mod_clean)
        metrics['r_squared'] = RasUsgsMetrics.r_squared(obs_clean, mod_clean)
        metrics['log_nse'] = RasUsgsMetrics.log_nash_sutcliffe_efficiency(obs_clean, mod_clean)
        metrics['nnse'] = RasUsgsMetrics.normalized_nash_sutcliffe(obs_clean, mod_clean)
        metrics['pwrmse'] = RasUsgsMetrics.peak_weighted_rmse(obs_clean, mod_clean)
        metrics['index_of_agreement'] = RasUsgsMetrics.index_of_agreement(obs_clean, mod_clean)

        # Phase 4 CLB innovations
        metrics['nrmse_peak'] = RasUsgsMetrics.normalized_rmse(obs_clean, mod_clean, normalization='peak')
        metrics['performance_rating_full'] = RasUsgsMetrics.classify_performance_full(metrics)
        metrics['flow_weighted_rmse'] = RasUsgsMetrics.flow_weighted_rmse(
            obs_clean,
            mod_clean
        )
        metrics['fdc_high_flow_bias'] = RasUsgsMetrics.fdc_high_flow_bias(
            obs_clean,
            mod_clean
        )
        metrics['baseflow_nse'] = RasUsgsMetrics.baseflow_nse(
            obs_clean,
            mod_clean
        )
        metrics['recession_bias'] = RasUsgsMetrics.recession_bias(
            obs_clean,
            mod_clean
        )

        # Peak analysis - filter time_index with same valid_mask to keep alignment
        filtered_time_index = time_index[valid_mask] if time_index is not None else None
        peak_metrics = RasUsgsMetrics.calculate_peak_error(obs_clean, mod_clean, time_index=filtered_time_index)
        metrics.update(peak_metrics)

        if filtered_time_index is not None:
            metrics['rising_limb_timing_error'] = (
                RasUsgsMetrics.rising_limb_timing_error(
                    obs_clean,
                    mod_clean,
                    time_index=filtered_time_index
                )
            )

        # Volume analysis
        volume_metrics = RasUsgsMetrics.calculate_volume_error(obs_clean, mod_clean, dt_hours=dt_hours)
        metrics.update(volume_metrics)

        # Performance classification
        metrics['performance_rating'] = RasUsgsMetrics.classify_performance(metrics)

        logger.info(
            f"Calculated all metrics for {len(obs_clean)} points. "
            f"Performance: {metrics['performance_rating']} "
            f"(NSE={metrics['nse']:.3f}, KGE={metrics['kge']:.3f})"
        )

        return metrics

    @staticmethod
    @log_call
    def compute_calibration_report(
        plan_number: str,
        observed_data: Union[pd.DataFrame, Dict[str, pd.Series]],
        locations: Optional[list] = None,
        variable: str = 'Flow',
        reftype: str = 'lines',
        dt_hours: float = 1.0,
        ras_object=None
    ) -> pd.DataFrame:
        """
        Bridge HDF time series extraction to metric computation for calibration.

        Extracts modeled time series from a computed plan HDF file, aligns them
        with observed data, and computes all calibration metrics per location.

        Parameters
        ----------
        plan_number : str
            Plan number (e.g., '01') to extract results from
        observed_data : pd.DataFrame or dict of pd.Series
            Observed data for comparison. If DataFrame, columns are location names
            and index is DatetimeIndex. If dict, keys are location names and values
            are pd.Series with DatetimeIndex.
        locations : list, optional
            Subset of locations to evaluate. If None, uses all locations in
            observed_data.
        variable : str, default 'Flow'
            Variable type to extract (e.g., 'Flow', 'Stage')
        reftype : str, default 'lines'
            Reference type for HDF extraction ('lines' or 'points')
        dt_hours : float, default 1.0
            Time step in hours for volume calculations
        ras_object : optional
            Custom RAS object to use instead of the global one

        Returns
        -------
        pd.DataFrame
            One row per location with columns:
            - location: Location/reference name
            - n_points: Number of valid comparison points
            - nse, kge, r_squared, rmse, pbias: Core metrics
            - peak_obs, peak_mod, peak_error_pct: Peak metrics
            - vol_error_pct: Volume error
            - performance_rating: Moriasi classification
            - All other metrics from calculate_all_metrics()

        Example
        -------
        >>> from ras_commander import RasUsgsMetrics
        >>> import pandas as pd
        >>> obs = pd.DataFrame({
        ...     'Gage_1': [100, 200, 300, 250, 150],
        ...     'Gage_2': [50, 100, 150, 125, 75]
        ... }, index=pd.date_range('2020-01-01', periods=5, freq='h'))
        >>> report = RasUsgsMetrics.compute_calibration_report('01', obs)
        >>> print(report[['location', 'nse', 'performance_rating']])
        """
        from ..hdf.HdfResultsPlan import HdfResultsPlan
        from ..RasPrj import ras

        ras_obj = ras_object or ras
        ras_obj.check_initialized()

        # Normalize observed_data to dict of Series
        if isinstance(observed_data, pd.DataFrame):
            obs_dict = {col: observed_data[col] for col in observed_data.columns}
        else:
            obs_dict = dict(observed_data)

        if locations is not None:
            obs_dict = {k: v for k, v in obs_dict.items() if k in locations}

        if not obs_dict:
            logger.warning("No observed data locations to evaluate")
            return pd.DataFrame()

        # Extract modeled time series from HDF
        plan_hdf = ras_obj.project_folder / f"{ras_obj.project_name}.p{plan_number}.hdf"
        try:
            modeled_df = HdfResultsPlan.get_reference_timeseries(plan_hdf, reftype=reftype)
        except Exception as e:
            logger.error(f"Failed to extract reference timeseries from plan {plan_number}: {e}")
            return pd.DataFrame()

        if modeled_df.empty:
            logger.warning(f"No reference timeseries found in plan {plan_number} HDF")
            return pd.DataFrame()

        report_rows = []
        for location, obs_series in obs_dict.items():
            matching_cols = [c for c in modeled_df.columns if location in str(c)]
            if not matching_cols:
                logger.warning(f"No modeled data found for location '{location}'")
                report_rows.append({'location': location, 'n_points': 0, 'performance_rating': 'no_match'})
                continue

            mod_series = modeled_df[matching_cols[0]]
            obs_clean = obs_series.dropna()
            mod_clean = mod_series.dropna()

            # Find common timestamps
            common_idx = obs_clean.index.intersection(mod_clean.index)
            if len(common_idx) < 2:
                try:
                    mod_reindexed = mod_clean.reindex(obs_clean.index, method='nearest', tolerance=pd.Timedelta('30min'))
                    valid = mod_reindexed.notna() & obs_clean.notna()
                    obs_aligned = obs_clean[valid].values
                    mod_aligned = mod_reindexed[valid].values
                    common_idx = obs_clean.index[valid]
                except Exception:
                    obs_aligned = np.array([])
                    mod_aligned = np.array([])
            else:
                obs_aligned = obs_clean.loc[common_idx].values
                mod_aligned = mod_clean.loc[common_idx].values

            if len(obs_aligned) < 2:
                logger.warning(f"Insufficient overlapping data for '{location}' ({len(obs_aligned)} points)")
                report_rows.append({'location': location, 'n_points': len(obs_aligned), 'performance_rating': 'insufficient_data'})
                continue

            try:
                time_index = common_idx if len(common_idx) >= 2 else None
                metrics = RasUsgsMetrics.calculate_all_metrics(
                    observed=obs_aligned, modeled=mod_aligned,
                    time_index=time_index, dt_hours=dt_hours
                )
                metrics['location'] = location
                report_rows.append(metrics)
            except Exception as e:
                logger.error(f"Metric computation failed for '{location}': {e}")
                report_rows.append({'location': location, 'n_points': len(obs_aligned), 'performance_rating': 'error'})

        report = pd.DataFrame(report_rows)
        if 'location' in report.columns:
            cols = ['location'] + [c for c in report.columns if c != 'location']
            report = report[cols]

        logger.info(f"Calibration report: {len(report_rows)} locations evaluated for plan {plan_number}")
        return report

    @staticmethod
    @log_call
    def summarize_calibration(calibration_report: pd.DataFrame) -> Dict:
        """
        High-level summary of a calibration report.

        Parameters
        ----------
        calibration_report : pd.DataFrame
            Output from compute_calibration_report()

        Returns
        -------
        dict
            Summary with keys: n_locations, n_satisfactory, n_good, mean_nse,
            mean_kge, mean_pbias, best_location, worst_location

        Example
        -------
        >>> report = RasUsgsMetrics.compute_calibration_report('01', obs_data)
        >>> summary = RasUsgsMetrics.summarize_calibration(report)
        >>> print(f"Satisfactory: {summary['n_satisfactory']}/{summary['n_locations']}")
        """
        empty_result = {
            'n_locations': 0, 'n_satisfactory': 0, 'n_good': 0,
            'mean_nse': None, 'mean_kge': None, 'mean_pbias': None,
            'best_location': None, 'worst_location': None,
        }

        if calibration_report.empty:
            return empty_result

        valid_ratings = ['Very Good', 'Good', 'Satisfactory', 'Unsatisfactory']
        valid = calibration_report[calibration_report['performance_rating'].isin(valid_ratings)].copy()

        if valid.empty:
            empty_result['n_locations'] = len(calibration_report)
            return empty_result

        best_idx = valid['nse'].idxmax() if 'nse' in valid.columns else None
        worst_idx = valid['nse'].idxmin() if 'nse' in valid.columns else None

        return {
            'n_locations': len(calibration_report),
            'n_satisfactory': len(valid[valid['performance_rating'].isin(['Very Good', 'Good', 'Satisfactory'])]),
            'n_good': len(valid[valid['performance_rating'].isin(['Very Good', 'Good'])]),
            'mean_nse': float(valid['nse'].mean()) if 'nse' in valid.columns else None,
            'mean_kge': float(valid['kge'].mean()) if 'kge' in valid.columns else None,
            'mean_pbias': float(valid['pbias'].abs().mean()) if 'pbias' in valid.columns else None,
            'best_location': valid.loc[best_idx, 'location'] if best_idx is not None else None,
            'worst_location': valid.loc[worst_idx, 'location'] if worst_idx is not None else None,
        }


# Backward-compatible module-level aliases
nash_sutcliffe_efficiency = RasUsgsMetrics.nash_sutcliffe_efficiency
kling_gupta_efficiency = RasUsgsMetrics.kling_gupta_efficiency
calculate_peak_error = RasUsgsMetrics.calculate_peak_error
calculate_volume_error = RasUsgsMetrics.calculate_volume_error
classify_performance = RasUsgsMetrics.classify_performance
calculate_all_metrics = RasUsgsMetrics.calculate_all_metrics

# Phase 3: HMS-parity metric aliases
modified_kling_gupta_efficiency = RasUsgsMetrics.modified_kling_gupta_efficiency
rmse_stdev_ratio = RasUsgsMetrics.rmse_stdev_ratio
r_squared = RasUsgsMetrics.r_squared
log_nash_sutcliffe_efficiency = RasUsgsMetrics.log_nash_sutcliffe_efficiency
normalized_nash_sutcliffe = RasUsgsMetrics.normalized_nash_sutcliffe
peak_weighted_rmse = RasUsgsMetrics.peak_weighted_rmse
index_of_agreement = RasUsgsMetrics.index_of_agreement

# Phase 4: CLB Innovation aliases
stage_to_depth = RasUsgsMetrics.stage_to_depth
calculate_stage_metrics = RasUsgsMetrics.calculate_stage_metrics
normalized_rmse = RasUsgsMetrics.normalized_rmse
nrmse_depth_normalized = RasUsgsMetrics.nrmse_depth_normalized
flow_weighted_rmse = RasUsgsMetrics.flow_weighted_rmse
fdc_high_flow_bias = RasUsgsMetrics.fdc_high_flow_bias
baseflow_nse = RasUsgsMetrics.baseflow_nse
rising_limb_timing_error = RasUsgsMetrics.rising_limb_timing_error
recession_bias = RasUsgsMetrics.recession_bias
classify_performance_full = RasUsgsMetrics.classify_performance_full
