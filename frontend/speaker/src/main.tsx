import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { api, ApiError, type Question, type SessionInfo, type SpeakerRoomInfo } from "../../shared/api";
import { RoomAudio } from "../../shared/RoomAudio";
import "../../shared/styles.css";

function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401 || error.status === 403) return "초대가 유효하지 않거나 발표자 세션이 만료되었습니다. 운영자에게 새 초대를 요청해 주세요.";
    if (error.status === 429) return "요청이 잠시 제한되었습니다. 잠시 후 다시 시도해 주세요.";
    return error.message;
  }
  return error instanceof Error ? error.message : "요청을 완료하지 못했습니다.";
}

function translationLabel(status: Question["translation_status"]): string {
  const labels: Record<Question["translation_status"], string> = {
    pending: "번역 대기",
    complete: "번역 완료",
    failed: "번역 실패",
    unavailable: "번역 없음",
    legacy: "기존 질문",
  };
  return labels[status];
}

function translationTone(status: Question["translation_status"]): string {
  if (status === "pending") return "pending";
  if (status === "complete") return "complete";
  if (status === "failed") return "failed";
  return "neutral";
}

function App() {
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [sessionLoading, setSessionLoading] = useState(true);
  const [sessionError, setSessionError] = useState("");
  const [roomContext, setRoomContext] = useState<SpeakerRoomInfo | null>(null);
  const [contextError, setContextError] = useState("");
  const [questions, setQuestions] = useState<Question[]>([]);
  const [questionsLoading, setQuestionsLoading] = useState(false);
  const [questionsError, setQuestionsError] = useState("");
  const [invitationNavigation, setInvitationNavigation] = useState(0);

  useEffect(() => {
    const changed = () => setInvitationNavigation((value) => value + 1);
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    async function restoreOrExchange() {
      setSessionLoading(true);
      setSession(null);
      setRoomContext(null);
      setQuestions([]);
      setSessionError("");
      const fragment = new URLSearchParams(location.hash.replace(/^#/, ""));
      const secret = fragment.get("invite");
      try {
        const current = secret
          ? await api.speakerExchange(secret, controller.signal)
          : await api.me("speaker", controller.signal);
        if (controller.signal.aborted) return;
        if (!current.authenticated) {
          setSession(current);
          setSessionError(secret ? "초대로 발표자 세션을 만들지 못했습니다. 초대 링크를 확인해 주세요." : "유효한 발표자 세션이 없습니다. 운영자에게 발표자 초대를 요청해 주세요.");
          return;
        }
        if (secret) history.replaceState(null, "", `${location.pathname}${location.search}`);
        setSession(current);
        setSessionError("");
      } catch (error) {
        if (!(error instanceof DOMException && error.name === "AbortError")) setSessionError(errorText(error));
      } finally {
        if (!controller.signal.aborted) setSessionLoading(false);
      }
    }
    void restoreOrExchange();
    return () => controller.abort();
  }, [invitationNavigation]);

  const roomId = session?.authenticated ? session.room_id ?? "" : "";

  useEffect(() => {
    if (!roomId) {
      setRoomContext(null);
      setQuestions([]);
      return;
    }
    const controller = new AbortController();
    setContextError("");
    void api.getSpeakerRoom(roomId, controller.signal)
      .then((context) => { if (!controller.signal.aborted) setRoomContext(context); })
      .catch((error: unknown) => {
        if (!(error instanceof DOMException && error.name === "AbortError")) setContextError(errorText(error));
      });
    return () => controller.abort();
  }, [roomId]);

  useEffect(() => {
    if (!roomId || !session?.authenticated) {
      setQuestions([]);
      setQuestionsLoading(false);
      return;
    }
    let active = true;
    let busy = false;
    let firstLoad = true;
    let controller: AbortController | null = null;
    const poll = async () => {
      if (!active || busy) return;
      busy = true;
      controller = new AbortController();
      if (firstLoad) setQuestionsLoading(true);
      try {
        const result = await api.listQuestions(roomId, "speaker", controller.signal);
        if (!active || controller.signal.aborted) return;
        setQuestions(result);
        setQuestionsError("");
      } catch (error) {
        if (active && !(error instanceof DOMException && error.name === "AbortError")) {
          if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
            setSession(null);
            setRoomContext(null);
            setQuestions([]);
            setSessionError(errorText(error));
          } else {
            setQuestionsError(errorText(error));
          }
        }
      } finally {
        firstLoad = false;
        if (active) setQuestionsLoading(false);
        busy = false;
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), 2000);
    return () => {
      active = false;
      window.clearInterval(timer);
      controller?.abort();
    };
  }, [roomId, session?.authenticated]);

  return (
    <main className="app-shell">
      <header className="app-header">
        <div className="brand-lockup"><div className="brand-mark" aria-hidden="true">P</div><div><p className="brand-name">Parro</p><p className="brand-caption">발표자 화면 · Speaker console</p></div></div>
        <span className="role-pill">Speaker / 발표자</span>
      </header>
      <section className="page-intro"><p className="eyebrow">Speaker access</p><h1>발표자 공간 <span className="muted">/ Speaker space</span></h1><p className="lede">초대로 연결된 행사와 방의 공개 질문을 확인합니다.</p></section>

      {sessionLoading && <div className="card loading-state" role="status"><span className="loading-dot" />발표자 세션 확인 중…</div>}
      {sessionError && !sessionLoading && <section className="card"><div className="notice error" role="alert">{sessionError}</div><p className="muted small context-footnote">발표자 초대는 운영자만 발급할 수 있습니다. 공유받은 링크를 다시 열거나 운영자에게 문의하세요.</p></section>}
      {!sessionLoading && session?.setup_required && <p className="notice warning" role="status">발표자 접근을 위해 유효한 방별 초대가 필요합니다.</p>}
      {roomContext && <div className="sticky-context" role="group" aria-label="현재 행사와 방"><strong>{roomContext.event.name}</strong><span>방 · {roomContext.room.title}</span><span>Speaker / 발표자</span></div>}

      {session?.authenticated && <div className="stack">
        <section className="card" aria-labelledby="room-context-title">
          {roomContext ? <>
            <div className="card-head"><div><p className="section-kicker">Event · Room context</p><h2 id="room-context-title">{roomContext.event.name}</h2><p>방 · Room: <strong>{roomContext.room.title}</strong></p></div><span className="status-pill neutral">Speaker / 발표자</span></div>
            <div className="question-meta"><span>행사 ID · <code>{roomContext.event.id}</code></span><span>방 ID · <code>{roomContext.room.id}</code></span></div>
          </> : contextError ? <p className="notice error" role="alert">방 정보를 불러오지 못했습니다: {contextError}</p> : <div className="loading-state" role="status"><span className="loading-dot" />행사와 방 정보 불러오는 중…</div>}
        </section>
        {roomContext && <RoomAudio key={roomContext.room.id} roomId={roomContext.room.id} role="speaker" session={session} />}

        <section className="card" aria-labelledby="questions-title">
          <div className="card-head"><div><p className="section-kicker">Audience Q&amp;A · automatic refresh every 2 seconds</p><h2 id="questions-title">참가자 질문</h2><p>{roomContext ? `${roomContext.room.title} 방의 질문입니다.` : "이 초대에 연결된 방의 질문입니다."}</p></div><span className="status-pill neutral">자동 갱신 · 2초</span></div>
          {questionsError && <p className="notice error" role="alert">질문을 불러오지 못했습니다: {questionsError}</p>}
          {questionsLoading && questions.length === 0 ? <div className="loading-state" role="status"><span className="loading-dot" />질문 불러오는 중…</div> : questions.length === 0 ? <div className="empty-state"><strong>아직 질문이 없습니다.</strong><p>참가자가 질문을 보내면 여기에 표시됩니다.</p></div> : <ul className="question-list">{questions.filter((question) => question.status !== "hidden").map((question) => <li className="question-card" key={question.id}><div className="question-topline"><div className="question-copy"><strong>{question.nickname || "익명 참가자"}</strong><div className="question-meta"><span>{question.mode}</span><span>{question.status}</span><span className={`status-pill ${translationTone(question.translation_status)}`}>{translationLabel(question.translation_status)}</span></div></div></div><p className="question-text">{question.source_text || "질문 내용이 없습니다."}</p>{question.translated_text && <p className="question-translation">{question.translated_text}</p>}</li>)}</ul>}
        </section>
      </div>}
      <footer className="app-footer"><p className="muted small">발표자 접근과 통역 제어권은 별개입니다. 마이크 연결 후 운영자가 통역을 시작하거나 제어권을 위임합니다.</p></footer>
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
