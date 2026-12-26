#!/usr/bin/env python3
"""Decides whether a candidate revision of a solver is faster than its base.

Builds both revisions, claims CPUs of its own (scripts/cpu_slots.py), and
measures the base, the candidate and the base once more (the control) in
rounds, rotating their order. The first round runs all selected formulae and
compares the answers. Most formulae take a few hundredths of a second and say
nothing about speed, so the later rounds repeat only those that ran for at least
--min-time seconds in some build, and leave out those that no build solved.

After every round, it checks whether the result is clear and stops as soon as it
is. The change is estimated from one ratio per round, candidate / mean of base
and control, with a 99% confidence interval over the rounds; once for the total
time and once for the geometric mean over the formulae. The change is clear when
the interval lies on one side of the threshold, or between -threshold and
+threshold. The control against the base shows what the measurement makes of no
change at all.

An interrupted run continues with the same command and --output-dir NAME --resume.
It keeps the finished rounds and repeats the interrupted one.

usage: scripts/ab.py run BASE CANDIDATE [options]
       scripts/ab.py report results/<run>

Exit status: 0 not slower; 1 slower, other answers or more formulae lost than
gained; 2 execution error; 3 completed but inconclusive.
"""

import argparse
import csv
import datetime
import fcntl
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"
ROLES = ("base", "cand", "control")
# Every build is first, second and third equally often, and follows each of the others.
ORDERS = [(0, 1, 2), (2, 1, 0), (1, 2, 0), (0, 2, 1), (2, 0, 1), (1, 0, 2)]
# Quantiles 0.995 of Student's t distribution, for 1, 2, ... degrees of freedom.
T_995 = [63.657, 9.925, 5.841, 4.604, 4.032, 3.707, 3.499, 3.355, 3.250, 3.169, 3.106]
MAX_ROUNDS = len(T_995) + 1
EXECUTION_ERROR = 2
INCONCLUSIVE = 3


def run_methods(config, index):
    """The builds of round @index in their order, as {role: label}.

    The base and the control are the same binary, which compare_versions.sh names
    after the first of its labels. The first of the two always gets the label of
    the base, so the binary keeps its name and is built once.
    """
    same = iter((config["labels"]["base"], config["labels"]["control"]))
    order = [ROLES[i] for i in ORDERS[index % len(ORDERS)]]
    return {
        role: config["labels"]["cand"] if role == "cand" else next(same)
        for role in order
    }


def read_table(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream, delimiter=";"))


def read_round(directory, config, index):
    """The round as {formula: {role: (answer or None, seconds)}}."""
    methods = {
        r: f"{config['tool']}-{label}"
        for r, label in run_methods(config, index).items()
    }
    cells = {}
    for row in read_table(directory / f"round-{index + 1}" / "compare.csv"):
        cells[row["name"]] = {}
        for role, method in methods.items():
            answer = row.get(f"{method}-result")
            solved = bool(answer) and set(answer.split(",")) <= {"sat", "unsat"}
            try:
                seconds = float(row[f"{method}-runtime"])
            except ValueError:
                solved = False
            cells[row["name"]][role] = (answer, seconds) if solved else (None, math.inf)
    return cells


def failed_builds(table, methods):
    """The builds all of whose runs failed; pycobench does not fail then, and they have no column for the answers."""
    failed = {"ERR", "CRASH", "MISSING", ""}
    return [m for m in methods if all(row.get(f"{m}-result", "") in failed for row in table)]


def worth_repeating(cells, floor):
    """Whether the times of one formula in all builds can tell the builds apart."""
    times = [cells[role][1] for role in ROLES]
    return max(times) >= floor and min(times) < math.inf


def estimate(ratios):
    """The mean of the logarithms of @ratios and the half-width of its 99% confidence interval."""
    if len(ratios) < 2:
        return ratios[0], math.inf
    width = T_995[len(ratios) - 2] * statistics.stdev(ratios) / math.sqrt(len(ratios))
    return statistics.fmean(ratios), width


def judge(estimated, limit):
    """'faster', 'slower' or 'same' if the interval allows only that, else None."""
    mean, width = estimated
    if mean + width < -limit:
        return "faster"
    if mean - width > limit:
        return "slower"
    if -limit < mean - width and mean + width < limit:
        return "same"
    return None


def log_ratio(times, role):
    if role == "control":
        return math.log(times["control"] / times["base"])
    return math.log(times["cand"] / math.sqrt(times["base"] * times["control"]))


def compare(rounds, floor, limit):
    """Compares the builds over @rounds; the first one has all formulae, the others may have fewer."""
    first = rounds[0]
    different = sorted(
        {
            name
            for cells in rounds
            for name, row in cells.items()
            if len({answer for answer, _ in row.values() if answer}) > 1
        }
    )
    repeated = [name for name in first if all(name in cells for cells in rounds)]

    def always(name, role, solved):
        return all((cells[name][role][0] is not None) == solved for cells in rounds)

    # Formulae that are solved only sometimes are at the time limit and say nothing.
    lost = [
        n
        for n in repeated
        if always(n, "cand", False)
        and always(n, "base", True)
        and always(n, "control", True)
    ]
    gained = [
        n
        for n in repeated
        if always(n, "cand", True)
        and always(n, "base", False)
        and always(n, "control", False)
    ]
    timed = [
        name
        for name in repeated
        if all(always(name, role, True) for role in ROLES)
        and max(cells[name][role][1] for cells in rounds for role in ROLES) >= floor
    ]
    result = {
        "formulae": len(first),
        "solved": {
            role: sum(row[role][0] is not None for row in first.values())
            for role in ROLES
        },
        "different": different,
        "lost": lost,
        "gained": gained,
        "timed": len(timed),
        "ratios": {},
        "seconds": 0.0,
        "total": None,
        "geomean": None,
    }
    if not timed:
        return result

    def times(cells, name):
        return {role: max(cells[name][role][1], floor) for role in ROLES}

    result["seconds"] = statistics.fmean(
        sum(c[n]["base"][1] for n in timed) for c in rounds
    )
    for metric in ("total", "geomean"):
        entry = {}
        for role in ("cand", "control"):
            if metric == "total":
                ratios = [
                    log_ratio(
                        {r: sum(times(c, n)[r] for n in timed) for r in ROLES}, role
                    )
                    for c in rounds
                ]
            else:
                ratios = [
                    statistics.fmean(log_ratio(times(c, n), role) for n in timed)
                    for c in rounds
                ]
            entry[role] = estimate(ratios)
        entry["noisy"] = judge(entry["control"], limit) in ("faster", "slower")
        entry["verdict"] = None if entry["noisy"] else judge(entry["cand"], limit)
        result[metric] = entry
    result["ratios"] = {
        name: {
            role: statistics.median(log_ratio(times(c, name), role) for c in rounds)
            for role in ("cand", "control")
        }
        for name in timed
    }
    return result


def verdict(result):
    if result["different"]:
        return "DIFFERENT ANSWERS"
    if len(result["lost"]) > len(result["gained"]):
        return "LOSES FORMULAE"
    parts = [result[metric] for metric in ("total", "geomean") if result[metric]]
    if not parts:
        return "solves more" if result["gained"] else "too short to compare"
    if any(part["noisy"] for part in parts):
        return "unclear: too noisy"
    verdicts = {part["verdict"] for part in parts}
    if "slower" in verdicts:
        return "mixed" if "faster" in verdicts else "slower"
    if None in verdicts:
        return "unclear"
    if "faster" in verdicts:
        return "faster"
    return "solves more" if len(result["gained"]) > len(result["lost"]) else "no change"


def percent(estimated):
    mean, width = estimated
    change = f"{100 * math.expm1(mean):+.1f}%"
    return change if math.isinf(width) else f"{change} ± {100 * math.expm1(width):.1f}"


def report(result, config, rounds, families):
    """Prints the comparison as Markdown and returns the exit status."""
    final = verdict(result)
    print(
        f"\n{config['tool']}: {config['cand']} against {config['base']}, {rounds} rounds\n"
    )
    print(
        "| verdict | total time | geometric mean | control: total, mean | base | formulae timed |"
    )
    print("| --- | --- | --- | --- | --- | --- |")
    cells = [
        percent(result[m]["cand"]) if result[m] else "-" for m in ("total", "geomean")
    ]
    control = (
        ", ".join(
            percent(result[m]["control"]) for m in ("total", "geomean") if result[m]
        )
        or "-"
    )
    print(
        f"| **{final}** | {cells[0]} | {cells[1]} | {control} | {result['seconds']:.3g} s "
        f"| {result['timed']} of {result['formulae']} |"
    )
    solved = result["solved"]
    print(
        f"\n- solved in the first round: base {solved['base']}, control {solved['control']}, candidate {solved['cand']}"
    )
    for title, key in (
        ("different answers", "different"),
        ("solved only by the base", "lost"),
        ("solved only by the candidate", "gained"),
    ):
        if result[key]:
            print(f"- {title}: {len(result[key])}: {'; '.join(result[key][:3])}")
    ratios = result["ratios"]
    slower = {
        role: sum(r[role] > math.log(1.1) for r in ratios.values())
        for role in ("cand", "control")
    }
    # The noise alone makes some formulae slower, too: only an excess over those of the control means something.
    if slower["cand"] > slower["control"]:
        worst = sorted(((r["cand"], name) for name, r in ratios.items()), reverse=True)[
            :3
        ]
        listed = "; ".join(f"{100 * math.expm1(x):+.0f}% {name}" for x, name in worst)
        print(
            f"- {slower['cand']} formulae over 10% slower ({slower['control']} for the control): {listed}"
        )
    by_family = {}
    for name, ratio in ratios.items():
        by_family.setdefault(families.get(name, "?"), []).append(ratio)
    if len(by_family) > 1:
        print("\n| benchmark | geometric mean | control | formulae timed |")
        print("| --- | --- | --- | --- |")
        for family, values in sorted(by_family.items()):
            means = [
                percent((statistics.fmean(v[role] for v in values), math.inf))
                for role in ("cand", "control")
            ]
            print(f"| {family} | {means[0]} | {means[1]} | {len(values)} |")
    if final in ("DIFFERENT ANSWERS", "LOSES FORMULAE", "slower", "mixed"):
        return 1
    if final in ("faster", "no change", "solves more"):
        return 0
    print("\nThe comparison completed but was inconclusive (exit 3).")
    return INCONCLUSIVE


def run_step(directory, config, name, methods, *options):
    """Runs scripts/compare_versions.sh into results/<run>/@name.

    What an interrupted run left there is moved to results/<run>/interrupted/.
    """
    log_path = directory / f"{name}.log"
    leftovers = [path for path in (directory / name, log_path) if path.exists()]
    if leftovers:
        (directory / "interrupted").mkdir(exist_ok=True)
        saved = tempfile.mkdtemp(prefix=f"{name}-", dir=directory / "interrupted")
        for path in leftovers:
            path.rename(Path(saved) / path.name)
    command = [
        str(ROOT / "scripts/compare_versions.sh"),
        "--no-report",
        "--output-dir",
        str((directory / name).relative_to(RESULTS.resolve())),
        *config["options"],
        *options,
    ]
    for role, label in methods.items():
        source = "cand" if role == "cand" else "base"
        for option in ("mata", "params"):
            if config[option][source]:
                command += [f"--{option}", f"{label}={config[option][source]}"]
    command.append(
        f"{config['tool']}:"
        + ",".join(f"{config['commits'][r]}={label}" for r, label in methods.items())
    )
    with log_path.open("w") as log:
        status = subprocess.run(
            command, check=False, stdout=log, stderr=subprocess.STDOUT
        ).returncode
    if status != 0:
        sys.exit(f"error: {name} failed (exit {status}), see {log_path}")
    builds = [f"{config['tool']}-{label}" for label in methods.values()]
    failed = failed_builds(read_table(directory / name / "compare.csv"), builds)
    if failed:
        sys.exit(f"error: every run of {', '.join(failed)} failed, see {directory / name}")
    (directory / name / "done").touch()


def finished_rounds(directory, config):
    rounds = []
    while (directory / f"round-{len(rounds) + 1}" / "done").is_file():
        rounds.append(read_round(directory, config, len(rounds)))
    return rounds


def formulae_to_repeat(config, rounds):
    return [
        name
        for name, row in rounds[0].items()
        if worth_repeating(row, config["min_time"])
    ]


def is_finished(config, rounds):
    """Whether more rounds cannot change the result or are not needed."""
    if not rounds:
        return False
    result = compare(rounds, config["min_time"], math.log1p(config["threshold"]))
    return (
        len(rounds) >= config["rounds"]
        or not formulae_to_repeat(config, rounds)
        or bool(result["different"])
        or (
            len(rounds) >= config["min_rounds"]
            and not verdict(result).startswith("unclear")
        )
    )


def measure(directory):
    """Measures the remaining rounds, on the claimed CPUs."""
    config = json.loads((directory / "ab.json").read_text())
    repeated = directory / "repeated.txt"
    rounds = finished_rounds(directory, config)
    while not is_finished(config, rounds):
        selection = config["selection"]
        if rounds:
            names = formulae_to_repeat(config, rounds)
            repeated.write_text("".join(f"{name}\n" for name in names))
            selection = ["--instances", str(repeated)]
        index = len(rounds)
        run_step(
            directory,
            config,
            f"round-{index + 1}",
            run_methods(config, index),
            *selection,
        )
        rounds.append(read_round(directory, config, index))
        result = compare(rounds, config["min_time"], math.log1p(config["threshold"]))
        print(
            f"ab: round {index + 1}: {verdict(result)}, {result['timed']} of {result['formulae']} formulae timed",
            file=sys.stderr,
            flush=True,
        )
    return 0


def show(directory):
    config = json.loads((directory / "ab.json").read_text())
    rounds = finished_rounds(directory, config)
    if not rounds:
        sys.exit(f"error: no finished round in {directory}")
    families = {
        row["name"]: row["family"]
        for row in read_table(directory / "round-1" / "families.csv")
    }
    result = compare(rounds, config["min_time"], math.log1p(config["threshold"]))
    return report(result, config, len(rounds), families)


def git(repository, *arguments):
    return subprocess.run(
        ["git", "-C", repository, *arguments], check=False, capture_output=True, text=True
    )


def resolver(tool, fetch_from):
    """Returns a function from a revision of @tool to its commit, after fetching all sources."""
    command = [str(ROOT / "scripts/build_version.sh"), "--subject", tool]
    subject = subprocess.run(
        command, stdout=subprocess.PIPE, text=True, check=True
    ).stdout.strip()
    if git(subject, "fetch", "--quiet", "--tags", "--prune", "origin").returncode != 0:
        print(
            f"warning: could not fetch {tool} from its origin; using what it has",
            file=sys.stderr,
        )
    for repository in fetch_from:
        source = (
            str(Path(repository).resolve()) if Path(repository).exists() else repository
        )
        fetched = git(
            subject,
            "fetch",
            "--quiet",
            "--tags",
            source,
            "+refs/heads/*:refs/remotes/fetched/*",
        )
        if fetched.returncode != 0:
            sys.exit(
                f"error: could not fetch the branches of {repository}: {fetched.stderr.strip()}"
            )

    def resolve(revision):
        for candidate in (f"fetched/{revision}", f"origin/{revision}", revision):
            found = git(
                subject, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"
            )
            if found.returncode == 0:
                return found.stdout.strip()
        sys.exit(
            f"error: {tool}: revision '{revision}' not found (unpublished? pass its clone with --fetch-from)"
        )

    return resolve


def fingerprint(instances):
    """Hashes what decides, besides the settings, which formulae are measured and how."""
    pycobench = ["git", "-C", str(ROOT / "harnesses/pycobench")]
    digest = hashlib.sha256(json.dumps(ORDERS).encode())
    for command in (["rev-parse", "HEAD"], ["diff", "--no-ext-diff", "HEAD"]):
        digest.update(subprocess.check_output([*pycobench, *command]))
    for path in (
        *(ROOT / "scripts" / name for name in ("compare_versions.sh", "build_version.sh")),
        *sorted((ROOT / "bin").glob("*.sh")),
        *sorted((ROOT / "bench").glob("*.input")),
        ROOT / "bench/benchmark_sets.sh",
        *([Path(instances)] if instances else []),
    ):
        digest.update(f"{path.name} ".encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def lock_run(directory):
    """Locks the run through stdin, which all commands inherit.

    So the run stays locked as long as one of them measures, even if this process is killed.
    """
    lock = os.open(directory / ".ab.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"error: another process is measuring in {directory}")
    os.dup2(lock, 0)
    os.close(lock)


def check_same_run(directory, config):
    """Exits unless the run in @directory was started with @config."""
    manifest = directory / "ab.json"
    saved = json.loads(manifest.read_text()) if manifest.is_file() else {}
    if "fingerprint" not in saved:
        sys.exit(f"error: {directory} does not record how it was started; cannot resume")
    # The names of the revisions may differ, as long as the commits are the same.
    changed = [
        key
        for key in config
        if key not in ("base", "cand") and saved.get(key) != config[key]
    ]
    if "fingerprint" in changed:
        changed[changed.index("fingerprint")] = "benchmark lists, scripts or pycobench"
    if changed:
        sys.exit(f"error: cannot resume, changed since the start: {', '.join(changed)}")


def run(args):
    if not 2 <= args.min_rounds <= args.rounds <= MAX_ROUNDS:
        sys.exit(f"error: needs 2 <= --min-rounds <= --rounds <= {MAX_ROUNDS}")
    stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    directory = (RESULTS / (args.output_dir or f"ab-{stamp}")).resolve()
    if directory == RESULTS.resolve() or not directory.is_relative_to(
        RESULTS.resolve()
    ):
        sys.exit("error: --output-dir must name a run under results")
    if args.resume and not args.output_dir:
        sys.exit("error: --resume needs the --output-dir of the interrupted run")
    if args.resume and not directory.is_dir():
        sys.exit(f"error: no run to resume in {directory}")
    if not args.resume and directory.exists():
        sys.exit(f"error: {directory} already exists; continue it with --resume")

    resolve = resolver(args.tool, args.fetch_from)
    commits = {"base": resolve(args.base), "cand": resolve(args.candidate)}
    commits["control"] = commits["base"]
    mata = {"base": args.base_mata, "cand": args.cand_mata}
    if any(mata.values()):
        resolve_mata = resolver("mata", args.fetch_mata_from)
        mata = {
            role: revision and resolve_mata(revision) for role, revision in mata.items()
        }
    # The commits are in the labels, as they name the binaries, which other comparisons may use at the same time.
    labels = {}
    for role in ROLES:
        source = "cand" if role == "cand" else "base"
        labels[role] = f"{role}-{commits[role][:12]}" + (
            f"-mata-{mata[source][:12]}" if mata[source] else ""
        )

    selection = [
        f for name in args.benchmarks or ["quick"] for f in ("--benchmarks", name)
    ]
    options = [
        *selection,
        "--timeout",
        str(args.timeout),
        "--jobs",
        str(args.jobs),
        "--memout",
        str(args.memout),
    ]
    first = (
        ["--instances", str(Path(args.instances).resolve())]
        if args.instances
        else ["--sample", str(args.sample)]
    )
    config = {
        "tool": args.tool,
        "base": f"{args.base} ({commits['base'][:9]})",
        "cand": f"{args.candidate} ({commits['cand'][:9]})",
        "commits": commits,
        "labels": labels,
        "mata": mata,
        "params": {"base": args.base_params, "cand": args.cand_params},
        "options": options,
        "selection": first,
        "min_time": args.min_time,
        "threshold": args.threshold,
        "rounds": args.rounds,
        "min_rounds": args.min_rounds,
        "fingerprint": fingerprint(args.instances),
    }
    if not args.resume:
        directory.mkdir(parents=True)
    lock_run(directory)
    if args.resume:
        check_same_run(directory, config)
        if is_finished(config, finished_rounds(directory, config)):
            return show(directory)
    else:
        (directory / "ab.json").write_text(json.dumps(config, indent=2) + "\n")
    # Build before claiming the CPUs, so that the compilers may use all of the others.
    if not (directory / "build" / "done").is_file():
        print(
            f"ab: building and trying one formula of each benchmark (log: {directory}/build.log)",
            file=sys.stderr,
            flush=True,
        )
        run_step(
            directory, config, "build", run_methods(config, 0), "--test-run", "--no-pin"
        )
    memory = args.memory if args.memory is not None else 4 * args.jobs
    # One more CPU for pycobench itself.
    claim = [
        sys.executable,
        str(ROOT / "scripts/cpu_slots.py"),
        f"--cpus={args.jobs + 1}",
        f"--memory={memory}",
        "--",
    ]
    status = subprocess.run(
        [*claim, sys.executable, __file__, "measure", str(directory)], check=False
    ).returncode
    if status != 0:
        sys.exit(f"error: the measurement did not complete (exit {status})")
    return show(directory)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("run", help="build, measure and compare")
    sub.add_argument("base", help="revision to compare against")
    sub.add_argument("candidate", help="revision with the change")
    sub.add_argument("--tool", default="z3-noodler", help="[z3-noodler]")
    sub.add_argument(
        "--benchmarks",
        action="append",
        help="benchmark or set of run_bench.sh; repeatable [quick]",
    )
    sub.add_argument(
        "--sample",
        type=int,
        default=40,
        help="evenly spread formulae of every benchmark [40]",
    )
    sub.add_argument(
        "--instances",
        metavar="FILE",
        help="run these formulae of the benchmarks instead of a sample",
    )
    sub.add_argument(
        "--fetch-from",
        action="append",
        default=[],
        metavar="REPO",
        help="clone with unpublished revisions; repeatable",
    )
    sub.add_argument(
        "--base-mata",
        metavar="REV",
        help="build the base against this Mata instead of the pinned one",
    )
    sub.add_argument("--cand-mata", metavar="REV", help="the same for the candidate")
    sub.add_argument(
        "--fetch-mata-from",
        action="append",
        default=[],
        metavar="REPO",
        help="clone of Mata; repeatable",
    )
    sub.add_argument(
        "--base-params", metavar="PARAMS", help="solver parameters of the base"
    )
    sub.add_argument(
        "--cand-params", metavar="PARAMS", help="solver parameters of the candidate"
    )
    sub.add_argument(
        "--threshold",
        type=float,
        default=0.03,
        help="smallest change that matters [0.03]",
    )
    sub.add_argument(
        "--min-time",
        type=float,
        default=0.1,
        help="shorter times count as this many seconds [0.1]",
    )
    sub.add_argument("--min-rounds", type=int, default=3, help="[3]")
    sub.add_argument(
        "--rounds",
        type=int,
        default=8,
        help=f"stop after this many rounds, at most {MAX_ROUNDS} [8]",
    )
    sub.add_argument(
        "--timeout", type=int, default=30, help="per formula, in seconds [30]"
    )
    sub.add_argument("--memout", type=int, default=8, help="per formula, in GB [8]")
    sub.add_argument(
        "--jobs", type=int, default=4, help="formulae measured at once [4]"
    )
    sub.add_argument("--memory", type=float, help="GB to claim [4 times --jobs]")
    sub.add_argument("--output-dir", help="directory in results [ab-<timestamp>]")
    sub.add_argument(
        "--resume",
        action="store_true",
        help="continue the interrupted run in --output-dir, started with the same arguments",
    )
    for name, text in (
        ("report", "compare the finished rounds of a run again"),
        ("measure", argparse.SUPPRESS),
    ):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("directory", type=lambda p: Path(p).resolve())
    args = parser.parse_args()
    try:
        if args.command == "run":
            return run(args)
        return (
            measure(args.directory)
            if args.command == "measure"
            else show(args.directory)
        )
    except KeyboardInterrupt:
        return 130
    except SystemExit as error:
        if not isinstance(error.code, str):
            raise
        print(error.code, file=sys.stderr)
    except (
        OSError,
        ValueError,
        KeyError,
        csv.Error,
        subprocess.CalledProcessError,
    ) as error:
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
    return EXECUTION_ERROR


if __name__ == "__main__":
    sys.exit(main())
