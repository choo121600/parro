# Parro Operations

## Delivery and evidence boundaries

Stage 1 provides authenticated event/room operations and text questions. The audio
implementation adds PCM input, timed bilingual routing, explicit control and
LiveKit playback. Public-media connectivity, physical-device behavior and
450-listener capacity remain separate acceptance criteria. Unit tests and synthetic
provider probes do not prove physical microphone-to-listener operation. `/healthz` means the API
process responds; `/readyz` reports credential availability, not provider health.

Use the organizer login to reopen events. Names and room counts are configurable;
room IDs and public QR links survive speaker changes. Do not recreate rooms to
change the presenter. Issue a new speaker invitation for the room: reissuance
invalidates the old invitation and its existing sessions. Revocation is checked
on each privileged request. Speaker access is not administrator access and does
not grant interpretation control. Delegate control separately after the speaker
connects the microphone. Reclaim returns control to the organizer without removing
a valid source. Renewing organizer control advances the epoch and clears the
bounded command-history window.

## Administrator setup and recovery

Set `PARRO_ADMIN_USERNAME` and `PARRO_ADMIN_PASSWORD_HASH` on the server. Generate
the hash using `cd backend && uv run python -m app.admin`; keep the emitted
single-quoted value intact in `.env`. No default password, first-user takeover,
or unauthenticated administrator mode exists. Replace the hash and recreate the
backend to recover access; the previous credential fingerprint invalidates old
administrator sessions. Never put credentials in URLs or frontend environment
variables. Restrict `.env` access to the deployment operator.

All browser API calls use same-origin `/api`. The development Vite proxy talks to
the backend internally. Set the exact allowed browser origin through
`PARRO_PUBLIC_URL` for public HTTPS; `PARRO_WEB_ORIGIN` is the local-development
origin when the former is empty. Mutations require Origin and a CSRF token;
HttpOnly/SameSite cookies are Secure for HTTPS. Distinct role cookies allow an
operator to test an audience link without overwriting the administrator session.
The role header selects a cookie, never grants permission.

## Questions and external AI

A nickname is required only for questions. Original text is committed before
translation, so an unavailable/failed provider does not lose it. English and
Korean translations have independent durable states. Pending work is recovered
after restart. An idempotent request identifier prevents a network retry from
posting twice; reusing it for different text or a different room is rejected.
Questions are rate-limited. Hidden questions stay hidden even if a late translation
finishes. Legacy questions retain their original values; unknown historical
nickname/timestamps are not invented.

Disclose that question text, and speech when interpretation is started, can be
sent to the configured external AI provider. Nicknames and question text persist
in SQLite. Recording, audio downloads, and voice Q&A are not product features.
No provider key means **translation unavailable**, not a mock translation.

## Data safety

SQLite is `/data/parro.db` in the `parro-sqlite` volume. Before upgrades, create a
consistent backup with SQLite's backup API and verify event/room/question counts
and relationships. Store operator backups securely. Never delete the volume to
repair a schema/startup problem. New access and question metadata tables are
additive; existing event, room, participant and question IDs are preserved.

## Stage 2 release requirements

- Actual microphone permission/capture, AI state, media state and playback state
  must remain separate. A connected socket must not be labeled live audio.
- Audio-only failure must preserve captions and reconnect; total input/STT failure
  must show an error and retry, not pretend new captions are being generated.
- Public HTTPS success does not prove WebRTC connectivity. Validate advertised IP,
  UDP/TCP mappings, mobile/carrier networks and TURN fallback with real ICE pairs.
- Validate three simultaneous rooms with 150 actual media subscribers each;
  450 WebSockets are not an equivalent test. Report p50/p95, losses, queue behavior,
  server resources and provider limits. The 2–4 second latency goal is not a promise.
- Keep mock, real-provider, browser emulation and physical-device evidence separate.
  Missing credentials, devices or public infrastructure leave the corresponding
  acceptance criteria incomplete.

The development Compose file uses Vite and development LiveKit credentials. It
must not be presented as the production HTTPS deployment.

## Production deployment prerequisites

`docker-compose.production.yml` is a separate single-server deployment. It uses
compiled frontend assets behind Caddy, a private API, private LiveKit signaling,
explicit RTC ports and built-in TURN. Providing configuration is not evidence
that public DNS, certificates, ICE or mobile playback work.

1. Back up the existing database using SQLite's backup API. Verify integrity,
   event/room/question counts and the original meetup IDs before and after moving.
2. Create `.env.production` from `.env.production.example` with mode `0600`.
   Supply real administrator credentials, the provider key, and unique LiveKit
   credentials. The production entrypoint rejects missing/unsafe credentials.
   Keep the generated Argon2id hash single-quoted. Do not copy development media
   credentials into production or print the fully rendered Compose configuration.
3. Point the app, media and TURN domains at the server's actual public IP.
   The public app HTTPS origin and media WSS origin must include their externally
   visible ports when nonstandard. Never advertise Docker-private IPs to clients.
4. The example retains uncommon host HTTP/HTTPS ports `43080/43443`. Caddy's ACME
   challenges still need public port **80 or 443** forwarded to the corresponding
   listener. Without that forwarding, explicitly bind host `80/443` instead and
   update both public origins. Merely opening `43080/43443` does not enable ACME.
   When another reverse proxy already owns public 443 (for example a shared Nginx
   on the LAN), give it its own certificate for the app and media domains and
   forward both to Caddy's HTTPS port (`proxy_pass https://<host>:43443`,
   `proxy_ssl_server_name on`, WebSocket `Upgrade`/`Connection` headers); forward
   port 80 for all three domains to Caddy's HTTP port so Caddy keeps renewing the
   TURN certificate. Then set both public origins without a port. Caddy trusts
   `X-Forwarded-For` only from private addresses, and redirects requests that
   reach it under another address (such as the old `:43443` links) to
   `PARRO_PUBLIC_URL`.
5. Provide a valid TURN-domain certificate and private key in the configured
   existing directory as `fullchain.pem` and `privkey.pem`. Protect this directory,
   arrange renewal and restart LiveKit after renewal. Caddy's web certificates do
   not automatically become TURN certificates.
6. Open the configured RTC TCP/UDP and TURN UDP/TLS ports, preserving the same
   advertised and listening numbers. UDP mux and an RTC port range are mutually
   exclusive; configuring both previously resulted in TCP-only ICE candidates.
   TURN TLS on a nonstandard port may fail on networks that permit only 443.
   A 443-only deployment needs a separate public IP or a tested layer-4 TLS
   routing arrangement; the ordinary Caddy HTTP proxy cannot proxy TURN.
7. Set `PARRO_SQLITE_VOLUME` to the verified existing volume (the local development
   stack uses `parro_parro-sqlite`). Stop the previous backend owner before starting
   production. Never run both stacks against that volume, and never use `down -v`.
   On a new server, create the target volume and restore the verified backup first.
   On the same host, stop the old LiveKit service too: both stacks otherwise bind
   the same RTC ports. Stopping containers does not delete their volumes.

After prerequisites are satisfied:

```bash
docker compose --env-file .env.production -f docker-compose.production.yml config --quiet
docker compose --env-file .env.production -f docker-compose.production.yml build
# On the existing development host, after the verified backup/build:
docker compose -f docker-compose.yml stop backend frontend livekit
docker compose --env-file .env.production -f docker-compose.production.yml up -d
```

Verify the public organizer, authenticated mutations, root redirect, worklet
delivery, Secure cookies, microphone permission, and media WSS separately. Use
browser WebRTC diagnostics to record selected ICE pairs on Wi-Fi and a cellular
network, including TURN fallback with direct UDP blocked. Preserve captions during
media failure and verify revocation/reconnect across all three rooms. Do not mark
public or physical-device acceptance complete from a local certificate/proxy test.

For load evidence, distinguish actual media subscriptions from signaling sockets.
The official `lk load-test` publisher sends blank audio packets; use Parro's
in-memory native tone publisher when testing actual media forwarding. Subscribers
that consume both EN/KO programs create **two** subscriptions per listener, unlike
the browser's selected-language-only subscription. Report that distinction, ramp,
duration, received tracks/bitrate, loss, server/client resource limits and failures.
Synthetic tone forwarding does not measure provider throughput or mouth-to-ear
latency. The latter needs synchronized source/playback observations and its own
p50/p95; server processing timings cannot replace it.

## Isolated app-integrated load fixture

Readiness prose below records the **G006 PRE-REVIEW CHECKPOINT**, not a timeless
decision. Consult canonical goals/ledger referenced in [Validation](VALIDATION.md)
for the current decision; local review never replaces required field evidence.

Preparation remains **IN PROGRESS**, not release/capacity acceptance. The latest
10-second mock smoke decoded six selected tracks with clean native finalization.
The corrected profile passes decoded identity and has positive selected-track
SDK RTP counters with nonzero packet loss; do not describe it as zero loss.
Generation-2 residual cleanup findings led to G006; fresh generation-3 reviews,
quality gate and field handoff remain pending.
See [Validation](VALIDATION.md) for receipts and missing field evidence. No paid
provider, public target or 450-client execution is authorized by these examples.

Use a **dedicated process** from `backend/`, no reload or multiple workers:

```bash
uv run uvicorn tests.load.app:create_load_app_from_environment --factory \
  --host 127.0.0.1 --port 8787 --workers 1
```

Before startup, set ephemeral operator-only `PARRO_ADMIN_USERNAME` and
`PARRO_ADMIN_PASSWORD_HASH` (matching the driver's password), `PARRO_WEB_ORIGIN`
to the exact test API origin, and leave `PARRO_PUBLIC_URL` empty or set it to that
same exact origin. Set `PARRO_LOAD_PROVIDER_MODE=mock`, a shared safe 8–64-character
`PARRO_LOAD_RUN_ID`, and explicit `LIVEKIT_URL`, `PARRO_LIVEKIT_PUBLIC_URL`,
`LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` for a dedicated test SFU. Keep provider keys
empty in mock mode. The factory always creates a fresh memory database; never
mount the real database, share development SQLite, or co-host another production
app in this process: the fixture temporarily binds/restores process auth/origin
environment. Teardown discards only its owned fixture records/resources.

In a separate driver process, set environment-only `PARRO_LOAD_ADMIN_USERNAME`
and `PARRO_LOAD_ADMIN_PASSWORD`; do not put credentials in command arguments,
URLs, reports or logs. Set `PARRO_LOAD_APPROVED_TARGET` to the exact test origin,
`PARRO_LOAD_ALLOW_LOOPBACK=1` for loopback only, matching `PARRO_LOAD_RUN_ID`, and
`PARRO_LOAD_APPROVED_MEDIA_URL` to the exact fixture public media origin. Remote
targets require HTTPS plus `PARRO_LOAD_REMOTE_AUTHORIZED=1`; remote media requires
WSS and that authorization. These flags encode separately granted approval, not
permission to expose a server. Obtain only the three room IDs from authenticated
`GET /api/load-test/identity`; keep session/join tokens in memory, never print them.

Invocation shape after explicit authorization; full acceptance remains pending:

```bash
uv run --extra dev python -m tests.load.room_load --run \
  --base-url "$PARRO_LOAD_APPROVED_TARGET" \
  --rooms "$ROOM_ONE" "$ROOM_TWO" "$ROOM_THREE" \
  --listeners-per-room 2 --duration-seconds 10 --provider-mode mock
```

`--rooms` takes exactly three separate unique IDs. CLI bounds are 1–150 listeners
per room and 1–1800 validated steady seconds. Defaults are 150/1800, not approved
execution. Warmup defaults to 30s (1–240), drain to 30s (1–120); their sum must be
at most 300s. Explicitly set server `PARRO_LOAD_MAX_ACTIVE_SOURCE_SECONDS` at least
warmup + steady + drain, at most 2100. **Default server 1800 fails the default
driver's required 30 + 1800 + 30 = 1860**; neither side auto-raises the cap.
The bound is cumulative per-room source connection time, not receiver steady time.
Receivers are sharded into worker processes (`--listeners-per-worker`, 1–30,
default 25). `--rss-limit-mb` (default 2048 MiB, 64–8192) bounds each generator
process separately (coordinator and every worker), not their total. A worker closes
its receivers and exits when its stdin closes, its stdout pipe breaks, or its parent
PID changes (a coordinator that died without closing stdin); receipt freshness
defaults to 20s (`--receipt-window-seconds`, 5–60). Agree budgets before increasing.

Live is a separate profile with **three simultaneous upstreams, one per room**,
not three provider vendors or three serial runs. Both server
`PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=1` and driver `PARRO_LOAD_LIVE_AUTHORIZED=1`
are required, plus `PARRO_LOAD_PROVIDER_MODE=live` on the server and
`--provider-mode live` on the driver. Supply the server's approved `OPENAI_API_KEY`,
the shared absolute `PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE` path to a non-silent
mono signed-16 PCM 24 kHz WAV of at most 7.5s/1 MiB, and the driver's exact
`PARRO_LOAD_APPROVED_AUDIO_SHA256`. Set the same explicitly approved
`PARRO_LOAD_MAX_PROVIDER_CALLS` on both sides; it defaults to zero/live disabled.
The current ceiling is 65536, **not a default budget or recommendation**. An
1800s three-span EN/KO/EN profile can need 5400 requests plus warmup/retries
and up to three code-switch gap-recovery STT requests per chunk;
both SDK clients' outbound requests and retries share the exact cap. Exhaustion
fails explicitly; no automatic budget increase. Never disclose fixture text/PCM.

Driver p50/p95 cover setup and server queue/preparation/playout only, not
send-to-receipt or physical mouth-to-ear. Tone spectra prove decoded room/language
identity; caption/server-timeline checks do not prove acoustic word order.

Offline fixture/driver checks (no SFU or provider run), from `backend/`:
`OPENAI_API_KEY= GEMINI_API_KEY= PARRO_RUN_LIVE_PROVIDER_TESTS=0 PARRO_RUN_LIVE_AUDIO=0 PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=0 PARRO_LOAD_LIVE_AUTHORIZED=0 uv run --extra dev pytest -q tests/load`.
Historical artifact 905 has 55 passes/2.60s/1 warning. Post-repair full API
`artifacts/g005-api-report.xml` has 305 passes/4 skips, XML9.095s; parent stdout
29 warnings/9.11s. Focused union147 passes/24warnings/3.50s and bounded native
success did not replace generation-2 approval; current G006 awaits generation3.

`wire_average_bps` estimates selected-track SDK received RTP bytes over connection
observation seconds; it is not physical-link wire overhead/rate. Loss/jitter are
SDK counters. Missing subscriber stats are unavailable, not fabricated zero loss.

Latest post-repair report: `artifacts/g005-native-mock-remediation-919aa9388068e7c78e7d6950.json`.
Its recorded argv/cwd/exit describe 2 listeners per room, mock, 10 steady seconds,
configured warmup 30/drain 15, RSS 1024 MiB, freshness 10s, source cap 90 and
provider budget 0. Configured warmup is a bound, not an assertion of 30s actual
source lifetime (observed about 14.3s). Selected SDK losses by client 0–5 are
`[1,0,0,0,0,0]`, counting selected inbound RTP only, not duplicate room stats.
Live SHA/WAV/PCM is pinned from one byte snapshot; approval caps are immutable.
Native connection timeout is per attempt, not a hard total guarantee. Actual
clean teardown covers this bounded native run, not all public cancellation paths.

Old GUI screenshots/traces include a revoked invite: keep them LOCAL PRIVATE,
never call them redacted telemetry or upload/share them. Existing data/volumes
and all frozen evidence files remain untouched.

Current read-only original-volume audit retained 2 events/6 sessions/3 questions,
three original meetup IDs and event/join-token/title/question-room references;
integrity OK/FK0. Speaker invitations were 0 in the baseline and current DB:
this comparison is not persisted-invite proof; tests cover invitation behavior.
The development containers remain running and owned probes are gone. Current
private browser retry capture passed once (suite10.3s), but its final stopped
UI/zero mic input is lifecycle evidence, not physical audio or field acceptance.

Current G006 offline API XML: `artifacts/g006-api-offline-report.xml`, 314 passes/
4 skips, XML7.921s versus parent stdout7.94s/32warnings. **Incident retained:**
the initial full run inherited a real `OPENAI_API_KEY` and ran two real-provider
tests without authorization (test durations5.897s/1.663s). Two tests is not an
audited request count; actual outbound requests, retries and cost are unknown.
`artifacts/g006-api-report.xml` is 316 passes/2 skips/XML14.054s, not offline
authorization evidence. Subsequent parent commands explicitly emptied provider
keys and disabled live flags; do not inherit real keys for offline checks.

G007 local guard repair addresses legacy key-only skips: default tests skip
`tests/test_openai_live.py` and `tests/test_openai_audio_live.py` even with an
inherited key unless exact `PARRO_RUN_LIVE_PROVIDER_TESTS=1` plus a nonblank
`OPENAI_API_KEY` is set. At the **G007 PRE-REVIEW verification checkpoint**, parent
fence XML13cases/11passes/2skips/0errors/failures is2.099s (stdout2.10s);
full offline XML329cases/325passes/4skips/0errors/failures is8.325s
(stdout8.34s/32warnings). Reports: `artifacts/g007-provider-fence-report.xml`
and `artifacts/g007-api-offline-report.xml`. Fresh-process collection replaced
providers before collection, used dummy keys only, and verified exact flag/key
boundaries; exact1 yielded two mocked passes/six fake events, not paid requests.
Parent explicitly emptied the key, set legacy/audio/load-provider/proxy flags0
and load mode mock. No frontend/native/proxy rerun was needed for test-only edits;
prior G006 evidence retains its scope. This is not cohort/gate/completion/pause
approval; canonical goals/ledger hold the current decision. Critic ITERATE and
resolvable G007 classification still prevented human-only pause at this checkpoint.
For separately authorized legacy smoke only, with approved environment credentials:
`PARRO_RUN_LIVE_PROVIDER_TESTS=1 uv run --extra dev pytest -q tests/test_openai_live.py tests/test_openai_audio_live.py`
from `backend/`. This technical flag grants no paid/public/450/physical approval.
Offline commands must still empty keys and set new flag0 and other live flags0;
historical spending/errors remain recorded, not retrospectively authorized.

Current bounded native report is
`artifacts/g006-native-mock-remediation-4436a185f5866e1d858fd2b1.json`: six receivers/
tracks,10steady, seven captions/timelines each, seq6, selected losses
`[8,0,0,28,0,0]`; empty failures/cleanup and quiet outer stderr/fixture log,
owned teardown. No top-level unraisables array is present; nested pre-report GC
observations do not guarantee universal FFI disposal. Budget0/sourcecap90.
New private browser JSON `artifacts/g006-browser-results.json` has two passes,
suite11787.919ms,0skip/flaky/fail; an earlier RTC command lacked explicit opt-in
and failed connection with one skip, not a flaky/new-code failure. Owned SFU was
removed. Existing GUI artifacts stay private. Original DB full baseline rows
remain unchanged (2events/6sessions/3questions/0invites, integrityOK/FK0).
