{ inputs, ... }:
{
  perSystem =
    { pkgs, lib, ... }:
    let
      inherit (inputs.omniflake.unified) uv2nix pyproject-nix build-system-pkgs;
      # pyproject.toml and uv.lock are the single source of the Python dependencies, shared with uv and pip.
      workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ../.; };
      pythonSet =
        (pkgs.callPackage pyproject-nix.build.packages { python = pkgs.python3; }).overrideScope
          (
            lib.composeManyExtensions [
              build-system-pkgs.overlays.wheel
              (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
            ]
          );
      pythonEnv = pythonSet.mkVirtualEnv "smt-bench-env" workspace.deps.default;
      # Identifies the compiler for ccache. The compiler wrappers of Nix take flags from the environment, including
      #  the include paths of dependencies. ccache does not hash these on its own, and would return objects built
      #  against another version of a dependency.
      ccacheCompilerCheck = pkgs.writeShellScript "ccache-compiler-check" ''
        realpath -- "$1"
        printf '%s\n' "$NIX_CFLAGS_COMPILE_BEFORE" "$NIX_CFLAGS_COMPILE" "$NIX_CXXSTDLIB_COMPILE" \
          "$NIX_HARDENING_ENABLE" "$NIX_ENFORCE_NO_NATIVE"
      '';
      # Limits how many compilers run at once over all builds of the user. The script is the same as in Mata and
      #  Z3-Noodler, whose builds share the slots.
      compileSlot = pkgs.writeScript "compile-slot" ''
        #!${lib.getExe pkgs.perl}
        ${builtins.readFile ./compile-slot.pl}
      '';
    in
    {
      devShells.default = pkgs.mkShell {
        name = "smt-bench-dev";

        packages = with pkgs; [
          pythonEnv
          uv

          # Runtime of pycobench and the scripts in 'bench/' and 'bin/'.
          time # GNU time, measures runtime and peak memory.
          expect # unbuffer, used by run_all_noodler.sh.
          z3 # The 'z3' tool of bin/tool_info.sh.

          # download_smt_benchmarks.sh
          curl
          zstd

          # scripts/build_version.sh and scripts/compare_versions.sh; the C++ compiler and make come with mkShell.
          cmake
          ccache
          git
          gh # Resolves 'pr/<N>' revisions.
          mimalloc # Linked into the builds of Z3-Noodler and Mata that find it.

          just
          nixd
          nixfmt
        ];
        # perf, for scripts/compare_search.py, exists only on Linux.
        nativeBuildInputs = lib.optional pkgs.stdenv.hostPlatform.isLinux pkgs.perf;

        env = {
          # 'uv run' uses the Nix environment instead of creating '.venv'.
          UV_PROJECT_ENVIRONMENT = "${pythonEnv}";
          UV_NO_SYNC = "1";
          UV_PYTHON = pkgs.python3.interpreter;
          UV_PYTHON_DOWNLOADS = "never";

          # Read by CMake when it configures a build directory.
          CMAKE_CXX_COMPILER_LAUNCHER = "ccache";
          CCACHE_COMPILERCHECK = "${ccacheCompilerCheck} %compiler%";
          # Runs only the compilations that miss the cache, so cache hits never wait for a slot.
          CCACHE_PREFIX = "${compileSlot}";
          # Share builds with debug information between revisions, too. It may then name the sources of the revision
          #  that compiled the object first.
          CCACHE_NOHASHDIR = "1";
        };

        shellHook = ''
          unset PYTHONPATH

          # Paths below the main checkout are hashed as relative, so that the revisions in 'build/versions' share the
          #  cache, also between worktrees.
          CCACHE_BASEDIR="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
          case "$CCACHE_BASEDIR" in
            */.git) CCACHE_BASEDIR="''${CCACHE_BASEDIR%/.git}" ;;
            *) CCACHE_BASEDIR="$PWD" ;;
          esac
          export CCACHE_BASEDIR

          # As the slots are shared, every build may ask for all of them.
          default_jobs=$((($(nproc) * 7 + 7) / 8))
          export COMPILE_SLOTS="''${COMPILE_SLOTS:-$default_jobs}"
          if [ "$COMPILE_SLOTS" != 0 ]; then default_jobs="$COMPILE_SLOTS"; fi
          export JOBS="''${JOBS:-$default_jobs}"
          unset default_jobs
        '';
      };
    };
}
