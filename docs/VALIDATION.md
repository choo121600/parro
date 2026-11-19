# Acceptance validation matrix

## Scope and status rules

**Checkpoint scope:** Readiness/status prose in this document is anchored to the **G006 PRE-REVIEW CHECKPOINT**, before generation-3 cohort launch, not a timeless current decision. For the definitive current decision, consult canonical `goals.json` and `ledger.jsonl` in the session ultragoal directory named below. Later local review decisions do not replace mandatory public/device/consent/450×1800s field evidence. No future approval or completion is asserted here.

**G007 PRE-REVIEW verification checkpoint:** Critic20 ITERATE identified legacy key-only skips. The repaired guard requires exact `PARRO_RUN_LIVE_PROVIDER_TESTS=1` **and a nonblank key**. Parent proof below is local verification, not cohort/gate/completion or pause evidence. At this checkpoint G004/G006 are complete, G005 natively superseded with original B1–B5 audited, G007 active and G002/G003 blocked; latest terminal critic ITERATE/resolvable classification prevents human-only pause. Canonical goals/ledger determine subsequent current decisions. Older checkpoints and mandatory field proof remain unchanged.

Mechanically read `artifacts/g007-provider-fence-report.xml`:13cases/**11passed/2skipped**,0errors/failures, XML2.099s versus parent stdout2.10s. `artifacts/g007-api-offline-report.xml`:329cases/**325passed/4skipped**,0errors/failures, XML8.325s versus stdout8.34s/32warnings. The11 boundary regressions collect the real two legacy modules in fresh processes with providers replaced before collection and dummy credentials only: missing/empty/0/false/true/01/space flags or absent/blank key yield2skips/zero fake constructor calls; exact1+dummy key yields2passes against mocks only (six constructor/method events), no real provider. Full-suite skips are synthetic mixed live, legacy audio, legacy text and production proxy opt-in.

Parent commands from repository root: `uv --directory backend run --extra dev pytest tests/test_live_provider_optin.py tests/test_openai_audio_live.py tests/test_openai_live.py --junitxml=../artifacts/g007-provider-fence-report.xml`, then full `uv --directory backend run --extra dev pytest --junitxml=../artifacts/g007-api-offline-report.xml`. Both used explicit empty `OPENAI_API_KEY`, `PARRO_RUN_LIVE_PROVIDER_TESTS=0`, `PARRO_RUN_LIVE_AUDIO=0`, `PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=0`, `PARRO_LOAD_PROVIDER_MODE=mock`, `PARRO_RUN_PRODUCTION_PROXY=0`. Parent diff check passed. No frontend/native/proxy rerun: runtime/frontend/deploy code did not change; G006 receipts remain prior scoped evidence. Historical unauthorized incident, unknown request/retry/cost totals and failures are not erased or retrospectively authorized.

This matrix records the approved AC1–12 contract and the evidence actually available in this worktree/session. The controlling acceptance criteria and verification requirements are in `.gjc/_session-01a0fb2a-1925-710a-b49c-6f0968a80784/plans/ralplan/01a0fb2a-1925-710a-b49c-6f0968a80784/pending-approval.md` (lines 200–255). The canonical goals/ledger are under `.gjc/_session-01a0fb2a-1925-710a-b49c-6f0968a80784/ultragoal/`.

### G008 PRE-REVIEW localhost checkpoint

Inspected `artifacts/g008-frontend-package-verification.json` is an honest console transcription of session-local outputs1466/1467, not independent execution/manufactured runner JSON: Node22.22 types pass, unit14, build1.75s (569.10kB audio chunk/>500kB warning retained), normal E2E2/13.5s, emulated mic1/19.4s; provider keys empty/live flags disabled. Color warnings remain visible.

Additional trace-always UI evidence was needed because default normal/audio configs retain traces only on failure; the preceding console passes alone did not supply live-web gate artifacts. Fresh private `artifacts/g008-browser-ui/405ca773376920d788a89590/normal-runner.json` plus `normal/playwright-results.json`:2passes/0skips/0unexpected/0flaky,13288.088ms. `audio-runner.json` plus `audio/playwright-results.json`:1pass/0skips/0unexpected/0flaky,21676.155ms. Each of the three case directories under `{normal,audio}/test-output` retains original traceZIP/PNGs and all-context `automation-transcript.json`: room-count29 paired calls, three-room69, audio64;0failedActions/`assertions: []`, mechanical projections, not replay. Keep invitation-bearing evidence LOCAL PRIVATE.

Initial capture `artifacts/g008-browser-ui/f5e8461fef7a0f0ff8500400/normal-runner.json` failed before tests: scratch Vite cwd resolved to `/private/tmp`, npm ENOENT `/private/tmp/package.json`. Only scratch evidence configuration was corrected to explicit frontend cwd (captured `artifacts/g008-ui-evidence.config.mts`), not product code. Fresh2+1 passes supersede that setup attempt but do not erase it. Parent checked original three services running, read-only DB2events/6sessions/3questions/integrityOK/FK0, no owned `parro-g008` containers left.

Fresh actual RTC receipts `artifacts/g008-browser/2c70752764f7f04d9782ece4/{runner-results.json,playwright-results.json}`: exit0,2expected passes/0skips/0unexpected/0flaky, suite15804.005ms, cleanup_failures empty and owned SFU cleanup successful. Stderr retains color warnings **and** native “failed to negotiate the publisher … wrong state: closed”; passing tests are not silent/zero-error proof. Private `lifecycle-automation-transcript.json` and `rtc-automation-transcript.json` in that directory mechanically project actual traces (36/50 paired calls respectively,0failedActions,`assertions: []`), not replay or independent assertions. Invitation-bearing traces/captures remain LOCAL PRIVATE.

Actual `artifacts/g008-local-native-g008-d908e708f70d0e0774c14934.json` records three sources and30 authenticated selected-language native RTC+caption receivers,30selected tracks/30validated steady seconds, all30closed; each19captions/19timelines/lastseq18. Mock budget0/sourcecap90/RSS1024MiB/configured warmup30/drain15; driver stderr/fixture log empty, cleanup_failures empty. Final selected inbound SDK losses client0–29 are **[0,55,0,0,61,49,8,81,59,28,38,83,45,65,44,45,61,84,41,57,34,55,66,69,35,32,112,47,48,33]**, not zero loss; selected counters are not summed with room diagnostics. Configured warmup is not measured source duration. SDK payload counters are not physical-link bitrate; caption/timeline order and room/language spectra are not utterance acoustic-order or mouth-to-ear proof.

Localhost is sufficient for local development verification only. No public HTTPS/TURN, real-provider/human speech, physical mic/audibility/mobile or450×1800s acceptance is established. Parent will join a fresh same-source cohort before native checkpoint; this supplement claims no approval/completion. All prior checkpoints, incidents, failures, frozen reports and field obligations remain unchanged; canonical goals/ledger determine later current decisions.

Native `explicit_collection=true` and observed `unraisable_exception_types=[]` cover the run/pre-report collection only: not future interpreter shutdown, deterministic FFI-wrapper disposal or GC-as-fix. Quiet native diagnostics do not waive this boundary or the separate RTC diagnostic above. Same-source cohort remains pending.

### G009 PRE-REVIEW evidence and owned-process checkpoint

All G7 lanes joined: Cleaner blocked five empty optional `assertions` arrays (native validator confirmed); QA blocked npm-only timeout-tree handling. Architect approved historical scope but confirmed the advisory. G009 became active/G008 review-blocked; fresh generation-8 join pending, not approval/completion.

Manifest `artifacts/g009-automation-schema-remediation.json` records five new `*automation-transcript-schema-corrected.json` copies: all original actions/errors/sourceZIP digests preserved, only prohibited empty optional assertions key omitted, no assertions fabricated. Every original G008 file/invalid transcript remains unchanged. Native preflight corrected references have no artifact/schema errors but pending review status, not a valid gate. Sparse screenshot heuristic rejected roles1/room-config2; originals remain and an existing populated shared role-flow mobilePNG2 was bound for the same web surface without altering images. Invitation-bearing evidence stays LOCAL PRIVATE.

Captured helpers `artifacts/parro-g009-owned-process.py`, `test_parro_g009_owned_process.py`, `parro-g009-local-rtc.py`, `parro-g009-browser.config.mts` use a new owned session, observed PID/birth/ancestry/detached-group ownership, private regular capture files, independent termination/escalation/join, exact primary with structural secondary errors, delayed-monitor join and unique SFU-name registration before startup acknowledgment. `artifacts/g009-owned-process-final-report.xml`:10tests/10passes/0skip/error/failure, XML8.380s versus parent stdout8.41s. Tests cover actual child/grandchild inherited capture, detached/SIGTERM-ignoring and success-residual cleanup, primary cancellation/secondary errors, inert import, delayed-monitor drain and two mocked SFU partial-startup cases. Earlier8-test report (stdout14.18s/XML13.956s) remains historical.

Latest actual repaired RTC `artifacts/g009-browser/3af70a5d9891ef7fc5a7be0b/{runner-results.json,playwright-results.json}`:2passes/0skip/unexpected/flaky,20196.269ms/exit0;23tracked PIDs,remaining_owned empty,monitor/capture joined,cleanup errors empty,no escalations,SFU remove exit0. Latest stderr retains color warnings but no old closed-state diagnostic; this is not a product fix or universal silence claim. G008 diagnostic remains above. New lifecycle36/RTC51 paired-call projections have0errors and omit optional assertions, not invented assertions. Earlier G009642… two-pass/18204.907ms run predates partial-startup fix and remains history. G008 UI/types/unit/emulated mic/30receivers30steady receipts carry forward unchanged; native30 was not rerun.

Limits: arbitrary unsampled double-fork escape is not guaranteed; Darwin process birth uses second resolution; zombies are non-running, with OS reaping rather than direct grandchild waitpid; a hard total bound cannot also guarantee drain of arbitrarily blocking observation. No paid/public/physical/device/live-human/native-reconnection/450×1800s proof. Canonical goals/ledger determine later decisions; fresh generation-8 cohort remains pending.

### G011 stored-voice live verification (synthesized macOS TTS, not human/physical)

Corpus `artifacts/g011-stored-voice/corpus/` (private, gitignored): three macOS `say` renders, 24kHz mono S16, `room-a-en-ko-en.wav` (3.70s), `room-b-ko-en.wav` (4.20s), `room-c-en-ko.wav` (3.58s), each with intra-utterance EN/KO switching. Harness `python -m tests.stored_voice` publishes one fixture per room over loopback LiveKit, with one EN and one KO listener per room; `tests/test_stored_voice.py` passes offline.

The first live run (`live-report.json`, 12/40 attempts) exposed a product defect: whisper-1 returned only the Korean phrase of each code-switched utterance, and its span swallowed the English audio. Repair in `app/translation/providers/openai_timed.py`: after the whole-chunk request, energized gaps that the returned words leave uncovered are re-transcribed (at most 3 extra regions, so at most 4 STT requests per chunk). Fully covered chunks still cost exactly one request.

The post-repair live run (`live-report-2.json`, 24/28 attempts, 0 refused) gave `success=true` and `expectations_met=true`. All three rooms received the expected source-language order (en-ko-en, ko-en, en-ko), with translated captions and energized RTC audio for both listeners, cross-room isolation and clean teardown. Latency from end of utterance:

- first caption: p50 8.21s, p95 15.76s (n=3);
- translated playout start estimate: p50 10.79s, p95 17.30s (n=6);
- RTC energy onset: p50 12.18s, p95 17.79s.

With samples this small, p95 is effectively the maximum.

This misses the 2–4s target. Total live attempts this session: 36 of the 40 authorized. This is synthesized-voice evidence only; human bilingual speech, a physical mic and acoustic audibility (G002) remain unproven.

The joined generation-10 to generation-12 reviews led to these follow-up changes:

- Recovered gap words are now filtered with Whisper's own skip rule: a recovered segment is dropped only when `no_speech_prob > 0.6` and `avg_logprob <= -1.0`.
- Recovered words shorter than 0.02s are discarded before the merge, and recovered words labeled outside EN/KO are dropped after labeling. If span building still fails while recovered words are present, spans are rebuilt from the primary words and their labels, with no extra call. A primary word labeled unknown, or an empty primary group, still fails closed.
- Recovered words that duplicate the adjacent primary words are dropped.

- A recovery failure degrades to primary-only words with a code-only warning instead of stopping the room. Each degraded, skipped or partially dropped recovery increments the `recovery_degraded` event counter in `GET /api/rooms/{room_id}/state`. The count covers the current microphone connection, resets when a new connection opens, and can add two events for one chunk; it is not shown in the UI.
- Recovery is skipped when less than about 10s of the 30s per-chunk deadline remains (an 8s labeling reserve plus a 2s minimum recovery timeout). The runtime and the provider share that deadline through `TRANSCRIBE_TIMEOUT_SECONDS` in `app/translation/timed.py`.

These changes are verified offline only. The mock real-RTC run uses `TranscriptMockInterpreter`, which does not execute `openai_timed` recovery, so it proves only the harness and RTC path. `live-report-2.json` predates them: the remaining 4 of 40 authorized attempts are not enough for another live run, so no further live call was made. A stretched middle word can still hide a phrase; this remains a documented limitation.

### Korean confirmed-caption accuracy (synthetic TTS + pink noise, not human speech)

On whisper-1, Korean confirmed captions had a high error rate. In-container A/B on the production host: 8 Korean sentences × 2 voices, plus 4 mixed sentences × 2 voices, all through `transcribe()`. Results as character error rate (CER):

| Set | Before | After |
|---|---|---|
| Korean, 30 dB SNR | 0.15–0.17 | 0.046–0.056 |
| Korean, 10 dB SNR | 0.21–0.23 | 0.056–0.071 |
| Mixed EN/KO | unchanged | unchanged |

Two changes:

- **gpt-4o-transcribe text for single-language chunks.** One extra STT request runs concurrently with whisper. whisper-1 still gates speech and provides timing and spans.
  - Code-switched chunks keep whisper's text, because gpt-4o-transcribe translated or dropped the minority-language phrases. A gpt-4.1-mini span split failed verification on most mixed chunks and was removed.
  - Accurate text in the wrong script for the span language also keeps whisper's text.
- **Blank whisper word tokens are skipped.** whisper-1 emits `""` for the `%` in "30%". This used to void the whole utterance with `invalid_words`, which accounted for the before-change CER 1.0 maxima.

Added p50 latency is about 0.1–0.6s. One single-language outlier took 11.0s.

Noise guards (verified offline only; the production log has no caption history to replay):

- A chunk where whisper dropped any word as silence, noise or a known invented phrase keeps whisper's trimmed text. gpt-4o-transcribe returns no per-word speech scores, so its text would bring the noise back (`test_chunks_whisper_trimmed_as_noise_keep_whisper_text`).
- gpt-4o-transcribe text longer than 1.5× whisper's text plus 6 characters is treated as invented and whisper's text is kept, logged as `longer_than_speech` (`test_accurate_text_far_longer_than_whisper_keeps_whisper_text`).
- Drafts use the confirmed path's noise-adapted voicing threshold, `max(180 RMS, 2.5 × noise floor)`, passed with each pushed frame. Background noise above the fixed 180 RMS floor no longer produces draft captions. A flush at a pause is still transcribed regardless of level. Speech right at the threshold in a noisy room can be skipped, as on the confirmed path (`tests/test_draft_captions.py`).

### English caption translation and long-sentence segmentation (synthetic TTS + pink noise)

Same clips, production `translate()` path (gpt-4o-mini with preceding-utterance context). gpt-4.1 graded each English caption against the intended source sentence: meaning fidelity 1–5, plus a flag when a listener would be misled.

| Korean set | Mean score | Misleading captions |
|---|---|---|
| Perfect transcript (upper bound) | 5.00 | 0/8 |
| Perfect transcript cut in half, each half translated (second with the first as context) | 4.38 | 0/8 |
| 30 dB, before / after the STT change | 4.50 / 4.88 | 2/16 / 0/16 |
| 10 dB, before / after | 4.00 / 4.44 | 4/16 / 2/16 |

Mixed EN/KO: 30 dB 4.62 / 4.62, 10 dB 4.12 / 4.25. Remaining misleading captions come from misrecognized words (for example 배포→대표, rendered "representative pipeline") and whisper's hallucinated tails on noisy mixed chunks. Cutting a sentence in two costs about 0.6 points even with a perfect transcript.

Segmentation change in `app/rooms/runtime.py`: the chunk bound grew from 8s to 12s (`MAX_INPUT_SECONDS`). A chunk that reaches the bound is now cut in the middle of its latest pause of at least 0.15s, when that pause lies in the chunk's second half; before, it was cut exactly at the bound, often mid-word. This change is verified offline only (`test_a_sentence_reaching_the_chunk_bound_splits_at_its_latest_breath`).

Draft-aware endpointing (draft captions on): once a pause reaches 0.1s, the draft stream re-transcribes the utterance at once (`flush`, no full step needed). After 1.5s of speech, how long a pause ends the utterance depends on that draft, provided it covers the audio up to the pause:

| Draft at the pause | Pause that ends the utterance |
|---|---|
| Reads as a finished sentence (Korean ending 다/요/죠/까; English ends in `.!?` after a content word) | 0.4s |
| Reads as unfinished (connective ending, trailing comma, function word) | 1.5s |
| Has not caught up yet | 1.2s |
| Drafts off | unchanged: 0.75s, or 1.5s after a short fragment |

A breath mid-sentence therefore no longer splits the sentence unless it lasts 1.5s. Offline coverage: `test_draft_text_decides_how_long_a_pause_ends_an_utterance`, `test_runtime_pause_length_follows_the_draft`, `test_sentence_end_reads_the_draft_ending`.

Live check (`gpt-4o-mini-transcribe` drafts flushed at 0.1s of pause, audio paced in real time, run in the production backend container): 16 sentences (8 complete, 8 with a mid-sentence breath; Korean and English, two `gpt-4o-mini-tts` voices, 40 dB pink noise, 32 clips).

| Measure | Draft-aware | Previous fixed 0.75s rule |
|---|---|---|
| Pause until the flushed draft covers the speech (n=46) | p50 0.90s, p95 1.28s, max 1.58s | — |
| 1.0s mid-sentence breaths that split the sentence | 2/16 | 16/16 |
| 0.8s mid-sentence breaths that split the sentence | 0/16 | 16/16 |
| Sentence ends read as finished | 31/31 | — |
| Pause before a finished sentence is confirmed | mean 0.94s, p50 0.92s, p95 1.20s | 0.75s |

The draft round trip, not the 0.4s threshold, sets the confirmation delay, so a finished sentence confirms about 0.2s later on average than under the fixed rule (0.45s worst case); 1.2s caps the wait when the draft is late. Both remaining splits were the same English clause, which the draft model punctuated with a full stop ("…during the evening."). A 30 dB run was discarded: the harness gates speech on the fixed RMS threshold without the runtime's noise-floor tracking, so noise frames kept resetting the pause. Real human speech and noisy rooms remain unmeasured.

### G012 local capacity attempt (mock provider, loopback SFU)

Driver repairs in `tests/load/room_load.py`:

- `GATHER_ONCE` ICE avoids per-room fd exhaustion; the old hang at about 87 receiver `rtc.Room` objects (connection setups) hit macOS OPEN_MAX.
- A bounded setup watchdog fails explicitly with `listener_setup_watchdog_exceeded`.
- Receivers are sharded across worker processes (25 per worker), because SDK audio-event fan-out is O(N²) in one process.

All `tests/load` tests pass offline. Every attempt in `artifacts/g012-load/` is listed below in run order. The host is an M1 Pro laptop with a load average of about 34 on 10 cores. **None of the 1800s runs succeeded.** The artifacts record only the failure codes; CPU saturation is inferred from host load and worker CPU sampling, not recorded as a cause.

| Attempt (rooms×listeners×steady s) | Result |
|---|---|
| smoke 3×2×10 | pass. Run before the driver fixes. |
| probe 3×150×60 | hung at 87 setups. The orchestrator killed it at 1260s, so there is no driver report. This was the pre-fix fd exhaustion. |
| smoke2 3×2×10 | pass |
| probe 3×30×20 | 90/90 validated, 19.3s, then `steady_receiver_receipts_missing` |
| probe 3×20×20 | pass: 60/60 validated for 20s. This is the largest passing configuration. |
| probe 3×150×10 (sharded) | `listener_start_TimeoutError`, 0 validated |
| 3×20×1800 | `decoded_identity_missing_or_ambiguous_spectral_identity`, 0 validated |
| 3×20×1800 (retry) | 60/60 validated, then `steady_receiver_receipts_missing` after 227s of validated steady state |
| 3×10×1800 | 30/30 validated, then `steady_receiver_receipts_missing` after 61s |
| 3×150×1800 | `listener_setup_watchdog_exceeded`: 373 setups, p95 186s, 0 validated |

`connection_setup_seconds` includes worker spawn and queueing time. Driver-reported `cleanup_failures` were empty in every run that produced a driver report. For probe-150x60, only the orchestrator-level cleanup is known: no leftover containers or processes were observed. No `parro-g012` containers remained after any run.

Capacity is **not** demonstrated. The 3×150×1800 acceptance needs a dedicated load host with the SFU and generators separated (G003).

### G010 PRE-REVIEW capture and report finalization checkpoint

Generation-8 join: Cleaner PASS/QA passed, Architect P1 `G009-ARCH-B1` blocked capture/report I/O that could replace the primary error or drop secondaries. G010 active/G009+G008 review-blocked at this checkpoint; fresh generation-9 review pending, not completion/approval/pause. Every earlier source/receipt/invalid transcript, G008 SDK diagnostic and nonzero-loss result remains unchanged.

Captured local helpers `artifacts/parro-g010-owned-process.py`, `test_parro_g010_owned_process.py`, `parro-g010-local-rtc.py`, `parro-g010-browser.config.mts` independently collect both regular captures' seek/read/decode/close errors. Failed extraction records null output plus failure status, not fabricated quiet output; close error is retained with at most one bounded retry only while still open. Persistent OS failure is reported, not success. Both report prints are independent with structural failures and final private persistence attempt; exact primary/original cause and all secondaries remain, alongside observed process/monitor/SFU join.

`artifacts/g010-owned-finalization-report.xml`:23offline passes/0skip/errors/failures, XML14.213s versus parent stdout14.23s. Original10 cases remain unweakened; additions cover seek/read/decode, close before/after release, cancellation/timeout/existing cause plus signal-cleanup failure, two BrokenPipe prints and combined actual child-tree/mocked-Docker failure. These are local helper tests, not product/provider/field verification.

Actual `artifacts/g010-browser/e7a8e19f6f14e8a86fc6129f/{runner-results.json,playwright-results.json}`:2expected passes/0skip/unexpected/flaky,19161.445ms/exit0;23tracked PIDs/no remaining owned processes, monitor/capture joined,cleanup empty/no escalation/SFU remove0. Both stdout/stderr acquired, all seek/read/decode/close attempted, captures actually closed/output observed; both report prints attempted/completed. New lifecycle37/RTC51 paired-call projections retain0errors and omit optional assertions, not invented assertions. Latest stderr retains color warnings but no old closed-state diagnostic: no SDK fix/general silence claim. Core G008 UI/types/unit/mic/native30×30s remains carried evidence, not rerun here.

Last read-only DB2events/6sessions/3questions/integrityOK/FK0 and original three services running remain preservation evidence. Absolute `/tmp` source captures are local evidence, not a portable product feature. OS-failure/sampling/second-resolution-birth/zombie/observer-drain limits above still apply. No paid/public/physical/human/provider/native-reconnection/450×1800s acceptance; canonical goals/ledger determine subsequent decisions.

**Overall state:** Stage 1 (G001, AC1–8) is recorded complete. Stage 2 (G002) and public deployment/capacity (G003) are blocked/incomplete. AC8 has only its Stage 1 honesty condition complete; its Stage 2 observations are component-level. Preparation of the integrated load driver and this handoff (G004) is **in progress**, not verified. This document is not full-goal architect/QA approval. The focused ProductionSafety review covered only its stated configuration delta; it did not approve the aggregate goal.

Status meanings: **PASS (Stage 1)** means the stated Stage 1 behavior was verified, not that later-stage ACs are complete. **PARTIAL** means only a narrower component/Stage 1 condition is evidenced. **INCOMPLETE / UNMEASURED** means required proof has not been collected. **SKIPPED** is a test intentionally not run (including opt-in tests); it is not a pass. A failed or timed-out experiment is reported as failed/incomplete, never as a zero-media result unless its receipts prove zero reception.

Artifacts 425, 445, 448, 451, 455 and 458 below are **session-local result references**, not checked-in artifacts or public evidence. Ledger event IDs are durable audit references in the canonical session ledger. No secrets, tokens, question text, invite hashes, audio, or credentials are reproduced here.

Artifact 425 retained frontend bundle-size, development-key and color warnings. Artifact 458 retained all 16 backend fixture/deprecation warnings; none are waived by the pass counts.

Historical regression receipts include backend176/artifacts458/911/938, frontend543/913 and proxy920 (1 pass/8.11s). Artifact938 console reported265 passes/4skips/24warnings/7.31s; this is not frozen947 XML11.497s. Artifact913 retained bundle/HMAC/color warnings and one Vite WS ECONNRESET. Artifact936 normal-browser2 passes/14.8s and inspected traces/screenshots remain local private evidence. Current post-repair results and corrected loss counts follow; no historical run is relabeled or modified.

## AC1–12 matrix

### Current G006 residual-cleanup verification (fresh cohort pending)

Generation-2 joined source859: architect CLEAR for local scope, QA inconclusive on partial SDK setup, Cleaner BLOCK on partial factory ownership/native secondary-error notes/first-error reporting. G006 is active; G004/G005 are review-blocked. Earlier “generation-2 not run” statements below describe the prior G005 checkpoint, not current state. Generation-3 joined review/approval has **not** been established; no completion claim.

G006 repairs acquire SDK HTTP transport before full-pair ownership transfer and join all closers; native source/disconnect/late-connect secondary errors preserve cause/group structure, not notes. Bounded active outcome holders capture actual operation errors so gather cancellation cannot erase cached late-close failures. Initial focused receipts1231/1232 retained 1fail/155pass/27warnings/2.96s; after fixing root operation capture, fresh1234 has156pass/27warnings/2.60s. No errors were suppressed.

Mechanically parsed **offline** `artifacts/g006-api-offline-report.xml`:318tests,4skips,0errors/failures = **314passes**, XML7.921s; parent stdout1241 reports7.94s/32warnings. **Unauthorized provider incident:** initial full pytest inherited real `OPENAI_API_KEY` and actually ran two fresh paid provider tests (5.897s/1.663s). `artifacts/g006-api-report.xml`:318tests/316passes/2skips/XML14.054s; parent stdout1236:14.07s/32warnings. Authorization was absent; cost/retries unknown; not human mixed-language/acoustic proof. Ledger annotation1241 records the incident. Two earlier annotation attempts (wrong backend cwd, missing rationale) failed and `&&` prevented tests; retained. Subsequent commands explicitly cleared provider keys/live flags. Paid calls are not retroactively authorized or hidden in offline totals.

Current cached Node22.22 output1246: types/unit14/build/normal2(10.8s)/fakeMic1(17.2s) passed. First RTC command omitted `PARRO_RTC_E2E` opt-in, producing1ERR_CONNECTION_REFUSED failure/1skip; retained as setup failure, not flaky/new-code failure. Corrected explicitly enabled owned-SFU run `artifacts/g006-browser-results.json`:2expected/0unexpected/0skipped/0flaky, suite11787.919ms; selected-room/language test7118ms, mock-SDK lifecycle729ms. Private trace/3PNGs under `artifacts/g006-browser`; parent opened stopped/zero-mic lifecycle PNG, not physical audio. Owned SFU teardown true(output1250); older1053/G005 captures unchanged.

Mechanically inspected current `artifacts/g006-native-mock-remediation-4436a185f5866e1d858fd2b1.json`: success/exit0,3sources/6native receivers/6selected tracks/10validated steady seconds; all seven captions/timelines, lastseq6; deduplicated selected-RTP losses client0–5 **[8,0,0,28,0,0]**. Failures and cleanup_failures empty; actual argv/cwd/profile budget0/sourcecap90 included. Parent1248 complete outer stderr/fixture log empty, owned teardown true. There is **no top-level unraisables array**; nested `native_finalization.unraisable_exception_types=[]` covers observed pre-report collection only, not universal FFI-wrapper disposal. Null fields in old harness projections are not receipt proof. SDK counters are not physical network-link bitrate; ordering remains caption/timeline metadata plus spectral room/language identity, not utterance acoustics/latency/450 capacity.

Production backend rebuilt from correct context: `sha256:f0641fa686c6adf7ae4d9e0c9563abd12fcd1bdefe70739cd4559d0941993154`; owned actual local TLS proxy1pass/8.90s(output1252), ordinary bridge/local CA only, not public/egress proof. Current read-only DB audit preserves full original baseline rows:2events/6sessions/3questions/0invites, integrityOK/FK0; zero invites is vacuous persistence evidence. Original three dev services still running, probes gone, no original volume used by tests. Historical947/G005/900/916/930/450 evidence below remains frozen.

### Historical G005 checkpoint (superseded by current G006 receipts above)

Frozen QA-B1/ARCH-B5 correction: artifact938 client4 loss1, not all-zero. Frozen947 `artifacts/g004-native-mock-report.json` losses `[0,5,0,1,7,0]`,10 captions/timelines each,seq9. `artifacts/g004-api-report.xml`:265passes/4skips/XML11.497s, not historical938 console7.31s. Generation1 joined BLOCK remained; at this checkpoint generation2 had not run. These historical files/statuses are not current approval.

Current API `artifacts/g005-api-report.xml`: mechanically read 309 tests, 4 skips, 0 errors/failures = **305 passes**, XML elapsed **9.095s**. Parent stdout reports 29 warnings/9.11s; these are different receipts, not rounded XML relabeling. Focused union: 147 passed/24 warnings/3.50s. Initial 4 failures/143 passes are retained in session-local artifact 1048: two note assertions were strengthened to structural causes, the actual close-after-client-replacement bug was fixed by factory creation rather than reopening a closed interpreter, and fixture error-group identity assertion was corrected.

Current frontend Node 22.22 parent output 1053: types, 14 unit passes, build 1.38s, normal E2E 2 (11.8s), fake mic 1 (20.0s), RTC 2 (14.6s, including terminal Listen retry). Bundle >500k/color/short-test-HMAC warnings remain visible. Rebuilt production backend image `88c781329f68d375064036e8eba7cee45d37a540375d24e320cfb40c4c735652` and frontend `76f6a13f2dd778e1eebf7e8de02458ccb4307f4cf735a65682c584bc0327bf38`; actual proxy 1 pass/8.10s is local CA on ordinary Docker bridge, not public or egress proof. Cached no-pull SFU tag 1.13.7 was inspected at RepoDigest `6fd3b7088874c4d119160dd688798dfec852bc014786d392caad15f6f63912a3`; do not infer a digest from an older tag receipt.

Old GUI traces/screenshots contain a revoked invitation: **LOCAL PRIVATE**, not redacted telemetry; no uploads. Artifact files remain frozen and unchanged.

Additional current private browser/component retry receipt: `artifacts/g005-browser-results.json` records 1 expected pass, 0 unexpected/flaky/skipped, suite duration 10267.773ms (parent console10.3s; individual test4766ms). Trace and nonuniform screenshot are in `artifacts/g005-browser/audio-playback-listener-ow-03868-nnect-with-one-fresh-Listen/{trace.zip,test-finished-1.png}`. Parent inspected the image: audience Lifecycle room/Korean, microphone input0, finally stopped after cleanup, not physical audio. Initial capture commands failed npm EUSAGE then /tmp frontend-cwd ENOENT; explicit frontend webServer cwd/direct binary corrected execution, with failures retained rather than suppressed. This is component lifecycle/retry evidence, not field or fresh-cohort approval; keep captures private.

Latest read-only Docker-exec SQLite comparison of persistent `/data/parro.db` with existing pre-audio backup: events2/sessions6/questions3/**speaker_invites0**; original event/join-token/session-title/question-room references match, three original meetup IDs present, integrityOK/FK0. No writes/restarts or secrets printed. A zero-invite baseline comparison does **not** prove an actual persisted invitation; tests separately prove invitation behavior. Original development backend/frontend/LiveKit remain running, owned probes gone; parent diff check passed. This audit does not establish field readiness.

| AC | Acceptance condition | Current status and observed evidence | Reproduction / evidence reference |
|---|---|---|---|
| **AC1 — Admin access and restoration** | Admin login restores events/rooms and selection across refresh/relogin/restart; unauthenticated management refused. | **PASS (Stage 1).** Current G006 offline backend314passed/4skipped; XML7.921s versus stdout7.94s/32warnings. | `backend/`: explicitly empty provider keys/live flags before offline pytest; `artifacts/g006-api-offline-report.xml`. G001 checkpoint `b46cc6ff-d310-4eb7-981a-98607686f65d`; generation3 approval pending. |
| **AC2 — Configurable events/rooms and preservation** | Admin can create the requested named room count, including a count other than three; results/errors are shown; refresh retains room IDs/QRs; existing meetup/event, room IDs, questions and translations remain; no universal three-room seed or destructive replacement. | **PASS (Stage 1); preservation audit PASS.** The fresh read-only audit retained 2 events, 6 rooms and 3 questions, including IDs/titles/relationships and event join-token/invite-hash references compared with the pre-audio backup. The audit did not disclose secret values. | From `backend/`: `OPENAI_API_KEY= GEMINI_API_KEY= uv run --extra dev pytest -q tests/test_auth.py tests/test_api.py tests/test_api_restart.py tests/test_events_qna.py`. UI evidence: artifact 425, normal browser E2E (2 passed). Preservation references: ledger events `a1036bd3-cf94-40c1-8136-9ec3627be9fa` (pre-change counts), `80d2077d-41ca-4834-b842-6809192558ad` (pre-audio backup/rebuild), and G003 checkpoint `d865eb75-84d4-4987-932a-e450ce4dae90` (fresh read-only audit). |
| **AC3 — QR routing and room isolation** | Common QR opens event room selection; a room QR opens that exact room; moving rooms preserves correct event/room context and isolates lists/subscriptions. | **PASS (Stage 1) for UI routing/isolation.** The normal E2E covers QR creation/refresh and room-isolated questions. **Live media isolation remains separate:** the local decoded-tone test verifies selected room/language reception and teardown, not public or physical playback. | From `frontend/`: `npm run test:e2e`; local RTC component command: `PARRO_RTC_E2E=1 npm run test:rtc` (requires the local LiveKit service). Artifact 425: normal E2E 2 passed (36.0s), decoded local RTC 1 passed (19.9s). |
| **AC4 — Scoped, revocable speaker invitations** | Only admin issues/revokes invites; role/URL tampering fails; revocation also fences an existing cookie, socket and replayed control. An invitation covers every room of its event: `POST /api/speaker/room` (speaker session + CSRF) revokes the current speaker session, which fences its microphone lease, and issues a new session scoped to the chosen room of the same event. Rooms of another event return 404. Revoking the invitation, or issuing a new one, fences moved sessions too. | **PASS (Stage 1) for invite flow; Stage 2 revocation/control evidence is component-level.** Stage 1 browser evidence covers invite exchange/revoke. Backend control/audio tests cover revocation and stale-generation rejection; no public deployment test was made. | From `backend/`: `OPENAI_API_KEY= GEMINI_API_KEY= uv run --extra dev pytest -q tests/test_auth.py tests/test_api.py tests/test_audio_routes.py tests/test_room_control.py` (room switch: `test_speaker_invite_picks_any_room_of_its_event_and_fences_the_previous_room`, `test_speaker_cannot_move_to_another_event_or_without_csrf`); from `frontend/`: `npm run test:e2e` (the three-room flow switches rooms, reloads, switches back, then revokes). Evidence: artifact 425 and backend receipt artifact 458; control-specific ledger evidence `b0540b59-d595-4a60-9fd7-5db3dda3fc4f`. |
| **AC5 — Question-list refresh, hide, and scope** | Organizer/speaker lists update automatically; hide is reflected; a question ID from another room cannot be fetched or hidden by changing scope. | **PASS (Stage 1).** Normal E2E and backend API regression cover room isolation/hide and refreshed role views. This does not assert public deployment operation. | From `backend/`: `OPENAI_API_KEY= GEMINI_API_KEY= uv run --extra dev pytest -q tests/test_api.py tests/test_events_qna.py`; from `frontend/`: `npm run test:e2e`. Artifact 425 (2 normal E2E passed); G001 checkpoint `b46cc6ff-d310-4eb7-981a-98607686f65d`. |
| **AC6 — Anonymous audience questions and retry** | Audience joins without a login; nickname is collected only with a question; sending/sent/failed is clear; offline/429/retry preserves the original text and does not duplicate submission. | **PASS (Stage 1).** The normal E2E includes question flow, room isolation and network-failure text preservation; backend API tests cover idempotency and scope. | From `backend/`: `OPENAI_API_KEY= GEMINI_API_KEY= uv run --extra dev pytest -q tests/test_api.py tests/test_events_qna.py`; from `frontend/`: `npm run test:e2e`. Artifact 425 (2 normal E2E passed); the exact network retry case is `frontend/e2e/event-flow.spec.ts` test “room count is configurable and network failure preserves question text”. |
| **AC7 — Responsive/mobile-facing event flow** | QR, language, room movement and question submission are usable, with event/room/status made clear. A viewport emulation result must not be represented as physical-device evidence. | **PASS (Stage 1) for responsive browser viewport; physical iOS/Android use UNMEASURED.** The E2E/viewport proof is not handset, mobile-network or mobile-autoplay proof. | From `frontend/`: `npm run test:e2e`. Artifact 425 (normal E2E 2 passed); G001 checkpoint `b46cc6ff-d310-4eb7-981a-98607686f65d`. Physical-device acceptance has no receipt. |
| **AC8 — Honest audio state and per-layer status** | Stage 1 must say audio is unsupported and a WebSocket is not proof of LIVE interpretation. Stage 2 must separately report actual microphone, provider, media and playback states. | **PARTIAL.** Stage 1 honesty is covered by G001. Chromium fake-device microphone capture reached the app PCM path (1 E2E passed, 33.3s) while interpretation remained stopped; it is not a physical mic/provider test. A distinct synthetic-tone publisher → local SFU → Chromium decode test passed (1, 19.9s); it is not speech translation or physical audibility. Stage 2 as a whole remains incomplete. | From `frontend/`: `npm run test:audio`; for decoded RTC only, `PARRO_RTC_E2E=1 npm run test:rtc` with local LiveKit. Artifact 425. Detailed input limits: `frontend/e2e/audio-input.spec.ts`; decoded-tone limits: `frontend/e2e/audio-playback.spec.ts`; G002 checkpoint `b0540b59-d595-4a60-9fd7-5db3dda3fc4f`. |
| **AC9 — Control ownership, delegation and fencing** | Admin is default owner; explicit delegation/reclaim works; stale epochs, revoked invites and late/replayed commands cannot control a replacement source. | **PARTIAL / Stage 2 incomplete.** Local backend control tests and browser lifecycle evidence exist, but G002 is still blocked and this does not prove control on an authorized public deployment or during the full field profile. | From `backend/`: `OPENAI_API_KEY= GEMINI_API_KEY= uv run --extra dev pytest -q tests/test_room_control.py tests/test_audio_routes.py tests/test_audio_runtime.py`; frontend input lifecycle: `npm run test:audio`. Evidence: artifacts 425/458 and G002 ledger event `b0540b59-d595-4a60-9fd7-5db3dda3fc4f`. |
| **AC10 — Timed mixed-language output over HTTPS** | In three rooms, real mic input yields sentence-internal language detection and correctly ordered selected-language original/TTS audio; after room move, old-room audio is zero. This requires an integrated HTTPS path and speech evidence, not tones alone. | **INCOMPLETE.** One opt-in actual-provider test of synthetic TTS-generated clauses passed in 35.05s; it is not human continuous speech or physical-mic evidence. Local RTC tones demonstrate track selection/room teardown only. HTTPS three-room operation, human-reviewed mixed-language alignment, external RTC/TURN reachability and physical listening remain unverified. | Provider test (only after explicit key/cost authorization): from `backend/`, `PARRO_RUN_LIVE_AUDIO=1 uv run --extra dev pytest -q tests/test_mixed_audio_provider.py`. Test source: `backend/tests/test_mixed_audio_provider.py::test_synthetic_tts_en_ko_en_phrases_preserve_timing_and_both_audio_branches`; the supplied session receipt has no artifact number. Component tests: `tests/test_audio_runtime.py`; local decoded RTC: `PARRO_RTC_E2E=1 npm run test:rtc`. G002 checkpoint `b0540b59-d595-4a60-9fd7-5db3dda3fc4f`. |
| **AC11 — Audio/caption failure and recovery** | Audio-only failure preserves captions and recovers automatically; total failure presents an error/retry path; permission/network status agrees with real state. | **PARTIAL.** Deterministic backend failure-injection and frontend mic lifecycle/unit coverage are local evidence; emulated Chromium mic transport is not live-provider recovery or physical permission behavior. End-to-end field recovery remains unmeasured. | From `backend/`: `OPENAI_API_KEY= GEMINI_API_KEY= uv run --extra dev pytest -q tests/test_audio_runtime.py tests/test_audio_routes.py`; from `frontend/`: `npm run test:unit` and `npm run test:audio`. Artifact 425 (10 frontend unit tests; emulated mic 1 passed); backend artifact 458. |
| **AC12 — 3×150 real selected-language capacity and measured limits** | 150 actual selected-language media-plus-caption receivers in each of three rooms (450); counts, loss/gaps/order, resource/provider bounds and scoped p50/p95; configurable room counts do not imply arbitrary capacity. | **INCOMPLETE.** Artifact 445: 30 Go clients/60 tracks/5s, final loss totals 0, CLI peak 235,716,608 bytes; Docker stats unavailable. Failed 450/900-track artifacts 448/451/455 retain watchdog/timeouts and partial resource samples; absent receipts do not mean zero partial media or disprove browser capacity. Historical 900 had finalizer errors; 905 cleanly passed six receivers/10s; 916/930 failed identity. Corrected **938 passed six receivers/six tracks/10s with positive SDK RTP counters and clean teardown**, not 450 capacity. | From `backend/` after authorization: `uv run --extra dev python -m tests.load.room_load --run --base-url "$PARRO_LOAD_APPROVED_TARGET" --rooms "$ROOM_ONE" "$ROOM_TWO" "$ROOM_THREE" --listeners-per-room 2 --duration-seconds 10 --provider-mode mock`. [Exact setup/bounds](OPERATIONS.md#isolated-app-integrated-load-fixture). Boundary reviews/quality gate/handoff pending; no paid/provider/public/450 run authorized. |

## Evidence classes and limits

Post-repair matrix cross-reference: G005 API XML305pass/4skip covers backend AC1–6/8–11; output1053 covers normal event flow AC1–7, fake mic/control AC8–9 and local RTC/terminal retry component AC3/8/10–11. Output1064/new G005 JSON covers only bounded mock AC12 preparation; actual local proxy1pass/8.10s is not field HTTPS. Older per-row artifacts are historical. Original DB audit preserved event/invite-hash references, titles and question associations: 2events/6sessions/3questions, integrityOK/0FK, no secret values disclosed. None supplies field acceptance or fresh-cohort approval.

Keep these evidence classes separate in reports and future receipts:

- **Deterministic mock:** validates ordering, cancellation, fencing and controlled failure branches, not speech quality/provider latency/physical capture/public RTC. Artifact 905's 55 offline passes and clean six-receiver smoke remain historical evidence. Failed artifacts 916/930 remain failures; corrected artifact 938 passes the bounded six-receiver mock profile. Boundary reviews, quality gate and field handoff remain pending.
- **Real-provider synthetic corpus:** the available opt-in probe is one passing test (35.05s) covering three EN→KO→EN inputs assembled from nine language-scoped TTS clauses in `backend/tests/test_mixed_audio_provider.py`. These are synthetic inputs, not three human speakers or a continuous-speech corpus, consented bilingual review, microphone capture or field quality metric. No quality percentage is available.
- **Emulated Chromium microphone:** one test passed (33.3s), using a fake browser input device to exercise `getUserMedia` → AudioWorklet → app WebSocket/PCM while interpretation stayed stopped. No provider request or physical mic was involved.
- **Real local decoded RTC:** one browser test passed (19.9s) for native synthetic tone → local LiveKit → Chromium decode, selected-language track, room switch and empty-room isolation. This is not public ICE/TURN reachability, human speech translation, mobile autoplay or physical audibility.
- **Physical devices / public deployment:** no physical iOS Safari/Android Chrome capture-and-listen receipts, public HTTPS/ACME proof, external RTC/TURN traversal, or 3 independent real mic sources are available.
- **Transport load:** artifact 445 is native Go-client dual-track tone traffic, not Parro-authenticated browser listeners or captions. The 450-client attempts above are incomplete and must be preserved as failures/incomplete experiments, not capacity evidence.

## Reproduction commands and safety gates

These commands document existing local checks; no tests, gates or formatters were run to create this file. Run them only in their named project directory. Backend calls below explicitly clear provider keys for offline regression. Frontend scripts and test files are in `frontend/package.json`.

```bash
# backend: offline regression; from backend/
OPENAI_API_KEY= GEMINI_API_KEY= PARRO_RUN_LIVE_PROVIDER_TESTS=0 PARRO_RUN_LIVE_AUDIO=0 PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=0 PARRO_LOAD_LIVE_AUTHORIZED=0 uv run --extra dev pytest -q

# frontend: Node 22.22+; from frontend/
npm run test:types
npm run build
npm run test:unit
npm run test:e2e

# Chromium-emulated capture only; no interpretation/provider call
npm run test:audio

# Local synthetic-tone RTC only; requires local LiveKit and the test's loopback guard
PARRO_RTC_E2E=1 npm run test:rtc

# Local TLS proxy regression only; requires the two production images already built.
# From backend/. Uses temporary local CA/tmpfs DB; not public ACME or egress-isolated.
PARRO_RUN_PRODUCTION_PROXY=1 uv run --extra dev pytest -q tests/test_production_proxy.py
```

`PARRO_RUN_LIVE_AUDIO=1` is an explicit external-provider/cost gate. Do not set it or supply a real key without separate provider, privacy/corpus and cost approval. `PARRO_RUN_PRODUCTION_PROXY=1` exercises only a local-CA proxy; its Docker bridge was ordinary, not egress-disabled. The proxy regression proves redirects/assets/gzip/security-cookie attributes, wrong-Origin login rejection and unauthenticated WebSocket rejection. CSRF-token mutation is covered by a backend API test, not by that proxy receipt.

For separately authorized legacy smoke only, from `backend/` with an approved nonblank key securely supplied in the environment: `PARRO_RUN_LIVE_PROVIDER_TESTS=1 uv run --extra dev pytest -q tests/test_openai_live.py tests/test_openai_audio_live.py`. Exact flag1 is a technical opt-in, **not** provider-cost/public/450/physical authorization. Offline checks still explicitly clear keys and disable this flag and other live profiles; the legacy guard alone does not disable them. The historical unauthorized G006 incident is not retroactively approved by G007.

The historical production-proxy result is artifact 458: 1 test passed in 15.49s. Current artifact 920 freshly rebuilt production images from declared contexts and passed the actual local TLS proxy test once in 8.11s. Local TLS/tmpfs SQLite still does not prove public ACME, external network/RTC/TURN behavior, or egress isolation.

Before any public, provider, physical-device or capacity run, obtain explicit owner authorization for target/domain/firewall/NAT and certificates, provider credentials/budget, consenting speech corpus and physical devices. Use isolated test rooms/database, retain a verified backup, do not share the development SQLite volume, overwrite a real `.env`, print secrets, expose token-bearing logs, or delete volumes. `.env.production` is absent; `.env.production.example` is a template. The blocker is the missing authorization/configuration/network/certificates/devices/budget, not inability to create a file. Ordinary local Docker bridge networking is not an egress safety boundary.

The approved field profile is exactly three rooms × 150 **application-authenticated selected-language** media-receiving listeners with captions. Run a deterministic-mock profile and a separate live profile with three simultaneous provider upstreams, one per room; never aggregate or label mock results as provider evidence. Where separately approved, use 30→75→150-per-room ramp and then 1,800 seconds steady at 450. Agree resource ceilings and provider-call/cost bounds before execution; log server and generator specs, target versus actual receivers, media/caption receipts, loss/gap/ordering, CPU/RAM/NIC and provider calls. Distinguish generator saturation from server/media saturation. Report stage counts and p50/p95/max only from valid samples with measured clock offsets/uncertainty; do not subtract unsynchronized clocks. Mouth-to-ear remains unmeasured until physical playback and clock-scoped capture-to-decoded-playback traces exist.

## Remaining proof and handoff

Historical 450-client/900-track attempts: artifact 448 hit a 2s process watchdog; 451 timed out at 65s on development; 455 timed out at 65s on isolated v1.13.7 info/non-dev. Last partial sample was 816.18% CPU/1.247 GiB, CLI RSS 521,797,632 bytes; owned resources were cleaned up. Missing final receipts do not establish zero partial reception; these dual-program native profiles neither prove nor refute selected-language browser capacity.

**Preparation remains IN PROGRESS.** The scheduling/caption/health correction has 50 focused union passes in 1.99s with 19 warnings (session-local artifact 895) and architect-23 focused CLEAR/APPROVE, resolving P1 plus three P2 findings. This is not full-goal approval or a fresh full backend/production/frontend union.

Historical session-local artifact 900 decoded six tracks for 10 steady seconds, but produced **24 `FfiHandle.__del__` shutdown AssertionErrors** despite successful JSON. This is a retained historical failure, not the current cleanup status.

The isolated three-room × two-native-client mock profile (session-local artifact 905) validated 10 steady seconds: six receivers/six selected tracks, each with 587,520 decoded PCM bytes and seven captions plus seven timelines. Failures, cleanup failures and unraisable errors were empty after explicit GC; complete CLI stderr and backend log were empty. Owned backend/SFU resources were removed and development SQLite untouched. Native cleanup is resolved for this bounded run, not full-goal acceptance. This remains valid historical small-integration evidence.

Historical stats probe **FAILED** (artifact 916): first-utterance `decoded_identity_or_stream_failed`, zero steady seconds/three valid receivers, despite positive RTP bytes/packets on all six tracks, loss 0 and jitter 1–2ms. Cleanup/stderr/backend logs were clean. Artifact 930 is also retained as a failed probe, not a pass.

Root cause: the old first-to-last >100ms gate admitted 43ms of strong tone plus decoder tail (only 1031/1072 samples above 180) as a full window. The corrected gate requires contiguous >=100ms energized 5ms RMS blocks before unchanged 65% spectral classification. Short boundaries supply no identity or freshness; sustained wrong-room/language/noise still reject. The source fixture was untouched.

**Historical corrected artifact 938: SUCCESS, exit 0**, real three-room × two-native-client mock profile, 10 steady seconds, six receivers/six tracks. Example receipt: eight captions/eight timelines, last sequence 7, 612,480 decoded PCM bytes. Selected SDK counters included client 4 packet loss **1**; the previous all-zero statement was incorrect. Clean teardown does not mean zero loss. Frozen artifact 947 has the distinct loss vector recorded above; do not merge the runs.

**Current post-repair native report:** `artifacts/g005-native-mock-remediation-919aa9388068e7c78e7d6950.json`, parent output 1064. Mechanically inspected JSON: success, six listeners/six tracks, 10 validated steady seconds; every client has seven captions/seven timelines and last caption/timeline sequence 6. Selected inbound RTP-only losses for client IDs 0–5 are **[1,0,0,0,0,0]**; room counters are not summed again. Failures/cleanup/unraisables are empty, explicit GC recorded. Parent driver exit 0, complete stderr and fixture log blank, owned teardown true. No zero-loss claim. Actual argv/cwd/exit/profile are in JSON: mock, 2 per room, configured warmup 30/drain 15, RSS1024/freshness10, sourcecap90, providerbudget0. Warmup configuration is not actual source wall-clock: source lifetimes were 14.305/14.277/14.260s. No public/live/450/human execution, physical latency or acoustic-order proof.

`wire_average_bps` is selected-track SDK received RTP-byte estimate over connection-observation seconds, not physical-link wire overhead/rate. Loss/jitter remain SDK-scoped counters, not independent network or physical measurements.

The current driver reports clock-scoped connection setup and server queue/preparation/playout distributions only. `send_to_receipt.available` and `physical_mouth_to_ear.available` are false; no corresponding p50/p95 is available.

1. G006 is active; G004/G005 are review-blocked after generation2 residual findings. G006 parent checks above do not establish fresh generation3 cohort approval or completion. Per-attempt native timeout is not a hard total guarantee; public disconnect has no FFI-wrapper disposal API. Fake tests model ownership; native cleanliness covers only the bounded run. [Setup/CLI](OPERATIONS.md#isolated-app-integrated-load-fixture): budget default off/0, explicit ceiling65536 not permission; field sourcecap >=1860/<=2100 only by approval, consented SHA-pinned24k monoS16 WAV<=7.5s, separate mock/live three-upstream450/1800 profiles unchanged. Unauthorized inherited-key incident remains explicit. No full-goal approval.
2. G002/AC10–11 still need authorized HTTPS three-room operation, human continuous mixed-language/provider alignment, real physical mic/playback and failure/reconnect observations. Browser-emulated input and local decoded tones are not substitutes.
3. G003/AC12 still needs a separately approved mock profile and a live profile with three simultaneous upstreams (one per room), actual 3×150 selected-language media-plus-caption receipts, resource/provider ceilings and valid clock-scoped latency distributions. The failed 450 native attempts have no complete final receipts.
4. Still unmeasured: public HTTPS/ACME and external ICE/TURN reachability; physical iOS/Android and mobile network/autoplay behavior; human speech quality; actual selected-language 450 capacity; end-to-end/mouth-to-ear p50/p95; and Docker host stats for the 30-client smoke.
5. Resolve only with owner-supplied access/configuration/network/certificate/device/corpus/budget prerequisites, then collect the missing evidence. G002/G003 remain blocked and the aggregate goal remains incomplete. The narrowly scoped architect-19 ProductionSafety CLEAR+APPROVE is not final-goal architect/QA approval.
