#!/usr/bin/env python3
"""
Test for R-AUTH prompt block consistency in pipeline-runner.sh scripts.

Verifies:
1. [R-AUTH] 인증 토큰 규칙 block exists exactly once per file
2. Fallback order is corrected: ANTHROPIC_AUTH_TOKEN_2 (not API_KEY_FALLBACK)
3. No API_KEY_FALLBACK strings remain in the R-AUTH block
4. Both scripts are byte-identical
5. Both scripts pass bash -n (syntax check)
"""

import re
import subprocess
import tempfile
import os


def read_script_file(path: str) -> str:
    """Read script file content."""
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def test_rauth_block_exists_exactly_once():
    """Test that [R-AUTH] block exists exactly once per file."""
    runner_sh = read_script_file('scripts/pipeline-runner.sh')
    runner_sh_local = read_script_file('scripts/pipeline-runner.sh.local')

    # Count [R-AUTH] blocks
    count_sh = runner_sh.count('[R-AUTH]')
    count_local = runner_sh_local.count('[R-AUTH]')

    assert count_sh == 1, f"Expected 1 [R-AUTH] block in pipeline-runner.sh, found {count_sh}"
    assert count_local == 1, f"Expected 1 [R-AUTH] block in pipeline-runner.sh.local, found {count_local}"


def test_rauth_block_has_corrected_fallback_order():
    """Test that the fallback order uses ANTHROPIC_AUTH_TOKEN_2."""
    runner_sh = read_script_file('scripts/pipeline-runner.sh')

    # Find the R-AUTH block
    match = re.search(
        r'\[R-AUTH\].*?(?=\n\${|\n위|\n\n|\Z)',
        runner_sh,
        re.DOTALL
    )
    assert match, "Could not find [R-AUTH] block"

    rauth_block = match.group(0)

    # Check for the corrected line
    expected_line = "2계정 스위치: ANTHROPIC_AUTH_TOKEN(1순위) → ANTHROPIC_AUTH_TOKEN_2(2순위) → Gemini LiteLLM(3순위)"
    assert expected_line in rauth_block, \
        f"Expected line not found in R-AUTH block.\nExpected:\n{expected_line}\n\nBlock:\n{rauth_block}"


def test_rauth_block_no_api_key_fallback():
    """Test that API_KEY_FALLBACK string does not appear in R-AUTH block."""
    runner_sh = read_script_file('scripts/pipeline-runner.sh')

    # Find the R-AUTH block
    match = re.search(
        r'\[R-AUTH\].*?(?=\n\${|\n위|\n\n|\Z)',
        runner_sh,
        re.DOTALL
    )
    assert match, "Could not find [R-AUTH] block"

    rauth_block = match.group(0)

    # API_KEY_FALLBACK should not appear in the block
    assert 'API_KEY_FALLBACK' not in rauth_block, \
        f"API_KEY_FALLBACK found in R-AUTH block (should use ANTHROPIC_AUTH_TOKEN_2)"


def test_scripts_are_byte_identical():
    """Test that both script files are byte-identical."""
    with open('scripts/pipeline-runner.sh', 'rb') as f:
        content_sh = f.read()
    with open('scripts/pipeline-runner.sh.local', 'rb') as f:
        content_local = f.read()

    assert content_sh == content_local, \
        f"Scripts differ: {len(content_sh)} bytes vs {len(content_local)} bytes"


def test_scripts_pass_bash_syntax_check():
    """Test that both scripts pass bash -n syntax check."""
    for script in ['scripts/pipeline-runner.sh', 'scripts/pipeline-runner.sh.local']:
        result = subprocess.run(
            ['bash', '-n', script],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0, \
            f"{script} syntax check failed:\n{result.stderr}"


if __name__ == '__main__':
    # Run all tests
    test_rauth_block_exists_exactly_once()
    print("✓ R-AUTH block exists exactly once")

    test_rauth_block_has_corrected_fallback_order()
    print("✓ R-AUTH block has corrected fallback order")

    test_rauth_block_no_api_key_fallback()
    print("✓ R-AUTH block has no API_KEY_FALLBACK")

    test_scripts_are_byte_identical()
    print("✓ Scripts are byte-identical")

    test_scripts_pass_bash_syntax_check()
    print("✓ Scripts pass bash -n syntax check")

    print("\nAll tests passed!")
