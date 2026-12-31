"""The init_ras_project agent banner must name methods that exist."""

import re
from pathlib import Path

import ras_commander


def _key_api_lines():
    source = Path(ras_commander.__file__).with_name("RasPrj.py").read_text(
        encoding="utf-8"
    )
    block = source.split('"KEY APIS', 1)[1].split('"MULTI-PROJECT', 1)[0]
    return re.findall(r'"\s+(?:[A-Za-z /]+:)?\s*([^"]*?)\\n"', block)


def test_key_api_banner_methods_exist():
    checked = []
    for line in _key_api_lines():
        owner = None
        for token in re.findall(r"(?:(\w+)\.)?(\w+)\(\)", line):
            cls_name, method = token
            if cls_name:
                owner = getattr(ras_commander, cls_name, None)
                if owner is None:
                    import ras_commander.dss as dss
                    owner = getattr(dss, cls_name)
            if owner is None:
                continue
            assert hasattr(owner, method), f"{owner.__name__}.{method}() in banner line: {line!r}"
            checked.append(f"{owner.__name__}.{method}")
    assert "RasDss.read_timeseries" in checked
    assert "RasDss.check_pathname" in checked
