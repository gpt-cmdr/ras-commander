"""Each Monte Carlo sample keeps its own flow multiplier."""

import re
from pathlib import Path

import pandas as pd
import pytest

from ras_commander import (
    RasExamples,
    RasMonteCarlo,
    RasPermutation,
    RasPlan,
    RasPrj,
    init_ras_project,
)

BOUNDARY = "Upstream Q"


@pytest.fixture
def project(tmp_path):
    folder = RasExamples.extract_project(
        "BaldEagleCrkMulti2D", output_path=tmp_path, suffix="qmult"
    )
    ras_object = RasPrj()
    init_ras_project(folder, "6.6", ras_object=ras_object, load_results_summary=False)
    return ras_object


def flow_file(folder, plan):
    return flow_file_of(next(Path(folder).glob(f"*.p{plan}")))


def flow_file_of(path):
    text = path.read_text(errors="replace")
    return re.search(r"^Flow File=(\w+)", text, re.MULTILINE).group(1)


def multiplier(folder, unsteady):
    text = next(Path(folder).glob(f"*.{unsteady}")).read_text(errors="replace")
    block = next(b for b in text.split("Boundary Location=") if BOUNDARY in b)
    found = re.search(r"^Flow Hydrograph QMult=\s*(\S+)", block, re.MULTILINE)
    return float(found.group(1)) if found else None


def test_each_sample_runs_with_its_own_multiplier(project):
    template = flow_file(project.project_folder, "01")
    before = next(Path(project.project_folder).glob(f"*.{template}")).read_bytes()
    samples = pd.DataFrame({"sample_id": [1, 2, 3], "flow_qmult": [0.8, 1.0, 1.2]})

    result = RasPermutation.generate_plans(
        "01",
        samples,
        RasMonteCarlo.make_flow_multiplier_apply_fn(BOUNDARY),
        suffix="mc",
        ras_object=project,
    )

    log = pd.read_csv(result["master_log"], dtype={"plan_number": str})
    folder = result["batch_folders"][0]
    files = [flow_file(folder, plan) for plan in log["plan_number"]]
    assert [multiplier(folder, name) for name in files] == list(log["flow_qmult"])
    assert len(set(files)) == 3
    assert next(folder.glob(f"*.{template}")).read_bytes() == before


def test_a_plan_with_its_own_flow_file_is_edited_in_place(project):
    apply_fn = RasMonteCarlo.make_flow_multiplier_apply_fn(BOUNDARY)
    plan = RasPlan.clone_plan("01", ras_object=project)
    path = Path(RasPlan.get_plan_path(plan, project))

    apply_fn(path, pd.Series({"flow_qmult": 0.9}), project)
    own = flow_file(project.project_folder, plan)
    apply_fn(path, pd.Series({"flow_qmult": 1.1}), project)

    assert flow_file(project.project_folder, plan) == own
    assert multiplier(project.project_folder, own) == 1.1


def snapshot(folder):
    return {p.name: p.read_bytes() for p in Path(folder).iterdir() if p.is_file()}


def second_project(project, folder, new_name="Other"):
    """The same project under another name in ``folder``."""
    source, name = Path(project.project_folder), project.project_name
    folder.mkdir(exist_ok=True)
    for path in source.glob(f"{name}.*"):
        if re.fullmatch(r"\.(prj|[pgu]\d\d)", path.suffix):
            (folder / f"{new_name}{path.suffix}").write_bytes(path.read_bytes())
    other = RasPrj()
    init_ras_project(
        folder / f"{new_name}.prj", "6.6", ras_object=other, load_results_summary=False
    )
    return other


@pytest.mark.parametrize("same_folder", [False, True])
def test_the_project_of_another_plan_is_refused(project, tmp_path, same_folder):
    folder = Path(project.project_folder)
    other = second_project(project, folder if same_folder else tmp_path / "other")
    path = Path(RasPlan.get_plan_path("01", project))
    before = snapshot(folder), snapshot(other.project_folder)

    apply_fn = RasMonteCarlo.make_flow_multiplier_apply_fn(BOUNDARY)
    with pytest.raises(ValueError, match="does not belong to the project"):
        apply_fn(path, pd.Series({"flow_qmult": 0.9}), other)
    # With the right flow file, a shared one still needs the project of the plan.
    unsteady = path.with_suffix(f".{flow_file(folder, '01')}")
    with pytest.raises(ValueError, match="used by more than one plan"):
        RasMonteCarlo._own_unsteady_file(path, unsteady, other)

    assert (snapshot(folder), snapshot(other.project_folder)) == before


def test_a_shared_file_is_found_when_the_project_name_has_brackets(project, tmp_path):
    named = second_project(project, tmp_path / "brackets", "Model [1]")
    folder = Path(named.project_folder)
    template = flow_file_of(folder / "Model [1].p01")
    before = (folder / f"Model [1].{template}").read_bytes()
    plan = RasPlan.clone_plan("01", ras_object=named)
    path = Path(RasPlan.get_plan_path(plan, named))

    RasMonteCarlo.make_flow_multiplier_apply_fn(BOUNDARY)(
        path, pd.Series({"flow_qmult": 0.9}), named
    )

    own = flow_file_of(path)
    assert own != template
    assert "Flow Hydrograph QMult= 0.9" in (folder / f"Model [1].{own}").read_text()
    assert (folder / f"Model [1].{template}").read_bytes() == before


def with_unsteady_count(project, count):
    """Register copies of u01 until the project has ``count`` unsteady files."""
    prj, folder = Path(project.prj_file), Path(project.project_folder)
    text = prj.read_text(errors="replace")
    used = set(re.findall(r"^Unsteady File=u(\d\d)", text, re.MULTILINE))
    free = [f"{n:02d}" for n in range(1, 100) if f"{n:02d}" not in used]
    source = folder / f"{project.project_name}.u01"
    lines = ""
    for number in free[: count - len(used)]:
        source.with_suffix(f".u{number}").write_bytes(source.read_bytes())
        lines += f"Unsteady File=u{number}\n"
    prj.write_text(text.rstrip("\n") + "\n" + lines)
    init_ras_project(folder, "6.6", ras_object=project, load_results_summary=False)
    assert len(project.unsteady_df) == count


def test_batches_fit_the_free_unsteady_numbers(project):
    with_unsteady_count(project, 97)
    samples = pd.DataFrame({"sample_id": [1, 2, 3], "flow_qmult": [0.8, 1.0, 1.2]})
    apply_fn = RasMonteCarlo.make_composite_apply_fn(
        RasMonteCarlo.make_flow_multiplier_apply_fn(BOUNDARY)
    )

    result = RasPermutation.generate_plans(
        "01", samples, apply_fn, suffix="mc", ras_object=project
    )

    log = pd.read_csv(result["master_log"], dtype={"plan_number": str})
    assert list(log["batch_index"]) == [1, 1, 2]
    parent = Path(project.project_folder).parent
    assert [
        multiplier(parent / row.batch_folder, flow_file(parent / row.batch_folder, row.plan_number))
        for row in log.itertuples()
    ] == [0.8, 1.0, 1.2]


def test_no_free_unsteady_number_is_refused_before_files_change(project):
    with_unsteady_count(project, 99)
    folder = Path(project.project_folder)
    before = snapshot(folder)
    apply_fn = RasMonteCarlo.make_flow_multiplier_apply_fn(BOUNDARY)

    with pytest.raises(ValueError, match="99 unsteady flow files"):
        RasPermutation.generate_plans(
            "01", pd.DataFrame({"flow_qmult": [0.8]}), apply_fn, ras_object=project
        )
    with pytest.raises(ValueError, match="already has 99"):
        apply_fn(
            Path(RasPlan.get_plan_path("01", project)),
            pd.Series({"flow_qmult": 0.8}),
            project,
        )

    assert snapshot(folder) == before
    assert not list(folder.parent.glob("*_perms_*"))
