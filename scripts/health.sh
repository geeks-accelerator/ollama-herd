#!/usr/bin/env bash
# Project health check — one command to know if everything is good.
# Usage: ./scripts/health.sh
#
# Checks: tests pass, lint clean, format clean, test count hasn't dropped,
# every quoted test/check count is current, no known vulnerabilities in the
# locked dependency set.

set -euo pipefail

# A ratchet against tests silently disappearing: lower it only for a deliberate
# deletion, and say which.  Lowered from 1945 on 2026-10-24 when the gotomy.ai
# platform integration and its seven test modules were removed
# (docs/plans/remove-platform-integration.md); kept 8 under the count, as before.
EXPECTED_MIN_TESTS=1923
PASS=0
FAIL=0
RESULTS=()

green() { printf "\033[32m✓ %s\033[0m\n" "$1"; }
red()   { printf "\033[31m✗ %s\033[0m\n" "$1"; }
yellow(){ printf "\033[33m⚠ %s\033[0m\n" "$1"; }

record_pass() { green "$1"; RESULTS+=("PASS: $1"); PASS=$((PASS + 1)); }
record_fail() { red "$1";   RESULTS+=("FAIL: $1"); FAIL=$((FAIL + 1)); }

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Ollama Herd — Project Health Check"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

# 1. Tests pass
echo "Running tests..."
TEST_OUTPUT=$(uv run pytest --tb=short 2>&1) || true
if echo "$TEST_OUTPUT" | grep -q "passed"; then
    # Extract test count
    TEST_COUNT=$(echo "$TEST_OUTPUT" | grep -oE '[0-9]+ passed' | grep -oE '[0-9]+')
    if [ -n "$TEST_COUNT" ] && [ "$TEST_COUNT" -ge "$EXPECTED_MIN_TESTS" ]; then
        record_pass "Tests pass ($TEST_COUNT passed, expected ≥$EXPECTED_MIN_TESTS)"
    elif [ -n "$TEST_COUNT" ]; then
        record_fail "Test count dropped ($TEST_COUNT passed, expected ≥$EXPECTED_MIN_TESTS)"
    else
        record_fail "Could not parse test count"
    fi

    # Check for failures
    if echo "$TEST_OUTPUT" | grep -qE '[0-9]+ failed'; then
        FAILED_COUNT=$(echo "$TEST_OUTPUT" | grep -oE '[0-9]+ failed' | grep -oE '[0-9]+')
        record_fail "$FAILED_COUNT test(s) failed"
    fi
else
    record_fail "Tests did not pass"
    echo "$TEST_OUTPUT" | tail -20
fi

# 2. Lint clean
echo "Running linter..."
LINT_OUTPUT=$(uv run ruff check src/ 2>&1) && LINT_EXIT=0 || LINT_EXIT=$?
if [ "$LINT_EXIT" -eq 0 ]; then
    record_pass "Lint clean (ruff check)"
else
    LINT_ERRORS=$(echo "$LINT_OUTPUT" | grep -cE '^\s+-->' || true)
    record_fail "Lint issues ($LINT_ERRORS findings — run: uv run ruff check src/)"
fi

# 3. Format clean
echo "Checking format..."
FORMAT_OUTPUT=$(uv run ruff format --check src/ 2>&1) && FORMAT_EXIT=0 || FORMAT_EXIT=$?
if [ "$FORMAT_EXIT" -eq 0 ]; then
    record_pass "Format clean (ruff format)"
else
    FORMAT_COUNT=$(echo "$FORMAT_OUTPUT" | grep -oE "[0-9]+ files? would be reformatted" | grep -oE "^[0-9]+" || true)
    record_fail "Format issues ($FORMAT_COUNT file(s) — run: uv run ruff format src/)"
fi

# 4. Every quoted test and check count matches the real one: CLAUDE.md,
#    README.md, AGENTS.md and the skills, by shape, skipping CLAUDE.md's
#    release history.  It used to compare the test count in two files only,
#    so releases refreshed those and left the rest stale (docs/issues.md).
echo "Checking quoted test and check counts..."
if [ -n "${TEST_COUNT:-}" ]; then
    QUOTE_OUTPUT=$(uv run python scripts/check_count_quotes.py "$TEST_COUNT" 2>&1) && QUOTE_EXIT=0 || QUOTE_EXIT=$?
    if [ "$QUOTE_EXIT" -eq 0 ]; then
        record_pass "Quoted counts match (${QUOTE_OUTPUT#all quotes match: })"
    else
        STALE=$(echo "$QUOTE_OUTPUT" | grep -c . || true)
        record_fail "$STALE stale count quote(s) — update them:"
        echo "$QUOTE_OUTPUT"
    fi
else
    yellow "Could not verify quoted counts (no test count)"
fi

# 5. No known vulnerabilities in the locked dependency set (all extras,
#    since the node's embedding servers parse network input too)
echo "Auditing dependencies..."
AUDIT_REQS=$(mktemp)
uv export --all-extras --no-hashes --format requirements-txt -q > "$AUDIT_REQS"
# Accepted advisories, each with its reason and removal condition in docs/issues.md.
# Only for code herd never reaches; remove an entry once a fixed version exists.
#   GHSA-rr9w-vmjp-9cg9: Pillow ImageMath (herd never uses ImageMath), no fix yet
AUDIT_IGNORE=(--ignore-vuln GHSA-rr9w-vmjp-9cg9)
AUDIT_OUTPUT=$(uvx pip-audit -r "$AUDIT_REQS" --no-deps --disable-pip "${AUDIT_IGNORE[@]}" 2>&1) && AUDIT_EXIT=0 || AUDIT_EXIT=$?
rm -f "$AUDIT_REQS"
if [ "$AUDIT_EXIT" -eq 0 ]; then
    record_pass "No known vulnerabilities (pip-audit)"
else
    AUDIT_SUMMARY=$(echo "$AUDIT_OUTPUT" | grep -oE 'Found [0-9]+ known vulnerabilit[a-z]+ in [0-9]+ packages?' || true)
    record_fail "${AUDIT_SUMMARY:-pip-audit failed} — run: uvx pip-audit -r <(uv export --all-extras --no-hashes --format requirements-txt)"
    echo "$AUDIT_OUTPUT" | grep -vE '^WARNING' | tail -20
fi

# Summary
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
if [ "$FAIL" -eq 0 ]; then
    green "HEALTHY — $PASS/$((PASS + FAIL)) checks passed"
else
    red "UNHEALTHY — $FAIL check(s) failed ($PASS passed)"
fi
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

exit "$FAIL"
