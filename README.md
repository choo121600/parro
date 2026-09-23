# Parro

**Open-source live interpretation for multilingual events.**

> Speaker speaks naturally. Everyone listens in their own language.

Parro is a self-hostable, provider-neutral real-time AI interpretation platform
for conferences, meetups, and workshops. One speaker → many listeners (1:N), with
a reverse Q&A channel. Attendees join in the browser via QR — no app install.

MVP scope: **English ↔ Korean**, 30–150 concurrent listeners, browser-first,
BYOD + personal earphones. Apache-2.0.

## Status

Early scaffold. Built via a gated pipeline: deep-interview spec → ralplan
consensus plan → approved execution. See `.gjc/_session-*/specs/` and
`.gjc/_session-*/plans/ralplan/` for the crystallized requirements and plan.

Implementation follows the plan's phases:

| Phase | Scope | State |
|-------|-------|-------|
| 0 | Repo skeleton, tooling, provider interface | in progress |
| 1 | Translation core (state machine, hold, glossary, mock) + provider spike | planned |
| 2 | 1:N broadcast (LiveKit audio + WS captions) | planned |
| 3 | Event UX (backend + admin/speaker/audience clients) | planned |
| 4 | Bidirectional Q&A (text gate + experimental voice) | planned |
| 5 | Production hardening | planned |

## Architecture (key decisions)

- **Provider abstraction** (`backend/app/translation/base.py`): S2S *or* composable
  STT→LLM→TTS behind one interface. **Hard selection criterion: the provider must
  expose translated text** (needed for meaning-safety hold, glossary, captions).
- **Emission**: incremental captions + TTS on confirmed text; high-risk spans
  (e.g. Korean sentence-final negation) and glossary terms are held until stable.
  **Meaning-safety > latency** (~2–4s perceived latency is a target, not a hard cap).
- **Media**: LiveKit audio track (translate-once → broadcast-many) + app WebSocket
  for captions/state. Auto-reconnect + graceful degradation (captions continue if
  audio fails).
- **Persistence**: lightweight SQLite; one event contains multiple sessions.
- **Clients**: three responsive SPAs — admin / speaker / audience.

## Quick start (self-host)

```bash
git clone <repository>
cd parro
cp .env.example .env   # add OPENAI_API_KEY or GEMINI_API_KEY; keys stay server-side
docker compose up
```

### Backend dev

```bash
cd backend
uv sync --extra dev        # or: pip install -e ".[dev]"
uv run --extra dev pytest -q   # 31 key-independent unit tests (no API key needed)
uv run uvicorn app.main:app --reload
```

### Try the live EN<->KO translation (needs a provider key)

Put `OPENAI_API_KEY=sk-...` in `.env` (kept out of git), then:

```bash
cd backend
set -a && . ../.env && set +a          # load the key into the env (never committed)

# 1) Provider spike — real EN<->KO translation + latency (p50/p95), text-exposure check
uv run python -m app.spike

# 2) Live integration test (skipped automatically when no key is set)
uv run --extra dev pytest tests/test_openai_live.py -q

# 3) Whole service end-to-end — text Q&A is translated by OpenAI
export PARRO_DB_PATH=/tmp/parro.db
uv run uvicorn app.main:app --port 8099 &
curl -s localhost:8099/readyz            # -> provider_credentials_available: true
# create event -> session -> join -> post a Korean question and watch it come back in English
```

With the whole stack (adds the frontend + self-hosted LiveKit): `docker compose up`,
then open http://localhost:5173/organizer/ , /speaker/ , /audience/ .

> The provider spike validates the composable translation path (OpenAI exposes the
> translated text, so meaning-safety hold + glossary + captions work on top). The
> real-time **audio** path (mic STT + speech TTS + LiveKit 1:N broadcast) is the
> next layer and additionally needs a running LiveKit server.

## Privacy

Depending on the configured AI provider, event audio may be sent to an external
API for translation. Operators must disclose this. Audio is not stored by
default; recording is opt-in. See `NOTICE`.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.
