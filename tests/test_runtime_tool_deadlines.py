"""Active task wall-clock limits bound real command/verifier subprocesses."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from onecode.kernel.model_budget import ModelRuntimeBudget, model_budget_scope


class RuntimeToolDeadlineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)

    def test_command_process_obeys_short_shared_deadline(self):
        from onecode.kernel.execution_tools import RunCommandTool

        script = self.workspace / 'wait.py'
        script.write_text("import time\nfrom pathlib import Path\ntime.sleep(3)\nPath('late').write_text('bad')\n")
        started = time.monotonic()
        with patch.dict(os.environ, {'ONECODE_RUN_COMMAND_SANDBOX': 'host'}), \
                model_budget_scope(ModelRuntimeBudget(max_wallclock_seconds=0.2)):
            result = RunCommandTool().execute({'argv': [sys.executable, 'wait.py'], 'timeout_seconds': 20}, self.workspace)
        self.assertEqual(result['reason'], 'command_timeout')
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse((self.workspace / 'late').exists())

    def test_verifier_process_obeys_short_shared_deadline(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierSpec, run_verifier

        (self.workspace / 'tests.py').write_text(
            "import unittest,time\nfrom pathlib import Path\nclass Slow(unittest.TestCase):\n"
            " def test_slow(self):\n  time.sleep(3)\n  Path('late').write_text('bad')\n")
        observed_timeouts = []
        def sandbox_process(config, argv):
            observed_timeouts.append(config.timeout_seconds)
            return subprocess.run([sys.executable, *argv[1:]], cwd=self.workspace, capture_output=True,
                                  text=True, timeout=config.timeout_seconds)
        started = time.monotonic()
        with model_budget_scope(ModelRuntimeBudget(max_wallclock_seconds=1.5)), \
                patch('onecode.kernel.verifier.with_runnable_image', side_effect=lambda config: config), \
                patch('onecode.kernel.verifier.image_platform_mismatch', return_value=False), \
                patch('onecode.kernel.verifier.run_in_sandbox', side_effect=sandbox_process):
            result = run_verifier(self.workspace, VerifierSpec('slow', [sys.executable, '-m', 'unittest', 'tests'], '.', 20000),
                                  sandbox_config=SandboxConfig(self.workspace))
        self.assertEqual(result.reason, 'verifier_timeout')
        self.assertEqual(observed_timeouts, [1])
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse((self.workspace / 'late').exists())

    def test_subsecond_verifier_budget_refuses_dispatch_without_rounding_up(self):
        from onecode.kernel.sandbox import SandboxConfig
        from onecode.kernel.verifier import VerifierSpec, run_verifier

        with model_budget_scope(ModelRuntimeBudget(max_wallclock_seconds=0.2)), \
                patch('onecode.kernel.verifier.with_runnable_image', side_effect=lambda config: config), \
                patch('onecode.kernel.verifier.image_platform_mismatch', return_value=False), \
                patch('onecode.kernel.verifier.run_in_sandbox') as launch:
            result = run_verifier(self.workspace, VerifierSpec('slow', [sys.executable, '-m', 'unittest'], '.', 20000),
                                  sandbox_config=SandboxConfig(self.workspace))
        self.assertEqual(result.reason, 'verifier_timeout')
        launch.assert_not_called()
