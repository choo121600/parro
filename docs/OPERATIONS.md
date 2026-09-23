# Parro Operations

Reliability is Parro's #1 decision priority (Reliability > Latency > Quality >
Simplicity > Cost). This doc covers the reliability + security posture. The logic
below is implemented and unit-tested; running it against a live event additionally
requires provider credentials + a running LiveKit server.

## Reliability (spec §17)

- **Auto-reconnect** (`app/reliability.py:ReconnectPolicy`): exponential backoff
  (`base_delay * factor^(n-1)`, capped at `max_delay`, bounded by `max_attempts`).
- **Status board** (`StatusBoard`): every client surfaces microphone / AI provider /
  media server / audience-count status.
- **Graceful degradation** (`DegradationController`): if the audio path fails but
  captions still flow, the audience experience degrades to **text-only** rather
  than going dark. Captions are delivered over the app WebSocket independently of
  the LiveKit audio track, so a media/provider audio failure never blanks captions.

## Measurement (spec §16)

`app/metrics.py` records latency samples (time-to-first-caption, time-to-first-audio,
time-to-stable-sentence) and reports **distributions (p50/p95)** — the ~2–4s latency
figure is a target, not a binary pass/fail (fact-latency-priority). `terminology_accuracy`
is a best-effort quality signal (fraction of registered glossary terms present in
output), not a gate (fact-glossary-scope).

> Running these harnesses against a live event (real p50/p95, real terminology
> rates) requires a live provider + LiveKit and is performed during a live dry-run.

## Security posture (spec §18)

Enforced defaults (`app/config.py:Settings.security_selfcheck`):

- [x] Provider API keys are **server-side only** — read from env, never returned to
      clients (`/readyz` reports only availability, never the key).
- [x] LiveKit access tokens are **minted server-side**; audience tokens are subscribe-only.
- [x] Event IDs and join tokens are **non-enumerable** (`uuid4().hex` / `secrets.token_urlsafe`).
- [x] Audience microphones are **OFF by default**; a Q&A voice mic opens only after
      moderator approval.
- [x] Audio is **not stored** by default; **recording is opt-in**.

Run the self-check in CI/boot: `Settings.from_env().security_selfcheck()` must return `[]`.

## Privacy disclosure

Depending on the configured AI provider, event audio may be transmitted to an
external API for translation. Operators MUST disclose this to participants (see `NOTICE`).

## Deployment

`cp .env.example .env` (add `OPENAI_API_KEY` or `GEMINI_API_KEY`), then
`docker compose up` (backend + frontend + self-hosted LiveKit + SQLite volume).
