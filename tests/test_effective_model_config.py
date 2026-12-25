import tempfile
import unittest
from unittest.mock import patch


class EffectiveModelConfigTests(unittest.TestCase):
    def test_environment_precedence_is_public_and_redacted(self):
        from onecode.kernel.effective_model_config import resolve_effective_model_config

        result = resolve_effective_model_config(
            {
                "ONECODE_MODEL_PROVIDER": "chat",
                "ONECODE_MODEL": "m1",
                "OPENAI_API_KEY": "environment-secret",
            },
            {
                "provider": "openai-compatible",
                "endpoint": "http://stored.example/v1",
                "model": "stored",
                "api_key": "stored-secret",
            },
        )

        self.assertEqual(result.provider, "chat")
        self.assertEqual(result.model, "m1")
        self.assertEqual(result.endpoint, "http://stored.example/v1/chat/completions")
        self.assertEqual(result.public["provider_source"], "environment")
        self.assertEqual(result.public["endpoint_source"], "stored")
        self.assertEqual(result.public["api_key_source"], "environment")
        self.assertTrue(result.public["api_key_configured"])
        self.assertNotIn("environment-secret", repr(result.public))
        self.assertNotIn("stored-secret", repr(result.public))

    def test_stored_config_precedes_defaults(self):
        from onecode.kernel.effective_model_config import resolve_effective_model_config

        result = resolve_effective_model_config(
            {},
            {
                "provider": "openai-compatible",
                "endpoint": "http://stored.example/v1",
                "model": "stored-model",
                "api_key": "stored-secret",
            },
        )

        self.assertEqual(result.public["provider_source"], "stored")
        self.assertEqual(result.public["model_source"], "stored")
        self.assertEqual(result.public["endpoint_source"], "stored")
        self.assertEqual(result.public["api_key_source"], "stored")

    def test_cli_and_web_choose_the_same_config_and_cli_flags_win(self):
        from onecode import cli
        from onecode.kernel.effective_model_config import resolve_effective_model_config

        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {
            "ONECODE_HOME": tmp, "ONECODE_MODEL_PROVIDER": "qwen", "ONECODE_MODEL": "selected",
            "ONECODE_MODEL_ENDPOINT": "https://selected.invalid/v1", "ONECODE_MODEL_TIMEOUT_SECONDS": "13",
        }, clear=True) as environment, patch("builtins.print"), patch(
            "onecode.cli.run_model_task", return_value={"status": "completed", "reason": None},
        ) as run:
            expected = resolve_effective_model_config(environment, {})
            args = ["run-model", "offline", "--workspace", tmp]
            self.assertEqual(cli.main(args), 0)
            selected = run.call_args.kwargs
            self.assertEqual(selected["provider_kind"], expected.provider)
            self.assertEqual(selected["endpoint"], expected.endpoint)
            self.assertEqual(selected["model"], expected.model)
            self.assertEqual(selected["http_timeout_seconds"], 13)
            self.assertEqual(cli.main(args + [
                "--model", "flag-model", "--provider", "chat", "--endpoint", "https://flag.invalid/v1/",
                "--http-timeout-seconds", "7",
            ]), 0)
            selected = run.call_args.kwargs
            self.assertEqual(selected["provider_kind"], "chat")
            self.assertEqual(selected["endpoint"], "https://flag.invalid/v1/chat/completions")
            self.assertEqual(selected["model"], "flag-model")
            self.assertEqual(selected["http_timeout_seconds"], 7)

    def test_legacy_environment_names_precede_stored_configuration(self):
        from onecode.kernel.effective_model_config import resolve_effective_model_config

        result = resolve_effective_model_config(
            {"ONECODE_MODEL_PROVIDER": "  ", "ONECODE_PROVIDER": "qwen", "ONECODE_ENDPOINT": "https://legacy.invalid/v1",
             "ONECODE_MODEL": "  ", "OPENAI_MODEL": "legacy-model"},
            {"provider": "chat", "endpoint": "https://stored.invalid/v1", "model": "stored"},
        )
        self.assertEqual(result.provider, "qwen")
        self.assertEqual(result.endpoint, "https://legacy.invalid/v1/chat/completions")
        self.assertEqual(result.model, "legacy-model")

    def test_stored_profile_not_hijacked_by_ambient_openai_api_key(self):
        from onecode.kernel.effective_model_config import resolve_effective_model_config

        result = resolve_effective_model_config(
            {"OPENAI_API_KEY": "ambient-other-provider-key"},
            {
                "provider": "openai-compatible",
                "endpoint": "https://custom.example/v1",
                "model": "custom-model",
                "api_key": "stored-profile-key",
            },
        )
        self.assertEqual(result.endpoint, "https://custom.example/v1/chat/completions")
        self.assertEqual(result.api_key, "stored-profile-key")
        self.assertEqual(result.public["api_key_source"], "stored")

    def test_stored_profile_keeps_stored_key_when_only_model_overridden_by_env(self):
        from onecode.kernel.effective_model_config import resolve_effective_model_config

        result = resolve_effective_model_config(
            {"ONECODE_MODEL": "alt-model", "OPENAI_API_KEY": "ambient-other-provider-key"},
            {
                "provider": "openai-compatible",
                "endpoint": "https://custom.example/v1",
                "model": "custom-model",
                "api_key": "stored-profile-key",
            },
        )
        self.assertEqual(result.model, "alt-model")
        self.assertEqual(result.api_key, "stored-profile-key")
        self.assertEqual(result.public["model_source"], "environment")
        self.assertEqual(result.public["api_key_source"], "stored")


if __name__ == "__main__":
    unittest.main()
