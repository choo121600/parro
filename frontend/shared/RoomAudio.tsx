import { useEffect, useRef, useState } from "react";
import { api, newClientRequestId, type Language, type Role, type RoomState, type SessionInfo } from "./api";
import type { startListening, startMicrophone } from "./audio";

interface Props { roomId: string; role: Role; session: SessionInfo; language?: Language }
type MicHandle = Awaited<ReturnType<typeof startMicrophone>>;
type ListenerHandle = Awaited<ReturnType<typeof startListening>>;

export function RoomAudio({ roomId, role, session, language = "ko" }: Props) {
  const [state, setState] = useState<RoomState | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [streamStatus, setStreamStatus] = useState("connecting");
  const [micStatus, setMicStatus] = useState("stopped");
  const [playbackStatus, setPlaybackStatus] = useState("stopped");
  const [captions, setCaptions] = useState<string[]>([]);
  const stateRef = useRef<RoomState | null>(null);
  const lifetime = useRef(new AbortController());
  const microphone = useRef<MicHandle | null>(null);
  const listener = useRef<ListenerHandle | null>(null);
  const listenerAttempt = useRef<{ handle: ListenerHandle | null; terminated: boolean } | null>(null);
  const generation = useRef<number | null>(null);

  function update(value: RoomState) {
    if (stateRef.current && stateRef.current.source_generation !== value.source_generation) setCaptions([]);
    stateRef.current = value;
    setState(value);
  }

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let retries = 0;
    let lastSequence = -1;
    let lastGeneration = -1;
    const connect = () => {
      if (controller.signal.aborted) return;
      const url = new URL(`/api/rooms/${encodeURIComponent(roomId)}/stream`, location.origin);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      url.searchParams.set("role", role);
      url.searchParams.set("language", language);
      socket = new WebSocket(url);
      socket.onopen = () => { if (!controller.signal.aborted) { setStreamStatus("connected"); retries = 0; } };
      socket.onmessage = (event) => {
        if (controller.signal.aborted) return;
        try {
          const message = JSON.parse(event.data);
          if (message.type === "state") update(message.snapshot as RoomState);
          if (message.type === "caption" && message.generation === stateRef.current?.source_generation) {
            if (message.generation !== lastGeneration) { lastGeneration = message.generation; lastSequence = -1; }
            if (typeof message.text === "string" && message.sequence > lastSequence) {
              lastSequence = message.sequence;
              setCaptions((old) => [...old.slice(-19), message.text]);
            }
          }
          if (message.type === "reset") setCaptions([]);
          if (message.type === "gap" || message.type === "error") setError(`통역 상태 / Interpretation: ${message.reason ?? message.code}. 자막을 유지하며 복구를 확인합니다.`);
        } catch { setError("서버 상태 메시지를 읽지 못했습니다. / Invalid server status message."); }
      };
      socket.onclose = (event) => {
        if (controller.signal.aborted) return;
        setStreamStatus("disconnected");
        if (event.code === 4403) {
          controller.abort();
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
      // Stop media before asynchronous server cleanup: no sound from an old room.
      controller.abort();
      void microphone.current?.stop();
      void listener.current?.stop();
      microphone.current = null;
      listener.current = null;
      listenerAttempt.current = null;
      clearTimeout(timer);
      socket?.close();
      if (role === "speaker" && generation.current !== null) {
        void api.releaseSource(roomId, generation.current).catch(() => { /* Expired generation cannot release its replacement. */ });
      }
    };
  }, [roomId, role, language]);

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

  return <section className="card" aria-label="음성 통역과 상태">
    <div className="card-head"><div><p className="section-kicker">Interpretation · Live room state</p><h2>음성 통역 / Interpretation</h2></div></div>
    {!state ? <p role="status">방 상태 확인 중… / Checking room…</p> : !state.audio_supported ?
      <p role="status">오디오 통역은 아직 제공되지 않습니다.</p> : <>
      <p className="field-hint">발표 음성은 외부 AI 제공자에게 전송됩니다. 녹음은 제공하지 않습니다. Speech is sent to the configured AI provider; recording is not provided.</p>
      <p className="field-hint">수신된 마이크 입력 / Received microphone samples: {state.input_samples}</p>
      <dl className="question-meta"><div>제어 / Control: {state.control_holder === "admin" ? "운영자 / Organizer" : "위임된 발표자 / Delegated speaker"}</div><div>운영 요청 / Requested: {state.running ? "시작 / Started" : "정지 / Stopped"}</div><div>마이크 연결 / Mic: {state.input_connected ? "연결됨 / Connected" : "대기 / Waiting"}</div><div>AI: {state.provider_state}</div><div>Media: {state.media_state}</div><div>상태 연결 / Status: {streamStatus}</div></dl>
      {role === "speaker" && <div className="button-row mt-12"><button className="btn btn-primary" disabled={busy || Boolean(microphone.current)} onClick={() => void action(enableMicrophone)}>마이크 연결 / Connect microphone</button><button className="btn btn-secondary" disabled={busy || !microphone.current} onClick={() => void action(stopMicrophone)}>마이크 끄기 / Disconnect microphone</button><span role="status">마이크 / Microphone: {micStatus}</span></div>}
      {role !== "audience" && state.can_control && <div className="button-row mt-12"><button className="btn btn-primary" disabled={busy || state.running || !state.source_ready} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "start", newClientRequestId()))}>통역 시작 / Start interpretation</button><button className="btn btn-danger" disabled={busy || !state.running} onClick={() => void action(() => api.command(roomId, role, state.control_epoch, "stop", newClientRequestId()))}>통역 정지 / Stop interpretation</button></div>}
      {role === "admin" && <div className="button-row mt-12"><button className="btn btn-secondary" disabled={busy || !state.source_owner_id || state.control_holder === "speaker"} onClick={() => void action(() => api.delegateControl(roomId, state.control_epoch, state.source_owner_id!))}>발표자에게 제어 위임</button><button className="btn btn-secondary" disabled={busy} onClick={() => void action(() => api.reclaimControl(roomId, state.control_epoch))}>{state.control_holder === "admin" ? "제어권 갱신" : "제어권 회수"}</button></div>}
      {role === "audience" && <div className="button-row mt-12"><button className="btn btn-primary" disabled={busy} onClick={() => void action(enableListener)}>듣기 / Listen · 재생 허용</button><button className="btn btn-secondary" disabled={!listener.current} onClick={() => { const handle = listener.current; listener.current = null; listenerAttempt.current = null; void handle?.stop(); setPlaybackStatus("stopped"); }}>청취 중지 / Stop listening</button><span role="status">재생 / Playback: {playbackStatus}</span></div>}
      {state.error && <p className="notice warning" role="status">{state.error} · 연결/권한을 확인하고 다시 시도하세요.</p>}
    </>}
    {error && <p className="notice error" role="alert">{error}</p>}
    {captions.length > 0 && <div className="mt-12" role="log" aria-label="통역 자막 / Interpretation captions">{captions.map((text, index) => <p key={index}>{text}</p>)}</div>}
  </section>;
}
