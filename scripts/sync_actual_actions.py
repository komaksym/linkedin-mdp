#!/usr/bin/env python3
"""Compatibility command for the unified all-domain LinkedIn collector."""

from __future__ import annotations

import os  # noqa: F401 - retained as a patch target for existing callers/tests
from pathlib import Path

from linkedin_mdp_mcp.client import LinkedInMDPClient
from linkedin_mdp_mcp.collector_cli import main_for_collector, run_collector_cli
from linkedin_mdp_mcp.supabase_client import SupabaseClient

MANIFEST_NAME = "actual-action-sync.json"


async def run(
    apply: bool,
    account_profile_url: str,
    account_member_urn: str,
    output_dir: Path | None = None,
) -> int:
    """Acquire, validate, plan, optionally apply, and print only status tokens."""
    return await run_collector_cli(
        apply=apply,
        account_profile_url=account_profile_url,
        account_member_urn=account_member_urn,
        output_dir=output_dir,
        manifest_name=MANIFEST_NAME,
        linkedin_factory=lambda: LinkedInMDPClient.from_env(),
        supabase_factory=lambda: SupabaseClient.from_env(),
    )


def main(argv: list[str] | None = None) -> int:
    """Parse explicit account identity and opt-in persistence arguments."""
    return main_for_collector(
        run,
        argv,
        description="Collect complete LinkedIn snapshots, bounded changelog, and actual actions.",
    )


if __name__ == "__main__":
    raise SystemExit(main())
