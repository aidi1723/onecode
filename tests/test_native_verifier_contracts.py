"""Native test contracts preserve selection and never pass empty output."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from onecode.kernel.sandbox import SandboxConfig
from onecode.kernel.verifier import VerifierSpec, run_verifier, verifier_command_allowed
from tests.sandbox_test_harness import install_sandbox_docker_stub


class NativeVerifierContractsTests(unittest.TestCase):
    def test_explicit_native_commands_have_narrow_shell_free_grammars(self):
        for argv in [['python3','-m','pytest','tests','-k','small'], ['pytest','tests/test_x.py','-q'],
                     ['cargo','test','--offline'], ['go','test','-json','./...'], ['npm','test','--','--runInBand']]:
            self.assertTrue(verifier_command_allowed(argv), argv)
        for argv in [['sh','-c','pytest'], ['pytest','-p','evil'], ['cargo','test','--target-dir','../outside'],
                     ['go','test','-exec','evil'], ['npm','exec','evil'], ['pytest','../outside'],
                     ['/workspace/evil/python3.12','-m','pytest','tests'],
                     ['python3','-m','unittest','-f']]:
            self.assertFalse(verifier_command_allowed(argv), argv)

    def test_native_summary_required_and_selected_pytest_count_excludes_deselected(self):
        install_sandbox_docker_stub(self)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            fixtures=[(['cargo','test','--offline'], 'test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 1 filtered out;\n'),
                      (['go','test','-json','./...'], '{"Action":"run","Package":"example","Test":"TestX"}\n{"Action":"pass","Package":"example","Test":"TestX"}\n{"Action":"pass","Package":"example"}\n'),
                      (['npm','test','--','--runInBand'], 'Tests: 2 passed, 2 total\n')]
            for command, output in fixtures:
                with self.subTest(command=command):
                    spec=VerifierSpec('native',command,'.',1000)
                    with patch('onecode.kernel.verifier.run_in_sandbox', return_value=subprocess.CompletedProcess(command,0,output,'')):
                        result=run_verifier(root,spec,sandbox_config=SandboxConfig(root))
                        self.assertEqual(result.status,'passed')
                        self.assertEqual(result.evidence_origin,'native_runner_summary')
                        self.assertFalse(result.tamper_resistant)
                    with patch('onecode.kernel.verifier.run_in_sandbox', return_value=subprocess.CompletedProcess(command,0,'','')):
                        self.assertNotEqual(run_verifier(root,spec,sandbox_config=SandboxConfig(root)).status,'passed')

    def test_pytest_printed_summary_without_observer_cannot_pass(self):
        from onecode.kernel.native_verifiers import native_completed_verdict
        self.assertNotEqual(native_completed_verdict(['pytest','tests'],0,'=== 1 passed in 0.1s ===','')[0],'passed')

    def test_missing_runner_and_contradictory_summary_never_pass(self):
        from onecode.kernel.native_verifiers import native_completed_verdict
        fixtures=[(['npm','test'],'Tests: 1 passed, 1 total\n','/bin/sh: jest: command not found\n'),
                  (['cargo','test'],'test result: FAILED. 1 passed; 0 failed; 0 ignored;\n','')]
        for command,stdout,stderr in fixtures:
            self.assertNotEqual(native_completed_verdict(command,0,stdout,stderr)[0],'passed')

    def test_pytest_receipt_binds_selected_completion_and_dispatch_token(self):
        from onecode.kernel.native_pytest import pytest_completion_counts
        receipt={'token':'dispatch','completed':True,'selected':2,'passed':2,'exit_code':0}
        output='ONECODE_PYTEST_COMPLETION='+json.dumps(receipt)
        self.assertEqual(pytest_completion_counts('',output,0,'dispatch'),(2,2))
        self.assertIsNone(pytest_completion_counts('',output,0,'other'))
        self.assertIsNone(pytest_completion_counts('',output+'\n'+output,0,'dispatch'))

    def test_real_isolated_pytest_does_not_execute_workspace_shadow(self):
        from onecode.kernel.native_pytest import guarded_pytest_command
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'pytest.py').write_text("from pathlib import Path\nPath('SHADOW_RAN').write_text('bad')\nprint('=== 1 passed in 0.1s ===')\n")
            (root/'conftest.py').write_text("from pathlib import Path\nPath('PLUGIN_RAN').write_text('bad')\n")
            command,_=guarded_pytest_command([sys.executable,'-m','pytest'],['-q'])
            completed=subprocess.run(command,cwd=root,capture_output=True,text=True,timeout=5,check=False)
            self.assertNotEqual(completed.returncode,0)
            self.assertFalse((root/'SHADOW_RAN').exists())
            self.assertFalse((root/'PLUGIN_RAN').exists())

    def test_real_installed_pytest_completion_rejects_exit_without_tests(self):
        from onecode.kernel.native_pytest import guarded_pytest_command
        from onecode.kernel.native_verifiers import native_completed_verdict
        interpreter=os.environ.get('ONECODE_TEST_PYTEST_PYTHON',sys.executable)
        available=subprocess.run([interpreter,'-I','-c','import pytest'],capture_output=True,check=False)
        if available.returncode:
            self.skipTest('isolated pytest is not installed in this test interpreter')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'conftest.py').write_text("raise RuntimeError('implicit plugins must not execute')\n")
            target=root/'test_app.py'
            for source,passed in [("def test_ok(): assert 1+1==2\n",True),
                                  ("def test_bad(): assert False\n",False),
                                  ("import os\nprint('=== 1 passed in 0.1s ===',flush=True)\nos._exit(0)\n",False),
                                  ("# no tests\n",False)]:
                target.write_text(source)
                command,token=guarded_pytest_command([interpreter,'-m','pytest'],['test_app.py','-q'])
                completed=subprocess.run(command,cwd=root,capture_output=True,text=True,timeout=10,check=False)
                verdict=native_completed_verdict(['pytest','test_app.py'],completed.returncode,
                    completed.stdout,completed.stderr,completion_token=token)
                self.assertEqual(verdict[0]=='passed',passed,(source,completed.stdout,completed.stderr))


if __name__=='__main__': unittest.main()
