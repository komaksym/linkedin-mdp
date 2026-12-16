"""Classify deterministic terminal LinkedIn replies and build auditable stop facts."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

REPLY_CLASSIFIER_VERSION = "terminal-reply-v1"
TERMINAL_STOP_EVENT_TYPE = "LINKEDIN_TERMINAL_REPLY_STOP"
MANUAL_REVIEW_EVENT_TYPE = "LINKEDIN_REPLY_MANUAL_REVIEW"
STOP_OVERRIDE_EVENT_TYPE = "LINKEDIN_TERMINAL_REPLY_STOP_OVERRIDDEN"
OVERRIDE_SOURCE = "MANUAL_OVERRIDE"
TERMINAL_STOP_KEY_PREFIX = "terminal-reply-stop-v1:"
MANUAL_REVIEW_KEY_PREFIX = "reply-manual-review-v1:"
STOP_OVERRIDE_KEY_PREFIX = "terminal-reply-stop-override-v1:"


class TerminalReplyError(ValueError):
    """Carry a fixed diagnostic code without exposing private reply text."""

    def __init__(self, code: str) -> None:
        """Store only a stable, private-data-free failure code."""
        self.code = code
        super().__init__(code)


class ReplyClassification(str, Enum):
    """Name every deterministic reply classification."""

    OPT_OUT = "opt_out"
    NOT_INTERESTED = "not_interested"
    WRONG_PERSON = "wrong_person"
    AMBIGUOUS = "ambiguous"
    NON_TERMINAL = "non_terminal"


class ReplyDisposition(str, Enum):
    """Name the workflow action resulting from a reply classification."""

    STOP_PERSON = "stop_person"
    MANUAL_REVIEW = "manual_review"
    CONTINUE = "continue"


class StopScope(str, Enum):
    """Name the only supported terminal stop scope; wrong-person stops stay person-only."""

    PERSON = "person"


@dataclass(frozen=True)
class ReplyDecision:
    """Hold one typed classification result without mutating or sending anything."""

    classification: ReplyClassification
    reason: str
    disposition: ReplyDisposition
    stop_scope: StopScope | None


@dataclass(frozen=True)
class ReplyStopOverride:
    """Hold an explicit manual override for one terminal reply decision."""

    profile_url: str
    activity_id: str
    reason: str
    overridden_at: datetime


@dataclass(frozen=True)
class ReplyDecisionFact:
    """Hold the complete persisted audit shape for one stop or manual-review decision."""

    event_type: str
    external_key: str
    prospect_id: str
    occurred_at: datetime
    decision: ReplyDisposition
    classification: ReplyClassification
    reason: str
    stop_scope: StopScope | None
    original_reply_text: str
    reply_occurred_at: datetime
    canonical_profile_url: str
    thread: str
    activity_id: str
    inbox_source_ref: str
    changelog_source_ref: str
    source_artifact_digest: str
    source_acquired_at: datetime
    source_inbox: Mapping[str, Any]
    source_changelog: Mapping[str, Any]
    classifier_version: str = REPLY_CLASSIFIER_VERSION

    def to_event(self) -> dict[str, Any]:
        """Render the exact duplicate-safe event row persisted in public.events."""
        return {
            "prospect_id": self.prospect_id,
            "source": "LINKEDIN_MDP",
            "event_type": self.event_type,
            "external_key": self.external_key,
            "occurred_at": self.occurred_at.isoformat(),
            "payload": {
                "decision": self.decision.value,
                "classification": self.classification.value,
                "reason": self.reason,
                "stop_scope": self.stop_scope.value if self.stop_scope is not None else None,
                "original_reply_text": self.original_reply_text,
                "reply_occurred_at": self.reply_occurred_at.isoformat(),
                "timestamp_semantics": "actual",
                "direction": "inbound",
                "canonical_profile_url": self.canonical_profile_url,
                "thread": self.thread,
                "activity_id": self.activity_id,
                "inbox_source_ref": self.inbox_source_ref,
                "changelog_source_ref": self.changelog_source_ref,
                "source_artifact_digest": self.source_artifact_digest,
                "source_acquired_at": self.source_acquired_at.isoformat(),
                "classifier_version": self.classifier_version,
                "source_evidence": {
                    "inbox": dict(self.source_inbox),
                    "changelog": dict(self.source_changelog),
                },
            },
        }


_APOSTROPHES = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201b": "'",
    "\u02bc": "'",
    "\u2032": "'",
})
_LEAD = r"^(?:(?:hi|hello|hey)(?:\s+[a-z0-9]+)?\s+)?(?:(?:please|thanks?|thank\s+you|sorry|no)\s+)*"
_TRAIL = r"(?:\s+(?:please|thanks?|thank\s+you|sorry))*$"
_I_THINK = r"(?:i\s+think\s+)?"


def _normalize_text(text: str) -> str:
    """Normalize case, Unicode, apostrophes, and punctuation for exact rule matching."""
    normalized = unicodedata.normalize("NFKC", text).translate(_APOSTROPHES).casefold()
    normalized = re.sub(r"[^\w']+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip(" '")
    return normalized


def _rule(core: str) -> re.Pattern[str]:
    """Compile one whole-message deterministic terminal rule."""
    return re.compile(_LEAD + core + _TRAIL)


_TERMINAL_RULES: tuple[tuple[ReplyClassification, str, re.Pattern[str]], ...] = (
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_unsubscribe",
        _rule(r"(?:i\s+(?:want|would\s+like|need)\s+to\s+)?unsubscribe(?:\s+(?:me|us))?(?:\s+from\s+.+)?"),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_remove_me",
        _rule(r"(?:remove|take)\s+(?:me|us)(?:\s+(?:off(?:\s+.+)?|out(?:\s+.+)?|from\s+.+))?"),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_do_not_contact",
        _rule(
            r"(?:do\s+not|don't|dont)\s+(?:contact|message|email|dm|text|reach\s+out(?:\s+to)?)"
            r"(?:\s+(?:me|us))?(?:\s+(?:again|anymore|any\s+more|at\s+all))?"
        ),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_stop_contact",
        _rule(
            r"stop\s+(?:(?:contacting|messaging|emailing|texting|dm(?:ing)?|reaching\s+out(?:\s+to)?)\s+(?:me|us)?"
            r"|sending\s+(?:me|us)\s+(?:messages?|dms?|emails?|anything)"
            r"|sending\s+(?:messages?|dms?|emails?|anything)(?:\s+to\s+(?:me|us))?)"
            r"(?:\s+(?:again|anymore|any\s+more|at\s+all))?"
        ),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_leave_alone",
        _rule(r"leave\s+(?:me|us)\s+alone"),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_opt_out",
        _rule(r"(?:(?:i\s+(?:want|would\s+like|need)\s+to\s+)?opt\s+(?:(?:me|us)\s+)?out)(?:\s+of\s+.+)?"),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_no_more_contact",
        _rule(
            r"(?:no\s+more|(?:do\s+not|don't|dont)\s+send(?:\s+(?:me|us))?)"
            r"\s+(?:messages?|dms?|emails?|contact|anything)(?:\s+(?:again|anymore|any\s+more))?"
        ),
    ),
    (
        ReplyClassification.OPT_OUT,
        "explicit_opt_out_no_more_contact",
        _rule(
            r"(?:do\s+not|don't|dont)\s+send\s+(?:me|us)(?:\s+(?:any\s+more|anymore|more|again))?"
            r"(?:\s+(?:messages?|dms?|emails?|anything))?"
        ),
    ),
    (
        ReplyClassification.WRONG_PERSON,
        "explicit_wrong_person",
        _rule(
            _I_THINK
            + r"(?:you(?:'ve|\s+have|\s+have\s+got|\s+got)?\s+)?"
            + r"(?:got\s+|contacted\s+|messaged\s+|reached\s+)?(?:the\s+)?wrong\s+(?:person|contact|profile)"
        ),
    ),
    (
        ReplyClassification.WRONG_PERSON,
        "explicit_wrong_person",
        _rule(_I_THINK + r"(?:this|it)\s+is\s+(?:the\s+)?wrong\s+(?:person|contact|profile)"),
    ),
    (
        ReplyClassification.WRONG_PERSON,
        "explicit_wrong_person",
        _rule(
            _I_THINK
            + r"(?:(?:i(?:'m|m|\s+am)?)\s+)?not\s+(?:the\s+)?(?:right|correct|intended)\s+person"
        ),
    ),
    (
        ReplyClassification.WRONG_PERSON,
        "explicit_wrong_person",
        _rule(
            _I_THINK
            + r"(?:this|it)\s+(?:isn't|is\s+not)\s+(?:the\s+)?(?:right|correct|intended)\s+person"
        ),
    ),
    (
        ReplyClassification.WRONG_PERSON,
        "explicit_wrong_person",
        _rule(
            _I_THINK
            + r"(?:you(?:'re|\s+are)?\s+)?looking\s+for\s+(?:someone|somebody)\s+else"
        ),
    ),
    (
        ReplyClassification.NOT_INTERESTED,
        "explicit_not_interested",
        _rule(
            r"(?:(?:i(?:'m|m|\s+am)?|we(?:'re|re|\s+are)?)\s+)?(?:not|not\s+really)\s+interested"
            r"(?:\s+in\s+.+)?(?:\s+(?:anymore|any\s+more))?"
        ),
    ),
    (
        ReplyClassification.NOT_INTERESTED,
        "explicit_no_interest",
        _rule(r"(?:(?:i\s+have\s+|i've\s+got\s+)?no\s+interest)(?:\s+in\s+.+)?"),
    ),
    (
        ReplyClassification.NOT_INTERESTED,
        "explicit_no_thanks",
        _rule(r"no\s+thank(?:s|\s+you)"),
    ),
)

_POTENTIAL_SIGNAL = re.compile(
    r"\b(?:"
    r"unsubscribe|"
    r"remove\s+(?:me|us)|"
    r"do\s+not\s+contact|"
    r"don't\s+contact|"
    r"dont\s+contact|"
    r"contact(?:ing)?\s+(?:me|us)|"
    r"stop\s+(?:contacting|messaging|emailing|texting|dm(?:ing)?|sending)|"
    r"leave\s+(?:me|us)\s+alone|"
    r"opt\s+(?:(?:me|us)\s+)?out|"
    r"no\s+more\s+(?:messages?|dms?|emails?|contact)|"
    r"not\s+(?:really\s+)?interested|"
    r"no\s+interest|"
    r"wrong\s+(?:person|contact|profile)|"
    r"not\s+(?:the\s+)?(?:right|correct|intended)\s+person|"
    r"looking\s+for\s+(?:someone|somebody)\s+else|"
    r"no\s+thanks?|"
    r"no\s+thank\s+you"
    r")\b"
)
_AMBIGUOUS_HEDGE = re.compile(
    r"\b(?:"
    r"maybe|perhaps|possibly|might|could\s+be|not\s+sure|unsure|i\s+guess|sort\s+of|kind\s+of|"
    r"but|however|though|later|right\s+now|at\s+the\s+moment|at\s+this\s+time|for\s+now|"
    r"currently|unless|if\s+you"
    r")\b"
)


_TERMINAL_PRIORITY = {
    ReplyClassification.OPT_OUT: 0,
    ReplyClassification.WRONG_PERSON: 1,
    ReplyClassification.NOT_INTERESTED: 2,
}


def _terminal_decision(normalized: str) -> ReplyDecision | None:
    """Match one normalized whole message against explicit terminal rules."""
    for classification, reason, pattern in _TERMINAL_RULES:
        if pattern.fullmatch(normalized) is not None:
            return ReplyDecision(
                classification,
                reason,
                ReplyDisposition.STOP_PERSON,
                StopScope.PERSON,
            )
    return None


def classify_reply_text(text: Any) -> ReplyDecision:
    """Return a conservative deterministic classification with no I/O or side effects."""
    if not isinstance(text, str):
        raise TerminalReplyError("reply_text_invalid")
    normalized = _normalize_text(text)
    question = "?" in text
    signal = bool(normalized and _POTENTIAL_SIGNAL.search(normalized))
    if question and signal:
        return ReplyDecision(
            ReplyClassification.AMBIGUOUS,
            "ambiguous_question_or_unclear_terminal_signal",
            ReplyDisposition.MANUAL_REVIEW,
            None,
        )
    if signal and _AMBIGUOUS_HEDGE.search(normalized) is not None:
        return ReplyDecision(
            ReplyClassification.AMBIGUOUS,
            "ambiguous_hedged_or_mixed_terminal_signal",
            ReplyDisposition.MANUAL_REVIEW,
            None,
        )
    if not question:
        decision = _terminal_decision(normalized)
        if decision is not None:
            return decision
        clauses = [part for part in (_normalize_text(value) for value in re.split(r"[.!?;,\n]+", text)) if part]
        if len(clauses) > 1:
            clause_decisions = [_terminal_decision(part) for part in clauses]
            if all(item is not None for item in clause_decisions):
                matched = [item for item in clause_decisions if item is not None]
                return min(
                    enumerate(matched),
                    key=lambda pair: (_TERMINAL_PRIORITY[pair[1].classification], pair[0]),
                )[1]
    if signal:
        return ReplyDecision(
            ReplyClassification.AMBIGUOUS,
            "ambiguous_unclear_or_mixed_terminal_signal",
            ReplyDisposition.MANUAL_REVIEW,
            None,
        )
    return ReplyDecision(
        ReplyClassification.NON_TERMINAL,
        "no_terminal_signal",
        ReplyDisposition.CONTINUE,
        None,
    )


def _digest(value: Any) -> str:
    """Hash canonical JSON and fail closed on values that cannot be serialized safely."""
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise TerminalReplyError("reply_identity_invalid") from exc
    return hashlib.sha256(encoded).hexdigest()


def _aware_time(value: Any, code: str) -> datetime:
    """Require an explicitly timezone-aware datetime at the persisted fact boundary."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise TerminalReplyError(code)
    return value.astimezone(UTC)


def _required_text(value: Any, code: str) -> str:
    """Require one nonempty string field without copying it into errors."""
    if not isinstance(value, str) or not value.strip():
        raise TerminalReplyError(code)
    return value


def _validate_identity(
    *,
    account_member_urn: str,
    prospect_id: str,
    profile_url: str,
    thread: str,
    activity_id: str,
    inbox_source_ref: str,
    changelog_source_ref: str,
    source_digest: str,
) -> None:
    """Validate all bindings that make a persisted decision traceable."""
    if (
        not isinstance(account_member_urn, str)
        or not account_member_urn.startswith("urn:li:person:")
        or not account_member_urn.removeprefix("urn:li:person:")
    ):
        raise TerminalReplyError("account_invalid")
    for value, code in (
        (prospect_id, "prospect_invalid"),
        (profile_url, "profile_invalid"),
        (thread, "thread_invalid"),
        (activity_id, "activity_invalid"),
        (inbox_source_ref, "inbox_source_ref_invalid"),
        (changelog_source_ref, "changelog_source_ref_invalid"),
    ):
        _required_text(value, code)
    if not isinstance(source_digest, str) or re.fullmatch(r"[0-9a-f]{64}", source_digest) is None:
        raise TerminalReplyError("source_digest_invalid")


def build_reply_decision_event(
    *,
    account_member_urn: str,
    prospect_id: str,
    profile_url: str,
    thread: str,
    activity_id: str,
    text: str,
    occurred_at: datetime,
    inbox_source_ref: str,
    changelog_source_ref: str,
    source_digest: str,
    source_acquired_at: datetime,
    source_inbox: Mapping[str, Any],
    source_changelog: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build one auditable persisted stop or manual-review fact, or None to continue."""
    _validate_identity(
        account_member_urn=account_member_urn,
        prospect_id=prospect_id,
        profile_url=profile_url,
        thread=thread,
        activity_id=activity_id,
        inbox_source_ref=inbox_source_ref,
        changelog_source_ref=changelog_source_ref,
        source_digest=source_digest,
    )
    decision = classify_reply_text(text)
    if decision.disposition is ReplyDisposition.CONTINUE:
        return None
    occurred = _aware_time(occurred_at, "reply_timestamp_invalid")
    acquired = _aware_time(source_acquired_at, "source_acquired_at_invalid")
    if not isinstance(source_inbox, Mapping) or not isinstance(source_changelog, Mapping):
        raise TerminalReplyError("source_evidence_invalid")
    identity = _digest([account_member_urn, activity_id])
    if decision.disposition is ReplyDisposition.STOP_PERSON:
        event_type = TERMINAL_STOP_EVENT_TYPE
        external_key = TERMINAL_STOP_KEY_PREFIX + identity
    else:
        event_type = MANUAL_REVIEW_EVENT_TYPE
        external_key = MANUAL_REVIEW_KEY_PREFIX + identity
    fact = ReplyDecisionFact(
        event_type=event_type,
        external_key=external_key,
        prospect_id=prospect_id,
        occurred_at=occurred,
        decision=decision.disposition,
        classification=decision.classification,
        reason=decision.reason,
        stop_scope=decision.stop_scope,
        original_reply_text=text,
        reply_occurred_at=occurred,
        canonical_profile_url=profile_url,
        thread=thread,
        activity_id=activity_id,
        inbox_source_ref=inbox_source_ref,
        changelog_source_ref=changelog_source_ref,
        source_artifact_digest=source_digest,
        source_acquired_at=acquired,
        source_inbox=source_inbox,
        source_changelog=source_changelog,
    )
    return fact.to_event()


def overridden_stop_keys(events: Sequence[Mapping[str, Any]]) -> set[str]:
    """Collect exact stop external keys that carry a persisted manual override."""
    keys: set[str] = set()
    for row in events:
        if not isinstance(row, Mapping) or row.get("event_type") != STOP_OVERRIDE_EVENT_TYPE:
            continue
        payload = row.get("payload")
        if not isinstance(payload, Mapping):
            continue
        key = payload.get("stop_external_key")
        if isinstance(key, str) and key.strip():
            keys.add(key)
    return keys


def active_terminal_stop(row: Mapping[str, Any], overridden_keys: set[str] | frozenset[str]) -> bool:
    """Return whether one event row is an active person-scoped terminal stop."""
    if not isinstance(row, Mapping) or row.get("event_type") != TERMINAL_STOP_EVENT_TYPE:
        return False
    payload = row.get("payload")
    scope = payload.get("stop_scope") if isinstance(payload, Mapping) else None
    if scope not in (None, StopScope.PERSON.value):
        return False
    external_key = row.get("external_key")
    return not (isinstance(external_key, str) and external_key in overridden_keys)


def plan_reply_stop_override_event(
    *,
    stop_event: Mapping[str, Any],
    reason: str,
    actor: str,
    overridden_at: datetime,
) -> dict[str, Any]:
    """Build one idempotent manual override event for an exact persisted stop fact."""
    if not isinstance(stop_event, Mapping) or stop_event.get("event_type") != TERMINAL_STOP_EVENT_TYPE:
        raise TerminalReplyError("reply_stop_event_invalid")
    stop_key = _required_text(stop_event.get("external_key"), "reply_stop_event_invalid")
    stop_source = _required_text(stop_event.get("source"), "reply_stop_event_invalid")
    prospect_id = _required_text(stop_event.get("prospect_id"), "reply_stop_event_invalid")
    payload = stop_event.get("payload")
    if not isinstance(payload, Mapping):
        raise TerminalReplyError("reply_stop_event_invalid")
    if payload.get("stop_scope") not in (None, StopScope.PERSON.value):
        raise TerminalReplyError("reply_stop_event_invalid")
    classification = payload.get("classification")
    if classification not in {
        ReplyClassification.OPT_OUT.value,
        ReplyClassification.NOT_INTERESTED.value,
        ReplyClassification.WRONG_PERSON.value,
    }:
        raise TerminalReplyError("reply_stop_event_invalid")
    override_reason = _required_text(reason, "override_reason_invalid")
    operator = _required_text(actor, "override_actor_invalid")
    moment = _aware_time(overridden_at, "override_timestamp_invalid")
    override_key = STOP_OVERRIDE_KEY_PREFIX + _digest([stop_source, stop_key])
    override_payload = {
        "decision": "override_stop",
        "stop_source": stop_source,
        "stop_external_key": stop_key,
        "stop_scope": payload.get("stop_scope") or StopScope.PERSON.value,
        "canonical_profile_url": payload.get("canonical_profile_url"),
        "thread": payload.get("thread"),
        "activity_id": payload.get("activity_id"),
        "original_classification": classification,
        "original_reason": payload.get("reason"),
        "original_reply_text": payload.get("original_reply_text"),
        "reply_occurred_at": payload.get("reply_occurred_at"),
        "inbox_source_ref": payload.get("inbox_source_ref"),
        "changelog_source_ref": payload.get("changelog_source_ref"),
        "override_reason": override_reason,
        "operator": operator,
        "overridden_at": moment.isoformat(),
        "timestamp_semantics": "actual",
        "source_reference": f"events:{stop_source}:{stop_key}",
    }
    return {
        "prospect_id": prospect_id,
        "source": OVERRIDE_SOURCE,
        "event_type": STOP_OVERRIDE_EVENT_TYPE,
        "external_key": override_key,
        "occurred_at": moment.isoformat(),
        "payload": override_payload,
    }


async def apply_reply_stop_override(
    store: Any,
    stop_event: Mapping[str, Any],
    *,
    reason: str,
    actor: str,
    overridden_at: datetime | None = None,
) -> int:
    """Persist one idempotent manual override through the existing duplicate-safe event insert."""
    moment = overridden_at if overridden_at is not None else datetime.now(UTC)
    event = plan_reply_stop_override_event(
        stop_event=stop_event,
        reason=reason,
        actor=actor,
        overridden_at=moment,
    )
    try:
        inserted = await store.insert_events_ignore_duplicates([event])
    except Exception as exc:
        raise TerminalReplyError("override_persistence_outcome_unknown") from exc
    if type(inserted) is not int or not 0 <= inserted <= 1:
        raise TerminalReplyError("override_persistence_outcome_unknown")
    return inserted
