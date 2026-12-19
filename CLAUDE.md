# ManicTime API Wrapper

A Flask API wrapper around a [ManicTime Server](https://www.manictime.com/server) instance. Its sole purpose is to expose ManicTime timeline data to a downstream AI agent that analyses it and produces detailed timesheets — including tasks, which ManicTime itself does not track.

Apart from reads, it has exactly one guarded write capability: **proposed tags** (`<client>-proposed`) on the user's Tags timeline, so the agent can suggest tags for untagged gaps. The user promotes a proposal by retagging it in the ManicTime client; the wrapper never writes, changes or deletes user tags.

## Architecture

```
Downstream AI agent → [API key auth] → This wrapper → [Squid] → ManicTime Server
```

- **Almost stateless** — all timeline data comes from ManicTime; responses are cached in-memory. The only local state is the proposed-tags audit log (SQLite, `/data/audit.sqlite`) and the writes-disabled flag (`/data/writes-disabled.json`), both on the `mt_api_wrapper_data` volume.
- **Read-only except proposed tags** — all other endpoints are GET-only. The proposed-tags write path (`app/proposed_tags.py`) enforces invariants I1–I9 server-side: writes only to `TAGS_TIMELINE_KEY`; tag name exactly `<allowlisted client><suffix>`; only owned proposals (audit log) can be deleted; no update operation; no overlap with any activity within a clearance band (`PROPOSED_CLEARANCE_MINUTES`, default 120) unless `PROPOSED_ALLOW_OVERLAP` is set (then other clients' tags may overlap, and the proposal is cut to the second where a tag or proposal of the same client starts or ends; a range split into several free parts is refused with the parts in `free`); whole-second times, duration/age limits (a proposal must have ended at least `PROPOSED_MIN_AGE_MINUTES`, default 120, ago, so it cannot meet activities the desktop client has not synced yet); a per-day quota; a required reason; and idempotency keys (a key whose proposal was deleted is consumed: 409 `idempotency_conflict`). Every write is serialised (thread lock plus file lock, with the write state re-checked inside the lock), sent with ManicTime's `expectedLastChangeId`, and read back. If an existing activity within ±60 min of the proposal (as requested or as actually stored) changed, the write is rolled back (changes further away are logged as a warning and audited as `far_change`). Activities responses with an entity type other than `activity`, `group` or `groupList` are refused, so no activity is invisible to these checks. Any failure of the write call — including non-HTTP errors such as a non-JSON body — still goes through read-back and rollback. If the rollback or the read-back fails, writes are disabled until an operator removes the flag file.
- **Fail closed** — writes are locked in memory first and then persisted to the flag file; if the file cannot be written, the lock stays in memory and the write's audit intent is left open so the first write after a restart locks again. Each upstream write is bracketed by an `intent` and an `intent_closed` audit row; an intent without a closing row (worker killed or aborted mid-write; `SystemExit` never closes an intent) is reported as `operator_lock` by `/health?deep=true` and locks writes at the next write attempt. A create or delete whose outcome is unknown (timeout, dropped connection, 5xx, unparseable body) also locks writes even if nothing has visibly changed yet, since ManicTime may commit it late; so does a delete ManicTime accepted while the proposal is still visible; so does a create ManicTime accepted whose activity the read-back cannot find and roll back (the returned activity id is rolled back even if its name was normalised, but never once it carries a real tag: a proposal promoted before the read-back counts as created, and rollback deletes are sent with `expectedLastChangeId`); only a 4xx answer or a connection that was never established counts as "nothing was changed". In that case changes near the proposal are the user's own edits: they are audited as `foreign_change` and do not lock writes. Writes are also disabled if the audit/flag directory is not writable or a numeric setting is invalid (the read API stays up).
- **Single Gunicorn worker, 4 threads** — the cache, rate limits and write lock are per process (see `docker/entrypoint.sh`); the threads (gthread) keep reads and `/health` answering during a slow write. Each write request runs under an 80 s deadline, extended by the time it waited for the write lock (at most 10 s, otherwise 503 `busy`): each upstream exchange is capped at min(10 s, time left), its response body is only read until the deadline (overrun: at most one 10 s read timeout), and a create/delete is only sent while 50 s remain for its verification. With gthread, `--timeout 120` is a heartbeat, not a per-request limit, so a slow request never gets the worker killed; `--graceful-timeout 120` and the compose `stop_grace_period: 130s` let an in-flight write finish on `docker stop` or a deploy.
- **Network isolation** — a Squid forward proxy (internal Docker network) ensures outgoing traffic is restricted to the configured ManicTime server. The Flask container has no direct internet access.
- **Two independent auth layers:**
  - Clients authenticate to this wrapper via a static API key (`X-API-Key` header, validated with constant-time comparison). `API_KEY` has the read role; `PROPOSE_API_KEY` has read and propose roles.
  - This wrapper authenticates to ManicTime via HATEOAS-discovered token endpoint (`MT_USERNAME` / `MT_PASSWORD`), with automatic re-authentication on 401.

## Stack

- **Python 3.15**, managed with [uv](https://github.com/astral-sh/uv)
- **Flask 3** — web framework
- **httpx** — HTTP client for ManicTime API calls (routed through Squid)
- **Flask-Caching** (`SimpleCache`) — in-memory cache for MT responses
- **Flask-Limiter** — rate limiting (`REQUESTS_PER_MINUTE`, default 60)
- **Gunicorn** — WSGI server
- **Squid** — forward proxy / egress firewall

## Project context

This wrapper is intentionally a separate project from the AI agent that consumes it. The separation provides a security boundary between the AI agent and the ManicTime instance — the agent can only access what this wrapper explicitly exposes.

The downstream agent is responsible for task analysis and timesheet generation. This wrapper only fetches and (where useful) aggregates raw ManicTime data.

## API endpoints

| Endpoint | Auth | Cached | Purpose |
|---|---|---|---|
| `GET /health` | No | No | Shallow health check; `?deep=true` verifies ManicTime connectivity (503 if unreachable) |
| `GET /api/openapi.yaml` | No | No | OpenAPI 3.1 specification |
| `GET /api/timelines` | Yes | Yes | List all timelines |
| `GET /api/timelines/{key}/activities` | Yes | Yes | Activities in a date range (`fromTime`, `toTime` required, ISO 8601) |
| `GET /api/tags` | Yes | Yes | Tag combinations; `?all=true` for all |
| `GET /api/screenshots` | Yes | Yes | Screenshots |
| `GET /api/proposed-tags` | Yes | No | Proposed tags in a range (`fromTime`, `toTime` with offset), owned or not, with audit entries |
| `POST /api/proposed-tags` | Propose key | No | Create one proposal (`Idempotency-Key` header required; `?dryRun=true` validates only) |
| `POST /api/proposed-tags/batch` | Propose key | No | Create up to 20 proposals (`{"proposals": [...]}`, each with its own `idempotencyKey`; `?dryRun=true` validates only) |
| `POST /api/proposed-tags/cleanup` | Propose key | No | Remove what the user has tagged since from owned proposals in a range (`fromTime`, `toTime`; `?dryRun=true` only lists it) |
| `DELETE /api/proposed-tags/{activityId}` | Propose key | No | Delete one owned proposal |
| `DELETE /api/proposed-tags` | Propose key | No | Delete all owned proposals in a range |

Timeline keys are validated against `^[\w-]{1,128}$`. Date parameters are validated as ISO 8601. All authenticated endpoints require the `X-API-Key` header. The write endpoints share one rate limit (`PROPOSED_WRITES_PER_MINUTE`, default 60, separate from the general limit), applied after the role check so only propose-key requests count. Proposed-tag errors return `{"error": "<code>", "detail": "...", "conflicts": [...]}` (503 `audit_unavailable` if the audit log cannot be opened); `/health?deep=true` also reports `writes.enabled` and a reason code (`disabled`, `misconfigured`, `operator_lock`, `storage_unavailable`, `upstream_check_failed`; a failed upstream check is cached for 60 s). A dry run (`?dryRun=true`) is allowed while `WRITE_ENABLED=false`, but every other reason for `writes_disabled` blocks it too.

**Batches:** all proposals are checked first, against the timeline and the ones before them in the batch; if any is refused, nothing is written (409 `batch_refused`, every problem in `results`). They are then written one at a time through the same path as a single create. The first failure stops the batch; if the 80 s deadline gets too close, the rest is `not_attempted` (207, or 502 if nothing at all was written). Resending the same batch continues it, since finished proposals come back as `existing`; but if one of them has been deleted or trimmed since, its key is consumed and the batch is refused (`idempotency_conflict`), so leave it out. A batch may cover at most 5 separate groups of days (days that are next to each other are one group). Every proposal counts towards the write rate limit, also in a refused batch.

**Cleanup:** for after the user has gone through the proposals. An owned proposal that real tags of the same client cover is deleted; a partly covered one is deleted and its free parts (1 min or longer) are created again, cut to the second. Every proposal is planned again from the read whose `lastChangeId` is sent with the delete, so edits made during the cleanup are respected (`skipped`). Retagged proposals, proposals the wrapper does not own and tags of other clients are left alone. If a free part could not be created under the current rules (clearance, quota, allowlist), the proposal is `skipped` and kept. The free parts are written to the audit log (`trim`) before the delete and ticked off one by one (`trim_part`, `trim_closed`): if anything interrupts the trim, the next cleanup of any range finishes it first (action `resume`), without what has been tagged in the meantime. `GET /api/proposed-tags` reports the number of interrupted trims as `pendingTrims`. It goes by the audit log: if it was not the trim that deleted the proposal (the delete was refused, or the user or the agent removed it), nothing is created, and parts that were already created do not come back if they were removed since. A part that is refused by the rules at that point is reported once as `failed` and then dropped, and so is a part that ManicTime has refused in 5 cleanups; until then the cleanup answers 502, but still handles everything else. A cleanup counts as one write.

**Busy:** writes are serialised. One request may wait up to 10 s for a running write; any other gets 503 `busy` with `Retry-After` at once, so that reads and `/health` always have threads left.

**Time zones:** the Tags timeline stores local wall-clock time (`MT_TZ`) labelled `+00:00`. The proposed-tags code compares everything in that wall-clock domain, writes wall-clock time labelled `+00:00`, and returns correct offsets. Ranges whose clearance band touches a DST change are refused. Until the "time zone" prerequisite is verified on the real server, keep `PROPOSED_CLEARANCE_MINUTES` at its default (120): a write misplaced by one or two hours then cannot land on (and be trimmed into) a user tag, and the read-back rolls it back. Set it to `0` once verified. With `PROPOSED_ALLOW_OVERLAP=true` this protection is gone: a misplaced write can land on a user tag, so verify both a winter and a summer date, and that ManicTime does not change overlapped tags, before enabling it. Winter placement was confirmed on the real server on 2026-12-19.

## Project layout

```
app/                        # Flask application package
  __init__.py               # App factory, cache/limiter init, error handlers, request logging
  auth.py                   # @require_api_key / @require_role decorators
  mt_client.py              # ManicTimeClient (HATEOAS discovery, token auth, auto-retry, create/delete activity)
  routes.py                 # Read endpoints (blueprint)
  proposed_routes.py        # Proposed-tags endpoints (blueprint)
  proposed_tags.py          # Settings, invariants, locked write path with read-back/rollback
  tags_timeline.py          # Tags activity parsing, wall-clock/DST helpers
  audit.py                  # Append-only SQLite audit log (ownership source, write intents)
  openapi.yaml              # OpenAPI 3.1 spec
docker/                     # Docker configuration
  Dockerfile                # Multi-stage: builder → production → development, plus squid
  claude.sh                 # Lazy Claude Code installer/launcher
  entrypoint.sh             # Gunicorn startup
  squid/                    # Squid proxy configs
    squid-prod.conf.template
    squid-dev.conf.template
    squid-entrypoint.sh
tests/                      # Pytest suite
  conftest.py               # Fixtures (app, mock client, test client)
  test_auth.py              # Auth decorator tests
  test_mt_client.py         # ManicTimeClient unit tests
  test_routes.py            # Endpoint tests (validation, error handling, caching)
  test_proposed_tags.py     # Proposed tags: acceptance cases T1–T15 against a fake upstream
  test_rate_limit.py        # Rate limiting (429 after 60 req/min)
  test_smoke.py             # Smoke test
wsgi.py                     # WSGI entry point (gunicorn wsgi:app)
Makefile                    # Dev commands (up, down, build, test, lint, fix, typecheck, claude)
docker-compose.yml          # Production compose (web + squid)
docker-compose.override.yml # Dev overrides (volume mounts, dev squid config)
```

## Key configuration (`.env`)

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Flask secret key |
| `MT_SERVER_URL` | Base URL of the ManicTime server |
| `MT_USERNAME` | ManicTime login username |
| `MT_PASSWORD` | ManicTime login password |
| `API_KEY` | Shared secret for clients of this wrapper |
| `MT_HOSTNAME` | ManicTime server hostname (used by Squid allowlist) |
| `MT_PORT` | ManicTime server port (used by Squid allowlist, default: 80) |
| `CACHE_DEFAULT_TIMEOUT` | Cache TTL in seconds (default: 300) |
| `REQUESTS_PER_MINUTE` | General rate limit per endpoint and client address (default: 60). Behind the `ingress` container all clients share one address. Must be a whole number of at least 1, or the app does not start; keep it above 6, since the container health check calls `/health` every 10 s |
| `WRITE_ENABLED` | Kill switch for proposed-tag writes (default: `false`) |
| `PROPOSE_API_KEY` | Key for the propose role; must differ from `API_KEY`; writes are disabled if unset |
| `TAGS_TIMELINE_KEY` | The only writable timeline; must be a `ManicTime/Tags` timeline |
| `PROPOSED_CLIENTS` | Allowlist of client tag names (comma-separated); each must exist in `/api/tags`, or, only if that list is empty, have been used on the Tags timeline in the last 90 days. One client that fails this disables all proposed-tag writes and deletes (a passed check is kept until restart), so remove dormant clients |
| `PROPOSED_SUFFIX` | Proposal marker (default: `-proposed`); changing it orphans existing proposals |
| `PROPOSED_MAX_MINUTES` / `PROPOSED_MAX_AGE_DAYS` / `PROPOSED_DAY_QUOTA_MINUTES` | Limits (defaults: 120 / 14 / 60) |
| `PROPOSED_WRITES_PER_MINUTE` | Rate limit shared by all proposed-tag creates (including dry runs) and deletes (default: 60) |
| `DAY_BOUNDARY_HOUR` | Start of the local day for the quota (default: 4) |
| `PROPOSED_CLEARANCE_MINUTES` | Free band required around a proposal (default: 120, max 720); `0` once the time-zone prerequisite is verified |
| `PROPOSED_ALLOW_OVERLAP` | `true` lets proposals overlap other clients' tags; same-client tags cut the proposal (default: `false`). The clearance band then only applies to the DST check. If ManicTime changes an overlapped user tag, the read-back locks writes, but the wrapper cannot restore the tag, and it cannot see changes made after the read-back. See "Time zones" before enabling |
| `PROPOSED_MIN_AGE_MINUTES` | A proposal must have ended at least this long ago (default: 120, max 1440) |
| `MT_TZ` | Zone of the Tags timeline wall-clock time (default: `Europe/Berlin`) |
| `AUDIT_DB_PATH` | Audit log location (default: `/data/audit.sqlite`; the flag file sits next to it) |
| `WRITES_DISABLED_FLAG` | Optional override for the flag file location (default, also when empty: `writes-disabled.json` next to the audit log); keep it on `/data` so the lock survives restarts |

Invalid numeric values for the proposed-tags settings do not stop the app; they disable writes and are reported as `misconfigured`.

Writes need a ManicTime account with the **Content editor** permission, which can change the tags of *all* users. That is why the timeline key is fixed in config and never taken from a request.

**Re-enabling writes after a lock:** inspect `/data/writes-disabled.json` and the audit log, fix the Tags timeline in the ManicTime client, then delete the flag file (`docker compose exec web rm /data/writes-disabled.json`). If `GET /api/proposed-tags` reports `pendingTrims`, the next cleanup creates the missing free parts of those proposals. A part whose create was interrupted may already be on the timeline without being owned; the API cannot delete it, so remove it by hand if it is not wanted. If the lock was only held in memory (the flag file could not be written), fix the storage and restart the container; the open audit intent then re-creates the flag on the next write attempt, to be checked and removed the same way. The image has no `sqlite3`; read the audit log with Python, e.g. `docker compose exec web python -c "import sqlite3; [print(r) for r in sqlite3.connect('/data/audit.sqlite').execute('SELECT id, ts, action, result, activity_id, name, start_wall, end_wall FROM audit ORDER BY id DESC LIMIT 50')]"`.

**The `mt_api_wrapper_data` volume is the only record of which proposals the wrapper owns.** `make reset` (`down -v`) deletes it: existing proposals can then no longer be deleted through the API, and open intents are lost. Back it up before resets and upgrades.

## Squid allowlist

The production Squid config is generated from `docker/squid/squid-prod.conf.template` using `MT_HOSTNAME`:

- **Build time**: pass `--build-arg MT_HOSTNAME=<hostname>` — bakes the hostname into the image. The CI pipeline does not set this, so published images default to `example.invalid` (blocks all traffic until overridden at runtime).
- **Runtime**: set `MT_HOSTNAME` in the environment (e.g. via `.env`) — the Squid entrypoint re-renders the config on startup.

The dev config (`docker/squid/squid-dev.conf.template`) works the same way as production — `MT_HOSTNAME` from `.env` is substituted at container startup. The dev template also includes extra allowlist entries for package registries and Claude Code.

## CI/CD

GitHub Actions (`.github/workflows/ci-cd.yml`):

1. **code-quality** — compose file validation (`docker compose config`, plus a check that the web service has the Squid proxy variables and only the `/data` volume), ruff check, ruff format, pylint, ty type checker, pytest
2. **docker-publish** (on main push / release) — builds and pushes app and squid images to `ghcr.io`

## Development

```bash
cp .env.example .env        # fill in values
docker compose up --build
curl http://localhost:8000/health
```

The dev image mounts the project root into the container, so code changes are reflected without rebuilding.

**Claude Code runs inside the dev container.** Claude Code is not baked into the Docker image — it is installed lazily on first run into a named volume (`claude_local`) mounted at `/home/appuser/.local`. Run `make claude` to install (if needed) and open a Claude Code session. The installation persists across container restarts; delete the volume to force a reinstall. The dev Squid allowlist includes Anthropic domains so Claude Code can reach its backend.

### Makefile targets

| Target | Purpose |
|---|---|
| `make up` | Start services |
| `make down` | Stop services |
| `make build` | Rebuild and start |
| `make reset` | Full reset with volume cleanup |
| `make logs` | Follow logs (filter with `s=web`) |
| `make shell` | Bash in web container |
| `make claude` | Claude Code in web container |
| `make test` | Run pytest (pass args with `args=...`) |
| `make lint` | Ruff check (no fixes) |
| `make fix` | Ruff check + format with fixes |
| `make typecheck` | ty type checker |
