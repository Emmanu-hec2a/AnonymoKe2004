# Incoming likes

Free accounts can review one eligible, anonymous incoming profile at a time,
oldest first, with Like back and Pass. There is no daily free queue limit.
Weekly Premium provides the full paginated incoming list and the existing
undo-last-pass benefit. Matching and chat remain free. Photos stay masked in
this queue; normal reveal and any separately opted-in photo unlock are unchanged.

Unanswered likes expire after seven days. Read queries and reciprocal matching
check expiry directly, so a delayed cleanup worker cannot expose or match stale
likes. Cleanup never reactivates likes already withdrawn or expired before this
release, and never removes likes belonging to a live match. Existing recipient /
action / created-at indexes cover this query; no migration or new credentials
are required.

## API and retries

GET /api/v1/likes/ returns count, can_view, can_view_all, view_mode, ttl_days,
items and next_cursor. Free responses always contain at most one item and ignore
cursors. Premium expiry returns a new single view; clients discard cached full
lists. Zero likes returns an empty queue without a subscription prompt.

Each item has a 15-minute signed response_token tied to the recipient, profile
and original incoming-like nonce, plus liked_at and expires_at.
POST /api/v1/likes/respond/ accepts profile_id, action (like/pass),
client_swipe_id and response_token. Reuse the same UUID when retrying an unknown
response. The service serializes withdrawal/resend and responses with the
existing PostgreSQL pair locks. A stale offer never creates an outgoing like.
Refresh on like_response_expired, like_response_invalid or
incoming_like_unavailable. A successful Like back produces the existing masked
match contract. Generic /swipes/ remains available for explicit Discover actions.

All likes responses use Cache-Control: no-store, private. No original photo,
real name, email, exact location or private preference is included. Existing
matching, eligibility, consent and block rules still apply.

## Rollout

Deploy the API and the Celery worker from the same commit, then distribute the
updated mobile app. No data migration is needed. Existing active likes receive
the seven-day lifetime; already-undone rows remain undone. Older mobile builds
can see one masked card through the existing can_view/items contract and Like
back through their existing swipe API; the dedicated guard, Pass control,
empty-state changes and direct notification navigation require the new app.

Like notifications now open /app/matches/likes on warm or cold launch using the
existing authenticated notification routing. The Matches shortcut uses a heart,
and Premium copy advertises the full queue rather than an unimplemented free
like limit. No new charges or Premium quota are introduced.

## Validation

Backend tests cover free queue advancement, cursor isolation, Premium expiry,
withdrawal/resend, expired and tampered offers, duplicate and concurrent replies,
expiry before cleanup, eligibility, masking and existing matching/chat/payment
regressions. Flutter tests cover the API contract, free actions, retry IDs,
double taps, stale offers, empty state and Premium downgrade. Run the mobile
tests on a machine with enough disk space before distributing a release:

    flutter test test/incoming_likes_test.dart test/matches_live_test.dart

Device checks: tap a like notification with the app closed and open; pass and
like back from the free queue; purchase Premium and confirm full-list access;
confirm free matching/chat and unchanged photo masking.
