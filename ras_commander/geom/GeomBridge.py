"""
GeomBridge - Bridge operations for HEC-RAS geometry files

This module provides functionality for reading bridge structure data
from HEC-RAS plain text geometry files (.g##).

All methods are static and designed to be used without instantiation.

List of Functions:
- get_bridges() - List all bridges with metadata
- get_deck() - Read deck geometry (stations, elevations, lowchord)
- get_piers() - Read pier definitions (widths, elevations)
- get_abutment() - Read abutment geometry
- get_approach_sections() - Read BR U/BR D approach sections
- get_bridge_opening_xs() - Read inside-bridge ground profile (sections 2/3)
- get_coefficients() - Read hydraulic coefficients
- get_hydraulic_methods() - Read bridge low-flow/high-flow method selections
- set_hydraulic_methods() - Set bridge low-flow/high-flow method selections
- get_htab() - Read hydraulic table parameters (returns DataFrame)
- get_htab_dict() - Read hydraulic table parameters (returns dict with invert)
- set_deck() - Create/replace bridge deck, high chord, and low chord blocks
- set_piers() - Create/replace/remove bridge pier blocks
- set_abutments() - Create/replace/remove bridge abutment blocks
- set_approach_sections() - Create/replace/remove BR U/BR D approach blocks
- set_coefficients() - Create/replace BR Coef, WSPro, and BC Design lines
- delete_bridges() - Remove Type 3 bridge/culvert nodes from a reach

Example Usage:
    >>> from ras_commander import GeomBridge
    >>> from pathlib import Path
    >>>
    >>> # List all bridges
    >>> geom_file = Path("model.g08")
    >>> bridges_df = GeomBridge.get_bridges(geom_file)
    >>> print(f"Found {len(bridges_df)} bridges")
    >>>
    >>> # Get deck geometry
    >>> deck_df = GeomBridge.get_deck(geom_file, "River", "Reach", "25548")
    >>> print(deck_df)

Technical Notes:
    - Uses FORTRAN-era fixed-width format (8-char columns for numeric data)
    - Return types are all DataFrames (breaking change from RasStruct Dict returns)
"""

from pathlib import Path
from typing import Union, Optional, List, Dict, Any, Tuple
import pandas as pd
import numpy as np

from .._ras_text import _write_ras_text
from ..LoggingConfig import get_logger
from ..Decorators import log_call
from .GeomParser import GeomParser

logger = get_logger(__name__)


class GeomBridge:
    """
    Operations for parsing HEC-RAS bridges in geometry files.

    All methods are static and designed to be used without instantiation.
    """

    # HEC-RAS format constants
    FIXED_WIDTH_COLUMN = 8
    VALUES_PER_LINE = 10
    DEFAULT_SEARCH_RANGE = 100
    MAX_PARSE_LINES = 200

    # BR Coef= field 11 (index 10): the low-flow method selector. Verified by
    # native HEC-RAS 7.0.2 runs (6 stores momentum; 1, 3, 4 and 5 reach the
    # energy routine) and by HEC GUI-saved examples (2 = Yarnell in SIAM
    # hick85, 3 = WSPRO in Example 13 BOGCHIT, 1 = energy only). Code 0 is
    # "highest energy answer" among the computed methods. Codes outside this
    # table are decoded as low_flow_method=None and preserved on write.
    LOW_FLOW_METHOD_CODES = {
        'highest_energy': 0,
        'energy': 1,
        'yarnell': 2,
        'wspro': 3,
        'momentum': 6,
    }
    LOW_FLOW_METHOD_NAMES = {value: key for key, value in LOW_FLOW_METHOD_CODES.items()}
    HIGH_FLOW_METHODS = {'energy', 'pressure_weir'}

    BR_COEF_FIELD_NAMES = {
        0: 'use_energy',
        1: 'use_momentum',
        2: 'use_yarnell',
        3: 'yarnell_k',
        4: 'use_wspro',
        6: 'submerged_inlet_cd',
        7: 'submerged_inlet_outlet_cd',
        8: 'use_high_standard_step',
        9: 'momentum_cd',
        10: 'low_flow_method_code',
        11: 'low_chord_weir_check',
    }

    WSPRO_FIELD_NAMES = {
        0: 'left_top_elevation',
        1: 'right_top_elevation',
        2: 'left_toe_elevation',
        3: 'right_toe_elevation',
        4: 'abutment_type',
        5: 'abutment_slope',
        6: 'bridge_opening_width',
        7: 'centroid_station',
        8: 'wing_wall_type',
        9: 'wing_wall_width',
        10: 'wing_wall_angle',
        11: 'wing_wall_radius',
        12: 'guide_bank_type',
        13: 'guide_bank_length',
        14: 'guide_bank_offset',
        15: 'guide_bank_angle',
        16: 'piers_continuous',
        17: 'friction_slope_geometric_mean',
        18: 'use_tables',
        19: 'use_ce_approach',
        20: 'use_ce_guide_banks',
        21: 'use_ce_upstream_xs',
        22: 'use_ce_upstream_bridge',
        23: 'use_ce_downstream_bridge',
    }
    WSPRO_BOOLEAN_FIELDS = set(range(16, 24))
    WSPRO_FIELD_INDEXES = {name: idx for idx, name in WSPRO_FIELD_NAMES.items()}

    # HEC-RAS WSPRO Data editor labels for the named WSPro= fields. Several
    # historical key names differ from the editor label; these labels make
    # refusal messages match the HEC-RAS interface and native data errors.
    WSPRO_FIELD_LABELS = {
        'left_top_elevation': 'elevation of the top of the left embankment',
        'right_top_elevation': 'elevation of the top of the right embankment',
        'left_toe_elevation': 'elevation of the toe of the left abutment',
        'right_toe_elevation': 'elevation of the toe of the right abutment',
        'abutment_type': 'abutment type',
        'abutment_slope': 'slope of the abutments',
        'bridge_opening_width': 'top width of the embankment',
        'centroid_station': 'centroid stationing of the projected opening',
        'wing_wall_type': 'wing wall type',
        'wing_wall_width': 'length of the wing walls',
        'wing_wall_angle': 'angle of the wing walls',
        'wing_wall_radius': 'radius of the wing wall entrance rounding',
        'guide_bank_type': 'guide bank type',
        'guide_bank_length': 'length of the guide banks',
        'guide_bank_offset': 'offset of the guide banks',
        'guide_bank_angle': 'skew of the guide banks',
    }

    # Inputs that HEC-RAS 7.0.2 geometry preprocessing required whenever the
    # WSPRO low-flow method was computed (Bridge Hydraulics example). Missing
    # values failed preprocessing with "WSPro method selected for low flow
    # but ... not set" data errors. Conditional rules below also follow the
    # WSPRO data description in the HEC-RAS 6.1 User's Manual.
    WSPRO_REQUIRED_FIELDS = (
        'left_top_elevation',
        'right_top_elevation',
        'left_toe_elevation',
        'right_toe_elevation',
        'bridge_opening_width',
    )
    WSPRO_ABUTMENT_TYPES = {1, 2, 3, 4}
    WSPRO_SLOPE_REQUIRED_ABUTMENT_TYPES = {3}
    # 0 = none, 1 = angular, 2 = rounded.
    WSPRO_WING_WALL_REQUIRED_FIELDS = {
        0: (),
        1: ('wing_wall_width', 'wing_wall_angle'),
        2: ('wing_wall_width', 'wing_wall_radius'),
    }
    # 0 = none, 1 = straight, 2 = elliptical.
    WSPRO_GUIDE_BANK_REQUIRED_FIELDS = {
        0: (),
        1: ('guide_bank_length', 'guide_bank_offset', 'guide_bank_angle'),
        2: ('guide_bank_length', 'guide_bank_offset'),
    }

    @staticmethod
    def _find_bridge(lines: List[str], river: str, reach: str, rs: str) -> Optional[int]:
        """Find bridge/culvert section and return line index of 'Bridge Culvert-' marker."""
        current_river = None
        current_reach = None
        last_rs = None

        for i, line in enumerate(lines):
            if line.startswith("River Reach="):
                values = GeomParser.extract_comma_list(line, "River Reach")
                if len(values) >= 2:
                    current_river = values[0]
                    current_reach = values[1]

            elif line.startswith("Type RM Length L Ch R ="):
                value_str = GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
                values = [v.strip() for v in value_str.split(',')]
                if len(values) > 1:
                    last_rs = values[1]

            elif line.startswith("Bridge Culvert-"):
                if (current_river == river and
                    current_reach == reach and
                    last_rs == rs):
                    logger.debug(f"Found bridge at line {i}: {river}/{reach}/RS {rs}")
                    return i

        logger.debug(f"Bridge not found: {river}/{reach}/RS {rs}")
        return None

    @staticmethod
    def _find_structure(lines: List[str], river: str, reach: str, rs: str) -> Optional[Dict[str, Any]]:
        """
        Find any internal structure section and return its structure metadata.

        Returns:
            Structure dict from _find_all_structures() or None if not found.
        """
        rs = str(rs)

        for structure in GeomBridge._find_all_structures(lines):
            if (structure['river'] == river and
                    structure['reach'] == reach and
                    str(structure['rs']) == rs):
                return structure

        logger.debug(f"Structure not found: {river}/{reach}/RS {rs}")
        return None

    @staticmethod
    def _parse_bridge_header(line: str) -> Dict[str, Any]:
        """Parse 'Bridge Culvert-' header line into dict of flags."""
        value_part = line.replace("Bridge Culvert-", "").strip()
        parts = [p.strip() for p in value_part.split(',')]

        flags = {}
        flag_names = ['flag1', 'flag2', 'flag3', 'flag4', 'flag5']
        for i, name in enumerate(flag_names):
            if i < len(parts) and parts[i]:
                try:
                    flags[name] = int(parts[i])
                except ValueError:
                    flags[name] = None
            else:
                flags[name] = None

        return flags

    @staticmethod
    def _split_line_ending(line: str) -> tuple:
        """Split a text line into body and original line ending."""
        if line.endswith('\r\n'):
            return line[:-2], '\r\n'
        if line.endswith('\n'):
            return line[:-1], '\n'
        if line.endswith('\r'):
            return line[:-1], '\r'
        return line, ''

    @staticmethod
    def _split_comma_fields_from_line(line: str, prefix: str) -> List[str]:
        """Return comma fields after a HEC-RAS keyword while preserving field padding."""
        body, _ = GeomBridge._split_line_ending(line)
        return body[len(prefix):].split(',')

    @staticmethod
    def _parse_float_field(field: str) -> Optional[float]:
        stripped = field.strip()
        if not stripped:
            return None
        try:
            return float(stripped)

        except ValueError:
            return None

    @staticmethod
    def _is_missing(value: Any) -> bool:
        """Return True for None/NaN values without treating lists as ambiguous."""
        if value is None:
            return True
        try:
            return bool(pd.isna(value))
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _format_csv_value(value: Any, precision: int = 6) -> str:
        """Format a scalar for HEC-RAS comma-delimited geometry records."""
        if GeomBridge._is_missing(value):
            return ""

        if isinstance(value, (np.integer, int)):
            return str(int(value))

        if isinstance(value, (np.floating, float)):
            value = float(value)
            if np.isnan(value):
                return ""
            if value.is_integer():
                return str(int(value))
            return f"{value:.{precision}f}".rstrip('0').rstrip('.')

        try:
            float_value = float(value)
            if float_value.is_integer():
                return str(int(float_value))
            return f"{float_value:.{precision}f}".rstrip('0').rstrip('.')
        except (TypeError, ValueError):
            return str(value).strip()

    @staticmethod
    def _format_csv_line(keyword: str, values: List[Any]) -> str:
        """Format a keyword=value1,value2,... geometry record."""
        return f"{keyword}={','.join(GeomBridge._format_csv_value(v) for v in values)}\n"

    @staticmethod
    def _parse_csv_values(line: str) -> List[str]:
        """Parse raw comma-delimited values from a HEC-RAS geometry record."""
        value = line.split('=', 1)[1] if '=' in line else line
        return [part.strip() for part in value.rstrip('\n\r').split(',')]

    @staticmethod
    def _parse_optional_float(value: Any) -> Optional[float]:
        """Parse optional numeric values from geometry CSV fields."""
        if GeomBridge._is_missing(value):
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _parse_int_field(field: str) -> Optional[int]:
        value = GeomBridge._parse_float_field(field)
        if value is None:
            return None
        return int(value)

    @staticmethod
    def _parse_bool_field(field: str) -> Optional[bool]:
        value = GeomBridge._parse_float_field(field)
        if value is None:
            return None
        return value != 0

    @staticmethod
    def _format_scalar_field(value: Any) -> str:
        if isinstance(value, bool):
            return '-1' if value else '0'
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float):
            return f"{value:g}"
        return str(value)

    @staticmethod
    def _format_bool_field(value: bool, existing_field: str = '') -> str:
        if value:
            existing = existing_field.strip()
            if existing and existing not in {'0', '0.0'}:
                return existing
            return '-1'
        return '0'

    @staticmethod
    def _set_comma_field(fields: List[str], index: int, value: Any) -> None:
        """Set one comma field, preserving its surrounding whitespace when present."""
        while len(fields) <= index:
            fields.append('')

        old_field = fields[index]
        new_value = GeomBridge._format_scalar_field(value)
        if old_field.strip():
            leading_count = len(old_field) - len(old_field.lstrip())
            trailing_count = len(old_field) - len(old_field.rstrip())
            leading = old_field[:leading_count]
            trailing = old_field[len(old_field) - trailing_count:] if trailing_count else ''
            fields[index] = f"{leading}{new_value}{trailing}"
        else:
            fields[index] = new_value

    @staticmethod
    def _default_br_coef_fields() -> List[str]:
        """Return a conservative default BR Coef field list for structures missing the line."""
        return ['-1 ', ' 0 ', ' 0 ', '', ' 0 ', '', '', '0.8', '0', '', '0', '']

    @staticmethod
    def _format_comma_line(prefix: str, fields: List[str], line_ending: str = '\n') -> str:
        return f"{prefix}{','.join(fields)}{line_ending}"

    @staticmethod
    def _find_bridge_method_lines(
        lines: List[str],
        bridge_idx: int,
        struct_end_idx: int,
        opening_index: int = 0
    ) -> Dict[str, Optional[int]]:
        """Find BR Coef and matching WSPro records for one bridge opening."""
        if opening_index < 0:
            raise ValueError("opening_index must be >= 0")

        br_coef_indices = []
        wspro_indices = []

        for i in range(bridge_idx, struct_end_idx):
            line = lines[i]
            if line.startswith("BR Coef="):
                br_coef_indices.append(i)
            elif line.startswith("WSPro="):
                wspro_indices.append(i)

        br_coef_idx = br_coef_indices[opening_index] if opening_index < len(br_coef_indices) else None
        wspro_idx = None

        if br_coef_idx is not None:
            next_br_coef_idx = (
                br_coef_indices[opening_index + 1]
                if opening_index + 1 < len(br_coef_indices)
                else struct_end_idx
            )
            for idx in wspro_indices:
                if br_coef_idx < idx < next_br_coef_idx:
                    wspro_idx = idx
                    break
        elif opening_index < len(wspro_indices):
            wspro_idx = wspro_indices[opening_index]

        return {
            'br_coef_idx': br_coef_idx,
            'wspro_idx': wspro_idx,
            'br_coef_count': len(br_coef_indices),
            'wspro_count': len(wspro_indices),
        }

    @staticmethod
    def _find_br_coef_insert_idx(lines: List[str], bridge_idx: int, struct_end_idx: int) -> int:
        """Choose a stable insertion point for a missing BR Coef record."""
        for i in range(bridge_idx + 1, struct_end_idx):
            if (lines[i].startswith("WSPro=") or
                    lines[i].startswith("BC Design=") or
                    lines[i].startswith("BC HTab")):
                return i
        return struct_end_idx

    @staticmethod
    def _find_bridge_deck_line(lines: List[str], bridge_idx: int, struct_end_idx: int) -> Optional[int]:
        """Find the data line following the bridge Deck Dist Width WeirC header."""
        for i in range(bridge_idx + 1, struct_end_idx - 1):
            if lines[i].startswith("Deck Dist Width WeirC"):
                return i + 1
        return None

    @staticmethod
    def _parse_wspro_fields(fields: List[str]) -> Dict[str, Any]:
        wspro = {}
        for idx, name in GeomBridge.WSPRO_FIELD_NAMES.items():
            if idx >= len(fields):
                wspro[name] = None
                continue
            if idx in GeomBridge.WSPRO_BOOLEAN_FIELDS:
                wspro[name] = GeomBridge._parse_bool_field(fields[idx])
            else:
                value = GeomBridge._parse_float_field(fields[idx])
                wspro[name] = value if value is not None else None
        return wspro

    @staticmethod
    def _normalize_flag(value: Any, name: str) -> Optional[bool]:
        """Return a method or option flag as bool, or None when not given.

        Accepts ``bool``, ``numpy.bool_`` and the integers 0, 1 and -1 (HEC-RAS
        writes -1 for on). Any other value, including strings such as
        ``"false"``, is rejected rather than read by truthiness.
        """
        if value is None:
            return None
        if isinstance(value, (bool, np.bool_)):
            return bool(value)
        if isinstance(value, (int, np.integer)) and int(value) in (0, 1, -1):
            return int(value) != 0
        raise ValueError(f"{name} must be a boolean, got {value!r}")

    @staticmethod
    def _finite_wspro_number(name: str, value: Any) -> float:
        """Return a WSPRO numeric input as a finite float."""
        if isinstance(value, (bool, np.bool_, str)):
            raise ValueError(f"WSPRO {name} must be a number, got {value!r}")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"WSPRO {name} must be a number, got {value!r}") from None
        if not np.isfinite(number):
            raise ValueError(f"WSPRO {name} must be finite, got {value!r}")
        return number

    @staticmethod
    def _apply_wspro_inputs(fields: List[str], wspro: Dict[str, Any]) -> None:
        """Merge named WSPRO inputs into WSPro= comma fields, preserving spacing."""
        non_string = [key for key in wspro if not isinstance(key, str)]
        if non_string:
            raise ValueError(
                f"WSPRO input names must be strings, got {', '.join(map(repr, non_string))}"
            )
        unknown = sorted(set(wspro) - set(GeomBridge.WSPRO_FIELD_INDEXES))
        if unknown:
            accepted = ', '.join(GeomBridge.WSPRO_FIELD_NAMES.values())
            raise ValueError(
                f"Unknown WSPRO input(s): {', '.join(unknown)}. Accepted keys: {accepted}"
            )
        for name, value in wspro.items():
            idx = GeomBridge.WSPRO_FIELD_INDEXES[name]
            if value is None:
                while len(fields) <= idx:
                    fields.append('')
                fields[idx] = ''
            elif idx in GeomBridge.WSPRO_BOOLEAN_FIELDS:
                existing = fields[idx] if idx < len(fields) else ''
                flag = GeomBridge._normalize_flag(value, f"WSPRO {name}")
                GeomBridge._set_comma_field(
                    fields, idx, GeomBridge._format_bool_field(flag, existing)
                )
            elif name in {'abutment_type', 'wing_wall_type', 'guide_bank_type'}:
                code = GeomBridge._finite_wspro_number(name, value)
                if not code.is_integer():
                    raise ValueError(f"WSPRO {name} must be an integer code, got {value!r}")
                GeomBridge._set_comma_field(fields, idx, int(code))
            else:
                # Write the shortest exact decimal: ``{:g}`` keeps only six
                # significant digits and would move large stationing values.
                number = GeomBridge._finite_wspro_number(name, value)
                GeomBridge._set_comma_field(
                    fields, idx, np.format_float_positional(number, trim='-')
                )

    @staticmethod
    def _missing_wspro_inputs(wspro: Dict[str, Any]) -> List[str]:
        """
        Return the WSPRO inputs HEC-RAS requires but the record does not set.

        Each entry is ``"<key> (<HEC-RAS editor label>)"``. Unsupported type
        codes are reported as invalid entries instead of missing inputs.
        """
        def describe(name: str) -> str:
            return f"{name} ({GeomBridge.WSPRO_FIELD_LABELS[name]})"

        required = list(GeomBridge.WSPRO_REQUIRED_FIELDS)
        problems = []

        # A record value may be NaN (for example a non-finite number read
        # back from an existing record); treat it as not set.
        abutment_type = wspro.get('abutment_type')
        if GeomBridge._is_missing(abutment_type):
            problems.append(describe('abutment_type'))
        elif abutment_type not in GeomBridge.WSPRO_ABUTMENT_TYPES:
            problems.append(
                f"abutment_type must be one of "
                f"{sorted(GeomBridge.WSPRO_ABUTMENT_TYPES)}, got {abutment_type:g}"
            )
        elif abutment_type in GeomBridge.WSPRO_SLOPE_REQUIRED_ABUTMENT_TYPES:
            required.append('abutment_slope')

        for type_name, rules in (
            ('wing_wall_type', GeomBridge.WSPRO_WING_WALL_REQUIRED_FIELDS),
            ('guide_bank_type', GeomBridge.WSPRO_GUIDE_BANK_REQUIRED_FIELDS),
        ):
            code = wspro.get(type_name)
            code = 0 if GeomBridge._is_missing(code) else code
            if code not in rules:
                problems.append(f"{type_name} must be one of {sorted(rules)}, got {code:g}")
            else:
                required.extend(rules[code])

        missing = [
            describe(name) for name in required if GeomBridge._is_missing(wspro.get(name))
        ]
        return missing + problems

    @staticmethod
    def _parse_br_coef_fields(fields: List[str]) -> Dict[str, Any]:
        method_code = GeomBridge._parse_int_field(fields[10]) if len(fields) > 10 else None
        high_standard_step = (
            GeomBridge._parse_bool_field(fields[8]) if len(fields) > 8 else None
        )

        coefficients = {
            'momentum_cd': GeomBridge._parse_float_field(fields[9]) if len(fields) > 9 else None,
            'yarnell_k': GeomBridge._parse_float_field(fields[3]) if len(fields) > 3 else None,
            'submerged_inlet_cd': GeomBridge._parse_float_field(fields[6]) if len(fields) > 6 else None,
            'submerged_inlet_outlet_cd': (
                GeomBridge._parse_float_field(fields[7]) if len(fields) > 7 else None
            ),
            'low_chord_weir_check': GeomBridge._parse_float_field(fields[11]) if len(fields) > 11 else None,
        }

        enabled = {
            'energy': GeomBridge._parse_bool_field(fields[0]) if len(fields) > 0 else None,
            'momentum': GeomBridge._parse_bool_field(fields[1]) if len(fields) > 1 else None,
            'yarnell': GeomBridge._parse_bool_field(fields[2]) if len(fields) > 2 else None,
            'wspro': GeomBridge._parse_bool_field(fields[4]) if len(fields) > 4 else None,
        }

        return {
            'low_flow_method_code': method_code,
            'low_flow_method': GeomBridge.LOW_FLOW_METHOD_NAMES.get(method_code),
            'high_flow_method': (
                'energy' if high_standard_step else 'pressure_weir'
                if high_standard_step is not None else None
            ),
            'use_high_standard_step': high_standard_step,
            'enabled_low_flow_methods': enabled,
            'coefficients': coefficients,
        }

    @staticmethod
    def _parse_bridge_deck_fields(fields: List[str]) -> Dict[str, Any]:
        """Parse common bridge deck fields from the Deck Dist Width WeirC record."""
        return {
            'deck_distance': GeomBridge._parse_float_field(fields[0]) if len(fields) > 0 else None,
            'deck_width': GeomBridge._parse_float_field(fields[1]) if len(fields) > 1 else None,
            'weir_coefficient': GeomBridge._parse_float_field(fields[2]) if len(fields) > 2 else None,
            'skew': GeomBridge._parse_float_field(fields[3]) if len(fields) > 3 else None,
            'max_submergence': GeomBridge._parse_float_field(fields[8]) if len(fields) > 8 else None,
            'is_ogee': GeomBridge._parse_bool_field(fields[9]) if len(fields) > 9 else None,
        }

    @staticmethod
    def _normalize_hydraulic_method(method: Optional[str], accepted: set, field_name: str) -> Optional[str]:
        if method is None:
            return None
        normalized = method.strip().lower().replace('-', '_').replace(' ', '_')
        if normalized not in accepted:
            accepted_values = ', '.join(sorted(accepted))
            raise ValueError(f"{field_name} must be one of: {accepted_values}")
        return normalized

    @staticmethod
    def _validate_hydraulic_method_selection(
        low_flow_method: Optional[str],
        high_flow_method: Optional[str],
        enabled: Dict[str, Optional[bool]],
        wspro_idx: Optional[int],
        require_selected_enabled: bool = True,
    ) -> None:
        if (require_selected_enabled and
                low_flow_method is not None and
                enabled.get(low_flow_method) is False):
            raise ValueError(
                f"selected low_flow_method '{low_flow_method}' cannot be disabled"
            )
        if (require_selected_enabled and
                low_flow_method == 'highest_energy' and
                not any(enabled.values())):
            raise ValueError(
                "low_flow_method 'highest_energy' requires at least one enabled method"
            )
        if low_flow_method == 'wspro' and wspro_idx is None:
            raise ValueError("low_flow_method 'wspro' requires an existing WSPro= record")
        if high_flow_method is not None and high_flow_method not in GeomBridge.HIGH_FLOW_METHODS:
            accepted_values = ', '.join(sorted(GeomBridge.HIGH_FLOW_METHODS))
            raise ValueError(f"high_flow_method must be one of: {accepted_values}")

    @staticmethod
    def _parse_optional_int(value: Any) -> Optional[int]:
        """Parse optional integer values from geometry CSV fields."""
        parsed = GeomBridge._parse_optional_float(value)
        if parsed is None:
            return None
        return int(parsed)

    @staticmethod
    def _listify(value: Any) -> List[Any]:
        """Return a plain list from list-like DataFrame cells or scalar values."""
        if GeomBridge._is_missing(value):
            return []
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, (list, tuple, pd.Series)):
            return list(value)
        return [value]

    @staticmethod
    def _read_fixed_width_values(lines: List[str], start_idx: int, count: int) -> tuple:
        """
        Read a fixed-width numeric vector and return (values, next_line_idx).

        Bridge deck, pier, and abutment sub-blocks store each station/elevation
        vector independently. Counts therefore describe one vector, not paired
        station/elevation rows.

        Values are read field by field. A blank field is a value HEC-RAS left
        empty (for example the low chord of a culvert-only deck, written as a
        line of spaces) and is returned as NaN rather than skipped, so the
        vector keeps its length and the following vectors stay aligned.
        """
        values = []
        idx = start_idx
        width = GeomBridge.FIXED_WIDTH_COLUMN

        while len(values) < count and idx < len(lines):
            line = lines[idx]
            if '=' in line:
                break
            raw = line.rstrip('\r\n')
            fields = [raw[i:i + width] for i in range(0, len(raw), width)]
            expected = min(count - len(values), GeomBridge.VALUES_PER_LINE)
            # HEC-RAS pads with spaces; a short or empty line has blank fields.
            fields.extend([''] * max(0, expected - len(fields)))
            for field in fields:
                text = field.strip()
                values.append(float(text) if text else float('nan'))
            idx += 1

        if len(values) < count:
            raise ValueError(f"Expected {count} fixed-width values, found {len(values)}")

        return values[:count], idx

    @staticmethod
    def _format_fixed_width_values(values: List[Any], precision: int = 2) -> List[str]:
        """Format a single numeric vector as HEC-RAS fixed-width data lines.

        Missing values (None or NaN) are written as blank fields, as HEC-RAS
        writes an unset low chord.
        """
        if any(GeomBridge._is_missing(value) for value in values):
            width = GeomBridge.FIXED_WIDTH_COLUMN
            per_line = GeomBridge.VALUES_PER_LINE
            output = []
            for start in range(0, len(values), per_line):
                fields = []
                for value in values[start:start + per_line]:
                    if GeomBridge._is_missing(value):
                        fields.append(' ' * width)
                    else:
                        fields.append(GeomParser.format_fixed_width(
                            [float(value)], column_width=width,
                            values_per_line=1, precision=precision,
                        )[0].rstrip('\n'))
                output.append(''.join(fields) + '\n')
            return output
        numeric_values = [float(value) for value in values]
        return GeomParser.format_fixed_width(
            numeric_values,
            column_width=GeomBridge.FIXED_WIDTH_COLUMN,
            values_per_line=GeomBridge.VALUES_PER_LINE,
            precision=precision
        )

    @staticmethod
    def _find_section_end(lines: List[str], section_start_idx: int) -> int:
        """Find the first line after a Type RM geometry section."""
        for i in range(section_start_idx + 1, len(lines)):
            line = lines[i]
            if (line.startswith("Type RM Length L Ch R =") or
                    line.startswith("River Reach=") or
                    line.startswith("Reach XS=")):
                return i
        return len(lines)

    @staticmethod
    def _find_station_section(lines: List[str], river: str, reach: str, rs: str) -> Optional[Dict[str, Any]]:
        """Find an existing geometry station section by river/reach/RS."""
        current_river = None
        current_reach = None
        rs = str(rs)

        for i, line in enumerate(lines):
            if line.startswith("River Reach="):
                values = GeomParser.extract_comma_list(line, "River Reach")
                if len(values) >= 2:
                    current_river = values[0]
                    current_reach = values[1]

            elif line.startswith("Type RM Length L Ch R ="):
                value_str = GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
                values = [v.strip() for v in value_str.split(',')]
                if len(values) > 1 and current_river == river and current_reach == reach and values[1] == rs:
                    return {
                        'river': current_river,
                        'reach': current_reach,
                        'rs': values[1],
                        'type_idx': i,
                        'end_idx': GeomBridge._find_section_end(lines, i),
                        'type_code': GeomBridge._parse_optional_int(values[0])
                    }

        return None

    @staticmethod
    def _format_bridge_header(bridge_flags: Optional[List[Any]] = None) -> str:
        """Format the Bridge Culvert marker line."""
        flags = bridge_flags if bridge_flags is not None else [-1, 0, -1, -1, 0]
        return f"Bridge Culvert-{','.join(GeomBridge._format_csv_value(flag) for flag in flags)} \n"

    @staticmethod
    def _set_station_type(lines: List[str], type_idx: int, type_code: int = 3) -> None:
        """Update the section type code on a Type RM Length line in-place."""
        line = lines[type_idx]
        if '=' not in line:
            return

        ending = '\n' if line.endswith('\n') else ''
        body = line.rstrip('\n\r')
        prefix, value = body.split('=', 1)
        parts = value.split(',')
        if not parts:
            return
        parts[0] = f" {type_code} "
        lines[type_idx] = f"{prefix}={','.join(parts)}{ending}"

    @staticmethod
    def _bridge_insert_index_for_station(lines: List[str], station: Dict[str, Any]) -> int:
        """Choose where to insert a missing Bridge Culvert block in a station section."""
        insert_idx = station['type_idx'] + 1
        in_description = False

        for idx in range(station['type_idx'] + 1, station['end_idx']):
            line = lines[idx]
            stripped = line.strip()

            if line.startswith("BEGIN DESCRIPTION:"):
                in_description = True
                insert_idx = idx + 1
                continue

            if in_description:
                insert_idx = idx + 1
                if line.startswith("END DESCRIPTION:"):
                    in_description = False
                continue

            if (line.startswith("Node Name=") or
                    line.startswith("Node Photo=") or
                    line.startswith("Node Last Edited Time=") or
                    stripped == ""):
                insert_idx = idx + 1
                continue

            break

        return insert_idx

    @staticmethod
    def _ensure_bridge_block(lines: List[str],
                             river: str,
                             reach: str,
                             rs: str,
                             bridge_flags: Optional[List[Any]] = None) -> tuple:
        """
        Ensure a Bridge Culvert marker exists and return (lines, marker_idx, created).

        If the bridge marker is missing but the river/reach/station exists, the
        station is converted to type 3 and a bridge marker is inserted after the
        station metadata.
        """
        bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)
        if bridge_idx is not None:
            return lines, bridge_idx, False

        station = GeomBridge._find_station_section(lines, river, reach, rs)
        if station is None:
            raise ValueError(f"Station not found: {river}/{reach}/RS {rs}")

        modified_lines = lines.copy()
        GeomBridge._set_station_type(modified_lines, station['type_idx'], type_code=3)
        insert_idx = GeomBridge._bridge_insert_index_for_station(station=station, lines=modified_lines)
        modified_lines[insert_idx:insert_idx] = [GeomBridge._format_bridge_header(bridge_flags)]

        return modified_lines, insert_idx, True

    @staticmethod
    def _get_bridge_range(lines: List[str], river: str, reach: str, rs: str) -> tuple:
        """Return (marker_idx, end_idx) for an existing bridge block."""
        bridge_idx = GeomBridge._find_bridge(lines, river, reach, str(rs))
        if bridge_idx is None:
            raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")
        return bridge_idx, GeomBridge._find_structure_end(lines, bridge_idx)

    @staticmethod
    def _find_deck_block_range(lines: List[str], bridge_idx: int, bridge_end_idx: int) -> tuple:
        """Return (start, end) for the deck block or (None, None)."""
        for idx in range(bridge_idx, bridge_end_idx):
            if lines[idx].startswith("Deck Dist Width WeirC"):
                if idx + 1 >= bridge_end_idx:
                    return idx, idx + 1

                parts = GeomBridge._parse_csv_values(lines[idx + 1])
                num_up = GeomBridge._parse_optional_int(parts[4]) if len(parts) > 4 else 0
                num_dn = GeomBridge._parse_optional_int(parts[5]) if len(parts) > 5 else 0
                num_up = num_up or 0
                num_dn = num_dn or 0

                end_idx = idx + 2
                try:
                    for count in (num_up, num_up, num_up, num_dn, num_dn, num_dn):
                        if count > 0:
                            _, end_idx = GeomBridge._read_fixed_width_values(lines, end_idx, count)
                except ValueError:
                    end_idx = idx + 2
                    while end_idx < bridge_end_idx and '=' not in lines[end_idx]:
                        end_idx += 1

                return idx, end_idx

        return None, None

    @staticmethod
    def _find_pier_block_ranges(lines: List[str], bridge_idx: int, bridge_end_idx: int) -> List[tuple]:
        """Return ranges for all pier blocks in a bridge."""
        ranges = []
        idx = bridge_idx

        while idx < bridge_end_idx:
            if not lines[idx].startswith("Pier Skew, UpSta & Num, DnSta & Num="):
                idx += 1
                continue

            parts = GeomBridge._parse_csv_values(lines[idx])
            num_up = GeomBridge._parse_optional_int(parts[2]) if len(parts) > 2 else 0
            num_dn = GeomBridge._parse_optional_int(parts[4]) if len(parts) > 4 else 0
            num_up = num_up or 0
            num_dn = num_dn or 0

            end_idx = idx + 1
            try:
                for count in (num_up, num_up, num_dn, num_dn):
                    if count > 0:
                        _, end_idx = GeomBridge._read_fixed_width_values(lines, end_idx, count)
            except ValueError:
                end_idx = idx + 1
                while end_idx < bridge_end_idx and '=' not in lines[end_idx]:
                    end_idx += 1

            ranges.append((idx, end_idx))
            idx = end_idx

        return ranges

    @staticmethod
    def _find_abutment_block_ranges(lines: List[str], bridge_idx: int, bridge_end_idx: int) -> List[tuple]:
        """Return ranges for all abutment blocks in a bridge."""
        ranges = []
        idx = bridge_idx

        while idx < bridge_end_idx:
            if not lines[idx].startswith("Abutment Skew #Up #Dn="):
                idx += 1
                continue

            parts = GeomBridge._parse_csv_values(lines[idx])
            num_up = GeomBridge._parse_optional_int(parts[1]) if len(parts) > 1 else 0
            num_dn = GeomBridge._parse_optional_int(parts[2]) if len(parts) > 2 else 0
            num_up = num_up or 0
            num_dn = num_dn or 0

            end_idx = idx + 1
            try:
                for count in (num_up, num_up, num_dn, num_dn):
                    if count > 0:
                        _, end_idx = GeomBridge._read_fixed_width_values(lines, end_idx, count)
            except ValueError:
                end_idx = idx + 1
                while end_idx < bridge_end_idx and '=' not in lines[end_idx]:
                    end_idx += 1

            ranges.append((idx, end_idx))
            idx = end_idx

        return ranges

    @staticmethod
    def _find_approach_block_ranges(lines: List[str], bridge_idx: int, bridge_end_idx: int) -> List[tuple]:
        """Return ranges for embedded BR U/BR D approach section blocks."""
        ranges = []
        idx = bridge_idx

        while idx < bridge_end_idx:
            if not (lines[idx].startswith("BR U ") or lines[idx].startswith("BR D ")):
                idx += 1
                continue

            end_idx = idx + 1
            if "#Sta/Elev=" in lines[idx]:
                count = GeomBridge._parse_optional_int(lines[idx].split('=', 1)[1])
                if count:
                    try:
                        _, end_idx = GeomBridge._read_fixed_width_values(lines, idx + 1, count * 2)
                    except ValueError:
                        end_idx = idx + 1
            elif "#Mann=" in lines[idx] or "#XS Ineff=" in lines[idx]:
                # Manning's n rows hold (station, n) pairs, or triplets in files
                # from older versions, so read up to the next keyword.
                end_idx = idx + 1
                while end_idx < bridge_end_idx and '=' not in lines[end_idx]:
                    end_idx += 1

            ranges.append((idx, end_idx))
            idx = end_idx

        return ranges

    @staticmethod
    def _remove_ranges(lines: List[str], ranges: List[tuple]) -> List[str]:
        """Remove ranges from a line list, processing from bottom to top."""
        modified = lines.copy()
        for start_idx, end_idx in sorted(ranges, reverse=True):
            del modified[start_idx:end_idx]
        return modified

    @staticmethod
    def _insert_index_for_bridge_section(lines: List[str],
                                         bridge_idx: int,
                                         bridge_end_idx: int,
                                         section: str) -> int:
        """Find the insertion index for a bridge sub-section using canonical order."""
        section_order = {
            'deck': 0,
            'piers': 1,
            'abutments': 2,
            'approach': 3,
            'coefficients': 4,
            'htab': 5,
        }
        prefixes = [
            ('deck', ("Deck Dist Width WeirC",)),
            ('piers', ("Pier Skew, UpSta & Num, DnSta & Num=",)),
            ('abutments', ("Abutment Skew #Up #Dn=",)),
            ('approach', ("BR U ", "BR D ")),
            ('coefficients', ("BR Coef=", "WSPro=", "BC Design=")),
            ('htab', ("BC HTab ", "BC Use User HTab Curves=", "BC User HTab ")),
        ]
        target_order = section_order[section]

        for idx in range(bridge_idx + 1, bridge_end_idx):
            for name, section_prefixes in prefixes:
                if section_order[name] > target_order and lines[idx].startswith(section_prefixes):
                    return idx

        return bridge_end_idx

    # Keyed records and table headers that belong to a Type 3 bridge/culvert node.
    BRIDGE_RECORD_PREFIXES = (
        "Node ", "Bridge Culvert-", "Deck Dist Width WeirC", "Pier ", "Abutment ",
        "BR ", "BC ", "WSPro=", "Culvert=", "Culvert Bottom ", "Multiple Barrel Culv=",
    )

    @staticmethod
    @log_call
    def delete_bridges(
        geom_file: Union[str, Path],
        river: str,
        reach: str,
        stations: List[str],
    ) -> Path:
        """Remove Type 3 bridge/culvert node blocks from one river reach.

        A Type 3 node holds the bridge deck, piers, abutments, internal
        sections, coefficients, HTab records and any culverts at that station;
        the whole node is removed. The bounding cross sections stay.

        Every line between a removed node header and the next node, reach, or
        top-level geometry record must be bridge/culvert grammar. Otherwise the
        method raises without writing.

        The method reads the plan files beside the geometry that share its
        project name and use this geometry, and the unsteady flow files those
        plans reference. It refuses the deletion when any of their records
        names a removed station in this reach (for example a boundary
        condition); remove that record first. Plan and unsteady files are never
        edited.

        ``BEGIN DESCRIPTION`` ... ``END DESCRIPTION`` text is never read as
        records; an unterminated description raises before writing. The
        geometry is rewritten with CRLF line endings, so an LF or mixed-ending
        file comes back as CRLF; every other line keeps its text. The written
        file must equal the expected lines exactly, or it is restored from
        the backup and ``IOError`` is raised.

        Reinitialize any loaded project to refresh its geometry metadata, and
        preprocess the geometry again before computing: the geometry HDF still
        holds the removed bridges' property tables.

        Args:
            geom_file: Plain-text geometry file to update in place.
            river: Exact river name.
            reach: Exact reach name.
            stations: Unique river station identifiers as strings.

        Returns:
            Path to the backup of the geometry before this edit.

        Raises:
            ValueError: A station is missing, is not a single Type 3 node,
                lacks a ``Bridge Culvert-`` record, contains an unrecognized
                record, is named by a plan or unsteady flow record, or a
                description is unterminated.
            IOError: The written geometry differs from the expected lines (it
                is restored from the backup).

        Example:
            >>> GeomBridge.delete_bridges(
            ...     "BaldEagleDamBrk.g10", "Bald Eagle Cr.", "Lock Haven",
            ...     ["36737", "23906"],
            ... )
        """
        from ._node_delete import delete_reach_nodes

        return delete_reach_nodes(
            geom_file, river, reach, stations,
            type_code="3", label="Bridge", required_prefix="Bridge Culvert-",
            record_prefixes=GeomBridge.BRIDGE_RECORD_PREFIXES,
        )

    @staticmethod
    @log_call
    def get_bridges(geom_file: Union[str, Path],
                   river: Optional[str] = None,
                   reach: Optional[str] = None) -> pd.DataFrame:
        """
        List all bridges/culverts in geometry file with metadata.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: Optional filter by river name (case-sensitive)
            reach: Optional filter by reach name (case-sensitive)

        Returns:
            pd.DataFrame with columns:
            - River, Reach, RS: Location identifiers
            - NodeName: Bridge name/description
            - NumDecks: Number of deck spans
            - DeckWidth: Bridge deck width
            - WeirCoefficient: Weir flow coefficient
            - Skew: Bridge skew angle
            - NumPiers: Count of pier definitions
            - HasAbutment: Boolean indicating abutment presence
            - HTabHWMax: Maximum headwater elevation

        Raises:
            FileNotFoundError: If geometry file doesn't exist

        Example:
            >>> bridges = GeomBridge.get_bridges("model.g08")
            >>> print(f"Found {len(bridges)} bridges")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridges = []
            current_river = None
            current_reach = None
            last_rs = None
            last_node_name = None
            last_edited = None

            i = 0
            while i < len(lines):
                line = lines[i]

                if line.startswith("River Reach="):
                    values = GeomParser.extract_comma_list(line, "River Reach")
                    if len(values) >= 2:
                        current_river = values[0]
                        current_reach = values[1]

                elif line.startswith("Type RM Length L Ch R ="):
                    value_str = GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
                    values = [v.strip() for v in value_str.split(',')]
                    if len(values) > 1:
                        last_rs = values[1]

                elif line.startswith("Node Name="):
                    last_node_name = GeomParser.extract_keyword_value(line, "Node Name")

                elif line.startswith("Node Last Edited Time="):
                    last_edited = GeomParser.extract_keyword_value(line, "Node Last Edited Time")

                elif line.startswith("Bridge Culvert-"):
                    if river is not None and current_river != river:
                        i += 1
                        continue
                    if reach is not None and current_reach != reach:
                        i += 1
                        continue

                    bridge_flags = GeomBridge._parse_bridge_header(line)

                    bridge_data = {
                        'River': current_river,
                        'Reach': current_reach,
                        'RS': last_rs,
                        'NodeName': last_node_name,
                        'NumDecks': None,
                        'NumUpstreamDeckPoints': None,
                        'NumDownstreamDeckPoints': None,
                        'DeckDistance': None,
                        'DeckWidth': None,
                        'WeirCoefficient': None,
                        'Skew': None,
                        'MaxSubmergence': None,
                        'NumPiers': 0,
                        'HasAbutment': False,
                        'HTabHWMax': None,
                        'NodeLastEdited': last_edited
                    }

                    bridge_end_idx = GeomBridge._find_structure_end(lines, i)
                    deck_start, _ = GeomBridge._find_deck_block_range(lines, i, bridge_end_idx)
                    if deck_start is not None and deck_start + 1 < bridge_end_idx:
                        parts = GeomBridge._parse_csv_values(lines[deck_start + 1])

                        if len(parts) > 0:
                            bridge_data['DeckDistance'] = GeomBridge._parse_optional_float(parts[0])
                        if len(parts) > 1:
                            bridge_data['DeckWidth'] = GeomBridge._parse_optional_float(parts[1])
                        if len(parts) > 2:
                            bridge_data['WeirCoefficient'] = GeomBridge._parse_optional_float(parts[2])
                        if len(parts) > 3:
                            bridge_data['Skew'] = GeomBridge._parse_optional_float(parts[3])
                        if len(parts) > 4:
                            bridge_data['NumUpstreamDeckPoints'] = GeomBridge._parse_optional_int(parts[4])
                        if len(parts) > 5:
                            bridge_data['NumDownstreamDeckPoints'] = GeomBridge._parse_optional_int(parts[5])
                        if len(parts) > 8:
                            bridge_data['MaxSubmergence'] = GeomBridge._parse_optional_float(parts[8])

                        bridge_data['NumDecks'] = (
                            bridge_data['NumUpstreamDeckPoints'] or
                            bridge_data['NumDownstreamDeckPoints']
                        )

                    bridge_data['NumPiers'] = len(GeomBridge._find_pier_block_ranges(lines, i, bridge_end_idx))
                    bridge_data['HasAbutment'] = bool(GeomBridge._find_abutment_block_ranges(lines, i, bridge_end_idx))

                    for j in range(i + 1, bridge_end_idx):
                        search_line = lines[j]

                        if search_line.startswith("BC HTab HWMax="):
                            val = GeomParser.extract_keyword_value(search_line, "BC HTab HWMax")
                            if val:
                                try: bridge_data['HTabHWMax'] = float(val)
                                except: pass

                    bridges.append(bridge_data)
                    last_node_name = None
                    last_edited = None

                i += 1

            df = pd.DataFrame(bridges)
            logger.debug(f"Found {len(df)} bridges in {geom_file.name}")
            return df

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridges: {str(e)}")
            raise IOError(f"Failed to read bridges: {str(e)}")

    @staticmethod
    @log_call
    def get_deck(geom_file: Union[str, Path],
                river: str,
                reach: str,
                rs: str) -> pd.DataFrame:
        """
        Extract complete deck geometry for a bridge.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)

        Returns:
            pd.DataFrame with columns:
            - Location: 'upstream' or 'downstream'
            - Station: Station values
            - Elevation: Deck elevation values
            - LowChord: Low chord elevation values

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge not found

        Example:
            >>> deck = GeomBridge.get_deck("model.g08", "River", "Reach", "25548")
            >>> upstream = deck[deck['Location'] == 'upstream']
            >>> print(f"Upstream deck has {len(upstream)} points")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)

            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            deck_data = []
            bridge_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            deck_start, _ = GeomBridge._find_deck_block_range(lines, bridge_idx, bridge_end_idx)

            if deck_start is None or deck_start + 1 >= bridge_end_idx:
                df = pd.DataFrame(deck_data)
                logger.debug(f"No deck geometry found for {river}/{reach}/RS {rs}")
                return df

            parts = GeomBridge._parse_csv_values(lines[deck_start + 1])
            num_up = GeomBridge._parse_optional_int(parts[4]) if len(parts) > 4 else 0
            num_dn = GeomBridge._parse_optional_int(parts[5]) if len(parts) > 5 else 0
            num_up = num_up or 0
            num_dn = num_dn or 0

            data_idx = deck_start + 2

            if num_up > 0:
                stations, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)
                elevations, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)
                lowchords, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)

                for idx in range(min(len(stations), len(elevations), len(lowchords))):
                    deck_data.append({
                        'Location': 'upstream',
                        'Station': stations[idx],
                        'Elevation': elevations[idx],
                        'LowChord': lowchords[idx]
                    })

            if num_dn > 0:
                stations, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)
                elevations, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)
                lowchords, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)

                for idx in range(min(len(stations), len(elevations), len(lowchords))):
                    deck_data.append({
                        'Location': 'downstream',
                        'Station': stations[idx],
                        'Elevation': elevations[idx],
                        'LowChord': lowchords[idx]
                    })

            df = pd.DataFrame(deck_data)
            logger.debug(f"Extracted deck geometry for {river}/{reach}/RS {rs}: {len(df)} points")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge deck: {str(e)}")
            raise IOError(f"Failed to read bridge deck: {str(e)}")

    @staticmethod
    @log_call
    def get_piers(geom_file: Union[str, Path],
                 river: str,
                 reach: str,
                 rs: str) -> pd.DataFrame:
        """
        Extract all pier definitions for a bridge.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)

        Returns:
            pd.DataFrame with columns:
            - PierIndex: Pier number (1, 2, 3...)
            - UpstreamStation, DownstreamStation: Pier locations
            - NumUpstreamPoints, NumDownstreamPoints: Point counts
            - UpstreamWidths, UpstreamElevations: Lists
            - DownstreamWidths, DownstreamElevations: Lists

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge not found or has no piers

        Example:
            >>> piers = GeomBridge.get_piers("model.g08", "River", "Reach", "25548")
            >>> print(f"Found {len(piers)} piers")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)

            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            piers = []
            pier_index = 0
            bridge_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            pier_ranges = GeomBridge._find_pier_block_ranges(lines, bridge_idx, bridge_end_idx)

            for pier_start, _ in pier_ranges:
                pier_index += 1
                line = lines[pier_start]
                parts = GeomBridge._parse_csv_values(line)

                pier_data = {
                    'PierIndex': pier_index,
                    'Skew': GeomBridge._parse_optional_float(parts[0]) if len(parts) > 0 else None,
                    'UpstreamStation': GeomBridge._parse_optional_float(parts[1]) if len(parts) > 1 else None,
                    'NumUpstreamPoints': GeomBridge._parse_optional_int(parts[2]) if len(parts) > 2 else 0,
                    'DownstreamStation': GeomBridge._parse_optional_float(parts[3]) if len(parts) > 3 else None,
                    'NumDownstreamPoints': GeomBridge._parse_optional_int(parts[4]) if len(parts) > 4 else 0,
                    'UpstreamWidths': [],
                    'UpstreamElevations': [],
                    'DownstreamWidths': [],
                    'DownstreamElevations': []
                }

                num_up = pier_data['NumUpstreamPoints'] or 0
                num_dn = pier_data['NumDownstreamPoints'] or 0
                data_idx = pier_start + 1

                if num_up > 0:
                    pier_data['UpstreamWidths'], data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)
                    pier_data['UpstreamElevations'], data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)

                if num_dn > 0:
                    pier_data['DownstreamWidths'], data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)
                    pier_data['DownstreamElevations'], data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)

                piers.append(pier_data)

            if not piers:
                raise ValueError(f"No piers found for bridge: {river}/{reach}/RS {rs}")

            df = pd.DataFrame(piers)
            logger.debug(f"Extracted {len(df)} piers for {river}/{reach}/RS {rs}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge piers: {str(e)}")
            raise IOError(f"Failed to read bridge piers: {str(e)}")

    @staticmethod
    @log_call
    def get_abutment(geom_file: Union[str, Path],
                    river: str,
                    reach: str,
                    rs: str) -> pd.DataFrame:
        """
        Extract abutment geometry for a bridge (if present).

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)

        Returns:
            pd.DataFrame with columns:
            - Location: 'upstream' or 'downstream'
            - Station: Abutment station values
            - Parameter: Abutment parameter values

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge not found or has no abutment

        Example:
            >>> abutment = GeomBridge.get_abutment("model.g08", "River", "Reach", "25548")
            >>> print(f"Abutment has {len(abutment)} points")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)

            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            abutment_data = []
            bridge_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            abutment_ranges = GeomBridge._find_abutment_block_ranges(lines, bridge_idx, bridge_end_idx)

            for abutment_index, (abutment_start, _) in enumerate(abutment_ranges, start=1):
                line = lines[abutment_start]
                parts = GeomBridge._parse_csv_values(line)

                skew = GeomBridge._parse_optional_float(parts[0]) if len(parts) > 0 else None
                num_up = GeomBridge._parse_optional_int(parts[1]) if len(parts) > 1 else 0
                num_dn = GeomBridge._parse_optional_int(parts[2]) if len(parts) > 2 else 0
                num_up = num_up or 0
                num_dn = num_dn or 0
                data_idx = abutment_start + 1

                if num_up > 0:
                    stations, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)
                    params, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_up)

                    for idx in range(min(len(stations), len(params))):
                        abutment_data.append({
                            'AbutmentIndex': abutment_index,
                            'Skew': skew,
                            'Location': 'upstream',
                            'Station': stations[idx],
                            'Parameter': params[idx]
                        })

                if num_dn > 0:
                    stations, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)
                    params, data_idx = GeomBridge._read_fixed_width_values(lines, data_idx, num_dn)

                    for idx in range(min(len(stations), len(params))):
                        abutment_data.append({
                            'AbutmentIndex': abutment_index,
                            'Skew': skew,
                            'Location': 'downstream',
                            'Station': stations[idx],
                            'Parameter': params[idx]
                        })

            if not abutment_data:
                raise ValueError(f"No abutment found for bridge: {river}/{reach}/RS {rs}")

            df = pd.DataFrame(abutment_data)
            logger.debug(f"Extracted abutment for {river}/{reach}/RS {rs}: {len(df)} points")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge abutment: {str(e)}")
            raise IOError(f"Failed to read bridge abutment: {str(e)}")

    @staticmethod
    def _read_approach_mannings(lines: List[str], header_idx: int) -> List[Tuple[float, float]]:
        """Read the (station, n) pairs below a ``BR U/D #Mann=`` line.

        Versions before this fix wrote (station, n, 0) triplets, which HEC-RAS
        misreads. Those files are still read correctly here, with a warning.
        """
        header = lines[header_idx].split('=', 1)[1].split(',')
        count = int(header[0]) if header[0].strip() else 0
        if count <= 0:
            return []
        values = []
        for line in lines[header_idx + 1:]:
            if '=' in line or len(values) >= count * 3:
                break
            values.extend(GeomParser.parse_fixed_width(line, GeomBridge.FIXED_WIDTH_COLUMN))
        if len(values) < count * 2:
            raise ValueError(f"Expected {count * 2} Manning's n values, found {len(values)}")
        if len(values) == count * 3 and all(value == 0 for value in values[2::3]):
            logger.warning(
                "Bridge section Manning's n values are stored as (station, n, 0) "
                "triplets, which HEC-RAS misreads. Write them again with "
                "set_approach_sections() to repair the file."
            )
            return list(zip(values[0::3], values[1::3]))
        values = values[:count * 2]
        return list(zip(values[0::2], values[1::2]))

    @staticmethod
    @log_call
    def get_approach_sections(geom_file: Union[str, Path],
                             river: str,
                             reach: str,
                             rs: str) -> pd.DataFrame:
        """
        Extract BR U (upstream) and BR D (downstream) approach section geometry.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)

        Returns:
            pd.DataFrame with columns:
            - Location: 'upstream' or 'downstream'
            - DataType: 'station_elevation', 'mannings_n', or 'banks'
            - Station, Elevation, N_Value, LeftBank, RightBank: Data values

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge not found

        Example:
            >>> approach = GeomBridge.get_approach_sections("model.g08", "River", "Reach", "25548")
            >>> upstream_xs = approach[(approach['Location'] == 'upstream') & (approach['DataType'] == 'station_elevation')]
            >>> print(f"Upstream XS has {len(upstream_xs)} points")
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)

            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            approach_data = []
            bridge_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)

            for j in range(bridge_idx, bridge_end_idx):
                line = lines[j]

                # Upstream station/elevation
                if line.startswith("BR U #Sta/Elev="):
                    count_str = GeomParser.extract_keyword_value(line, "BR U #Sta/Elev")
                    count = int(count_str.strip())

                    values, _ = GeomBridge._read_fixed_width_values(lines, j + 1, count * 2)

                    stations = values[0::2]
                    elevations = values[1::2]

                    for idx in range(min(len(stations), len(elevations))):
                        approach_data.append({
                            'Location': 'upstream',
                            'DataType': 'station_elevation',
                            'Station': stations[idx],
                            'Elevation': elevations[idx],
                            'N_Value': None,
                            'LeftBank': None,
                            'RightBank': None
                        })

                # Downstream station/elevation
                elif line.startswith("BR D #Sta/Elev="):
                    count_str = GeomParser.extract_keyword_value(line, "BR D #Sta/Elev")
                    count = int(count_str.strip())

                    values, _ = GeomBridge._read_fixed_width_values(lines, j + 1, count * 2)

                    stations = values[0::2]
                    elevations = values[1::2]

                    for idx in range(min(len(stations), len(elevations))):
                        approach_data.append({
                            'Location': 'downstream',
                            'DataType': 'station_elevation',
                            'Station': stations[idx],
                            'Elevation': elevations[idx],
                            'N_Value': None,
                            'LeftBank': None,
                            'RightBank': None
                        })

                # Upstream Manning's n
                elif line.startswith("BR U #Mann="):
                    for station, n_value in GeomBridge._read_approach_mannings(lines, j):
                        approach_data.append({
                            'Location': 'upstream',
                            'DataType': 'mannings_n',
                            'Station': station,
                            'Elevation': None,
                            'N_Value': n_value,
                            'LeftBank': None,
                            'RightBank': None
                        })

                # Downstream Manning's n
                elif line.startswith("BR D #Mann="):
                    for station, n_value in GeomBridge._read_approach_mannings(lines, j):
                        approach_data.append({
                            'Location': 'downstream',
                            'DataType': 'mannings_n',
                            'Station': station,
                            'Elevation': None,
                            'N_Value': n_value,
                            'LeftBank': None,
                            'RightBank': None
                        })

                # Upstream banks
                elif line.startswith("BR U Banks="):
                    val = GeomParser.extract_keyword_value(line, "BR U Banks")
                    parts = [p.strip() for p in val.split(',')]
                    left = float(parts[0]) if len(parts) > 0 and parts[0] else None
                    right = float(parts[1]) if len(parts) > 1 and parts[1] else None
                    approach_data.append({
                        'Location': 'upstream',
                        'DataType': 'banks',
                        'Station': None,
                        'Elevation': None,
                        'N_Value': None,
                        'LeftBank': left,
                        'RightBank': right
                    })

                # Downstream banks
                elif line.startswith("BR D Banks="):
                    val = GeomParser.extract_keyword_value(line, "BR D Banks")
                    parts = [p.strip() for p in val.split(',')]
                    left = float(parts[0]) if len(parts) > 0 and parts[0] else None
                    right = float(parts[1]) if len(parts) > 1 and parts[1] else None
                    approach_data.append({
                        'Location': 'downstream',
                        'DataType': 'banks',
                        'Station': None,
                        'Elevation': None,
                        'N_Value': None,
                        'LeftBank': left,
                        'RightBank': right
                    })

            df = pd.DataFrame(approach_data)
            logger.debug(f"Extracted approach sections for {river}/{reach}/RS {rs}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading approach sections: {str(e)}")
            raise IOError(f"Failed to read approach sections: {str(e)}")

    @staticmethod
    @log_call
    def get_bridge_opening_xs(geom_file: Union[str, Path],
                              river: str,
                              reach: str,
                              rs: str,
                              section: str = 'upstream') -> pd.DataFrame:
        """
        Extract the ground profile inside the bridge opening for a 1D bridge.

        In HEC-RAS 1D bridge modeling, sections 2 and 3 represent the ground
        profile at the downstream and upstream faces of the bridge opening.
        These are stored as BR D / BR U #Sta/Elev records in the bridge block.
        When no explicit inside-bridge XS data exists, the method falls back to
        the nearest regular cross-section in the appropriate direction.

        Inside-bridge sections are typically initialized as copies of the
        approach cross-sections when a bridge is first created in HEC-RAS, but
        users may edit them independently.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)
            section: 'upstream' for section 3 (upstream face) or
                     'downstream' for section 2 (downstream face)

        Returns:
            pd.DataFrame with columns:
            - Station: Cross-section station (float)
            - Elevation: Ground elevation (float)
            - Source: 'bridge_block' if from BR U/BR D data,
                      'approach_xs' if from adjacent regular cross-section

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge not found, invalid section, or no XS data available

        Example:
            >>> xs = GeomBridge.get_bridge_opening_xs("model.g01", "River", "Reach", "5.4")
            >>> print(f"Section 3 has {len(xs)} points, source: {xs['Source'].iloc[0]}")
            >>> downstream = GeomBridge.get_bridge_opening_xs(
            ...     "model.g01", "River", "Reach", "5.4", section='downstream'
            ... )
        """
        geom_file = Path(geom_file)
        section = section.lower()

        if section not in ('upstream', 'downstream'):
            raise ValueError(f"section must be 'upstream' or 'downstream', got '{section}'")

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)
            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            struct_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)

            keyword = "BR U #Sta/Elev" if section == 'upstream' else "BR D #Sta/Elev"
            stations, elevations = GeomBridge._parse_bridge_xs_block(
                lines, bridge_idx, struct_end_idx, keyword
            )

            if stations:
                df = pd.DataFrame({
                    'Station': stations,
                    'Elevation': elevations,
                    'Source': 'bridge_block'
                })
                logger.debug(
                    f"Extracted {section} bridge opening XS ({len(df)} pts) "
                    f"for {river}/{reach}/RS {rs} from bridge block"
                )
                return df

            stations, elevations = GeomBridge._parse_adjacent_xs(
                lines, bridge_idx, section
            )

            if stations:
                df = pd.DataFrame({
                    'Station': stations,
                    'Elevation': elevations,
                    'Source': 'approach_xs'
                })
                logger.debug(
                    f"Extracted {section} bridge opening XS ({len(df)} pts) "
                    f"for {river}/{reach}/RS {rs} from adjacent approach XS"
                )
                return df

            raise ValueError(
                f"No inside-bridge or adjacent approach XS data found "
                f"for {section} face of bridge {river}/{reach}/RS {rs}"
            )

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge opening XS: {str(e)}")
            raise IOError(f"Failed to read bridge opening XS: {str(e)}")

    @staticmethod
    def _parse_bridge_xs_block(
        lines: List[str],
        bridge_idx: int,
        struct_end_idx: int,
        keyword: str
    ) -> tuple:
        """Parse BR U/BR D #Sta/Elev block, returning (stations, elevations) lists."""
        for j in range(bridge_idx, struct_end_idx):
            line = lines[j]
            if line.startswith(f"{keyword}="):
                count_str = GeomParser.extract_keyword_value(line, keyword)
                count = int(count_str.strip())

                values = []
                k = j + 1
                while len(values) < count * 2 and k < len(lines):
                    if '=' in lines[k]:
                        break
                    values.extend(GeomParser.parse_fixed_width(lines[k], 8))
                    k += 1

                stations = values[0::2]
                elevations = values[1::2]
                n = min(len(stations), len(elevations))
                return stations[:n], elevations[:n]

        return [], []

    @staticmethod
    def _parse_adjacent_xs(
        lines: List[str],
        bridge_idx: int,
        section: str
    ) -> tuple:
        """Find the nearest regular XS adjacent to the bridge and parse its station/elevation data.

        For 'upstream', searches backward from the bridge marker to find the
        preceding "Type RM Length L Ch R = 1" entry (regular XS). For 'downstream',
        searches forward past the bridge block.
        """
        if section == 'upstream':
            xs_header_idx = None
            for i in range(bridge_idx - 1, -1, -1):
                if lines[i].startswith("Type RM Length L Ch R ="):
                    val = GeomParser.extract_keyword_value(lines[i], "Type RM Length L Ch R")
                    parts = [p.strip() for p in val.split(',')]
                    if parts and parts[0] == '1':
                        xs_header_idx = i
                        break
            if xs_header_idx is None:
                return [], []

            search_end = bridge_idx
        else:
            struct_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            xs_header_idx = None
            for i in range(struct_end_idx, min(struct_end_idx + GeomBridge.MAX_PARSE_LINES, len(lines))):
                if lines[i].startswith("Type RM Length L Ch R ="):
                    val = GeomParser.extract_keyword_value(lines[i], "Type RM Length L Ch R")
                    parts = [p.strip() for p in val.split(',')]
                    if parts and parts[0] == '1':
                        xs_header_idx = i
                        break
            if xs_header_idx is None:
                return [], []

            next_end = len(lines)
            for i in range(xs_header_idx + 1, min(xs_header_idx + GeomBridge.MAX_PARSE_LINES, len(lines))):
                if lines[i].startswith("Type RM Length L Ch R =") or lines[i].startswith("River Reach="):
                    next_end = i
                    break
            search_end = next_end

        for j in range(xs_header_idx, search_end):
            line = lines[j]
            if line.startswith("#Sta/Elev="):
                count_str = GeomParser.extract_keyword_value(line, "#Sta/Elev")
                count = int(count_str.strip())

                values = []
                k = j + 1
                while len(values) < count * 2 and k < len(lines):
                    if '=' in lines[k]:
                        break
                    values.extend(GeomParser.parse_fixed_width(lines[k], 8))
                    k += 1

                stations = values[0::2]
                elevations = values[1::2]
                n = min(len(stations), len(elevations))
                return stations[:n], elevations[:n]

        return [], []

    @staticmethod
    @log_call
    def get_coefficients(geom_file: Union[str, Path],
                        river: str,
                        reach: str,
                        rs: str) -> pd.DataFrame:
        """
        Extract bridge hydraulic coefficients and parameters.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)

        Returns:
            pd.DataFrame with columns:
            - ParameterType: 'br_coef', 'wspro', or 'bc_design'
            - Index: Parameter index
            - Value: Parameter value

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge not found

        Example:
            >>> coef = GeomBridge.get_coefficients("model.g08", "River", "Reach", "25548")
            >>> br_coefs = coef[coef['ParameterType'] == 'br_coef']
            >>> print(br_coefs)
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)

            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            coef_data = []
            bridge_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)

            for j in range(bridge_idx, bridge_end_idx):
                line = lines[j]

                if line.startswith("BR Coef="):
                    val = GeomParser.extract_keyword_value(line, "BR Coef")
                    parts = [p.strip() for p in val.split(',')]
                    for idx, p in enumerate(parts):
                        if p:
                            try:
                                coef_data.append({
                                    'ParameterType': 'br_coef',
                                    'Index': idx,
                                    'Value': float(p)
                                })
                            except ValueError:
                                coef_data.append({
                                    'ParameterType': 'br_coef',
                                    'Index': idx,
                                    'Value': p
                                })

                elif line.startswith("WSPro="):
                    val = GeomParser.extract_keyword_value(line, "WSPro")
                    parts = [p.strip() for p in val.split(',')]
                    for idx, p in enumerate(parts):
                        if p:
                            try:
                                coef_data.append({
                                    'ParameterType': 'wspro',
                                    'Index': idx,
                                    'Value': float(p)
                                })
                            except ValueError:
                                coef_data.append({
                                    'ParameterType': 'wspro',
                                    'Index': idx,
                                    'Value': p
                                })

                elif line.startswith("BC Design="):
                    val = GeomParser.extract_keyword_value(line, "BC Design")
                    parts = [p.strip() for p in val.split(',')]
                    for idx, p in enumerate(parts):
                        if p:
                            coef_data.append({
                                'ParameterType': 'bc_design',
                                'Index': idx,
                                'Value': p
                            })

            df = pd.DataFrame(coef_data)
            logger.debug(f"Extracted coefficients for {river}/{reach}/RS {rs}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge coefficients: {str(e)}")
            raise IOError(f"Failed to read bridge coefficients: {str(e)}")

    @staticmethod
    @log_call
    def get_hydraulic_methods(geom_file: Union[str, Path],
                              river: str,
                              reach: str,
                              rs: str,
                              opening_index: int = 0) -> Dict[str, Any]:
        """
        Read bridge hydraulic method selections from geometry text records.

        This parser reads the bridge ``Bridge Culvert-`` marker, deck/weir
        coefficient record, and the selected opening's ``BR Coef=`` and
        ``WSPro=`` records. The ``BR Coef=`` record stores the selected
        low-flow method code and high-flow method flag used by the Bridge
        Modeling Approach editor.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)
            opening_index: Zero-based bridge opening/coefficient record index
                when a bridge has multiple ``BR Coef=`` records (default 0)

        Returns:
            dict with keys:
            - low_flow_method: one of ``highest_energy`` (code 0),
                ``energy`` (1), ``yarnell`` (2), ``wspro`` (3) or
                ``momentum`` (6); None when the code is absent or not one of
                these (the raw value is kept in ``low_flow_method_code``)
            - low_flow_method_code: the integer stored in ``BR Coef=``
                field 11
            - high_flow_method: ``energy`` or ``pressure_weir`` when available
            - enabled_low_flow_methods: per-method compute flags from BR Coef
            - coefficients: Momentum, Yarnell, pressure-flow, deck/weir, and
                audit values
            - deck: parsed values from the ``Deck Dist Width WeirC`` record
            - wspro: named WSPRO fields, or None if no WSPro record exists
            - raw: original method records and comma fields for audit

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge or opening is not found
            IOError: If file read fails

        Example:
            >>> methods = GeomBridge.get_hydraulic_methods(
            ...     "model.g01", "Beaver Creek", "Kentwood", "5.4"
            ... )
            >>> methods["low_flow_method"]
            'energy'
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)
            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            struct_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            method_lines = GeomBridge._find_bridge_method_lines(
                lines, bridge_idx, struct_end_idx, opening_index
            )

            br_coef_idx = method_lines['br_coef_idx']
            wspro_idx = method_lines['wspro_idx']

            if br_coef_idx is None:
                if method_lines['br_coef_count'] == 0:
                    raise ValueError(
                        f"BR Coef= record not found for bridge {river}/{reach}/RS {rs}"
                    )
                raise ValueError(
                    f"BR Coef= opening_index {opening_index} not found for "
                    f"{river}/{reach}/RS {rs}; found {method_lines['br_coef_count']}"
                )

            br_coef_fields = GeomBridge._split_comma_fields_from_line(
                lines[br_coef_idx], "BR Coef="
            )
            parsed = GeomBridge._parse_br_coef_fields(br_coef_fields)

            wspro_fields = None
            wspro = None
            if wspro_idx is not None:
                wspro_fields = GeomBridge._split_comma_fields_from_line(
                    lines[wspro_idx], "WSPro="
                )
                wspro = GeomBridge._parse_wspro_fields(wspro_fields)

            bridge_culvert_fields = GeomBridge._split_comma_fields_from_line(
                lines[bridge_idx], "Bridge Culvert-"
            )
            deck_idx = GeomBridge._find_bridge_deck_line(lines, bridge_idx, struct_end_idx)
            deck_fields = None
            deck = None
            if deck_idx is not None:
                deck_body, _ = GeomBridge._split_line_ending(lines[deck_idx])
                deck_fields = deck_body.split(',')
                deck = GeomBridge._parse_bridge_deck_fields(deck_fields)
                parsed['coefficients']['weir_coefficient'] = deck['weir_coefficient']
            else:
                parsed['coefficients']['weir_coefficient'] = None

            result = {
                'river': river,
                'reach': reach,
                'rs': str(rs),
                'opening_index': opening_index,
                'low_flow_method': parsed['low_flow_method'],
                'low_flow_method_code': parsed['low_flow_method_code'],
                'high_flow_method': parsed['high_flow_method'],
                'use_high_standard_step': parsed['use_high_standard_step'],
                'enabled_low_flow_methods': parsed['enabled_low_flow_methods'],
                'coefficients': parsed['coefficients'],
                'deck': deck,
                'wspro': wspro,
                'raw': {
                    'bridge_culvert_line': lines[bridge_idx].rstrip('\r\n'),
                    'bridge_culvert_fields': [field.strip() for field in bridge_culvert_fields],
                    'bridge_culvert_flags': GeomBridge._parse_bridge_header(lines[bridge_idx]),
                    'br_coef_line': lines[br_coef_idx].rstrip('\r\n'),
                    'br_coef_fields': [field.strip() for field in br_coef_fields],
                    'deck_line': lines[deck_idx].rstrip('\r\n') if deck_idx is not None else None,
                    'deck_fields': (
                        [field.strip() for field in deck_fields]
                        if deck_fields is not None else None
                    ),
                    'wspro_line': lines[wspro_idx].rstrip('\r\n') if wspro_idx is not None else None,
                    'wspro_fields': (
                        [field.strip() for field in wspro_fields]
                        if wspro_fields is not None else None
                    ),
                },
            }

            logger.debug(
                f"Read bridge hydraulic methods for {river}/{reach}/RS {rs}: "
                f"low={result['low_flow_method']}, high={result['high_flow_method']}"
            )
            return result

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge hydraulic methods: {str(e)}")
            raise IOError(f"Failed to read bridge hydraulic methods: {str(e)}")

    @staticmethod
    @log_call
    def set_hydraulic_methods(geom_file: Union[str, Path],
                              river: str,
                              reach: str,
                              rs: str,
                              low_flow_method: Optional[str] = None,
                              high_flow_method: Optional[str] = None,
                              use_energy: Optional[bool] = None,
                              use_momentum: Optional[bool] = None,
                              use_yarnell: Optional[bool] = None,
                              use_wspro: Optional[bool] = None,
                              momentum_cd: Optional[float] = None,
                              yarnell_k: Optional[float] = None,
                              pressure_flow_submerged_inlet_cd: Optional[float] = None,
                              pressure_flow_submerged_inlet_outlet_cd: Optional[float] = None,
                              weir_coefficient: Optional[float] = None,
                              opening_index: int = 0,
                              create_backup: bool = True,
                              validate: bool = True,
                              wspro: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Set bridge low-flow/high-flow hydraulic method selections.

        Accepted ``low_flow_method`` values are ``highest_energy``,
        ``energy``, ``yarnell``, ``wspro``, and ``momentum``, written to
        ``BR Coef=`` field 11 as 0, 1, 2, 3, and 6 respectively. HEC-RAS
        7.0.2 computes momentum only for code 6; ``highest_energy`` (0) keeps
        the highest energy answer among the computed methods, so at least one
        method must be enabled; HEC-RAS otherwise stops with a data error.
        An enabled method that is not selected can still affect the result: in
        the Bridge Hydraulics example, enabling WSPRO changed the water
        surface computed with Yarnell by up to 0.11 ft (HEC-RAS 7.0 and
        7.0.2). Accepted ``high_flow_method`` values are ``energy`` and
        ``pressure_weir``. Momentum and Yarnell selections
        require an existing or supplied coefficient. Existing comma-field
        spacing is preserved for updated ``BR Coef=`` and deck/weir fields,
        and a ``.bak`` backup is created by default before writing.
        Updated ``WSPro=`` fields keep their spacing too.

        HEC-RAS geometry preprocessing checks the input data of every low-flow
        method that is computed, not only the method whose answer is used.
        When ``validate`` is True and a call selects or enables a method, the
        call is refused unless that method's inputs are present:

        - Momentum requires a drag coefficient (``momentum_cd``).
        - Yarnell requires a pier shape coefficient (``yarnell_k``).
        - WSPRO requires the existing ``WSPro=`` record of the opening to
          define, after merging ``wspro``, the left and right embankment top
          elevations, the left and right abutment toe elevations, the
          embankment top width, and an abutment type of 1 to 4. Abutment type
          3 also requires the abutment slope. Angular wing walls require
          length and angle, rounded wing walls length and radius. Straight
          guide banks require length, offset, and skew, elliptical guide
          banks length and offset. Centroid stationing is optional.

        These requirements follow the WSPRO data description in the HEC-RAS
        6.1 User's Manual and the data errors that HEC-RAS 7.0.2 geometry
        preprocessing reported for the Bridge Hydraulics example. No WSPRO
        value is defaulted; the inputs describe the physical bridge and must
        come from the caller or the existing record.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)
            low_flow_method: Optional low-flow method selection
            high_flow_method: Optional high-flow method selection
            use_energy: Optional compute flag for the energy method
            use_momentum: Optional compute flag for the momentum method
            use_yarnell: Optional compute flag for the Yarnell method
            use_wspro: Optional compute flag for the WSPRO method
            momentum_cd: Optional momentum drag coefficient
            yarnell_k: Optional Yarnell pier coefficient
            pressure_flow_submerged_inlet_cd: Optional pressure-flow Cd
            pressure_flow_submerged_inlet_outlet_cd: Optional pressure-flow Cd
            weir_coefficient: Optional bridge deck/weir coefficient from the
                ``Deck Dist Width WeirC`` record
            opening_index: Zero-based bridge opening/coefficient record index
            create_backup: Create ``.bak`` backup before writing (default True)
            validate: Validate method names, unsupported combinations, and
                the required inputs of selected or enabled methods
            wspro: Optional named WSPRO inputs merged into the opening's
                existing ``WSPro=`` record. Keys are the names returned in
                ``get_hydraulic_methods()['wspro']``. Elevations and lengths
                use the geometry's units. ``bridge_opening_width`` is the
                embankment top width, ``wing_wall_width`` is the wing wall
                length, and ``guide_bank_angle`` is the guide bank skew. A
                value of None clears the field.

        Returns:
            dict with before/after method dictionaries, changed line text
            (including ``wspro_before`` and ``wspro_after``), and backup path.

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If bridge, method value, or combination is invalid
            IOError: If file write fails

        Example:
            >>> GeomBridge.set_hydraulic_methods(
            ...     "model.g01", "Beaver Creek", "Kentwood", "5.4",
            ...     low_flow_method="yarnell",
            ...     high_flow_method="energy",
            ...     yarnell_k=1.05
            ... )
            >>> GeomBridge.set_hydraulic_methods(
            ...     "model.g01", "Beaver Creek", "Kentwood", "5.4",
            ...     low_flow_method="wspro",
            ...     wspro={
            ...         "left_top_elevation": 216.93,
            ...         "right_top_elevation": 216.93,
            ...         "left_toe_elevation": 213.4,
            ...         "right_toe_elevation": 213.5,
            ...         "abutment_type": 1,
            ...         "bridge_opening_width": 40.0,
            ...     },
            ... )
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        normalized_low = GeomBridge._normalize_hydraulic_method(
            low_flow_method,
            set(GeomBridge.LOW_FLOW_METHOD_CODES),
            'low_flow_method'
        )
        normalized_high = GeomBridge._normalize_hydraulic_method(
            high_flow_method,
            GeomBridge.HIGH_FLOW_METHODS,
            'high_flow_method'
        )

        # Normalize once so enabling a method and validating its inputs agree.
        use_energy = GeomBridge._normalize_flag(use_energy, "use_energy")
        use_momentum = GeomBridge._normalize_flag(use_momentum, "use_momentum")
        use_yarnell = GeomBridge._normalize_flag(use_yarnell, "use_yarnell")
        use_wspro = GeomBridge._normalize_flag(use_wspro, "use_wspro")

        if all(value is None for value in [
            normalized_low,
            normalized_high,
            use_energy,
            use_momentum,
            use_yarnell,
            use_wspro,
            momentum_cd,
            yarnell_k,
            pressure_flow_submerged_inlet_cd,
            pressure_flow_submerged_inlet_outlet_cd,
            weir_coefficient,
        ]) and not wspro:
            raise ValueError("At least one hydraulic method or coefficient must be specified")
        if wspro is not None and not isinstance(wspro, dict):
            raise ValueError("wspro must be a dict of named WSPRO inputs")

        if validate and weir_coefficient is not None and float(weir_coefficient) <= 0:
            raise ValueError("weir_coefficient must be positive")

        backup_path = None
        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx = GeomBridge._find_bridge(lines, river, reach, rs)
            if bridge_idx is None:
                raise ValueError(f"Bridge not found: {river}/{reach}/RS {rs}")

            struct_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            method_lines = GeomBridge._find_bridge_method_lines(
                lines, bridge_idx, struct_end_idx, opening_index
            )
            br_coef_idx = method_lines['br_coef_idx']
            wspro_idx = method_lines['wspro_idx']
            deck_idx = GeomBridge._find_bridge_deck_line(lines, bridge_idx, struct_end_idx)
            if weir_coefficient is not None and deck_idx is None:
                raise ValueError(
                    f"Deck Dist Width WeirC record not found for bridge {river}/{reach}/RS {rs}"
                )

            if br_coef_idx is None and method_lines['br_coef_count'] > 0:
                raise ValueError(
                    f"BR Coef= opening_index {opening_index} not found for "
                    f"{river}/{reach}/RS {rs}; found {method_lines['br_coef_count']}"
                )

            inserted_br_coef = False
            if br_coef_idx is None:
                line_ending = '\n'
                if bridge_idx < len(lines):
                    _, line_ending = GeomBridge._split_line_ending(lines[bridge_idx])
                    line_ending = line_ending or '\n'
                br_coef_fields = GeomBridge._default_br_coef_fields()
                insert_idx = GeomBridge._find_br_coef_insert_idx(lines, bridge_idx, struct_end_idx)
                lines.insert(
                    insert_idx,
                    GeomBridge._format_comma_line("BR Coef=", br_coef_fields, line_ending)
                )
                br_coef_idx = insert_idx
                inserted_br_coef = True
                if wspro_idx is not None and wspro_idx >= insert_idx:
                    wspro_idx += 1
            else:
                br_coef_fields = GeomBridge._split_comma_fields_from_line(
                    lines[br_coef_idx], "BR Coef="
                )

            before_line = lines[br_coef_idx].rstrip('\r\n')
            current = GeomBridge._parse_br_coef_fields(br_coef_fields)
            before = None if inserted_br_coef else GeomBridge.get_hydraulic_methods(
                geom_file, river, reach, rs, opening_index=opening_index
            )

            # HEC-RAS checks the inputs of every computed method, so enabling
            # a method needs the same inputs as selecting its answer.
            if validate and (normalized_low == 'momentum' or use_momentum is True):
                effective_momentum_cd = (
                    momentum_cd
                    if momentum_cd is not None
                    else current['coefficients']['momentum_cd']
                )
                if effective_momentum_cd is None:
                    action = (
                        "low_flow_method 'momentum'" if normalized_low == 'momentum'
                        else "use_momentum=True"
                    )
                    raise ValueError(
                        f"{action} requires momentum_cd when no existing momentum Cd is set"
                    )

            if validate and (normalized_low == 'yarnell' or use_yarnell is True):
                effective_yarnell_k = (
                    yarnell_k
                    if yarnell_k is not None
                    else current['coefficients']['yarnell_k']
                )
                if effective_yarnell_k is None:
                    action = (
                        "low_flow_method 'yarnell'" if normalized_low == 'yarnell'
                        else "use_yarnell=True"
                    )
                    raise ValueError(
                        f"{action} requires yarnell_k when no existing Yarnell K is set"
                    )

            explicit_enabled = {
                'energy': use_energy,
                'momentum': use_momentum,
                'yarnell': use_yarnell,
                'wspro': use_wspro,
            }
            enabled = dict(current['enabled_low_flow_methods'])

            for method_name, flag_value in explicit_enabled.items():
                if flag_value is not None:
                    enabled[method_name] = bool(flag_value)

            if normalized_low is not None:
                if explicit_enabled.get(normalized_low) is False:
                    raise ValueError(
                        f"selected low_flow_method '{normalized_low}' cannot be disabled"
                    )
                if normalized_low in explicit_enabled:
                    enabled[normalized_low] = True

            method_to_validate = normalized_low or current['low_flow_method']
            require_selected_enabled = (
                normalized_low is not None or
                (method_to_validate is not None and explicit_enabled.get(method_to_validate) is False) or
                (method_to_validate == 'highest_energy' and False in explicit_enabled.values())
            )
            if validate:
                GeomBridge._validate_hydraulic_method_selection(
                    method_to_validate,
                    normalized_high,
                    enabled,
                    wspro_idx,
                    require_selected_enabled=require_selected_enabled,
                )

            wspro_fields = None
            wspro_before = None
            wspro_after = None
            if wspro:
                if wspro_idx is None:
                    raise ValueError(
                        f"wspro inputs require an existing WSPro= record for opening "
                        f"{opening_index} of bridge {river}/{reach}/RS {rs}"
                    )
            if wspro_idx is not None:
                wspro_before = lines[wspro_idx].rstrip('\r\n')
                wspro_fields = GeomBridge._split_comma_fields_from_line(
                    lines[wspro_idx], "WSPro="
                )
                if wspro:
                    GeomBridge._apply_wspro_inputs(wspro_fields, wspro)

            wspro_touched = normalized_low == 'wspro' or use_wspro is True or bool(wspro)
            if validate and wspro_touched and enabled.get('wspro'):
                if wspro_fields is None:
                    raise ValueError(
                        f"WSPRO requires an existing WSPro= record for opening "
                        f"{opening_index} of bridge {river}/{reach}/RS {rs}"
                    )
                missing = GeomBridge._missing_wspro_inputs(
                    GeomBridge._parse_wspro_fields(wspro_fields)
                )
                if missing:
                    raise ValueError(
                        f"WSPRO for bridge {river}/{reach}/RS {rs} is missing required "
                        f"inputs: {'; '.join(missing)}. Supply them with the wspro "
                        f"argument; HEC-RAS requires them to compute WSPRO."
                    )

            if validate:
                # A method enabled before this call is the model's existing
                # state. Report its missing inputs, which HEC-RAS preprocessing
                # rejects, without refusing an unrelated edit.
                gaps = []
                if (
                    enabled.get('momentum')
                    and not (normalized_low == 'momentum' or use_momentum is True)
                    and momentum_cd is None
                    and GeomBridge._is_missing(current['coefficients']['momentum_cd'])
                ):
                    gaps.append("momentum Cd")
                if (
                    enabled.get('yarnell')
                    and not (normalized_low == 'yarnell' or use_yarnell is True)
                    and yarnell_k is None
                    and GeomBridge._is_missing(current['coefficients']['yarnell_k'])
                ):
                    gaps.append("Yarnell K")
                if enabled.get('wspro') and not wspro_touched and wspro_fields is not None:
                    wspro_gaps = GeomBridge._missing_wspro_inputs(
                        GeomBridge._parse_wspro_fields(wspro_fields)
                    )
                    if wspro_gaps:
                        gaps.append("WSPRO " + "; ".join(wspro_gaps))
                if gaps:
                    logger.warning(
                        "Bridge %s/%s/RS %s already computes low-flow methods with "
                        "missing inputs (%s). HEC-RAS geometry preprocessing rejects "
                        "them until they are supplied.",
                        river, reach, rs, ", ".join(gaps),
                    )

            if wspro and wspro_fields is not None:
                _, wspro_line_ending = GeomBridge._split_line_ending(lines[wspro_idx])
                lines[wspro_idx] = GeomBridge._format_comma_line(
                    "WSPro=", wspro_fields, wspro_line_ending or '\n'
                )
            if wspro_idx is not None:
                wspro_after = lines[wspro_idx].rstrip('\r\n')

            flag_fields = {
                'energy': 0,
                'momentum': 1,
                'yarnell': 2,
                'wspro': 4,
            }
            for method_name, field_idx in flag_fields.items():
                if explicit_enabled.get(method_name) is not None or normalized_low == method_name:
                    existing = br_coef_fields[field_idx] if field_idx < len(br_coef_fields) else ''
                    GeomBridge._set_comma_field(
                        br_coef_fields,
                        field_idx,
                        GeomBridge._format_bool_field(bool(enabled[method_name]), existing)
                    )

            if normalized_low is not None:
                GeomBridge._set_comma_field(
                    br_coef_fields,
                    10,
                    GeomBridge.LOW_FLOW_METHOD_CODES[normalized_low]
                )

            if normalized_high is not None:
                high_standard_step = normalized_high == 'energy'
                existing = br_coef_fields[8] if len(br_coef_fields) > 8 else ''
                GeomBridge._set_comma_field(
                    br_coef_fields,
                    8,
                    GeomBridge._format_bool_field(high_standard_step, existing)
                )

            if momentum_cd is not None:
                GeomBridge._set_comma_field(br_coef_fields, 9, float(momentum_cd))

            if yarnell_k is not None:
                GeomBridge._set_comma_field(br_coef_fields, 3, float(yarnell_k))

            if pressure_flow_submerged_inlet_cd is not None:
                GeomBridge._set_comma_field(
                    br_coef_fields, 6, float(pressure_flow_submerged_inlet_cd)
                )

            if pressure_flow_submerged_inlet_outlet_cd is not None:
                GeomBridge._set_comma_field(
                    br_coef_fields, 7, float(pressure_flow_submerged_inlet_outlet_cd)
                )

            body, line_ending = GeomBridge._split_line_ending(lines[br_coef_idx])
            line_ending = line_ending or '\n'
            lines[br_coef_idx] = GeomBridge._format_comma_line(
                "BR Coef=", br_coef_fields, line_ending
            )
            after_line = lines[br_coef_idx].rstrip('\r\n')
            deck_line_before = None
            deck_line_after = None

            if weir_coefficient is not None and deck_idx is not None:
                deck_body, deck_line_ending = GeomBridge._split_line_ending(lines[deck_idx])
                deck_line_ending = deck_line_ending or '\n'
                deck_fields = deck_body.split(',')
                deck_line_before = lines[deck_idx].rstrip('\r\n')
                GeomBridge._set_comma_field(deck_fields, 2, float(weir_coefficient))
                lines[deck_idx] = f"{','.join(deck_fields)}{deck_line_ending}"
                deck_line_after = lines[deck_idx].rstrip('\r\n')

            if create_backup:
                backup_path = GeomParser.create_backup(geom_file)
                logger.debug(f"Created backup: {backup_path}")

            GeomParser._stamp_structure_node(lines, bridge_idx)
            _write_ras_text(geom_file, "".join(lines), encoding="utf-8")

            after = GeomBridge.get_hydraulic_methods(
                geom_file, river, reach, rs, opening_index=opening_index
            )

            result = {
                'river': river,
                'reach': reach,
                'rs': str(rs),
                'opening_index': opening_index,
                'low_flow_method': after['low_flow_method'],
                'high_flow_method': after['high_flow_method'],
                'inserted_br_coef': inserted_br_coef,
                'br_coef_before': before_line,
                'br_coef_after': after_line,
                'wspro_before': wspro_before,
                'wspro_after': wspro_after,
                'deck_line_before': deck_line_before,
                'deck_line_after': deck_line_after,
                'backup_path': str(backup_path) if backup_path else None,
                'before': before,
                'after': after,
            }

            logger.debug(
                f"Set bridge hydraulic methods for {river}/{reach}/RS {rs}: "
                f"low={result['low_flow_method']}, high={result['high_flow_method']}"
            )
            return result

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge hydraulic methods: {str(e)}")
            if backup_path and backup_path.exists():
                logger.warning("Restoring bridge hydraulic methods from backup")
                logger.debug(f"Backup path: {backup_path}")
                import shutil
                shutil.copy2(backup_path, geom_file)
            raise IOError(f"Failed to write bridge hydraulic methods: {str(e)}")

    @staticmethod
    @log_call
    def get_htab(geom_file: Union[str, Path],
                river: str,
                reach: str,
                rs: str) -> pd.DataFrame:
        """
        Extract structure hydraulic table (HTab) parameters.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)

        Returns:
            pd.DataFrame with columns:
            - Parameter: Parameter name. HWMax, TWMax, MaxFlow; the curve-point
                counts FreeFlowCurves (``BC HTab FreeFlow Pts``),
                SubmergedCurves (``BC HTab Sub Flow Curves``) and
                PointsPerSubmergedCurve (``BC HTab Sub Flow Pts``); the
                user-entered curve records UseCurves, UserFreeFlowPoints and
                UserSubmergedCurves; and LegacyPointsPerSubmergedCurve for the
                non-native record earlier releases wrote.
            - Value: Parameter value

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If structure not found

        Example:
            ```python
            >>> htab = GeomBridge.get_htab("model.g08", "River", "Reach", "25548")
            >>> hw_max = htab[htab['Parameter'] == 'HWMax']['Value'].values[0]
            >>> print(f"HW Max: {hw_max}")
            ```
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            structure = GeomBridge._find_structure(lines, river, reach, rs)

            if structure is None:
                raise ValueError(f"Structure not found: {river}/{reach}/RS {rs}")

            structure_idx = structure['marker_idx']
            structure_end_idx = GeomBridge._find_structure_end(lines, structure_idx)

            # Parameter names: the native curve-count records (BC HTab FreeFlow
            # Pts, Sub Flow Curves, Sub Flow Pts) report as FreeFlowCurves,
            # SubmergedCurves and PointsPerSubmergedCurve. The user-entered
            # curve records report as UserFreeFlowPoints/UserSubmergedCurves.
            parameter_names = {
                'hw_max': 'HWMax',
                'tw_max': 'TWMax',
                'max_flow': 'MaxFlow',
                'use_user_curves': 'UseCurves',
                'free_flow_points': 'FreeFlowCurves',
                'submerged_curves': 'SubmergedCurves',
                'points_per_curve': 'PointsPerSubmergedCurve',
                'user_free_flow_points': 'UserFreeFlowPoints',
                'user_submerged_curves': 'UserSubmergedCurves',
                'legacy_points_per_curve': 'LegacyPointsPerSubmergedCurve',
            }
            records = GeomBridge._read_htab_records(lines, structure_idx, structure_end_idx)
            htab_data = [
                {'Parameter': parameter_names[key], 'Value': value}
                for key, (_, value) in sorted(records.items(), key=lambda item: item[1][0])
                if value is not None
            ]

            df = pd.DataFrame(htab_data)
            logger.debug(f"Extracted HTab parameters for {river}/{reach}/RS {rs}")
            return df

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error reading bridge HTab: {str(e)}")
            raise IOError(f"Failed to read bridge HTab: {str(e)}")

    @staticmethod
    @log_call
    def get_htab_dict(geom_file: Union[str, Path],
                      river: str,
                      reach: str,
                      rs: str,
                      include_invert: bool = True) -> Dict[str, Any]:
        """
        Extract structure hydraulic table (HTab) parameters as a dictionary.

        This method provides a more convenient dictionary interface compared to
        get_htab() which returns a DataFrame. It also optionally includes the
        structure invert elevation extracted from bridge deck geometry.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station (as string)
            include_invert: If True, extract invert from deck geometry (default: True)

        Returns:
            dict with keys:
            - hw_max: Maximum headwater elevation (float or None)
            - tw_max: Maximum tailwater elevation (float or None)
            - max_flow: Maximum flow through structure (float or None)
            - use_user_curves: ``BC Use User HTab Curves`` flag for user-entered
                rating curves (-1 = on, 0 = off, None if missing)
            - free_flow_points: Number of points on free flow curve
                (``BC HTab FreeFlow Pts``; int or None)
            - submerged_curves: Number of submerged rating curves
                (``BC HTab Sub Flow Curves``; int or None)
            - points_per_curve: Points per submerged curve
                (``BC HTab Sub Flow Pts``; int or None)
            - user_free_flow_points: Points in the user-entered free flow curve
                (``BC User HTab FreeFlow(D)``; int or None)
            - user_submerged_curves: Number of user-entered submerged curves
                (``BC User HTab Sub Curve(D)``; int or None)
            - invert: Minimum low chord elevation from deck (float or None, only if include_invert=True)
            - has_htab_lines: True if any BC HTab lines were found

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If structure not found

        Example:
            >>> htab = GeomBridge.get_htab_dict("model.g08", "River", "Reach", "25548")
            >>> print(f"HW Max: {htab['hw_max']}, Max Flow: {htab['max_flow']}")
            >>> if htab['invert']:
            ...     print(f"Invert: {htab['invert']}")

        Notes:
            - Returns None for missing parameters (doesn't raise errors)
            - The 'invert' key contains the minimum LowChord value from deck geometry
            - This can be used to calculate optimal HWMax with safety factors:
                optimal_hw_max = invert + (max_observed_depth * safety_factor)
        """
        geom_file = Path(geom_file)

        # Initialize result dictionary with None values
        result = {
            'hw_max': None,
            'tw_max': None,
            'max_flow': None,
            'use_user_curves': None,
            'free_flow_points': None,
            'submerged_curves': None,
            'points_per_curve': None,
            'user_free_flow_points': None,
            'user_submerged_curves': None,
            'invert': None,
            'has_htab_lines': False
        }

        # Get HTAB DataFrame from existing method
        htab_df = GeomBridge.get_htab(geom_file, river, reach, rs)

        # Map DataFrame parameters to dict keys
        param_mapping = {
            'HWMax': 'hw_max',
            'TWMax': 'tw_max',
            'MaxFlow': 'max_flow',
            'UseCurves': 'use_user_curves',
            'FreeFlowCurves': 'free_flow_points',
            'SubmergedCurves': 'submerged_curves',
            'PointsPerSubmergedCurve': 'points_per_curve',
            'UserFreeFlowPoints': 'user_free_flow_points',
            'UserSubmergedCurves': 'user_submerged_curves',
        }

        # Convert DataFrame to dict
        if len(htab_df) > 0:
            result['has_htab_lines'] = True
            for _, row in htab_df.iterrows():
                param_name = row['Parameter']
                if param_name in param_mapping:
                    dict_key = param_mapping[param_name]
                    value = row['Value']
                    # Convert to appropriate type
                    if dict_key in ['hw_max', 'tw_max', 'max_flow']:
                        result[dict_key] = float(value) if value is not None else None
                    elif dict_key == 'use_user_curves':
                        result[dict_key] = int(value) if value is not None else None
                    else:
                        result[dict_key] = int(value) if value is not None else None

        # Optionally extract invert from deck geometry
        if include_invert:
            try:
                deck_df = GeomBridge.get_deck(geom_file, river, reach, rs)
                if len(deck_df) > 0 and 'LowChord' in deck_df.columns:
                    # Filter out placeholder values (often 0 or very low values)
                    # Real low chord values should be reasonable elevations
                    valid_lowchords = deck_df['LowChord'].dropna()
                    if len(valid_lowchords) > 0:
                        # Get minimum non-placeholder low chord
                        # Note: Some HEC-RAS files use 0 or very low values as placeholders
                        min_lowchord = valid_lowchords.min()
                        # Also get max to help identify real vs placeholder values
                        max_lowchord = valid_lowchords.max()
                        # If all values are 0 or very small, it might be placeholder data
                        if max_lowchord > 0:
                            result['invert'] = float(min_lowchord)
            except Exception as e:
                # If deck extraction fails, just leave invert as None
                logger.debug(f"Could not extract invert from deck geometry: {e}")

        logger.debug(f"Extracted HTab dict for {river}/{reach}/RS {rs}: "
                    f"hw_max={result['hw_max']}, max_flow={result['max_flow']}, "
                    f"invert={result['invert']}")

        return result

    @staticmethod
    def _find_structure_end(lines: List[str], struct_start_idx: int) -> int:
        """
        Find the end of a structure block (before the next structure or XS).

        Parameters:
            lines: List of file lines
            struct_start_idx: Index where structure (Bridge Culvert-) starts

        Returns:
            int: Index of first line AFTER the structure block
        """
        # Search to the next geometry section. Large bridge blocks can contain
        # many pier/abutment records, so do not impose a fixed line-count limit.
        for i in range(struct_start_idx + 1, len(lines)):
            line = lines[i]
            # These markers indicate start of next element
            if (line.startswith("Type RM Length L Ch R =") or
                line.startswith("River Reach=") or
                line.startswith("Reach XS=")):
                return i
        # If not found, return end of file
        return len(lines)

    # Structure hydraulic-table records in the order HEC-RAS 7.0.2 lists them
    # (Ras.exe keyword table; native geometries write them in this order).
    # ``free_flow_points``, ``submerged_curves`` and ``points_per_curve`` are
    # the curve-point counts of the HTab dialog. ``BC Use User HTab Curves``
    # and the ``BC User HTab ...(D)`` records belong to a separate feature,
    # user-entered rating curves, and are not curve counts.
    HTAB_RECORDS = (
        ('free_flow_points', 'BC HTab FreeFlow Pts='),
        ('submerged_curves', 'BC HTab Sub Flow Curves='),
        ('points_per_curve', 'BC HTab Sub Flow Pts='),
        ('hw_max', 'BC HTab HWMax='),
        ('tw_max', 'BC HTab TWMax='),
        ('max_flow', 'BC HTab MaxFlow='),
        ('use_user_curves', 'BC Use User HTab Curves='),
        ('user_free_flow_points', 'BC User HTab FreeFlow(D)='),
        ('user_submerged_curves', 'BC User HTab Sub Curve(D)='),
    )
    # Not a HEC-RAS key. Earlier ras-commander releases wrote the curve counts
    # into the user-entered-curve records with this third record and
    # ``BC Use User HTab Curves= -1``; HEC-RAS 7.0.2 rejects such plans.
    LEGACY_HTAB_RECORD = 'BC User HTab Pts/SubCrv(D)='
    _HTAB_COUNT_KEYS = ('free_flow_points', 'submerged_curves', 'points_per_curve',
                        'user_free_flow_points', 'user_submerged_curves')

    @staticmethod
    def _format_htab_value(key: str, value: Any) -> str:
        """Format one HTab record value the way HEC-RAS writes it."""
        if key in GeomBridge._HTAB_COUNT_KEYS:
            return f" {int(value)} "
        if key == 'use_user_curves':
            return str(int(value))
        value = float(value)
        if value == int(value):
            return str(int(value))
        return f"{value:.6f}".rstrip("0").rstrip(".")

    @staticmethod
    def _read_htab_records(lines: List[str], start_idx: int, end_idx: int) -> Dict[str, Any]:
        """Return ``{key: (line_index, value)}`` for the HTab records in a block."""
        found: Dict[str, Any] = {}
        integer_keys = GeomBridge._HTAB_COUNT_KEYS + ('use_user_curves', 'legacy_points_per_curve')
        prefixes = GeomBridge.HTAB_RECORDS + (
            ('legacy_points_per_curve', GeomBridge.LEGACY_HTAB_RECORD),
        )
        for i in range(start_idx, end_idx):
            line = lines[i]
            for key, prefix in prefixes:
                if line.startswith(prefix) and key not in found:
                    text = line[len(prefix):].strip()
                    try:
                        value = float(text) if text else None
                    except ValueError:
                        value = None
                    if value is not None and key in integer_keys:
                        value = int(value)
                    found[key] = (i, value)
                    break
        return found

    @staticmethod
    def _user_curve_has_rows(lines: List[str], record_idx: int, end_idx: int) -> bool:
        """True when a user-curve count record is followed by its data rows.

        A genuine user-entered curve's count is followed by fixed-width data
        rows, which carry no ``=`` key. A count followed directly by another
        record (or a blank line) has no curve data.
        """
        next_idx = record_idx + 1
        if next_idx >= end_idx:
            return False
        line = lines[next_idx]
        return bool(line.strip()) and "=" not in line

    @staticmethod
    def _block_has_user_curve_rows(lines: List[str], found: Dict[str, Any], end_idx: int) -> bool:
        """True when the free-flow or submerged user-curve record has data rows."""
        for key in ('user_free_flow_points', 'user_submerged_curves'):
            idx = found.get(key, (None, None))[0]
            if idx is not None and GeomBridge._user_curve_has_rows(lines, idx, end_idx):
                return True
        return False

    @staticmethod
    def _is_legacy_block(lines: List[str], found: Dict[str, Any], end_idx: int) -> bool:
        """Detect a block earlier ras-commander releases wrote, which is migrated.

        A block with user-curve data rows holds a genuine user-entered curve
        and is never migrated, even when it also carries a leftover non-native
        ``BC User HTab Pts/SubCrv(D)=`` record.
        """
        if GeomBridge._block_has_user_curve_rows(lines, found, end_idx):
            return False
        return (
            'legacy_points_per_curve' in found
            or GeomBridge._is_count_only_legacy_block(lines, found, end_idx)
        )

    @staticmethod
    def _is_count_only_legacy_block(lines: List[str], found: Dict[str, Any], end_idx: int) -> bool:
        """Detect the partial layout earlier releases wrote without ``Pts/SubCrv(D)``.

        ``BC Use User HTab Curves= -1`` with a positive
        ``BC User HTab FreeFlow(D)=`` count and no curve rows under it (nor
        under ``BC User HTab Sub Curve(D)=``) holds curve-point counts, not a
        user-entered curve. A block with curve rows is a genuine user curve.
        """
        if 'legacy_points_per_curve' in found:
            return False
        if found.get('use_user_curves', (None, None))[1] != -1:
            return False
        free_idx, free_count = found.get('user_free_flow_points', (None, None))
        if free_idx is None or not free_count or free_count <= 0:
            return False
        if GeomBridge._user_curve_has_rows(lines, free_idx, end_idx):
            return False
        sub_idx = found.get('user_submerged_curves', (None, None))[0]
        if sub_idx is not None and GeomBridge._user_curve_has_rows(lines, sub_idx, end_idx):
            return False
        return True

    @staticmethod
    def _apply_htab_records(lines: List[str],
                            struct_start_idx: int,
                            struct_end_idx: int,
                            values: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
        """Write structure HTab records into one structure block.

        Each record in ``values`` whose value is not None is replaced in place,
        or inserted at its native position. Records not named are preserved,
        as are user-entered rating curves. A block written by earlier
        ras-commander releases (curve counts stored in the user-curve records
        with the non-native ``BC User HTab Pts/SubCrv(D)``) is migrated: its
        counts move to the native records and user curves are switched off.

        Returns:
            (new_lines, summary) where summary has ``replaced``, ``inserted``,
            ``removed``, ``migrated_legacy`` and the written ``values``.

        Raises:
            ValueError: If user-entered curves would be enabled without a
                free-flow curve of at least two points (HEC-RAS rejects it).
        """
        lines = list(lines)
        values = {k: v for k, v in values.items() if v is not None}
        end_idx = struct_end_idx
        summary: Dict[str, Any] = {
            'replaced': 0, 'inserted': 0, 'removed': 0, 'migrated_legacy': False,
        }

        found = GeomBridge._read_htab_records(lines, struct_start_idx, end_idx)
        if GeomBridge._is_legacy_block(lines, found, end_idx):
            summary['migrated_legacy'] = True
            legacy_counts = {
                'free_flow_points': found.get('user_free_flow_points', (None, None))[1],
                'submerged_curves': found.get('user_submerged_curves', (None, None))[1],
                'points_per_curve': found.get('legacy_points_per_curve', (None, None))[1],
            }
            for key, value in legacy_counts.items():
                if value is not None:
                    values.setdefault(key, value)
            values.setdefault('use_user_curves', 0)
            values['user_free_flow_points'] = 0
            drop = sorted(
                idx for key, (idx, _) in found.items()
                if key in ('user_submerged_curves', 'legacy_points_per_curve')
            )
            for idx in reversed(drop):
                del lines[idx]
            end_idx -= len(drop)
            summary['removed'] = len(drop)
            logger.debug("Migrated legacy ras-commander HTab curve counts to native records")
            found = GeomBridge._read_htab_records(lines, struct_start_idx, end_idx)

        if 'use_user_curves' in values and 'user_free_flow_points' not in found:
            # HEC-RAS writes the user free-flow point count with the flag.
            values.setdefault('user_free_flow_points', 0)

        flag = values.get('use_user_curves', found.get('use_user_curves', (None, 0))[1])
        if flag == -1:
            free_idx, free_count = found.get('user_free_flow_points', (None, None))
            user_points = values.get('user_free_flow_points', free_count)
            # The declared count is not a curve: its data rows must exist too.
            has_rows = free_idx is not None and GeomBridge._user_curve_has_rows(
                lines, free_idx, end_idx
            )
            if user_points is None or user_points < 2 or not has_rows:
                raise ValueError(
                    "use_user_curves=-1 enables user-entered rating curves, but the "
                    "structure has no user free-flow curve of at least 2 points; "
                    "HEC-RAS rejects this plan. Curve-point counts are set with "
                    "free_flow_points, submerged_curves and points_per_curve and "
                    "do not need use_user_curves."
                )

        order = [key for key, _ in GeomBridge.HTAB_RECORDS]
        prefixes = dict(GeomBridge.HTAB_RECORDS)
        for key in order:
            if key not in values:
                continue
            line = f"{prefixes[key]}{GeomBridge._format_htab_value(key, values[key])}\n"
            if key in found:
                lines[found[key][0]] = line
                summary['replaced'] += 1
                continue
            rank = order.index(key)
            later = [found[k][0] for k in order[rank + 1:] if k in found]
            earlier = [found[k][0] for k in order[:rank] if k in found]
            if later:
                insert_idx = min(later)
            elif earlier:
                insert_idx = max(earlier) + 1
            else:
                design = next(
                    (i for i in range(struct_start_idx, end_idx)
                     if lines[i].startswith("BC Design=")),
                    None,
                )
                if design is not None:
                    insert_idx = design + 1
                else:
                    insert_idx = end_idx
                    while insert_idx > struct_start_idx + 1 and not lines[insert_idx - 1].strip():
                        insert_idx -= 1
            lines.insert(insert_idx, line)
            end_idx += 1
            summary['inserted'] += 1
            found = GeomBridge._read_htab_records(lines, struct_start_idx, end_idx)

        summary['values'] = values
        return lines, summary

    @staticmethod
    def _format_deck_block_lines(deck_df: pd.DataFrame,
                                 distance: float,
                                 width: float,
                                 weir_coefficient: float = 2.6,
                                 skew: float = 0.0,
                                 min_low_chord: Optional[float] = None,
                                 max_high_chord: Optional[float] = None,
                                 max_submergence: float = 0.95,
                                 is_ogee: int = 0,
                                 extra_parameters: Optional[List[Any]] = None) -> List[str]:
        """Format a complete Deck Dist Width WeirC block."""
        required = {'Location', 'Station', 'Elevation', 'LowChord'}
        if not required.issubset(deck_df.columns):
            raise ValueError("deck_df must contain Location, Station, Elevation, and LowChord columns")

        upstream = deck_df[deck_df['Location'].astype(str).str.lower().isin(['upstream', 'up', 'u'])]
        downstream = deck_df[deck_df['Location'].astype(str).str.lower().isin(['downstream', 'down', 'dn', 'd'])]

        if upstream.empty and downstream.empty:
            raise ValueError("deck_df must contain at least one upstream or downstream deck row")

        extras = extra_parameters if extra_parameters is not None else [0, 0, "", ""]
        params = [
            distance,
            width,
            weir_coefficient,
            skew,
            len(upstream),
            len(downstream),
            min_low_chord,
            max_high_chord,
            max_submergence,
            is_ogee,
            *extras
        ]

        block_lines = [
            "Deck Dist Width WeirC Skew NumUp NumDn MinLoCord MaxHiCord MaxSubmerge Is_Ogee\n",
            f"{','.join(GeomBridge._format_csv_value(value) for value in params)}\n",
        ]

        for face_df in (upstream, downstream):
            if face_df.empty:
                continue
            for column in ('Station', 'Elevation', 'LowChord'):
                block_lines.extend(
                    GeomBridge._format_fixed_width_values(face_df[column].tolist(), precision=2)
                )

        return block_lines

    @staticmethod
    @log_call
    def set_deck(geom_file: Union[str, Path],
                 river: str,
                 reach: str,
                 rs: str,
                 deck_df: pd.DataFrame,
                 distance: Optional[float] = None,
                 width: Optional[float] = None,
                 weir_coefficient: Optional[float] = None,
                 skew: Optional[float] = None,
                 min_low_chord: Optional[float] = None,
                 max_high_chord: Optional[float] = None,
                 max_submergence: Optional[float] = None,
                 is_ogee: Optional[int] = None,
                 bridge_flags: Optional[List[Any]] = None,
                 extra_parameters: Optional[List[Any]] = None,
                 create_backup: bool = True) -> Optional[Path]:
        """
        Create or replace bridge deck/roadway high chord and low chord geometry.

        If the bridge marker is missing but the river/reach/station exists, this
        method creates the ``Bridge Culvert-`` block at that station before
        writing the deck block.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if not isinstance(deck_df, pd.DataFrame):
            raise ValueError("deck_df must be a pandas DataFrame")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            lines, bridge_idx, _ = GeomBridge._ensure_bridge_block(
                lines, river, reach, str(rs), bridge_flags=bridge_flags
            )
            bridge_end_idx = GeomBridge._find_structure_end(lines, bridge_idx)
            deck_start, deck_end = GeomBridge._find_deck_block_range(lines, bridge_idx, bridge_end_idx)

            existing_parts = []
            if deck_start is not None and deck_start + 1 < bridge_end_idx:
                existing_parts = GeomBridge._parse_csv_values(lines[deck_start + 1])

            def existing_float(index: int, default: Optional[float] = None) -> Optional[float]:
                if len(existing_parts) <= index:
                    return default
                parsed = GeomBridge._parse_optional_float(existing_parts[index])
                return parsed if parsed is not None else default

            def existing_int(index: int, default: Optional[int] = None) -> Optional[int]:
                if len(existing_parts) <= index:
                    return default
                parsed = GeomBridge._parse_optional_int(existing_parts[index])
                return parsed if parsed is not None else default

            resolved_distance = distance if distance is not None else existing_float(0)
            resolved_width = width if width is not None else existing_float(1)
            if resolved_distance is None:
                raise ValueError("distance is required when creating a new deck block")
            if resolved_width is None:
                raise ValueError("width is required when creating a new deck block")

            if deck_start is None and min_low_chord is None and 'LowChord' in deck_df.columns:
                min_low_chord = float(deck_df['LowChord'].min())

            new_deck_lines = GeomBridge._format_deck_block_lines(
                deck_df=deck_df,
                distance=resolved_distance,
                width=resolved_width,
                weir_coefficient=weir_coefficient if weir_coefficient is not None else existing_float(2, 2.6),
                skew=skew if skew is not None else existing_float(3, 0.0),
                min_low_chord=min_low_chord if min_low_chord is not None else existing_float(6),
                max_high_chord=max_high_chord if max_high_chord is not None else existing_float(7),
                max_submergence=max_submergence if max_submergence is not None else existing_float(8, 0.95),
                is_ogee=is_ogee if is_ogee is not None else existing_int(9, 0),
                extra_parameters=extra_parameters if extra_parameters is not None else existing_parts[10:] if len(existing_parts) > 10 else None,
            )

            if deck_start is not None:
                lines[deck_start:deck_end] = new_deck_lines
            else:
                insert_idx = GeomBridge._insert_index_for_bridge_section(
                    lines, bridge_idx, bridge_end_idx, 'deck'
                )
                lines[insert_idx:insert_idx] = new_deck_lines

            GeomParser._stamp_structure_node(lines, bridge_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge deck: {str(e)}")
            raise IOError(f"Failed to write bridge deck: {str(e)}")

    @staticmethod
    def _normalize_pier_records(piers: Union[pd.DataFrame, List[Dict[str, Any]], None]) -> List[Dict[str, Any]]:
        """Normalize pier setter input into records with list-valued vectors."""
        if piers is None:
            return []
        if isinstance(piers, pd.DataFrame):
            df = piers.copy()
        elif isinstance(piers, (list, tuple)):
            df = pd.DataFrame(piers)
        else:
            raise ValueError("piers must be a pandas DataFrame, list of dicts, or None")

        if df.empty:
            return []

        records = []
        for _, row in df.iterrows():
            up_widths = GeomBridge._listify(row.get('UpstreamWidths'))
            up_elevs = GeomBridge._listify(row.get('UpstreamElevations'))
            dn_widths = GeomBridge._listify(row.get('DownstreamWidths'))
            dn_elevs = GeomBridge._listify(row.get('DownstreamElevations'))

            if len(up_widths) != len(up_elevs):
                raise ValueError("UpstreamWidths and UpstreamElevations must have the same length")
            if len(dn_widths) != len(dn_elevs):
                raise ValueError("DownstreamWidths and DownstreamElevations must have the same length")
            if up_widths and GeomBridge._is_missing(row.get('UpstreamStation')):
                raise ValueError("UpstreamStation is required for upstream pier points")
            if dn_widths and GeomBridge._is_missing(row.get('DownstreamStation')):
                raise ValueError("DownstreamStation is required for downstream pier points")

            records.append({
                'Skew': row.get('Skew'),
                'UpstreamStation': row.get('UpstreamStation'),
                'DownstreamStation': row.get('DownstreamStation'),
                'UpstreamWidths': up_widths,
                'UpstreamElevations': up_elevs,
                'DownstreamWidths': dn_widths,
                'DownstreamElevations': dn_elevs,
                'ExtraParameters': GeomBridge._listify(row.get('ExtraParameters')) or [0, 0, 0, "", ""],
            })

        return records

    @staticmethod
    def _format_pier_block_lines(pier_records: List[Dict[str, Any]]) -> List[str]:
        """Format pier records as HEC-RAS bridge pier blocks."""
        block_lines = []
        for record in pier_records:
            up_widths = record['UpstreamWidths']
            up_elevs = record['UpstreamElevations']
            dn_widths = record['DownstreamWidths']
            dn_elevs = record['DownstreamElevations']
            header_values = [
                record.get('Skew'),
                record.get('UpstreamStation'),
                len(up_widths),
                record.get('DownstreamStation'),
                len(dn_widths),
                *record.get('ExtraParameters', [0, 0, 0, "", ""]),
            ]
            block_lines.append(GeomBridge._format_csv_line(
                "Pier Skew, UpSta & Num, DnSta & Num", header_values
            ))

            for values in (up_widths, up_elevs, dn_widths, dn_elevs):
                if values:
                    block_lines.extend(GeomBridge._format_fixed_width_values(values, precision=2))

        return block_lines

    @staticmethod
    @log_call
    def set_piers(geom_file: Union[str, Path],
                  river: str,
                  reach: str,
                  rs: str,
                  piers: Union[pd.DataFrame, List[Dict[str, Any]], None],
                  create_backup: bool = True) -> Optional[Path]:
        """Create, replace, or remove bridge pier blocks."""
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            pier_records = GeomBridge._normalize_pier_records(piers)
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            ranges = GeomBridge._find_pier_block_ranges(lines, bridge_idx, bridge_end_idx)
            lines = GeomBridge._remove_ranges(lines, ranges)

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            new_lines = GeomBridge._format_pier_block_lines(pier_records)
            if new_lines:
                insert_idx = GeomBridge._insert_index_for_bridge_section(
                    lines, bridge_idx, bridge_end_idx, 'piers'
                )
                lines[insert_idx:insert_idx] = new_lines

            GeomParser._stamp_structure_node(lines, bridge_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge piers: {str(e)}")
            raise IOError(f"Failed to write bridge piers: {str(e)}")

    @staticmethod
    def _normalize_abutment_records(abutments: Union[pd.DataFrame, List[Dict[str, Any]], None]) -> List[Dict[str, Any]]:
        """Normalize abutment setter input into one record per abutment block."""
        if abutments is None:
            return []
        if isinstance(abutments, pd.DataFrame):
            df = abutments.copy()
        elif isinstance(abutments, (list, tuple)):
            df = pd.DataFrame(abutments)
        else:
            raise ValueError("abutments must be a pandas DataFrame, list of dicts, or None")

        if df.empty:
            return []

        if {'Location', 'Station', 'Parameter'}.issubset(df.columns):
            if 'AbutmentIndex' not in df.columns:
                df['AbutmentIndex'] = 1
            records = []
            for _, group in df.groupby('AbutmentIndex', sort=True):
                upstream = group[group['Location'].astype(str).str.lower().isin(['upstream', 'up', 'u'])]
                downstream = group[group['Location'].astype(str).str.lower().isin(['downstream', 'down', 'dn', 'd'])]
                records.append({
                    'Skew': group['Skew'].dropna().iloc[0] if 'Skew' in group.columns and not group['Skew'].dropna().empty else None,
                    'UpstreamStations': upstream['Station'].tolist(),
                    'UpstreamParameters': upstream['Parameter'].tolist(),
                    'DownstreamStations': downstream['Station'].tolist(),
                    'DownstreamParameters': downstream['Parameter'].tolist(),
                })
            return records

        records = []
        for _, row in df.iterrows():
            up_stations = GeomBridge._listify(row.get('UpstreamStations'))
            up_params = GeomBridge._listify(row.get('UpstreamParameters'))
            dn_stations = GeomBridge._listify(row.get('DownstreamStations'))
            dn_params = GeomBridge._listify(row.get('DownstreamParameters'))

            if len(up_stations) != len(up_params):
                raise ValueError("UpstreamStations and UpstreamParameters must have the same length")
            if len(dn_stations) != len(dn_params):
                raise ValueError("DownstreamStations and DownstreamParameters must have the same length")

            records.append({
                'Skew': row.get('Skew'),
                'UpstreamStations': up_stations,
                'UpstreamParameters': up_params,
                'DownstreamStations': dn_stations,
                'DownstreamParameters': dn_params,
            })

        return records

    @staticmethod
    def _format_abutment_block_lines(abutment_records: List[Dict[str, Any]]) -> List[str]:
        """Format abutment records as HEC-RAS abutment blocks."""
        block_lines = []
        for record in abutment_records:
            up_stations = record['UpstreamStations']
            up_params = record['UpstreamParameters']
            dn_stations = record['DownstreamStations']
            dn_params = record['DownstreamParameters']
            block_lines.append(GeomBridge._format_csv_line(
                "Abutment Skew #Up #Dn",
                [record.get('Skew'), len(up_stations), len(dn_stations)]
            ))

            for values in (up_stations, up_params, dn_stations, dn_params):
                if values:
                    block_lines.extend(GeomBridge._format_fixed_width_values(values, precision=2))

        return block_lines

    @staticmethod
    @log_call
    def set_abutments(geom_file: Union[str, Path],
                      river: str,
                      reach: str,
                      rs: str,
                      abutments: Union[pd.DataFrame, List[Dict[str, Any]], None],
                      create_backup: bool = True) -> Optional[Path]:
        """Create, replace, or remove bridge abutment blocks."""
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            abutment_records = GeomBridge._normalize_abutment_records(abutments)
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            ranges = GeomBridge._find_abutment_block_ranges(lines, bridge_idx, bridge_end_idx)
            lines = GeomBridge._remove_ranges(lines, ranges)

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            new_lines = GeomBridge._format_abutment_block_lines(abutment_records)
            if new_lines:
                insert_idx = GeomBridge._insert_index_for_bridge_section(
                    lines, bridge_idx, bridge_end_idx, 'abutments'
                )
                lines[insert_idx:insert_idx] = new_lines

            GeomParser._stamp_structure_node(lines, bridge_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge abutments: {str(e)}")
            raise IOError(f"Failed to write bridge abutments: {str(e)}")

    @staticmethod
    def _format_approach_section_lines(approach_df: Optional[pd.DataFrame],
                                       upstream_banks: Optional[List[float]] = None,
                                       downstream_banks: Optional[List[float]] = None) -> List[str]:
        """Format embedded BR U/BR D approach section lines."""
        block_lines = []
        if approach_df is None:
            approach_df = pd.DataFrame()
        if not isinstance(approach_df, pd.DataFrame):
            raise ValueError("approach_df must be a pandas DataFrame or None")

        for location, prefix, banks in (
            ('upstream', 'BR U', upstream_banks),
            ('downstream', 'BR D', downstream_banks),
        ):
            loc_df = approach_df[
                approach_df.get('Location', pd.Series(dtype=object)).astype(str).str.lower().isin(
                    [location, location[:2], location[0]]
                )
            ] if not approach_df.empty and 'Location' in approach_df.columns else pd.DataFrame()

            if not loc_df.empty:
                se_df = loc_df[
                    loc_df.get('DataType', pd.Series(dtype=object)).astype(str).str.lower().eq('station_elevation')
                ] if 'DataType' in loc_df.columns else loc_df
                if not se_df.empty:
                    if not {'Station', 'Elevation'}.issubset(se_df.columns):
                        raise ValueError("station_elevation approach rows require Station and Elevation columns")
                    values = []
                    for _, row in se_df.iterrows():
                        values.extend([row['Station'], row['Elevation']])
                    block_lines.append(f"{prefix} #Sta/Elev= {len(se_df)}\n")
                    block_lines.extend(GeomBridge._format_fixed_width_values(values, precision=2))

                mann_df = loc_df[
                    loc_df.get('DataType', pd.Series(dtype=object)).astype(str).str.lower().eq('mannings_n')
                ] if 'DataType' in loc_df.columns else pd.DataFrame()
                if not mann_df.empty:
                    if 'N_Value' in mann_df.columns:
                        n_col = 'N_Value'
                    elif 'n_value' in mann_df.columns:
                        n_col = 'n_value'
                    else:
                        raise ValueError("mannings_n approach rows require Station and N_Value columns")
                    if 'Station' not in mann_df.columns:
                        raise ValueError("mannings_n approach rows require Station and N_Value columns")

                    values = []
                    for _, row in mann_df.iterrows():
                        # HEC-RAS reads (station, n) pairs here, not the
                        # (station, n, 0) triplets used by cross sections.
                        values.extend([row['Station'], row[n_col]])
                    block_lines.append(f"{prefix} #Mann= {len(mann_df)} , 0 , 0\n")
                    block_lines.extend(GeomBridge._format_fixed_width_values(values, precision=3))

                bank_df = loc_df[
                    loc_df.get('DataType', pd.Series(dtype=object)).astype(str).str.lower().eq('banks')
                ] if 'DataType' in loc_df.columns else pd.DataFrame()
                if banks is None and not bank_df.empty:
                    first = bank_df.iloc[0]
                    if 'LeftBank' in bank_df.columns and 'RightBank' in bank_df.columns:
                        banks = [first['LeftBank'], first['RightBank']]

            if banks is not None:
                if len(banks) != 2:
                    raise ValueError("Approach banks must contain [left_bank, right_bank]")
                block_lines.append(GeomBridge._format_csv_line(f"{prefix} Banks", list(banks)))

        return block_lines

    @staticmethod
    @log_call
    def set_approach_sections(geom_file: Union[str, Path],
                              river: str,
                              reach: str,
                              rs: str,
                              approach_df: Optional[pd.DataFrame] = None,
                              upstream_banks: Optional[List[float]] = None,
                              downstream_banks: Optional[List[float]] = None,
                              create_backup: bool = True) -> Optional[Path]:
        """Create, replace, or remove embedded BR U/BR D approach section blocks."""
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        try:
            new_lines = GeomBridge._format_approach_section_lines(
                approach_df,
                upstream_banks=upstream_banks,
                downstream_banks=downstream_banks,
            )
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            ranges = GeomBridge._find_approach_block_ranges(lines, bridge_idx, bridge_end_idx)
            lines = GeomBridge._remove_ranges(lines, ranges)

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            if new_lines:
                insert_idx = GeomBridge._insert_index_for_bridge_section(
                    lines, bridge_idx, bridge_end_idx, 'approach'
                )
                lines[insert_idx:insert_idx] = new_lines

            GeomParser._stamp_structure_node(lines, bridge_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge approach sections: {str(e)}")
            raise IOError(f"Failed to write bridge approach sections: {str(e)}")

    @staticmethod
    def _prepare_coefficient_values(existing: Optional[List[Any]], provided: Any) -> Optional[List[Any]]:
        """Prepare a full coefficient vector from full or sparse user input."""
        if provided is None:
            return existing

        if isinstance(provided, pd.DataFrame):
            if not {'Index', 'Value'}.issubset(provided.columns):
                raise ValueError("Coefficient DataFrame input requires Index and Value columns")
            provided = dict(zip(provided['Index'], provided['Value']))

        if isinstance(provided, dict):
            values = list(existing or [])
            if provided:
                max_idx = max(int(idx) for idx in provided)
                while len(values) <= max_idx:
                    values.append("")
                for idx, value in provided.items():
                    values[int(idx)] = value
            return values

        if isinstance(provided, (list, tuple, np.ndarray, pd.Series)):
            values = list(provided)
            return values if values else None

        return [provided]

    @staticmethod
    @log_call
    def set_coefficients(geom_file: Union[str, Path],
                         river: str,
                         reach: str,
                         rs: str,
                         br_coef: Any = None,
                         wspro: Any = None,
                         bc_design: Any = None,
                         create_backup: bool = True) -> Optional[Path]:
        """
        Create or replace bridge coefficient lines.

        ``br_coef``, ``wspro``, and ``bc_design`` accept full lists or sparse
        ``{index: value}`` dictionaries. Sparse updates are merged into the
        existing line before writing.
        """
        geom_file = Path(geom_file)
        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")
        if br_coef is None and wspro is None and bc_design is None:
            raise ValueError("At least one of br_coef, wspro, or bc_design must be provided")

        try:
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))
            existing = {'br_coef': None, 'wspro': None, 'bc_design': None}
            coefficient_ranges = []

            for idx in range(bridge_idx, bridge_end_idx):
                if lines[idx].startswith("BR Coef="):
                    existing['br_coef'] = GeomBridge._parse_csv_values(lines[idx])
                    coefficient_ranges.append((idx, idx + 1))
                elif lines[idx].startswith("WSPro="):
                    existing['wspro'] = GeomBridge._parse_csv_values(lines[idx])
                    coefficient_ranges.append((idx, idx + 1))
                elif lines[idx].startswith("BC Design="):
                    existing['bc_design'] = GeomBridge._parse_csv_values(lines[idx])
                    coefficient_ranges.append((idx, idx + 1))

            final_values = {
                'BR Coef': GeomBridge._prepare_coefficient_values(existing['br_coef'], br_coef),
                'WSPro': GeomBridge._prepare_coefficient_values(existing['wspro'], wspro),
                'BC Design': GeomBridge._prepare_coefficient_values(existing['bc_design'], bc_design),
            }

            lines = GeomBridge._remove_ranges(lines, coefficient_ranges)
            bridge_idx, bridge_end_idx = GeomBridge._get_bridge_range(lines, river, reach, str(rs))

            new_lines = [
                GeomBridge._format_csv_line(keyword, values)
                for keyword, values in final_values.items()
                if values is not None
            ]

            if new_lines:
                insert_idx = GeomBridge._insert_index_for_bridge_section(
                    lines, bridge_idx, bridge_end_idx, 'coefficients'
                )
                lines[insert_idx:insert_idx] = new_lines

            GeomParser._stamp_structure_node(lines, bridge_idx)
            return GeomParser.safe_write_geometry(geom_file, lines, create_backup=create_backup)

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing bridge coefficients: {str(e)}")
            raise IOError(f"Failed to write bridge coefficients: {str(e)}")

    @staticmethod
    @log_call
    def set_htab(geom_file: Union[str, Path],
                 river: str,
                 reach: str,
                 rs: str,
                 hw_max: Optional[float] = None,
                 tw_max: Optional[float] = None,
                 max_flow: Optional[float] = None,
                 use_user_curves: Optional[int] = None,
                 free_flow_points: Optional[int] = None,
                 submerged_curves: Optional[int] = None,
                 points_per_curve: Optional[int] = None,
                 validate: bool = True) -> Dict[str, Any]:
        """
        Set structure HTAB parameters in geometry file.

        Modifies the geometry file in-place, inserting or replacing HTAB parameter
        lines for a bridge, culvert, or inline weir structure. Creates a .bak backup
        automatically before modification.

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station of structure (as string)
            hw_max: Maximum headwater elevation
            tw_max: Maximum tailwater elevation (optional)
            max_flow: Maximum flow through structure
            use_user_curves: HEC-RAS ``BC Use User HTab Curves`` flag, which
                switches user-entered rating curves on (-1) or off (0). None
                (default) leaves it unchanged. Curve-point counts do not need
                it. -1 requires a user free-flow curve of at least two points
                already in the geometry; otherwise ValueError, because HEC-RAS
                rejects the plan.
            free_flow_points: Number of points on free flow curve
                (``BC HTab FreeFlow Pts``; optimal 100)
            submerged_curves: Number of submerged rating curves
                (``BC HTab Sub Flow Curves``; optimal 60)
            points_per_curve: Points per submerged curve
                (``BC HTab Sub Flow Pts``; optimal 50)
            validate: If True, validate parameters before writing (default: True)

        Returns:
            dict: Parameters that were written, with keys:
                - 'hw_max', 'tw_max', 'max_flow': Elevation/flow values (or None)
                - 'use_user_curves', 'free_flow_points', etc.: Curve settings
                - 'lines_replaced': Number of existing HTAB lines replaced
                - 'lines_inserted': Number of new HTAB lines inserted
                - 'backup_path': Path to backup file

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            ValueError: If structure not found or validation fails
            IOError: If file write fails

        Notes:
            - Only specified (non-None) parameters are written. Each record is
              replaced in place or inserted in HEC-RAS's record order; records
              not specified (including user-entered curves) are kept.
            - Blocks written by earlier releases, which stored the curve counts
              in the user-curve records with ``BC Use User HTab Curves= -1``,
              are migrated to the native count records with user curves off.
            - Works for bridges, culverts, inline weirs (all use same HTAB format)
            - Automatically creates .bak backup before modification
            - If write fails, attempts to restore from backup

        Example:
            >>> GeomBridge.set_htab(
            ...     "model.g01", "River", "Reach", "5280",
            ...     hw_max=620.0, max_flow=75000.0,
            ...     free_flow_points=100, submerged_curves=60,
            ...     points_per_curve=50
            ... )

        See Also:
            - get_htab(): Read structure HTAB parameters as DataFrame
            - get_htab_dict(): Read structure HTAB parameters as dict
            - GeomHtabUtils.calculate_optimal_structure_htab(): Calculate optimal values
            - GeomHtabUtils.validate_structure_htab_params(): Validate parameters
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Check that at least one parameter is specified
        if all(p is None for p in [hw_max, tw_max, max_flow, free_flow_points,
                                    submerged_curves, points_per_curve,
                                    use_user_curves]):
            raise ValueError(
                "At least one HTAB parameter must be specified. "
                "Provide hw_max, tw_max, max_flow, or curve point counts."
            )
        if use_user_curves is not None and use_user_curves not in (0, -1):
            raise ValueError("use_user_curves must be -1, 0, or None")

        # Validate parameters if requested
        if validate:
            # Get current HTAB to use as expected values for validation
            current_htab = GeomBridge.get_htab_dict(geom_file, river, reach, rs)

            # Build params dict for validation. Values not supplied keep the
            # geometry's current ones, so a flag-only or count-only update is
            # never reported as missing HTAB limits.
            supplied = {
                'hw_max': hw_max,
                'max_flow': max_flow,
                'free_flow_points': free_flow_points,
                'submerged_curves': submerged_curves,
                'points_per_curve': points_per_curve
            }
            params_to_validate = {
                key: value if value is not None else current_htab.get(key)
                for key, value in supplied.items()
            }

            # Only validate if we have expected values
            if current_htab.get('invert') is not None:
                from .GeomHtabUtils import GeomHtabUtils

                # Use current or provided values for validation
                expected_hw = hw_max if hw_max is not None else (current_htab.get('hw_max') or 0)
                expected_flow = max_flow if max_flow is not None else (current_htab.get('max_flow') or 0)

                if expected_hw > 0 or expected_flow > 0:
                    errors, warnings = GeomHtabUtils.validate_structure_htab_params(
                        params_to_validate,
                        struct_invert=current_htab['invert'],
                        max_expected_hw=expected_hw,
                        max_expected_flow=expected_flow
                    )

                    if errors:
                        error_msg = "; ".join(errors)
                        raise ValueError(f"HTAB parameter validation failed: {error_msg}")

                    if warnings:
                        for warning in warnings:
                            logger.warning(f"HTAB validation warning: {warning}")

        backup_path = None
        try:
            # Create backup
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

            # Read file
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find structure
            structure = GeomBridge._find_structure(lines, river, reach, rs)
            if structure is None:
                raise ValueError(f"Structure not found: {river}/{reach}/RS {rs}")
            struct_idx = structure['marker_idx']

            # Find structure end
            struct_end_idx = GeomBridge._find_structure_end(lines, struct_idx)

            lines, summary = GeomBridge._apply_htab_records(
                lines,
                struct_idx,
                struct_end_idx,
                {
                    'hw_max': hw_max,
                    'tw_max': tw_max,
                    'max_flow': max_flow,
                    'use_user_curves': use_user_curves,
                    'free_flow_points': free_flow_points,
                    'submerged_curves': submerged_curves,
                    'points_per_curve': points_per_curve,
                },
            )
            lines_replaced = summary['replaced']
            lines_inserted = summary['inserted']
            written = summary['values']
            logger.debug(
                f"HTAB records: {lines_replaced} replaced, {lines_inserted} inserted, "
                f"{summary['removed']} legacy removed"
            )

            GeomParser._stamp_structure_node(lines, struct_idx)
            _write_ras_text(geom_file, "".join(lines), encoding="utf-8")

            logger.debug(f"Successfully wrote HTAB parameters for {river}/{reach}/RS {rs}")

            # Return summary of what was written
            result = {
                'hw_max': hw_max,
                'tw_max': tw_max,
                'max_flow': max_flow,
                'use_user_curves': written.get('use_user_curves'),
                'free_flow_points': written.get('free_flow_points'),
                'submerged_curves': written.get('submerged_curves'),
                'points_per_curve': written.get('points_per_curve'),
                'migrated_legacy_records': summary['migrated_legacy'],
                'lines_replaced': lines_replaced,
                'lines_inserted': lines_inserted,
                'backup_path': str(backup_path)
            }

            return result

        except FileNotFoundError:
            raise
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error writing HTAB parameters: {str(e)}")
            # Attempt to restore from backup if write failed
            if backup_path and backup_path.exists():
                logger.warning("Restoring HTAB parameters from backup")
                logger.debug(f"Backup path: {backup_path}")
                import shutil
                shutil.copy2(backup_path, geom_file)
            raise IOError(f"Failed to write HTAB parameters: {str(e)}")

    @staticmethod
    def _find_all_structures(lines: List[str]) -> List[Dict[str, Any]]:
        """
        Find all bridge/culvert structures and inline weirs in geometry file.

        Parameters:
            lines: List of file lines

        Returns:
            List of dicts with keys:
                - 'type': 'bridge' or 'inline_weir'
                - 'river': River name
                - 'reach': Reach name
                - 'rs': River station
                - 'start_idx': Line index where structure block starts
                - 'marker_idx': Line index of Bridge Culvert- or IW Pilot Flow= marker
        """
        structures = []
        current_river = None
        current_reach = None
        last_rs = None
        last_type_idx = None

        for i, line in enumerate(lines):
            # Track current river/reach
            if line.startswith("River Reach="):
                values = GeomParser.extract_comma_list(line, "River Reach")
                if len(values) >= 2:
                    current_river = values[0]
                    current_reach = values[1]

            # Track RS and structure type
            elif line.startswith("Type RM Length L Ch R ="):
                value_str = GeomParser.extract_keyword_value(line, "Type RM Length L Ch R")
                values = [v.strip() for v in value_str.split(',')]
                if len(values) > 1:
                    last_rs = values[1]
                    last_type_idx = i

            # Found bridge/culvert structure
            elif line.startswith("Bridge Culvert-"):
                if current_river and current_reach and last_rs:
                    structures.append({
                        'type': 'bridge',
                        'river': current_river,
                        'reach': current_reach,
                        'rs': last_rs,
                        'start_idx': last_type_idx,
                        'marker_idx': i
                    })
                    logger.debug(
                        f"Found bridge/culvert: {current_river}/{current_reach}/RS {last_rs} at line {i}"
                    )

            # Found inline weir
            elif line.startswith("IW Pilot Flow="):
                if current_river and current_reach and last_rs:
                    structures.append({
                        'type': 'inline_weir',
                        'river': current_river,
                        'reach': current_reach,
                        'rs': last_rs,
                        'start_idx': last_type_idx,
                        'marker_idx': i
                    })
                    logger.debug(
                        f"Found inline weir: {current_river}/{current_reach}/RS {last_rs} at line {i}"
                    )

        return structures

    @staticmethod
    def _get_existing_htab_values(lines: List[str], struct_start_idx: int, struct_end_idx: int) -> Dict[str, Any]:
        """
        Extract existing HTAB values from a structure block.

        Parameters:
            lines: File lines
            struct_start_idx: Index where structure starts
            struct_end_idx: Index where structure ends (exclusive)

        Returns:
            dict with existing values: hw_max, tw_max, max_flow (may be None if not present)
        """
        existing = {
            'hw_max': None,
            'tw_max': None,
            'max_flow': None
        }

        for i in range(struct_start_idx, struct_end_idx):
            line = lines[i]

            if line.startswith("BC HTab HWMax="):
                val = GeomParser.extract_keyword_value(line, "BC HTab HWMax")
                if val:
                    try:
                        existing['hw_max'] = float(val)
                    except ValueError:
                        pass

            elif line.startswith("BC HTab TWMax="):
                val = GeomParser.extract_keyword_value(line, "BC HTab TWMax")
                if val:
                    try:
                        existing['tw_max'] = float(val)
                    except ValueError:
                        pass

            elif line.startswith("BC HTab MaxFlow="):
                val = GeomParser.extract_keyword_value(line, "BC HTab MaxFlow")
                if val:
                    try:
                        existing['max_flow'] = float(val)
                    except ValueError:
                        pass

        return existing

    @staticmethod
    @log_call
    def set_all_structures_htab(geom_file: Union[str, Path],
                                 hw_max_multiplier: Optional[float] = None,
                                 max_flow_multiplier: Optional[float] = None,
                                 free_flow_points: int = 100,
                                 submerged_curves: int = 60,
                                 points_per_curve: int = 50,
                                 create_backup: bool = True) -> Dict[str, Any]:
        """
        Set HTAB parameters for ALL structures (bridges, culverts, inline weirs) in geometry file.

        This method processes all hydraulic structures in a single file read/write cycle
        for efficiency. It can apply multipliers to existing HWMax/MaxFlow values and
        always sets curve point counts to the specified values for optimal resolution.

        Parameters:
            geom_file: Path to geometry file (.g##)
            hw_max_multiplier: Optional multiplier for existing HWMax values.
                              If provided, new_hw_max = existing_hw_max * multiplier.
                              If None, HWMax is not modified (existing value kept).
            max_flow_multiplier: Optional multiplier for existing MaxFlow values.
                                If provided, new_max_flow = existing_max_flow * multiplier.
                                If None, MaxFlow is not modified (existing value kept).
            free_flow_points: Number of points on free flow curve (default 100, optimal 100).
                             Applied to all structures.
            submerged_curves: Number of submerged rating curves (default 60, optimal 60).
                             Applied to all structures.
            points_per_curve: Points per submerged curve (default 50, optimal 50).
                             Applied to all structures.
            create_backup: If True (default), create .bak backup before modification.

        Returns:
            dict: Summary of modifications with keys:
                - 'bridges': Number of bridge/culvert structures modified
                - 'inline_weirs': Number of inline weirs modified
                - 'total': Total structures modified
                - 'structures_detail': List of dicts with per-structure details
                - 'backup': Path to backup file (or None if create_backup=False)

        Raises:
            FileNotFoundError: If geometry file doesn't exist
            IOError: If file write fails

        Notes:
            - If multipliers are provided, existing HTAB values are scaled
            - If multipliers are None, only curve point counts are updated
            - Structures without existing HTAB lines get new lines inserted
            - Structures with existing HTAB lines have values replaced
            - Uses single file read/write cycle for efficiency (faster than calling
                set_htab() for each structure individually)

        Example:
            >>> # Double existing HWMax/MaxFlow values and set optimal curve points
            >>> result = GeomBridge.set_all_structures_htab(
            ...     "model.g01",
            ...     hw_max_multiplier=2.0,
            ...     max_flow_multiplier=2.0,
            ...     free_flow_points=100,
            ...     submerged_curves=60,
            ...     points_per_curve=50
            ... )
            >>> print(f"Modified {result['total']} structures")
            >>> print(f"Bridges: {result['bridges']}, Inline weirs: {result['inline_weirs']}")

            >>> # Update curve points only (don't change HWMax/MaxFlow)
            >>> result = GeomBridge.set_all_structures_htab(
            ...     "model.g01",
            ...     free_flow_points=100,
            ...     submerged_curves=60,
            ...     points_per_curve=50
            ... )

        See Also:
            - set_htab(): Set HTAB for single structure
            - get_bridges(): List all bridges in file
            - GeomInlineWeir.get_weirs(): List all inline weirs in file
        """
        geom_file = Path(geom_file)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        # Validate curve point counts (clamp to valid ranges using GeomHtabUtils constants)
        from .GeomHtabUtils import GeomHtabUtils
        free_flow_points = max(GeomHtabUtils.MIN_FREE_FLOW_POINTS, min(free_flow_points, GeomHtabUtils.MAX_FREE_FLOW_POINTS))
        submerged_curves = max(GeomHtabUtils.MIN_SUBMERGED_CURVES, min(submerged_curves, GeomHtabUtils.MAX_SUBMERGED_CURVES))
        points_per_curve = max(GeomHtabUtils.MIN_POINTS_PER_CURVE, min(points_per_curve, GeomHtabUtils.MAX_POINTS_PER_CURVE))

        backup_path = None
        try:
            # Create backup if requested
            if create_backup:
                backup_path = GeomParser.create_backup(geom_file)
                logger.debug(f"Created backup: {backup_path}")

            # Read file once
            with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.readlines()

            # Find all structures
            structures = GeomBridge._find_all_structures(lines)

            if not structures:
                logger.debug(f"No structures found in {geom_file.name}")
                return {
                    'bridges': 0,
                    'inline_weirs': 0,
                    'total': 0,
                    'structures_detail': [],
                    'backup': str(backup_path) if backup_path else None
                }

            logger.debug(f"Found {len(structures)} structures in {geom_file.name}")

            # Process structures in reverse order to preserve line indices
            # (modifications at higher indices don't affect lower indices)
            structures_sorted = sorted(structures, key=lambda s: s['marker_idx'], reverse=True)

            structures_detail = []
            bridges_modified = 0
            inline_weirs_modified = 0

            for struct in structures_sorted:
                struct_type = struct['type']
                river = struct['river']
                reach = struct['reach']
                rs = struct['rs']
                marker_idx = struct['marker_idx']

                # Find structure end
                struct_end_idx = GeomBridge._find_structure_end(lines, marker_idx)

                # Get existing HTAB values
                existing = GeomBridge._get_existing_htab_values(lines, marker_idx, struct_end_idx)

                # Calculate new values based on multipliers
                new_hw_max = None
                new_max_flow = None

                if hw_max_multiplier is not None and existing['hw_max'] is not None:
                    new_hw_max = existing['hw_max'] * hw_max_multiplier
                elif existing['hw_max'] is not None:
                    # Keep existing value if no multiplier
                    new_hw_max = existing['hw_max']

                if max_flow_multiplier is not None and existing['max_flow'] is not None:
                    new_max_flow = existing['max_flow'] * max_flow_multiplier
                elif existing['max_flow'] is not None:
                    # Keep existing value if no multiplier
                    new_max_flow = existing['max_flow']

                # Keep existing tw_max if present
                new_tw_max = existing['tw_max']

                had_htab = bool(GeomBridge._read_htab_records(lines, marker_idx, struct_end_idx))
                lines, summary = GeomBridge._apply_htab_records(
                    lines,
                    marker_idx,
                    struct_end_idx,
                    {
                        'hw_max': new_hw_max,
                        'tw_max': new_tw_max,
                        'max_flow': new_max_flow,
                        'free_flow_points': free_flow_points,
                        'submerged_curves': submerged_curves,
                        'points_per_curve': points_per_curve,
                    },
                )

                # Track what changed
                detail = {
                    'type': struct_type,
                    'river': river,
                    'reach': reach,
                    'rs': rs,
                    'existing_hw_max': existing['hw_max'],
                    'existing_max_flow': existing['max_flow'],
                    'new_hw_max': new_hw_max,
                    'new_max_flow': new_max_flow,
                    'free_flow_points': free_flow_points,
                    'submerged_curves': submerged_curves,
                    'points_per_curve': points_per_curve
                }

                detail['action'] = 'replaced' if had_htab else 'inserted'
                detail['migrated_legacy_records'] = summary['migrated_legacy']

                GeomParser._stamp_structure_node(lines, marker_idx)
                structures_detail.append(detail)

                if struct_type == 'bridge':
                    bridges_modified += 1
                else:
                    inline_weirs_modified += 1

                logger.debug(
                    f"{detail['action'].capitalize()} HTAB for {struct_type} "
                    f"{river}/{reach}/RS {rs}: HWMax={new_hw_max}, MaxFlow={new_max_flow}"
                )

            # Write modified file once
            _write_ras_text(geom_file, "".join(lines), encoding="utf-8")

            total_modified = bridges_modified + inline_weirs_modified
            logger.debug(
                f"Successfully modified HTAB for {total_modified} structures "
                f"({bridges_modified} bridges/culverts, {inline_weirs_modified} inline weirs)"
            )

            result = {
                'bridges': bridges_modified,
                'inline_weirs': inline_weirs_modified,
                'total': total_modified,
                'structures_detail': structures_detail,
                'backup': str(backup_path) if backup_path else None
            }

            return result

        except FileNotFoundError:
            raise
        except Exception as e:
            logger.error(f"Error in set_all_structures_htab: {str(e)}")
            # Attempt to restore from backup if write failed
            if backup_path and backup_path.exists():
                logger.warning("Restoring structure HTAB parameters from backup")
                logger.debug(f"Backup path: {backup_path}")
                import shutil
                shutil.copy2(backup_path, geom_file)
            raise IOError(f"Failed to modify structure HTAB parameters: {str(e)}")

    @staticmethod
    @log_call
    def optimize_htab_from_results(
        geom_file: Union[str, Path],
        river: str,
        reach: str,
        rs: str,
        hdf_results_path: Union[str, Path],
        hw_safety_factor: float = 2.0,
        flow_safety_factor: float = 2.0,
        tw_safety_factor: float = 2.0,
        free_flow_points: int = 100,
        submerged_curves: int = 60,
        points_per_curve: int = 50,
        validate: bool = True,
        ras_object=None
    ) -> Dict[str, Any]:
        """
        Optimize structure HTAB parameters based on existing HDF results.

        This method extracts maximum headwater, tailwater, and flow values from
        a completed HEC-RAS simulation, applies safety factors, and writes
        optimal HTAB parameters to the geometry file.

        Algorithm:
            1. Extract max headwater from HDF results at structure location
            2. Extract max tailwater from HDF results at structure location
            3. Extract max flow from HDF results at structure location
            4. Get structure invert from deck geometry
            5. Calculate optimal values using GeomHtabUtils.calculate_optimal_structure_htab():
               - hw_max = invert + (max_hw - invert) * hw_safety_factor
               - tw_max = invert + (max_tw - invert) * tw_safety_factor
               - max_flow = max_flow * flow_safety_factor
            6. Set all curve point counts to optimal for best resolution
            7. Write parameters to geometry file

        Parameters:
            geom_file: Path to geometry file (.g##)
            river: River name (case-sensitive)
            reach: Reach name (case-sensitive)
            rs: River station of structure (as string)
            hdf_results_path: Path to plan HDF file with results
            hw_safety_factor: Multiplier for headwater range above invert (default 2.0 = 100%)
                             Safety is applied to range, not absolute value.
            flow_safety_factor: Multiplier for maximum flow (default 2.0 = 100%)
            tw_safety_factor: Multiplier for tailwater range above invert (default 2.0 = 100%)
            free_flow_points: Points on free flow curve (default 100, optimal 100)
            submerged_curves: Number of submerged curves (default 60, optimal 60)
            points_per_curve: Points per submerged curve (default 50, optimal 50)
            validate: If True, validate parameters before writing (default: True)
            ras_object (RasPrj, optional): RasPrj object for multi-project workflows

        Returns:
            dict: Parameters applied with keys:
                - 'hw_max': Calculated max headwater
                - 'tw_max': Calculated max tailwater
                - 'max_flow': Calculated max flow
                - 'struct_invert': Structure invert elevation
                - 'max_hw_from_results': Max HW observed in results
                - 'max_tw_from_results': Max TW observed in results
                - 'max_flow_from_results': Max flow observed in results
                - 'free_flow_points', 'submerged_curves', 'points_per_curve': Curve settings
                - 'hw_source', 'tw_source', 'flow_source': Source locations for data
                - 'backup_path': Path to backup file

        Raises:
            FileNotFoundError: If geometry or HDF file doesn't exist
            ValueError: If structure not found or no results available
            IOError: If file write fails

        Example:
            >>> # Run simulation first, then optimize HTAB based on results
            >>> params = GeomBridge.optimize_htab_from_results(
            ...     "model.g01", "White River", "Muncie", "5600",
            ...     "model.p01.hdf",
            ...     hw_safety_factor=2.0,
            ...     flow_safety_factor=2.0
            ... )
            >>> print(f"Optimized HWMax: {params['hw_max']:.2f}")
            >>> print(f"Based on max HW: {params['max_hw_from_results']:.2f}")

        Notes:
            - Requires a completed simulation with results in HDF file
            - Safety factors are applied to the RANGE above invert, not absolute values
            - For bridges: BR U section provides headwater, BR D provides tailwater
            - If tailwater not found separately, uses headwater value as conservative estimate
            - Creates .bak backup before modification

        See Also:
            - set_htab(): Direct HTAB parameter setting
            - GeomHtabUtils.calculate_optimal_structure_htab(): Parameter calculation
            - HdfStruc1D.get_structure_max_values(): HDF result extraction
        """
        from ..hdf import HdfStruc1D
        from .GeomHtabUtils import GeomHtabUtils

        geom_file = Path(geom_file)
        hdf_results_path = Path(hdf_results_path)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        if not hdf_results_path.exists():
            raise FileNotFoundError(f"HDF results file not found: {hdf_results_path}")

        # Step 1: Get structure invert from deck geometry
        htab_dict = GeomBridge.get_htab_dict(geom_file, river, reach, rs, include_invert=True)
        struct_invert = htab_dict.get('invert')

        if struct_invert is None:
            raise ValueError(
                f"Could not determine structure invert for {river}/{reach}/RS {rs}. "
                "Ensure the structure has deck geometry defined."
            )

        # Step 2: Extract max values from HDF results
        max_values = HdfStruc1D.get_structure_max_values(
            hdf_results_path, river, reach, rs, ras_object=ras_object
        )

        if not max_values.get('found'):
            raise ValueError(
                f"No results found for structure {river}/{reach}/RS {rs} in {hdf_results_path}. "
                "Ensure the simulation has completed and the structure is included in output."
            )

        max_hw = max_values.get('max_hw')
        max_tw = max_values.get('max_tw')
        max_flow = max_values.get('max_flow')

        if max_hw is None:
            raise ValueError(
                f"Could not extract max headwater for structure {river}/{reach}/RS {rs}. "
                f"Sources checked: {max_values.get('hw_source', 'unknown')}"
            )

        if max_flow is None:
            raise ValueError(
                f"Could not extract max flow for structure {river}/{reach}/RS {rs}. "
                f"Sources checked: {max_values.get('flow_source', 'unknown')}"
            )

        # Use headwater as tailwater estimate if not found
        if max_tw is None:
            max_tw = max_hw
            logger.debug(f"Using headwater ({max_hw:.2f}) as tailwater estimate")

        # Step 3: Calculate optimal HTAB parameters
        optimal_params = GeomHtabUtils.calculate_optimal_structure_htab(
            struct_invert=struct_invert,
            max_hw=max_hw,
            max_tw=max_tw,
            max_flow=max_flow,
            hw_safety=hw_safety_factor,
            flow_safety=flow_safety_factor,
            tw_safety=tw_safety_factor,
            free_flow_points=free_flow_points,
            submerged_curves=submerged_curves,
            points_per_curve=points_per_curve
        )

        logger.debug(
            f"Calculated optimal HTAB for {river}/{reach}/RS {rs}: "
            f"HW from {max_hw:.1f} to {optimal_params['hw_max']:.1f}, "
            f"Flow from {max_flow:.0f} to {optimal_params['max_flow']:.0f}"
        )

        # Step 4: Write parameters to geometry file
        write_result = GeomBridge.set_htab(
            geom_file=geom_file,
            river=river,
            reach=reach,
            rs=rs,
            hw_max=optimal_params['hw_max'],
            tw_max=optimal_params['tw_max'],
            max_flow=optimal_params['max_flow'],
            use_user_curves=optimal_params['use_user_curves'],
            free_flow_points=optimal_params['free_flow_points'],
            submerged_curves=optimal_params['submerged_curves'],
            points_per_curve=optimal_params['points_per_curve'],
            validate=validate
        )

        # Build comprehensive result
        result = {
            # Calculated values
            'hw_max': optimal_params['hw_max'],
            'tw_max': optimal_params['tw_max'],
            'max_flow': optimal_params['max_flow'],

            # Reference values from results
            'struct_invert': struct_invert,
            'max_hw_from_results': max_hw,
            'max_tw_from_results': max_tw,
            'max_flow_from_results': max_flow,

            # Curve settings
            'free_flow_points': optimal_params['free_flow_points'],
            'submerged_curves': optimal_params['submerged_curves'],
            'points_per_curve': optimal_params['points_per_curve'],

            # Safety factors used
            'hw_safety_factor': hw_safety_factor,
            'flow_safety_factor': flow_safety_factor,
            'tw_safety_factor': tw_safety_factor,

            # Source information
            'hw_source': max_values.get('hw_source'),
            'tw_source': max_values.get('tw_source'),
            'flow_source': max_values.get('flow_source'),

            # Backup info
            'backup_path': write_result.get('backup_path')
        }

        logger.debug(
            f"Successfully optimized HTAB for {river}/{reach}/RS {rs}: "
            f"HWMax={result['hw_max']:.1f}, TWMax={result['tw_max']:.1f}, "
            f"MaxFlow={result['max_flow']:.0f}"
        )

        return result

    @staticmethod
    @log_call
    def optimize_all_structures_from_results(
        geom_file: Union[str, Path],
        hdf_results_path: Union[str, Path],
        hw_safety_factor: float = 2.0,
        flow_safety_factor: float = 2.0,
        tw_safety_factor: float = 2.0,
        free_flow_points: int = 100,
        submerged_curves: int = 60,
        points_per_curve: int = 50,
        create_backup: bool = True,
        ras_object=None
    ) -> Dict[str, Any]:
        """
        Optimize HTAB parameters for ALL structures in geometry file based on results.

        This method finds all structures (bridges, culverts, inline weirs) in the
        geometry file, extracts their maximum values from HDF results, and writes
        optimal HTAB parameters for each.

        Parameters:
            geom_file: Path to geometry file (.g##)
            hdf_results_path: Path to plan HDF file with results
            hw_safety_factor: Multiplier for headwater range (default 2.0 = 100% safety)
            flow_safety_factor: Multiplier for flow (default 2.0 = 100% safety)
            tw_safety_factor: Multiplier for tailwater range (default 2.0 = 100% safety)
            free_flow_points: Points on free flow curve (optimal 100)
            submerged_curves: Number of submerged curves (optimal 60)
            points_per_curve: Points per submerged curve (optimal 50)
            create_backup: Whether to create a .bak backup before modification (default True).
                          Set to False when called from an orchestrator that manages its own backup.
            ras_object (RasPrj, optional): RasPrj object for multi-project workflows

        Returns:
            dict: Summary with keys:
                - 'optimized': Number of structures successfully optimized
                - 'failed': Number of structures that couldn't be optimized
                - 'total': Total structures found
                - 'details': List of per-structure results
                - 'errors': List of error messages for failed structures
                - 'backup_path': Path to geometry backup (or None if create_backup=False)

        Raises:
            FileNotFoundError: If geometry or HDF file doesn't exist
            IOError: If file write fails

        Example:
            >>> # Optimize all structures after running simulation
            >>> result = GeomBridge.optimize_all_structures_from_results(
            ...     "model.g01", "model.p01.hdf",
            ...     hw_safety_factor=2.0, flow_safety_factor=2.0
            ... )
            >>> print(f"Optimized {result['optimized']} of {result['total']} structures")
            >>> if result['failed'] > 0:
            ...     print(f"Failed: {result['errors']}")

        Notes:
            - Processes all structures found in geometry file
            - Creates single backup before any modifications
            - Continues processing if individual structures fail
            - Reports detailed results for each structure

        See Also:
            - optimize_htab_from_results(): Optimize single structure
            - get_bridges(): List all bridges in file
        """
        geom_file = Path(geom_file)
        hdf_results_path = Path(hdf_results_path)

        if not geom_file.exists():
            raise FileNotFoundError(f"Geometry file not found: {geom_file}")

        if not hdf_results_path.exists():
            raise FileNotFoundError(f"HDF results file not found: {hdf_results_path}")

        # Create single backup (if requested)
        backup_path = None
        if create_backup:
            backup_path = GeomParser.create_backup(geom_file)
            logger.debug(f"Created backup: {backup_path}")

        # Read file and find all structures
        with open(geom_file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()

        structures = GeomBridge._find_all_structures(lines)

        if not structures:
            logger.debug(f"No structures found in {geom_file.name}")
            return {
                'optimized': 0,
                'failed': 0,
                'total': 0,
                'details': [],
                'errors': [],
                'backup_path': str(backup_path) if backup_path else None
            }

        logger.debug(f"Found {len(structures)} structures to optimize")

        details = []
        errors = []
        optimized_count = 0
        failed_count = 0

        for struct in structures:
            river = struct['river']
            reach = struct['reach']
            rs = struct['rs']
            struct_type = struct['type']

            try:
                # Optimize this structure
                result = GeomBridge.optimize_htab_from_results(
                    geom_file=geom_file,
                    river=river,
                    reach=reach,
                    rs=rs,
                    hdf_results_path=hdf_results_path,
                    hw_safety_factor=hw_safety_factor,
                    flow_safety_factor=flow_safety_factor,
                    tw_safety_factor=tw_safety_factor,
                    free_flow_points=free_flow_points,
                    submerged_curves=submerged_curves,
                    points_per_curve=points_per_curve,
                    validate=False,  # Skip validation for batch (faster)
                    ras_object=ras_object
                )

                result['struct_type'] = struct_type
                result['river'] = river
                result['reach'] = reach
                result['rs'] = rs
                result['status'] = 'optimized'
                details.append(result)
                optimized_count += 1

                logger.debug(
                    f"Optimized {struct_type} {river}/{reach}/RS {rs}: "
                    f"HWMax={result['hw_max']:.1f}, MaxFlow={result['max_flow']:.0f}"
                )

            except Exception as e:
                error_msg = f"{struct_type} {river}/{reach}/RS {rs}: {str(e)}"
                errors.append(error_msg)
                details.append({
                    'struct_type': struct_type,
                    'river': river,
                    'reach': reach,
                    'rs': rs,
                    'status': 'failed',
                    'error': str(e)
                })
                failed_count += 1
                logger.warning(f"Failed to optimize {error_msg}")

        summary = {
            'optimized': optimized_count,
            'failed': failed_count,
            'total': len(structures),
            'details': details,
            'errors': errors,
            'backup_path': str(backup_path) if backup_path else None
        }

        logger.debug(
            f"Structure HTAB optimization complete: "
            f"{optimized_count} optimized, {failed_count} failed of {len(structures)} total"
        )

        return summary
