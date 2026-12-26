#!/usr/bin/env python3

import contextlib
import fcntl
import io
import math
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import ab

LIMIT = math.log1p(0.03)
FLOOR = 0.1
UNSOLVED = (None, math.inf)


def simulate(factor, rounds=4, noise=0.005, control=1.0, formulae=30):
    """Rounds in which the candidate takes @factor times and the control @control times as long as the base."""
    rng = random.Random(1)
    scale = {"base": 1.0, "cand": factor, "control": control}
    return [
        {
            f"f{i}": {
                role: ("sat", (0.5 + i) * scale[role] * rng.gauss(1, noise))
                for role in ab.ROLES
            }
            for i in range(formulae)
        }
        for _ in range(rounds)
    ]


def verdict(rounds):
    return ab.verdict(ab.compare(rounds, FLOOR, LIMIT))


class VerdictTest(unittest.TestCase):
    def test_clear_changes(self):
        self.assertEqual(verdict(simulate(0.8)), "faster")
        self.assertEqual(verdict(simulate(1.2)), "slower")
        self.assertEqual(verdict(simulate(1.0)), "no change")

    def test_unclear(self):
        self.assertEqual(verdict(simulate(1.03)), "unclear")
        self.assertEqual(verdict(simulate(0.8, control=1.2)), "unclear: too noisy")
        self.assertEqual(verdict(simulate(0.5, rounds=1)), "unclear")

    def test_short_formulae_do_not_count(self):
        rounds = [
            {
                "f": {
                    "base": ("sat", 0.01),
                    "cand": ("sat", 0.09),
                    "control": ("sat", 0.01),
                }
            }
        ] * 3
        self.assertEqual(verdict(rounds), "too short to compare")

    def test_different_answers_win_over_the_time(self):
        rounds = simulate(0.5)
        rounds[2]["f3"]["cand"] = ("unsat", 1.0)
        self.assertEqual(verdict(rounds), "DIFFERENT ANSWERS")

    def test_lost_and_gained_formulae(self):
        rounds = simulate(1.0)
        for cells in rounds:
            cells["f3"]["cand"] = UNSOLVED
        self.assertEqual(verdict(rounds), "LOSES FORMULAE")
        for cells in rounds:
            for name in ("f4", "f5"):
                cells[name]["base"] = cells[name]["control"] = UNSOLVED
        self.assertEqual(verdict(rounds), "solves more")
        # Solved only in some rounds: neither lost nor compared.
        rounds = simulate(1.0)
        rounds[1]["f3"]["cand"] = UNSOLVED
        result = ab.compare(rounds, FLOOR, LIMIT)
        self.assertEqual((result["lost"], result["timed"]), ([], 29))

    def test_later_rounds_with_fewer_formulae(self):
        rounds = simulate(0.8)
        for cells in rounds[1:]:
            del cells["f0"]
        result = ab.compare(rounds, FLOOR, LIMIT)
        self.assertEqual(
            (result["formulae"], result["timed"], ab.verdict(result)),
            (30, 29, "faster"),
        )


class SelectionTest(unittest.TestCase):
    def test_worth_repeating(self):
        def row(*times):
            return {
                role: ("sat", t) if t < math.inf else UNSOLVED
                for role, t in zip(ab.ROLES, times)
            }

        self.assertFalse(ab.worth_repeating(row(0.02, 0.03, 0.02), FLOOR))
        self.assertTrue(ab.worth_repeating(row(0.02, 0.3, 0.02), FLOOR))
        self.assertFalse(ab.worth_repeating(row(math.inf, math.inf, math.inf), FLOOR))
        self.assertTrue(ab.worth_repeating(row(0.02, math.inf, 0.02), FLOOR))


class RoundTest(unittest.TestCase):
    config = {
        "tool": "z3-noodler",
        "base": "old",
        "cand": "new",
        "labels": {"base": "base-1", "cand": "cand-2", "control": "control-1"},
    }

    def test_the_shared_binary_keeps_its_name(self):
        for index in range(len(ab.ORDERS)):
            labels = list(ab.run_methods(self.config, index).values())
            self.assertLess(labels.index("base-1"), labels.index("control-1"))
        # Each role is at each position equally often.
        for role in ab.ROLES:
            positions = [
                list(ab.run_methods(self.config, i)).index(role)
                for i in range(len(ab.ORDERS))
            ]
            self.assertEqual(sorted(positions), [0, 0, 1, 1, 2, 2])

    def test_read_round(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "round-2"
            directory.mkdir()
            methods = ["z3-noodler-base-1", "z3-noodler-cand-2", "z3-noodler-control-1"]
            header = [
                "name",
                *(f"{m}-{metric}" for m in methods for metric in ("runtime", "result")),
            ]
            rows = [
                ["a", "1.0", "sat", "TO", "TO", "2.0", "sat"],
                ["b", "1.0", "unknown", "0.5", "unsat", "MO", "MO"],
            ]
            (directory / "compare.csv").write_text(
                "\n".join(";".join(r) for r in [header, *rows]) + "\n"
            )
            cells = ab.read_round(Path(temporary), self.config, 1)
        # The second round runs the control first, so it has the label of the base.
        self.assertEqual(
            cells["a"],
            {"control": ("sat", 1.0), "cand": UNSOLVED, "base": ("sat", 2.0)},
        )
        self.assertEqual(
            cells["b"], {"control": UNSOLVED, "cand": ("unsat", 0.5), "base": UNSOLVED}
        )

    def test_builds_that_always_fail(self):
        table = [
            {"a-result": "ERR", "b-result": "ERR", "c-result": "TO"},
            {"a-result": "CRASH", "b-result": "sat", "c-result": "TO"},
        ]
        self.assertEqual(ab.failed_builds(table, ["a", "b", "c", "no-column"]), ["a", "no-column"])

    def test_exit_status(self):
        for factor, expected in ((0.8, 0), (1.0, 0), (1.2, 1), (1.03, ab.INCONCLUSIVE)):
            rounds = simulate(factor)
            result = ab.compare(rounds, FLOOR, LIMIT)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    ab.report(result, self.config, len(rounds), {}), expected
                )


# Stands for scripts/compare_versions.sh: the candidate takes half the time. Fails in the step named in the file 'fail'.
FAKE_COMPARE = """#!/usr/bin/env python3
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
output = sys.argv[sys.argv.index("--output-dir") + 1]
directory = root / "results" / output
directory.mkdir()
with (root / "steps").open("a") as steps:
    print(directory.name, file=steps)
if (root / "fail").exists() and (root / "fail").read_text() == directory.name:
    (directory / "partial").touch()
    sys.exit(1)
labels = [build.split("=")[1] for build in sys.argv[-1].split(":")[1].split(",")]
header = ["name", *(f"z3-noodler-{l}-{m}" for l in labels for m in ("runtime", "result"))]
row = [cell for l in labels for cell in ("1.0" if l.startswith("cand") else "2.0", "sat")]
lines = [header, *(["f" + str(i), *row] for i in range(5))]
(directory / "compare.csv").write_text("".join(";".join(line) + "\\n" for line in lines))
(directory / "families.csv").write_text("name;family\\n" + "".join(f"f{i};x\\n" for i in range(5)))
"""


class ResumeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("scripts", "bin", "bench", "results", "harnesses/pycobench"):
            (self.root / name).mkdir(parents=True)
        shutil.copy(ab.__file__, self.root / "scripts/ab.py")
        repository = self.root / "harnesses/pycobench"
        for name, text in (
            ("compare_versions.sh", FAKE_COMPARE),
            ("build_version.sh", f"#!/bin/sh\necho {repository}\n"),
            (
                "cpu_slots.py",
                "import os, sys\ncommand = sys.argv[sys.argv.index('--') + 1:]\nos.execv(command[0], command)\n",
            ),
        ):
            (self.root / "scripts" / name).write_text(text)
            (self.root / "scripts" / name).chmod(0o755)
        (self.root / "bench/quick.input").write_text("f0\n")
        (self.root / "bench/benchmark_sets.sh").touch()
        self.git = ["git", "-C", repository, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*self.git, "init", "--quiet"], check=True)
        self.commit()

    def commit(self):
        subprocess.run([*self.git, "commit", "--quiet", "--allow-empty", "--message=x"], check=True)

    def ab(self, *options, status):
        command = [sys.executable, self.root / "scripts/ab.py", "run", "HEAD", "HEAD", "--output-dir=r", *options]
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def steps(self):
        return (self.root / "steps").read_text().split()

    def interrupt(self, step):
        (self.root / "fail").write_text(step)
        self.ab(status=ab.EXECUTION_ERROR)
        (self.root / "fail").unlink()

    def test_keeps_the_finished_rounds(self):
        self.interrupt("round-2")
        self.assertIn("**faster**", self.ab("--resume", status=0))
        self.assertEqual(self.steps(), ["build", "round-1", "round-2", "round-2", "round-3"])
        self.assertEqual(len(list(self.root.glob("results/r/interrupted/round-2-*/round-2/partial"))), 1)
        # A finished run is only reported again.
        self.assertIn("**faster**", self.ab("--resume", status=0))
        self.assertEqual(len(self.steps()), 5)

    def test_repeats_an_interrupted_build(self):
        self.interrupt("build")
        self.ab("--resume", status=0)
        self.assertEqual(self.steps(), ["build", "build", "round-1", "round-2", "round-3"])

    def test_refuses_another_comparison(self):
        self.interrupt("round-2")
        self.assertIn("changed since the start: options", self.ab("--resume", "--timeout=9", status=2))
        (self.root / "bench/quick.input").write_text("f1\n")
        self.assertIn("benchmark lists", self.ab("--resume", status=2))
        (self.root / "bench/quick.input").write_text("f0\n")
        self.commit()
        self.assertIn("commits", self.ab("--resume", status=2))
        self.assertEqual(self.steps(), ["build", "round-1", "round-2"])

    def test_refuses_a_run_that_is_still_measured(self):
        self.interrupt("round-2")
        with (self.root / "results/r/.ab.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("another process", self.ab("--resume", status=2))
        self.ab("--resume", status=0)

    def test_does_not_overwrite_a_run(self):
        self.interrupt("round-2")
        self.assertIn("already exists", self.ab(status=2))


if __name__ == "__main__":
    unittest.main()
