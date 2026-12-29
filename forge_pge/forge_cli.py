"""``forge`` — the operator entry point.

Dispatches to the engine. Installed as a console script by pyproject.
"""
from __future__ import annotations

import argparse
import os


def _cmd_tools(args: argparse.Namespace) -> int:
    """Show the built-in tool contract without running tools or loading credentials."""
    import json

    from forge_pge.forge_runtime.tool_catalog import tool_manifest

    manifest = tool_manifest()
    if args.json:
        print(json.dumps({"version": 1, "tools": manifest}, indent=2))
    else:
        for item in manifest:
            visibility = "model menu" if item["advertised"] else "legacy only"
            print(f"{item['signature']} [{item['capability']}; {visibility}]\n  {item['description']}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    """Run the autonomy loop (attached, or detached with --detached)."""
    from forge_pge import run_pge
    if args.goal_id and (not args.project or args.new_project or args.goal or args.desc):
        raise SystemExit("--goal-id requires --project, conflicts with --new-project/--goal/--desc")
    if args.run_id and (not args.goal_id or not args.detached):
        raise SystemExit("--run-id requires --goal-id and --detached")
    if args.project and args.new_project:
        raise SystemExit("--project and --new-project are mutually exclusive")
    project = (run_pge.create_new_project(args.new_project) if args.new_project
               else args.project or run_pge.resolve_default_project())
    if args.detached:
        import json

        from forge_pge.pge_launcher import launch_pge
        result = launch_pge(project, source="cli:run", goal_id=args.goal_id, run_id=args.run_id)
        print(json.dumps(result, indent=2))
        return 0 if result.get("status") == "success" else 1
    result = run_pge.run_pge(project, args.goal, args.desc, None, goal_id=args.goal_id)
    return 1 if args.goal_id and (result or {}).get("decision") == "blocked" else 0


def _cmd_local_provider_check(args: argparse.Namespace) -> int:
    from forge_pge.forge_runtime.local_provider import LocalProvider, LocalProviderError
    from forge_pge.forge_runtime.local_provider_check import print_check

    # Consume the dedicated credential in this diagnostic process only; no
    # ambient OpenAI/Anthropic/etc. credential is consulted.
    key = os.environ.pop("FORGE_UNSLOTH_API_KEY", None)
    if args.key_prompt:
        import getpass
        import sys

        if not sys.stdin.isatty():
            raise SystemExit("--key-prompt requires an interactive terminal")
        key = getpass.getpass("Unsloth local key: ") or None
    try:
        provider = LocalProvider(args.model_id, bearer=key, timeout=args.timeout,
                                 reasoning_effort=args.reasoning)
        return print_check(provider, probe_roles=args.probe_roles, output_tokens=args.probe_output_tokens)
    except LocalProviderError as exc:
        print(str(exc))
        return 1


def _cmd_abandon_run(args: argparse.Namespace) -> int:
    import json

    from forge_pge.pge_launcher import abandon_bound_run

    result = abandon_bound_run(args.project, args.run_id)
    print(json.dumps(result, indent=2))
    return 0 if result.get("status") == "abandoned" else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    """Serve the control-plane API behind the web console."""
    import uvicorn

    from forge_pge.forge_runtime.auth import load_or_create_control_token

    token, created = load_or_create_control_token()
    if created:
        print(f"Forge control token (save this securely): {token}", flush=True)

    uvicorn.run("forge_pge.control_plane.api:app",
                host=os.getenv("FORGE_CONTROL_HOST", "127.0.0.1"),
                port=int(os.getenv("FORGE_CONTROL_PORT", "8787")),
                reload=args.reload)
    return 0


def _cmd_verify_demo(_args: argparse.Namespace) -> int:
    """Run the fixed, offline verification demonstration."""
    from forge_pge.forge_runtime.verification_demo import main

    return main()


def _cmd_a2a(args: argparse.Namespace) -> int:
    """Serve the control plane with the A2A adapter enabled."""
    return _cmd_serve(args)


def _cmd_config(_args: argparse.Namespace) -> int:
    """Print the resolved configuration (paths, DB, default provider)."""
    import json

    import forge_pge.forge_config as c
    provider = c.provider_for("executor")
    print(json.dumps({
        "home": str(c.home()),
        "workspaces": str(c.workspaces_root()),
        "state_db": c.state_db_path(),
        "database": _redact_url(c.database_url()),
        "control_database": _redact_url(c.control_database_url()),
        "provider": {key: value for key, value in provider.items() if key != "api_key"},
    }, indent=2))
    return 0


def _redact_url(value: str) -> str:
    from urllib.parse import urlsplit, urlunsplit
    parsed = urlsplit(value)
    if not parsed.username and not parsed.password:
        return value
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="forge", description="Forge autonomous coding harness")
    sub = p.add_subparsers(dest="command", required=True)

    pr = sub.add_parser("run", help="run the autonomy loop")
    pr.add_argument("--project", default=None, help="project UUID (default: resolve/create)")
    pr.add_argument("--new-project", default=None, metavar="NAME", help="create a fresh isolated project/workspace")
    pr.add_argument("--goal", default=None, help="goal title (omit to resume the DB goal)")
    pr.add_argument("--goal-id", default=None, help="Existing goal ID; requires --project")
    pr.add_argument("--run-id", default=None, help="Detached exact-goal claim UUID")
    pr.add_argument("--desc", default=None, help="goal description")
    pr.add_argument("--detached", action="store_true", help="run detached (survives this shell)")
    pr.set_defaults(func=_cmd_run)

    local = sub.add_parser("local-provider-check", help="Verify exact Unsloth model on literal local endpoint")
    local.add_argument("--model-id", required=True, help="Exact ID returned by Unsloth /v1/models")
    local.add_argument("--probe-roles", action="store_true", help="Run synthetic prompts through real role adapters")
    local.add_argument("--key-prompt", action="store_true", help="Read local bearer without echo")
    local.add_argument("--timeout", type=float, default=120, help="Socket timeout (1–300 seconds)")
    local.add_argument("--reasoning", choices=("none", "low", "medium", "high", "xhigh"), default=None)
    local.add_argument("--probe-output-tokens", type=int, default=256, help="Max output tokens per probe (32–1024)")
    local.set_defaults(func=_cmd_local_provider_check)

    pa_recover = sub.add_parser("abandon-run", help="Seal an uncertain explicit run; never restart or signal it")
    pa_recover.add_argument("--project", required=True)
    pa_recover.add_argument("--run-id", required=True)
    pa_recover.set_defaults(func=_cmd_abandon_run)

    ps = sub.add_parser("serve", help="serve the control-plane API")
    ps.add_argument("--reload", action="store_true", help="auto-reload (dev)")
    ps.set_defaults(func=_cmd_serve)

    pa = sub.add_parser("a2a", help="serve the control plane with A2A routes")
    pa.add_argument("--reload", action="store_true", help="auto-reload (dev)")
    pa.set_defaults(func=_cmd_a2a)

    sub.add_parser("config", help="print resolved configuration").set_defaults(func=_cmd_config)

    sub.add_parser("verify-demo", help="try the offline verification demo").set_defaults(
        func=_cmd_verify_demo
    )

    pt = sub.add_parser("tools", help="inspect built-in coding tool contracts (read-only)")
    pt.add_argument("--json", action="store_true", help="print the machine-readable manifest")
    pt.set_defaults(func=_cmd_tools)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
