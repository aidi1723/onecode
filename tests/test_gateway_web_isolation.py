from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.test_web_api import local_test_server


REPO_ROOT = Path(__file__).resolve().parent.parent


class GatewayWebIsolationTests(unittest.TestCase):
    def test_default_web_imports_do_not_load_gateway_engine(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; import onecode.web.api; import onecode.web.api_handlers; "
                    "print('onecode.kernel.gateway_engine' in sys.modules)"
                ),
            ],
            cwd=REPO_ROOT,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )

        self.assertEqual(completed.stdout.strip(), "False")

    def test_gateway_routes_return_404_when_disabled_by_default(self) -> None:
        from onecode.web.api import OneCodeRequestHandler

        with patch.dict("os.environ", {"ONECODE_API_TOKEN": "test-token"}, clear=True):
            with local_test_server(OneCodeRequestHandler) as (_server, base_url):
                for path, method, body in (
                    ("/gateway", "GET", None),
                    ("/v1/onecode/gateway/adjudicate", "GET", None),
                    ("/v1/onecode/gateway/adjudicate", "POST", b"{}"),
                ):
                    req = Request(
                        f"{base_url}{path}",
                        data=body,
                        headers={
                            "Authorization": "Bearer test-token",
                            "Content-Type": "application/json",
                        },
                        method=method,
                    )
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(req, timeout=5)
                    try:
                        payload = json.loads(raised.exception.read().decode("utf-8"))
                    finally:
                        raised.exception.close()
                    self.assertEqual(raised.exception.code, 404)
                    self.assertEqual(payload["error"]["type"], "not_found")


if __name__ == "__main__":
    unittest.main()
