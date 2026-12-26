#!/usr/bin/env python3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "compare_search.py"


class CompareSearchTest(unittest.TestCase):
    def compare(self, base, candidate):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            formula = directory / "formula.smt2"
            formula.write_text("(check-sat)\n")
            instances = directory / "instances"
            instances.write_text(f"{formula}\n")
            for name, (answer, decisions, time) in (("base", base), ("candidate", candidate)):
                solver = directory / name
                solver.write_text(f"#!/bin/sh\necho {answer}\necho '(:decisions {decisions}'\necho ' :total-time {time})'\n")
                solver.chmod(0o755)
            command = [sys.executable, SCRIPT, directory / "base", directory / "candidate", "--instances", instances]
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
            return result.returncode, result.stdout + result.stderr

    def test_time_is_not_part_of_the_search(self):
        status, output = self.compare(("sat", 5, 0.1), ("sat", 5, 0.9))
        self.assertEqual(status, 0, output)
        self.assertIn("same search on 1: instructions", output)

    def test_different_counter(self):
        status, output = self.compare(("unsat", 5, 0.1), ("unsat", 7, 0.1))
        self.assertEqual(status, 3, output)
        self.assertIn("decisions 5 -> 7", output)

    def test_different_answers(self):
        status, output = self.compare(("sat", 5, 0.1), ("unsat", 5, 0.1))
        self.assertEqual(status, 1, output)

    def test_unsolved_formula_is_not_compared(self):
        status, output = self.compare(("sat", 5, 0.1), ("timeout", 9, 0.1))
        self.assertEqual(status, 2, output)
        self.assertIn("lost by the candidate: 1", output)


if __name__ == "__main__":
    unittest.main()
