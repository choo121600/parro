import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { api, ApiError, type Language, type Question, type RoomInfo, type SessionInfo, type SpeakerRoomInfo } from "../../shared/api";
import { RoomAudio } from "../../shared/RoomAudio";
import "../../shared/styles.css";

// The speaker page follows the browser language; the audience chooses theirs.
const UI: Language = navigator.language.toLowerCase().startsWith("ko") ? "ko" : "en";
const t = (ko: string, en: string) => UI === "ko" ? ko : en;

function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401 || error.status === 403) return t("초대가 유효하지 않거나 발표자 세션이 만료되었습니다. 운영자에게 새 초대를 요청해 주세요.", "This invitation is invalid or the speaker session expired. Ask the organizer for a new invitation.");
    if (error.status === 429) return t("요청이 잠시 제한되었습니다. 잠시 후 다시 시도해 주세요.", "Too many requests. Try again shortly.");
    return error.message;
  }
  return error instanceof Error ? error.message : t("요청을 완료하지 못했습니다.", "The request could not be completed.");
}

function translationLabel(status: Question["translation_status"]): string {
  const labels: Record<Question["translation_status"], string> = {
    pending: t("번역 중", "Translating"),
    complete: t("번역 완료", "Translated"),
    failed: t("번역 실패", "Translation failed"),
    unavailable: t("번역 없음", "No translation"),
    legacy: t("기존 질문", "Earlier question"),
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
  // Organizer setting: with questions off the whole Q&A section disappears.
  const [questionsEnabled, setQuestionsEnabled] = useState(false);
  // The invitation covers its whole event; the speaker picks the room they present in.
  const [rooms, setRooms] = useState<RoomInfo[]>([]);
  const [switching, setSwitching] = useState("");
  const [switchError, setSwitchError] = useState("");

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
          setSessionError(secret ? t("초대로 발표자 세션을 만들지 못했습니다. 초대 링크를 확인해 주세요.", "Could not open a speaker session from this invitation. Check the link.") : t("유효한 발표자 세션이 없습니다. 운영자에게 발표자 초대를 요청해 주세요.", "No valid speaker session. Ask the organizer for a speaker invitation."));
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
  const eventId = session?.authenticated ? session.event_id ?? "" : "";

  useEffect(() => {
    if (!eventId) {
      setRooms([]);
      return;
    }
    const controller = new AbortController();
    // Without the list the speaker simply stays in the invited room.
    void api.listRooms(eventId, controller.signal, "speaker")
      .then((result) => { if (!controller.signal.aborted) setRooms(result); })
      .catch(() => { if (!controller.signal.aborted) setRooms([]); });
    return () => controller.abort();
  }, [eventId]);

  async function selectRoom(nextRoomId: string) {
    if (switching || nextRoomId === roomId) return;
    setSwitching(nextRoomId);
    setSwitchError("");
    try {
      const moved = await api.switchSpeakerRoom(nextRoomId);
      setRoomContext(null);
      setQuestions([]);
      setSession(moved);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        setSession(null);
        setRoomContext(null);
        setSessionError(errorText(error));
      } else if (error instanceof ApiError && error.status === 403) {
        // Another tab of this browser moved or replaced the shared speaker session.
        const current = await api.me("speaker").catch(() => null);
        if (current?.authenticated) {
          if (current.room_id !== roomId) {
            setRoomContext(null);
            setQuestions([]);
          }
          setSession(current);
          setSwitchError(t("다른 탭에서 발표자 세션이 바뀌어 현재 방을 다시 불러왔습니다. 다시 선택해 주세요.", "The speaker session changed in another tab; the current room was reloaded. Choose again."));
        } else {
          setSession(null);
          setRoomContext(null);
          setSessionError(errorText(error));
        }
      } else {
        setSwitchError(errorText(error));
      }
    } finally {
      setSwitching("");
    }
  }

  useEffect(() => {
    if (!roomId) {
      setRoomContext(null);
      setQuestions([]);
      return;
    }
    const controller = new AbortController();
    setContextError("");
    void api.getSpeakerRoom(roomId, controller.signal)
      .then((context) => {
        if (controller.signal.aborted) return;
        setRoomContext(context);
        setQuestionsEnabled(context.settings.questions_enabled);
      })
      .catch((error: unknown) => {
        if (!(error instanceof DOMException && error.name === "AbortError")) setContextError(errorText(error));
      });
    return () => controller.abort();
  }, [roomId]);

  useEffect(() => {
    if (!roomId || !session?.authenticated || !questionsEnabled) {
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
  }, [roomId, session?.authenticated, questionsEnabled]);

  const visibleQuestions = questions.filter((question) => question.status !== "hidden");

  return (
    <main className="app-shell">
      <header className="app-header">
        <div className="brand-lockup"><img className="brand-mark" src="/parro-logo.png" alt="" aria-hidden="true" /><div><p className="brand-name">Parro</p><p className="brand-caption">{t("발표자", "Speaker")}</p></div></div>
      </header>

      {sessionLoading && <div className="card loading-state" role="status"><span className="loading-dot" />{t("발표자 세션 확인 중…", "Checking speaker session…")}</div>}
      {sessionError && !sessionLoading && <section className="card"><div className="notice error" role="alert">{sessionError}</div><p className="muted small context-footnote">{t("공유받은 초대 링크를 다시 열거나 운영자에게 새 초대를 요청하세요.", "Open the invitation link again or ask the organizer for a new one.")}</p></section>}

      {session?.authenticated && <div className="stack">
        {roomContext ? <section className="page-intro"><p className="eyebrow">{roomContext.event.name}</p><h1>{roomContext.room.title}</h1></section>
          : contextError ? <p className="notice error" role="alert">{t("방 정보를 불러오지 못했습니다", "Could not load the room")}: {contextError}</p>
          : <div className="card loading-state" role="status"><span className="loading-dot" />{t("방 정보 불러오는 중…", "Loading room…")}</div>}
        {rooms.length > 1 && <section className="card" aria-labelledby="room-picker-title">
          <div className="card-head"><div><h2 id="room-picker-title">{t("발표 방", "Presentation room")}</h2><p className="muted small">{t("방을 바꾸면 이전 방의 마이크 연결은 끊깁니다.", "Switching rooms disconnects the microphone from the previous room.")}</p></div></div>
          <div className="room-picker" aria-label={t("발표 방 선택", "Choose the presentation room")}>{rooms.map((room) => <button key={room.id} className="room-choice" type="button" aria-pressed={roomId === room.id} onClick={() => void selectRoom(room.id)} disabled={Boolean(switching)}><span><strong>{room.title}</strong>{switching === room.id && <small>{t("이동 중…", "Switching…")}</small>}</span><span aria-hidden="true">{roomId === room.id ? "✓" : "›"}</span></button>)}</div>
          {switchError && <p className="notice error" role="alert">{t("방을 바꾸지 못했습니다", "Could not switch rooms")}: {switchError}</p>}
        </section>}
        {roomContext && <RoomAudio key={roomContext.room.id} roomId={roomContext.room.id} role="speaker" session={session} uiLanguage={UI} onState={(state) => setQuestionsEnabled(state.questions_enabled)} />}

        {roomContext && questionsEnabled && <section className="card" aria-labelledby="questions-title">
          <div className="card-head"><div><h2 id="questions-title">{t("참가자 질문", "Audience questions")}</h2></div></div>
          {questionsError && <p className="notice error" role="alert">{t("질문을 불러오지 못했습니다", "Could not load questions")}: {questionsError}</p>}
          {questionsLoading && questions.length === 0 ? <div className="loading-state" role="status"><span className="loading-dot" />{t("질문 불러오는 중…", "Loading questions…")}</div> : visibleQuestions.length === 0 ? <div className="empty-state"><p>{t("참가자가 질문을 보내면 여기에 표시됩니다.", "Audience questions appear here.")}</p></div> : <ul className="question-list">{visibleQuestions.map((question) => <li className="question-card" key={question.id}><div className="question-topline"><div className="question-copy"><strong>{question.nickname || t("익명 참가자", "Anonymous")}</strong>{question.translation_status === "pending" || question.translation_status === "failed" ? <div className="question-meta"><span className={`status-pill ${translationTone(question.translation_status)}`}>{translationLabel(question.translation_status)}</span></div> : null}</div></div><p className="question-text">{question.source_text || t("질문 내용이 없습니다.", "No question text.")}</p>{question.translated_text && <p className="question-translation">{question.translated_text}</p>}</li>)}</ul>}
        </section>}
      </div>}
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
