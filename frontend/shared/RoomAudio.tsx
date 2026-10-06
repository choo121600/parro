import { useEffect, useRef, useState } from "react";
import { api, newClientRequestId, type Language, type Role, type RoomState, type SessionInfo } from "./api";
import type { startListening, startMicrophone } from "./audio";
import { MicWaveform } from "./MicWaveform";

interface Props {
  roomId: string; role: Role; session: SessionInfo; language?: Language;
  /** Receives every room state, e.g. so the page can follow the organizer's audience settings. */
  onState?: (state: RoomState) => void;
  /** Language of the controls. Omitted (organizer): both languages side by side. */
  uiLanguage?: Language;
}
type MicHandle = Awaited<ReturnType<typeof startMicrophone>>;
type ListenerHandle = Awaited<ReturnType<typeof startListening>>;
interface Caption { sequence: number; utterance: number | null; text: string; original: string; sourceLanguage: Language }
// Utterances not yet confirmed (newest may still be spoken): shown faintly until replaced.
interface DraftCaption { utterance: number; text: string | null; original: string }

// One displayed subtitle line: an utterance's confirmed segments, or its draft.
interface CaptionLine { key: string; text: string; original: string; sourceLanguage: Language | null; draft: boolean }

const LANGUAGE_LABEL: Record<Language, string> = { ko: "한국어", en: "English" };
// The log follows new captions only while the reader is this close to its bottom.
const FOLLOW_BOTTOM_PX = 48;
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

const MIC_STATUS: Record<string, [string, string]> = {
  "requesting-permission": ["마이크 권한을 기다리는 중…", "Waiting for microphone permission…"],
  connecting: ["마이크 연결 중…", "Connecting microphone…"],
  ready: ["마이크 연결됨", "Microphone connected"],
  "permission-denied": ["마이크 권한이 거부되었습니다. 브라우저 설정에서 허용해 주세요.", "Microphone permission denied. Allow it in your browser settings."],
  error: ["마이크를 연결하지 못했습니다. 다시 시도해 주세요.", "Could not connect the microphone. Try again."],
};
// Playback states worth telling a listener about; "stopped" and "playing" are shown by the button itself.
const PLAYBACK_STATUS: Record<string, [string, string]> = {
  connecting: ["음성 연결 중…", "Connecting audio…"],
  reconnecting: ["음성 다시 연결 중…", "Reconnecting audio…"],
  "autoplay-blocked": ["브라우저가 재생을 막았습니다. 재생 허용을 눌러 주세요.", "The browser blocked playback. Tap Allow playback."],
  error: ["음성을 연결하지 못했습니다. 다시 눌러 주세요.", "Could not play audio. Tap again."],
};

export function RoomAudio({ roomId, role, session, language = "ko", onState, uiLanguage }: Props) {
  const t = (ko: string, en: string) => uiLanguage === "ko" ? ko : uiLanguage === "en" ? en : `${ko} / ${en}`;
  const [state, setState] = useState<RoomState | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [streamStatus, setStreamStatus] = useState("connecting");
  const [micStatus, setMicStatus] = useState("stopped");
  const [micAnalyser, setMicAnalyser] = useState<AnalyserNode | null>(null);
  const [playbackStatus, setPlaybackStatus] = useState("stopped");
  const [captions, setCaptions] = useState<Caption[]>([]);
  const [drafts, setDrafts] = useState<DraftCaption[]>([]);
  const [captionLanguage, setCaptionLanguage] = useState<Language>(language);
  const [showOriginal, setShowOriginal] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const followBottom = useRef(true);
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
    if (log && followBottom.current) log.scrollTop = log.scrollHeight;
  }, [captions, drafts, showOriginal, captionScale, expanded]);

  useEffect(() => {
    if (!expanded) return;
    // Leaving native full screen (Esc, system gesture) also leaves the expanded view.
    const onFullscreenChange = () => { if (!document.fullscreenElement) setExpanded(false); };
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") setExpanded(false); };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    document.addEventListener("keydown", onKey);
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("fullscreenchange", onFullscreenChange);
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = overflow;
    };
  }, [expanded]);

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
    else { microphone.current = handle; setMicAnalyser(handle.analyser); }
  }

  async function stopMicrophone() {
    await microphone.current?.stop();
    microphone.current = null;
    setMicAnalyser(null);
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
  const waitingText = !state ? t("방 상태 확인 중…", "Checking room…")
    : !state.running ? t("통역이 시작되면 발표 내용이 여기에 자막으로 표시됩니다.", "Captions appear here once interpretation starts.")
    : !state.input_connected ? t("발표자 마이크 연결을 기다리는 중입니다.", "Waiting for the speaker's microphone.")
    : t("발표를 듣는 중… 첫 자막은 몇 초 뒤에 나타납니다.", "Listening… the first caption appears in a few seconds.");
  const staff = role === "admin";
  const listening = playbackStatus !== "stopped" && playbackStatus !== "error";
  const micOn = Boolean(microphone.current);

  function stopListening() {
    const handle = listener.current;
    listener.current = null;
    listenerAttempt.current = null;
    void handle?.stop();
    setPlaybackStatus("stopped");
  }

  function toggleFullscreen() {
    if (expanded) {
      if (document.fullscreenElement) void document.exitFullscreen().catch(() => undefined);
      setExpanded(false);
      return;
    }
    // iPhone Safari has no element full screen; the panel then covers the page instead.
    setExpanded(true);
    const panel = captionPanel.current;
    if (panel?.requestFullscreen) void panel.requestFullscreen().catch(() => undefined);
  }

  const captionsPanel = <div className={`caption-panel${expanded ? " caption-expanded" : ""}`} ref={captionPanel}
       style={{ "--caption-scale": captionScale } as React.CSSProperties}>
    <div className="caption-toolbar">
      {/* The audience picks its language on the page; the organizer and speaker may switch captions here. */}
      {role !== "audience" && <label className="caption-toggle">{t("자막 언어", "Language")} <select className="input input-compact" value={captionLanguage} onChange={(event) => setCaptionLanguage(event.target.value as Language)}><option value="ko">한국어</option><option value="en">English</option></select></label>}
      <label className="caption-toggle"><input type="checkbox" checked={showOriginal} onChange={(event) => setShowOriginal(event.target.checked)} /> {t("원문 함께 보기", "Show original")}</label>
      <span className="caption-tools">
        <span className="caption-size" role="group" aria-label={t("자막 크기", "Caption size")}>
          <button className="btn btn-secondary btn-small" type="button" aria-label={t("자막 작게", "Smaller captions")} disabled={captionScale === CAPTION_SCALES[0]} onClick={() => resizeCaptions(-1)}>가−</button>
          <span data-testid="caption-scale">{Math.round(captionScale * 100)}%</span>
          <button className="btn btn-secondary btn-small" type="button" aria-label={t("자막 크게", "Larger captions")} disabled={captionScale === CAPTION_SCALES[CAPTION_SCALES.length - 1]} onClick={() => resizeCaptions(1)}>가+</button>
        </span>
        <button className="btn btn-secondary btn-small" type="button" aria-label={expanded ? t("전체 화면 닫기", "Exit full screen") : t("전체 화면", "Full screen")} title={expanded ? t("전체 화면 닫기", "Exit full screen") : t("전체 화면", "Full screen")} aria-pressed={expanded} onClick={toggleFullscreen}>{expanded ? "✕" : "⛶"}</button>
      </span>
    </div>
    <div className="caption-log" ref={captionLog} onScroll={(event) => {
      const log = event.currentTarget;
      followBottom.current = log.scrollHeight - log.scrollTop - log.clientHeight < FOLLOW_BOTTOM_PX;
    }} role="log" aria-live="polite" aria-label={t("실시간 자막", "Live captions")}>
      {lines.length === 0 && <p className="caption-placeholder">{waitingText}</p>}
      {/* Drafts change several times a second; screen readers get confirmed lines only. A draft's
          element is reused by its confirmed caption, so the line settles in place. */}
      {lines.map((line) => <div
        className={`caption-line${line.draft ? " caption-draft" : ""}`} key={line.key}
        aria-hidden={line.draft ? "true" : undefined} data-testid={line.draft ? "caption-draft" : "caption-line"}>
        <p className="caption-text">{line.text}</p>
        {showOriginal && (line.draft
          ? line.text !== line.original && <p className="caption-original">{line.original}</p>
          : line.sourceLanguage !== captionLanguage && line.sourceLanguage && <p className="caption-original">{LANGUAGE_LABEL[line.sourceLanguage]} · {line.original}</p>)}
      </div>)}
    </div>
  </div>;

  return <section className="card" aria-label="실시간 자막과 통역 상태">
    {staff && <div className="card-head"><div><h2>실시간 자막 <span className="muted">/ Live captions</span></h2></div>{state?.running && <span className="status-pill complete">진행 중 · Live</span>}</div>}
    {role === "speaker" && state?.audio_supported && <div className="speaker-controls">
      <div className="button-row">
        {micOn
          ? <button className="btn btn-secondary" disabled={busy} onClick={() => void action(stopMicrophone)}>{t("마이크 끄기", "Disconnect microphone")}</button>
          : <button className="btn btn-primary" disabled={busy} onClick={() => void action(enableMicrophone)}>{t("마이크 연결", "Connect microphone")}</button>}
        {state.can_control && (state.running
          ? <button className="btn btn-danger" disabled={busy} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "stop", newClientRequestId()))}>{t("통역 정지", "Stop interpretation")}</button>
          : <button className="btn btn-primary" disabled={busy || !state.source_ready} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "start", newClientRequestId()))}>{t("통역 시작", "Start interpretation")}</button>)}
      </div>
      <p className="speaker-status" role="status">
        {MIC_STATUS[micStatus] && <span className={micStatus === "ready" ? "status-on" : micStatus === "error" || micStatus === "permission-denied" ? "status-bad" : undefined}>{t(...MIC_STATUS[micStatus]!)}</span>}
        <span>{state.running ? t("통역 진행 중", "Interpreting") : state.can_control ? t("통역 대기", "Interpretation stopped") : t("통역은 운영자가 시작합니다", "The organizer starts interpretation")}</span>
      </p>
      {micOn && micAnalyser && <MicWaveform analyser={micAnalyser} t={t} />}
    </div>}
    {captionsPanel}
    {state && !state.audio_supported && <p className="field-hint mt-12">{t("통역 기능이 아직 설정되지 않았습니다.", "Interpretation is not configured yet.")}</p>}
    {state?.audio_supported && <>
      {role === "speaker" && <p className="field-hint mt-12">{t("발표 음성은 자막을 만들기 위해 외부 AI 제공자에게 전송되며 녹음하지 않습니다.", "Your speech is sent to an AI provider for captions and is not recorded.")}</p>}
      {staff && <>
        <p className="field-hint mt-12">수신된 마이크 입력 / Received microphone samples: {state.input_samples}</p>
        <dl className="question-meta"><div>제어 / Control: {state.control_holder === "admin" ? "운영자 / Organizer" : "위임된 발표자 / Delegated speaker"}</div><div>운영 요청 / Requested: {state.running ? "시작 / Started" : "정지 / Stopped"}</div><div>마이크 연결 / Mic: {state.input_connected ? "연결됨 / Connected" : "대기 / Waiting"}</div><div>AI: {state.provider_state}</div><div>Media: {state.media_state}</div><div>상태 연결 / Status: {streamStatus}</div></dl>
        {state.can_control && <div className="button-row mt-12"><button className="btn btn-primary" disabled={busy || state.running || !state.source_ready} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "start", newClientRequestId()))}>통역 시작 / Start interpretation</button><button className="btn btn-danger" disabled={busy || !state.running} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "stop", newClientRequestId()))}>통역 정지 / Stop interpretation</button></div>}
        <div className="button-row mt-12"><button className="btn btn-secondary" disabled={busy || !state.source_owner_id || state.control_holder === "speaker"} onClick={() => void action(() => api.delegateControl(roomId, state.control_epoch, state.source_owner_id!))}>발표자에게 제어 위임</button><button className="btn btn-secondary" disabled={busy} onClick={() => void action(() => api.reclaimControl(roomId, state.control_epoch))}>{state.control_holder === "admin" ? "제어권 갱신" : "제어권 회수"}</button></div>
      </>}
      {role === "audience" && audioEnabled && <div className="listen-row mt-12" role="group" aria-label={t("음성 듣기", "Audio")}>
        {listening
          ? <button className="btn btn-secondary" type="button" onClick={stopListening}>{t("음성 끄기", "Stop audio")}</button>
          : <button className="btn btn-secondary" type="button" disabled={busy} onClick={() => void action(enableListener)}>{t("🔊 음성으로 듣기", "🔊 Listen")}</button>}
        {playbackStatus === "autoplay-blocked" && <button className="btn btn-primary" type="button" onClick={() => void action(enableListener)}>{t("재생 허용", "Allow playback")}</button>}
        <span className="field-hint" role="status">{PLAYBACK_STATUS[playbackStatus] ? t(...PLAYBACK_STATUS[playbackStatus]!) : playbackStatus === "playing" ? t("듣는 중 · 이어폰을 권장합니다", "Listening · earphones recommended") : t("이어폰을 권장합니다", "Earphones recommended")}</span>
      </div>}
      {state.error && <p className="notice warning" role="status">{state.error} · {t("연결과 권한을 확인하고 다시 시도하세요.", "Check the connection and permissions, then try again.")}</p>}
    </>}
    {error && <p className="notice error" role="alert">{error}</p>}
  </section>
}
