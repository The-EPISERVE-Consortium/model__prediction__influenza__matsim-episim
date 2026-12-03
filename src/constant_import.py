"""Constant import (config parameters import_per_day and import_shares).

The generator writes the import of the scenario as one dated map per strain in `infectionsPerDay` of config.xml, shaped
by the weekly notifications. With import_per_day > 0 the run replaces it after the generator: every simulated day imports
the same number of agents (of the 25 % sample), split between the strains by fixed percentages; fractions are carried
from day to day, so the totals are exact. All other strains and all days after the simulated period get 0. Every strain
keeps an entry for every day of the map, because the model seeds one infection a day before the first entry of a strain
and keeps the last value after its last one.

Without import_shares the split is that of the generated import over the simulated period: for the first season of
Cologne (prediction_length 33) about H3N2_2022_23 81.6 % and BVic 18.4 %.
"""
from __future__ import annotations

import datetime
import re
from pathlib import Path

PARAM = re.compile(r'(<param name="infectionsPerDay" value=")([^"]*)(")')
SHARES = re.compile(r"^\s*([A-Za-z0-9_]+\s*=\s*[0-9]+(\.[0-9]+)?\s*)(,\s*[A-Za-z0-9_]+\s*=\s*[0-9]+(\.[0-9]+)?\s*)*$")
IGNORED = "SARS_CoV_2"  # the generator's zero map for the COVID strain, kept as it is


class ConstantImportError(ValueError):
    pass


def parse_shares(text: str) -> dict[str, float]:
    """'H3N2_2022_23=81.6,BVic=18.4' -> {strain: percent}; the percentages have to sum to 100."""
    if not SHARES.match(text):
        raise ConstantImportError(f"import_shares must look like 'H3N2_2022_23=81.6,BVic=18.4', got {text!r}")
    shares: dict[str, float] = {}
    for part in text.split(","):
        name, value = (s.strip() for s in part.split("="))
        if name in shares:
            raise ConstantImportError(f"import_shares names {name} twice")
        shares[name] = float(value)
    if abs(sum(shares.values()) - 100) > 0.01:
        raise ConstantImportError(f"import_shares must sum to 100, got {sum(shares.values()):g}")
    return shares


def read_maps(value: str) -> dict[str, dict[datetime.date, int]]:
    maps = {}
    for part in value.split("|"):
        name, entries = part.split(">", 1)
        maps[name] = {datetime.date.fromisoformat(d): int(n) for d, n in (e.split("=") for e in entries.split(";"))}
    return maps


def apply(config_xml: Path, per_day: float, shares: dict[str, float] | None, start: datetime.date,
          days: int) -> dict:
    """Replaces the import of config_xml by a constant one over the days from start; returns what was done."""
    text = config_xml.read_text(encoding="utf-8")
    match = PARAM.search(text)
    if not match:
        raise RuntimeError(f"no infectionsPerDay in {config_xml.name}")
    maps = read_maps(match.group(2))
    end = start + datetime.timedelta(days=days - 1)
    strains = [s for s in maps if s != IGNORED]

    if shares is None:
        # the split of the generated import over the simulated period
        totals = {s: sum(n for d, n in maps[s].items() if start <= d <= end) for s in strains}
        whole = sum(totals.values())
        if whole == 0:
            raise RuntimeError("the generated import is zero in the simulated period; give import_shares")
        shares = {s: 100.0 * t / whole for s, t in totals.items() if t > 0}
    unknown = sorted(set(shares) - set(strains))
    if unknown:
        raise ConstantImportError(f"import_shares names strains {unknown} that the scenario does not have; it has {strains}")

    parts, issued_total = [], {}
    for name, schedule in maps.items():
        if name == IGNORED:
            parts.append(name + ">" + ";".join(f"{d}={n}" for d, n in sorted(schedule.items())))
            continue
        rate = per_day * shares.get(name, 0.0) / 100.0
        expected, issued, entries = 0.0, 0, []
        for day in sorted(set(schedule) | {start + datetime.timedelta(days=i) for i in range(days)}):
            n = 0
            if start <= day <= end:
                expected += rate
                n = round(expected) - issued
                issued += n
            entries.append(f"{day}={n}")
        issued_total[name] = issued
        parts.append(name + ">" + ";".join(entries))

    config_xml.write_text(text[:match.start(2)] + "|".join(parts) + text[match.end(2):], encoding="utf-8")
    return {"per_day": per_day, "shares_percent": {s: round(v, 2) for s, v in shares.items()},
            "from": start.isoformat(), "to": end.isoformat(), "agents": issued_total}
