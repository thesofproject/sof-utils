# SOF Utilities (`sof-utils`) Agent Workflows and Rules

This document outlines the rules AI agents must follow when checking out branches, writing code, documenting features, packaging tools, and running checks in `sof-utils`. Follow these rules carefully:

## Repository Overview

* `sof-builder/` — GTK4 Topology2 visual graph editor, IPC4 `.tplg` compiler, and testbench studio (Python / GTK4).
* `sof-ucm/` — GTK4 end-to-end audio pipeline visualizer and ALSA UCM2 editor (Python / GTK4, with `tests/`).
* `sof-top/` — GTK4 live DSP resource, SRAM/DRAM memory, and task monitor plus `sof-top-cli` (Python / GTK4).
* `sof-probes/` — Probes extraction stream parser (Rust, no crates and no unsafe code).
* `sof-remote-server/` — C TCP telemetry and control daemon (`sof_remote_server`) and CLI (`sof-remote`) for Linux (ALSA) and Android (Bionic / `NO_ALSA` / TinyALSA / TinyCompress).
* `sof-testbench/` — Multi-core LL/DP host DSP simulator (`sof-testbench4`), `sof-tb-ctl`, host runtime (`arch/host/`, `platform/library/`), and 5-tier test suite (`run_test_suite.sh`).
* `sof-tplg-parser/` — ALSA topology (`.tplg`) IPC3/IPC4 parser library (`libsof_tplg_parser.a`).
* `Makefile`, `CMakeLists.txt`, `west.yml`, `debian/`, `packaging/rpm/`, `.github/workflows/` — Top-level build, West manifest, packaging, and CI workflows.

## Development Standards

### Commitment and Sign-off Rules
* **Commit Subject:** Must be 75 characters or fewer, must not end with a period, and must follow the format `tool: short description` (or `tool: component: short description`) matching the `sof-utils` git history. Use `git log --oneline -10 -- <file>` to determine the appropriate prefix. Examples:
  * `sof-top: look up the DSP clock from the PCI ID`
  * `sof-remote-server: fix SOF card selection and boot wake`
  * `sof-builder: add binary .tplg opening and ABI version matching`
  * `sof-ucm: guard GTK4 widget unit test when headless`
* **Patch Scope:** Keep each commit small and focused on one logical change (or tightly bound helpers), ensuring every commit compiles cleanly and passes checks for easy review and bisection. Avoid bundling unrelated tool, packaging, testbench, or CI changes into a single commit.
* **Commit Body & Line Wrap:** Separate the subject and body with a blank line, describe the changes and rationale clearly, and wrap body lines at 75 characters or fewer (trailers and URLs are exempt). Enforced by CI via `scripts/check_commits.py`.
* **Sign-off:** All commits must carry a `Signed-off-by: Name <email>` trailer matching the local git config identity (`git commit -s`). When an AI agent creates or updates commits on the developer's behalf, it SHOULD include `Signed-off-by:` using the developer's configured git identity (`git commit -s`) unless the developer instructs otherwise.

### Documentation and Licensing Requirements
* **SPDX Headers:** All new source, script, build, and workflow files must include an `SPDX-License-Identifier:` header in the first 5 lines (`BSD-3-Clause` across the repo, or `(GPL-2.0-only OR BSD-3-Clause)` in `sof-remote-server/`). This is enforced by CI.
* **C API Comments:** Any new public C functions, structs, or wire protocol definitions (`sof_remote_proto.h`, `sof-tplg-parser/include/`, `sof-testbench/include/`) should include clear Doxygen-style comments.
* **Documentation Consistency:** When adding or modifying features, CLI options, environment variables, or build/packaging targets, review and update the corresponding tool `README.md` and top-level `README.md` so documentation stays in sync with code.

### Codestyle and Linting
* **C Code (`sof-remote-server/`, `sof-testbench/`, `sof-tplg-parser/`):** Use `clangd` and compiler warnings (`-Wall -Wextra`; `sof-testbench` and `sof-tplg-parser` build with `-Werror`) instead of `checkpatch`. Keep `sof-remote-server` compiling cleanly under both GCC and Clang, both Make and CMake, and both ALSA and `-DNO_ALSA` / Android NDK builds.
* **Python Code (`sof-builder/`, `sof-ucm/`, `sof-top/`):** Must pass bytecode compilation (`make check`) and `ruff check --select E9,F63,F7,F82` with zero fatal syntax or undefined-name errors (including deferred type annotations).
* **Rust Code (`sof-probes/`):** Must pass `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings` and `make check`.
* **YAML, Shell, and Desktop Files:**
  * `.github/workflows/*.yml` and `west.yml` must start with `---` and pass `yamllint -f parsable -d '{extends: default, rules: {line-length: {max: 100}}}' --strict`.
  * Shell scripts (`*.sh`) must pass `bash -n`.
  * Desktop entry files (`*.desktop`) must pass `desktop-file-validate`.

### Packaging, Protocol, and Headless Test Rules
* **Keep Packaging and Install Targets Synchronized:** Whenever adding a new Python module, script, `.desktop` file, or tool directory, update all of:
  * the tool's `pyproject.toml` (`py-modules` / packages / scripts),
  * the tool's `Makefile` (`check`, `install`, `uninstall`) and top-level `Makefile`,
  * `debian/control` and `packaging/rpm/sof-utils.spec`.
  Verify that installed wheels and `/usr/bin/*` entrypoints work from outside the repository tree (e.g., from `/tmp`) and that `make uninstall` leaves no orphaned files.
* **Headless-Safe GTK4 Unit Tests:** Any unit test that instantiates a `Gtk.Widget` subclass must call `Gtk.init_check()` and skip cleanly if `Gdk.Display.get_default() is None` so headless builds do not segfault. In CI, GTK4 test suites run under `xvfb-run -a` with `GDK_BACKEND=x11` and `GSK_RENDERER=cairo`.
* **Wire & Telemetry Protocol Consistency:** Any change to `SOFR` / `TEL2` / `PMW2` / `SOFZ` protocol definitions (`sof-remote-server/sof_remote_proto.h`, `sof-testbench/include/testbench/sof_remote_proto.h`) must keep `sof-remote-server`, `sof-top`, `sof-builder`, and `sof-testbench` in sync.
* **GitHub Actions Security:** Pin third-party actions to full 40-character commit SHAs with version comments, use least-privilege `permissions`, set `persist-credentials: false` on checkouts, and keep `.github/workflows/` clean under `zizmor`.

### Local Verification Before Opening a PR
Run the checks matching the files you modified (these mirror `.github/workflows/ci.yml` and `.github/workflows/codestyle.yml`):

```bash
# Commit message validation (subject, 75-char wrap, Signed-off-by)
python3 scripts/check_commits.py origin/main..HEAD

# Python syntax and unit tests
make check

# Fatal Python lint (including extensionless CLI entrypoints)
ruff check --select E9,F63,F7,F82 . sof-builder/sof-builder sof-ucm/sof-ucm sof-top/sof-top sof-top/sof-top-cli

# Rust format, lint and tests
(cd sof-probes && cargo fmt --check && cargo clippy --all-targets -- -D warnings && make check)

# C remote server build (Make and CMake)
make -C sof-remote-server all
cmake -G Ninja -S sof-remote-server -B build-remote-cmake && cmake --build build-remote-cmake

# YAML, shell, and desktop validation
yamllint -f parsable -d '{extends: default, rules: {line-length: {max: 100}}}' --strict .github/workflows/*.yml *.yml
bash -n sof-testbench/run_test_suite.sh
find . -maxdepth 3 -name '*.desktop' -print0 | xargs -0 -r desktop-file-validate

# Packaging verification (pass RPMBUILD="rpmbuild --nodeps" on Debian/Ubuntu hosts)
make WITH_TESTBENCH=0 deb
make WITH_TESTBENCH=0 RPMBUILD="rpmbuild --nodeps" rpm
```
