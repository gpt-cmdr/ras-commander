"""
ResultsParser - Parse HEC-RAS compute messages for errors and warnings.

This module provides utilities to analyze HEC-RAS computation messages
and extract summary information about execution status.
"""

from typing import Dict, Optional
import re

from ..LoggingConfig import get_logger, log_call
from .._rasprocess_messages import iter_native_lines

logger = get_logger(__name__)


class ResultsParser:
    """
    Parse HEC-RAS compute messages for errors and warnings.

    This is a static class - do not instantiate.

    Attributes:
        ERROR_KEYWORDS: Keywords indicating errors (case-insensitive)
        WARNING_KEYWORDS: Keywords indicating warnings (case-insensitive)

    Example:
        >>> from ras_commander.results import ResultsParser
        >>> result = ResultsParser.parse_compute_messages(compute_msgs_text)
        >>> if result['has_errors']:
        ...     print(f"Found {result['error_count']} errors")
    """

    # Exact vendor diagnostics that contain error-like words but are warnings.
    # Keep these patterns narrow: matching one must never hide a nearby failure.
    CLASSIFIED_WARNING_PATTERNS = {
        "hec_ras_edge_line_self_intersection": (
            r"^The generated edge lines have self intersections,\s*"
            r"the interpolation surface may not generate correctly because of this\.\s*"
            r"See the points in the error layer\.$"
        ),
        # HEC-RAS 6.1 reports an optional geometry layer that a plan lacks while
        # writing plan attributes; the computation continues and completes.
        "hec_ras_write_attribute_precheck_missing_geometry_layer": (
            r"^WRITE ATTR ERROR: ERROR: Geometry/[A-Za-z ]+ not found in WriteAttributePreCheck$"
        ),
        # HEC-RAS reports a time-step coupling residual with its river, reach,
        # and station even when the simulation continues to completion.
        "hec_ras_1d_2d_coupling_flow_residual": (
            r"^\d{2}[A-Z]{3}\d{4}\s+\d{2}:\d{2}:\d{2}\s+1D/2D Flow error\s+"
            r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?\s+"
            r"[^:\r\n]+\s+\d+(?:\.\d+)?\*?$"
        ),
        # HEC-RAS 6.4.1 banner after the run when a 2D bridge's flow went above or
        # beyond its rating curve; the bridge names follow on their own lines and
        # the simulation completes.  Results at those bridges deserve review.
        "hec_ras_2d_bridge_rating_curve_extrapolated": (
            r"^\*+\s*Error!\s*Extrapolated above/beyond 2D Bridge Rating Curve\s*\*+$"
        ),
    }

    # Observed fatal records take precedence over generic metric exclusions.
    # A normal timing footer can still follow an early solver termination.
    CLASSIFIED_ERROR_PATTERNS = {
        "hec_ras_unsteady_simulation_terminated": (
            r"^Unsteady Flow Simulation Terminated\.?$"
        ),
        "hec_ras_pipe_solution_unstable": (
            r"^Pipe Flow Solution went unstable in system:\s*\S.*$"
        ),
        # HEC-RAS 7.0.2 contains these two literals. The intervening text
        # has not been observed in a native compute record.
        "hec_ras_unsteady_warmup_termination": (
            r"^Simulation went unstable at: "
            r"[^\r\n]*"
            r"\(Simulation ended in warmup period\)$"
        ),
    }

    # Records Ras.exe writes when RasProcess stops while preparing a plan
    # (HEC-RAS 6.4.1), before any simulation runs. The plan HDF it leaves
    # holds only these messages, which still end with a timing footer and a
    # ``Complete Process`` record. The cause is in the error lines before
    # the marker, for example ``Error: No projection set, so HEC-RAS cannot
    # reproject these DSS rasters. ...``.
    PREPROCESS_FAILURE_PATTERNS = {
        "hec_ras_geometry_processing_failed": r"^Error Processing Geometry$",
        "hec_ras_event_conditions_failed": r"^Error processing event conditions$",
    }

    # Configurable keyword sets for error/warning detection
    # More specific patterns to avoid false positives from metric names
    ERROR_PATTERNS = [
        r'\berror\s*:',                    # "Error:" or "ERROR:"
        r'\berror\s*-',                    # "Error -" or "ERROR -"
        r'computation\s+failed',           # "computation failed"
        r'run\s+failed',                   # "run failed"
        r'failed\s+to',                    # "failed to..."
        r'unable\s+to',                    # "unable to..."
        r'cannot\s+',                      # "cannot ..."
        r'fatal\s+error',                  # "fatal error"
        r'exception\s*:',                  # "Exception:"
        r'aborted',                        # "aborted"
        r'terminated\s+abnormally',        # "terminated abnormally"
        r'\bwriter\s+failed\b',            # "Geometry Writer Failed"
        r'exit\s+code\s*=\s*[+-]?0*[1-9]\d*\b',  # Nonzero process exit code
        r'\berror\b',                      # HEC-RAS data_errors: "Error generating Mesh"
    ]

    # Exclusion patterns for known false positives (HEC-RAS metrics)
    ERROR_EXCLUSIONS = [
        r'volume\s+accounting\s+error',    # Volume accounting metric
        r'wsel\s+error',                   # Water surface elevation error metric
        r'error\s+\(ft\)',                 # Error in feet (metric)
        r'maximum.*error',                 # Maximum error metrics
        r'rs\s+wsel\s+error',              # Cross section wsel error (metric)
        r'\bpercent\s+error\b',            # Volume accounting table header/metric
        r'\berror\s+percent\s+error\b',    # Volume accounting table header
        r'\bcell\s+error\b',               # Iteration/convergence table header
        r'\berror\s+node\s+or\s+conduit\b', # Pipe network iteration table header
        r'iterations',                     # Lines with iteration counts
        r'\b0\s+errors?\b',               # Explicit zero-error summary
        r'\berrors?\s*[:=]\s*0\b',       # "Errors: 0" / "Error = 0"
    ]

    WARNING_KEYWORDS = [
        'warning',
        'caution',
        'notice',
        'exceeded',
        'unstable',
        'convergence',
        'may not generate correctly',
    ]

    # A completion signal is authoritative only when it occupies the whole
    # record.  Substrings such as "Did not Complete Process" or
    # "Complete Process failed" are not completion evidence.
    _COMPLETE_PROCESS_LINE = re.compile(
        r"^Complete Process(?:\s+(?:(?:\d+\s*:\s*)+\d+|"
        r"\d+(?:\.\d+)?(?:[xX]|(?i:\s*sec(?:ond)?s?))?))?\s*$"
    )

    # HEC-RAS opens the compute messages by echoing the user-supplied plan
    # title and the plan file name, for example
    # ``Plan: 'Automatic Calibration - Squared Error' (Manning'snCalibra.p03)``.
    # That record is not a diagnostic, so its text is not scanned for error or
    # warning keywords. The title may itself contain quotes or parentheses;
    # the record must still end with a single parenthesized identifier.
    _PLAN_HEADER_LINE = re.compile(r"^Plan:\s*'.*'\s*\([^()\r\n]+\)$")

    @staticmethod
    def _is_plan_header_line(line: str) -> bool:
        """Return whether one stripped line is the echoed plan-title header."""
        return ResultsParser._PLAN_HEADER_LINE.fullmatch(line) is not None

    @staticmethod
    def _has_complete_process_record(messages: str) -> bool:
        """Return whether messages contain an exact completion record."""
        if not messages:
            return False
        return any(
            ResultsParser._COMPLETE_PROCESS_LINE.fullmatch(line) is not None
            for line in messages.splitlines()
        )

    @staticmethod
    @log_call
    def parse_compute_messages(messages: str) -> Dict:
        """
        Parse compute messages and extract summary information.

        Analyzes HEC-RAS compute messages to determine completion status,
        detect errors and warnings, and extract the first error line for
        quick diagnosis.

        Args:
            messages: Raw compute messages text from HDF or .txt file

        Returns:
            dict: Summary with keys:
                - completed (bool): True if an exact "Complete Process" record
                  exists; a timing footer alone does not establish success
                - has_errors (bool): True if error keywords found
                - has_warnings (bool): True if warning keywords found
                - error_count (int): Number of lines with error keywords
                - warning_count (int): Number of lines with warning keywords
                - first_error_line (str or None): First line containing error (truncated to 200 chars)
                - diagnostics (list[dict]): Reason-coded warning/fatal diagnostics
                  classified separately from generic warning and error keywords.
                  A HEC-RAS ``WARNING:`` record and its more deeply indented
                  detail lines form one ``hec_ras_labeled_warning`` entry with a
                  ``details`` list. Words such as "cannot" in that record do
                  not make it an error; an explicit native failure line, such
                  as ``Geometry Writer Failed``, still does.

        The ``Plan: '<title>' (<plan file>)`` header that HEC-RAS echoes at
        the start of the messages is user-supplied text. It is not scanned for
        error or warning keywords, so a plan titled "... Squared Error" is not
        reported as an error.

        Example:
            >>> result = ResultsParser.parse_compute_messages("Complete Process\\nWarning: High velocity")
            >>> result['has_errors'], result['warning_count']
            (False, 1)
        """
        if not messages:
            return {
                'completed': False,
                'has_errors': False,
                'has_warnings': False,
                'error_count': 0,
                'warning_count': 0,
                'first_error_line': None,
                'diagnostics': [],
            }

        # Check for an exact completion record, not a misleading substring.
        completed = ResultsParser._has_complete_process_record(messages)

        # Count errors and warnings
        error_count = 0
        warning_count = 0
        first_error_line = None
        diagnostics = []
        labeled_warnings = {}

        # Compile error patterns
        error_patterns = [re.compile(pattern, re.IGNORECASE) for pattern in ResultsParser.ERROR_PATTERNS]
        exclusion_patterns = [re.compile(pattern, re.IGNORECASE) for pattern in ResultsParser.ERROR_EXCLUSIONS]
        classified_warning_patterns = {
            reason_code: re.compile(pattern, re.IGNORECASE)
            for reason_code, pattern in ResultsParser.CLASSIFIED_WARNING_PATTERNS.items()
        }
        classified_error_patterns = {
            reason_code: re.compile(pattern, re.IGNORECASE)
            for reason_code, pattern in ResultsParser.CLASSIFIED_ERROR_PATTERNS.items()
        }

        # Build regex pattern for warnings
        warning_pattern = re.compile(
            '|'.join(re.escape(kw) for kw in ResultsParser.WARNING_KEYWORDS),
            re.IGNORECASE
        )

        for line_stripped, warning_block in iter_native_lines(messages):
            if not line_stripped:
                continue

            # The echoed plan title is user text, not a diagnostic: a title
            # such as "Automatic Calibration - Squared Error" is not an error.
            if ResultsParser._is_plan_header_line(line_stripped):
                continue

            classified_error_code = next(
                (code for code, pattern in classified_error_patterns.items()
                 if pattern.fullmatch(line_stripped)),
                None,
            )
            if classified_error_code is not None:
                error_count += 1
                if first_error_line is None:
                    first_error_line = line_stripped[:200]
                diagnostics.append({
                    'reason_code': classified_error_code,
                    'severity': 'error',
                    'message': line_stripped,
                })
                continue

            classified_warning_code = next(
                (
                    reason_code
                    for reason_code, pattern in classified_warning_patterns.items()
                    if pattern.fullmatch(line_stripped)
                ),
                None,
            )
            if classified_warning_code is not None:
                warning_count += 1
                diagnostics.append({
                    'reason_code': classified_warning_code,
                    'severity': 'warning',
                    'message': line_stripped,
                })
                continue

            # HEC-RAS labels validation warnings with ``WARNING:`` and indents
            # their details. Use that severity label, not keywords such as
            # "cannot" in the details. An explicit failure ends the block.
            if warning_block is not None:
                diagnostic = labeled_warnings.get(warning_block)
                if diagnostic is None:
                    warning_count += 1
                    diagnostic = {
                        'reason_code': 'hec_ras_labeled_warning',
                        'severity': 'warning',
                        'message': line_stripped,
                        'details': [],
                    }
                    labeled_warnings[warning_block] = diagnostic
                    diagnostics.append(diagnostic)
                else:
                    diagnostic['details'].append(line_stripped)
                continue

            # Check for errors with exclusion filtering
            is_error = False
            for error_pat in error_patterns:
                if error_pat.search(line_stripped):
                    # Check if this matches an exclusion pattern (false positive)
                    is_excluded = any(excl.search(line_stripped) for excl in exclusion_patterns)
                    if not is_excluded:
                        is_error = True
                        break

            if is_error:
                error_count += 1
                if first_error_line is None:
                    # Truncate to 200 chars for storage efficiency
                    first_error_line = line_stripped[:200]

            # Check for warnings (only if not already counted as error)
            elif warning_pattern.search(line_stripped):
                warning_count += 1

        return {
            'completed': completed,
            'has_errors': error_count > 0,
            'has_warnings': warning_count > 0,
            'error_count': error_count,
            'warning_count': warning_count,
            'first_error_line': first_error_line,
            'diagnostics': diagnostics,
        }

    @staticmethod
    @log_call
    def preprocessing_failure(messages: str) -> Optional[Dict]:
        """Return why HEC-RAS stopped while preparing a plan, or None.

        HEC-RAS (Ras.exe) runs RasProcess to write the geometry and event
        conditions before the simulation. When that step fails, the plan HDF
        holds only the compute messages, and the cause is written there and
        nowhere else that ``compute_plan`` reads. The run is a preprocessing
        failure only when a ``PREPROCESS_FAILURE_PATTERNS`` record is present.

        Returns:
            dict or None: ``reason_code`` (the first marker found) and
            ``messages``, the error lines in the order HEC-RAS wrote them,
            for example ``["Error: No projection set, so HEC-RAS cannot
            reproject these DSS rasters. ...", "Error processing
            Precipitation data, exiting...", "Error processing event
            conditions"]``. Labeled warning blocks, records that match
            ``CLASSIFIED_WARNING_PATTERNS`` and the echoed plan header are not
            error lines.
        """
        if not messages:
            return None
        markers = {
            code: re.compile(pattern, re.IGNORECASE)
            for code, pattern in ResultsParser.PREPROCESS_FAILURE_PATTERNS.items()
        }
        error_patterns = [re.compile(p, re.IGNORECASE) for p in ResultsParser.ERROR_PATTERNS]
        exclusions = [re.compile(p, re.IGNORECASE) for p in ResultsParser.ERROR_EXCLUSIONS]
        known_warnings = [
            re.compile(p, re.IGNORECASE)
            for p in ResultsParser.CLASSIFIED_WARNING_PATTERNS.values()
        ]
        reason_code = None
        lines = []
        for line, warning_block in iter_native_lines(messages):
            if not line or warning_block is not None:
                continue
            if ResultsParser._is_plan_header_line(line):
                continue
            code = next((c for c, p in markers.items() if p.fullmatch(line)), None)
            if code is not None:
                reason_code = reason_code or code
                lines.append(line)
                continue
            # Only a whole-record match is a known warning, so a failure on
            # another line, or appended to the same line, is still reported.
            if any(p.fullmatch(line) for p in known_warnings):
                continue
            if any(p.search(line) for p in error_patterns) and not any(
                p.search(line) for p in exclusions
            ):
                lines.append(line)
        if reason_code is None:
            return None
        return {"reason_code": reason_code, "messages": lines}

    @staticmethod
    @log_call
    def is_successful_completion(messages: str) -> bool:
        """
        Quick check if computation completed successfully.

        A computation is considered successful if it contains "Complete Process"
        and has no error keywords.

        Args:
            messages: Raw compute messages text

        Returns:
            bool: True if completed without errors
        """
        result = ResultsParser.parse_compute_messages(messages)
        return result['completed'] and not result['has_errors']

    # Task name aliases - maps various HEC-RAS version task names to standardized keys
    TASK_NAME_ALIASES = {
        'Complete Process': 'complete_process',
        'Unsteady Flow Computations': 'unsteady_compute',
        'Completing Geometry': 'geometry',
        'Completing Geometry, Flow and Plan': 'geometry',  # HEC-RAS 6.6 variant
        'Preprocessing Geometry': 'preprocessing',
        'Completing Event Conditions': 'event_conditions',
    }

    @staticmethod
    def _parse_compute_time(time_str: str) -> Optional[float]:
        """
        Parse HEC-RAS time format to seconds.

        Handles various formats found in compute messages:
        - '<1': Sub-second operations (estimated as 0.5 seconds)
        - '27': Seconds only
        - '6:24': Minutes:seconds (mm:ss)
        - '1:23:45': Hours:minutes:seconds (hh:mm:ss)

        Args:
            time_str: Time string from compute messages

        Returns:
            float: Time in seconds, or None if unparseable
        """
        if not time_str:
            return None

        time_str = time_str.strip()
        if not time_str:
            return None

        # Handle sub-second indicator
        if time_str == '<1':
            return 0.5  # Estimate for sub-second operations

        parts = time_str.split(':')
        try:
            if len(parts) == 1:  # seconds only: '27'
                return float(parts[0])
            elif len(parts) == 2:  # mm:ss: '6:24'
                return int(parts[0]) * 60 + int(parts[1])
            elif len(parts) == 3:  # hh:mm:ss: '1:23:45'
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return None

        return None

    @staticmethod
    @log_call
    def parse_compute_messages_runtime(messages: str) -> Dict:
        """
        Parse compute messages for runtime data (fallback for pre-6.4 HEC-RAS).

        This method parses the "Computations Summary" section of compute messages
        to extract runtime metrics. This is useful for HEC-RAS versions before 6.4
        that do not store runtime data in structured HDF paths.

        Args:
            messages: Raw compute messages text from HDF or .txt file

        Returns:
            dict: Runtime data with keys:
                - runtime_complete_process_seconds: float | None
                - runtime_unsteady_compute_seconds: float | None
                - runtime_geometry_seconds: float | None
                - runtime_preprocessing_seconds: float | None
                - runtime_event_conditions_seconds: float | None
                - complete_process_speed: float | None (simulation/runtime ratio)
                - unsteady_flow_speed: float | None
                - vol_error_percent: float | None

        Example:
            >>> messages = '''
            ... Computations Summary
            ... Computation Task	Time(hh:mm:ss)
            ... Complete Process	    6:41
            ... Overall Volume Accounting Error as percentage:           0.01866
            ... '''
            >>> result = ResultsParser.parse_compute_messages_runtime(messages)
            >>> result['runtime_complete_process_seconds']
            401.0
        """
        result = {
            'runtime_complete_process_seconds': None,
            'runtime_unsteady_compute_seconds': None,
            'runtime_geometry_seconds': None,
            'runtime_preprocessing_seconds': None,
            'runtime_event_conditions_seconds': None,
            'complete_process_speed': None,
            'unsteady_flow_speed': None,
            'vol_error_percent': None,
        }

        if not messages:
            return result

        lines = messages.split('\n')

        # State machine for parsing
        in_task_table = False
        in_speed_table = False

        # Regex patterns
        # Task/time line: "Completing Geometry	      27" or "Unsteady Flow Computations	<1"
        # Format is: task_name + tab + optional_spaces + time_value
        # Note: Some time values like "<1" have no extra spaces, others like "27" have padding
        task_time_pattern = re.compile(
            r'^([A-Za-z,\s]+?)\t\s*(<?[\d:.]+)'
            r'(?:\s*sec(?:ond)?s?)?\s*$',
            re.IGNORECASE,
        )

        # Speed line: "Unsteady Flow Computations	673x" or "Complete Process	646x"
        # Format is: task_name + tab + optional_spaces + speed_value + optional 'x'
        speed_pattern = re.compile(r'^([A-Za-z\s]+?)\t\s*([\d.]+)x?\s*$')

        # Volume error: "Overall Volume Accounting Error as percentage:           0.01866"
        vol_error_pattern = re.compile(
            r'Overall Volume Accounting Error as percentage:\s*([\d.]+)',
            re.IGNORECASE
        )

        for line in lines:
            line_stripped = line.strip()

            # Check for volume error (can appear anywhere)
            vol_match = vol_error_pattern.search(line_stripped)
            if vol_match:
                try:
                    result['vol_error_percent'] = float(vol_match.group(1))
                except ValueError:
                    pass

            # Detect table sections
            if (
                ('Computation Task' in line and 'Time' in line)
                or re.fullmatch(r'Task\s+Time', line_stripped, re.IGNORECASE)
            ):
                in_task_table = True
                in_speed_table = False
                continue

            if 'Computation Speed' in line and 'Simulation' in line:
                in_task_table = False
                in_speed_table = True
                continue

            # Skip empty lines and header lines
            if not line_stripped:
                continue

            if line_stripped.startswith('Computations Summary'):
                continue

            # Parse task/time table
            if in_task_table:
                match = task_time_pattern.match(line_stripped)
                if match:
                    task_name = match.group(1).strip()
                    time_str = match.group(2).strip()
                    time_seconds = ResultsParser._parse_compute_time(time_str)

                    # Map task name to standardized key
                    task_key = ResultsParser.TASK_NAME_ALIASES.get(task_name)
                    if task_key and time_seconds is not None:
                        if task_key == 'complete_process':
                            result['runtime_complete_process_seconds'] = time_seconds
                        elif task_key == 'unsteady_compute':
                            result['runtime_unsteady_compute_seconds'] = time_seconds
                        elif task_key == 'geometry':
                            result['runtime_geometry_seconds'] = time_seconds
                        elif task_key == 'preprocessing':
                            result['runtime_preprocessing_seconds'] = time_seconds
                        elif task_key == 'event_conditions':
                            result['runtime_event_conditions_seconds'] = time_seconds

            # Parse speed table
            if in_speed_table:
                match = speed_pattern.match(line_stripped)
                if match:
                    task_name = match.group(1).strip()
                    speed_str = match.group(2).strip()
                    try:
                        speed_value = float(speed_str)
                        if 'Complete Process' in task_name:
                            result['complete_process_speed'] = speed_value
                        elif 'Unsteady Flow' in task_name:
                            result['unsteady_flow_speed'] = speed_value
                    except ValueError:
                        pass

        return result
