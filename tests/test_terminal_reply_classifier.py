"""Cover deterministic reply stopping in the classifier, planner, and shortlist."""

from __future__ import annotations

from datetime import timedelta

import pytest
from e2e_invitation_shortlist import (
    PROFILE_A,
    PROFILE_B,
    candidate,
    prospect_row,
    qualification,
    run,
    source_export,
)
from e2e_private_dm_actions import NOW, PEER, activity, inbox_row, policy, report

from linkedin_mdp_mcp.terminal_replies import (
    MANUAL_REVIEW_EVENT_TYPE,
    OVERRIDE_SOURCE,
    STOP_OVERRIDE_EVENT_TYPE,
    TERMINAL_STOP_EVENT_TYPE,
    ReplyClassification,
    ReplyDisposition,
    StopScope,
    classify_reply_text,
)
from scripts.build_private_dm_actions import _markdown


@pytest.mark.parametrize(
    ("text", "classification", "reason"),
    [
        ("unsubscribe", ReplyClassification.OPT_OUT, "explicit_opt_out_unsubscribe"),
        ("Please unsubscribe me from your list.", ReplyClassification.OPT_OUT, "explicit_opt_out_unsubscribe"),
        ("remove me", ReplyClassification.OPT_OUT, "explicit_opt_out_remove_me"),
        ("Please remove me from your contacts", ReplyClassification.OPT_OUT, "explicit_opt_out_remove_me"),
        ("do not contact", ReplyClassification.OPT_OUT, "explicit_opt_out_do_not_contact"),
        ("Do not contact me again!", ReplyClassification.OPT_OUT, "explicit_opt_out_do_not_contact"),
        ("don't contact me", ReplyClassification.OPT_OUT, "explicit_opt_out_do_not_contact"),
        ("stop messaging me", ReplyClassification.OPT_OUT, "explicit_opt_out_stop_contact"),
        ("leave me alone", ReplyClassification.OPT_OUT, "explicit_opt_out_leave_alone"),
        ("opt me out", ReplyClassification.OPT_OUT, "explicit_opt_out_opt_out"),
        ("Not interested, please remove me from your list.", ReplyClassification.OPT_OUT, "explicit_opt_out_remove_me"),
        ("I want to unsubscribe", ReplyClassification.OPT_OUT, "explicit_opt_out_unsubscribe"),
        ("not interested", ReplyClassification.NOT_INTERESTED, "explicit_not_interested"),
        ("I'm not interested.", ReplyClassification.NOT_INTERESTED, "explicit_not_interested"),
        ("Not interested, thanks!", ReplyClassification.NOT_INTERESTED, "explicit_not_interested"),
        ("We are not interested anymore.", ReplyClassification.NOT_INTERESTED, "explicit_not_interested"),
        ("no thanks", ReplyClassification.NOT_INTERESTED, "explicit_no_thanks"),
        ("wrong person", ReplyClassification.WRONG_PERSON, "explicit_wrong_person"),
        ("You have the wrong person", ReplyClassification.WRONG_PERSON, "explicit_wrong_person"),
        ("Sorry, wrong person.", ReplyClassification.WRONG_PERSON, "explicit_wrong_person"),
        ("I'm not the right person", ReplyClassification.WRONG_PERSON, "explicit_wrong_person"),
        ("This isn't the right person", ReplyClassification.WRONG_PERSON, "explicit_wrong_person"),
        ("I think you have the wrong person", ReplyClassification.WRONG_PERSON, "explicit_wrong_person"),
    ],
)
def test_deterministic_terminal_replies_stop_only_the_person(
    text: str,
    classification: ReplyClassification,
    reason: str,
) -> None:
    """Explicit opt-outs, hard negatives, and wrong-person replies share only person scope."""
    decision = classify_reply_text(text)
    assert decision.classification is classification
    assert decision.reason == reason
    assert decision.disposition is ReplyDisposition.STOP_PERSON
    assert decision.stop_scope is StopScope.PERSON


@pytest.mark.parametrize(
    "text",
    [
        "Maybe not interested",
        "Not interested right now?",
        "I'm not sure, remove me later",
        "Not interested, but send me more info",
        "Unsubscribe?",
        "Why are you contacting me?",
        "remove me from the project maybe",
    ],
)
def test_ambiguous_replies_never_infer_terminal_intent(text: str) -> None:
    """Unclear, hedged, mixed, or question replies stay in manual review without a stop."""
    decision = classify_reply_text(text)
    assert decision.classification is ReplyClassification.AMBIGUOUS
    assert decision.disposition is ReplyDisposition.MANUAL_REVIEW
    assert decision.stop_scope is None
    assert decision.reason.startswith("ambiguous_")


@pytest.mark.parametrize(
    "text",
    [
        "Thanks, let's talk next week.",
        "Interested, send more details.",
        "Hello",
        "",
        "Synthetic message",
        "I will call you tomorrow.",
    ],
)
def test_non_terminal_replies_continue_without_a_stop(text: str) -> None:
    """Ordinary and positive replies remain normal manual conversation."""
    decision = classify_reply_text(text)
    assert decision.classification is ReplyClassification.NON_TERMINAL
    assert decision.disposition is ReplyDisposition.CONTINUE
    assert decision.stop_scope is None


def test_classifier_is_pure_and_never_creates_outbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The classifier makes no HTTP or message-send call when classifying a reply."""
    import httpx

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("classifier must not perform network I/O")

    monkeypatch.setattr(httpx.AsyncClient, "request", fail)
    first = classify_reply_text("Please remove me from your list")
    second = classify_reply_text("Please remove me from your list")
    assert first == second
    assert first.disposition is ReplyDisposition.STOP_PERSON


def test_planner_withholds_terminal_reply_with_audit_evidence() -> None:
    """A terminal inbound reply suppresses reply, follow-up, and first-DM recommendations."""
    outbound = inbox_row(hours=73, content="Synthetic intro")
    terminal = inbox_row(inbound=True, hours=1, content="Please remove me from your list")
    result = report(
        [outbound, terminal],
        [activity(outbound), activity(terminal, inbound=True, activity_id="activity-2")],
    )
    assert not result["reply"]
    assert not result["follow_up"]
    assert not result["first_dm"]
    row = result["withheld"][0]
    assert row["reason"] == "terminal_reply_opt_out"
    assert row["reply_classification"] == "opt_out"
    assert row["reply_reason"] == "explicit_opt_out_remove_me"
    assert row["reply_disposition"] == "stop_person"
    assert row["stop_scope"] == "person"
    assert row["message"] == "Please remove me from your list"
    assert row["source_refs"] == ["inbox.rows[1]", "changelog.events[1]"]
    assert row["activity_id"] == "call-activity-2"
    assert row["read_state"] == "unknown"
    markdown = _markdown(result)
    assert "Reply classification: opt_out (explicit_opt_out_remove_me)" in markdown
    assert "Reply disposition: stop_person | Stop scope: person" in markdown
    assert "Source activity: call-activity-2" in markdown


@pytest.mark.parametrize(
    ("text", "classification"),
    [("not interested", "not_interested"), ("You have the wrong person", "wrong_person")],
)
def test_planner_treats_hard_negatives_and_wrong_person_as_terminal(text: str, classification: str) -> None:
    """Every deterministic terminal class stops the person in the private plan."""
    outbound = inbox_row(hours=73, content="Synthetic intro")
    terminal = inbox_row(inbound=True, hours=1, content=text)
    result = report(
        [outbound, terminal],
        [activity(outbound), activity(terminal, inbound=True, activity_id="activity-2")],
    )
    assert not result["reply"] and not result["follow_up"] and not result["first_dm"]
    assert result["withheld"][0]["reason"] == f"terminal_reply_{classification}"
    assert result["withheld"][0]["reply_classification"] == classification
    assert result["withheld"][0]["stop_scope"] == "person"


def test_planner_keeps_ambiguous_reply_in_manual_reply_queue() -> None:
    """An unclear reply is never treated as a stop and remains manual work."""
    outbound = inbox_row(hours=73, content="Synthetic intro")
    ambiguous = inbox_row(inbound=True, hours=1, content="Maybe remove me later, not sure")
    result = report(
        [outbound, ambiguous],
        [activity(outbound), activity(ambiguous, inbound=True, activity_id="activity-2")],
    )
    assert len(result["reply"]) == 1
    assert result["reply"][0]["action"] == "Owner writes reply"
    assert result["reply"][0]["message"] == "Maybe remove me later, not sure"
    assert not any(str(row.get("reason", "")).startswith("terminal_reply_") for row in result["withheld"])


def test_planner_manual_override_recovers_misclassified_terminal_reply() -> None:
    """A structured owner override for one exact message restores the manual reply action."""
    outbound = inbox_row(hours=73, content="Synthetic intro")
    terminal = inbox_row(inbound=True, hours=1, content="Please remove me from your list")
    events = [activity(outbound), activity(terminal, inbound=True, activity_id="activity-2")]
    override_policy = policy()
    override_policy["reply_stop_overrides"] = [{
        "profile_url": PEER,
        "activity_id": "call-activity-2",
        "reason": "Owner confirmed this was a forwarding request, not an opt-out",
        "overridden_at": (NOW - timedelta(minutes=1)).isoformat(),
    }]
    result = report([outbound, terminal], events, policy_data=override_policy)
    assert len(result["reply"]) == 1
    assert result["reply"][0]["action"] == "Owner writes reply"
    assert not any(str(row.get("reason", "")).startswith("terminal_reply_") for row in result["withheld"])


def test_planner_override_only_clears_its_exact_stop_decision() -> None:
    """A second unoverridden terminal reply still stops the person."""
    outbound = inbox_row(hours=73, content="Synthetic intro")
    first = inbox_row(inbound=True, hours=2, content="Please remove me from your list")
    second = inbox_row(inbound=True, hours=1, content="Do not contact me again")
    events = [
        activity(outbound),
        activity(first, inbound=True, activity_id="activity-2"),
        activity(second, inbound=True, activity_id="activity-3"),
    ]
    override_policy = policy()
    override_policy["reply_stop_overrides"] = [{
        "profile_url": PEER,
        "activity_id": "call-activity-2",
        "reason": "Owner reviewed the earlier message",
        "overridden_at": (NOW - timedelta(minutes=1)).isoformat(),
    }]
    result = report([outbound, first, second], events, policy_data=override_policy)
    assert not result["reply"]
    assert result["withheld"][0]["reason"] == "terminal_reply_opt_out"
    assert result["withheld"][0]["activity_id"] == "call-activity-3"


def _wrong_person_stop_event() -> dict[str, object]:
    """Build one synthetic persisted wrong-person stop event for prospect A."""
    return {
        "id": "event-stop-a",
        "prospect_id": "tracked-a",
        "source": "LINKEDIN_MDP",
        "event_type": TERMINAL_STOP_EVENT_TYPE,
        "external_key": "terminal-reply-stop-v1:synthetic-a",
        "occurred_at": NOW.isoformat(),
        "payload": {
            "decision": "stop_person",
            "classification": "wrong_person",
            "reason": "explicit_wrong_person",
            "stop_scope": "person",
            "original_reply_text": "wrong person",
            "canonical_profile_url": PROFILE_A,
        },
    }


def _override_event() -> dict[str, object]:
    """Build one synthetic persisted manual override for the wrong-person stop."""
    return {
        "id": "event-override-a",
        "prospect_id": "tracked-a",
        "source": OVERRIDE_SOURCE,
        "event_type": STOP_OVERRIDE_EVENT_TYPE,
        "external_key": "terminal-reply-stop-override-v1:synthetic-a",
        "occurred_at": NOW.isoformat(),
        "payload": {
            "decision": "override_stop",
            "stop_external_key": "terminal-reply-stop-v1:synthetic-a",
            "classification": "wrong_person",
            "reason": "owner_manual_override",
        },
    }


def test_wrong_person_stop_keeps_company_eligible_for_another_contact() -> None:
    """A person-scoped wrong-person stop excludes only that contact at the company."""
    source = source_export(
        prospects=[prospect_row(PROFILE_A, "tracked-a"), prospect_row(PROFILE_B, "tracked-b")],
        events=[_wrong_person_stop_event()],
    )
    data = qualification(candidates=[candidate(PROFILE_A), candidate(PROFILE_B)])
    result = run(source, data)
    assert [row["profile_url"] for row in result["invitations"]] == [PROFILE_B]
    assert result["excluded_counts"]["suppressed"] == 1
    assert PROFILE_B in {row["profile_url"] for row in result["invitations"]}


def test_persisted_manual_override_restores_shortlist_eligibility() -> None:
    """An exact override event for the stop key restores the person's eligibility."""
    source = source_export(
        prospects=[prospect_row(PROFILE_A, "tracked-a"), prospect_row(PROFILE_B, "tracked-b")],
        events=[_wrong_person_stop_event(), _override_event()],
    )
    data = qualification(candidates=[candidate(PROFILE_A), candidate(PROFILE_B)])
    result = run(source, data)
    assert {row["profile_url"] for row in result["invitations"]} == {PROFILE_A, PROFILE_B}
    assert "suppressed" not in result["excluded_counts"]


def test_manual_review_event_does_not_suppress_shortlist_contact() -> None:
    """Persisted ambiguous manual-review facts never remove a contact from eligibility."""
    review_event = {
        "id": "event-review-a",
        "prospect_id": "tracked-a",
        "source": "LINKEDIN_MDP",
        "event_type": MANUAL_REVIEW_EVENT_TYPE,
        "external_key": "reply-manual-review-v1:synthetic-a",
        "occurred_at": NOW.isoformat(),
        "payload": {"classification": "ambiguous", "stop_scope": None},
    }
    source = source_export(
        prospects=[prospect_row(PROFILE_A, "tracked-a")],
        events=[review_event],
    )
    result = run(source, qualification(candidates=[candidate(PROFILE_A)]))
    assert [row["profile_url"] for row in result["invitations"]] == [PROFILE_A]
    assert "suppressed" not in result["excluded_counts"]
