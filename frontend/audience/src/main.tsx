import { StrictMode, useEffect, useRef, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import { api, ApiError, newClientRequestId, type Language, type PublicEventInfo, type Question, type SessionInfo } from "../../shared/api";
import { RoomAudio } from "../../shared/RoomAudio";
import "../../shared/styles.css";

function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429) return error.retryAfterSeconds
      ? `질문 전송이 잠시 제한되었습니다. ${error.retryAfterSeconds}초 후 다시 시도해 주세요.`
      : "질문 전송이 잠시 제한되었습니다. 잠시 후 다시 시도해 주세요.";
    if (error.status === 401 || error.status === 403) return "참가 세션을 확인할 수 없습니다. 행사 링크를 다시 열고 입장해 주세요.";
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
  const [languageNotice, setLanguageNotice] = useState("");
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
        const nextRoomId = matchingRoom?.id ?? "";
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
      setLanguageNotice(nextLanguage === "ko" ? "표시 언어를 한국어로 선택했습니다." : "Display language set to English.");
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
      setQuestionError("첫 질문을 보내기 전에 닉네임을 입력해 주세요.");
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
      setQuestionError(errorText(error));
      setQuestionState("error");
    } finally {
      if (activeQuestion.current === controller) activeQuestion.current = null;
    }
  }

  return (
    <main className="app-shell">
      <header className="app-header">
        <div className="brand-lockup"><div className="brand-mark" aria-hidden="true">P</div><div><p className="brand-name">Parro</p><p className="brand-caption">행사 참가자 · Event audience</p></div></div>
        <span className="role-pill">Audience / 참가자</span>
      </header>
      <section className="page-intro"><p className="eyebrow">Join an event</p><h1>환영합니다 <span className="muted">/ Welcome</span></h1><p className="lede">로그인 없이 방을 선택하고 질문을 남길 수 있습니다. 행사별 안내를 확인하고 편한 언어를 선택하세요.</p></section>

      {loadingEvent && <div className="card loading-state" role="status"><span className="loading-dot" />행사 정보 불러오는 중…</div>}
      {eventError && <p className={`notice ${eventInfo ? "warning" : "error"}`} role={eventInfo ? "status" : "alert"}>{eventError}</p>}
      {joined && eventInfo && selectedRoom && <div className="sticky-context" role="group" aria-label="현재 행사와 방"><strong>{eventInfo.event.name}</strong><span>방 · {selectedRoom.title}</span><span>{language === "ko" ? "한국어" : "English"}</span></div>}
      {!loadingEvent && !eventInfo && <section className="card"><div className="empty-state"><strong>참가 행사를 찾을 수 없습니다.</strong><p>초대된 공개 행사 링크나 QR 코드로 다시 접속해 주세요.</p></div></section>}

      {eventInfo && (
        <div className="stack">
          <section className="card" aria-labelledby="event-title">
            <div className="card-head"><div><p className="section-kicker">Event · 행사</p><h2 id="event-title">{eventInfo.event.name}</h2><p>행사 상태: {eventInfo.event.status}</p></div><span className="status-pill neutral">공개 입장</span></div>
            {eventInfo.rooms.length === 0 ? <div className="empty-state"><strong>참가 가능한 방이 없습니다.</strong><p>행사 운영자에게 방 구성을 확인해 주세요.</p></div> : <>
              <div className="field"><span className="field-label">참가할 방 선택 · Choose a room</span><div className="room-picker" role="group" aria-label="참가할 행사 방">{eventInfo.rooms.map((room) => <button key={room.id} className="room-choice" type="button" aria-pressed={roomId === room.id} onClick={() => chooseRoom(room.id)}><span><strong>{room.title}</strong><small>방 ID · <span className="mono">{room.id}</span></small></span><span aria-hidden="true">{roomId === room.id ? "✓" : "›"}</span></button>)}</div></div>
              {selectedRoom && <p className="inline-feedback mt-10">선택한 방 / Selected room: <strong>{selectedRoom.title}</strong></p>}
            </>}
          </section>

          {selectedRoom && !joined && <section className="card" aria-labelledby="language-title">
            <div className="card-head"><div><p className="section-kicker">Language</p><h2 id="language-title">표시 언어를 선택하세요 <span className="muted">/ Choose your language</span></h2><p>선택 후 계정 없이 행사에 입장합니다.</p></div></div>
            {joinError && <p className="notice error" role="alert">{joinError}</p>}
            <div className="language-options" role="group" aria-label="표시 언어 선택">
              <button className="language-option" type="button" aria-pressed="false" onClick={() => void joinWithLanguage("ko")} disabled={joiningLanguage !== null}><strong>한국어</strong><span>Korean · 한국어</span></button>
              <button className="language-option" type="button" aria-pressed="false" onClick={() => void joinWithLanguage("en")} disabled={joiningLanguage !== null}><strong>English</strong><span>영어 · English</span></button>
            </div>
            {joiningLanguage && <div className="loading-state" role="status"><span className="loading-dot" />{joiningLanguage === "ko" ? "한국어로 입장하는 중…" : "Joining in English…"}</div>}
          </section>}

          {joined && selectedRoom && <>
            <section className="card" aria-labelledby="joined-title">
              <div className="field"><label htmlFor="audience-language">표시 언어 / Language</label><select id="audience-language" className="input" value={language ?? "ko"} disabled={joiningLanguage !== null} onChange={(event) => void joinWithLanguage(event.target.value as Language)}><option value="ko">한국어 / Korean</option><option value="en">English / 영어</option></select></div>
              <div className="card-head"><div><p className="section-kicker">Joined · 입장 완료</p><h2 id="joined-title">{eventInfo.event.name} · {selectedRoom.title}</h2><p>선택 언어 / Language: <strong>{language === "ko" ? "한국어 / Korean" : "English / 영어"}</strong></p></div><span className="status-pill complete">참가 중 · Joined</span></div>
              {languageNotice && <p className="inline-feedback mt-12" role="status">{languageNotice}</p>}
            </section>
            {session && language && <RoomAudio key={`${selectedRoom.id}:${language}`} roomId={selectedRoom.id} role="audience" session={session} language={language} onState={(state) => setQuestionsEnabled(state.questions_enabled)} />}

            {!questionsEnabled && <section className="card" aria-labelledby="ask-title"><div className="card-head"><div><p className="section-kicker">Questions</p><h2 id="ask-title">질문 받지 않음 <span className="muted">/ Questions are closed</span></h2><p>이 행사는 질문을 받지 않습니다. / This event is not taking questions.</p></div></div></section>}

            {questionsEnabled && <><section className="card" aria-labelledby="ask-title">
              <div className="card-head"><div><p className="section-kicker">Ask a question</p><h2 id="ask-title">질문 남기기 <span className="muted">/ Ask a question</span></h2><p>{selectedRoom.title} 방의 운영자와 발표자가 확인할 수 있습니다.</p></div></div>
              <form className="form-stack" onSubmit={submitQuestion}>
                <p className="field-hint">질문 내용은 설정된 외부 AI 제공자에게 전송될 수 있으며 닉네임과 함께 저장됩니다. Question text may be sent to an external AI provider and stored with your nickname.</p>
                {!hasNickname ? <div className="field"><label htmlFor="audience-nickname">첫 질문의 닉네임 · Nickname for your first question</label><input className="input" id="audience-nickname" value={nickname} onChange={(eventTarget) => setNickname(eventTarget.target.value)} maxLength={80} autoComplete="nickname" placeholder="예: 민지 / Minji" required /></div> : <div className="notice"><p>질문 닉네임 / Your nickname: <strong>{nickname}</strong></p></div>}
                <div className="field"><label htmlFor="audience-question">질문 · Question</label><textarea className="textarea" id="audience-question" value={questionText} onChange={(eventTarget) => handleQuestionChange(eventTarget.target.value)} maxLength={4000} placeholder="질문을 입력하세요. / Write your question." required /></div>
                {questionError && <p className="notice error" role="alert">{questionError}</p>}
                {questionState === "success" && <p className="notice success" role="status">질문을 전송했습니다. 번역 상태는 아래 목록에서 확인할 수 있습니다.</p>}
                <div className="button-row"><button className="btn btn-primary" type="submit" disabled={questionState === "sending" || !questionText.trim()}>{questionState === "sending" ? "전송 중… / Sending…" : "질문 보내기 / Send question"}</button><span className="field-hint">첫 질문 전송 후 닉네임은 이 참가 세션에서 유지됩니다.</span></div>
              </form>
            </section>

            <section className="card" aria-labelledby="my-questions-title">
              <div className="card-head"><div><p className="section-kicker">Your questions</p><h2 id="my-questions-title">내 질문</h2><p>이 목록은 이 브라우저에서 전송한 질문의 응답입니다.</p></div></div>
              {myQuestions.length === 0 ? <div className="empty-state"><strong>아직 보낸 질문이 없습니다.</strong><p>질문을 보내면 전송 및 번역 상태가 여기에 나타납니다.</p></div> : <ul className="question-list">{myQuestions.map((question) => <li className="question-card" key={question.id}><div className="question-topline"><div className="question-copy"><strong>{question.nickname || nickname || "참가자"}</strong><div className="question-meta"><span>{question.status}</span><span className={`status-pill ${translationTone(question.translation_status)}`}>{translationLabel(question.translation_status)}</span></div></div></div><p className="question-text">{question.source_text ?? questionText}</p>{question.translated_text && <p className="question-translation">{question.translated_text}</p>}</li>)}</ul>}
            </section></>}
          </>}
        </div>
      )}
      <footer className="app-footer"><p className="muted small">로그인 없이 참여할 수 있으며, 질문을 보낼 때만 닉네임이 필요합니다.</p></footer>
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
