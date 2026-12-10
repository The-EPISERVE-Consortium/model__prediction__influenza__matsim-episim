"""Model run of the multi-season influenza scenarios (Cologne, Berlin) on the EPISERVE platform.

Contract of the platform's model-runner: inputs and config.json in /work/input, everything written to /work/output is
stored with the run. The model card is model-card.json in the root of the repository. The Java model (episim.jar) and the
scenarios come from the matsim-episim commit pinned in episim.ref.

    python src/run.py                      the run (what the model-runner starts)
    python src/run.py --check-config FILE  validates a config.json and prints it with the defaults, without running

The simulation always starts on 2022-09-26 (Monday of ISO week 39/2022) and runs prediction_length weeks. The four seasons
2022/23 to 2025/26 (190 weeks, up to 2026-05-17) have data; a longer run goes on to at most 2035-05-20 (660 weeks) with one
season a year whose strain is a new variant of the lineage future_lineages gives for it, the mean import of the seasons with
data (or the constant import), no vaccination, the school holidays of the last complete school year repeated and the average
weather year where there is no weather (see MultiSeasonHorizon of matsim-episim). The output is the simulated weekly
epidemic, one series per seed, summarised as mean and 10th/90th percentile over the seeds.

Steps: rebuild the scenario data from the EPISERVE inputs (prepare_inputs) and, with fetch_external, the holidays and the
weather from their public APIs (external), with resume_from fetch the snapshots of a previous run from DOIP (snapshots),
write config, progression and policy (GenerateInfluenzaConfig), simulate (RunInfluenzaGamma), convert (outputs). The
mobility (events) and the population are read from the public VSP SVN at run time, so the container needs internet access.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

import constant_import
import external
import outputs
import prepare_inputs
import snapshots

APP = Path(os.environ.get("EPISIM_HOME", "/opt/episim"))
WORK = Path(os.environ.get("EPISERVE_WORK", "/work"))
JAR = APP / "episim.jar"

START = datetime.date(2022, 9, 26)
KNOWN_WEEKS = 190  # 1,330 days, 2022-09-26 to 2026-05-17: the four seasons with data
MAX_WEEKS = 660  # 4,620 days, to 2035-05-20 (MultiSeasonHorizon.MAX_END of matsim-episim)
LINEAGES = {"H3N2": "H3N2", "H1N1": "H1N1", "H1N1PDM09": "H1N1", "BVIC": "BVic", "B": "BVic"}
MAX_SEEDS = 10   # @GenerateSeeds of RunInfluenzaGamma
GAMMA_GRID = [round(0.05 * i, 2) for i in range(1, 31)]

GENERATORS = {
    "cologne": ("org.matsim.episim.run.scenarios.cologne.GenerateInfluenzaConfig", "cologne-multiseason"),
    "berlin": ("org.matsim.episim.run.scenarios.berlin.GenerateInfluenzaConfig", "berlin-multiseason"),
}

DEFAULTS = {"prediction_length": KNOWN_WEEKS, "seeds": 2, "gamma": 0.5, "vaccination": True, "tasks": 1, "dry_run": False,
            "resume": False, "snapshot_at": None, "keep_snapshots": False, "fetch_external": False,
            "resume_from": None, "import_per_day": 0, "import_shares": None, "future_lineages": None}
MAX_IMPORT_PER_DAY = 1000
LOG_FILE = "model.log"  # the whole log of the run in /work/output; the platform keeps only a cut run.log


class ConfigError(Exception):
    pass


def log(message: str) -> None:
    print(f"[episerve] {message}", flush=True)


def read_config(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"{path} not found")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"config.json is not valid JSON: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError("config.json must be a JSON object")

    unknown = sorted(set(raw) - set(DEFAULTS) - {"city"})
    if unknown:
        raise ConfigError(f"unknown parameters {unknown}; allowed: city, {', '.join(DEFAULTS)}")
    config = {**DEFAULTS, **raw}

    city = config.get("city")
    if city not in prepare_inputs.CITIES:
        raise ConfigError(f"city must be one of {sorted(prepare_inputs.CITIES)}, got {city!r}")

    def integer(name, low, high):
        value = config[name]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError(f"{name} must be an integer from {low} to {high}, got {value!r}")

    integer("prediction_length", 1, MAX_WEEKS)
    integer("seeds", 1, MAX_SEEDS)
    integer("tasks", 1, MAX_SEEDS)
    gamma = config["gamma"]
    if isinstance(gamma, bool) or not isinstance(gamma, (int, float)) \
            or not any(math.isclose(gamma, g, abs_tol=1e-9) for g in GAMMA_GRID):
        raise ConfigError(f"gamma must be a multiple of 0.05 from 0.05 to 1.50, got {gamma!r}")
    config["gamma"] = round(float(gamma), 2)
    for name in ("vaccination", "dry_run", "resume", "keep_snapshots", "fetch_external"):
        if not isinstance(config[name], bool):
            raise ConfigError(f"{name} must be true or false, got {config[name]!r}")

    # the card's defaults 0 and "" mean "not set", like null or leaving the key out
    if config["snapshot_at"] == 0 and not isinstance(config["snapshot_at"], bool):
        config["snapshot_at"] = None
    if config["resume_from"] == "":
        config["resume_from"] = None

    snapshot_at = config["snapshot_at"]
    if snapshot_at is not None:
        if isinstance(snapshot_at, bool) or not isinstance(snapshot_at, int) or not 1 <= snapshot_at < MAX_WEEKS * 7:
            raise ConfigError(f"snapshot_at must be an integer from 1 to {MAX_WEEKS * 7 - 1}, got {snapshot_at!r}")
        if not config["resume"]:
            raise ConfigError("snapshot_at needs resume: true")

    # constant import: 0 keeps the import of the generator, "" takes the split of that import
    if config["import_shares"] == "":
        config["import_shares"] = None
    per_day = config["import_per_day"]
    if isinstance(per_day, bool) or not isinstance(per_day, (int, float)) or not 0 <= per_day <= MAX_IMPORT_PER_DAY:
        raise ConfigError(f"import_per_day must be a number from 0 to {MAX_IMPORT_PER_DAY}, got {per_day!r}")
    if config["import_shares"] is not None:
        if not isinstance(config["import_shares"], str):
            raise ConfigError(f"import_shares must be a string such as 'H3N2_2022_23=81.6,BVic=18.4', got {config['import_shares']!r}")
        if per_day == 0:
            raise ConfigError("import_shares needs import_per_day > 0")
        try:
            constant_import.parse_shares(config["import_shares"])
        except constant_import.ConstantImportError as e:
            raise ConfigError(str(e)) from e

    # the lineage of each season after 2025/26; "" or null: A(H3N2) for all
    if config["future_lineages"] == "":
        config["future_lineages"] = None
    if config["future_lineages"] is not None:
        config["future_lineages"] = parse_lineages(config["future_lineages"])
        if config["prediction_length"] <= KNOWN_WEEKS:
            raise ConfigError(f"future_lineages needs prediction_length above {KNOWN_WEEKS} (a season after 2025/26)")

    resume_from = config["resume_from"]
    if resume_from is not None:
        if not isinstance(resume_from, str) or not snapshots.QID.match(resume_from):
            raise ConfigError(f"resume_from must be the QID of an EPISERVE run such as Q1794860351655, got {resume_from!r}")
        if not config["resume"]:
            raise ConfigError("resume_from needs resume: true")
    return config


def parse_lineages(value) -> str:
    """'h3n2, H1N1,B' -> 'H3N2,H1N1,BVic', the argument of the generator."""
    if not isinstance(value, str):
        raise ConfigError(f"future_lineages must be a string such as 'H3N2,H1N1', got {value!r}")
    parts = [p.strip() for p in value.split(",")]
    if not parts or any(p.upper() not in LINEAGES for p in parts):
        raise ConfigError(f"future_lineages must list H3N2, H1N1 or BVic separated by commas, got {value!r}")
    return ",".join(LINEAGES[p.upper()] for p in parts)


def horizon_arguments(config: dict) -> list[str]:
    """Generator arguments of a run beyond the four seasons with data: its last day and the lineages of the later seasons."""
    weeks = config["prediction_length"]
    if weeks <= KNOWN_WEEKS:
        return []
    end = START + datetime.timedelta(days=weeks * 7 - 1)
    arguments = ["--horizon-end", end.isoformat()]
    if config["future_lineages"] is not None:
        arguments += ["--future-lineages", config["future_lineages"]]
    return arguments


def future_note(config: dict) -> str | None:
    """The line of notes.md on the seasons after 2025/26 of a run beyond the four seasons with data."""
    if config["prediction_length"] <= KNOWN_WEEKS:
        return None
    end = START + datetime.timedelta(days=config["prediction_length"] * 7 - 1)
    lineages = config["future_lineages"] or "H3N2"
    return (f"- Seasons after 2025/26 (to {end}): scenarios, not forecasts. Each has one new strain of the lineage "
            f"`{lineages}` (in season order, the last one for later seasons), related by 0.4 to the strain before it in its "
            "lineage; no vaccination, the school holidays of the last complete school year repeated, the average weather "
            "year after the last day with weather.")


def check_vaccination(config_xml: Path, vaccination: bool) -> None:
    """Guards against a matsim-episim commit whose generator ignores --without-vaccination."""
    present = '<module name="seasonalVaccination"' in config_xml.read_text(encoding="utf-8")
    if present != vaccination:
        raise RuntimeError(f"{config_xml.name} {'has' if present else 'lacks'} the seasonalVaccination module although "
                           f"vaccination is {str(vaccination).lower()}; does the matsim-episim commit of episim.ref "
                           "support --without-vaccination?")


def java(*args: str, cwd: Path, env: dict | None = None) -> None:
    """Runs a class of episim.jar; its stdout and stderr go line by line through sys.stdout, so they reach LOG_FILE."""
    command = ["java", "-cp", str(JAR), *args]
    log("$ " + " ".join(command))
    with subprocess.Popen(command, cwd=cwd, env={**os.environ, **(env or {})}, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1) as process:
        for line in process.stdout:
            sys.stdout.write(line)
        sys.stdout.flush()
        returncode = process.wait()
    if returncode != 0:
        raise RuntimeError(f"{args[0]} failed with exit code {returncode}")


class Tee:
    """A text stream that writes to several streams, flushing each write (the log has to survive a killed pod)."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
            stream.flush()
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def with_log(entry) -> int:
    """Runs entry() with stdout and stderr copied into /work/output/LOG_FILE (appended), the error line included."""
    output_dir = WORK / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    with open(output_dir / LOG_FILE, "a", encoding="utf-8") as file:
        stdout, stderr = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = Tee(stdout, file), Tee(stderr, file)
        try:
            return entry()
        except BaseException:
            traceback.print_exc()  # while stderr still reaches the log; the interpreter then exits as before
            raise
        finally:
            sys.stdout, sys.stderr = stdout, stderr


def main() -> int:
    input_dir, output_dir, run_dir = WORK / "input", WORK / "output", WORK / "run"
    started = datetime.datetime.now(datetime.UTC)
    config = read_config(input_dir / "config.json")
    city = prepare_inputs.CITIES[config["city"]]
    iterations = config["prediction_length"] * 7
    log(f"config {config}: {iterations} days from {START} to {START + datetime.timedelta(days=iterations - 1)}")

    snapshot_input = input_dir / "snapshot"
    if config["resume_from"] is not None:
        if snapshot_input.exists():
            raise ConfigError(f"resume_from is set and {snapshot_input} exists too; give only one of the two")
        snapshot_input = run_dir / "snapshot"  # filled from DOIP below, after run_dir is created
    elif config["resume"] and not snapshot_input.is_dir():
        raise ConfigError(f"resume is true but {snapshot_input} is missing")

    # a writable copy of the scenarios; the generator reads and writes relative to the working directory
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)
    shutil.copytree(APP / "Scenarios", run_dir / "Scenarios")
    scenario = run_dir / "Scenarios" / city.folder

    origin = prepare_inputs.prepare(input_dir, scenario, city)
    if config["fetch_external"]:
        # holidays and weather from their public APIs; raw responses kept in the output (see external.py)
        origin.update(external.fetch(scenario, city, output_dir / "external",
                                     until=START + datetime.timedelta(days=iterations - 1)))
    if config["resume_from"] is not None:
        # the snapshots of a previous run, from the public DOIP repository instead of an input (see snapshots.py)
        build = (APP / "BUILD_INFO").read_text(encoding="utf-8") if (APP / "BUILD_INFO").exists() else None
        origin.update(snapshots.fetch(config, iterations, snapshot_input, build, log=log))
    for file, source in origin.items():
        log(f"{file}: {source}")

    generator, scenario_arg = GENERATORS[city.key]
    java(generator, scenario_arg, *([] if config["vaccination"] else ["--without-vaccination"]), *horizon_arguments(config),
         cwd=run_dir)
    check_vaccination(scenario / "config.xml", config["vaccination"])
    extra = {}
    if config["import_per_day"] > 0:
        shares = None if config["import_shares"] is None else constant_import.parse_shares(config["import_shares"])
        extra["constant_import"] = constant_import.apply(scenario / "config.xml", float(config["import_per_day"]), shares,
                                                         START, iterations)
        log(f"constant import: {extra['constant_import']}")

    output_dir.mkdir(parents=True, exist_ok=True)
    if config["dry_run"]:
        # everything but the simulation: no events from the SVN, no network, seconds instead of hours
        log("dry_run: config generated, simulation skipped")
        copy_scenario(scenario, output_dir / "scenario")
        write_run_info(output_dir, config, city, iterations, origin, started, {"dry_run": True, **extra})
        log(f"done, output in {output_dir}")
        return 0

    batch_args = ["--scenario", f"Scenarios/{city.folder}", "--seeds", str(config["seeds"]),
                  "--gamma", f"{config['gamma']:.2f}", "--tasks", str(config["tasks"])]
    if config["prediction_length"] < KNOWN_WEEKS:
        # a run beyond the four seasons ends with the horizon of its generated scenario.yaml
        batch_args += ["--iterations", str(iterations)]
    if config["resume"]:
        batch_args += ["--snapshot-dir", str(snapshot_input)]
        if config["snapshot_at"] is not None:
            batch_args += ["--snapshot-at", str(config["snapshot_at"])]
    java("org.matsim.episim.run.batch.RunInfluenzaGamma", *batch_args, cwd=run_dir,
         env={"EPISIM_OUTPUT": str(run_dir / "batch")})

    batch = sorted(p for p in (run_dir / "batch").glob("*/*") if (p / "output").is_dir())
    if not batch:
        raise RuntimeError(f"no batch output below {run_dir / 'batch'}")
    batch = batch[-1]

    summary = outputs.write(batch / "output", city.district, output_dir)
    log(f"converted {summary['seeds']} seed(s), {summary['weeks']} weeks")

    if config["keep_snapshots"]:
        kept = copy_snapshots(batch / "output", output_dir / "snapshot")
        log(f"kept {kept} snapshot(s) in {output_dir / 'snapshot'} for a later resume")

    copy_viewer_package(batch / "output-vis-no-seeds", output_dir)
    annotate_viewer(output_dir, extra.get("constant_import"), city, origin, future_note(config))
    copy_scenario(scenario, output_dir / "scenario")
    write_run_info(output_dir, config, city, iterations, origin, started, {**summary, **extra})
    log(f"done, output in {output_dir}")
    return 0


def copy_snapshots(run_output: Path, target: Path) -> int:
    """Copies every seed's episim-snapshot-*.zip (RunInfluenzaGamma --snapshot-dir) into target/<seed folder>/, so a
    later run can resume from this one with "resume": true and this output's snapshot/ as its /work/input/snapshot."""
    count = 0
    for folder in sorted(p for p in run_output.iterdir() if p.is_dir()):
        snapshots = sorted(folder.glob("episim-snapshot-*.zip"))
        if not snapshots:
            continue
        destination = target / folder.name
        destination.mkdir(parents=True, exist_ok=True)
        for snapshot in snapshots:
            shutil.copy2(snapshot, destination / snapshot.name)
            count += 1
    return count


def copy_viewer_package(package: Path, output_dir: Path) -> None:
    """Copies the covid-sim viewer package unpacked into the root of the output.

    The viewer finds an EPISERVE run by metadata.yaml at the root of the output and reads the other files (_info.txt,
    summaries/*.zip, observed/, notes.md) relative to it. Its EPISERVE route also requires graphStartDate, which the
    package of matsim-episim-libs does not write; it is set to defaultStartDate.
    """
    if not (package / "metadata.yaml").is_file():
        raise RuntimeError(f"no viewer package in {package}")
    for source in sorted(package.rglob("*")):
        target = output_dir / source.relative_to(package)
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif target.exists():
            raise RuntimeError(f"viewer package file {target.relative_to(output_dir)} collides with a model output")
        else:
            shutil.copy2(source, target)

    metadata = output_dir / "metadata.yaml"
    text = metadata.read_text(encoding="utf-8")
    if not re.search(r"^graphStartDate:", text, re.MULTILINE):
        start = re.search(r"^defaultStartDate:\s*(\S+)", text, re.MULTILINE)
        if start:
            metadata.write_text(text.rstrip("\n") + f"\ngraphStartDate: {start.group(1)}\n", encoding="utf-8")


def import_values(constant: dict | None) -> dict[str, str]:
    """The import of the run as the viewer shows it: per day and split, or the notification-driven default.

    No commas (the viewer guesses the delimiter of _info.txt) and no trailing % (the viewer reads that as a share)."""
    if constant is None:
        return {"importPerDay": "notifications", "importShares": "sentinel subtypes"}
    def split(shares: dict) -> str:
        return " / ".join(f"{strain} {share:g}" for strain, share in shares.items())

    percent = constant["shares_percent"]
    if constant.get("by_season"):
        # per season, only inside the season windows: "2022/23: H3N2_2022_23 81.6 / BVic 18.4 | 2023/24: ..."
        shares = " | ".join(f"{season}: {split(s)}" for season, s in percent.items())
    else:
        shares = split(percent)
    return {"importPerDay": f"{constant['per_day']:g}", "importShares": shares}


def _measure_item(text: str, measure: str) -> tuple[str, int] | None:
    """Indent and end offset of the list item of metadata.yaml with "measure: <measure>" among its own keys, whatever
    their order (the generator writes "- title: ..." first)."""
    lines = text.splitlines(keepends=True)
    offset = 0
    for i, line in enumerate(lines):
        item = re.match(r"( *)- ", line)
        if item:
            indent = item.group(1)
            end = i + 1
            while end < len(lines) and lines[end].startswith(indent + "  "):
                end += 1
            own = [line.rstrip("\n")] + [x.rstrip("\n") for x in lines[i + 1:end]]
            if f"{indent}- measure: {measure}" in own or f"{indent}  measure: {measure}" in own:
                return indent, offset + sum(len(x) for x in lines[i:end])
        offset += len(line)
    return None


OBSERVED_HEADING = "## Observed data"
RKI_IFSG = "https://github.com/robert-koch-institut/Influenzafaelle_in_Deutschland"
RKI_SARI = "https://robert-koch-institut.github.io/SARI-Hospitalisierungsinzidenz/"
SARI_SHARE_PAPER = "https://link.springer.com/article/10.1007/s40121-026-01384-7"


def _dataset(origin: dict[str, str], file: str, qid: str) -> str:
    link = f"[EPISERVE {qid}](https://data.episerve.zib.de/dataset/{qid.lower()})"
    return link if origin.get(file, "").startswith("/work/input/") else f"extract baked into the image ({link})"


def observed_references(city: prepare_inputs.City, origin: dict[str, str]) -> str:
    """Section of notes.md (shown at the top of the viewer) on the observed series drawn next to the model."""
    pi = prepare_inputs
    shares = " / ".join(f"{100 * pi.INFLUENZA_SHARE[g] / (1 - pi.UNSPECIFIC_SHARE[g]):.1f} %" for g in ("0-4", "15-34", "60-79"))
    ifsg = f"RKI, [Influenzafälle in Deutschland]({RKI_IFSG}); {_dataset(origin, city.ifsg_file, 'Q8399965930733')}"
    sari = f"RKI ICOSARI, [SARI-Hospitalisierungsinzidenz]({RKI_SARI}); {_dataset(origin, pi.SARI_TARGET, 'Q0522578154235')}"
    rows = [
        ("Cases Comparison", f"laboratory-confirmed influenza notifications (IfSG), {city.ifsg_region}, all ages", ifsg),
        ("Infections by Age Group, Showing Symptoms by Age Group",
         f"IfSG notification incidence per 100,000, {city.ifsg_region}, age groups 0-14, 15-59, 60+", ifsg),
        ("Hospitalization New Cases", "influenza SARI hospitalisation incidence per 100,000, Germany, all ages", sari),
        ("Hospitalisations by Age Group",
         "**estimated** influenza SARI hospitalisation incidence per 100,000, Germany, age groups 0-4 to 80+: SARI of all "
         "causes of the age group times the share of influenza among the SARI cases of the age, "
         f"[Suppl. Table 2]({SARI_SHARE_PAPER}) (season 2024/25), corrected for the SARI cases without a specified "
         f"pathogen: {shares} for 0-17 / 18-59 / 60+ years", sari),
    ]
    lines = ["", OBSERVED_HEADING, "",
             "The circles and the dashed lines next to the model are observed data, read from the inputs of this run.", ""]
    lines += [f"- **{plot}**: {series}. Source: {source}" for plot, series, source in rows]
    lines += ["",
              "Notifications are only the tested and reported part of the infections: compare the timing and the shape of "
              f"the waves, not the level. The SARI series are national, not {city.district}; the share of influenza is "
              "the same in every week, so the estimate by age group is too high outside the waves and too low at their peaks."]
    return "\n".join(lines) + "\n"


def annotate_viewer(output_dir: Path, constant: dict | None, city: prepare_inputs.City | None = None,
                    origin: dict[str, str] | None = None, future: str | None = None) -> None:
    """Adds the import to the viewer package: columns of _info.txt, measures of metadata.yaml (shown under "Simulation
    Parameters" since they have one value) and a line of notes.md; with the city, the section of notes.md on the observed
    data."""
    values = import_values(constant)

    info = output_dir / "_info.txt"
    lines = info.read_text(encoding="utf-8").splitlines()
    header = lines[0].split(";")
    if not set(values) & set(header):
        rows = [";".join(header + list(values))]
        rows += [line + ";" + ";".join(values.values()) for line in lines[1:] if line.strip()]
        info.write_text("\n".join(rows) + "\n", encoding="utf-8")

    metadata = output_dir / "metadata.yaml"
    text = metadata.read_text(encoding="utf-8")
    gamma = _measure_item(text, "gamma")
    if gamma and "measure: importPerDay" not in text:
        indent, end = gamma
        added = (f"{indent}- measure: importPerDay\n{indent}  title: Import per day (agents of the 25 % sample)\n"
                 f"{indent}- measure: importShares\n{indent}  title: Import split (percent)\n")
        metadata.write_text(text[:end] + added + text[end:], encoding="utf-8")
    elif not gamma:
        log("metadata.yaml has no gamma measure; the import is in _info.txt and notes.md only")

    notes = output_dir / "notes.md"
    if notes.is_file():
        line = (f"- Import: constant, `{values['importPerDay']}` agents per day (25 % sample), split `{values['importShares']}`"
                if constant else "- Import: the weekly notifications, split by the sentinel subtypes")
        text = notes.read_text(encoding="utf-8").rstrip("\n")
        if line not in text:
            text += "\n" + line
        if future is not None and future not in text:
            text += "\n" + future
        if city is not None and OBSERVED_HEADING not in text:
            text += "\n" + observed_references(city, origin or {}).rstrip("\n")
        notes.write_text(text + "\n", encoding="utf-8")


def copy_scenario(scenario: Path, target: Path) -> None:
    """The generated config, policy and progression and the data files, as they were run."""
    target.mkdir(parents=True, exist_ok=True)
    for f in sorted(scenario.iterdir()):
        if f.is_file() and f.suffix in (".xml", ".conf", ".yaml", ".tsv", ".csv"):
            shutil.copy2(f, target / f.name)


def write_run_info(output_dir: Path, config: dict, city: prepare_inputs.City, iterations: int, origin: dict[str, str],
                   started: datetime.datetime, summary: dict) -> None:
    (output_dir / "run_info.json").write_text(json.dumps({
        "model": "model__prediction__influenza__matsim-episim",
        "build": (APP / "BUILD_INFO").read_text(encoding="utf-8") if (APP / "BUILD_INFO").exists() else None,
        "config": config,
        "city": city.district,
        "simulation_start": START.isoformat(),
        "simulation_end": (START + datetime.timedelta(days=iterations - 1)).isoformat(),
        "inputs": origin,
        "started": started.isoformat(),
        "finished": datetime.datetime.now(datetime.UTC).isoformat(),
        **summary,
    }, indent=2, ensure_ascii=False), encoding="utf-8")


def check_config(path: Path) -> int:
    print(json.dumps(read_config(path), indent=2))
    return 0


def unknown_arguments(arguments: list[str]) -> int:
    raise ConfigError(f"unknown arguments {arguments}; usage: run.py [--check-config FILE]")


def guarded(entry) -> int:
    try:
        return entry()
    except (ConfigError, prepare_inputs.InputError, constant_import.ConstantImportError, RuntimeError) as e:
        # the model-runner appends the first line starting with ERROR: to the failure message
        print(f"ERROR: {e}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check-config":
        sys.exit(guarded(lambda: check_config(Path(sys.argv[2]))))
    if len(sys.argv) > 1:
        sys.exit(guarded(lambda: unknown_arguments(sys.argv[1:])))
    sys.exit(with_log(lambda: guarded(main)))
