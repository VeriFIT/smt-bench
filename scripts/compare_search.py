#!/usr/bin/env python3
"""Checks whether two builds of Z3(-Noodler) search the same way, and compares their instruction counts.

Runs both binaries on the same formulae with '-st' and compares the search counters (decisions, conflicts, final
checks, ...). If the search is the same, a change affects only the speed, and the number of executed instructions
shows by how much: it hardly varies between runs, not even on a busy machine, so one run of each build is enough and
no CPUs have to be claimed. Instructions do not show the effects of caches: confirm a small change with a comparison
of times. If the search differs, the instructions of single formulae say little about the change.

usage: scripts/compare_search.py BASE_BINARY CANDIDATE_BINARY --instances FILE [options]

Exit status: 0 same search and answers; 1 different answers; 2 error; 3 the search differs.
"""

import argparse
import concurrent.futures
import csv
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench"
COUNTER = re.compile(r"^[ (]:(\S+)\s+([\d.]+)\)?$", re.MULTILINE)
# They depend on the machine or on the memory layout, not on the search.
VOLATILE = re.compile(r"time|memory|rlimit|alloc")
SOLVED = ("sat", "unsat")
DIFFERENT_ANSWERS, ERROR, DIFFERENT_SEARCH = 1, 2, 3
LISTED = 10


def run(binary, formula, args):
    """Returns the answers, the search counters and the instructions of one run."""
    text = subprocess.run(
        [ROOT / "bin/clean-formula.sh", formula],
        cwd=BENCH,
        capture_output=True,
        check=True,
    ).stdout
    with tempfile.NamedTemporaryFile("r") as counted:
        # perf writes into a file, as the solver may print to stderr.
        command = [
            *(
                "perf",
                "stat",
                "--field-separator",
                ",",
                "--event",
                "instructions:u",
                "--output",
                counted.name,
                "--",
            ),
            *("prlimit", f"--as={args.memout * 1024**3}", "--"),
            *(
                binary,
                "model=false",
                *args.params,
                "-smt2",
                "-st",
                f"-T:{args.timeout}",
                "-in",
            ),
        ]
        output = subprocess.run(
            command, cwd=BENCH, input=text, capture_output=True, check=False
        )
        instructions = re.search(
            r"^(\d+),[^,]*,instructions", counted.read(), re.MULTILINE
        )
    if instructions is None:
        sys.exit(
            f"error: perf counted no instructions: {output.stderr.decode(errors='replace').strip()[-500:]}"
        )
    stdout = output.stdout.decode(errors="replace")
    answers = [
        line for line in stdout.splitlines() if line in (*SOLVED, "unknown", "timeout")
    ]
    counters = {
        name: value
        for name, value in COUNTER.findall(stdout)
        if not VOLATILE.search(name)
    }
    return ",".join(answers) or "none", counters, int(instructions[1])


def solved(answers):
    return all(answer in SOLVED for answer in answers.split(","))


def percent(ratio):
    return f"{100 * (ratio - 1):+.2f}%"


def summarize(rows):
    """Prints the summary of @rows, (formula, base run, candidate run), and returns the exit status."""
    both = [row for row in rows if solved(row[1][0]) and solved(row[2][0])]
    different = [row for row in both if row[1][0] != row[2][0]]
    for title, one, other in (("lost", 1, 2), ("gained", 2, 1)):
        names = [
            row[0] for row in rows if solved(row[one][0]) and not solved(row[other][0])
        ]
        if names:
            print(f"{title} by the candidate: {len(names)}, such as {names[0]}")
    print(f"{len(rows)} formulae, {len(both)} solved by both builds")
    if different:
        print(f"DIFFERENT ANSWERS on {len(different)} formulae:")
        for formula, base, cand in different[:LISTED]:
            print(f"  {formula}: {base[0]} and {cand[0]}")
        return DIFFERENT_ANSWERS
    if not both:
        print("error: no formula to compare", file=sys.stderr)
        return ERROR

    same = [row for row in both if row[1][1] == row[2][1]]
    changed = [row for row in both if row[1][1] != row[2][1]]
    if same:
        ratios = {formula: cand[2] / base[2] for formula, base, cand in same}
        total = sum(cand[2] for _, _, cand in same) / sum(
            base[2] for _, base, _ in same
        )
        mean = math.exp(math.fsum(map(math.log, ratios.values())) / len(ratios))
        print(
            f"same search on {len(same)}: instructions {percent(total)} in total, {percent(mean)} on average"
        )
        low, high = min(ratios, key=ratios.get), max(ratios, key=ratios.get)
        print(
            f"  from {percent(ratios[low])} ({low})\n  to {percent(ratios[high])} ({high})"
        )
    if not changed:
        return 0
    print(f"DIFFERENT SEARCH on {len(changed)}:")
    for formula, base, cand in changed[:LISTED]:
        names = sorted(
            name
            for name in base[1].keys() | cand[1].keys()
            if base[1].get(name) != cand[1].get(name)
        )
        first = ", ".join(
            f"{name} {base[1].get(name, 0)} -> {cand[1].get(name, 0)}"
            for name in names[:3]
        )
        print(f"  {formula}: {first}{', ...' if len(names) > 3 else ''}")
    return DIFFERENT_SEARCH


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        usage=argparse.SUPPRESS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("base", type=lambda path: Path(path).resolve())
    parser.add_argument("candidate", type=lambda path: Path(path).resolve())
    parser.add_argument(
        "--instances",
        required=True,
        help="file with one formula per line, relative to bench/",
    )
    parser.add_argument(
        "--sample", type=int, help="run only this many evenly spread formulae"
    )
    parser.add_argument(
        "--jobs", type=int, default=4, help="formulae measured at once [4]"
    )
    parser.add_argument("--timeout", type=int, default=30, help="seconds per run [30]")
    parser.add_argument(
        "--memout", type=int, default=8, help="GB of address space per run [8]"
    )
    parser.add_argument(
        "--params", type=str.split, default=[], help="solver parameters for both builds"
    )
    parser.add_argument(
        "--output", help="CSV file for the answers and instructions of every formula"
    )
    args = parser.parse_args()

    for binary in (args.base, args.candidate):
        if not os.access(binary, os.X_OK):
            parser.error(f"no such binary: {binary}")
    formulae = [line for line in Path(args.instances).read_text().splitlines() if line]
    if args.sample and args.sample < len(formulae):
        formulae = [
            formulae[i * len(formulae) // args.sample] for i in range(args.sample)
        ]
    missing = [formula for formula in formulae if not (BENCH / formula).is_file()]
    if missing:
        parser.error(f"no such formula: {missing[0]} ({len(missing)} missing)")

    def compare(formula):
        return (
            formula,
            run(args.base, formula, args),
            run(args.candidate, formula, args),
        )

    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(compare, formulae))
    if args.output:
        with open(args.output, "w", newline="") as stream:
            writer = csv.writer(stream, delimiter=";", lineterminator="\n")
            writer.writerow(
                [
                    "name",
                    "base",
                    "candidate",
                    "same search",
                    "base instructions",
                    "candidate instructions",
                ]
            )
            writer.writerows(
                (name, b[0], c[0], b[1] == c[1], b[2], c[2]) for name, b, c in rows
            )
    return summarize(rows)


if __name__ == "__main__":
    sys.exit(main())
