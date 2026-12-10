"""main() of run.py end to end with a stand-in for the Java generator: the dry run, which skips the simulation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import prepare_inputs
import run


@pytest.fixture
def platform(tmp_path, monkeypatch):
    """An image layout with one scenario folder, a /work folder, and a generator that writes config.xml."""
    app, work = tmp_path / "app", tmp_path / "work"
    city = prepare_inputs.CITIES["cologne"]
    scenario = app / "Scenarios" / city.folder
    scenario.mkdir(parents=True)
    (scenario / city.ifsg_file).write_text("week\tcases\n", encoding="utf-8")
    (scenario / "README.md").write_text("not copied", encoding="utf-8")
    (app / "BUILD_INFO").write_text("episimCommit=test\n", encoding="utf-8")
    (work / "input").mkdir(parents=True)
    monkeypatch.setattr(run, "APP", app)
    monkeypatch.setattr(run, "WORK", work)

    calls = []

    def java(*args, cwd, env=None):
        calls.append(args)
        if args[0] == run.GENERATORS["cologne"][0]:
            module = "" if "--without-vaccination" in args else '<module name="seasonalVaccination" >'
            (cwd / "Scenarios" / city.folder / "config.xml").write_text(f"<config>{module}</config>", encoding="utf-8")
        else:
            raise AssertionError(f"a dry run must not simulate: {args}")

    monkeypatch.setattr(run, "java", java)
    return work, calls


@pytest.mark.parametrize("vaccination", [True, False])
def test_dry_run(platform, vaccination):
    work, calls = platform
    config = {"city": "cologne", "prediction_length": 4, "seeds": 1, "dry_run": True, "vaccination": vaccination}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    assert run.main() == 0
    assert len(calls) == 1
    assert ("--without-vaccination" in calls[0]) is not vaccination

    out = work / "output"
    assert sorted(p.name for p in out.iterdir()) == ["run_info.json", "scenario"]
    assert sorted(p.name for p in (out / "scenario").iterdir()) == ["config.xml", prepare_inputs.CITIES["cologne"].ifsg_file]
    info = json.loads((out / "run_info.json").read_text(encoding="utf-8"))
    assert info["dry_run"] is True
    assert info["config"]["prediction_length"] == 4
    assert info["simulation_end"] == "2022-10-23"
    assert info["build"] == "episimCommit=test\n"
    assert set(info["inputs"].values()) == {"baked into the image"}


def test_dry_run_beyond_the_four_seasons(platform):
    """A run longer than 190 weeks gives the generator its last day and the lineages of the later seasons."""
    work, calls = platform
    config = {"city": "cologne", "prediction_length": 243, "seeds": 1, "dry_run": True, "future_lineages": "H1N1"}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    assert run.main() == 0
    assert calls[0][-4:] == ("--horizon-end", "2027-05-23", "--future-lineages", "H1N1")
    info = json.loads((work / "output" / "run_info.json").read_text(encoding="utf-8"))
    assert info["simulation_end"] == "2027-05-23"


def test_dry_run_with_fetch_external(platform, monkeypatch):
    import test_external

    work, _ = platform
    fetcher, calls = test_external.fake()
    monkeypatch.setattr(run.external, "http_get", fetcher)
    config = {"city": "cologne", "prediction_length": 4, "dry_run": True, "fetch_external": True}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    assert run.main() == 0
    assert len(calls) == 3
    out = work / "output"
    assert sorted(p.name for p in out.iterdir()) == ["external", "run_info.json", "scenario"]
    assert (out / "scenario" / "nrw-school-holidays-2022-26.tsv").is_file()
    assert (out / "scenario" / "cologne-weather-2022-26.csv").is_file()
    info = json.loads((out / "run_info.json").read_text(encoding="utf-8"))
    assert info["inputs"]["cologne-weather-2022-26.csv"].startswith(run.external.OPEN_METEO)
    assert info["inputs"]["nrw-ifsg-influenza-2022-26.tsv"] == "baked into the image"


def test_bad_config_fails_before_any_work(platform):
    work, calls = platform
    (work / "input" / "config.json").write_text('{"city": "hamburg", "dry_run": true}', encoding="utf-8")
    with pytest.raises(run.ConfigError):
        run.main()
    assert calls == []
    assert not (work / "output").exists()


def test_generator_ignoring_the_vaccination_switch(platform, monkeypatch):
    work, _ = platform
    city = prepare_inputs.CITIES["cologne"]

    def old_generator(*args, cwd, env=None):
        (cwd / "Scenarios" / city.folder / "config.xml").write_text('<module name="seasonalVaccination" >', encoding="utf-8")

    monkeypatch.setattr(run, "java", old_generator)
    (work / "input" / "config.json").write_text('{"city": "cologne", "vaccination": false, "dry_run": true}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="does the matsim-episim commit"):
        run.main()


def test_resume_requires_snapshot_input(platform):
    work, calls = platform
    config = {"city": "cologne", "dry_run": True, "resume": True}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(run.ConfigError, match="resume is true but"):
        run.main()
    assert calls == []


def test_resume_with_snapshot_input_passes(platform):
    work, calls = platform
    (work / "input" / "snapshot" / "seed_4711-gamma_0.50").mkdir(parents=True)
    config = {"city": "cologne", "dry_run": True, "resume": True}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    assert run.main() == 0


def test_dry_run_with_resume_from(platform, monkeypatch):
    import test_snapshots

    work, calls = platform
    opener, requests = test_snapshots.fake(info=test_snapshots.run_info(city="cologne", build="episimCommit=test\n"))
    monkeypatch.setattr(run.snapshots, "http_open", opener)
    config = {"city": "cologne", "dry_run": True, "resume": True, "resume_from": test_snapshots.QID, "snapshot_at": 1000}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    assert run.main() == 0
    assert len(requests) == 4
    for folder in test_snapshots.FOLDERS:
        assert (work / "run" / "snapshot" / folder / "episim-snapshot-1000-2025-06-21.zip").is_file()
    info = json.loads((work / "output" / "run_info.json").read_text(encoding="utf-8"))
    entries = [k for k in info["inputs"] if k.startswith("snapshot/")]
    assert len(entries) == 2


def test_resume_from_and_snapshot_input_exclude_each_other(platform):
    work, calls = platform
    (work / "input" / "snapshot").mkdir()
    config = {"city": "cologne", "dry_run": True, "resume": True, "resume_from": "Q1"}
    (work / "input" / "config.json").write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(run.ConfigError, match="give only one of the two"):
        run.main()
    assert calls == []


def test_copy_snapshots(tmp_path):
    run_output = tmp_path / "batch-output"
    seed_a = run_output / "seed_4711-gamma_0.50"
    seed_a.mkdir(parents=True)
    (seed_a / "episim-snapshot-100-2023-01-03.zip").write_bytes(b"PK")
    (seed_a / "episim-snapshot-200-2023-04-13.zip").write_bytes(b"PK")
    (seed_a / "infectionEvents.txt").write_text("not a snapshot", encoding="utf-8")
    seed_b = run_output / "seed_815-gamma_0.50"
    seed_b.mkdir(parents=True)  # no snapshot written yet for this seed

    target = tmp_path / "output" / "snapshot"
    assert run.copy_snapshots(run_output, target) == 2

    assert sorted(p.name for p in target.iterdir()) == ["seed_4711-gamma_0.50"]
    assert sorted(p.name for p in (target / "seed_4711-gamma_0.50").iterdir()) == [
        "episim-snapshot-100-2023-01-03.zip", "episim-snapshot-200-2023-04-13.zip"]


def test_unknown_argument():
    import subprocess
    import sys
    result = subprocess.run([sys.executable, str(Path(run.__file__)), "--fast"], capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stderr.startswith("ERROR: unknown arguments ['--fast']")


def viewer_package(root: Path, metadata: str) -> Path:
    package = root / "output-vis-no-seeds"
    (package / "summaries").mkdir(parents=True)
    (package / "observed").mkdir()
    (package / "metadata.yaml").write_text(metadata, encoding="utf-8")
    (package / "_info.txt").write_text("RunId\tseed\n0\t4711\n", encoding="utf-8")
    (package / "notes.md").write_text("notes", encoding="utf-8")
    (package / "summaries" / "0.zip").write_bytes(b"PK")
    (package / "observed" / "weekly.tsv").write_text("week\tcases\n", encoding="utf-8")
    return package


def test_viewer_package_is_copied_unpacked(tmp_path):
    package = viewer_package(tmp_path / "batch", "zipFolder: summaries\ndefaultStartDate: 2022-09-26\ncity: Köln\n")
    out = tmp_path / "out"
    out.mkdir()
    (out / "predictions.tsv").write_text("week\n", encoding="utf-8")
    run.copy_viewer_package(package, out)

    assert sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()) == [
        "_info.txt", "metadata.yaml", "notes.md", "observed/weekly.tsv", "predictions.tsv", "summaries/0.zip"]
    metadata = (out / "metadata.yaml").read_text(encoding="utf-8")
    assert metadata.endswith("city: Köln\ngraphStartDate: 2022-09-26\n")


def test_viewer_package_keeps_an_existing_graph_start_date(tmp_path):
    text = "graphStartDate: 2022-10-01\ndefaultStartDate: 2022-09-26\n"
    package = viewer_package(tmp_path / "batch", text)
    run.copy_viewer_package(package, tmp_path)
    assert (tmp_path / "metadata.yaml").read_text(encoding="utf-8") == text


def test_viewer_package_must_not_overwrite_model_outputs(tmp_path):
    package = viewer_package(tmp_path / "batch", "defaultStartDate: 2022-09-26\n")
    (package / "predictions.tsv").write_text("not ours", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "predictions.tsv").write_text("week\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="collides"):
        run.copy_viewer_package(package, out)
    with pytest.raises(RuntimeError, match="no viewer package"):
        run.copy_viewer_package(tmp_path / "missing", out)


def test_with_log_copies_stdout_stderr_and_the_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "WORK", tmp_path)

    def entry():
        print("step")
        print("ERROR: bad", file=run.sys.stderr)
        return 3

    assert run.with_log(entry) == 3

    def crash():
        raise KeyError("boom")

    with pytest.raises(KeyError):
        run.with_log(crash)

    text = (tmp_path / "output" / run.LOG_FILE).read_text(encoding="utf-8")
    assert "step\n" in text and "ERROR: bad\n" in text
    assert "Traceback" in text and "KeyError: 'boom'" in text
    assert "step" in capsys.readouterr().out  # still on the console


def test_java_output_reaches_the_log(tmp_path, monkeypatch):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "java").write_text("#!/bin/sh\necho java out\necho java err >&2\nexit 2\n", encoding="utf-8")
    (fake / "java").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{run.os.environ['PATH']}")
    monkeypatch.setattr(run, "WORK", tmp_path)

    assert run.with_log(lambda: run.guarded(lambda: run.java("Some.Class", cwd=tmp_path))) == 1
    text = (tmp_path / "output" / run.LOG_FILE).read_text(encoding="utf-8")
    assert "java out\n" in text and "java err\n" in text
    assert "ERROR: Some.Class failed with exit code 2" in text


def viewer_files(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "_info.txt").write_text("RunScript;Config;RunId;Output;gamma\nna;na;0;na;1.0\n", encoding="utf-8")
    (folder / "metadata.yaml").write_text(
        "optionGroups:\n- day: -1\n  measures:\n  - measure: seed\n    title: Seed\n  - measure: gamma\n    title: Gamma\n"
        "pathogen: influenza\n", encoding="utf-8")
    (folder / "notes.md").write_text("# Influenza Köln run\n", encoding="utf-8")
    return folder


def test_annotate_viewer_with_constant_import(tmp_path):
    out = viewer_files(tmp_path)
    constant = {"per_day": 12.5, "shares_percent": {"H3N2_2022_23": 81.6, "BVic": 18.4}}
    run.annotate_viewer(out, constant)
    run.annotate_viewer(out, constant)  # idempotent

    assert (out / "_info.txt").read_text(encoding="utf-8") == (
        "RunScript;Config;RunId;Output;gamma;importPerDay;importShares\nna;na;0;na;1.0;12.5;H3N2_2022_23 81.6 / BVic 18.4\n")
    metadata = (out / "metadata.yaml").read_text(encoding="utf-8")
    assert ("  - measure: gamma\n    title: Gamma\n  - measure: importPerDay\n    title: Import per day (agents of the 25 % sample)\n"
            "  - measure: importShares\n") in metadata
    assert metadata.count("importPerDay") == 1 and metadata.endswith("pathogen: influenza\n")
    assert "constant, `12.5` agents per day" in (out / "notes.md").read_text(encoding="utf-8")


def test_annotate_viewer_with_title_first(tmp_path):
    # the order the generator writes: "- title: ..." first, "measure: ..." second
    out = viewer_files(tmp_path)
    (out / "metadata.yaml").write_text(
        "optionGroups:\n- day: -1\n  heading: \"\"\n  measures:\n  - title: Seed\n    measure: seed\n  - title: Gamma\n"
        "    measure: gamma\npathogen: influenza\n", encoding="utf-8")
    run.annotate_viewer(out, {"per_day": 12.5, "shares_percent": {"BVic": 100.0}})
    assert ("  - title: Gamma\n    measure: gamma\n  - measure: importPerDay\n    title: Import per day (agents of the 25 % sample)\n"
            "  - measure: importShares\n    title: Import split (percent)\npathogen: influenza\n") in (out / "metadata.yaml").read_text(
        encoding="utf-8")


def test_annotate_viewer_observed_references(tmp_path):
    out = viewer_files(tmp_path)
    city = run.prepare_inputs.CITIES["cologne"]
    origin = {city.ifsg_file: "/work/input/IfSG_Influenzafaelle.parquet", run.prepare_inputs.SARI_TARGET: "baked into the image"}
    run.annotate_viewer(out, None, city, origin)
    run.annotate_viewer(out, None, city, origin)  # idempotent
    notes = (out / "notes.md").read_text(encoding="utf-8")
    assert notes.count("## Observed data") == 1 and notes.count("- Import:") == 1
    assert "- **Cases Comparison**: laboratory-confirmed influenza notifications (IfSG), Nordrhein-Westfalen, all ages." in notes
    assert "; [EPISERVE Q8399965930733](https://data.episerve.zib.de/dataset/q8399965930733)\n" in notes
    assert "extract baked into the image ([EPISERVE Q0522578154235](https://data.episerve.zib.de/dataset/q0522578154235))" in notes
    assert "27.4 % / 20.6 % / 16.6 % for 0-17 / 18-59 / 60+ years" in notes


def test_import_values_by_season():
    constant = {"per_day": 12.5, "by_season": True,
                "shares_percent": {"2022/23": {"H3N2_2022_23": 81.6, "BVic": 18.4}, "2025/26": {"H3N2K_2025_26": 100.0}}}
    assert run.import_values(constant) == {
        "importPerDay": "12.5", "importShares": "2022/23: H3N2_2022_23 81.6 / BVic 18.4 | 2025/26: H3N2K_2025_26 100"}


def test_annotate_viewer_with_default_import(tmp_path):
    out = viewer_files(tmp_path)
    run.annotate_viewer(out, None)
    assert (out / "_info.txt").read_text(encoding="utf-8").splitlines()[1].endswith(";1.0;notifications;sentinel subtypes")
    assert "weekly notifications" in (out / "notes.md").read_text(encoding="utf-8")
