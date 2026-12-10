"""Constant import (config parameters import_per_day and import_shares).

The generator writes the import of the scenario as one dated map per strain in `infectionsPerDay` of config.xml, shaped
by the weekly notifications. With import_per_day > 0 the run replaces it after the generator: every simulated day imports
the same number of agents (of the 25 % sample), split between the strains by fixed percentages; fractions are carried
from day to day, so the totals are exact. All other strains and all days after the simulated period get 0. Every strain
keeps an entry for every day of the map, because the model seeds one infection a day before the first entry of a strain
and keeps the last value after its last one.

Without import_shares the import follows the seasons of the generated one (the windows of MultiSeasonImport of
matsim-episim, Monday of KW39 to Sunday of KW20, for any year): every simulated day inside a season window imports N agents, split
between the strains as the generated import of that season within the simulated period (first season of Cologne: about
H3N2_2022_23 81.6 % and BVic 18.4 %), and the days between the windows (the summers) import none, as in the generated
import. So a multi-season run imports each strain only in its season; a season after 2025/26 has one strain, which gets all
of it. With import_shares every simulated day imports N agents with that one split.
"""
from __future__ import annotations

import datetime
import re
from pathlib import Path

PARAM = re.compile(r'(<param name="infectionsPerDay" value=")([^"]*)(")')
SHARES = re.compile(r"^\s*([A-Za-z0-9_]+\s*=\s*[0-9]+(\.[0-9]+)?\s*)(,\s*[A-Za-z0-9_]+\s*=\s*[0-9]+(\.[0-9]+)?\s*)*$")
IGNORED = "SARS_CoV_2"  # the generator's zero map for the COVID strain, kept as it is

def window(year: int) -> tuple[datetime.date, datetime.date]:
    """The import window of the season starting in year, as MultiSeasonImport.window of matsim-episim: the Monday of ISO
    week 39 to the Sunday of ISO week 20 of the next year."""
    return datetime.date.fromisocalendar(year, 39, 1), datetime.date.fromisocalendar(year + 1, 20, 7)


def season_name(year: int) -> str:
    return f"{year}/{(year + 1) % 100:02d}"


def seasons(first: datetime.date, last: datetime.date) -> list[tuple[str, datetime.date, datetime.date]]:
    """The seasons (name, first and last day of the window) whose window overlaps the days first to last."""
    found = []
    for year in range(first.year - 1, last.year + 1):
        start, end = window(year)
        if start <= last and end >= first:
            found.append((season_name(year), start, end))
    return found


# the four seasons with data, the windows of MultiSeasonImport.SEASONS
SEASONS = seasons(datetime.date(2022, 9, 26), datetime.date(2026, 5, 17))


def season_of(day: datetime.date) -> str | None:
    """Name of the season window holding the day; None between the windows."""
    for name, first, last in seasons(day, day):
        if first <= day <= last:
            return name
    return None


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

    seasonal: dict[str, dict[str, float]] | None = None
    if shares is None:
        # per season window: the split of the generated import of that season within the simulated period
        seasonal = {}
        for name, first, last in seasons(start, end):
            low, high = max(first, start), min(last, end)
            if low > high:
                continue
            totals = {s: sum(n for d, n in maps[s].items() if low <= d <= high) for s in strains}
            whole = sum(totals.values())
            if whole == 0:
                raise RuntimeError(f"the generated import is zero in season {name} of the simulated period; give import_shares")
            seasonal[name] = {s: 100.0 * t / whole for s, t in totals.items() if t > 0}
        if not seasonal:
            raise RuntimeError("the simulated period lies outside the influenza seasons; give import_shares")
    else:
        unknown = sorted(set(shares) - set(strains))
        if unknown:
            raise ConstantImportError(f"import_shares names strains {unknown} that the scenario does not have; it has {strains}")

    def share(strain: str, day: datetime.date) -> float:
        if seasonal is None:
            return shares.get(strain, 0.0)
        season = season_of(day)
        return 0.0 if season is None else seasonal[season].get(strain, 0.0)

    parts, issued_total = [], {}
    for name, schedule in maps.items():
        if name == IGNORED:
            parts.append(name + ">" + ";".join(f"{d}={n}" for d, n in sorted(schedule.items())))
            continue
        expected, issued, entries = 0.0, 0, []
        for day in sorted(set(schedule) | {start + datetime.timedelta(days=i) for i in range(days)}):
            n = 0
            if start <= day <= end:
                expected += per_day * share(name, day) / 100.0
                n = round(expected) - issued
                issued += n
            entries.append(f"{day}={n}")
        issued_total[name] = issued
        parts.append(name + ">" + ";".join(entries))

    config_xml.write_text(text[:match.start(2)] + "|".join(parts) + text[match.end(2):], encoding="utf-8")
    if seasonal is None:
        percent: dict = {s: round(v, 2) for s, v in shares.items()}
    else:
        percent = {season: {s: round(v, 2) for s, v in split.items()} for season, split in seasonal.items()}
    return {"per_day": per_day, "by_season": seasonal is not None, "shares_percent": percent,
            "from": start.isoformat(), "to": end.isoformat(), "agents": issued_total}
