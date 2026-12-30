"""Internal serialization for line-oriented HEC-RAS model files."""

import re
import shutil
import tempfile
from io import BytesIO, StringIO
from pathlib import Path

# Plain, geometry (.g##) and unsteady flow (.u##) description markers.
_DESCRIPTION_BEGIN = {"BEGIN DESCRIPTION:", "BEGIN GEOM DESCRIPTION:", "BEGIN FILE DESCRIPTION:"}
_DESCRIPTION_END = {"END DESCRIPTION:", "END GEOM DESCRIPTION:", "END FILE DESCRIPTION:"}


def _mark_descriptions(lines):
    """Yield each line, and whether it is a description's text or marker, not a setting."""
    inside = False
    for line in lines:
        marker = line.strip()
        begins, ends = marker in _DESCRIPTION_BEGIN, marker in _DESCRIPTION_END
        yield line, inside or begins or ends
        inside = begins or (inside and not ends)


def _without_descriptions(lines):
    """Drop the free text between description markers."""
    return (line for line, described in _mark_descriptions(lines) if not described)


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
