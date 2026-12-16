"""Compatibility facade for the unified all-domain LinkedIn collector."""

from __future__ import annotations

from linkedin_mdp_mcp.collector import (
    ActualActionSources,
    ActualActionSyncSummary,
    ActualSyncError,
    DmSyncPlan,
    acquire_actual_action_sources,
    acquire_collector_sources,
    build_source_coverage,
    collect_linkedin,
    plan_verified_dm_events,
    sync_actual_actions,
)

__all__ = [
    "ActualActionSources",
    "ActualActionSyncSummary",
    "ActualSyncError",
    "DmSyncPlan",
    "acquire_actual_action_sources",
    "acquire_collector_sources",
    "build_source_coverage",
    "collect_linkedin",
    "plan_verified_dm_events",
    "sync_actual_actions",
]
