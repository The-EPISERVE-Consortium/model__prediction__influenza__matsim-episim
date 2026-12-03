"""The constant import (import_per_day, import_shares)."""
from __future__ import annotations

import datetime
import json

import pytest

import constant_import
import run

START = datetime.date(2022, 9, 26)


def config_xml(tmp_path, maps: dict[str, dict[str, int]]):
    value = "|".join(name + ">" + ";".join(f"{d}={n}" for d, n in m.items()) for name, m in maps.items())
    path = tmp_path / "config.xml"
    path.write_text(f'<config>\n\t\t<param name="infectionsPerDay" value="{value}" />\n</config>\n', encoding="utf-8")
    return path


def generated(tmp_path, days=20):
    """A generator-like import: daily entries, H3N2 4 a day and BVic 1 a day, both until day `days`."""
    dates = [str(START + datetime.timedelta(days=i)) for i in range(days)]
    return config_xml(tmp_path, {"SARS_CoV_2": {str(START): 0},
                                 "BVic": {d: 1 for d in dates},
                                 "H3N2_2022_23": {d: 4 for d in dates},
                                 "H3N2K_2025_26": {d: 0 for d in dates}})


def test_constant_split_with_carried_fractions(tmp_path):
    path = generated(tmp_path)
    info = constant_import.apply(path, 2.5, {"H3N2_2022_23": 80, "BVic": 20}, START, 10)
    maps = constant_import.read_maps(constant_import.PARAM.search(path.read_text()).group(2))
    assert info["agents"] == {"BVic": 5, "H3N2_2022_23": 20, "H3N2K_2025_26": 0}
    assert sum(maps["H3N2_2022_23"].values()) == 20 and sum(maps["BVic"].values()) == 5
    # zero after the simulated period, but the entries of the generator stay
    assert len(maps["BVic"]) == 20 and all(n == 0 for d, n in maps["BVic"].items() if d >= START + datetime.timedelta(days=10))
    assert maps["SARS_CoV_2"] == {START: 0}


def test_default_split_is_that_of_the_generated_import(tmp_path):
    info = constant_import.apply(generated(tmp_path), 10, None, START, 10)
    assert info["shares_percent"] == {"BVic": 20.0, "H3N2_2022_23": 80.0}
    assert info["agents"]["H3N2_2022_23"] == 80 and info["agents"]["BVic"] == 20


def test_days_beyond_the_generated_map_get_entries(tmp_path):
    path = generated(tmp_path, days=5)
    constant_import.apply(path, 1, {"BVic": 100}, START, 8)
    maps = constant_import.read_maps(constant_import.PARAM.search(path.read_text()).group(2))
    assert sum(maps["BVic"].values()) == 8 and len(maps["BVic"]) == 8


def test_unknown_strain(tmp_path):
    with pytest.raises(constant_import.ConstantImportError, match="does not have"):
        constant_import.apply(generated(tmp_path), 1, {"H5N1": 100}, START, 10)


@pytest.mark.parametrize("text, message", [
    ("H3N2_2022_23=80,BVic=10", "sum to 100"),
    ("H3N2_2022_23:80", "must look like"),
    ("BVic=50,BVic=50", "twice"),
])
def test_bad_shares(text, message):
    with pytest.raises(constant_import.ConstantImportError, match=message):
        constant_import.parse_shares(text)


def test_config_validation(tmp_path):
    def read(raw):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"city": "cologne", **raw}), encoding="utf-8")
        return run.read_config(path)

    assert read({"import_per_day": 5, "import_shares": "H3N2_2022_23=81.6,BVic=18.4"})["import_per_day"] == 5
    assert read({"import_shares": ""})["import_shares"] is None
    with pytest.raises(run.ConfigError, match="needs import_per_day"):
        read({"import_shares": "BVic=100"})
    with pytest.raises(run.ConfigError, match="import_per_day must be"):
        read({"import_per_day": -1})
    with pytest.raises(run.ConfigError, match="sum to 100"):
        read({"import_per_day": 1, "import_shares": "BVic=50"})
