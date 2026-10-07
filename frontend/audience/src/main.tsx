import { StrictMode, useEffect, useRef, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { api, ApiError, newClientRequestId, type Language, type PublicEventInfo, type Question, type SessionInfo } from "../../shared/api";
import { RoomAudio } from "../../shared/RoomAudio";
import "../../shared/styles.css";

function errorText(error: unknown, language: Language | null = null): string {
  const en = language === "en";
  if (error instanceof ApiError) {
    if (error.status === 429) return error.retryAfterSeconds
      ? (en ? `Too many questions. Try again in ${error.retryAfterSeconds}s.` : `질문 전송이 잠시 제한되었습니다. ${error.retryAfterSeconds}초 후 다시 시도해 주세요.`)
      : (en ? "Too many questions. Try again shortly." : "질문 전송이 잠시 제한되었습니다. 잠시 후 다시 시도해 주세요.");
    if (error.status === 401 || error.status === 403) return en ? "Your session could not be verified. Open the event link again." : "참가 세션을 확인할 수 없습니다. 행사 링크를 다시 열고 입장해 주세요.";
    return error.message;
  }
  return error instanceof Error ? error.message : en ? "The request could not be completed." : "요청을 완료하지 못했습니다.";
}

function translationLabel(status: Question["translation_status"], t: (ko: string, en: string) => string): string {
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
  const initialParams = new URLSearchParams(location.search);
  const publicToken = initialParams.get("event") ?? "";
  const roomParam = initialParams.get("room");
  const [eventInfo, setEventInfo] = useState<PublicEventInfo | null>(null);
  const [loadingEvent, setLoadingEvent] = useState(Boolean(publicToken));
  const [eventError, setEventError] = useState("");
  const [roomId, setRoomId] = useState("");
  const [language, setLanguage] = useState<Language | null>(null);
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [joiningLanguage, setJoiningLanguage] = useState<Language | null>(null);
  const [joinError, setJoinError] = useState("");
  const [nickname, setNickname] = useState("");
  const [hasNickname, setHasNickname] = useState(false);
  const [questionText, setQuestionText] = useState("");
  const [questionState, setQuestionState] = useState<"idle" | "sending" | "success" | "error">("idle");
  const [questionError, setQuestionError] = useState("");
  const [ownQuestions, setOwnQuestions] = useState<Record<string, Question[]>>({});
  // Organizer setting; the live room state keeps it current after loading.
  const [questionsEnabled, setQuestionsEnabled] = useState(true);
  const activeQuestion = useRef<AbortController | null>(null);
  const requestIds = useRef<Record<string, string>>({});
  const viewGeneration = useRef(0);

  useEffect(() => {
    if (!publicToken) {
      setLoadingEvent(false);
      setEventError("참가 링크에 행사 토큰이 없습니다. 행사 운영자에게 QR 또는 링크를 요청해 주세요.");
      return;
    }
    const controller = new AbortController();
    setLoadingEvent(true);
    void api.getPublicEvent(publicToken, controller.signal)
      .then(async (data) => {
        if (controller.signal.aborted) return;
        setEventInfo(data);
        setQuestionsEnabled(data.settings.questions_enabled);
        const matchingRoom = data.rooms.find((room) => room.id === roomParam);
        // A single-room event has nothing to choose.
        const nextRoomId = matchingRoom?.id ?? (data.rooms.length === 1 ? data.rooms[0]!.id : "");
        setRoomId(nextRoomId);
        if (roomParam && !matchingRoom) setEventError("링크의 방을 찾지 못했습니다. 아래 목록에서 참가할 방을 선택해 주세요.");
        else setEventError("");
        const url = new URL(location.href);
        url.searchParams.set("event", publicToken);
        if (nextRoomId) url.searchParams.set("room", nextRoomId);
        else url.searchParams.delete("room");
        history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
        const restored = await api.me("audience", controller.signal);
        if (!controller.signal.aborted && restored.authenticated && restored.event_id === data.event.id) {
          setSession(restored);
          setLanguage(restored.chosen_language ?? null);
        }
      })
      .catch((error: unknown) => {
        if (!(error instanceof DOMException && error.name === "AbortError")) setEventError(errorText(error));
      })
      .finally(() => { if (!controller.signal.aborted) setLoadingEvent(false); });
    return () => controller.abort();
  }, [publicToken, roomParam]);

  useEffect(() => {
    return () => activeQuestion.current?.abort();
  }, []);

  useEffect(() => {
    activeQuestion.current?.abort();
    activeQuestion.current = null;
  }, [roomId]);

  const selectedRoom = eventInfo?.rooms.find((room) => room.id === roomId) ?? null;
  const myQuestions = roomId ? ownQuestions[roomId] ?? [] : [];
  const joined = Boolean(session?.authenticated && language);

  async function joinWithLanguage(nextLanguage: Language) {
    if (!eventInfo || joiningLanguage) return;
    viewGeneration.current += 1;
    activeQuestion.current?.abort();
    setQuestionState("idle");
    setJoiningLanguage(nextLanguage);
    setJoinError("");
    try {
      const joinedSession = await api.join(eventInfo.event.id, publicToken, nextLanguage);
      if (!joinedSession.authenticated) throw new Error("입장 세션을 만들지 못했습니다. 행사 링크를 확인해 주세요.");
      setSession(joinedSession);
      setLanguage(nextLanguage);
    } catch (error) {
      setJoinError(errorText(error));
    } finally {
      setJoiningLanguage(null);
    }
  }

  function chooseRoom(nextRoomId: string) {
    if (nextRoomId === roomId) return;
    viewGeneration.current += 1;
    activeQuestion.current?.abort();
    activeQuestion.current = null;
    setRoomId(nextRoomId);
    setEventError("");
    setQuestionState("idle");
    setQuestionError("");
    const url = new URL(location.href);
    url.searchParams.set("event", publicToken);
    url.searchParams.set("room", nextRoomId);
    history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
  }

  function handleQuestionChange(value: string) {
    setQuestionText(value);
    if (roomId) requestIds.current[roomId] = "";
    if (questionState === "error" || questionState === "success") setQuestionState("idle");
    setQuestionError("");
  }

  async function submitQuestion(eventTarget: FormEvent<HTMLFormElement>) {
    eventTarget.preventDefault();
    if (!joined || !selectedRoom || !questionText.trim() || questionState === "sending") return;
    if (!hasNickname && !nickname.trim()) {
      setQuestionError(language === "en" ? "Enter a nickname before your first question." : "첫 질문을 보내기 전에 닉네임을 입력해 주세요.");
      setQuestionState("error");
      return;
    }
    const submittedRoomId = selectedRoom.id;
    const submittedGeneration = viewGeneration.current;
    const submittedText = questionText.trim();
    const submittedNickname = nickname.trim();
    const controller = new AbortController();
    activeQuestion.current?.abort();
    activeQuestion.current = controller;
    const stableRequestId = requestIds.current[submittedRoomId] || newClientRequestId();
    requestIds.current[submittedRoomId] = stableRequestId;
    setQuestionState("sending");
    setQuestionError("");
    try {
      const created = await api.postQuestion(submittedRoomId, submittedNickname, submittedText, stableRequestId, controller.signal);
      if (controller.signal.aborted || submittedGeneration !== viewGeneration.current) return;
      const visibleQuestion = { ...created, source_text: created.source_text ?? submittedText };
      setOwnQuestions((current) => ({
        ...current,
        [submittedRoomId]: [visibleQuestion, ...(current[submittedRoomId] ?? []).filter((item) => item.id !== created.id)],
      }));
      if (submittedGeneration === viewGeneration.current) {
        setQuestionText("");
        setQuestionState("success");
        setHasNickname(true);
        requestIds.current[submittedRoomId] = "";
      }
    } catch (error) {
      if (controller.signal.aborted || (error instanceof DOMException && error.name === "AbortError")) return;
      setQuestionError(errorText(error, language));
      setQuestionState("error");
    } finally {
      if (activeQuestion.current === controller) activeQuestion.current = null;
    }
  }

  const multipleRooms = (eventInfo?.rooms.length ?? 0) > 1;
  // Once a language is chosen the page speaks only that language.
  const t = (ko: string, en: string) => !joined ? `${ko} · ${en}` : language === "en" ? en : ko;

  return (
    <main className="app-shell">
      <header className="app-header">
        <div className="brand-lockup"><img className="brand-mark" src="/parro-logo.png" alt="" aria-hidden="true" /><div><p className="brand-name">Parro</p><p className="brand-caption">{t("실시간 자막", "Live captions")}</p></div></div>
      </header>

      {loadingEvent && <div className="card loading-state" role="status"><span className="loading-dot" />행사 정보 불러오는 중…</div>}
      {eventError && <p className={`notice ${eventInfo ? "warning" : "error"}`} role={eventInfo ? "status" : "alert"}>{eventError}</p>}
      {!loadingEvent && !eventInfo && <section className="card"><div className="empty-state"><strong>참가 행사를 찾을 수 없습니다.</strong><p>행사 QR 코드나 링크로 다시 접속해 주세요.</p></div></section>}

      {eventInfo && (
        <div className="stack">
          <section className="card" aria-labelledby="event-title">
            <div className="card-head"><div><h2 id="event-title">{eventInfo.event.name}{joined && selectedRoom && <> · {selectedRoom.title}</>}</h2></div></div>
            {eventInfo.rooms.length === 0 ? <div className="empty-state"><strong>참가 가능한 방이 없습니다.</strong><p>행사 운영자에게 방 구성을 확인해 주세요.</p></div> : <>
              {multipleRooms && <div className="field"><span className="field-label">{selectedRoom ? t("방", "Room") : t("참가할 방 선택", "Choose a room")}</span><div className="room-picker" role="group" aria-label="참가할 행사 방">{eventInfo.rooms.map((room) => <button key={room.id} className="room-choice" type="button" aria-pressed={roomId === room.id} onClick={() => chooseRoom(room.id)}><strong>{room.title}</strong><span aria-hidden="true">{roomId === room.id ? "✓" : "›"}</span></button>)}</div></div>}
              {selectedRoom && !joined && <div className="field mt-12">
                <span className="field-label">자막 언어 · Caption language</span>
                {joinError && <p className="notice error" role="alert">{joinError}</p>}
                <div className="language-options" role="group" aria-label="표시 언어 선택">
                  <button className="language-option" type="button" aria-pressed="false" onClick={() => void joinWithLanguage("ko")} disabled={joiningLanguage !== null}><strong>한국어</strong><span>Korean · 한국어</span></button>
                  <button className="language-option" type="button" aria-pressed="false" onClick={() => void joinWithLanguage("en")} disabled={joiningLanguage !== null}><strong>English</strong><span>영어 · English</span></button>
                </div>
                {joiningLanguage && <div className="loading-state" role="status"><span className="loading-dot" />{joiningLanguage === "ko" ? "한국어로 입장하는 중…" : "Joining in English…"}</div>}
              </div>}
              {joined && <div className="field mt-12"><label htmlFor="audience-language">{t("자막 언어", "Caption language")}</label><select id="audience-language" className="input" value={language ?? "ko"} disabled={joiningLanguage !== null} onChange={(event) => void joinWithLanguage(event.target.value as Language)}><option value="ko">한국어</option><option value="en">English</option></select></div>}
            </>}
          </section>

          {joined && selectedRoom && <>
            {session && language && <RoomAudio key={`${selectedRoom.id}:${language}`} roomId={selectedRoom.id} role="audience" session={session} language={language} uiLanguage={language} onState={(state) => setQuestionsEnabled(state.questions_enabled)} />}

            {questionsEnabled && <section className="card" aria-labelledby="ask-title">
              <div className="card-head"><div><h2 id="ask-title">{t("질문하기", "Ask a question")}</h2></div></div>
              <form className="form-stack" onSubmit={submitQuestion}>
                {!hasNickname && <div className="field"><label htmlFor="audience-nickname">{t("닉네임", "Nickname")}</label><input className="input" id="audience-nickname" value={nickname} onChange={(eventTarget) => setNickname(eventTarget.target.value)} maxLength={80} autoComplete="nickname" placeholder={t("예: 민지", "e.g. Minji")} required /></div>}
                <div className="field"><label htmlFor="audience-question">{t("질문", "Question")}</label><textarea className="textarea" id="audience-question" value={questionText} onChange={(eventTarget) => handleQuestionChange(eventTarget.target.value)} maxLength={4000} placeholder={t("발표자에게 궁금한 점을 적어 주세요.", "What would you like to ask the speaker?")} required /></div>
                {questionError && <p className="notice error" role="alert">{questionError}</p>}
                {questionState === "success" && <p className="notice success" role="status">{t("질문을 보냈습니다.", "Question sent.")}</p>}
                <div className="button-row"><button className="btn btn-primary" type="submit" disabled={questionState === "sending" || !questionText.trim()}>{questionState === "sending" ? t("보내는 중…", "Sending…") : t("질문 보내기", "Send question")}</button></div>
                <p className="field-hint">{hasNickname && <><strong>{nickname}</strong> · </>}{t("질문은 닉네임과 함께 저장되고, 번역을 위해 외부 AI 제공자에게 전송될 수 있습니다.", "Questions are stored with your nickname and may be sent to an AI provider for translation.")}</p>
              </form>
              {myQuestions.length > 0 && <>
                <h3 className="mt-12" id="my-questions-title">{t("내 질문", "Your questions")}</h3>
                <ul className="question-list" aria-labelledby="my-questions-title">{myQuestions.map((question) => <li className="question-card" key={question.id}><p className="question-text">{question.source_text ?? questionText}</p>{question.translated_text && <p className="question-translation">{question.translated_text}</p>}{(question.translation_status === "pending" || question.translation_status === "failed") && <div className="question-meta"><span className={`status-pill ${translationTone(question.translation_status)}`}>{translationLabel(question.translation_status, t)}</span></div>}</li>)}</ul>
              </>}
            </section>}
          </>}
        </div>
      )}
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
