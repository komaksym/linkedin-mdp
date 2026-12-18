"""Focused regressions for the unified all-domain LinkedIn collector."""

from __future__ import annotations

import contextlib
import io
import json
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from e2e_actual_action_sync import (
    ACCOUNT,
    OTHER,
    OWNER_URN,
    PEER,
    Services,
    activity,
    message,
    run_service,
    source_envelopes,
)

from linkedin_mdp_mcp.client import LinkedInMDPClient
from linkedin_mdp_mcp.collector import (
    ActualActionSources,
    CollectorError,
    build_source_coverage,
)
from linkedin_mdp_mcp.supabase_client import SupabaseClient
from linkedin_mdp_mcp.terminal_replies import (
    MANUAL_REVIEW_EVENT_TYPE,
    TERMINAL_STOP_EVENT_TYPE,
)
from scripts import collect_linkedin as collect_cli


def _aware(value: str) -> datetime:
    """Parse one generated acquisition timestamp for assertions."""
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None and parsed.utcoffset() is not None
    return parsed


async def test_unified_collector_acquires_all_domains_records_coverage_and_replays_once() -> None:
    """One run fetches authorization, three snapshots, and bounded changelog read-only."""
    service = Services()
    summary = await run_service(service, apply=False)
    assert summary.status == "dry_run"
    assert summary.planned_total == 4
    assert service.store_gets == 1
    assert service.store_posts == 0
    assert all(request.method == "GET" for request in service.provider_calls)
    assert [request.url.path for request in service.provider_calls] == [
        "/rest/memberAuthorizations",
        "/rest/memberSnapshotData",
        "/rest/memberSnapshotData",
        "/rest/memberSnapshotData",
        "/rest/memberChangeLogs",
    ]
    assert [
        request.url.params["domain"]
        for request in service.provider_calls
        if request.url.path.endswith("memberSnapshotData")
    ] == ["INVITATIONS", "CONNECTIONS", "INBOX"]
    requested_start = int(service.provider_calls[-1].url.params["startTime"])
    expected_start = int((datetime.now(UTC) - timedelta(days=28)).timestamp() * 1000)
    assert abs(requested_start - expected_start) < 60_000
    coverage = summary.source_coverage
    assert coverage["schema_version"] == 1
    assert coverage["freshness_gate"] == "complete_pagination_and_acquisition_age_within_24h"
    assert coverage["max_acquisition_age_seconds"] == 86_400
    assert coverage["changelog_window_days"] == 28
    assert coverage["provider_generation_freshness"] == "unknown"
    assert coverage["account_identity_binding"] == "verified"
    assert set(coverage["domains"]) == {"CONNECTIONS", "INVITATIONS", "INBOX", "CHANGELOG"}
    for domain, entry in coverage["domains"].items():
        assert entry["coverage"] == "complete", domain
        assert entry["complete_pagination"] is True, domain
        assert entry["truncated"] is False, domain
        assert entry["page_count"] == 1, domain
        assert _aware(entry["acquired_at"]) <= datetime.now(UTC), domain
        assert entry["acquisition_age_seconds"] >= 0, domain
        assert entry["freshness"] == "usable", domain
        assert entry["provider_generation_freshness"] == "unknown", domain
        assert entry["provider_generated_at"] is None, domain
        assert entry["reason"] is None, domain
    assert coverage["domains"]["CHANGELOG"]["event_count"] == 2
    assert coverage["domains"]["CHANGELOG"]["next_start_time"] is not None
    assert _aware(coverage["domains"]["CHANGELOG"]["window_start"]) <= _aware(
        coverage["domains"]["CHANGELOG"]["window_end"]
    )

    applied = await run_service(service, apply=True)
    assert applied.status == "applied"
    assert applied.inserted == 4
    assert applied.already_present == 0
    assert len(service.prospects) == 2
    assert len(service.state) == 4
    assert service.store_posts == 1

    replay = await run_service(service, apply=True)
    assert replay.status == "applied"
    assert replay.inserted == 0
    assert replay.already_present == 4
    assert len(service.state) == 4
    assert len(service.prospects) == 2
    assert service.store_posts == 2


async def test_collector_persists_terminal_stop_manual_review_and_replay_is_duplicate_free() -> None:
    """Apply persists deterministic reply decisions once through the duplicate-safe store."""
    outbound = message(inbound=False, minutes=120)
    stop_reply = message(inbound=True, minutes=10)
    stop_reply["CONTENT"] = "Please remove me from your list"
    stop_service = Services(
        inbox=[outbound, stop_reply],
        changes=[
            activity(outbound, activity_id="activity-one"),
            activity(stop_reply, inbound=True, activity_id="activity-two"),
        ],
    )
    first = await run_service(stop_service, apply=True)
    assert first.status == "applied"
    assert first.planned_by_type[TERMINAL_STOP_EVENT_TYPE] == 1
    assert sum(
        1
        for event in stop_service.state.values()
        if event["event_type"] == TERMINAL_STOP_EVENT_TYPE
    ) == 1
    snapshot_count = len(stop_service.state)
    assert len(stop_service.prospects) == 2
    replay = await run_service(stop_service, apply=True)
    assert replay.inserted == 0
    assert replay.already_present == replay.planned_total
    assert len(stop_service.state) == snapshot_count

    ambiguous_outbound = message(inbound=False, minutes=120)
    ambiguous_reply = message(inbound=True, minutes=10)
    ambiguous_reply["CONTENT"] = "I'm not sure, maybe remove me later"
    review_service = Services(
        inbox=[ambiguous_outbound, ambiguous_reply],
        changes=[
            activity(ambiguous_outbound, activity_id="activity-one"),
            activity(ambiguous_reply, inbound=True, activity_id="activity-two"),
        ],
    )
    review_first = await run_service(review_service, apply=True)
    assert review_first.status == "applied"
    assert review_first.planned_by_type.get(TERMINAL_STOP_EVENT_TYPE, 0) == 0
    assert review_first.planned_by_type[MANUAL_REVIEW_EVENT_TYPE] == 1
    assert all(
        event["event_type"] != TERMINAL_STOP_EVENT_TYPE
        for event in review_service.state.values()
    )
    assert sum(
        1
        for event in review_service.state.values()
        if event["event_type"] == MANUAL_REVIEW_EVENT_TYPE
    ) == 1
    review_count = len(review_service.state)
    review_replay = await run_service(review_service, apply=True)
    assert review_replay.inserted == 0
    assert review_replay.already_present == review_replay.planned_total
    assert len(review_service.state) == review_count
    assert all(request.method == "GET" for request in review_service.provider_calls)


async def test_collector_rejects_account_identity_binding_failures_before_store() -> None:
    """Authorization and INBOX participant binding must match configured account identity."""
    for failure, expected_code in (
        ("authorization_unavailable", "account_authorization_failed"),
        ("authorization_missing", "account_authorization_invalid"),
        ("authorization_multiple", "account_authorization_invalid"),
        ("authorization_malformed", "account_authorization_invalid"),
        ("authorization_wrong_prefix", "account_authorization_invalid"),
        ("authorization_suffix_whitespace", "account_authorization_invalid"),
        ("authorization_mismatch", "account_identity_mismatch"),
    ):
        service = Services(failure=failure)
        try:
            await run_service(service, apply=True)
        except CollectorError as exc:
            assert exc.code == expected_code, failure
            assert exc.source_coverage is not None
            assert set(exc.source_coverage["domains"]) == {
                "CONNECTIONS",
                "INVITATIONS",
                "INBOX",
                "CHANGELOG",
            }
        else:
            raise AssertionError(failure)
        assert service.store_gets == 0
        assert service.store_posts == 0
        assert all(request.method == "GET" for request in service.provider_calls)

    mismatch = Services()
    try:
        await run_service(
            mismatch, apply=True, urn="urn:li:person:synthetic-other"
        )
    except CollectorError as exc:
        assert exc.code == "account_identity_mismatch"
    else:
        raise AssertionError("configured URN mismatch")
    assert mismatch.store_gets == 0 and mismatch.store_posts == 0

    misplaced = message()
    misplaced["SENDER PROFILE URL"] = OTHER
    misplaced["RECIPIENT PROFILE URLS"] = [PEER]
    wrong_account = Services(inbox=[misplaced], changes=[])
    try:
        await run_service(wrong_account, apply=True)
    except CollectorError as exc:
        assert exc.code == "account_identity_mismatch"
    else:
        raise AssertionError("wrong account participant")
    assert wrong_account.store_gets == 0 and wrong_account.store_posts == 0

    malformed = message()
    malformed["SENDER PROFILE URL"] = "https://example.com/in/not-linkedin"
    bad_row = Services(inbox=[malformed], changes=[])
    try:
        await run_service(bad_row, apply=True)
    except CollectorError as exc:
        assert exc.code == "inbox_account_binding_invalid"
    else:
        raise AssertionError("malformed participant")
    assert bad_row.store_gets == 0 and bad_row.store_posts == 0


async def test_collector_scopes_anonymous_inbox_rows_without_weakening_binding() -> None:
    """Participant-less provider rows stay scoped uncertainty; verified rows still write."""
    anonymous = message()
    anonymous["CONVERSATION ID"] = "anonymous-thread"
    anonymous.pop("SENDER PROFILE URL")
    anonymous["RECIPIENT PROFILE URLS"] = []
    service = Services(inbox=[message(), message(inbound=True, minutes=10), anonymous])
    summary = await run_service(service, apply=True)
    assert summary.status == "applied"
    assert summary.account_identity_binding == "verified"
    assert summary.planned_total == 4
    assert summary.inserted == 4
    assert summary.uncertain_count == 1
    assert len(service.posted) == 1
    assert {event["event_type"] for event in service.posted[0]} == {
        "LINKEDIN_CONNECTION_FOUND",
        "LINKEDIN_INVITATION_HISTORY_FOUND",
        "LINKEDIN_MESSAGE_INBOUND",
        "LINKEDIN_MESSAGE_OUTBOUND",
    }
    assert all(request.method == "GET" for request in service.provider_calls)

    other_identified = message()
    other_identified.pop("SENDER PROFILE URL")
    other_identified["RECIPIENT PROFILE URLS"] = [OTHER]
    failed = Services(inbox=[other_identified], changes=[])
    try:
        await run_service(failed, apply=True)
    except CollectorError as exc:
        assert exc.code == "inbox_account_binding_invalid"
    else:
        raise AssertionError("identified other-account row must fail closed")
    assert failed.store_gets == 0 and failed.store_posts == 0


async def test_collector_rejects_global_source_incompleteness_and_freshness_before_store() -> None:
    """Truncation, shape, acquisition freshness, and changelog window failures block writes."""
    for failure in (
        "invitations_404",
        "malformed_inbox_envelope",
        "malformed_connection_paging",
        "changelog_404",
        "changelog_truncated",
        "connections_500",
    ):
        service = Services(failure=failure)
        try:
            await run_service(service, apply=True)
        except CollectorError as exc:
            assert exc.source_coverage is not None, failure
        else:
            raise AssertionError(failure)
        assert service.store_gets == 0 and service.store_posts == 0, failure

    good = await source_envelopes(Services())
    auth_member = good.authorization_member_urn
    now = datetime.now(UTC)
    stale = ActualActionSources(
        {**good.invitations, "completed_at": (now - timedelta(days=2)).isoformat()},
        good.connections,
        good.inbox,
        good.changelog,
        auth_member,
    )
    service = Services()
    try:
        await run_service(service, apply=True, sources=stale)
    except CollectorError as exc:
        assert exc.source_coverage is not None
        entry = exc.source_coverage["domains"]["INVITATIONS"]
        assert entry["freshness"] == "stale"
        assert entry["reason"] == "acquisition_age_exceeded"
        assert exc.source_coverage["domains"]["CONNECTIONS"]["freshness"] == "usable"
    else:
        raise AssertionError("stale acquisition")
    assert service.store_gets == 0 and service.store_posts == 0

    missing = ActualActionSources(
        good.invitations,
        good.connections,
        {**good.inbox, "completed_at": None},
        good.changelog,
        auth_member,
    )
    service = Services()
    try:
        await run_service(service, apply=True, sources=missing)
    except CollectorError as exc:
        assert exc.source_coverage is not None
        entry = exc.source_coverage["domains"]["INBOX"]
        assert entry["freshness"] == "unknown"
        assert entry["acquired_at"] is None
        assert entry["reason"] == "acquisition_timestamp_missing"
    else:
        raise AssertionError("missing acquisition")
    assert service.store_gets == 0 and service.store_posts == 0

    future = ActualActionSources(
        good.invitations,
        {**good.connections, "completed_at": (now + timedelta(days=1)).isoformat()},
        good.inbox,
        good.changelog,
        auth_member,
    )
    service = Services()
    try:
        await run_service(service, apply=True, sources=future)
    except CollectorError as exc:
        assert exc.source_coverage is not None
        entry = exc.source_coverage["domains"]["CONNECTIONS"]
        assert entry["freshness"] == "unknown"
        assert entry["reason"] == "acquisition_timestamp_future"
    else:
        raise AssertionError("future acquisition")
    assert service.store_gets == 0 and service.store_posts == 0

    wrong_window = ActualActionSources(
        good.invitations,
        good.connections,
        good.inbox,
        {**good.changelog, "requested_start_time": 1},
        auth_member,
    )
    service = Services()
    try:
        await run_service(service, apply=True, sources=wrong_window)
    except CollectorError as exc:
        assert exc.source_coverage is not None
        entry = exc.source_coverage["domains"]["CHANGELOG"]
        assert entry["coverage"] == "incomplete"
        assert entry["freshness"] == "unknown"
        assert entry["reason"] == "changelog_shape_or_window_invalid"
    else:
        raise AssertionError("wrong changelog window")
    assert service.store_gets == 0 and service.store_posts == 0


async def test_freshness_boundary_and_provider_generation_remain_explicit_unknown() -> None:
    """Complete pagination plus 24-hour age is usable; absent or present provider time is unknown."""
    good = await source_envelopes(Services())
    fixed_now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    fresh_at = (fixed_now - timedelta(hours=23, minutes=59)).isoformat()
    fresh_changelog = {
        **good.changelog,
        "requested_at": (fixed_now - timedelta(hours=23, minutes=59)).isoformat(),
        "requested_start_time": int(
            (fixed_now - timedelta(hours=23, minutes=59) - timedelta(days=28)).timestamp()
            * 1000
        ),
        "collected_at": fresh_at,
    }
    fresh_sources = ActualActionSources(
        {**good.invitations, "completed_at": fresh_at, "provider_generated_at": None},
        {**good.connections, "completed_at": fresh_at, "provider_generated_at": None},
        {**good.inbox, "completed_at": fresh_at, "provider_generated_at": None},
        fresh_changelog,
        good.authorization_member_urn,
    )
    coverage = build_source_coverage(fresh_sources, now=fixed_now)
    assert all(
        entry["freshness"] == "usable"
        and entry["provider_generation_freshness"] == "unknown"
        for entry in coverage["domains"].values()
    )
    assert coverage["provider_generation_freshness"] == "unknown"

    boundary_at = (fixed_now - timedelta(hours=24, seconds=1)).isoformat()
    stale_changelog = {
        **fresh_changelog,
        "requested_at": boundary_at,
        "requested_start_time": int(
            (fixed_now - timedelta(hours=24, seconds=1) - timedelta(days=28)).timestamp()
            * 1000
        ),
        "collected_at": boundary_at,
    }
    stale_sources = ActualActionSources(
        {**good.invitations, "completed_at": boundary_at},
        {**good.connections, "completed_at": boundary_at},
        {**good.inbox, "completed_at": boundary_at},
        stale_changelog,
        good.authorization_member_urn,
    )
    stale_coverage = build_source_coverage(stale_sources, now=fixed_now)
    assert all(
        entry["freshness"] == "stale"
        and entry["reason"] == "acquisition_age_exceeded"
        and entry["provider_generation_freshness"] == "unknown"
        for entry in stale_coverage["domains"].values()
    )

    claimed_provider_time = ActualActionSources(
        {**good.invitations, "completed_at": fresh_at, "provider_generated_at": fixed_now.isoformat()},
        good.connections,
        good.inbox,
        fresh_changelog,
        good.authorization_member_urn,
    )
    claimed_coverage = build_source_coverage(claimed_provider_time, now=fixed_now)
    assert all(
        entry["provider_generation_freshness"] == "unknown"
        for entry in claimed_coverage["domains"].values()
    )
    assert claimed_coverage["provider_generation_freshness"] == "unknown"


async def test_collect_linkedin_cli_dry_run_apply_and_blocked_status_manifest() -> None:
    """The collector CLI defaults to dry-run, applies only with --apply, and records blocked runs."""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        dry_dir = base / "dry"
        service = Services()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(service.provider)
        ) as provider_http, httpx.AsyncClient(
            transport=httpx.MockTransport(service.store)
        ) as store_http:
            linkedin = LinkedInMDPClient(
                "synthetic-token", http=provider_http, max_retries=0
            )
            supabase = SupabaseClient(
                "https://store.example.test", "synthetic-key", http=store_http
            )
            stdout = io.StringIO()
            with patch.object(
                collect_cli.LinkedInMDPClient, "from_env", return_value=linkedin
            ), patch.object(
                collect_cli.SupabaseClient, "from_env", return_value=supabase
            ), contextlib.redirect_stdout(stdout):
                code = await collect_cli.run(False, ACCOUNT, OWNER_URN, dry_dir)
        manifest_path = dry_dir / "collector-status.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert code == 0
        assert stdout.getvalue() == "DRY_RUN_COMPLETE\n"
        assert service.store_posts == 0
        assert manifest["status"] == "dry_run"
        assert manifest["account_identity_binding"] == "verified"
        assert set(manifest["source_coverage"]["domains"]) == {
            "CONNECTIONS",
            "INVITATIONS",
            "INBOX",
            "CHANGELOG",
        }
        assert stat.S_IMODE(dry_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
        assert "synthetic-peer" not in manifest_path.read_text(encoding="utf-8")

        apply_dir = base / "apply"
        service = Services()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(service.provider)
        ) as provider_http, httpx.AsyncClient(
            transport=httpx.MockTransport(service.store)
        ) as store_http:
            linkedin = LinkedInMDPClient(
                "synthetic-token", http=provider_http, max_retries=0
            )
            supabase = SupabaseClient(
                "https://store.example.test", "synthetic-key", http=store_http
            )
            stdout = io.StringIO()
            with patch.object(
                collect_cli.LinkedInMDPClient, "from_env", return_value=linkedin
            ), patch.object(
                collect_cli.SupabaseClient, "from_env", return_value=supabase
            ), contextlib.redirect_stdout(stdout):
                code = await collect_cli.run(True, ACCOUNT, OWNER_URN, apply_dir)
        applied = json.loads(
            (apply_dir / "collector-status.json").read_text(encoding="utf-8")
        )
        assert code == 0
        assert stdout.getvalue() == "APPLIED\n"
        assert service.store_posts == 1
        assert applied["status"] == "applied"
        assert applied["inserted"] == 4

        blocked_dir = base / "blocked"
        service = Services(failure="authorization_mismatch")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(service.provider)
        ) as provider_http, httpx.AsyncClient(
            transport=httpx.MockTransport(service.store)
        ) as store_http:
            linkedin = LinkedInMDPClient(
                "synthetic-token", http=provider_http, max_retries=0
            )
            supabase = SupabaseClient(
                "https://store.example.test", "synthetic-key", http=store_http
            )
            stdout = io.StringIO()
            with patch.object(
                collect_cli.LinkedInMDPClient, "from_env", return_value=linkedin
            ), patch.object(
                collect_cli.SupabaseClient, "from_env", return_value=supabase
            ), contextlib.redirect_stdout(stdout):
                code = await collect_cli.run(True, ACCOUNT, OWNER_URN, blocked_dir)
        blocked = json.loads(
            (blocked_dir / "collector-status.json").read_text(encoding="utf-8")
        )
        assert code == 1
        assert stdout.getvalue() == "FAILED\n"
        assert service.store_gets == 0 and service.store_posts == 0
        assert blocked["status"] == "blocked"
        assert blocked["failure_code"] == "account_identity_mismatch"
        assert blocked["source_coverage"]["account_identity_binding"] == "unverified"
        assert all(
            entry["provider_generation_freshness"] == "unknown"
            for entry in blocked["source_coverage"]["domains"].values()
        )


def test_collector_cli_requires_explicit_account_identity(capsys: pytest.CaptureFixture[str]) -> None:
    """Missing identity arguments fail closed with one fixed token."""
    assert collect_cli.main([]) == 1
    assert capsys.readouterr().out == "FAILED\n"
