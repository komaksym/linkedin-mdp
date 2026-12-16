"""Exercise persisted terminal reply decisions through real HTTP boundaries."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from e2e_actual_action_sync import PEER, Services, activity, message, run_service

from linkedin_mdp_mcp.supabase_client import SupabaseClient
from linkedin_mdp_mcp.terminal_replies import (
    MANUAL_REVIEW_EVENT_TYPE,
    MANUAL_REVIEW_KEY_PREFIX,
    OVERRIDE_SOURCE,
    REPLY_CLASSIFIER_VERSION,
    STOP_OVERRIDE_EVENT_TYPE,
    STOP_OVERRIDE_KEY_PREFIX,
    TERMINAL_STOP_EVENT_TYPE,
    TERMINAL_STOP_KEY_PREFIX,
    apply_reply_stop_override,
)


def terminal_service(content: str, *, outbound_content: str = "Synthetic intro") -> Services:
    """Build a current synthetic provider service with one terminal or review inbound reply."""
    outbound = message(inbound=False, minutes=120)
    outbound["CONTENT"] = outbound_content
    inbound = message(inbound=True, minutes=10)
    inbound["CONTENT"] = content
    return Services(
        inbox=[outbound, inbound],
        changes=[activity(outbound, activity_id="activity-one"), activity(inbound, inbound=True, activity_id="activity-two")],
    )


def stop_event_for(service: Services) -> dict[str, Any]:
    """Return the single persisted terminal stop event from a completed sync."""
    matches = [
        event
        for batch in service.posted
        for event in batch
        if event["event_type"] == TERMINAL_STOP_EVENT_TYPE
    ]
    assert len(matches) == 1
    return matches[0]


async def test_terminal_reply_persists_auditable_stop_and_never_sends_outbound() -> None:
    """A terminal reply inserts one duplicate-safe stop fact with exact source evidence."""
    service = terminal_service("Please remove me from your list")
    summary = await run_service(service, apply=True)
    assert summary.status == "applied"
    assert summary.planned_by_type.get(TERMINAL_STOP_EVENT_TYPE) == 1
    stop = stop_event_for(service)
    payload = stop["payload"]
    assert stop["prospect_id"] == "prospect-one"
    assert stop["source"] == "LINKEDIN_MDP"
    assert stop["external_key"].startswith(TERMINAL_STOP_KEY_PREFIX)
    assert stop["occurred_at"] == datetime.fromtimestamp(service.changes[1]["activity"]["createdAt"] / 1000, UTC).isoformat()
    assert payload["decision"] == "stop_person"
    assert payload["classification"] == "opt_out"
    assert payload["reason"] == "explicit_opt_out_remove_me"
    assert payload["stop_scope"] == "person"
    assert payload["original_reply_text"] == "Please remove me from your list"
    assert payload["reply_occurred_at"] == stop["occurred_at"]
    assert payload["canonical_profile_url"] == PEER
    assert payload["thread"] == "thread-one"
    assert payload["activity_id"] == "call-activity-two"
    assert payload["direction"] == "inbound"
    assert payload["inbox_source_ref"] == "inbox.rows[1]"
    assert payload["changelog_source_ref"] == "changelog.events[1]"
    assert len(payload["source_artifact_digest"]) == 64
    assert payload["source_acquired_at"]
    assert payload["classifier_version"] == REPLY_CLASSIFIER_VERSION
    assert payload["source_evidence"]["inbox"] == service.inbox[1]
    assert payload["source_evidence"]["changelog"] == service.changes[1]
    assert all(request.method == "GET" for request in service.provider_calls)
    assert all(event["event_type"] in {
        "LINKEDIN_INVITATION_HISTORY_FOUND",
        "LINKEDIN_CONNECTION_FOUND",
        "LINKEDIN_MESSAGE_OUTBOUND",
        "LINKEDIN_MESSAGE_INBOUND",
        TERMINAL_STOP_EVENT_TYPE,
    } for batch in service.posted for event in batch)


async def test_duplicate_processing_keeps_one_idempotent_stop_fact() -> None:
    """Replaying the same verified reply creates no duplicate or conflicting stop state."""
    service = terminal_service("not interested")
    first = await run_service(service, apply=True)
    assert first.inserted == first.planned_total
    stop = stop_event_for(service)
    count_after_first = len(service.state)
    replay_inserted = await run_service(service, apply=True)
    assert replay_inserted.inserted == 0
    assert replay_inserted.already_present == replay_inserted.planned_total
    assert len(service.state) == count_after_first
    assert sum(1 for event in service.state.values() if event["event_type"] == TERMINAL_STOP_EVENT_TYPE) == 1
    stored_stop = service.state[(stop["source"], stop["external_key"])]
    assert stored_stop == stop
    reordered = Services(
        inbox=list(reversed(service.inbox)),
        changes=list(reversed(service.changes)),
        state=service.state,
    )
    reordered_result = await run_service(reordered, apply=True)
    assert reordered_result.inserted == 0
    reordered_keys = {event["external_key"] for batch in reordered.posted for event in batch if event["event_type"] == TERMINAL_STOP_EVENT_TYPE}
    assert reordered_keys == {stop["external_key"]}


async def test_wrong_person_persists_person_scoped_stop_only() -> None:
    """Wrong-person classification stops the person and records no company-wide scope."""
    service = terminal_service("You have the wrong person")
    await run_service(service, apply=True)
    stop = stop_event_for(service)
    payload = stop["payload"]
    assert payload["classification"] == "wrong_person"
    assert payload["reason"] == "explicit_wrong_person"
    assert payload["decision"] == "stop_person"
    assert payload["stop_scope"] == "person"
    assert payload["original_reply_text"] == "You have the wrong person"
    assert all("company" not in key.lower() for event in service.state.values() for key in event.get("payload", {}))


async def test_ambiguous_reply_persists_manual_review_without_stop() -> None:
    """An unclear reply records review evidence, never a terminal stop event."""
    service = terminal_service("I'm not sure, maybe remove me later")
    summary = await run_service(service, apply=True)
    assert summary.planned_by_type.get(TERMINAL_STOP_EVENT_TYPE, 0) == 0
    review_events = [
        event
        for batch in service.posted
        for event in batch
        if event["event_type"] == MANUAL_REVIEW_EVENT_TYPE
    ]
    assert len(review_events) == 1
    review = review_events[0]
    payload = review["payload"]
    assert review["external_key"].startswith(MANUAL_REVIEW_KEY_PREFIX)
    assert payload["decision"] == "manual_review"
    assert payload["classification"] == "ambiguous"
    assert payload["stop_scope"] is None
    assert payload["original_reply_text"] == "I'm not sure, maybe remove me later"
    assert payload["reason"].startswith("ambiguous_")
    assert payload["canonical_profile_url"] == PEER
    assert payload["thread"] == "thread-one"
    assert payload["activity_id"] == "call-activity-two"
    assert payload["inbox_source_ref"] == "inbox.rows[1]"
    assert payload["changelog_source_ref"] == "changelog.events[1]"
    assert payload["reply_occurred_at"] == review["occurred_at"]
    assert all(event["event_type"] != TERMINAL_STOP_EVENT_TYPE for event in service.state.values())
    replay = await run_service(service, apply=True)
    assert replay.inserted == 0
    assert sum(1 for event in service.state.values() if event["event_type"] == MANUAL_REVIEW_EVENT_TYPE) == 1


async def test_manual_override_persists_once_with_original_decision_evidence() -> None:
    """A manual override event is idempotent and keeps the superseded stop evidence."""
    service = terminal_service("Please remove me from your list")
    await run_service(service, apply=True)
    stop = stop_event_for(service)
    store_service = Services(state=dict(service.state))
    overridden_at = datetime.now(UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(store_service.store)) as http:
        supabase = SupabaseClient("https://store.example.test", "synthetic-key", http=http)
        inserted = await apply_reply_stop_override(
            supabase,
            stop,
            reason="Owner confirmed this was a forwarding request, not an opt-out",
            actor="owner",
            overridden_at=overridden_at,
        )
        replay_inserted = await apply_reply_stop_override(
            supabase,
            stop,
            reason="Owner confirmed this was a forwarding request, not an opt-out",
            actor="owner",
            overridden_at=overridden_at,
        )
    assert inserted == 1
    assert replay_inserted == 0
    assert len(store_service.state) == len(service.state) + 1
    override = store_service.posted[0][0]
    assert override["source"] == OVERRIDE_SOURCE
    assert override["event_type"] == STOP_OVERRIDE_EVENT_TYPE
    assert override["prospect_id"] == stop["prospect_id"]
    assert override["external_key"].startswith(STOP_OVERRIDE_KEY_PREFIX)
    assert override["occurred_at"] == overridden_at.isoformat()
    payload = override["payload"]
    assert payload["stop_external_key"] == stop["external_key"]
    assert payload["stop_source"] == "LINKEDIN_MDP"
    assert payload["original_classification"] == "opt_out"
    assert payload["original_reason"] == "explicit_opt_out_remove_me"
    assert payload["original_reply_text"] == "Please remove me from your list"
    assert payload["override_reason"] == "Owner confirmed this was a forwarding request, not an opt-out"
    assert payload["operator"] == "owner"
    assert payload["overridden_at"] == overridden_at.isoformat()
    assert payload["canonical_profile_url"] == PEER
    assert payload["thread"] == "thread-one"
    assert payload["activity_id"] == "call-activity-two"
    assert payload["source_reference"] == f"events:LINKEDIN_MDP:{stop['external_key']}"


def test_outreach_state_migration_stops_until_matching_override() -> None:
    """The SQL projection includes person-scoped terminal stops and exact override recovery."""
    root = Path(__file__).resolve().parents[1]
    migrations = sorted((root / "supabase" / "migrations").glob("*.sql"))
    assert migrations
    terminal_sql = ""
    for path in migrations:
        text = path.read_text(encoding="utf-8")
        if "LINKEDIN_TERMINAL_REPLY_STOP" in text and "outreach_state" in text:
            terminal_sql = text
    assert terminal_sql
    assert "LINKEDIN_TERMINAL_REPLY_STOP_OVERRIDDEN" in terminal_sql
    assert "stop_external_key" in terminal_sql
    assert "stop_scope" in terminal_sql
    assert "STOPPED" in terminal_sql
    assert "STOP_OUTREACH" in terminal_sql
    assert "e.event_type = 'LINKEDIN_TERMINAL_REPLY_STOP'" in terminal_sql
    assert "LINKEDIN_INVITATION_HISTORY_FOUND" in terminal_sql
    assert "INVITE_SENT_NOT_CONNECTED" in terminal_sql
