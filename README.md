<p align="center">
  <img src="docs/assets/parro-logo.png" alt="Parro logo" width="160" />
</p>

<h1 align="center">Parro</h1>

<p align="center">
  Browser-first English ↔ Korean interpretation for events,<br />
  with organizer, speaker, and audience interfaces.
</p>

<p align="center">
  <a href="docs/GUIDE.md">한국어 운영 가이드</a> ·
  <a href="docs/ARCHITECTURE.md">Architecture</a> ·
  <a href="docs/OPERATIONS.md">Operations</a> ·
  <a href="LICENSE">Apache-2.0</a>
</p>

## Current capabilities

The first delivery stage is event operations: administrator login, persistent
configurable rooms, public event/room QR links, revocable speaker invitations,
and text questions with automatic moderation lists. Room IDs and QR links remain
stable when speakers change. The existing `airflow asia meetup` data is retained.

The primary audience output is live text captions: each listener sees the
speech in their chosen language (original for same-language spans, translation
otherwise), with an optional original-text view and a full-screen display mode. While the
speaker is talking, the open sentence appears as a faint draft (short-window
`gpt-4o-mini-transcribe` plus a throttled draft translation) and is replaced by
the confirmed caption when the utterance ends; `PARRO_DRAFT_CAPTIONS=0` turns
drafts off. Captions never wait for speech synthesis or audio playout.
The audio path includes browser PCM capture, explicit operator/delegated control,
timed English/Korean interpretation and, optionally for listeners, two ordered
LiveKit audio programs.
A connected socket is not an active interpretation session: microphone input,
AI processing, media transport and browser playback have separate states.
Missing provider/media configuration is explicitly unavailable.

Public HTTPS, human-reviewed mixed-language alignment, physical mobile operation,
and **three rooms × 150 listeners (450 total)** still require acceptance evidence.
Synthetic provider probes and local RTC reception are not substitutes.
These are requirements, not measured capacity claims. Event room names/counts
are configurable; that does not promise arbitrary concurrent capacity. The
2–4 second latency target is not a guarantee. Recording, voice Q&A, schedules,
and additional languages are out of scope.

## Local Docker setup

```bash
cp .env.example .env
cd backend
uv sync --extra dev
uv run python -m app.admin
```

The last command prompts for a password (at least 10 characters) without putting
it in shell history. Set `PARRO_ADMIN_USERNAME` in `.env` and copy the generated
`PARRO_ADMIN_PASSWORD_HASH='...'` line there. Keep the single quotes: Argon2 hashes
contain dollar signs that Compose would otherwise interpolate. There is no
built-in administrator password, public signup, or first-visitor administrator.
Missing credentials leave the service closed with an administrator setup notice.

From the repository root:

```bash
docker compose up --build -d
```

Open **http://localhost:43173/**. Development ports:

| Service | Host port |
| --- | --- |
| Website | 43173 |
| API diagnostics | 43800 |
| LiveKit HTTP/WS | 43780 |
| RTC TCP | 43781 |
| RTC UDP | 43782 |

Configure `PARRO_WEB_PORT`, `PARRO_API_PORT`, `PARRO_LIVEKIT_PORT`,
`PARRO_RTC_TCP_PORT`, and `PARRO_RTC_UDP_PORT` in `.env` to avoid collisions.
The website calls same-origin `/api`; Vite proxies it to the internal backend.
Do not set a separate public API URL in the browser. RTC listener and published
ports match; internal frontend/backend ports remain 5173/8000.
For audio, configure `OPENAI_API_KEY` and LiveKit credentials. Compose derives
the local browser media URL from `PARRO_LIVEKIT_PORT`; set
`PARRO_LIVEKIT_PUBLIC_URL` to the browser-reachable WSS URL for public HTTPS.
Keep the backend's internal `LIVEKIT_URL=ws://livekit:7880` in Compose.

`PARRO_PUBLIC_URL` can be empty for local Compose. For a public deployment it must
be the exact HTTPS browser origin (scheme, host, and any nonstandard port).
Cookies use HttpOnly/SameSite, with Secure on HTTPS. Mutations require the allowed
Origin and CSRF token. Role headers only select a cookie; they do not grant roles.
The development Compose stack is not a production HTTPS deployment.
The separate production stack and required DNS, TLS, TURN and database-owner
handoff are documented in [Operations](docs/OPERATIONS.md#production-deployment-prerequisites).

### Using an event

1. Sign in as organizer and reopen an existing event or create one with named
   rooms. The selected event/room is kept in the URL across refreshes.
2. Share the event QR for room selection or a room QR for direct entry.
3. Issue a speaker invitation from a room. Its secret is shown only when
   issued and exchanged from a URL fragment into a scoped session cookie.
   Revocation also invalidates existing speaker sessions. Never share this link
   as the audience QR. The invitation covers every room of the event: the
   speaker can switch rooms from the speaker page, which ends the previous
   room's microphone and session.
4. Audience members choose English or Korean without creating an account. A
   nickname is required only when submitting a question. Failed submissions
   retain their text; retrying the same request does not duplicate it.
5. Organizer and speaker lists refresh automatically. Only the organizer can
   hide a question; questions and privileges cannot cross room boundaries.

Text questions are stored before external translation starts. With
`OPENAI_API_KEY`, the worker creates English and Korean versions, including for
mixed-language input. Without a key, translation is explicitly unavailable;
there is no fake translated response. Translation failure does not lose the
question, and pending work is recovered after restart. Speaker/organizer lists
indicate translation status.

### Microphone and interpretation

1. The invited speaker selects **Connect microphone** and permits capture.
   Received sample counts indicate actual PCM delivery, not successful AI output.
2. The organizer starts/stops interpretation or explicitly delegates control to
   that room's active speaker. A speaker invitation alone does not grant control.
3. Audience members select a language and **Listen**. If autoplay is blocked,
   use the same button again to permit playback. Changing room/language immediately
   stops the old playback; select Listen in the new view.
4. Reclaiming control preserves a valid microphone. Revoking/reissuing the
   invitation ends the old speaker's microphone and permissions. Network reconnects
   have bounded retries; an expired source requires reconnection and operator start.

Audio remains in memory. The server normalizes PCM to 24 kHz mono, uses bounded
utterance candidates (maximum eight seconds), and verifies native word timing
before contextual English/Korean labeling. Listener-language spans retain source
PCM; other spans use translated speech. Later source spans cannot overtake earlier
translations. Unknown/invalid timing fails explicitly rather than guessing.
TTS/media-only errors preserve confirmed captions; total transcription failure
stops and fences the source. Native timing still needs human-reviewed alignment
validation, especially borrowed terms and rapid code-switches.

### Credential recovery and persistence

Generate a new hash with `uv run python -m app.admin`, replace the server-side
hash, and recreate the backend with `docker compose up -d --force-recreate backend`.
Existing administrator sessions are invalidated when the configured credentials
change. Passwords, API keys, and invitation secrets must not be committed or logged.

SQLite lives in the `parro-sqlite` volume at `/data/parro.db`. Back up the database
using SQLite's backup API before deployment changes. Never use `docker compose
down -v` or volume pruning to fix an application problem: those delete event data.

## Development and verification

Backend:

```bash
cd backend
uv sync --extra dev
OPENAI_API_KEY= GEMINI_API_KEY= PARRO_RUN_LIVE_PROVIDER_TESTS=0 PARRO_RUN_LIVE_AUDIO=0 PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=0 PARRO_LOAD_LIVE_AUTHORIZED=0 uv run --extra dev pytest -q
uv run uvicorn app.main:app --reload
```

Set administrator variables and `PARRO_WEB_ORIGIN=http://localhost:5173` in the
backend shell for local Vite development. These variables are not automatically
loaded from the repository `.env` outside Compose.

Frontend:

Use Node **22.22 or newer** (required by the current media SDK dependency tree).

```bash
cd frontend
npm ci
npm run dev
npm run build
npm run test:unit
npm run test:types
npx playwright install chromium
npm run test:e2e
npm run test:audio
```

The browser test configuration uses isolated temporary SQLite, test-only
credentials, empty provider keys, and ports 44173/44800. The separate microphone
transport suite uses a deliberately invalid provider key, keeps interpretation
stopped, and exercises Chromium-emulated capture without AI calls. It never adds fixtures
to the real meetup volume. Unit/mock/browser tests do not prove provider audio,
physical mobile playback, public-network ICE/TURN, or 450-listener capacity.
Live provider experiments can incur costs and must be run intentionally.
G007 addresses the legacy key-only skip defect: default runs must skip both
`test_openai_live.py` and `test_openai_audio_live.py`, even with an inherited key,
unless exact `PARRO_RUN_LIVE_PROVIDER_TESTS=1` and a nonblank `OPENAI_API_KEY` are
present. Parent verification is pending; no G007 pass count is claimed here.
The flag is technical opt-in, not paid/public/450/physical-test authorization.
Only after separate provider/cost approval, from `backend/` with the approved key
supplied securely in the environment, use the narrow legacy smoke command:
`PARRO_RUN_LIVE_PROVIDER_TESTS=1 uv run --extra dev pytest -q tests/test_openai_live.py tests/test_openai_audio_live.py`.
With an explicitly configured real key, the bounded synthetic mixed-language probe
is `PARRO_RUN_LIVE_AUDIO=1 uv run --extra dev pytest -q tests/test_mixed_audio_provider.py`
from `backend`. Its audio exists only in memory; generated clauses are not a
human-reviewed corpus or physical microphone evidence.

With the local LiveKit service running, `PARRO_RTC_E2E=1 npm run test:rtc`
verifies decoded Chromium reception of distinct synthetic English/Korean tones,
language-switch teardown and empty-room isolation. It is disabled by default,
restricted to loopback, uses isolated SQLite and never starts AI interpretation.
Audio stays in memory. This test permits autoplay explicitly; it does not prove
physical audibility, mobile autoplay, public-network reachability or provider
end-to-end latency.

For a bounded local transport load probe, install a checksum-verified official
LiveKit `lk` CLI and supply its absolute path. From `backend`, with the local
development LiveKit credentials:

```bash
LIVEKIT_API_KEY=devkey LIVEKIT_API_SECRET=secret \
  uv run python -m tests.run_media_load --run \
  --url ws://localhost:43780 --lk-cli /absolute/path/to/lk \
  --subscribers 10 --duration 5 --num-per-second 10
```

Omitting the last three options requests three rooms × 150 Go SDK clients for
20 seconds after connection ramp-up. Each receives both language tracks:
450 clients means **900 audio subscriptions**, not 450 selected-language browsers.
The runner uses fresh media-room IDs, no application database or AI provider,
in-memory tones, bounded cleanup and a 1.5 GiB combined CLI memory guard. Raw CLI
receipts distinguish actual received media from signaling-only connections.
Same-host synthetic load does not establish public-server capacity or speech latency.

The app-integrated driver is `backend/tests/load/room_load.py`, using a dedicated
fresh-memory test app, three sources, selected-language native RTC receivers and
captions. See [isolated setup and approval bounds](docs/OPERATIONS.md#isolated-app-integrated-load-fixture)
and the [AC validation matrix](docs/VALIDATION.md). At the **G006 PRE-REVIEW CHECKPOINT**,
preparation was **IN PROGRESS**; canonical goals/ledger referenced in Validation
determine the current decision, not this checkpoint summary:
the corrected 6-receiver/10-second mock profile passes with clean teardown and
positive selected-track SDK RTP counters, including nonzero packet loss (not
zero-loss evidence). Generation-2 residual cleanup findings led to G006 repairs;
fresh generation-3 cohort, quality gate and
field handoff remain pending. Neither
that smoke nor offline tests prove public/provider/physical/450 capacity.

**G008 PRE-REVIEW localhost checkpoint:** fresh Node22.22 types/unit14/build,
normal E2E2, emulated mic1 and local RTC2 passed; the bounded mock profile received
30 selected tracks with captions for 30 steady seconds (nonzero SDK packet loss).
RTC stderr retains a publisher “wrong state: closed” diagnostic, not zero-error
proof. See [exact receipts/caveats](docs/VALIDATION.md#g008-pre-review-localhost-checkpoint).
Additional private trace-always UI capture passed normal2 and emulated mic1;
the failed scratch-config cwd attempt remains recorded as harness setup evidence.
Observed native pre-report GC is not deterministic FFI disposal or shutdown proof.
Localhost suffices for local development, not public/provider/human/physical/mobile
or 450×1800s acceptance. Same-source cohort join/native checkpoint remain pending;
canonical goals/ledger determine subsequent readiness, not this pre-review note.

**G009 PRE-REVIEW:** original G008 transcripts remain frozen; five corrected
copies only omit prohibited empty optional assertions. Owned-process cleanup
helper tests10 and fresh local RTC2 passed with observed descendants joined;
unsampled double-fork escape is not guaranteed. G009 active/G008 review-blocked
at this checkpoint; fresh generation-8 join pending. [Receipts and limits](docs/VALIDATION.md#g009-pre-review-evidence-and-owned-process-checkpoint)
are local evidence, not public/physical/provider/450 acceptance or approval.

**G010 PRE-REVIEW:** generation-8 capture/report I/O finding led to independently
collected finalization errors; helper23/local RTC2 passed with owned cleanup.
G010 active/G009+G008 review-blocked at this checkpoint; fresh generation-9 review
pending. [Exact receipts/OS limits](docs/VALIDATION.md#g010-pre-review-capture-and-report-finalization-checkpoint)
remain local captured evidence, not a portable product feature or field approval.

The production proxy regression is also opt-in. Build `parro-production-backend`
and `parro-production-frontend` using their production Dockerfiles, then run
`PARRO_RUN_PRODUCTION_PROXY=1 uv run --extra dev pytest -q tests/test_production_proxy.py`
from `backend`. It checks redirects, static assets, compression, secure cookies,
Origin enforcement and WebSocket authentication through TLS using a temporary
local CA and tmpfs database. It never mounts the meetup volume; local CA success
is not public ACME or external-network evidence.

## Privacy

Text questions and, when real audio is enabled, speech can be sent to the
configured external AI provider. Operators must disclose this before use.
Questions/nicknames and event metadata persist in SQLite; application audio
recording is not provided. See `NOTICE` and `docs/OPERATIONS.md`.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
