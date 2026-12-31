"""Structural regression checks runnable even without the application dependencies."""
import ast
import unittest
from pathlib import Path


class LockHoldStructureTest(unittest.TestCase):
    def test_periodic_lock_is_nonblocking(self):
        path = Path(__file__).resolve().parents[2] / 'app/services/runner_todo_sync.py'
        module = ast.parse(path.read_text())
        sync = next(node for node in module.body if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == 'sync_runner_todos')
        calls = [node for node in ast.walk(sync) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == '_lock']
        self.assertEqual(len(calls), 1)
        self.assertTrue(any(keyword.arg == 'wait' and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value is False for keyword in calls[0].keywords))


if __name__ == '__main__':
    unittest.main()
