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
    text = next(Path(folder).glob(f"*.p{plan}")).read_text(errors="replace")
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


def test_a_shared_file_needs_the_project_of_the_plan(project, tmp_path):
    folder = RasExamples.extract_project("Muncie", output_path=tmp_path, suffix="other")
    other = RasPrj()
    init_ras_project(folder, "6.6", ras_object=other, load_results_summary=False)
    path = Path(RasPlan.get_plan_path("01", project))
    before = path.read_bytes()

    with pytest.raises(ValueError, match="used by more than one plan"):
        RasMonteCarlo._own_unsteady_file(path, path.with_suffix(".u01"), other)
    assert path.read_bytes() == before
