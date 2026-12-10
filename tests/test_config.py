"""config.json validation of run.py and the agreement of run.py with the model card (model-card.json)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import prepare_inputs
import run

ROOT = Path(__file__).resolve().parents[1]
CARD = json.loads((ROOT / "model-card.json").read_text(encoding="utf-8"))
PARAMETERS = CARD["episerve:parameters"]["properties"]


def config_file(tmp_path: Path, content: object) -> Path:
    path = tmp_path / "config.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


def test_defaults_are_filled_in(tmp_path):
    config = run.read_config(config_file(tmp_path, {"city": "cologne"}))
    assert config == {"city": "cologne", **run.DEFAULTS}



def test_card_defaults_mean_not_set(tmp_path):
    """The platform may fill in the card's defaults; snapshot_at 0 and resume_from "" are then the same as leaving them out."""
    card_defaults = {name: spec["default"] for name, spec in PARAMETERS.items() if "default" in spec}
    assert card_defaults["snapshot_at"] == 0 and card_defaults["resume_from"] == ""
    config = run.read_config(config_file(tmp_path, {"city": "cologne", **card_defaults}))
    assert config == {"city": "cologne", **run.DEFAULTS}

def test_full_config(tmp_path):
    raw = {"city": "berlin", "prediction_length": 33, "seeds": 3, "gamma": 0.85, "vaccination": False, "tasks": 2,
           "dry_run": True, "resume": True, "snapshot_at": 700, "keep_snapshots": True, "fetch_external": True,
           "resume_from": "Q1794860351655", "import_per_day": 2.5, "import_shares": "H3N2_2022_23=81.6,BVic=18.4",
           "future_lineages": None}
    assert run.read_config(config_file(tmp_path, raw)) == raw


def test_future_lineages(tmp_path):
    config = run.read_config(config_file(tmp_path, {"city": "cologne", "prediction_length": 243,
                                                    "future_lineages": "h3n2, H1N1pdm09,b"}))
    assert config["future_lineages"] == "H3N2,H1N1,BVic"
    assert run.horizon_arguments(config) == ["--horizon-end", "2027-05-23", "--future-lineages", "H3N2,H1N1,BVic"]
    # the four seasons: the generator as before; beyond them without lineages: A(H3N2) for all (the generator's default)
    assert run.horizon_arguments(run.read_config(config_file(tmp_path, {"city": "cologne"}))) == []
    assert run.horizon_arguments(run.read_config(config_file(tmp_path, {"city": "cologne", "prediction_length": 660}))) \
        == ["--horizon-end", "2035-05-20"]
    assert run.read_config(config_file(tmp_path, {"city": "cologne", "future_lineages": ""}))["future_lineages"] is None
    assert "lineage `H3N2,H1N1,BVic`" in run.future_note(config) and "to 2027-05-23" in run.future_note(config)
    assert run.future_note(run.read_config(config_file(tmp_path, {"city": "cologne"}))) is None


def test_gamma_is_rounded_to_the_grid(tmp_path):
    config = run.read_config(config_file(tmp_path, {"city": "cologne", "gamma": 0.15000000000000002}))
    assert config["gamma"] == 0.15
    assert run.read_config(config_file(tmp_path, {"city": "cologne", "gamma": 1}))["gamma"] == 1.0


@pytest.mark.parametrize("raw, message", [
    ({}, "city must be one of"),
    ({"city": "hamburg"}, "city must be one of"),
    ({"city": "cologne", "horizon": 3}, "unknown parameters ['horizon']"),
    ({"city": "cologne", "prediction_length": 0}, "prediction_length must be an integer from 1 to 660"),
    ({"city": "cologne", "prediction_length": 661}, "prediction_length must be an integer from 1 to 660"),
    ({"city": "cologne", "prediction_length": 4.0}, "prediction_length must be an integer"),
    ({"city": "cologne", "seeds": True}, "seeds must be an integer"),
    ({"city": "cologne", "seeds": 11}, "seeds must be an integer from 1 to 10"),
    ({"city": "cologne", "tasks": 0}, "tasks must be an integer"),
    ({"city": "cologne", "gamma": 0.07}, "gamma must be a multiple of 0.05"),
    ({"city": "cologne", "gamma": 1.55}, "gamma must be a multiple of 0.05"),
    ({"city": "cologne", "gamma": "1.0"}, "gamma must be a multiple of 0.05"),
    ({"city": "cologne", "vaccination": "no"}, "vaccination must be true or false"),
    ({"city": "cologne", "dry_run": 1}, "dry_run must be true or false"),
    ({"city": "cologne", "resume": "yes"}, "resume must be true or false"),
    ({"city": "cologne", "keep_snapshots": 1}, "keep_snapshots must be true or false"),
    ({"city": "cologne", "snapshot_at": 700}, "snapshot_at needs resume"),
    ({"city": "cologne", "resume": True, "snapshot_at": -1}, "snapshot_at must be an integer from 1 to 4619"),
    ({"city": "cologne", "resume": True, "snapshot_at": 4620}, "snapshot_at must be an integer from 1 to 4619"),
    ({"city": "cologne", "resume": True, "snapshot_at": True}, "snapshot_at must be an integer"),
    ({"city": "cologne", "resume_from": "Q1794860351655"}, "resume_from needs resume"),
    ({"city": "cologne", "resume": True, "resume_from": "1794860351655"}, "resume_from must be the QID"),
    ({"city": "cologne", "resume": True, "resume_from": 1794860351655}, "resume_from must be the QID"),
    ({"city": "cologne", "prediction_length": 243, "future_lineages": "H5N1"}, "future_lineages must list"),
    ({"city": "cologne", "prediction_length": 243, "future_lineages": ["H3N2"]}, "future_lineages must be a string"),
    ({"city": "cologne", "future_lineages": "H3N2"}, "future_lineages needs prediction_length above 190"),
])
def test_bad_config(tmp_path, raw, message):
    with pytest.raises(run.ConfigError, match=None) as e:
        run.read_config(config_file(tmp_path, raw))
    assert message in str(e.value)


@pytest.mark.parametrize("content, message", [
    ("{not json", "not valid JSON"),
    ("[1, 2]", "must be a JSON object"),
])
def test_unreadable_config(tmp_path, content, message):
    with pytest.raises(run.ConfigError) as e:
        run.read_config(config_file(tmp_path, content))
    assert message in str(e.value)


def test_missing_config(tmp_path):
    with pytest.raises(run.ConfigError, match="not found"):
        run.read_config(tmp_path / "config.json")


def test_check_config_cli(tmp_path):
    good = config_file(tmp_path, {"city": "cologne", "prediction_length": 4})
    result = subprocess.run([sys.executable, str(ROOT / "src" / "run.py"), "--check-config", str(good)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["prediction_length"] == 4

    bad = config_file(tmp_path, {"city": "hamburg"})
    result = subprocess.run([sys.executable, str(ROOT / "src" / "run.py"), "--check-config", str(bad)],
                            capture_output=True, text=True)
    assert result.returncode == 1
    assert result.stderr.startswith("ERROR: city must be one of")


# --- card and code agree --------------------------------------------------------------------------------------------

def test_card_parameters_match_the_code():
    assert set(PARAMETERS) == set(run.DEFAULTS) | {"city"}
    assert CARD["episerve:parameters"]["required"] == ["city"]
    # the card cannot declare null (model-card v1); read_config maps these to None
    unset = {"snapshot_at": 0, "resume_from": "", "import_shares": "", "future_lineages": ""}
    for name, default in run.DEFAULTS.items():
        assert PARAMETERS[name]["default"] == (unset[name] if default is None else default), name


def test_card_bounds_match_the_code():
    assert PARAMETERS["city"]["enum"] == sorted(prepare_inputs.CITIES, reverse=True)
    assert PARAMETERS["prediction_length"]["maximum"] == run.MAX_WEEKS == CARD["episerve:task"]["maxHorizon"]
    assert PARAMETERS["seeds"]["maximum"] == run.MAX_SEEDS == PARAMETERS["tasks"]["maximum"]
    # an enum, not multipleOf 0.05: the API checks multipleOf in floating point and refuses e.g. 0.7 (0.7 / 0.05 = 13.999...)
    assert PARAMETERS["gamma"]["enum"] == run.GAMMA_GRID and "multipleOf" not in PARAMETERS["gamma"]
    assert PARAMETERS["import_per_day"]["maximum"] == run.MAX_IMPORT_PER_DAY
    assert PARAMETERS["prediction_length"]["default"] == run.KNOWN_WEEKS
    assert PARAMETERS["snapshot_at"]["maximum"] == run.MAX_WEEKS * 7 - 1
    # the last day of the longest run is MultiSeasonHorizon.MAX_END of matsim-episim, the end of the window of 2034/35
    import constant_import
    assert run.START + run.datetime.timedelta(days=run.MAX_WEEKS * 7 - 1) == constant_import.window(2034)[1]
    assert CARD["episerve:task"]["parameterRoles"] == {"horizon": "prediction_length"}


def test_card_inputs_match_the_code():
    files = [i["file"] for i in CARD["episerve:inputs"]]
    assert files == [prepare_inputs.IFSG_FILE, prepare_inputs.FLUNET_FILE, prepare_inputs.KVIS_FILE, prepare_inputs.SARI_FILE]
    assert all(not i["required"] for i in CARD["episerve:inputs"])
