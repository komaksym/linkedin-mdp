"""Shared command-line boundary for the all-domain LinkedIn collector."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, NoReturn

from linkedin_mdp_mcp.collector import (
    CollectorError,
    build_blocked_status,
    collect_linkedin,
)


class _Parser(argparse.ArgumentParser):
    """Keep private invocation arguments out of parser diagnostics."""

    def error(self, message: str) -> NoReturn:
        """Refuse malformed arguments with one fixed code."""
        raise CollectorError("arguments_invalid")


def _new_output_path(path: Path | None) -> None:
    """Require an unused directory path before acquiring any external source."""
    if path is None:
        return
    if (
        path.exists()
        or path.is_symlink()
        or not path.parent.is_dir()
        or path.parent.is_symlink()
    ):
        raise CollectorError("output_path_invalid")


def write_status_manifest(
    directory: Path, manifest_name: str, payload: Mapping[str, Any]
) -> None:
    """Create a new owner-only aggregate-only status manifest."""
    _new_output_path(directory)
    content = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
    directory.mkdir(mode=0o700)
    file = directory / manifest_name
    created_file = False
    try:
        if stat.S_IMODE(directory.stat().st_mode) != 0o700:
            raise CollectorError("output_permissions_invalid")
        descriptor = os.open(
            file,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        created_file = True
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as output:
                output.write(content)
        finally:
            os.close(descriptor)
    except Exception:
        if created_file:
            try:
                file.unlink()
            except OSError:
                pass
        try:
            directory.rmdir()
        except OSError:
            pass
        raise


async def run_collector_cli(
    *,
    apply: bool,
    account_profile_url: str,
    account_member_urn: str,
    output_dir: Path | None,
    manifest_name: str,
    linkedin_factory: Callable[[], Any],
    supabase_factory: Callable[[], Any],
) -> int:
    """Run one collection, write aggregate-only status, and emit fixed tokens."""
    linkedin = None
    supabase = None
    failure: str | None = None
    summary = None
    failure_payload: dict[str, Any] | None = None
    output_ready = False
    try:
        _new_output_path(output_dir)
        output_ready = True
        linkedin = linkedin_factory()
        supabase = supabase_factory()
        summary = await collect_linkedin(
            linkedin,
            supabase,
            account_profile_url=account_profile_url,
            account_member_urn=account_member_urn,
            apply=apply,
        )
        if output_dir is not None:
            write_status_manifest(output_dir, manifest_name, asdict(summary))
    except CollectorError as exc:
        failure_payload = build_blocked_status(
            exc.code, source_coverage=exc.source_coverage
        )
        if exc.code == "persistence_outcome_unknown":
            failure = "PERSISTENCE_OUTCOME_UNKNOWN"
        elif summary is not None and summary.status == "applied":
            failure = "APPLIED_DIAGNOSTIC_FAILED"
        else:
            failure = "FAILED"
    except Exception:  # noqa: BLE001
        failure_payload = build_blocked_status("collector_failed")
        failure = (
            "APPLIED_DIAGNOSTIC_FAILED"
            if summary is not None and summary.status == "applied"
            else "FAILED"
        )
    if (
        failure_payload is not None
        and output_dir is not None
        and output_ready
        and summary is None
    ):
        try:
            write_status_manifest(output_dir, manifest_name, failure_payload)
        except Exception:  # noqa: BLE001 - preserve the original fixed failure token
            failure_payload = None
    for client in (supabase, linkedin):
        if client is None:
            continue
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            if failure != "PERSISTENCE_OUTCOME_UNKNOWN":
                failure = (
                    "APPLIED_DIAGNOSTIC_FAILED"
                    if summary is not None and summary.status == "applied"
                    else "FAILED"
                )
    if failure is not None:
        print(failure)
        return 1
    if summary is None:
        print("FAILED")
        return 1
    print("APPLIED" if summary.status == "applied" else "DRY_RUN_COMPLETE")
    return 0


def main_for_collector(
    run: Callable[..., Awaitable[int]],
    argv: list[str] | None,
    *,
    description: str,
) -> int:
    """Parse explicit account identity and opt-in persistence arguments."""
    try:
        parser = _Parser(description=description)
        parser.add_argument("--account-profile-url", required=True)
        parser.add_argument("--account-member-urn", required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--output-dir", type=Path)
        args = parser.parse_args(argv)

        async def _invoke() -> int:
            return await run(
                args.apply,
                args.account_profile_url,
                args.account_member_urn,
                args.output_dir,
            )

        return asyncio.run(_invoke())
    except (CollectorError, OSError, ValueError):
        print("FAILED")
        return 1
