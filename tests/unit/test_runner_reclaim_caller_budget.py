"""AADS-RUNNER-WT-RECLAIM-CALLER-BUDGET-20261202-R4."""
from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import pytest


class Call(NamedTuple):
    n: int
    b: int
    span: str


class ReclaimCallError(Exception):
    """A reclaim call is missing or violates the caller contract."""


def parse_reclaim_calls(text: str) -> list[Call]:
    """Find every target call and reject the input if any call is malformed."""
    logical_lines: list[str] = []
    current = ""
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
        else:
            logical_lines.append(current + line)
            current = ""
    if current:
        logical_lines.append(current)

    call_pattern = re.compile(
        r'timeout\s+([0-9]+)\s+bash\s+"\$_reclaim_script"'
    )
    assignment_pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.+$", re.DOTALL)
    separators = re.compile(r";|&&|\|\||\||\$\(|\(")
    calls: list[Call] = []

    for line in logical_lines:
        for match in call_pattern.finditer(line):
            prefix_start = 0
            for separator in separators.finditer(line, 0, match.start()):
                prefix_start = separator.end()
            prefix = line[prefix_start:match.start()].strip()
            tokens = prefix.split()
            if any(not assignment_pattern.fullmatch(token) for token in tokens):
                raise ReclaimCallError(
                    f"Prefix token is not NAME=VALUE assignment: {prefix!r}"
                )

            budgets = [
                token.split("=", 1)[1]
                for token in tokens
                if token.split("=", 1)[0] == "RUNNER_WT_TOTAL_BUDGET"
            ]
            if len(budgets) != 1:
                raise ReclaimCallError(
                    "Expected exactly one RUNNER_WT_TOTAL_BUDGET assignment "
                    f"before call; found {len(budgets)}"
                )
            if re.fullmatch(r"[0-9]+", budgets[0]) is None:
                raise ReclaimCallError(
                    f"RUNNER_WT_TOTAL_BUDGET value is not an integer: {budgets[0]!r}"
                )

            n = int(match.group(1))
            b = int(budgets[0])
            if not 0 < b < n:
                raise ReclaimCallError(f"Invariant 0 < B < N violated: B={b}, N={n}")
            calls.append(Call(n=n, b=b, span=match.group(0)))

    if not calls:
        raise ReclaimCallError("No reclaim calls found in text")
    return calls



def test_legacy_budget_over_timeout_raises():
    text = 'RUNNER_WT_TOTAL_BUDGET=95 timeout 90 bash "$_reclaim_script"'
    with pytest.raises(ReclaimCallError, match="Invariant"):
        parse_reclaim_calls(text)

def test_legacy_non_integer_budget_raises():
    text = 'RUNNER_WT_TOTAL_BUDGET=80oops timeout 90 bash "$_reclaim_script"'
    with pytest.raises(ReclaimCallError, match="not an integer"):
        parse_reclaim_calls(text)

def test_legacy_other_script_name_raises():
    text = 'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_other_script"'
    with pytest.raises(ReclaimCallError, match="No reclaim calls"):
        parse_reclaim_calls(text)

def test_n1_invalid_second_call_raises():
    text = (
        'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"; '
        'RUNNER_WT_TOTAL_BUDGET=0 timeout 90 bash "$_reclaim_script"'
    )
    with pytest.raises(ReclaimCallError, match="Invariant"):
        parse_reclaim_calls(text)

def test_n2_missing_budget_on_second_call_raises():
    text = (
        'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script" && '
        'timeout 90 bash "$_reclaim_script"'
    )
    with pytest.raises(ReclaimCallError, match="exactly one"):
        parse_reclaim_calls(text)

def test_n3_budget_on_prior_command_raises():
    text = (
        'RUNNER_WT_TOTAL_BUDGET=80 true; '
        'timeout 90 bash "$_reclaim_script"'
    )
    with pytest.raises(ReclaimCallError, match="exactly one"):
        parse_reclaim_calls(text)

def test_n4_duplicate_budget_raises():
    text = (
        'RUNNER_WT_TOTAL_BUDGET=80 RUNNER_WT_TOTAL_BUDGET=50 '
        'timeout 90 bash "$_reclaim_script"'
    )
    with pytest.raises(ReclaimCallError, match="exactly one"):
        parse_reclaim_calls(text)

def test_n5_budget_after_call_raises():
    text = 'timeout 90 bash "$_reclaim_script" RUNNER_WT_TOTAL_BUDGET=80'
    with pytest.raises(ReclaimCallError, match="exactly one"):
        parse_reclaim_calls(text)

def test_n6_non_assignment_prefix_token_raises():
    text = 'echo RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"'
    with pytest.raises(ReclaimCallError, match="NAME=VALUE"):
        parse_reclaim_calls(text)

def test_missing_target_call_raises():
    with pytest.raises(ReclaimCallError, match="No reclaim calls"):
        parse_reclaim_calls("no target call here")



def test_p1_single_valid_call_ok():
    calls = parse_reclaim_calls(
        'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"'
    )
    assert len(calls) == 1
    assert (calls[0].n, calls[0].b) == (90, 80)

def test_p2_two_valid_calls_ok():
    calls = parse_reclaim_calls(
        'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script" && '
        'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"'
    )
    assert len(calls) == 2
    assert [(call.n, call.b) for call in calls] == [(90, 80), (90, 80)]

def test_p3_continued_environment_assignment_ok():
    text = (
        'PG_CONTAINER=x \\\n'
        'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"'
    )
    calls = parse_reclaim_calls(text)
    assert len(calls) == 1
    assert (calls[0].n, calls[0].b) == (90, 80)

def test_p4_unequal_script_lists_fail_comparison():
    first = 'RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"'
    second = (
        first
        + ' && RUNNER_WT_TOTAL_BUDGET=80 timeout 90 bash "$_reclaim_script"'
    )
    assert parse_reclaim_calls(first) != parse_reclaim_calls(second)



def test_bash_syntax_ok():
    import subprocess

    root = Path(__file__).resolve().parents[2]
    for script in (root / "scripts/pipeline-runner.sh", root / "scripts/pipeline-runner.sh.local"):
        result = subprocess.run(["bash", "-n", str(script)], check=False)
        assert result.returncode == 0, f"bash -n failed: {script}"

def test_both_scripts_have_identical_valid_call_lists_ok():
    root = Path(__file__).resolve().parents[2]
    main_calls = parse_reclaim_calls((root / "scripts/pipeline-runner.sh").read_text())
    local_calls = parse_reclaim_calls((root / "scripts/pipeline-runner.sh.local").read_text())
    assert len(main_calls) == len(local_calls)
    assert main_calls == local_calls
    for call in main_calls:
        assert call.b == 80
        assert call.n == 90
