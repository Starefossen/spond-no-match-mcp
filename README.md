# spond-no-match-mcp

An [MCP](https://modelcontextprotocol.io/) server for managing kids' sports activities on [Spond](https://spond.com/). Built for parents who want to give AI assistants access to upcoming matches, training schedules, and attendance — so you can ask "what's on this week?" or "sign Oliver up for Saturday's match" from any MCP-capable client.

## Features

- **Six tools** — list groups, upcoming events, event details, attendance status, RSVP, and search
- **Family member mapping** — configure which kids belong to which groups
- **Norwegian output** — responses formatted in Norwegian (dates, weekdays, status labels)
- **TTL caching** — groups cached 1h, events 5min to minimize API calls
- **Bearer token auth** — optional authentication for protecting sensitive family data
- **Scale-to-zero ready** — lightweight Python server, works great on Knative

## Tools

| Tool                  | Description                                                     |
| --------------------- | --------------------------------------------------------------- |
| `list_groups`         | List all Spond groups with member counts                        |
| `get_upcoming_events` | Get upcoming events, filterable by kid or group                 |
| `get_event_details`   | Full details for a specific event (location, description, RSVP) |
| `get_attendance`      | Show which events are missing responses for your kids           |
| `respond_to_event`    | Accept or decline an event for a family member                  |
| `vote_poll`           | Vote on an open poll for a kid (attested parent, 1:1 chat only) |
| `search_events`       | Search upcoming events by text in title or description          |
| `get_updates`         | What's new (the app's notification feed): posts, comments, mentions, event changes; filter by group and `since_hours` |
| `get_family_digest`   | Everything new for the family since `since_hours` (default 24): first «Svar trengs» (open polls not voted in, unanswered invites, reminders, with deadline), then full post and poll bodies (capped 1500 chars), new comments, new chat messages, event changes, reminders, missing replies; grouped by group, newest first; fetch failures show as «Kunne ikke hente …» |
| `get_posts`           | Group wall posts and polls with comment counts (all groups, filtered locally) |
| `get_post_comments`   | One post with all comments and replies                          |
| `get_chats`           | Recent chats (DM, group, club) with last message and unread flag |
| `get_chat_messages`   | Message history for one chat (newest 10, oldest first)          |
| `get_attachment`      | Attachment (📎) by id: PDF as text via docling (`DOCLING_URL`), otherwise name and link |

`vote_poll` takes `poll_id` (post id from «Svar trengs»), `option` (exact text or 1-based
number) and `member` (a kid in the poll's `behalfOfIds`). It refuses closed polls and ambiguous or
unknown options (listing them), and re-voting the same option is a no-op. It needs the `write`
group and an RFC-028 token (`X-Varden-Attest`, key `ATTEST_KEYS`) from a parent handle in
`CONTACTS_JSON`, signed in a 1:1 chat; anything else gets the refusal sentence. Group chats are
refused for now (no check of the parent's own text yet). The vote is
`PUT core/v1/posts/{post}/poll/vote/{option}/{member}` with `{"value": true}` (from the Spond web app; not in the
spond library). On a single-choice poll it votes first and removes the earlier vote only if Spond still shows it; every step is checked against the
post Spond returns.

All tools except `respond_to_event` and `vote_poll` are read-only. Chat history, `get_updates` and post comments use
Spond endpoints the `spond` library does not wrap (`GET {chat_url}/chats/{id}/messages`, `GET /core/v1/activities`);
these are plain GETs and do not mark anything as read.

## Quick Start

### Prerequisites

- Python 3.11+
- A [Spond](https://spond.com/) account with active group memberships

### Run locally

```bash
# Install dependencies
pip install -r requirements.txt

# Start the server
SPOND_USERNAME=you@example.com \
SPOND_PASSWORD=your-password \
KIDS_CONFIG='[{"name":"Oliver","groups":["Team 2013"]},{"name":"Emma","groups":["Team 2017"]}]' \
python main.py
```

The server starts on port 8080:

- Health check: `http://localhost:8080/health`
- MCP SSE endpoint: `http://localhost:8080/sse`

### Docker

```bash
docker build -t spond-mcp .
docker run -p 8080:8080 \
  -e SPOND_USERNAME=you@example.com \
  -e SPOND_PASSWORD=your-password \
  -e 'KIDS_CONFIG=[{"name":"Oliver","groups":["Team 2013"]}]' \
  spond-mcp
```

### Environment Variables

| Variable         | Required | Default                 | Description                                       |
| ---------------- | -------- | ----------------------- | ------------------------------------------------- |
| `SPOND_USERNAME` | Yes      |                         | Spond account email                               |
| `SPOND_PASSWORD` | Yes      |                         | Spond account password                            |
| `KIDS_CONFIG`    | No       | `[]`                    | JSON array mapping kid names to Spond group names |
| `MCP_CALLERS_DIR` | Yes     |                         | Directory of per-caller tokens (see below)        |
| `PORT`           | No       | `8080`                  | Server port                                       |
| `BASE_URL`       | No       | `http://localhost:8080` | Public URL for SSE endpoint construction          |

### `KIDS_CONFIG` Format

Maps your children's first names to their Spond group names. Group matching is fuzzy — partial matches work (e.g. `"Team 2013"` matches `"Fjordvik Team 2013"`).

```json
[
  {"name": "Oliver", "groups": ["Team 2013", "School 2014"]},
  {"name": "Emma", "groups": ["Team 2017"]}
]
```

Without `KIDS_CONFIG`, the server still works but can't filter by kid or show per-kid attendance.

## Authentication

Per-caller bearer auth via `mcpauth.py` (mirror of github.com/starefossen/mcpauth). Tokens are files in `$MCP_CALLERS_DIR/read/<caller>`; the server refuses to start without them. Only the `Authorization: Bearer` header is accepted; `/health` is open. Each accepted request logs `caller=<name>`.

```bash
mkdir -p /tmp/callers/read && openssl rand -hex 24 > /tmp/callers/read/me
MCP_CALLERS_DIR=/tmp/callers SPOND_USERNAME=you@example.com SPOND_PASSWORD=pw python main.py
curl -H "Authorization: Bearer $(cat /tmp/callers/read/me)" http://localhost:8080/sse
```

In Kubernetes the callers are projected from Secret `mcp-auth-token` (see `config/knative-service.yaml`).

`GET /api/minside/today?kid=<name>` (RFC-011): one kid's Spond events for the next 24 hours as JSON for Min side: `heading`, `start`, `end`, `location`, `cancelled`, `answer`. Only events the kid is invited to, from the kid's groups in `KIDS_CONFIG`; 404 for an unknown kid. Group `minside` only (key `minside`, optional mount); the `read` group cannot call it and `minside` cannot call the MCP tools. Min side decides which kid a login may see; spond trusts the caller.

`GET /api/exercise/days?kid=<name>[&days=N]` (RFC-026 §12): minutes per Oslo day of ended, not cancelled events in the kid's `exercise_groups` (family.yaml `spond_exercise_groups`) that the kid said yes to, except headings with a `NOT_EXERCISE` word (møte, dugnad, …), N days back (1–14, default 2): `{"days":[{"day","minutes"}]}`. No names or places. Spond does not report attendance, so fleet stores these as unverified exercise. Group `exercise` only (key `fleet-spond`, optional mount).

`read/jwks.json` (ConfigMap `spond-jwks`, `config/spond-jwks.yaml`) also enables Kanidm JWTs, same rules as mcpauth v0.3.0: ES256 `at+jwt` only, `iss`/`aud`/`exp`/`nbf` with 60 s skew, required scope, and `callers` as a `sub` allowlist (unknown `sub` gets 401). The JWKS loads in the background over HTTPS without redirects, refreshes hourly and on an unknown `kid` at most once a minute. Static tokens are tried first and keep working while Kanidm is down.

## Login failures, password change and 2FA

The server logs in once per pod and logs in again when Spond answers 401. If
Spond rejects the login, the server stops trying for 15 minutes so it does not
lock the account. During that time every tool returns
"Innlogging mot Spond feilet (prøver igjen om N min)" without calling Spond, and
one alert goes to the ntfy drift topic (`NTFY_TOPIC`, from Secret
`mcp/ntfy-token` key `drift_topic`; create it once with
`cd apps/vigilo && mise run ntfy-secret`).

After changing the Spond password, or if login fails:

1. Log in at spond.com in a browser with the same account. If Spond asks for a
   2FA code or a new password, finish that there. The server cannot answer 2FA
   prompts; use an account without 2FA.
2. Update the Secret:
   `kubectl -n mcp create secret generic spond-credentials --from-literal=username=... --from-literal=password=... --dry-run=client -o yaml | kubectl apply -f -`
3. Restart so the backoff is cleared: `mise run deploy` (new revision).

The server refuses to start without `SPOND_USERNAME` and `SPOND_PASSWORD`.

## Usage with mcporter

[mcporter](https://github.com/steipete/mcporter) can connect to this server as a remote MCP tool:

```bash
# List all groups
mcporter call spond.list_groups

# Get this week's events for a specific kid
mcporter call spond.get_upcoming_events kid_name=Oliver days=7

# Check what needs a response
mcporter call spond.get_attendance kid_name=Oliver

# Accept a match
mcporter call spond.respond_to_event event_id=ABC123 kid_name=Oliver accept=true

# Search for upcoming matches
mcporter call spond.search_events query=kamp days=30
```

For authenticated servers, configure mcporter with the Authorization header in `~/.mcporter/mcporter.json`:

```json
{
  "mcpServers": {
    "spond": {
      "url": "https://your-spond-mcp.example.com/sse",
      "transport": "sse",
      "headers": {
        "Authorization": "Bearer your-token-here"
      }
    }
  }
}
```

## Architecture

```text
MCP Client (mcporter, Claude, etc.)
    │ HTTP/SSE (JSON-RPC)
    ▼
spond-mcp (:8080)
    │
    └── api.spond.com (Spond API)
```

- Implements the [Model Context Protocol](https://modelcontextprotocol.io/) over HTTP+SSE
- Uses [mcp](https://pypi.org/project/mcp/) SDK with Starlette SSE transport
- Uses [spond](https://github.com/Olen/Spond) library for API access
- Stateless — all caching is in-memory with configurable TTLs

## Development

```bash
# Install dev dependencies
pip install -r requirements.txt -r requirements-dev.txt

# Run tests (164 tests, including auth middleware and JWT tests)
pytest -v

# Lint
ruff check .
```

## Homelab Deployment

This server is designed to run on Knative with scale-to-zero. See [knative-service.yaml](config/knative-service.yaml) and [.mise.toml](.mise.toml) for deployment tasks.

Callers are projected from Secret `mcp-auth-token` in the `mcp` namespace.

```bash
# Build and deploy (requires mise + Docker + kubectl)
mise run full-deploy

# Integration test against deployed service (auto-fetches auth token from K8s)
mise run test:mcp
```

## Data Source

- **Spond API** via [Olen/Spond](https://github.com/Olen/Spond) — unofficial Python wrapper for the Spond mobile app API

## License

MIT

## Auto-accept (`POST /api/autoaccept/run`)

Not an MCP tool: mcpauth group `autoaccept` only (key `spond-autoaccept`), so Varden's model cannot call it.
Called every 2 h (07-21) by Varden's model-free watcher (`apps/varden/config/scripts/spond-autoaccept.sh`) with
`{"known": [event ids answered before]}` (mandatory). One fresh `get_events` call (no cache) for 30 days: answered
events go into the record, only events at most 7 days ahead are accepted. For each event in a kid's own group
(`KIDS_CONFIG.groups`, never an empty group name) it accepts each member id from `KIDS_CONFIG.member_ids`
(family.yaml `spond_member_ids`) that is both in `responses.unansweredIds` and in `behalfOfIds`. Never by name.
It does not accept, and returns a parent line instead, when:

- any family member already answered (accepted, declined, waiting list, unconfirmed): skipped silently;
- the event id is in `known` (Spond resets answers when an event moves); the notice is keyed on id and `updated`,
  so a second move notifies again;
- dugnad or volunteer work (heading/description words, or `tasks`): a suggestion naming the parent who looks free;
- a top-level field not seen before (`KNOWN_FIELDS`): fail closed, the line names the field;
- paid wording in heading or description (betal*, pris/prisen/priser, kr, kroner, `100,-`, *kontingent*, *avgift*,
  egenandel*, innbetaling, forhåndsbetaling, vipps*, faktura, billett). Spond has no price field, not even on a
  paid event, so this text rule is the only paid signal;
- an overlapping Spond event the kid accepted or has not answered;
- an overlapping timed event in the family iCal (`CALENDAR_URL`), unless it is the calendar copy of the same
  activity (min-side's `sameEvent`: same title without the kid's name within 15 min, or same category with start
  and end within 15 min when the title names only this kid). All-day events block only if the title clearly means
  away (ferie, reise, bortreist, hytte, tur, utenlands, fly, leir);
- the calendar cannot be read or is not an iCal feed: nothing is accepted, one line per day. One bad calendar
  event is skipped; RRULE (also date-only UNTIL), EXDATE, DURATION and RECURRENCE-ID are handled.

Setup: `mise run configure:calendar` copies `calendar-feed` from `skjerm`; the key comes from
`mise run mcp:caller:provision -- spond-autoaccept spond` in `apps/varden`.
