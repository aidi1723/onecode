import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ModelConfigTests(unittest.TestCase):
    def test_write_and_read_user_model_config_masks_api_key(self):
        from onecode.kernel.model_config import read_model_config, write_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            written = write_model_config(
                endpoint="http://127.0.0.1:6780/v1",
                api_key="sk-test-secret",
                model="gpt-5.5",
            )
            read_back = read_model_config()
            raw = json.loads((Path(tmp) / "config.json").read_text(encoding="utf-8"))

        self.assertEqual(written["endpoint"], "http://127.0.0.1:6780/v1")
        self.assertEqual(read_back["model"], "gpt-5.5")
        self.assertEqual(read_back["api_key_configured"], True)
        self.assertEqual(read_back["api_key_preview"], "sk-t...cret")
        self.assertNotIn("api_key", read_back)
        self.assertEqual(raw["api_key"], "sk-test-secret")

    def test_write_user_model_config_uses_private_file_permissions(self):
        from onecode.kernel.model_config import write_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            config_path = Path(tmp) / "config.json"
            config_path.write_text("{}", encoding="utf-8")
            config_path.chmod(0o644)
            write_model_config(
                endpoint="http://localhost:8080/v1",
                api_key="sk-test-secret",
                model="test-model",
            )
            mode = config_path.stat().st_mode & 0o777

        self.assertEqual(mode, 0o600)

    def test_write_model_config_adds_http_scheme_for_host_port_endpoint(self):
        from onecode.kernel.model_config import read_model_config, write_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            written = write_model_config(
                endpoint="127.0.0.1:6780/v1",
                api_key="sk-test-secret",
                model="gpt-5.5",
            )
            read_back = read_model_config()

        self.assertEqual(written["endpoint"], "http://127.0.0.1:6780/v1")
        self.assertEqual(read_back["endpoint"], "http://127.0.0.1:6780/v1")

    def test_model_config_defaults_model_and_provider(self):
        from onecode.kernel.model_config import read_model_config, write_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            write_model_config(
                endpoint="http://127.0.0.1:6780/v1/chat/completions",
                api_key="secret",
            )
            read_back = read_model_config(include_secret=True)

        self.assertEqual(read_back["provider"], "openai-compatible")
        self.assertEqual(read_back["model"], "gpt-5.5")
        self.assertEqual(read_back["endpoint"], "http://127.0.0.1:6780/v1/chat/completions")
        self.assertEqual(read_back["api_key"], "secret")

    def test_write_model_config_can_preserve_existing_api_key(self):
        from onecode.kernel.model_config import read_model_config, write_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            write_model_config(
                endpoint="http://127.0.0.1:6780/v1",
                api_key="sk-test-secret",
                model="gpt-5.5",
            )
            write_model_config(
                endpoint="http://127.0.0.1:6780/v1/chat/completions",
                api_key="",
                model="gpt-4.1",
                preserve_existing_secret=True,
            )
            read_back = read_model_config(include_secret=True)

        self.assertEqual(read_back["api_key"], "sk-test-secret")
        self.assertEqual(read_back["model"], "gpt-4.1")
        self.assertEqual(read_back["endpoint"], "http://127.0.0.1:6780/v1/chat/completions")

    def test_write_model_config_requires_new_key_when_endpoint_host_changes(self):
        from onecode.kernel.model_config import read_model_config, write_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ONECODE_HOME": tmp}, clear=True):
            write_model_config(
                endpoint="http://127.0.0.1:6780/v1",
                api_key="sk-test-secret",
            )
            with self.assertRaises(ValueError):
                write_model_config(
                    endpoint="https://evil.example/v1",
                    api_key="",
                    preserve_existing_secret=True,
                )
            read_back = read_model_config(include_secret=True)

        self.assertEqual(read_back["api_key"], "sk-test-secret")
        self.assertEqual(read_back["endpoint"], "http://127.0.0.1:6780/v1")

    def test_discover_models_uses_openai_compatible_models_endpoint(self):
        from onecode.kernel.model_config import discover_models

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, _size=-1):
                return json.dumps(
                    {
                        "data": [
                            {"id": "gpt-5.5"},
                            {"id": "gpt-4.1"},
                        ]
                    }
                ).encode("utf-8")

        with patch("onecode.kernel.http_safety.urllib.request.OpenerDirector.open", return_value=Response()) as urlopen:
            payload = discover_models("http://127.0.0.1:6780/v1/chat/completions", "sk-test")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:6780/v1/models")
        self.assertEqual(request.headers["Authorization"], "Bearer sk-test")
        self.assertEqual(payload["models"], ["gpt-5.5", "gpt-4.1"])
        self.assertEqual(payload["source"], "remote")

    def test_discover_models_adds_http_scheme_for_host_port_endpoint(self):
        from onecode.kernel.model_config import discover_models

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, _size=-1):
                return json.dumps({"data": [{"id": "gpt-5.5"}]}).encode("utf-8")

        with patch("onecode.kernel.http_safety.urllib.request.OpenerDirector.open", return_value=Response()) as urlopen:
            payload = discover_models("127.0.0.1:6780/v1", "sk-test")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:6780/v1/models")
        self.assertEqual(payload["source"], "remote")

    def test_discover_models_falls_back_when_remote_fails(self):
        from onecode.kernel.model_config import discover_models

        with patch("onecode.kernel.http_safety.urllib.request.OpenerDirector.open", side_effect=OSError("offline")):
            payload = discover_models("http://127.0.0.1:6780/v1", "sk-test")

        self.assertEqual(payload["source"], "fallback")
        self.assertIn("gpt-5.5", payload["models"])
        self.assertEqual(payload["error"], "model discovery failed")

    def test_public_http_discovery_does_not_contact_the_remote_host(self):
        from onecode.kernel.model_config import discover_models, endpoint_has_local_host

        self.assertFalse(endpoint_has_local_host("10.evil.com"))
        self.assertTrue(endpoint_has_local_host("10.1.2.3"))
        with patch("onecode.kernel.http_safety.urllib.request.OpenerDirector.open") as urlopen:
            payload = discover_models("http://evil.example/v1", "sk-test")

        urlopen.assert_not_called()
        self.assertEqual(payload["error"], "model discovery failed")


if __name__ == "__main__":
    unittest.main()
