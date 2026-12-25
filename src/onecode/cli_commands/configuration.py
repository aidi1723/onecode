import argparse
import json
from pathlib import Path

from onecode.kernel.model_config import discover_models, read_model_config, write_model_config
from onecode.kernel.verifier import (
    DEFAULT_VERIFIER_POLICY_PATH,
    verifier_policy_presets_summary,
    write_verifier_policy,
)


CONFIGURATION_COMMANDS = frozenset({"list-verifier-presets", "init-verifier-policy", "config"})


def register_configuration_commands(subparsers: argparse._SubParsersAction) -> None:
    subparsers.add_parser("list-verifier-presets")

    init_verifier_policy_parser = subparsers.add_parser("init-verifier-policy")
    init_verifier_policy_parser.add_argument("--workspace", default=".")
    init_verifier_policy_parser.add_argument("--output", default=DEFAULT_VERIFIER_POLICY_PATH)
    init_verifier_policy_parser.add_argument("--preset", action="append", default=None)
    init_verifier_policy_parser.add_argument("--force", action="store_true")

    config_parser = subparsers.add_parser("config")
    config_subparsers = config_parser.add_subparsers(dest="config_action", required=True)
    config_set_model_parser = config_subparsers.add_parser("set-model")
    config_set_model_parser.add_argument("--endpoint", required=True)
    config_set_model_parser.add_argument("--api-key", required=True)
    config_set_model_parser.add_argument("--model", default=None)
    config_set_model_parser.add_argument("--provider", default="openai-compatible")
    config_set_model_parser.add_argument("--fallback-endpoint", action="append", default=None)
    config_set_model_parser.add_argument("--fallback-api-key", action="append", default=None)
    config_set_model_parser.add_argument("--fallback-model", action="append", default=None)
    config_set_model_parser.add_argument("--fallback-provider", action="append", default=None)
    config_set_model_parser.add_argument("--clear-fallbacks", action="store_true")
    config_subparsers.add_parser("show")
    config_discover_parser = config_subparsers.add_parser("discover-models")
    config_discover_parser.add_argument("--endpoint", required=True)
    config_discover_parser.add_argument("--api-key", required=True)


def dispatch_configuration_command(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
) -> int | None:
    if args.subcommand == "list-verifier-presets":
        print(json.dumps(verifier_policy_presets_summary(), ensure_ascii=False, sort_keys=True))
        return 0

    if args.subcommand == "init-verifier-policy":
        try:
            result = write_verifier_policy(
                workspace=Path(args.workspace),
                output=args.output,
                preset_ids=args.preset,
                force=args.force,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0

    if args.subcommand == "config":
        if args.config_action == "set-model":
            fallback_endpoints: list[dict[str, str]] | None = None
            fb_endpoints = getattr(args, "fallback_endpoint", None) or []
            fb_keys = getattr(args, "fallback_api_key", None) or []
            fb_models = getattr(args, "fallback_model", None) or []
            fb_providers = getattr(args, "fallback_provider", None) or []
            if getattr(args, "clear_fallbacks", False):
                if fb_endpoints or fb_keys or fb_models or fb_providers:
                    parser.error("--clear-fallbacks cannot be combined with --fallback-* options")
                fallback_endpoints = []
            elif fb_endpoints or fb_keys or fb_models or fb_providers:
                if len(fb_endpoints) != len(fb_keys):
                    parser.error("each --fallback-endpoint requires a matching --fallback-api-key")
                if fb_models and len(fb_models) != len(fb_endpoints):
                    parser.error("--fallback-model count must match --fallback-endpoint count")
                if fb_providers and len(fb_providers) != len(fb_endpoints):
                    parser.error("--fallback-provider count must match --fallback-endpoint count")
                fallback_endpoints = []
                for idx, fb_ep in enumerate(fb_endpoints):
                    entry = {
                        "endpoint": fb_ep,
                        "api_key": fb_keys[idx],
                        "provider": fb_providers[idx] if fb_providers else args.provider,
                    }
                    if fb_models and fb_models[idx]:
                        entry["model"] = fb_models[idx]
                    fallback_endpoints.append(entry)
            try:
                write_kwargs: dict[str, object] = {
                    "endpoint": args.endpoint,
                    "api_key": args.api_key,
                    "model": args.model,
                    "provider": args.provider,
                }
                if fallback_endpoints is not None:
                    write_kwargs["fallback_endpoints"] = fallback_endpoints
                result = write_model_config(**write_kwargs)  # type: ignore[arg-type]
            except ValueError as exc:
                parser.error(str(exc))
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        if args.config_action == "show":
            print(json.dumps(read_model_config(), ensure_ascii=False, sort_keys=True))
            return 0
        if args.config_action == "discover-models":
            print(json.dumps(discover_models(args.endpoint, args.api_key), ensure_ascii=False, sort_keys=True))
            return 0

    return None
