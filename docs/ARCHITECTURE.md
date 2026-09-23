# Parro Architecture

Derived from the crystallized deep-interview spec and the ralplan consensus plan
(`.gjc/_session-*/specs/deep-interview-parro.md`, `.gjc/_session-*/plans/ralplan/`).

## Components

1. **Translation Pipeline** (`backend/app/translation/`) — provider-abstracted
   EN↔KO engine. `base.py` defines the `TranslationProvider` interface and the
   four-event contract (`partial_transcript`, `translated_partial`,
   `translated_final`, `audio_chunk`). Adapters: `providers/openai.py`,
   `providers/gemini.py` (S2S), plus a composable STT→LLM→TTS path and a
   deterministic `MockProvider` (Phase 1). A provider-independent
   `TranslationSegment` state machine applies meaning-safety hold + glossary +
   incremental captions.
2. **Media Broadcast** (`backend/app/media/`) — LiveKit audio track publish
   (translate-once → broadcast-many) + app WebSocket for captions/state.
3. **Event/Session Backend** (`backend/app/{api,events,rooms}/`) — event >
   multiple sessions, SQLite persistence, WebSocket gateway.
4. **Role Clients** (`frontend/{organizer,speaker,audience}/`) — three responsive
   SPAs, browser-first, QR join.
5. **Bidirectional Q&A** (`backend/app/qna/`) — free public text thread (MVP gate)
   + experimental moderator-approved voice reverse.
6. **Glossary** — per-event manual terms, instruction + confirmed-segment
   post-processing injection, best-effort.

## Key ADRs

- **ADR-1** Provider abstraction; hard criterion = translated-text exposure;
  primary chosen by Phase-1 spike, composable fallback.
- **ADR-2** LiveKit audio + app WS captions; server-side token minting.
- **ADR-3** SQLite (`aiosqlite`), event > sessions, durable checkpoint for reconnect.
- **ADR-4** Provider-independent `TranslationSegment` state machine
  (`partial→risk_check→hold→confirmed→tts`); meaning-safety > latency.
- **ADR-5** Three separate responsive SPAs; browser-first; no install.
- **ADR-6** Fixed neutral TTS voice per language.
- **ADR-7** translate-once invariant: one `TranslationSession` per
  (session, target_lang) → N-way fan-out.

## Decision priority

Reliability > Latency > Quality > Simplicity > Cost.
