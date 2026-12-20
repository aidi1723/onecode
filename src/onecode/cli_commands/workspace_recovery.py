"""Explicit recovery baseline review/adoption command."""
import argparse
import json
from pathlib import Path


def register_workspace_recovery_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser('recover-workspace', help='Preview or adopt a reviewed workspace baseline; does not certify tests')
    parser.add_argument('--workspace', default='.')
    parser.add_argument('--accept-current-baseline', action='store_true')
    parser.add_argument('--expected-wal-head')
    parser.add_argument('--expected-input-sha256')
    parser.add_argument('--reason')


def dispatch_workspace_recovery_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int | None:
    if args.subcommand != 'recover-workspace':
        return None
    from onecode.kernel.workspace_recovery import adopt_workspace_baseline, recovery_preview

    try:
        if args.accept_current_baseline:
            if not args.expected_wal_head or not args.expected_input_sha256 or not args.reason:
                raise ValueError('adoption requires --expected-wal-head, --expected-input-sha256 and --reason')
            result = adopt_workspace_baseline(Path(args.workspace), expected_wal_head=args.expected_wal_head,
                expected_input_sha256=args.expected_input_sha256, reason=args.reason)
        else:
            result = recovery_preview(Path(args.workspace))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0
