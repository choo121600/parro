# Parro Architecture

Readiness statements are anchored to the **G006 PRE-REVIEW CHECKPOINT**. Canonical
goals/ledger referenced in [Validation](VALIDATION.md) hold the definitive current
decision; local review approval cannot substitute for required field evidence.

The approved event UX/audio plan separates a usable Stage 1 from verified live
interpretation in Stage 2. Requirements clarity is not provider feasibility or
capacity evidence.

## Stage 1 runtime

- **Three React entry points:** organizer, speaker and audience. Shared typed
  same-origin `/api` transport, cancellation and responsive styles. Public URLs
  contain only event join tokens and stable room IDs; speaker secrets use URL
  fragments and are exchanged for scoped cookies.
- **FastAPI:** explicit administrator, speaker and audience authorization. Role
  headers select a session cookie; stored role/scope is authoritative. Mutations
  check allowed Origin and CSRF. Unsupported legacy privileged endpoints are not
  retained as unauthenticated alternatives.
- **Authentication:** Argon2id administrator password hash from server configuration,
  random hashed session tokens, expiry, credential fingerprint invalidation and
  revocable room-bound speaker invitations. No default password or public signup.
- **SQLite:** existing events/sessions/participants/questions are preserved.
  Additional access and question metadata tables hold new concepts without
  guessing legacy nickname or timestamp values. Event plus user-selected rooms
  are created atomically; IDs do not change when a speaker changes.
- **Question worker:** source acceptance and translation are separate. An
  actor/request ID uniqueness constraint provides retry idempotency. A bounded
  consumer recovers pending English/Korean translations, performs network work
  outside the DB lock, and records failure without losing the question. Hiding a
  question cannot be undone by a late provider result. No key means unavailable,
  not a development imitation of translation.
- **One process owner:** the application uses one SQLite connection guarded for
  request/background operations. Do not run multiple app workers until ownership
  and the translation scheduler are explicitly redesigned.

## Stage 2 implementation and remaining evidence

`rooms/service.py` persists control epochs, bounded per-epoch command history,
60-second delegated-control leases and 15-second source leases. Frame input alone
renews source liveness; late provider/playback guards cannot keep a disconnected
microphone alive. Restart fences all previous sources. SQLite transaction cleanup
is protected from socket-task cancellation.

`rooms/runtime.py` owns bounded in-memory PCM and three queued utterance candidates
per room. It checks frame/sample continuity and real-time upload bounds, resamples
through the official LiveKit SDK, and fences every provider/media emission.
`translation/providers/openai_timed.py` uses native Whisper word times, contextual
indexed language labels, existing text translation and raw-PCM speech synthesis.
No majority-language, script-only or all-TTS fallback exists. `media/live.py`
publishes two guarded, ordered programs through the official SDK.

Browser AudioWorklet capture and selected-language subscription live in
`shared/audio.ts`; `RoomAudio.tsx` keeps input, control, provider, media and
playback states distinct. Listener grants deny publication and data publishing.
Caption queues are bounded; slow consumers receive an explicit gap.

The acceptance contract remains:

1. Authenticated microphone PCM with source-generation fencing and one active
   source per room. Access, control epoch, source generation and browser view
   generation are separate concepts.
2. Timed English/Korean spans including intra-utterance code-switching. Provider
   word/phrase timing or validated alignment must identify exact original slices;
   a chunk's majority language cannot meet that contract.
3. A per-language ordered timeline: listener-language spans use original audio;
   other spans use translated speech. Later original speech cannot overtake a
   slow earlier translation. One serial chunk-preparation producer uses bounded
   segment preparation, emits producer-owned confirmed captions before waiting
   on audio queues, and feeds two independent capacity-one language FIFO workers.
   Whole input chunks are acknowledged only after preparation and both language
   outcomes finish; task/queue bounds and generation/cancellation guards remain.
4. Two server-published LiveKit output programs per room (English/Korean), with
   subscribe-only listener access. Translation is per segment/language, never per
   listener. Captions/state are distinct from actual media playback.
5. Operator-owned control with explicit delegation/revocation. Room switches and
   revocation discard stale frames, callbacks, captions and audio.
6. Public HTTPS, reachable RTC/TURN, actual mobile microphone/playback, degradation,
   reconnect, and three-room/450-media-subscriber evidence.

Actual synthetic provider probes cover three EN/KO/EN cases and both routing
branches. A separate native receiver consumed actual local RTC frames. Neither
proves human-reviewed acoustic alignment, physical mobile playback, public ICE/TURN
reachability or 450-subscriber capacity. Runtime `server_processing_seconds` starts
at utterance-boundary acceptance and ends after playout; it is not end-to-end
mouth-to-ear latency. No incompatible fallback may silently shrink the scope.

Known media-only outages produce explicit language gaps while captions continue;
successful subsequent publication clears that language's degraded state. Native
publish cancellation clears only its own language queue, while source reset or
revocation fences and clears both. The focused scheduling/health/caption delta
has 50 focused union passes (1.99s, 19 warnings; session-local artifact 895) and
architect-23 CLEAR/APPROVE for P1 plus three P2 findings, not full-goal approval.

`tests/load/app.py` creates a dedicated single-process, fresh in-memory three-room
fixture using real application auth/Origin/control routes and explicit SFU
configuration. Its lifespan temporarily binds/restores process auth/origin
environment: never co-host it with production apps or real SQLite. The native
`tests.load.room_load` driver verifies decoded selected-language media and caption/
server-timeline metadata, not physical per-utterance acoustic sequence. Spectral
tones establish room/language identity only. Setup and server queue/preparation/
playout p50/p95 are clock-scoped metrics; send-to-receipt and mouth-to-ear remain
unavailable. The latest six-receiver mock smoke has clean native finalization.
Selected-track SDK RTP counters are available, not network-link measurements.
The corrected mock identity gate requires contiguous >=100ms energized 5ms RMS
blocks before the unchanged 65% spectral classification. Short decoder boundaries
provide no identity/freshness; sustained wrong-room/language/noise still reject.
The source fixture is unchanged. Load preparation is **IN PROGRESS** pending
fresh generation-3 boundary reviews, quality gate and field handoff; see [Validation](VALIDATION.md).

G005 repairs freeze approval caps and pin SHA/WAV/PCM from one byte snapshot;
all owners join cleanup under repeated cancellation, both provider SDK clients
close, native connection cleanup drains under shielding, and terminal browser
Listen failure supports a fresh retry. Per-attempt native connect timeout is not
a hard total deadline; public disconnect has no FFI-wrapper disposal API. Fake
tests model ownership; actual native cleanup proves only the bounded run scope.
Implementation/parent verification is not fresh-cohort approval.

G006 acquires provider SDK HTTP transport ownership before full-pair transfer and
joins every closer. Native secondary source/disconnect/late-connect errors retain
structural causes/groups rather than notes/first-error-only reporting. Bounded
active outcome holders capture errors at the operation before gather cancellation
can lose cached late-close failures. Parent focused/offline/native checks exist;
generation-3 approval does not. This is ownership evidence, not universal FFI
wrapper disposal or a hard total native-connect deadline.

Recording, voice Q&A, schedules and languages beyond English/Korean are excluded.
Latency p50/p95 and capacity are measured outputs; 2–4 seconds is a target only.
