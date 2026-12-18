# Unified all-domain LinkedIn collector

`scripts/collect_linkedin.py` is the single all-domain collection runner. One run binds the configured account profile and member URN, acquires complete CONNECTIONS, INVITATIONS, and INBOX snapshots plus the bounded 28-day changelog, validates every source before any Supabase lookup or write, and optionally persists only duplicate-safe observed facts and deterministic reply decisions. `scripts/sync_actual_actions.py` is a compatibility entrypoint over the same collector.

Run dry by default with an explicit account identity:

```sh
python scripts/collect_linkedin.py \
  --account-profile-url 'https://www.linkedin.com/in/example' \
  --account-member-urn 'urn:li:person:example' \
  --output-dir /private/secure/new-collection-status
```

Add `--apply` only to opt into persistence. Without `--apply`, the run plans events and writes zero store rows. The script reads `LINKEDIN_ACCESS_TOKEN` (or `LINKEDIN_TOKEN`), `SUPABASE_URL`, and `SUPABASE_SERVICE_ROLE_KEY`. Standard output is one fixed status token: `DRY_RUN_COMPLETE`, `APPLIED`, `FAILED`, `PERSISTENCE_OUTCOME_UNKNOWN`, or `APPLIED_DIAGNOSTIC_FAILED`.

## Acquisition and validation boundary

All LinkedIn requests are GET-only against the reviewed MDP endpoints. The collector never sends invitations, messages, or other LinkedIn mutations.

1. Validate the configured canonical account profile URL and exact `urn:li:person:` member URN before provider I/O.
2. Read `/rest/memberAuthorizations` and require exactly one authorized member URN matching the configured member URN.
3. Read strict, fully paginated CONNECTIONS, INVITATIONS, and INBOX snapshots with `max_pages=50`. Reject provider failures, missing pages, truncation, changed request scope, malformed envelopes, domain mismatches, and exported-row mismatches.
4. Read the strict member changelog starting at `requested_at - 28 days` with `count=50` and `max_pages=50`. Reject unavailable, truncated, malformed, out-of-scope, future, or stale changelog data.
5. Require acquisition age at most 24 hours without a future clock for every snapshot and the changelog. Complete pagination plus this acquisition gate is the usable freshness verdict. Provider generation freshness stays explicit as `unknown`; acquisition time is never treated as provider generation time.
6. Require every identified INBOX participant set to include the configured canonical account profile URL and the changelog scope to match the exact requested 28-day window. Participant-less provider rows stay scoped classifier uncertainty instead of causing a global binding failure.
7. Validate DM correlation and coverage with the reviewed classifier before reading prospects or inserting events.

Any global failure exits nonzero, writes zero events, and never reads or writes the event store. Safer scoped DM uncertainty keeps unrelated verified events eligible. Identified INBOX rows for another profile still abort before store access. A future connection calendar day also aborts before store access.

## Persistence

A successful `--apply` run reuses the reviewed invitation, connection, and DM planners. It inserts one duplicate-safe event batch through the existing `public.events` conflict key `(source, external_key)`. Observed events include:

- `LINKEDIN_CONNECTION_FOUND`
- `LINKEDIN_INVITATION_HISTORY_FOUND`
- verified `LINKEDIN_MESSAGE_OUTBOUND` and `LINKEDIN_MESSAGE_INBOUND`
- deterministic `LINKEDIN_TERMINAL_REPLY_STOP` and `LINKEDIN_REPLY_MANUAL_REVIEW` facts for classified inbound replies

Replaying the same source creates no duplicate people or events. The collector never creates prospects and never updates prospect rows. A transport failure during insert reports `PERSISTENCE_OUTCOME_UNKNOWN`; retry is safe because the store deduplicates `(source, external_key)`. If the insert succeeds but status writing or client closing fails, stdout reports `APPLIED_DIAGNOSTIC_FAILED` and exits nonzero while preserving the known applied result.

The collector activates no scheduled workflow and applies no SQL migration. The terminal-stop SQL migration remains unapplied until a live caller needs `outreach_state`. Sending invitations and messages stays manual.

## Aggregate-only status and source coverage

`--output-dir` must name a new directory. The runner creates a mode-`0700` directory and a mode-`0600` aggregate-only manifest (`collector-status.json` for the canonical CLI; `actual-action-sync.json` for the compatibility CLI). It retains counts, timestamps, and fixed reason codes, never member rows, names, profile URLs, or message text.

The manifest contains `status`, planned counts, inserted/already-present counts (or `null` when dry-run), uncertain/unmatched counts, `account_identity_binding`, and a `source_coverage` object. `source_coverage` records:

- top-level `schema_version`, `freshness_gate`, `max_acquisition_age_seconds`, `changelog_window_days`, `account_identity_binding`, and `provider_generation_freshness` (`unknown`)
- one `domains` entry for `CONNECTIONS`, `INVITATIONS`, `INBOX`, and `CHANGELOG`
- per-domain `coverage` (`complete`, `incomplete`, or `unknown`), `complete_pagination`, `truncated`, `page_count`, row or event counts, `acquired_at`, `acquisition_age_seconds`, `freshness` (`usable`, `stale`, or `unknown`), `provider_generation_freshness` (`unknown`), `provider_generated_at`, and a fixed `reason`
- changelog window metadata: `requested_at`, `window_start_time`, `window_start`, `window_end`, `next_start_time`, and `event_count`

Missing or unverified timestamps stay `acquired_at: null` and `freshness: unknown`; they are never inferred. A failed run still writes a blocked manifest when a new output directory is supplied. It records `status: blocked`, a fixed `failure_code`, and per-domain coverage: acquired domains keep their actual coverage and timestamps, while unacquired domains stay explicit `unknown` with `freshness: unknown` and zero events are written. Downstream report and check steps must require `freshness: usable` and `coverage: complete` for each affected domain and keep provider generation freshness explicitly `unknown`.

## Verification

`tests/e2e_actual_action_sync.py` and `tests/test_collector.py` exercise the real client and Supabase REST boundaries with synthetic HTTP responses and a duplicate-enforcing fake event store. They cover complete all-domain acquisition, bounded changelog requests, identity and authorization binding failures, scoped anonymous INBOX uncertainty, incomplete pagination, truncation, response shapes, stale/future/missing acquisitions, changelog window failures, zero-store global failures, dry-run/apply opt-in, replay duplicate safety, terminal stop and manual review facts, per-domain coverage manifests, and blocked failure manifests. Prior per-domain scripts remain legacy manual tools; the new nightly workflow uses this collector as its single ingestion path.
