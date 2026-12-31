"""Project selection diagnostics using public HEC-RAS examples."""

import logging

import pytest

from ras_commander import RasExamples, RasPrj, init_ras_project


@pytest.fixture(scope="module")
def example_projects(tmp_path_factory):
    names = ["NavigationDam", "Pumping Station", "Pumping Station with Rules"]
    try:
        folders = RasExamples.extract_project(
            names, output_path=tmp_path_factory.mktemp("rasprj_selection")
        )
    except (ImportError, OSError) as exc:
        pytest.skip(f"HEC-RAS example archive unavailable: {exc}")
    return dict(zip(names, folders, strict=True))


def _initialize(path):
    return init_ras_project(
        path,
        ras_object=RasPrj(),
        hide_intro=True,
        load_results_summary=False,
        load_hdf_metadata=False,
    )


def _selection_warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "ras_commander.RasPrj"
        and record.funcName == "find_ras_prj"
        and record.levelno == logging.WARNING
    ]


@pytest.mark.parametrize(
    "example_name, expected, candidates, reason",
    [
        ("NavigationDam", "StPaul.prj", ("ROCK_TEST.prj", "StPaul.prj"), "StPaul.rasmap"),
        (
            "Pumping Station with Rules",
            None,
            ("PumpRule.prj", "Pumps.prj"),
            'first candidate containing "Proj Title="',
        ),
    ],
)
def test_ambiguous_project_folder_warns(
    example_projects, caplog, example_name, expected, candidates, reason
):
    folder = example_projects[example_name]
    if expected is None:
        expected = next(folder.glob("*.prj")).name

    project = _initialize(folder)

    assert project.prj_file.name == expected
    warnings = _selection_warnings(caplog)
    assert len(warnings) == 1
    (warning,) = warnings
    assert all(candidate in warning for candidate in candidates)
    assert f"Selected {expected}" in warning
    assert reason in warning
    assert "Pass the intended .prj path explicitly" in warning


@pytest.mark.parametrize(
    "example_name, explicit_file, expected",
    [
        ("NavigationDam", "ROCK_TEST.prj", "ROCK_TEST"),
        ("Pumping Station", None, "Pumps"),
    ],
)
def test_unambiguous_project_selection_does_not_warn(
    example_projects, caplog, example_name, explicit_file, expected
):
    folder = example_projects[example_name]
    project = _initialize(folder / explicit_file if explicit_file else folder)

    assert project.project_name == expected
    assert _selection_warnings(caplog) == []
