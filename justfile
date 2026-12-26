#!/usr/bin/env -S just --justfile

# Root justfile of smt-bench. Nix recipes live in the 'nix' module: list them with 'just --list nix'.

mod nix 'nix/nix.just'

alias b := bench
alias p := process
alias f := nix::fmt
alias c := clean
alias h := help

# List all recipes, including the recipes of all modules.
[default]
help:
	@just --list --list-submodules --justfile '{{ justfile() }}'

# Run benchmarks with run_bench.sh, e.g. 'just bench -t z3 -j 4 quick'; 'just bench -h' lists the options.
[working-directory('bench')]
bench *ARGS:
	./run_bench.sh {{ ARGS }}

# Run the whole Z3-Noodler benchmark suite (run_all_noodler.sh), appending to 'bench/run.log'.
[working-directory('bench')]
bench-noodler:
	bash ./run_all_noodler.sh

# Process pycobench results into a table, e.g. 'just process --csv bench/FILE.tasks'.
[no-cd]
process *ARGS:
	'{{ justfile_directory() }}/harnesses/pycobench/src/pyco_proc.py' {{ ARGS }}

# Specs are '<tool>:<rev>[=<label>],...' or a bare <rev> of z3-noodler; the first build is the baseline.
# Example: just compare --fetch-from ../z3-noodler --sample 20 devel=before my-branch=after
# Benchmark revisions of a solver against each other into 'results/'; 'just compare --help' lists the options.
compare *ARGS:
	./scripts/compare_versions.sh {{ ARGS }}

# Prints the change of the executed instructions, which one run shows even on a busy machine.
# Example: just compare-search build/bin/z3-noodler-before build/bin/z3-noodler-after --instances bench/matching.input --sample 100
# Check whether two solver binaries search the same way; 'just compare-search --help' lists the options.
[no-cd]
compare-search *ARGS:
	'{{ justfile_directory() }}/scripts/compare_search.py' {{ ARGS }}

# Builds both, claims CPUs, measures in rounds with a second run of BASE as the control, and stops when the result is
# clear. Exit status: 0 not slower, 1 slower, other answers or lost formulae, 2 error, 3 inconclusive.
# Example: just ab devel my-branch --fetch-from ../z3-noodler
# Decide whether the revision CANDIDATE of Z3-Noodler is faster than BASE; 'just ab --help' lists the options.
[positional-arguments]
ab *ARGS:
	./scripts/ab.py run "$@"

# Build one tool at one revision (tag, branch, commit) into 'build/bin/<tool>-<rev>'; '--mata REV' builds against another Mata.
build-version REV TOOL="z3-noodler" *ARGS:
	./scripts/build_version.sh {{ ARGS }} {{ TOOL }} {{ REV }}

# List the tools that 'compare' can build and the repositories they are cloned from.
tools:
	./scripts/build_version.sh --list-tools

# Regenerate the report of a finished comparison, e.g. 'just report results/RUN --baseline z3-noodler-after'.
report RUN *ARGS:
	./scripts/report.sh {{ ARGS }} {{ RUN }}

# Remove the builds of 'compare' not rebuilt for DAYS days.
clean-versions DAYS="30" *ARGS:
	./scripts/clean_versions.sh --older-than {{ DAYS }} {{ ARGS }}

# All builds of the user share the slots. CMD gets JOBS and the like set to SLOTS. For tests and other long commands, but
# not for measurements, which claim their CPUs with 'scripts/cpu_slots.py'.
# Example: just heavy 4 make --jobs=4
# Run CMD, which keeps SLOTS CPUs busy, once that many compile slots are free.
[no-cd]
[positional-arguments]
heavy SLOTS +CMD:
	#!/usr/bin/env bash
	set -euo pipefail
	[[ -n "${CCACHE_PREFIX:-}" ]] || { echo "error: run this in the Nix development shell" >&2; exit 1; }
	exec "$CCACHE_PREFIX" --slots="$@"

# Download the SMT-LIB string benchmarks into 'formulae/'.
download:
	./download_smt_benchmarks.sh

# Check out the benchmark submodules in 'formulae/'.
submodules:
	git submodule update --init --recursive

# Remove the task files, model outputs, and run log of the benchmark runs.
clean:
	make -C bench clean

# Update the flake inputs.
update: nix::update
