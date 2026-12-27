"""Zero-Login First CLI entrypoint for ``mind_harness`` (``python3 -m mind_harness``).

Subcommands:
- ``status``          : Non-blocking runtime & world status with 3-tier auth detection
- ``evolve-world``    : Run Proposition B evolution A_{k+1} = Phi(A_k, E_k, M_k, F_k)
- ``export-world``    : Export validated ``AuthorWorldSync v1`` to ``--exchange-dir``
- ``ingest-feedback`` : Ingest ``FeedbackBatch v1`` JSONL (enforcing sample_n < 5 gate)
- ``serve-works``     : Serve Freestyle ``/environment/works`` & ``WorkPackage v1`` bridge

Zero-Login First 3-tier fallback chain (board #20):
    local_cli (codex / claude / agy) -> byok (env API key) -> offline_ready (deterministic)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, TextIO

from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

from .dual_harness import DeterministicFastModel, DeterministicSlowModel, DualLayerHarness
from .schemas import (
    RUNTIME_AUTH_TIERS,
    VALID_MEDIA,
    assert_no_secrets,
    detect_runtime_auth_tier,
)
from .works_server import WorkPackageIndex, make_works_server, write_works_link
from .world_author import AuthorWorldEngine, DEFAULT_EXCHANGE_DIR, WORLD_STATE_PATH

LOCAL_CLI_BINS: tuple[str, ...] = ("codex", "claude", "agy")
BYOK_ENV_VARS: tuple[str, ...] = (
    "SHENGSHENG_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "LLM_API_KEY",
)


def probe_runtime_auth(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Detect Zero-Login First auth tier without ever reading or emitting secret values.

    Fallback order: ``local_cli`` -> ``byok`` -> ``offline_ready``.
    """
    environ = os.environ if env is None else env
    search_path = environ.get("PATH") if env is not None and "PATH" in env else None

    found_clis: list[str] = []
    for cli_bin in LOCAL_CLI_BINS:
        located = shutil.which(cli_bin, path=search_path) if search_path is not None else shutil.which(cli_bin)
        if located:
            found_clis.append(cli_bin)

    present_byok_vars: list[str] = [
        var for var in BYOK_ENV_VARS if bool(str(environ.get(var, "")).strip())
    ]

    if env is None:
        tier = detect_runtime_auth_tier()
    elif found_clis:
        tier = "local_cli"
    elif present_byok_vars:
        tier = "byok"
    else:
        tier = "offline_ready"

    return {
        "runtime_auth_tier": tier,
        "auth_chain": list(RUNTIME_AUTH_TIERS),
        "zero_login_ready": True,
        "local_cli_bins": found_clis,
        "byok_vars_present": present_byok_vars,
        "fallback_mode": "deterministic_offline" if tier == "offline_ready" else tier,
    }


def _default_body_dir(env: dict[str, str]) -> str:
    return env.get("SHENGSHENG_BODY", "./body")


def _default_exchange_dir(env: dict[str, str]) -> str:
    return env.get("SHENGSHENG_EXCHANGE_DIR", str(DEFAULT_EXCHANGE_DIR))


def _build_engine(body_dir: Path | str, *, create_if_missing: bool = True) -> tuple[Kernel, DualLayerHarness, AuthorWorldEngine]:
    body_path = Path(body_dir)
    kernel = Kernel(body_path, EchoModel())
    if not kernel.body.exists("rules/HEAD"):
        if not create_if_missing:
            raise FileNotFoundError(f"Body at {body_path} is not initialized")
        kernel.init()
    harness = DualLayerHarness(
        kernel,
        fast_model=DeterministicFastModel(),
        slow_model=DeterministicSlowModel(),
    )
    engine = AuthorWorldEngine(kernel, harness=harness)
    return kernel, harness, engine


def _parse_json_arg(raw: str | None, flag_name: str) -> Any:
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    p = Path(candidate)
    if p.is_file():
        candidate = p.read_text(encoding="utf-8")
    try:
        return json.loads(candidate)
    except ValueError as exc:
        raise ValueError(f"{flag_name}: invalid JSON ({exc})") from exc


def _add_shared_args(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d_body = argparse.SUPPRESS if suppress_defaults else None
    d_ex = argparse.SUPPRESS if suppress_defaults else None
    d_tier = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument("--body", default=d_body, help="Path to shengsheng Body directory")
    parser.add_argument("--exchange-dir", default=d_ex, help="Path to Cross-Repo Exchange directory")
    parser.add_argument(
        "--runtime-auth-tier",
        choices=RUNTIME_AUTH_TIERS,
        default=d_tier,
        help="Override detected RuntimeAuthTier (local_cli | byok | offline_ready)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mind_harness",
        description="Shengsheng Mind Harness CLI (Proposition B World-Author Engine & Works Bridge)",
    )
    _add_shared_args(parser, suppress_defaults=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    # status
    p_status = sub.add_parser("status", help="Show non-blocking Zero-Login status, auth tier, and world diagnostics")
    _add_shared_args(p_status, suppress_defaults=True)

    # evolve-world
    p_evolve = sub.add_parser("evolve-world", help="Run one Proposition B author-environment evolution epoch")
    _add_shared_args(p_evolve, suppress_defaults=True)
    p_evolve.add_argument("--signal", action="append", default=[], help="Environment macro signal text (repeatable)")
    p_evolve.add_argument("--signal-json", help="JSON object/array or file path of structured macro signals")
    p_evolve.add_argument("--probe-query", action="append", default=[], help="WebKnowledgeProbe query (repeatable)")
    p_evolve.add_argument("--space-patch", help="JSON object or file path to patch environment.space_state")
    p_evolve.add_argument("--constraint-patch", help="JSON object or file path to patch environment.constraints")
    p_evolve.add_argument("--feedback", help="Optional FeedbackBatch v1 JSONL file to ingest before evolving")
    p_evolve.add_argument("--medium", choices=VALID_MEDIA, help="Target medium for resulting commission")
    p_evolve.add_argument("--parent-work-id", help="Optional lowercase UUIDv4 parent_work_id for lineage")
    p_evolve.add_argument("--export", action="store_true", help="Also export AuthorWorldSync v1 to --exchange-dir")

    # export-world
    p_export = sub.add_parser("export-world", help="Export validated AuthorWorldSync v1 to --exchange-dir")
    _add_shared_args(p_export, suppress_defaults=True)
    p_export.add_argument("--medium", choices=VALID_MEDIA, help="Optional target medium override")

    # ingest-feedback
    p_fb = sub.add_parser("ingest-feedback", help="Ingest FeedbackBatch v1 JSONL (sample_n < 5 => OBSERVATION_ONLY)")
    _add_shared_args(p_fb, suppress_defaults=True)
    p_fb.add_argument("--file", action="append", default=[], help="FeedbackBatch v1 JSONL file path (repeatable)")
    p_fb.add_argument("--evolve", action="store_true", help="Run evolve-world immediately after ingestion")
    p_fb.add_argument("--export", action="store_true", help="Export AuthorWorldSync v1 after ingestion/evolution")
    p_fb.add_argument("--medium", choices=VALID_MEDIA, help="Optional target medium if --evolve/--export is set")

    # serve-works
    p_serve = sub.add_parser("serve-works", help="Serve Freestyle /environment/works & WorkPackage v1 loopback bridge")
    _add_shared_args(p_serve, suppress_defaults=True)
    p_serve.add_argument("--host", default="127.0.0.1", help="Loopback bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=0, help="Loopback bind port (default: 0 for ephemeral)")
    p_serve.add_argument("--link", help="Optional 0600 Freestyle BECOMING_LINK_FILE output path")
    p_serve.add_argument(
        "--require-token",
        action="store_true",
        help="Require Bearer token auth (default: zero-login direct loopback access)",
    )

    return parser


def _emit(payload: dict[str, Any], out: TextIO) -> None:
    assert_no_secrets(payload)
    out.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    out.flush()


def _cmd_status(
    body_dir: Path,
    exchange_dir: Path,
    auth_info: dict[str, Any],
    tier_override: str | None,
) -> dict[str, Any]:
    tier = tier_override or auth_info["runtime_auth_tier"]
    pkg_index = WorkPackageIndex(exchange_dir)
    packages = pkg_index.list_summaries()
    initialized = (body_dir / "rules" / "HEAD").is_file()

    payload: dict[str, Any] = {
        "ok": True,
        "zero_login_ready": True,
        "runtime_auth_tier": tier,
        "auth_probe": {**auth_info, "runtime_auth_tier": tier},
        "body_dir": str(body_dir),
        "body_initialized": initialized,
        "exchange_dir": str(exchange_dir),
        "works_indexed": len(packages),
    }
    if initialized and (body_dir / WORLD_STATE_PATH).is_file():
        kernel, _, engine = _build_engine(body_dir, create_if_missing=False)
        rules_ver, policy = engine.current_channel_policy(runtime_auth_tier=tier)
        st = engine.state()
        diag = engine.diagnostics()
        payload.update(
            {
                "mind_id": engine.mind_id,
                "world_epoch": int(st["world_epoch"]),
                "rules_version": rules_ver,
                "open_channels": policy["open_channels"],
                "author": {
                    "author_id": st["author"]["author_id"],
                    "pen_name": st["author"]["pen_name"],
                    "state_vector": st["author"]["state_vector"],
                    "blind_spots": st["author"]["blind_spots"],
                    "carried_question": st["author"]["carried_question"],
                },
                "commission": st["commission"],
                "proposition_b_metrics": diag,
                "replay_report": replay_all(kernel),
            }
        )
    elif initialized:
        kernel = Kernel(body_dir, EchoModel())
        payload["replay_report"] = replay_all(kernel)
    return payload


def main(
    argv: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    stdout: TextIO | None = None,
) -> int:
    environ = os.environ if env is None else env
    out = sys.stdout if stdout is None else stdout

    parser = build_parser()
    args = parser.parse_args(argv)

    body_dir = Path(getattr(args, "body", None) or _default_body_dir(environ))
    exchange_dir = Path(getattr(args, "exchange_dir", None) or _default_exchange_dir(environ))
    tier_override = getattr(args, "runtime_auth_tier", None)
    auth_info = probe_runtime_auth(env=environ if env is not None else None)
    resolved_tier = tier_override or auth_info["runtime_auth_tier"]

    if args.cmd == "status":
        _emit(_cmd_status(body_dir, exchange_dir, auth_info, tier_override), out)
        return 0

    if args.cmd == "evolve-world":
        _, _, engine = _build_engine(body_dir, create_if_missing=True)
        raw_signals: list[Any] = list(args.signal or [])
        parsed_sig = _parse_json_arg(args.signal_json, "--signal-json")
        if parsed_sig is not None:
            if isinstance(parsed_sig, list):
                raw_signals.extend(parsed_sig)
            else:
                raw_signals.append(parsed_sig)
        space_patch = _parse_json_arg(args.space_patch, "--space-patch")
        constraint_patch = _parse_json_arg(args.constraint_patch, "--constraint-patch")

        result = engine.evolve(
            feedback_batch=args.feedback,
            macro_signals=raw_signals or None,
            probe_queries=args.probe_query or None,
            space_patch=space_patch,
            constraint_patch=constraint_patch,
            target_medium=args.medium,
            parent_work_id=args.parent_work_id,
            runtime_auth_tier=resolved_tier,
        )
        exported_path: str | None = None
        if args.export:
            _, p = engine.export_author_world_sync(
                exchange_dir,
                target_medium=args.medium,
                runtime_auth_tier=resolved_tier,
            )
            exported_path = str(p)
        _emit(
            {
                "ok": True,
                "runtime_auth_tier": resolved_tier,
                "exported_path": exported_path,
                **result,
            },
            out,
        )
        return 0

    if args.cmd == "export-world":
        _, _, engine = _build_engine(body_dir, create_if_missing=True)
        sync, out_path = engine.export_author_world_sync(
            exchange_dir,
            target_medium=args.medium,
            runtime_auth_tier=resolved_tier,
        )
        _emit(
            {
                "ok": True,
                "path": str(out_path),
                "mind_id": sync.mind_id,
                "world_epoch": sync.world_epoch,
                "rules_version": sync.rules_version,
                "runtime_auth_tier": sync.channel_policy["runtime_auth_tier"],
                "target_medium": sync.commission["target_medium"],
                "commission_id": sync.commission["commission_id"],
            },
            out,
        )
        return 0

    if args.cmd == "ingest-feedback":
        _, _, engine = _build_engine(body_dir, create_if_missing=True)
        files = [Path(f) for f in (args.file or [])]
        if not files:
            fb_dir = exchange_dir / "feedback"
            if fb_dir.is_dir():
                files = sorted(fb_dir.glob("*.jsonl"))
        reports: list[dict[str, Any]] = []
        total_eligible = 0
        total_obs_only = 0
        for fp in files:
            rep = engine.ingest_feedback_batch(fp)
            reports.append(rep)
            total_eligible += int(rep["eligible_count"])
            total_obs_only += int(rep["observation_only_count"])

        evolve_result = None
        if args.evolve:
            evolve_result = engine.evolve(
                target_medium=args.medium,
                runtime_auth_tier=resolved_tier,
            )
        exported_path = None
        if args.export:
            _, p = engine.export_author_world_sync(
                exchange_dir,
                target_medium=args.medium,
                runtime_auth_tier=resolved_tier,
            )
            exported_path = str(p)

        _emit(
            {
                "ok": True,
                "runtime_auth_tier": resolved_tier,
                "files_processed": [str(f) for f in files],
                "batches_ingested": len(reports),
                "eligible_count": total_eligible,
                "observation_only_count": total_obs_only,
                "reports": reports,
                "evolved": evolve_result,
                "exported_path": exported_path,
            },
            out,
        )
        return 0

    if args.cmd == "serve-works":
        _, _, engine = _build_engine(body_dir, create_if_missing=True)
        server = make_works_server(
            engine,
            exchange_dir=exchange_dir,
            host=args.host,
            port=args.port,
            require_token=bool(args.require_token),
        )
        bound_host, bound_port = server.server_address[:2]
        link_path: Path | None = None
        if args.link:
            link_path = write_works_link(args.link, bound_port, server.token)
        _emit(
            {
                "ok": True,
                "listening": f"http://{bound_host}:{bound_port}",
                "endpoint": "/environment/works",
                "zero_login_direct": not server.require_token,
                "runtime_auth_tier": resolved_tier,
                "link_file": str(link_path) if link_path else None,
            },
            out,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            if link_path and link_path.exists():
                try:
                    if json.loads(link_path.read_text(encoding="utf-8")).get("token") == server.token:
                        link_path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
        return 0

    parser.error(f"Unknown command: {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
