"""Check JOSS manuscript references against the checkout, without network access."""

import ast
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml


PAPER = Path(__file__).resolve().parent
ROOT = PAPER.parent
PACKAGE = ROOT / "ras_commander"
NOTEBOOK_URL = "/gpt-cmdr/ras-commander/blob/main/"
REQUIRED_SECTIONS = (
    "Summary", "Statement of need", "State of the field", "Software design",
    "Research impact statement", "AI usage disclosure", "Acknowledgements",
    "References",
)


def read(path):
    return path.read_text(encoding="utf-8")


def valid_orcid(orcid):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]", orcid):
        return False
    digits = orcid.replace("-", "")
    total = 0
    for digit in digits[:-1]:
        total = (total + int(digit)) * 2
    return digits[-1] == "0123456789X"[(12 - total % 11) % 11]


def check_metadata(meta, errors):
    for field in ("title", "tags", "authors", "affiliations", "date", "bibliography"):
        if not meta.get(field):
            errors.append(f"Missing front matter field: {field}")

    affiliations = {str(item["index"]) for item in meta.get("affiliations", [])}
    for author in meta.get("authors", []):
        if not valid_orcid(str(author.get("orcid", ""))):
            errors.append(f"Invalid or missing ORCID for {author.get('name')}")
        indices = {item.strip() for item in str(author.get("affiliation", "")).split(",")}
        if not indices <= affiliations:
            errors.append(f"Unresolved affiliation for {author.get('name')}")


def check_citations(body, bib, errors):
    entries = re.findall(r"(?ms)^@\w+\{\s*([\w:-]+),\s*(.*?)^\}", bib)
    keys = Counter(key for key, _ in entries)
    cited = set(re.findall(r"(?<![\w@])@([\w:-]+)", body))

    if not cited:
        errors.append("No bibliography citations in the paper")
    for key in sorted(cited - keys.keys()):
        errors.append(f"Citation has no bibliography entry: {key}")
    for key in sorted(keys.keys() - cited):
        errors.append(f"Uncited bibliography entry: {key}")
    for key, count in keys.items():
        if count > 1:
            errors.append(f"Duplicate bibliography entry: {key}")
    for key, fields in entries:
        doi = re.search(r"(?mi)^\s*doi\s*=\s*\{10\.\d{4,9}/[^{}\s]+\}", fields)
        url = re.search(r"(?mi)^\s*url\s*=\s*\{https://[^{}\s]+\}", fields)
        if not (doi or url):
            errors.append(f"Bibliography entry needs a DOI or HTTPS URL: {key}")
    return len(cited)


def check_links(body, errors):
    figures = 0
    notebooks = 0
    pattern = r"(!?)\[[^\]\n]*\]\(([^()\s]+)\)"
    for image, target in re.findall(pattern, body):
        url = urlsplit(target)
        path = unquote(url.path)
        if url.netloc == "github.com" and path.startswith(NOTEBOOK_URL):
            local = ROOT / path.removeprefix(NOTEBOOK_URL)
        elif not url.scheme and not url.netloc and path:
            local = PAPER / path
        else:
            if image:
                errors.append(f"Figure must be stored in the checkout: {target}")
            continue
        if not local.resolve().is_relative_to(ROOT) or not local.is_file():
            errors.append(f"Missing or out-of-tree link target: {target}")
        figures += bool(image)
        notebooks += local.suffix == ".ipynb"
    if not figures:
        errors.append("No local figure referenced in the paper")
    if not notebooks:
        errors.append("No example notebook referenced in the paper")
    return figures, notebooks


def check_source_names(body, errors):
    tokens = set(re.findall(r"\x60([A-Za-z_][\w.-]*)\x60", body))
    classes = {name for name in tokens if re.fullmatch(r"(?:Ras|Hdf|Geom)[A-Z]\w*", name)}
    modules = {name for name in tokens if name.startswith("ras_commander.")}
    dependencies = {name for name in tokens if name.startswith("ras-commander-")}
    if "taudem-fast" in tokens:
        dependencies.add("taudem-fast")

    package_init = PACKAGE / "__init__.py"
    tree = ast.parse(read(package_init), filename=str(package_init))
    exports = {
        item.value
        for statement in tree.body
        if isinstance(statement, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__all__" for target in statement.targets)
        and isinstance(statement.value, ast.List)
        for item in statement.value.elts
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
    }
    for name in sorted(classes):
        declarations = (
            node for path in PACKAGE.rglob(f"{name}.py")
            for node in ast.parse(read(path), filename=str(path)).body
        )
        if name not in exports or not any(
            isinstance(node, ast.ClassDef) and node.name == name for node in declarations
        ):
            errors.append(f"Class missing from the package or its public exports: {name}")

    for name in sorted(modules):
        path = ROOT.joinpath(*name.split("."))
        if not (path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()):
            errors.append(f"Module missing from the checkout: {name}")

    setup = read(ROOT / "setup.py")
    for name in sorted(dependencies):
        if not re.search(rf"['\"]{re.escape(name)}(?:[<>=!~]|['\"])", setup):
            errors.append(f"Dependency missing from setup.py: {name}")

    return len(classes), len(modules), len(dependencies)


def main():
    source = read(PAPER / "paper.md")
    front_matter = re.fullmatch(r"---\n(.*?)\n---\n(.*)", source, re.DOTALL)
    if not front_matter:
        print("JOSS check failed: missing YAML front matter", file=sys.stderr)
        return 1

    header, body = front_matter.groups()
    meta = yaml.safe_load(header)
    errors = []
    check_metadata(meta, errors)
    if tuple(re.findall(r"(?m)^# (.+)$", body)) != REQUIRED_SECTIONS:
        errors.append("Missing, extra, or out-of-order JOSS sections")

    bib_path = PAPER / meta.get("bibliography", "paper.bib")
    if bib_path.resolve().parent != PAPER or not bib_path.is_file():
        errors.append("Bibliography must name a file in the paper directory")
        citations = 0
    else:
        citations = check_citations(body, read(bib_path), errors)
    figures, notebooks = check_links(body, errors)
    classes, modules, dependencies = check_source_names(body, errors)

    # Governance & licensing invariants (independent-project statement, GPL-3.0-only disclosure, zero retired terms)
    lower = body.lower()
    if "not affiliated" not in lower or "usace" not in lower:
        errors.append("Missing independent-project non-affiliation statement (HEC / USACE)")
    if "taudem-fast" in body and "gpl-3.0-only" not in lower:
        errors.append("taudem-fast is referenced without explicit GPL-3.0-only license disclosure")
    retired_cert = re.compile(r"\b" + "cert" + "ified\b", re.I)
    retired_reg = re.compile(r"\bregulatory\s+solvers\b", re.I)
    if retired_cert.search(body) or retired_reg.search(body):
        errors.append("Manuscript contains a retired regulatory/certification claim term")

    if errors:
        for error in errors:
            print(f"JOSS check failed: {error}", file=sys.stderr)
        return 1
    print(
        f"JOSS checks passed: {citations} citations, {figures} figure, {notebooks} notebooks, "
        f"{classes} public classes, {modules} package module, {dependencies} dependencies."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
