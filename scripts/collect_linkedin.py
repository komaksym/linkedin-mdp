#!/usr/bin/env python3
"""Run one all-domain LinkedIn collection with explicit account identity and apply opt-in."""

from __future__ import annotations

from pathlib import Path

from linkedin_mdp_mcp.client import LinkedInMDPClient
from linkedin_mdp_mcp.collector_cli import main_for_collector, run_collector_cli
from linkedin_mdp_mcp.supabase_client import SupabaseClient

MANIFEST_NAME = "collector-status.json"


async def run(
    apply: bool,
    account_profile_url: str,
    account_member_urn: str,
    output_dir: Path | None = None,
) -> int:
    """Collect all domains and changelog, validate before store access, then persist on request."""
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
        description=(
            "Collect complete CONNECTIONS, INVITATIONS, INBOX snapshots and the "
            "bounded changelog for one configured LinkedIn account."
        ),
    )


if __name__ == "__main__":
    raise SystemExit(main())
