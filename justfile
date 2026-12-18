# Front door: test-one python|ts <selector...> for focused work, test-fast for
# affected tests, test-full for deliberate full verification. Checkout-local .tt.toml
# governs broad execution; hygiene always runs. Hook timers measure hygiene only. Fresh clone:
# `git config core.hooksPath .githooks`.
# Every recipe runs through the vendored timing wrapper tools/tt (source of truth: ops
# bin/tt) so the run is recorded. Reference: ops docs/tooling.md (vendoring and adoption)
# and ops docs/test-execution-policy.md (run records).

set quiet
set positional-arguments

tt := "python3 tools/tt"

# Two packages, so each command is written once per package and the whole-repo commands
# below are composed from them. Recipes, hooks, and CI all run these, so none of the
# three can drift from the others. Each is a subshell: `cd` must not leak to the next.
# py_test_cmd leaves `pytest` bare on purpose — pyproject's addopts already carries `-q`,
# and a second `-q` is `-qq`, which drops the summary line the wrapper counts tests from.
# py_fast_cmd passes `-v` to cancel that `-q` (verbosity 0): testmon's header is part of
# the pytest report header, which `-q` suppresses.
py_fast_cmd := "(cd python && uv run --frozen pytest -v --testmon --junitxml=\"${TT_JUNIT_DIR:?run through tt}/pytest.xml\")"
py_test_cmd := "(cd python && uv run --frozen pytest --junitxml=\"${TT_JUNIT_DIR:?run through tt}/pytest.xml\")"
py_check_cmd := "(cd python && uv run --frozen ruff check . && uv run --frozen pyright src)"

ts_fast_cmd := "(cd ts && npm test -- --changed --passWithNoTests --reporter=default --reporter=junit --outputFile.junit=\"${TT_JUNIT_DIR:?run through tt}/vitest.xml\")"
ts_test_cmd := "(cd ts && npm test -- --reporter=default --reporter=junit --outputFile.junit=\"${TT_JUNIT_DIR:?run through tt}/vitest.xml\")"
ts_check_cmd := "(cd ts && npm run typecheck && npm run check)"

fast_cmd := py_fast_cmd + " && " + ts_fast_cmd
test_cmd := py_test_cmd + " && " + ts_test_cmd
check_hygiene_cmd := "sh scripts/check-hygiene"
check_code_cmd := py_check_cmd + " && " + ts_check_cmd

ci_remote := "origin"
# Validated by branch CI and the manual Release callable path.
ci_suite_refs := "refs/heads/* refs/tags/v*"

# Affected-only: the inner loop. An empty selection is a result, not a failure.
test-fast:
    {{tt}} test-fast -- sh -c '{{fast_cmd}}'

# Selectors are relative to the chosen package; argv never enters shell source.
test-one language +args:
    {{tt}} test-one -- sh -c 'case "$1" in python) shift; cd python && exec uv run --frozen pytest --junitxml="${TT_JUNIT_DIR:?run through tt}/pytest.xml" "$@";; ts) shift; cd ts && exec npm test -- --reporter=default --reporter=junit --outputFile.junit="${TT_JUNIT_DIR:?run through tt}/vitest.xml" "$@";; *) echo "test-one: expected python or ts" >&2; exit 2;; esac' test-one "$@"

# Run once after `git worktree add` and after a dependency change. The suite reads
# only tracked fixtures under `fixtures/` (no gitignored inputs); `scripts/setup`
# prepares managed Python storage when `work-link` is on PATH (falling back to local
# package environments otherwise), installs both frozen lockfiles, builds TypeScript
# and restores Dropbox marks where required.
setup:
    {{tt}} setup -- sh scripts/setup

# The full suite, both languages.
test:
    {{tt}} test -- sh -c '{{test_cmd}}'

test-full:
    TT_FORCE=1 just test

check-hygiene:
    {{tt}} check-hygiene -- sh -c '{{check_hygiene_cmd}}'

check-code:
    {{tt}} check-code -- sh -c '{{check_code_cmd}}'

check:
    just check-hygiene
    just check-code

gate:
    just check
    just test

# Render the generated regions of README.md and AGENTS.md from identity.toml and
# tools/family.toml. The only thing that edits those regions; `check` refuses a commit
# while they are out of date.
docs:
    {{tt}} docs -- python3 tools/ops-docs write

# Hook timers cover hygiene; broad children record execution or policy skips.
hook-pre-commit:
    {{tt}} hook-pre-commit -- sh -c '{{check_hygiene_cmd}}'
    just check-code

# The full push route; uncovered policy-off pushes retain hygiene and warn.
hook-pre-push:
    {{tt}} hook-pre-push -- sh -c '{{check_hygiene_cmd}}'
    just check-code
    just test

hook-pre-push-fast:
    {{tt}} hook-pre-push-fast -- sh -c '{{check_hygiene_cmd}}'
    just check-code
    just test-fast

# CI adds persistent reporting flags without changing suite selection.
ci_evidence_cmd := "case \"${NODES_CI_EVIDENCE_DIR:?set NODES_CI_EVIDENCE_DIR}\" in /*) ;; *) echo \"CI evidence path must be absolute\" >&2; exit 2;; esac"

# CI keeps its two-job matrix (Python 3.11/3.13, Node 20/24); each job runs the recipe
# for its package, so the complete package check is one recorded number.
# CI adds JUnit paths while preserving complete-suite selection and check order. `tasks check` is not in them: the
# `tasks` binary is not installed on a runner.
ci-python:
    {{tt}} ci-python -- sh -c '{{ci_evidence_cmd}}; (cd python && uv run --frozen pytest --junitxml="$NODES_CI_EVIDENCE_DIR/pytest.xml") && {{py_check_cmd}}'

ci-typescript:
    {{tt}} ci-typescript -- sh -c '{{ci_evidence_cmd}}; (cd ts && npm test -- --reporter=default --reporter=junit --outputFile.junit="$NODES_CI_EVIDENCE_DIR/vitest.xml") && {{ts_check_cmd}}'
