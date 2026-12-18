"""Collect complete all-domain LinkedIn evidence and optionally persist verified facts."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from linkedin_mdp_mcp.connection_sync import plan_connection_events
from linkedin_mdp_mcp.dm_actions import DmEvidence, classify_dm_evidence
from linkedin_mdp_mcp.inbox_sync import normalize_profile_url
from linkedin_mdp_mcp.invitation_shortlist import (
    ShortlistInputError,
    _validate_provider_snapshot,
)
from linkedin_mdp_mcp.invitation_sync import plan_invitation_events
from linkedin_mdp_mcp.terminal_replies import (
    TerminalReplyError,
    build_reply_decision_event,
)

COLLECTOR_SCHEMA_VERSION = 1
ACQUISITION_DOMAINS = ("INVITATIONS", "CONNECTIONS", "INBOX")
COVERAGE_DOMAINS = ("CONNECTIONS", "INVITATIONS", "INBOX", "CHANGELOG")
SOURCE_MAX_AGE = timedelta(days=1)
SOURCE_MAX_AGE_SECONDS = int(SOURCE_MAX_AGE.total_seconds())
CHANGELOG_WINDOW = timedelta(days=28)
FRESHNESS_GATE = "complete_pagination_and_acquisition_age_within_24h"
PROVIDER_GENERATION_FRESHNESS = "unknown"
CLASSIFIER_VERSION = "dm-positive-v1"
_MEMBER_URN_RE = re.compile(r"urn:li:person:[A-Za-z0-9_-]+")


class CollectorError(RuntimeError):
    """Carry a fixed diagnostic code without exposing source or service data."""

    def __init__(
        self,
        code: str,
        *,
        source_coverage: dict[str, Any] | None = None,
    ) -> None:
        """Store only a stable, private-data-free failure code and optional coverage."""
        self.code = code
        self.source_coverage = source_coverage
        super().__init__(code)


ActualSyncError = CollectorError


@dataclass(frozen=True)
class CollectorSources:
    """Hold every completed provider export before any prospect or event request."""

    invitations: Mapping[str, Any]
    connections: Mapping[str, Any]
    inbox: Mapping[str, Any]
    changelog: Mapping[str, Any]
    authorization_member_urn: str | None = None


ActualActionSources = CollectorSources


@dataclass(frozen=True)
class CollectorSummary:
    """Describe planned and applied collection output with per-domain coverage."""

    status: Literal["dry_run", "applied"]
    planned_by_type: dict[str, int]
    planned_total: int
    inserted: int | None
    already_present: int | None
    uncertain_count: int
    unmatched_dm: int
    source_coverage: dict[str, Any] = field(default_factory=dict)
    account_identity_binding: str = "verified"


ActualActionSyncSummary = CollectorSummary


@dataclass(frozen=True)
class DmSyncPlan:
    """Hold verified positive DM events, reply decisions, and unmatched identity counts."""

    events: tuple[dict[str, Any], ...]
    unmatched: int


def _aware(value: Any) -> datetime | None:
    """Parse only an explicitly timezone-aware ISO acquisition instant."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return (
            parsed.astimezone(UTC)
            if parsed.tzinfo and parsed.utcoffset() is not None
            else None
        )
    except (ValueError, OverflowError):
        return None


def _fresh(value: Any, now: datetime) -> datetime:
    """Require a real recent acquisition instant rather than provider freshness guesses."""
    acquired = _aware(value)
    if acquired is None or acquired > now or now - acquired > SOURCE_MAX_AGE:
        raise CollectorError("source_acquisition_invalid")
    return acquired


def _digest(value: Any) -> str:
    """Bind event pointers to a canonical private source artifact without logging it."""
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise CollectorError("source_digest_invalid") from exc
    return hashlib.sha256(encoded).hexdigest()


def _matched_source(
    source: Mapping[str, Any], field: str, ref: str, prefix: str
) -> dict[str, Any]:
    """Resolve one classifier pointer to its exact retained positive source row."""
    match = re.fullmatch(rf"{re.escape(prefix)}\[(0|[1-9][0-9]*)\]", ref)
    rows = source.get(field)
    if (
        match is None
        or not isinstance(rows, list)
        or int(match.group(1)) >= len(rows)
    ):
        raise CollectorError("dm_source_pointer_invalid")
    row = rows[int(match.group(1))]
    if not isinstance(row, Mapping):
        raise CollectorError("dm_source_pointer_invalid")
    return dict(row)


def _authorized_member_urn(authorization: Any) -> str:
    """Bind the access token's authorized member to one exact URN."""
    if not isinstance(authorization, Mapping):
        raise CollectorError("account_authorization_invalid")
    elements = authorization.get("elements")
    if not isinstance(elements, list) or len(elements) != 1:
        raise CollectorError("account_authorization_invalid")
    element = elements[0]
    if not isinstance(element, Mapping):
        raise CollectorError("account_authorization_invalid")
    key = element.get("memberComplianceAuthorizationKey")
    if not isinstance(key, Mapping):
        raise CollectorError("account_authorization_invalid")
    member = key.get("member")
    if not isinstance(member, str) or _MEMBER_URN_RE.fullmatch(member) is None:
        raise CollectorError("account_authorization_invalid")
    return member


def _unavailable_domain(reason: str) -> dict[str, Any]:
    """Describe one domain that was not acquired without inferring freshness."""
    return {
        "coverage": "unknown",
        "complete_pagination": False,
        "truncated": None,
        "page_count": None,
        "row_count": None,
        "acquired_at": None,
        "acquisition_age_seconds": None,
        "freshness": "unknown",
        "provider_generation_freshness": PROVIDER_GENERATION_FRESHNESS,
        "provider_generated_at": None,
        "reason": reason,
    }


def _unavailable_changelog(reason: str) -> dict[str, Any]:
    """Describe an unacquired changelog with an explicit unknown freshness verdict."""
    entry = _unavailable_domain(reason)
    entry.pop("row_count")
    entry.update(
        {
            "event_count": None,
            "requested_at": None,
            "window_start_time": None,
            "window_start": None,
            "window_end": None,
            "next_start_time": None,
        }
    )
    return entry


def _snapshot_shape_valid(domain: str, snapshot: Any) -> bool:
    """Check one snapshot's complete provider shape before exposing metadata."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("domain") != domain:
        return False
    try:
        _validate_provider_snapshot(snapshot, domain)
    except (ShortlistInputError, TypeError, ValueError):
        return False
    return True


def _snapshot_entry(domain: str, snapshot: Any, now: datetime) -> dict[str, Any]:
    """Record complete coverage, acquisition time, and acquisition freshness."""
    valid = _snapshot_shape_valid(domain, snapshot)
    mapping = snapshot if isinstance(snapshot, Mapping) else {}
    truncated_raw = mapping.get("truncated")
    page_count_raw = mapping.get("page_count")
    rows_raw = mapping.get("rows")
    complete_pagination = (
        valid
        and truncated_raw is False
        and type(page_count_raw) is int
        and page_count_raw > 0
    )
    acquired_raw = mapping.get("completed_at")
    acquired = _aware(acquired_raw)
    age: int | None = None
    reason: str | None = None
    if not valid:
        coverage = "incomplete"
        freshness = "unknown"
        reason = "source_shape_invalid"
    elif not complete_pagination:
        coverage = "incomplete"
        freshness = "unknown"
        reason = (
            "source_truncated"
            if truncated_raw is not False
            else "source_incomplete_pagination"
        )
    else:
        coverage = "complete"
        if acquired is None:
            freshness = "unknown"
            reason = "acquisition_timestamp_missing"
        elif acquired > now:
            freshness = "unknown"
            reason = "acquisition_timestamp_future"
        elif now - acquired > SOURCE_MAX_AGE:
            freshness = "stale"
            reason = "acquisition_age_exceeded"
        else:
            freshness = "usable"
            age = int((now - acquired).total_seconds())
    provider_generated_at = mapping.get("provider_generated_at")
    return {
        "coverage": coverage,
        "complete_pagination": complete_pagination,
        "truncated": truncated_raw if isinstance(truncated_raw, bool) else None,
        "page_count": (
            page_count_raw
            if type(page_count_raw) is int and page_count_raw >= 0
            else None
        ),
        "row_count": len(rows_raw) if isinstance(rows_raw, list) else None,
        "acquired_at": (
            acquired.astimezone(UTC).isoformat()
            if coverage == "complete" and acquired is not None
            else None
        ),
        "acquisition_age_seconds": age,
        "freshness": freshness,
        "provider_generation_freshness": PROVIDER_GENERATION_FRESHNESS,
        "provider_generated_at": provider_generated_at
        if provider_generated_at is not None
        else None,
        "reason": reason,
    }


def _changelog_shape_valid(changelog: Any) -> bool:
    """Check changelog page shape and bounded-window scope before use."""
    if not isinstance(changelog, Mapping):
        return False
    events = changelog.get("events")
    watermark = changelog.get("next_start_time")
    if (
        not isinstance(events, list)
        or any(not isinstance(event, Mapping) for event in events)
        or changelog.get("truncated") is not False
        or type(changelog.get("page_count")) is not int
        or changelog["page_count"] < 1
    ):
        return False
    if not (
        (watermark is None and events == [])
        or (type(watermark) is int and watermark > 0)
    ):
        return False
    requested_at = _aware(changelog.get("requested_at"))
    requested_start = changelog.get("requested_start_time")
    return not (
        requested_at is None
        or type(requested_start) is not int
        or requested_start
        != int((requested_at - CHANGELOG_WINDOW).timestamp() * 1000)
    )


def _changelog_entry(changelog: Any, now: datetime) -> dict[str, Any]:
    """Record bounded changelog coverage, acquisition time, and freshness."""
    mapping = changelog if isinstance(changelog, Mapping) else {}
    valid = _changelog_shape_valid(changelog)
    events_raw = mapping.get("events")
    events = events_raw if isinstance(events_raw, list) else []
    page_count_raw = mapping.get("page_count")
    truncated_raw = mapping.get("truncated")
    watermark = mapping.get("next_start_time")
    requested_at_raw = mapping.get("requested_at")
    requested_at = _aware(requested_at_raw)
    requested_start_raw = mapping.get("requested_start_time")
    requested_start = (
        requested_start_raw if type(requested_start_raw) is int else None
    )
    window_start = (
        datetime.fromtimestamp(requested_start / 1000, UTC).isoformat()
        if requested_start is not None and requested_start > 0
        else None
    )
    acquired_raw = mapping.get("collected_at")
    acquired = _aware(acquired_raw)
    complete = (
        valid
        and requested_at is not None
        and acquired is not None
        and requested_at <= acquired
    )
    age: int | None = None
    reason: str | None = None
    if not valid:
        coverage = "incomplete"
        freshness = "unknown"
        reason = "changelog_shape_or_window_invalid"
    elif not complete:
        coverage = "incomplete"
        freshness = "unknown"
        reason = "changelog_window_invalid"
    else:
        coverage = "complete"
        if acquired is None:
            freshness = "unknown"
            reason = "acquisition_timestamp_missing"
        elif acquired > now:
            freshness = "unknown"
            reason = "acquisition_timestamp_future"
        elif now - acquired > SOURCE_MAX_AGE:
            freshness = "stale"
            reason = "acquisition_age_exceeded"
        else:
            freshness = "usable"
            age = int((now - acquired).total_seconds())
    return {
        "coverage": coverage,
        "complete_pagination": complete,
        "truncated": truncated_raw if isinstance(truncated_raw, bool) else None,
        "page_count": (
            page_count_raw
            if type(page_count_raw) is int and page_count_raw >= 0
            else None
        ),
        "event_count": len(events) if isinstance(events_raw, list) else None,
        "acquired_at": (
            acquired.astimezone(UTC).isoformat()
            if coverage == "complete" and acquired is not None
            else None
        ),
        "requested_at": (
            requested_at.astimezone(UTC).isoformat()
            if requested_at is not None
            else None
        ),
        "window_start_time": requested_start,
        "window_start": window_start,
        "window_end": (
            requested_at.astimezone(UTC).isoformat()
            if requested_at is not None
            else None
        ),
        "next_start_time": watermark
        if type(watermark) is int and watermark > 0
        else None,
        "acquisition_age_seconds": age,
        "freshness": freshness,
        "provider_generation_freshness": PROVIDER_GENERATION_FRESHNESS,
        "provider_generated_at": (
            mapping.get("provider_generated_at")
            if mapping.get("provider_generated_at") is not None
            else None
        ),
        "reason": reason,
    }


def _coverage_envelope(
    domains: Mapping[str, Mapping[str, Any]], *, binding: str
) -> dict[str, Any]:
    """Build one deterministic aggregate-only coverage record."""
    return {
        "schema_version": COLLECTOR_SCHEMA_VERSION,
        "account_identity_binding": binding,
        "freshness_gate": FRESHNESS_GATE,
        "max_acquisition_age_seconds": SOURCE_MAX_AGE_SECONDS,
        "changelog_window_days": CHANGELOG_WINDOW.days,
        "provider_generation_freshness": PROVIDER_GENERATION_FRESHNESS,
        "domains": {
            domain: dict(domains[domain])
            if domain in domains
            else (
                _unavailable_changelog("source_not_acquired")
                if domain == "CHANGELOG"
                else _unavailable_domain("source_not_acquired")
            )
            for domain in COVERAGE_DOMAINS
        },
    }


def build_unknown_source_coverage(
    *, reason: str = "source_not_acquired", binding: str = "unverified"
) -> dict[str, Any]:
    """Return an explicit all-unknown coverage record for blocked collection."""
    domains = {
        domain: (
            _unavailable_changelog(reason)
            if domain == "CHANGELOG"
            else _unavailable_domain(reason)
        )
        for domain in COVERAGE_DOMAINS
    }
    return _coverage_envelope(domains, binding=binding)


def build_source_coverage(
    sources: Any, *, now: datetime, binding: str = "verified"
) -> dict[str, Any]:
    """Record per-domain coverage, acquisition timestamps, and freshness verdicts."""
    if not isinstance(sources, CollectorSources):
        return build_unknown_source_coverage(binding=binding)
    domains = {
        "CONNECTIONS": _snapshot_entry("CONNECTIONS", sources.connections, now),
        "INVITATIONS": _snapshot_entry("INVITATIONS", sources.invitations, now),
        "INBOX": _snapshot_entry("INBOX", sources.inbox, now),
        "CHANGELOG": _changelog_entry(sources.changelog, now),
    }
    return _coverage_envelope(domains, binding=binding)


def _partial_source_coverage(
    snapshots: Mapping[str, Mapping[str, Any]],
    changelog: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Record acquired domains and mark unacquired domains as explicit unknown."""
    domains: dict[str, dict[str, Any]] = {}
    for domain in ("CONNECTIONS", "INVITATIONS", "INBOX"):
        snapshot = snapshots.get(domain)
        domains[domain] = (
            _snapshot_entry(domain, snapshot, now)
            if snapshot is not None
            else _unavailable_domain("source_not_acquired")
        )
    domains["CHANGELOG"] = (
        _changelog_entry(changelog, now)
        if changelog is not None
        else _unavailable_changelog("source_not_acquired")
    )
    return _coverage_envelope(domains, binding="unverified")


def build_blocked_status(
    failure_code: str, *, source_coverage: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Render the aggregate-only status manifest for a failed collection run."""
    return {
        "status": "blocked",
        "planned_by_type": {},
        "planned_total": 0,
        "inserted": None,
        "already_present": None,
        "uncertain_count": 0,
        "unmatched_dm": 0,
        "account_identity_binding": "unverified",
        "source_coverage": dict(source_coverage)
        if source_coverage is not None
        else build_unknown_source_coverage(),
        "failure_code": failure_code,
    }


async def acquire_collector_sources(linkedin: Any) -> CollectorSources:
    """Read authorization, all three strict snapshots, and bounded changelog first."""
    snapshots: dict[str, Mapping[str, Any]] = {}
    try:
        authorization = await linkedin.authorization_status()
        member = _authorized_member_urn(authorization)
    except CollectorError as exc:
        raise CollectorError(
            exc.code,
            source_coverage=_partial_source_coverage(
                snapshots, None, now=datetime.now(UTC)
            ),
        ) from exc
    except Exception as exc:
        raise CollectorError(
            "account_authorization_failed",
            source_coverage=_partial_source_coverage(
                snapshots, None, now=datetime.now(UTC)
            ),
        ) from exc

    for domain in ACQUISITION_DOMAINS:
        started_at = datetime.now(UTC).isoformat()
        try:
            result = await linkedin.snapshot(
                domain, max_pages=50, strict_elements=True
            )
        except Exception as exc:
            raise CollectorError(
                "source_acquisition_failed",
                source_coverage=_partial_source_coverage(
                    snapshots, None, now=datetime.now(UTC)
                ),
            ) from exc
        if not isinstance(result, Mapping):
            raise CollectorError(
                "source_snapshot_invalid",
                source_coverage=_partial_source_coverage(
                    snapshots, None, now=datetime.now(UTC)
                ),
            )
        snapshots[domain] = {
            **result,
            "attempted_at": started_at,
            "completed_at": datetime.now(UTC).isoformat(),
            "source_result": "success",
            "provider_generated_at": None,
            "upstream_freshness": PROVIDER_GENERATION_FRESHNESS,
        }

    requested_at = datetime.now(UTC)
    start = int((requested_at - CHANGELOG_WINDOW).timestamp() * 1000)
    try:
        log = await linkedin.changelog(start_time=start, count=50, max_pages=50)
    except Exception as exc:
        raise CollectorError(
            "changelog_acquisition_failed",
            source_coverage=_partial_source_coverage(
                snapshots, None, now=datetime.now(UTC)
            ),
        ) from exc
    if not isinstance(log, Mapping):
        raise CollectorError(
            "changelog_invalid",
            source_coverage=_partial_source_coverage(
                snapshots, None, now=datetime.now(UTC)
            ),
        )
    changelog = {
        **log,
        "attempted_at": requested_at.isoformat(),
        "collected_at": datetime.now(UTC).isoformat(),
        "requested_at": requested_at.isoformat(),
        "requested_start_time": start,
        "source_result": "success",
        "provider_generated_at": None,
        "upstream_freshness": PROVIDER_GENERATION_FRESHNESS,
    }
    return CollectorSources(
        snapshots["INVITATIONS"],
        snapshots["CONNECTIONS"],
        snapshots["INBOX"],
        changelog,
        member,
    )


acquire_actual_action_sources = acquire_collector_sources


def _validate_account_inputs(
    account_profile_url: Any, account_member_urn: Any
) -> None:
    """Require one canonical profile URL and one exact member URN before provider I/O."""
    if (
        not isinstance(account_profile_url, str)
        or normalize_profile_url(account_profile_url) != account_profile_url
        or not isinstance(account_member_urn, str)
        or _MEMBER_URN_RE.fullmatch(account_member_urn) is None
    ):
        raise CollectorError("account_invalid")


def _validate_inbox_account_binding(
    rows: Sequence[Mapping[str, Any]], account_profile_url: str
) -> None:
    """Bind identified INBOX participants to the account; leave anonymous rows scoped."""
    for row in rows:
        if not isinstance(row, Mapping):
            raise CollectorError("inbox_account_binding_invalid")
        sender = normalize_profile_url(row.get("SENDER PROFILE URL"))
        recipients_raw = row.get("RECIPIENT PROFILE URLS")
        if isinstance(recipients_raw, str):
            recipients_raw = [recipients_raw]
        recipients = (
            [normalize_profile_url(item) for item in recipients_raw]
            if isinstance(recipients_raw, list)
            else []
        )
        identified = {item for item in (sender, *recipients) if item is not None}
        if not identified:
            continue
        if account_profile_url in identified:
            continue
        malformed = (
            sender is None
            or not isinstance(recipients_raw, list)
            or not recipients
            or any(item is None for item in recipients)
        )
        if malformed:
            raise CollectorError("inbox_account_binding_invalid")
        raise CollectorError("account_identity_mismatch")


def _validate_sources(
    sources: CollectorSources,
    *,
    account_profile_url: str,
    account_member_urn: str,
    now: datetime,
) -> tuple[
    list[Mapping[str, Any]],
    list[Mapping[str, Any]],
    DmEvidence,
    str,
    datetime,
    datetime,
]:
    """Reject global identity, transport, and coverage gaps before looking up prospects."""
    if not isinstance(sources, CollectorSources) or any(
        not isinstance(part, Mapping)
        for part in (
            sources.invitations,
            sources.connections,
            sources.inbox,
            sources.changelog,
        )
    ):
        raise CollectorError("sources_invalid")
    if (
        not isinstance(sources.authorization_member_urn, str)
        or _MEMBER_URN_RE.fullmatch(sources.authorization_member_urn) is None
    ):
        raise CollectorError("account_authorization_invalid")
    if sources.authorization_member_urn != account_member_urn:
        raise CollectorError("account_identity_mismatch")
    try:
        invitations = _validate_provider_snapshot(sources.invitations, "INVITATIONS")
        connections = _validate_provider_snapshot(sources.connections, "CONNECTIONS")
        inbox_rows = _validate_provider_snapshot(sources.inbox, "INBOX")
    except (ShortlistInputError, TypeError, ValueError) as exc:
        raise CollectorError("source_snapshot_invalid") from exc
    for domain, snapshot in (
        ("INVITATIONS", sources.invitations),
        ("CONNECTIONS", sources.connections),
        ("INBOX", sources.inbox),
    ):
        if snapshot.get("domain") != domain:
            raise CollectorError("source_snapshot_invalid")
    _validate_inbox_account_binding(inbox_rows, account_profile_url)
    invitation_time = _fresh(sources.invitations.get("completed_at"), now)
    connection_time = _fresh(sources.connections.get("completed_at"), now)
    _fresh(sources.inbox.get("completed_at"), now)
    changelog_time = _fresh(sources.changelog.get("collected_at"), now)
    requested_at = _fresh(sources.changelog.get("requested_at"), now)
    requested_start = sources.changelog.get("requested_start_time")
    if (
        requested_at > changelog_time
        or type(requested_start) is not int
        or requested_start
        != int((requested_at - CHANGELOG_WINDOW).timestamp() * 1000)
    ):
        raise CollectorError("changelog_scope_invalid")
    if not _changelog_shape_valid(sources.changelog):
        raise CollectorError("changelog_scope_invalid")
    try:
        evidence = classify_dm_evidence(
            sources.inbox,
            sources.changelog,
            account_profile_url=account_profile_url,
            account_member_urn=account_member_urn,
            now=now,
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise CollectorError("dm_evidence_invalid") from exc
    if evidence.coverage_reasons:
        raise CollectorError("source_coverage_incomplete")
    digest = _digest({"inbox": sources.inbox, "changelog": sources.changelog})
    return (
        invitations,
        connections,
        evidence,
        digest,
        invitation_time,
        connection_time,
    )


def plan_verified_dm_events(
    evidence: DmEvidence,
    prospects_by_key: Mapping[str, str],
    *,
    account_member_urn: str,
    source_digest: str,
    acquired_at: datetime,
    inbox: Mapping[str, Any],
    changelog: Mapping[str, Any],
) -> DmSyncPlan:
    """Convert only classifier-proven positive DMs to stable directional events."""
    if not isinstance(evidence, DmEvidence) or evidence.coverage_reasons:
        raise CollectorError("dm_evidence_invalid")
    if (
        not isinstance(account_member_urn, str)
        or _MEMBER_URN_RE.fullmatch(account_member_urn) is None
    ):
        raise CollectorError("account_invalid")
    if (
        not isinstance(source_digest, str)
        or len(source_digest) != 64
        or acquired_at.tzinfo is None
        or acquired_at.utcoffset() is None
    ):
        raise CollectorError("source_digest_invalid")
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    unmatched = 0
    for message in evidence.verified:
        prospect_id = prospects_by_key.get(message.profile_url)
        if prospect_id is None:
            unmatched += 1
            continue
        if (
            message.direction not in {"outbound", "inbound"}
            or not message.activity_id
            or message.read_state != "unknown"
        ):
            raise CollectorError("dm_evidence_invalid")
        identity = _digest([account_member_urn, message.activity_id])
        key = f"verified-dm-v1:{identity}"
        if key in seen:
            raise CollectorError("dm_identity_duplicate")
        seen.add(key)
        source_inbox = _matched_source(inbox, "rows", message.inbox_ref, "inbox.rows")
        source_event = _matched_source(
            changelog, "events", message.changelog_ref, "changelog.events"
        )
        if (
            source_event.get("activityId") != message.activity_id
            or source_event.get("resourceName") != "messages"
        ):
            raise CollectorError("dm_source_pointer_invalid")
        events.append(
            {
                "prospect_id": prospect_id,
                "source": "LINKEDIN_MDP",
                "event_type": (
                    "LINKEDIN_MESSAGE_OUTBOUND"
                    if message.direction == "outbound"
                    else "LINKEDIN_MESSAGE_INBOUND"
                ),
                "external_key": key,
                "occurred_at": message.occurred_at.astimezone(UTC).isoformat(),
                "payload": {
                    "timestamp_semantics": "actual",
                    "message_kind": "dm",
                    "read_state": "unknown",
                    "canonical_profile_url": message.profile_url,
                    "thread": message.thread,
                    "activity_id": message.activity_id,
                    "inbox_source_ref": message.inbox_ref,
                    "changelog_source_ref": message.changelog_ref,
                    "source_artifact_digest": source_digest,
                    "source_acquired_at": acquired_at.astimezone(UTC).isoformat(),
                    "classifier_version": CLASSIFIER_VERSION,
                    "source_evidence": {
                        "inbox": source_inbox,
                        "changelog": source_event,
                    },
                },
            }
        )
        if message.direction == "inbound":
            try:
                decision_event = build_reply_decision_event(
                    account_member_urn=account_member_urn,
                    prospect_id=prospect_id,
                    profile_url=message.profile_url,
                    thread=message.thread,
                    activity_id=message.activity_id,
                    text=message.content,
                    occurred_at=message.occurred_at,
                    inbox_source_ref=message.inbox_ref,
                    changelog_source_ref=message.changelog_ref,
                    source_digest=source_digest,
                    source_acquired_at=acquired_at,
                    source_inbox=source_inbox,
                    source_changelog=source_event,
                )
            except TerminalReplyError as exc:
                raise CollectorError("reply_decision_invalid") from exc
            if decision_event is not None:
                if decision_event["external_key"] in seen:
                    raise CollectorError("dm_identity_duplicate")
                seen.add(decision_event["external_key"])
                events.append(decision_event)
    return DmSyncPlan(tuple(events), unmatched)


async def collect_linkedin(
    linkedin: Any,
    supabase: Any,
    *,
    account_profile_url: str,
    account_member_urn: str,
    apply: bool = False,
    sources: CollectorSources | None = None,
) -> CollectorSummary:
    """Acquire, validate, plan, and optionally apply one all-domain collection."""
    if type(apply) is not bool:
        raise CollectorError("apply_flag_invalid")
    _validate_account_inputs(account_profile_url, account_member_urn)
    if sources is None:
        if linkedin is None:
            raise CollectorError("collector_client_missing")
        try:
            sources = await acquire_collector_sources(linkedin)
        except CollectorError:
            raise
        except Exception as exc:
            raise CollectorError(
                "source_acquisition_failed",
                source_coverage=build_unknown_source_coverage(),
            ) from exc
    now = datetime.now(UTC)
    try:
        invitations, connections, evidence, digest, invitation_time, connection_time = (
            _validate_sources(
                sources,
                account_profile_url=account_profile_url,
                account_member_urn=account_member_urn,
                now=now,
            )
        )
        for row in connections:
            connected_on = row.get("Connected On")
            if not isinstance(connected_on, str):
                continue
            try:
                connected_date = date.fromisoformat(connected_on.strip())
            except ValueError:
                continue
            if connected_date > connection_time.date():
                raise CollectorError("connection_date_future")
        coverage = build_source_coverage(sources, now=now, binding="verified")
        if any(
            entry.get("freshness") != "usable"
            or entry.get("coverage") != "complete"
            for entry in coverage["domains"].values()
        ):
            raise CollectorError("source_coverage_incomplete")
    except CollectorError as exc:
        if exc.source_coverage is None:
            raise CollectorError(
                exc.code,
                source_coverage=build_source_coverage(
                    sources, now=now, binding="unverified"
                ),
            ) from exc
        raise
    if supabase is None:
        raise CollectorError(
            "prospect_index_unavailable", source_coverage=coverage
        )
    try:
        prospects = await supabase.prospect_ids_by_linkedin_key()
    except Exception as exc:
        raise CollectorError(
            "prospect_index_unavailable", source_coverage=coverage
        ) from exc
    if not isinstance(prospects, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in prospects.items()
    ):
        raise CollectorError("prospect_index_invalid", source_coverage=coverage)
    try:
        invitation_plan = plan_invitation_events(
            invitations, prospects, observed_at=invitation_time
        )
        connection_plan = plan_connection_events(
            connections, prospects, observed_at=connection_time
        )
        dm_plan = plan_verified_dm_events(
            evidence,
            prospects,
            account_member_urn=account_member_urn,
            source_digest=digest,
            acquired_at=_fresh(sources.changelog.get("collected_at"), now),
            inbox=sources.inbox,
            changelog=sources.changelog,
        )
        events = [
            *invitation_plan.events,
            *connection_plan.events,
            *dm_plan.events,
        ]
        identities = [(item["source"], item["external_key"]) for item in events]
        if len(identities) != len(set(identities)):
            raise CollectorError("event_identity_duplicate")
        planned_by_type = dict(
            sorted(Counter(item["event_type"] for item in events).items())
        )
    except CollectorError as exc:
        if exc.source_coverage is None:
            raise CollectorError(
                exc.code, source_coverage=coverage
            ) from exc
        raise
    if not apply:
        return CollectorSummary(
            "dry_run",
            planned_by_type,
            len(events),
            None,
            None,
            len(evidence.uncertain),
            dm_plan.unmatched,
            coverage,
        )
    try:
        inserted = (
            await supabase.insert_events_ignore_duplicates(events) if events else 0
        )
    except Exception as exc:
        raise CollectorError(
            "persistence_outcome_unknown", source_coverage=coverage
        ) from exc
    if type(inserted) is not int or not 0 <= inserted <= len(events):
        raise CollectorError(
            "persistence_outcome_unknown", source_coverage=coverage
        )
    return CollectorSummary(
        "applied",
        planned_by_type,
        len(events),
        inserted,
        len(events) - inserted,
        len(evidence.uncertain),
        dm_plan.unmatched,
        coverage,
    )


sync_actual_actions = collect_linkedin
