"""Execute the production bash JSON builder, API and actual prompt builder."""
import asyncio
import json
import os
from pathlib import Path
import subprocess

import pytest

from app.api import code_review
from tests.unit.test_code_reviewer_result_evidence import DIFF, final_llm

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('remote_bundle', [False, True])
@pytest.mark.parametrize('script', ['pipeline-runner.sh', 'pipeline-runner.sh.local'])
def test_first_review_uses_current_file_without_db_result(script, remote_bundle, tmp_path, final_llm):  # noqa: F811
    text = (ROOT / 'scripts' / script).read_text()
    start = text.index('review_body_with_current_result() {')
    end = text.index('\n}', start) + 2
    output = tmp_path / 'current-output'
    secret = 'synthetic-shell-secret-987654321'
    # Evidence beyond legacy head -c 50000 must reach review as well.
    output.write_text('padding line\n' * 5000 + '\nPASSWORD=' + secret + '\nCURRENT_EXECUTION_TAIL')
    body = json.dumps(dict(job_id='runner-first', project='AADS', diff=DIFF, instruction='check'))
    env = dict(os.environ, PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get('PYTHONPATH', ''))
    if remote_bundle:
        env.pop('PYTHONPATH', None)
    run = subprocess.run(['bash', '-c', text[start:end] + '\nreview_body_with_current_result "$1" "$2"',
                          'bash', body, str(output)], env=env, cwd=tmp_path if remote_bundle else ROOT, text=True, capture_output=True, check=True)
    assert secret not in run.stderr
    if not remote_bundle:
        assert secret not in run.stdout
    req = code_review.CodeReviewRequest(**json.loads(run.stdout))
    assert req.result_output is None
    assert req._result_evidence['original_chars'] == len(output.read_text())
    assert req._result_evidence['truncated']
    result = asyncio.run(code_review.review_code_diff(req))
    assert result.verdict == 'REQUEST_CHANGES'
    assert 'CURRENT_EXECUTION_TAIL' in final_llm.await_args.kwargs['prompt']
    assert secret not in final_llm.await_args.kwargs['prompt']
