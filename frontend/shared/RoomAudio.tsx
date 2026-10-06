import { useEffect, useRef, useState } from "react";
import { api, newClientRequestId, type Language, type Role, type RoomState, type SessionInfo } from "./api";
import type { startListening, startMicrophone } from "./audio";

interface Props {
  roomId: string; role: Role; session: SessionInfo; language?: Language;
  /** Receives every room state, e.g. so the page can follow the organizer's audience settings. */
  onState?: (state: RoomState) => void;
}
type MicHandle = Awaited<ReturnType<typeof startMicrophone>>;
type ListenerHandle = Awaited<ReturnType<typeof startListening>>;
interface Caption { sequence: number; utterance: number | null; text: string; original: string; sourceLanguage: Language }
// Utterances not yet confirmed (newest may still be spoken): shown faintly until replaced.
interface DraftCaption { utterance: number; text: string | null; original: string }

// One displayed subtitle line: an utterance's confirmed segments, or its draft.
interface CaptionLine { key: string; text: string; original: string; sourceLanguage: Language | null; draft: boolean }

const LANGUAGE_LABEL: Record<Language, string> = { ko: "한국어", en: "English" };
// Subtitle view shows the newest lines; history shows everything received.
const SUBTITLE_LINES = 3;
const CAPTION_SCALES = [0.85, 1, 1.2, 1.45, 1.75, 2.1];
const CAPTION_SCALE_KEY = "parro.captionScale";

function storedCaptionScale(): number {
  try {
    const value = Number(localStorage.getItem(CAPTION_SCALE_KEY));
    return CAPTION_SCALES.includes(value) ? value : 1;
  } catch {
    return 1;
  }
}

function captionLines(captions: Caption[], drafts: DraftCaption[]): CaptionLine[] {
  const lines: CaptionLine[] = [];
  let last: { utterance: number | null; line: CaptionLine } | null = null;
  for (const caption of captions) {
    // Segments of one utterance (e.g. a language switch) share one line.
    if (last && caption.utterance !== null && last.utterance === caption.utterance
        && last.line.sourceLanguage === caption.sourceLanguage) {
      last.line.text = `${last.line.text} ${caption.text}`;
      last.line.original = `${last.line.original} ${caption.original}`;
      continue;
    }
    const line: CaptionLine = { key: caption.utterance === null ? `s-${caption.sequence}` : `u-${caption.utterance}-${caption.sequence}`,
                                text: caption.text, original: caption.original, sourceLanguage: caption.sourceLanguage, draft: false };
    // The first line of an utterance takes over its draft's element, so the draft is confirmed in place.
    if (caption.utterance !== null && !(last && last.utterance === caption.utterance)) line.key = `u-${caption.utterance}`;
    lines.push(line);
    last = { utterance: caption.utterance, line };
  }
  for (const draft of drafts) {
    lines.push({ key: `u-${draft.utterance}`, text: draft.text ?? draft.original, original: draft.original,
                 sourceLanguage: null, draft: true });
  }
  return lines;
}
// Optional audio may skip a segment; captions are unaffected, so these stay quiet.
// One skipped utterance is transient; repeated transcription failure arrives as an error.
const QUIET_GAPS = new Set(["audio_behind", "media_unavailable", "speech_synthesis_unavailable", "transcription_unavailable"]);

function interpretationNotice(code: string): string {
  if (code === "audio_backlog_limit") return "자막 처리가 발화 속도를 따라가지 못해 마이크가 끊겼습니다. 발표자 화면에서 마이크를 다시 연결하세요. / Captioning fell behind and the microphone was disconnected; reconnect it on the speaker page.";
  if (code === "interpretation_failed") return "통역 처리에 실패했습니다. 주최자가 통역을 다시 시작해야 합니다. / Interpretation failed; the organizer must restart it.";
  return `통역 상태 / Interpretation: ${code}. 자막을 유지하며 복구를 확인합니다.`;
}

export function RoomAudio({ roomId, role, session, language = "ko", onState }: Props) {
  const [state, setState] = useState<RoomState | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [streamStatus, setStreamStatus] = useState("connecting");
  const [micStatus, setMicStatus] = useState("stopped");
  const [playbackStatus, setPlaybackStatus] = useState("stopped");
  const [captions, setCaptions] = useState<Caption[]>([]);
  const [drafts, setDrafts] = useState<DraftCaption[]>([]);
  const [captionLanguage, setCaptionLanguage] = useState<Language>(language);
  const [showOriginal, setShowOriginal] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [captionScale, setCaptionScale] = useState(storedCaptionScale);
  const captionPanel = useRef<HTMLDivElement | null>(null);
  const captionLog = useRef<HTMLDivElement | null>(null);
  const stateRef = useRef<RoomState | null>(null);
  const lifetime = useRef(new AbortController());
  const microphone = useRef<MicHandle | null>(null);
  const listener = useRef<ListenerHandle | null>(null);
  const listenerAttempt = useRef<{ handle: ListenerHandle | null; terminated: boolean } | null>(null);
  const generation = useRef<number | null>(null);
  const onStateRef = useRef(onState);
  onStateRef.current = onState;

  function update(value: RoomState) {
    if (stateRef.current && stateRef.current.source_generation !== value.source_generation) { setCaptions([]); setDrafts([]); }
    stateRef.current = value;
    setState(value);
    onStateRef.current?.(value);
  }

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => {
      // Stop media before asynchronous server cleanup: no sound from an old room.
      controller.abort();
      void microphone.current?.stop();
      void listener.current?.stop();
      microphone.current = null;
      listener.current = null;
      listenerAttempt.current = null;
      if (role === "speaker" && generation.current !== null) {
        void api.releaseSource(roomId, generation.current).catch(() => { /* Expired generation cannot release its replacement. */ });
      }
    };
  }, [roomId, role, language]);

  // The caption stream is separate from the media lifetime so a speaker or
  // organizer can switch the caption language without dropping the microphone.
  useEffect(() => {
    const life = lifetime.current;
    const controller = new AbortController();
    setCaptions([]);
    setDrafts([]);
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let retries = 0;
    let lastSequence = -1;
    let lastGeneration = -1;
    let settledUtterance = -1;
    const settle = (utterance: unknown) => {
      if (typeof utterance !== "number" || utterance <= settledUtterance) return;
      settledUtterance = utterance;
      setDrafts((old) => old.filter((item) => item.utterance > utterance));
    };
    const connect = () => {
      if (controller.signal.aborted) return;
      const url = new URL(`/api/rooms/${encodeURIComponent(roomId)}/stream`, location.origin);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      url.searchParams.set("role", role);
      url.searchParams.set("language", captionLanguage);
      socket = new WebSocket(url);
      socket.onopen = () => { if (!controller.signal.aborted) { setStreamStatus("connected"); retries = 0; } };
      socket.onmessage = (event) => {
        if (controller.signal.aborted) return;
        try {
          const message = JSON.parse(event.data);
          if (message.type === "state") update(message.snapshot as RoomState);
          if (message.type === "caption" && message.generation === stateRef.current?.source_generation) {
            if (message.generation !== lastGeneration) { lastGeneration = message.generation; lastSequence = -1; settledUtterance = -1; }
            settle(message.utterance);
            if (typeof message.text === "string" && message.sequence > lastSequence) {
              lastSequence = message.sequence;
              const caption: Caption = {
                sequence: message.sequence,
                utterance: typeof message.utterance === "number" ? message.utterance : null,
                text: message.text,
                original: typeof message.original_text === "string" ? message.original_text : message.text,
                sourceLanguage: message.source_language === "en" ? "en" : "ko",
              };
              setCaptions((old) => [...old.slice(-199), caption]);
            }
          }
          if ((message.type === "caption_draft" || message.type === "caption_draft_clear")
              && message.generation === stateRef.current?.source_generation) {
            if (message.generation !== lastGeneration) { lastGeneration = message.generation; lastSequence = -1; settledUtterance = -1; }
            if (message.type === "caption_draft_clear") settle(message.utterance);
            else if (typeof message.utterance === "number" && message.utterance > settledUtterance
                     && typeof message.original_text === "string") {
              const next: DraftCaption = { utterance: message.utterance, original: message.original_text,
                                           text: typeof message.text === "string" ? message.text : null };
              setDrafts((old) => [...old.filter((item) => item.utterance !== next.utterance), next]
                .sort((a, b) => a.utterance - b.utterance).slice(-3));
            }
          }
          if (message.type === "reset") { setCaptions([]); setDrafts([]); }
          if (message.type === "error" || (message.type === "gap" && !QUIET_GAPS.has(message.reason))) {
            setError(interpretationNotice(message.reason ?? message.code));
          }
        } catch { setError("서버 상태 메시지를 읽지 못했습니다. / Invalid server status message."); }
      };
      socket.onclose = (event) => {
        if (controller.signal.aborted) return;
        setStreamStatus("disconnected");
        if (event.code === 4403) {
          controller.abort();
          life.abort();
          void microphone.current?.stop();
          void listener.current?.stop();
          setError("방 접근 권한이 만료되거나 회수되었습니다. / Room access expired or revoked.");
          return;
        }
        if (++retries <= 5) timer = setTimeout(connect, Math.min(8000, 500 * 2 ** retries));
        else setError("서버 연결을 복구하지 못했습니다. 페이지를 새로고침해 다시 시도하세요.");
      };
    };
    void api.roomState(roomId, role, controller.signal).then((value) => {
      if (!controller.signal.aborted) { update(value); connect(); }
    }).catch((failure) => { if (!controller.signal.aborted) setError(String(failure)); });
    return () => {
      controller.abort();
      clearTimeout(timer);
      socket?.close();
    };
  }, [roomId, role, language, captionLanguage]);

  useEffect(() => {
    const log = captionLog.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [captions, drafts, showOriginal, showHistory, captionScale]);

  function resizeCaptions(step: number) {
    const index = CAPTION_SCALES.indexOf(captionScale) + step;
    const next = CAPTION_SCALES[Math.min(CAPTION_SCALES.length - 1, Math.max(0, index))];
    setCaptionScale(next);
    try { localStorage.setItem(CAPTION_SCALE_KEY, String(next)); } catch { /* Storage may be unavailable; the size still applies. */ }
  }

  useEffect(() => {
    if (role !== "speaker" || !state?.can_control) return;
    const controller = new AbortController();
    const timer = setInterval(() => {
      void api.renewControl(roomId, state.control_epoch, controller.signal)
        .catch((failure) => { if (!controller.signal.aborted) setError(String(failure)); });
    }, 20_000);
    return () => { controller.abort(); clearInterval(timer); };
  }, [roomId, role, state?.control_epoch, state?.can_control]);

  async function refresh() {
    const value = await api.roomState(roomId, role, lifetime.current.signal);
    if (!lifetime.current.signal.aborted) update(value);
    return value;
  }

  async function action(operation: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try { await operation(); await refresh(); }
    catch (failure) { if (!lifetime.current.signal.aborted) setError(String(failure)); }
    finally { if (!lifetime.current.signal.aborted) setBusy(false); }
  }

  async function enableMicrophone() {
    if (microphone.current || !session.csrf_token) return;
    const signal = lifetime.current.signal;
    const { startMicrophone } = await import("./audio");
    const handle = await startMicrophone({
      roomId, csrfToken: session.csrf_token, signal,
      onStatus: (value) => { if (!signal.aborted) setMicStatus(value); },
      getGeneration: async () => {
        const current = await api.roomState(roomId, "speaker", signal);
        const ownership = current.source_is_mine ? current : await api.claimSource(roomId, signal);
        generation.current = ownership.source_generation;
        return ownership.source_generation;
      },
    });
    if (signal.aborted) await handle.stop();
    else microphone.current = handle;
  }

  async function stopMicrophone() {
    await microphone.current?.stop();
    microphone.current = null;
    if (generation.current !== null) {
      const oldGeneration = generation.current;
      generation.current = null;
      const current = await refresh();
      if (current.source_is_mine && current.source_generation === oldGeneration) await api.releaseSource(roomId, oldGeneration);
    }
    setMicStatus("stopped");
  }

  // The organizer can turn listening off mid-event: stop any playing audio.
  const audioEnabled = state?.audio_enabled ?? true;
  useEffect(() => {
    if (audioEnabled) return;
    const handle = listener.current;
    listener.current = null;
    listenerAttempt.current = null;
    if (handle) { void handle.stop(); setPlaybackStatus("stopped"); }
  }, [audioEnabled]);

  async function enableListener() {
    const signal = lifetime.current.signal;
    if (listener.current) { await listener.current.resumeAudio(); return; }
    if (listenerAttempt.current) return;
    const attempt = { handle: null as ListenerHandle | null, terminated: false };
    listenerAttempt.current = attempt;
    try {
      const media = await api.mediaToken(roomId, signal);
      const { startListening } = await import("./audio");
      if (signal.aborted || listenerAttempt.current !== attempt) return;
      const handle = await startListening({
        ...media, language, signal,
        onStatus: (value) => {
          if (value === "error" || value === "stopped") attempt.terminated = true;
          if (signal.aborted || listenerAttempt.current !== attempt) return;
          if (attempt.terminated) {
            if (listener.current === attempt.handle) listener.current = null;
            listenerAttempt.current = null;
          }
          setPlaybackStatus(value);
        },
      });
      attempt.handle = handle;
      if (signal.aborted || attempt.terminated || listenerAttempt.current !== attempt) await handle.stop();
      else listener.current = handle;
    } catch (failure) {
      if (listenerAttempt.current === attempt) {
        listenerAttempt.current = null;
        if (!signal.aborted) setPlaybackStatus("error");
      }
      throw failure;
    }
  }

  const lines = captionLines(captions, drafts);
  const waitingText = !state ? "방 상태 확인 중… / Checking room…"
    : !state.running ? "통역이 시작되면 발표 내용이 여기에 자막으로 표시됩니다. / Captions appear here once interpretation starts."
    : !state.input_connected ? "발표자 마이크 연결을 기다리는 중입니다. / Waiting for the speaker's microphone."
    : "발표를 듣는 중… 첫 자막은 몇 초 뒤에 나타납니다. / Listening… the first caption appears in a few seconds.";

  function toggleFullscreen() {
    if (document.fullscreenElement) void document.exitFullscreen();
    else void captionPanel.current?.requestFullscreen?.();
  }

  return <section className="card" aria-label="실시간 자막과 통역 상태">
    <div className="card-head"><div><h2>실시간 자막 <span className="muted">/ Live captions</span></h2></div>{state?.running && <span className="status-pill complete">진행 중 · Live</span>}</div>
    <div className={`caption-panel${showHistory ? " caption-history" : ""}`} ref={captionPanel}
         style={{ "--caption-scale": captionScale } as React.CSSProperties}>
      <div className="caption-toolbar">
        {/* The audience picks its language once, on the page; staff may switch captions here. */}
        {role !== "audience" && <label className="caption-toggle">자막 언어 / Language <select className="input input-compact" value={captionLanguage} onChange={(event) => setCaptionLanguage(event.target.value as Language)}><option value="ko">한국어</option><option value="en">English</option></select></label>}
        <label className="caption-toggle"><input type="checkbox" checked={showOriginal} onChange={(event) => setShowOriginal(event.target.checked)} /> 원문 함께 보기 / Show original</label>
        <span className="caption-size" role="group" aria-label="자막 크기 / Caption size">
          <button className="btn btn-secondary btn-small" type="button" aria-label="자막 작게 / Smaller captions" disabled={captionScale === CAPTION_SCALES[0]} onClick={() => resizeCaptions(-1)}>가−</button>
          <span data-testid="caption-scale">{Math.round(captionScale * 100)}%</span>
          <button className="btn btn-secondary btn-small" type="button" aria-label="자막 크게 / Larger captions" disabled={captionScale === CAPTION_SCALES[CAPTION_SCALES.length - 1]} onClick={() => resizeCaptions(1)}>가+</button>
        </span>
        <button className="btn btn-secondary btn-small" type="button" aria-pressed={showHistory} onClick={() => setShowHistory((value) => !value)}>이전 자막 / History</button>
        <button className="btn btn-secondary btn-small" type="button" onClick={toggleFullscreen}>전체 화면 / Full screen</button>
      </div>
      <div className="caption-log" ref={captionLog} role="log" aria-live="polite" aria-label="실시간 자막 / Live captions">
        {lines.length === 0 && <p className="caption-placeholder">{waitingText}</p>}
        {/* Drafts change several times a second; screen readers get confirmed lines only. A draft's
            element is reused by its confirmed caption, so the line settles in place. */}
        {(showHistory ? lines : lines.slice(-SUBTITLE_LINES)).map((line) => <div
          className={`caption-line${line.draft ? " caption-draft" : ""}`} key={line.key}
          aria-hidden={line.draft ? "true" : undefined} data-testid={line.draft ? "caption-draft" : "caption-line"}>
          <p className="caption-text">{line.text}</p>
          {showOriginal && (line.draft
            ? line.text !== line.original && <p className="caption-original">{line.original}</p>
            : line.sourceLanguage !== captionLanguage && line.sourceLanguage && <p className="caption-original">{LANGUAGE_LABEL[line.sourceLanguage]} · {line.original}</p>)}
        </div>)}
      </div>
    </div>
    {state && !state.audio_supported && <p className="field-hint mt-12">통역 기능이 아직 설정되지 않았습니다. / Interpretation is not configured yet.</p>}
    {state?.audio_supported && <>
      {role === "speaker" && <p className="field-hint mt-12">발표 음성은 자막 생성을 위해 외부 AI 제공자에게 전송되며 녹음하지 않습니다. / Your speech is sent to an AI provider for captions and is not recorded.</p>}
      {role === "admin" && <>
        <p className="field-hint mt-12">수신된 마이크 입력 / Received microphone samples: {state.input_samples}</p>
        <dl className="question-meta"><div>제어 / Control: {state.control_holder === "admin" ? "운영자 / Organizer" : "위임된 발표자 / Delegated speaker"}</div><div>운영 요청 / Requested: {state.running ? "시작 / Started" : "정지 / Stopped"}</div><div>마이크 연결 / Mic: {state.input_connected ? "연결됨 / Connected" : "대기 / Waiting"}</div><div>AI: {state.provider_state}</div><div>Media: {state.media_state}</div><div>상태 연결 / Status: {streamStatus}</div></dl>
      </>}
      {role === "speaker" && <div className="button-row mt-12"><button className="btn btn-primary" disabled={busy || Boolean(microphone.current)} onClick={() => void action(enableMicrophone)}>마이크 연결 / Connect microphone</button><button className="btn btn-secondary" disabled={busy || !microphone.current} onClick={() => void action(stopMicrophone)}>마이크 끄기 / Disconnect microphone</button><span role="status">마이크 / Microphone: {micStatus}</span></div>}
      {role === "speaker" && !state.can_control && <p className="field-hint mt-12">통역 시작과 정지는 운영자가 합니다. / The organizer starts and stops interpretation.</p>}
      {role !== "audience" && state.can_control && <div className="button-row mt-12"><button className="btn btn-primary" disabled={busy || state.running || !state.source_ready} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "start", newClientRequestId()))}>통역 시작 / Start interpretation</button><button className="btn btn-danger" disabled={busy || !state.running} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "stop", newClientRequestId()))}>통역 정지 / Stop interpretation</button></div>}
      {role === "admin" && <div className="button-row mt-12"><button className="btn btn-secondary" disabled={busy || !state.source_owner_id || state.control_holder === "speaker"} onClick={() => void action(() => api.delegateControl(roomId, state.control_epoch, state.source_owner_id!))}>발표자에게 제어 위임</button><button className="btn btn-secondary" disabled={busy} onClick={() => void action(() => api.reclaimControl(roomId, state.control_epoch))}>{state.control_holder === "admin" ? "제어권 갱신" : "제어권 회수"}</button></div>}
      {role === "audience" && audioEnabled && <div className="audio-option mt-12" role="group" aria-label="음성 듣기 (선택) / Optional audio">
        <p className="audio-option-title">음성으로도 듣기 (선택) / Also listen to audio (optional)</p>
        <p className="field-hint">이어폰 사용을 권장합니다. / Earphones recommended.</p>
        <div className="button-row"><button className="btn btn-secondary" disabled={busy} onClick={() => void action(enableListener)}>듣기 / Listen · 재생 허용</button><button className="btn btn-secondary" disabled={!listener.current} onClick={() => { const handle = listener.current; listener.current = null; listenerAttempt.current = null; void handle?.stop(); setPlaybackStatus("stopped"); }}>청취 중지 / Stop listening</button><span role="status">재생 / Playback: {playbackStatus}</span></div>
      </div>}
      {state.error && <p className="notice warning" role="status">{state.error} · 연결/권한을 확인하고 다시 시도하세요.</p>}
    </>}
    {error && <p className="notice error" role="alert">{error}</p>}
  </section>;
}
