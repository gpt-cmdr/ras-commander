"""Internal serialization for line-oriented HEC-RAS model files."""

import re
import shutil
import tempfile
from io import BytesIO, StringIO
from pathlib import Path

# The descriptions of a plan (.p##) or geometry (.g##) file, as far as they are known.
_DESCRIPTIONS = {
    "BEGIN DESCRIPTION:": "END DESCRIPTION:",
    "BEGIN GEOM DESCRIPTION:": "END GEOM DESCRIPTION:",
    "BEGIN FILE DESCRIPTION:": "END FILE DESCRIPTION:",
}
# Those of an unsteady flow file (.u##): its own, and one for each boundary. HEC-RAS 6.6 and
# 7.0.2 know no other there, and only when nothing else is on the line, not even a space.
_FLOW_DESCRIPTIONS = {
    "BEGIN FILE DESCRIPTION:": "END FILE DESCRIPTION:",
    "BEGIN BOUNDARY DESCRIPTION:": "END BOUNDARY DESCRIPTION:",
}


def _mark_descriptions(lines, *, flow=False):
    """Yield each line, and whether it is a description's text or marker, not a setting.

    Only its own end marker ends a description, as in HEC-RAS: any other is text in it.
    """
    markers = _FLOW_DESCRIPTIONS if flow else _DESCRIPTIONS
    end = None
    for line in lines:
        marker = line.rstrip("\r\n") if flow else line.strip()
        inside = end is not None
        if not inside:
            end = markers.get(marker)
        yield line, end is not None
        if inside and marker == end:
            end = None


def _without_descriptions(lines, *, flow=False):
    """Drop the free text between description markers."""
    return (line for line, described in _mark_descriptions(lines, flow=flow) if not described)


def _split_ras_records(
    text: str | bytes, *, keepends: bool = True
) -> list[str] | list[bytes]:
    """Split only on CRLF, CR or LF, retaining all other record content."""
    pattern = (
        rb"[^\r\n]*(?:\r\n|[\r\n]|$)"
        if isinstance(text, bytes)
        else r"[^\r\n]*(?:\r\n|[\r\n]|$)"
    )
    records = [record for record in re.findall(pattern, text) if record]
    if keepends:
        return records
    endings = b"\r\n" if isinstance(text, bytes) else "\r\n"
    return [record.rstrip(endings) for record in records]


def _normalize_ras_newlines(text: str | bytes) -> str | bytes:
    """Normalize newlines without decoding byte-preserving mutation payloads."""
    if isinstance(text, bytes):
        return (
            text.replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\n", b"\r\n")
        )
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


def _write_ras_text(
    path: str | Path,
    text: str,
    *,
    encoding: str | None = None,
    errors: str | None = None,
) -> None:
    """Write model text with CRLF, preserving encoding and terminal-newline state.

    Universal-newline readers continue to accept LF, CRLF, and CR inputs.
    Normalize before translation so existing CRLF never becomes CRCRLF.
    """
    with Path(path).open("w", encoding=encoding, errors=errors, newline="") as stream:
        stream.write(_normalize_ras_newlines(text))


def _replace_ras_bytes(path: Path, data: bytes) -> None:
    """Replace an existing model file atomically with an exact byte payload."""
    path = path.resolve(strict=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
    ) as stream:
        staged = Path(stream.name)
    try:
        staged.write_bytes(data)
        shutil.copymode(path, staged)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _publish_ras_bytes(path: Path, data: bytes) -> None:
    """Create or replace a file atomically; readers see all of it or none."""
    if path.exists():
        _replace_ras_bytes(path, data)
        return
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
    ) as stream:
        staged = Path(stream.name)
    try:
        staged.write_bytes(data)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _ras_xml_bytes(tree) -> bytes:
    """Serialize a tree as UTF-8 model text with CRLF and no declaration."""
    buffer = BytesIO()
    tree.write(buffer, encoding="utf-8", xml_declaration=False)
    return _normalize_ras_newlines(buffer.getvalue())


def _write_ras_xml(
    tree, path: str | Path, *, encoding="utf-8", xml_declaration=None
) -> None:
    """Preserve ElementTree serialization while enforcing model text newlines."""
    buffer = StringIO() if encoding == "unicode" else BytesIO()
    tree.write(buffer, encoding=encoding, xml_declaration=xml_declaration)
    content = buffer.getvalue()
    if isinstance(content, bytes):
        # A reversible byte mapping retains the serializer's exact encoding/BOM.
        _write_ras_text(path, content.decode("latin-1"), encoding="latin-1")
    else:
        _write_ras_text(path, content, encoding="utf-8", errors="xmlcharrefreplace")
