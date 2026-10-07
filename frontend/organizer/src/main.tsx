import { StrictMode, useEffect, useRef, useState, type FormEvent } from "react";
import { createRoot } from "react-dom/client";
import QRCode from "qrcode";
import { api, ApiError, type EventInfo, type Question, type RoomInfo, type SessionInfo, type SpeakerInvite } from "../../shared/api";
import { RoomAudio } from "../../shared/RoomAudio";
import { EventSettingsEditor } from "./EventSettingsEditor";
import { GlossaryEditor } from "./GlossaryEditor";
import "../../shared/styles.css";

function messageForError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401 || error.status === 403) return "권한이 없거나 세션이 만료되었습니다. 다시 로그인해 주세요.";
    if (error.status === 429) return "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.";
    return error.message;
  }
  return error instanceof Error ? error.message : "요청을 완료하지 못했습니다.";
}

function copyText(value: string): Promise<void> {
  if (!navigator.clipboard?.writeText) return Promise.reject(new Error("이 브라우저에서는 자동 복사를 사용할 수 없습니다. 링크를 직접 선택해 복사해 주세요."));
  return navigator.clipboard.writeText(value);
}

function eventAudienceUrl(token: string): string {
  const url = new URL("/audience/", location.origin);
  url.searchParams.set("event", token);
  return url.toString();
}

function roomAudienceUrl(token: string, roomId: string): string {
  const url = new URL(eventAudienceUrl(token));
  url.searchParams.set("room", roomId);
  return url.toString();
}

function App() {
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [sessionLoading, setSessionLoading] = useState(true);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [loginError, setLoginError] = useState("");
  const [events, setEvents] = useState<EventInfo[]>([]);
  const [event, setEvent] = useState<EventInfo | null>(null);
  const [rooms, setRooms] = useState<RoomInfo[]>([]);
  const [roomId, setRoomId] = useState("");
  const [eventName, setEventName] = useState("");
  const [roomNames, setRoomNames] = useState(["Talk 1", "Talk 2", "Workshop"]);
  const [creatingEvent, setCreatingEvent] = useState(false);
  const [workspaceLoading, setWorkspaceLoading] = useState(false);
  const [pageError, setPageError] = useState("");
  const [notice, setNotice] = useState("");
  const [questions, setQuestions] = useState<Question[]>([]);
  const [questionsLoading, setQuestionsLoading] = useState(false);
  const [questionsError, setQuestionsError] = useState("");
  const [hidingQuestion, setHidingQuestion] = useState("");
  const [invites, setInvites] = useState<SpeakerInvite[]>([]);
  const [invitesLoading, setInvitesLoading] = useState(false);
  const [invitesError, setInvitesError] = useState("");
  const [inviteBusy, setInviteBusy] = useState(false);
  const [inviteUrl, setInviteUrl] = useState("");
  const [qrUrl, setQrUrl] = useState("");
  const [eventQrUrl, setEventQrUrl] = useState("");
  const [qrError, setQrError] = useState("");
  const [copyState, setCopyState] = useState<Record<string, string>>({});
  const eventLoad = useRef<AbortController | null>(null);
  const roomIdRef = useRef("");

  async function loadWorkspace(signal?: AbortSignal, restore = true) {
    setWorkspaceLoading(true);
    setPageError("");
    try {
      const listedEvents = await api.listEvents(signal);
      setEvents(listedEvents);
      if (!restore) return;
      const params = new URLSearchParams(location.search);
      const restoreEventId = params.get("event");
      const restoreRoomId = params.get("room");
      if (!restoreEventId) return;
      const restoredEvent = listedEvents.find((item) => item.id === restoreEventId)
        ?? await api.getEvent(restoreEventId, signal);
      await openEvent(restoredEvent, restoreRoomId);
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      setPageError(messageForError(error));
    } finally {
      if (!signal?.aborted) setWorkspaceLoading(false);
    }
  }

  async function openEvent(nextEvent: EventInfo, preferredRoomId: string | null = null, updateUrl = true) {
    eventLoad.current?.abort();
    const controller = new AbortController();
    eventLoad.current = controller;
    setEvent(nextEvent);
    setRooms([]);
    setRoomId("");
    roomIdRef.current = "";
    setQuestions([]);
    setInvites([]);
    setInviteUrl("");
    setCopyState({});
    setWorkspaceLoading(true);
    setPageError("");
    try {
      const nextRooms = await api.listRooms(nextEvent.id, controller.signal);
      if (controller.signal.aborted) return;
      setRooms(nextRooms);
      const chosenRoom = nextRooms.find((room) => room.id === preferredRoomId)?.id ?? nextRooms[0]?.id ?? "";
      setRoomId(chosenRoom);
      roomIdRef.current = chosenRoom;
      if (updateUrl) {
        const url = new URL(location.href);
        url.searchParams.set("event", nextEvent.id);
        if (chosenRoom) url.searchParams.set("room", chosenRoom);
        else url.searchParams.delete("room");
        history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      setPageError(messageForError(error));
    } finally {
      if (!controller.signal.aborted) setWorkspaceLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    async function boot() {
      try {
        const current = await api.me("admin", controller.signal);
        if (controller.signal.aborted) return;
        setSession(current);
        if (current.authenticated) await loadWorkspace(controller.signal);
      } catch (error) {
        if (!(error instanceof DOMException && error.name === "AbortError")) setPageError(messageForError(error));
      } finally {
        if (!controller.signal.aborted) setSessionLoading(false);
      }
    }
    void boot();
    return () => {
      controller.abort();
      eventLoad.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (!session?.authenticated || !roomId) {
      setQuestions([]);
      setQuestionsLoading(false);
      return;
    }
    setQuestions([]);
    setQuestionsError("");
    setQuestionsLoading(true);
    let active = true;
    let busy = false;
    let firstLoad = true;
    let controller: AbortController | null = null;
    const poll = async () => {
      if (busy || !active) return;
      busy = true;
      controller = new AbortController();
      if (firstLoad) setQuestionsLoading(true);
      try {
        const nextQuestions = await api.listQuestions(roomId, "admin", controller.signal);
        if (!active || controller.signal.aborted) return;
        setQuestions(nextQuestions);
        setQuestionsError("");
      } catch (error) {
        if (active && !(error instanceof DOMException && error.name === "AbortError")) setQuestionsError(messageForError(error));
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

  useEffect(() => {
    if (!session?.authenticated || !roomId) {
      setInvites([]);
      setInvitesLoading(false);
      return;
    }
    const controller = new AbortController();
    setInvitesLoading(true);
    setInvitesError("");
    void api.listSpeakerInvites(roomId, controller.signal)
      .then((list) => { if (!controller.signal.aborted) setInvites(list); })
      .catch((error: unknown) => {
        if (!(error instanceof DOMException && error.name === "AbortError")) setInvitesError(messageForError(error));
      })
      .finally(() => { if (!controller.signal.aborted) setInvitesLoading(false); });
    return () => controller.abort();
  }, [roomId, session?.authenticated]);

  const selectedRoom = rooms.find((room) => room.id === roomId) ?? null;
  const eventUrl = event ? eventAudienceUrl(event.join_token) : "";
  const roomUrl = event && selectedRoom ? roomAudienceUrl(event.join_token, selectedRoom.id) : "";

  useEffect(() => {
    let current = true;
    setQrUrl("");
    setEventQrUrl("");
    setQrError("");
    if (!roomUrl) {
      return () => { current = false; };
    }
    void Promise.all([roomUrl, eventUrl].map((url) =>
      QRCode.toDataURL(url, { width: 280, margin: 1, errorCorrectionLevel: "M" }),
    ))
      .then(([roomQr, eventQr]) => { if (current) { setQrUrl(roomQr); setEventQrUrl(eventQr); } })
      .catch(() => { if (current) setQrError("QR 생성에 실패했습니다. 입장 링크를 복사해 공유할 수 있습니다."); });
    return () => { current = false; };
  }, [roomUrl, eventUrl]);

  async function handleLogin(eventTarget: FormEvent<HTMLFormElement>) {
    eventTarget.preventDefault();
    setLoginError("");
    setSessionLoading(true);
    try {
      const nextSession = await api.adminLogin(username, password);
      setSession(nextSession);
      setPassword("");
      if (nextSession.authenticated) await loadWorkspace(undefined, true);
    } catch (error) {
      setLoginError(messageForError(error));
    } finally {
      setSessionLoading(false);
    }
  }

  async function handleLogout() {
    if (inviteBusy || hidingQuestion || creatingEvent) return;
    try {
      await api.adminLogout();
    } catch (error) {
      setPageError(messageForError(error));
      return;
    }
    setSession({ authenticated: false, setup_required: false, role: null });
    setEvents([]);
    setEvent(null);
    setRooms([]);
    setRoomId("");
    roomIdRef.current = "";
    setQuestions([]);
    setInvites([]);
  }

  async function handleCreateEvent(eventTarget: FormEvent<HTMLFormElement>) {
    eventTarget.preventDefault();
    if (inviteBusy || hidingQuestion || creatingEvent) return;
    const cleanName = eventName.trim();
    const cleanRooms = roomNames.map((title) => title.trim()).filter(Boolean);
    if (!cleanName || cleanRooms.length === 0) {
      setPageError("행사 이름과 방 이름을 하나 이상 입력해 주세요.");
      return;
    }
    setCreatingEvent(true);
    setPageError("");
    setNotice("");
    try {
      const created = await api.createEvent(cleanName, cleanRooms.map((title) => ({ title })));
      setEvents((current) => [created, ...current.filter((item) => item.id !== created.id)]);
      await openEvent(created);
      setEventName("");
      setNotice("행사와 방을 만들었습니다. 공개 링크를 복사해 참가자와 공유하세요.");
    } catch (error) {
      setPageError(messageForError(error));
    } finally {
      setCreatingEvent(false);
    }
  }

  function selectRoom(nextRoomId: string) {
    if (inviteBusy || hidingQuestion) return;
    setRoomId(nextRoomId);
    roomIdRef.current = nextRoomId;
    setInviteUrl("");
    setCopyState({});
    setQuestions([]);
    setQuestionsLoading(Boolean(nextRoomId));
    setQuestionsError("");
    setInvites([]);
    setInvitesLoading(Boolean(nextRoomId));
    if (event) {
      const url = new URL(location.href);
      url.searchParams.set("event", event.id);
      url.searchParams.set("room", nextRoomId);
      history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
    }
  }

  async function handleDownloadQr(url: string, label: string) {
    try {
      // Print-ready size: the on-screen QR is only 280px.
      const href = await QRCode.toDataURL(url, { width: 1024, margin: 2, errorCorrectionLevel: "M" });
      const link = document.createElement("a");
      link.href = href;
      link.download = qrFileName(label);
      link.click();
    } catch {
      setQrError("QR 이미지를 만들지 못했습니다. 입장 링크를 복사해 공유할 수 있습니다.");
    }
  }

  async function handleCopy(key: string, value: string) {
    try {
      await copyText(value);
      setCopyState((current) => ({ ...current, [key]: "복사했습니다." }));
    } catch (error) {
      setCopyState((current) => ({ ...current, [key]: messageForError(error) }));
    }
  }

  async function refreshQuestionsNow(targetRoomId = roomId) {
    if (!targetRoomId) return;
    try {
      const nextQuestions = await api.listQuestions(targetRoomId, "admin");
      if (roomIdRef.current === targetRoomId) {
        setQuestions(nextQuestions);
        setQuestionsError("");
      }
    } catch (error) {
      if (roomIdRef.current === targetRoomId) setQuestionsError(messageForError(error));
    }
  }

  async function handleHide(question: Question) {
    const targetRoomId = roomId;
    if (!targetRoomId || question.status === "hidden") return;
    setHidingQuestion(question.id);
    try {
      await api.hideQuestion(targetRoomId, question.id);
      if (roomIdRef.current !== targetRoomId) return;
      setQuestions((current) => current.map((item) => item.id === question.id ? { ...item, status: "hidden" } : item));
      await refreshQuestionsNow(targetRoomId);
      if (roomIdRef.current === targetRoomId) setNotice("질문을 숨겼습니다.");
    } catch (error) {
      if (roomIdRef.current === targetRoomId) setQuestionsError(messageForError(error));
    } finally {
      if (roomIdRef.current === targetRoomId) setHidingQuestion("");
    }
  }

  async function handleIssueInvite() {
    if (!selectedRoom) return;
    setInviteBusy(true);
    setInvitesError("");
    try {
      const issued = await api.issueSpeakerInvite(selectedRoom.id);
      const url = new URL("/speaker/", location.origin);
      url.searchParams.set("room", selectedRoom.id);
      url.hash = `invite=${encodeURIComponent(issued.secret)}`;
      setInviteUrl(url.toString());
      const current = await api.listSpeakerInvites(selectedRoom.id);
      setInvites(current);
      setNotice("발표자 초대 링크를 발급했습니다. 링크는 이 화면에서만 표시됩니다.");
    } catch (error) {
      setInvitesError(messageForError(error));
    } finally {
      setInviteBusy(false);
    }
  }

  async function handleRevokeInvite(inviteId: string) {
    setInviteBusy(true);
    setInvitesError("");
    try {
      await api.revokeSpeakerInvite(inviteId);
      if (selectedRoom) setInvites(await api.listSpeakerInvites(selectedRoom.id));
      setNotice("발표자 초대를 회수했습니다.");
    } catch (error) {
      setInvitesError(messageForError(error));
    } finally {
      setInviteBusy(false);
    }
  }

  if (sessionLoading) {
    return <main className="app-shell"><div className="loading-state" role="status"><span className="loading-dot" />관리자 세션 확인 중…</div></main>;
  }

  if (!session?.authenticated) {
    return (
      <main className="app-shell">
        <header className="app-header">
          <div className="brand-lockup"><img className="brand-mark" src="/parro-logo.png" alt="" aria-hidden="true" /><div><p className="brand-name">Parro</p><p className="brand-caption">행사 운영 콘솔 · Event operations</p></div></div>
          <span className="role-pill">Organizer / 관리자</span>
        </header>
        <section className="page-intro"><p className="eyebrow">Organizer access</p><h1>행사를 안전하게 관리하세요</h1><p className="lede">관리자 계정으로 로그인해 행사, 방, 질문과 발표자 초대를 관리합니다.</p></section>
        <section className="card" aria-labelledby="login-title">
          <div className="card-head"><div><p className="section-kicker">Admin sign-in</p><h2 id="login-title">관리자 로그인</h2></div></div>
          {session?.setup_required && <div className="notice warning" role="status"><p><strong>관리자 설정이 필요합니다.</strong></p><p>서버 운영자가 안전한 관리자 자격 증명을 설정한 뒤 로그인할 수 있습니다. 기본 계정이나 공개 가입은 제공하지 않습니다.</p></div>}
          {loginError && <p className="notice error" role="alert">{loginError}</p>}
          {pageError && <p className="notice error" role="alert">{pageError}</p>}
          <form className="form-stack" onSubmit={handleLogin}>
            <div className="field"><label htmlFor="admin-username">사용자 이름 <span className="muted">/ Username</span></label><input className="input" id="admin-username" autoComplete="username" value={username} onChange={(eventTarget) => setUsername(eventTarget.target.value)} required /></div>
            <div className="field"><label htmlFor="admin-password">비밀번호 <span className="muted">/ Password</span></label><input className="input" id="admin-password" type="password" autoComplete="current-password" value={password} onChange={(eventTarget) => setPassword(eventTarget.target.value)} required /></div>
            <button className="btn btn-primary" type="submit" disabled={sessionLoading || session?.setup_required}>로그인 / Sign in</button>
          </form>
        </section>
      </main>
    );
  }

  return (
    <main className="app-shell">
      <header className="app-header">
        <div className="brand-lockup"><img className="brand-mark" src="/parro-logo.png" alt="" aria-hidden="true" /><div><p className="brand-name">Parro</p><p className="brand-caption">행사 운영 콘솔 · Event operations</p></div></div>
        <div className="button-row"><span className="role-pill">Organizer / 관리자</span><button className="btn btn-secondary btn-small" type="button" onClick={handleLogout} disabled={inviteBusy || Boolean(hidingQuestion) || creatingEvent}>로그아웃</button></div>
      </header>
      <section className="page-intro"><p className="eyebrow">Event workspace</p><h1>행사와 통역, 질문을 관리하세요</h1><p className="lede">행사별 방 구성, 참가 링크, 발표자 초대, 통역 상태와 공개 Q&amp;A를 한곳에서 관리합니다.</p></section>
      {pageError && <p className="notice error" role="alert">{pageError}</p>}
      {notice && <p className="notice success" role="status">{notice}</p>}

      <div className="layout-grid">
        <div className="stack">
          <section className="card" aria-labelledby="create-event-title">
            <div className="card-head"><div><p className="section-kicker">New event</p><h2 id="create-event-title">새 행사 만들기</h2><p>방 이름과 개수는 행사마다 직접 정할 수 있습니다.</p></div></div>
            <form className="form-stack" onSubmit={handleCreateEvent}>
              <div className="field"><label htmlFor="event-name">행사 이름</label><input className="input" id="event-name" value={eventName} onChange={(eventTarget) => setEventName(eventTarget.target.value)} maxLength={200} placeholder="예: 커뮤니티 밋업" required /></div>
              <fieldset className="form-stack fieldset-reset">
                <legend className="field-label">행사 방</legend>
                {roomNames.map((title, index) => (
                  <div className="room-title-row" key={`room-${index}`}>
                    <div className="field"><label className="screen-reader-only" htmlFor={`room-title-${index}`}>방 {index + 1} 이름</label><input className="input" id={`room-title-${index}`} value={title} onChange={(eventTarget) => setRoomNames((current) => current.map((name, itemIndex) => itemIndex === index ? eventTarget.target.value : name))} maxLength={100} placeholder={`방 ${index + 1} 이름`} /></div>
                    {roomNames.length > 1 && <button className="btn btn-danger btn-small" type="button" aria-label={`방 ${index + 1} 삭제`} onClick={() => setRoomNames((current) => current.filter((_, itemIndex) => itemIndex !== index))}>삭제</button>}
                  </div>
                ))}
                <div className="button-row"><button className="btn btn-secondary btn-small" type="button" onClick={() => setRoomNames((current) => [...current, ""])}>+ 방 추가</button><span className="field-hint">기본 이름은 예시이며 수정하거나 삭제할 수 있습니다.</span></div>
              </fieldset>
              <button className="btn btn-primary" type="submit" disabled={creatingEvent || inviteBusy || Boolean(hidingQuestion)}>{creatingEvent ? "만드는 중…" : "행사 만들기"}</button>
            </form>
          </section>

          <section className="card" aria-labelledby="events-title">
            <div className="card-head"><div><p className="section-kicker">Restore</p><h2 id="events-title">기존 행사</h2><p>행사를 선택하면 저장된 방 ID로 복원합니다.</p></div><button className="btn btn-secondary btn-small" type="button" onClick={() => void loadWorkspace(undefined, false)} disabled={workspaceLoading || inviteBusy || Boolean(hidingQuestion)}>새로고침</button></div>
            {workspaceLoading && events.length === 0 ? <div className="loading-state" role="status"><span className="loading-dot" />행사 목록 불러오는 중…</div> : events.length === 0 ? <div className="empty-state"><strong>등록된 행사가 없습니다.</strong><p>새 행사를 만들면 이 목록에서 다시 열 수 있습니다.</p></div> : (
              <ul className="event-list">
                {events.map((item) => <li className={`event-item${event?.id === item.id ? " active" : ""}`} key={item.id}><div className="event-info"><strong>{item.name}</strong><small>{item.status} · <span className="mono">{item.id}</span></small></div><button className="btn btn-secondary btn-small" type="button" onClick={() => void openEvent(item)} disabled={inviteBusy || Boolean(hidingQuestion)}>{event?.id === item.id ? "선택됨" : "열기"}</button></li>)}
              </ul>
            )}
          </section>
        </div>

        <div className="stack">
          {!event ? (
            <section className="card"><div className="empty-state"><strong>행사를 선택해 주세요.</strong><p>행사를 만들거나 기존 행사를 열면 방 링크, 초대와 Q&amp;A를 확인할 수 있습니다.</p></div></section>
          ) : (
            <>
              <section className="card" aria-labelledby="current-event-title">
                <div className="card-head"><div><p className="section-kicker">Current event</p><h2 id="current-event-title">{event.name}</h2><p>행사 상태: {event.status} · 이벤트 ID <code>{event.id}</code></p></div></div>
                {rooms.length > 0 ? <div className="room-picker" aria-label="행사 방 선택">{rooms.map((room) => <button key={room.id} className="room-choice" type="button" aria-pressed={roomId === room.id} onClick={() => selectRoom(room.id)} disabled={inviteBusy || Boolean(hidingQuestion)}><span><strong>{room.title}</strong><small>방 ID · <span className="mono">{room.id}</span></small></span><span aria-hidden="true">{roomId === room.id ? "✓" : "›"}</span></button>)}</div> : workspaceLoading ? <div className="loading-state" role="status"><span className="loading-dot" />방 목록 불러오는 중…</div> : <div className="empty-state"><strong>이 행사에 방이 없습니다.</strong><p>행사를 만들 때 방을 지정해 주세요.</p></div>}
              </section>

              <EventSettingsEditor key={`settings-${event.id}`} eventId={event.id} />
              <GlossaryEditor key={event.id} eventId={event.id} />

              {selectedRoom && (
                <>
                  <RoomAudio key={selectedRoom.id} roomId={selectedRoom.id} role="admin" session={session} />
                  <section className="card" aria-labelledby="links-title">
                    <div className="card-head"><div><p className="section-kicker">Audience access</p><h2 id="links-title">참가 링크와 QR</h2><p><strong>{event.name}</strong> · {selectedRoom.title}</p></div></div>
                    <div className="form-stack">
                      {qrError && <p className="notice error" role="alert">{qrError}</p>}
                      {eventQrUrl && <div className="qr-frame"><img className="qr-image" src={eventQrUrl} alt="행사 전체 입장 QR 코드" /></div>}
                      {eventQrUrl && <div className="button-row"><button className="btn btn-secondary btn-small" type="button" onClick={() => void handleDownloadQr(eventUrl, event.name)}>행사 QR 이미지 저장</button></div>}
                      <div className="field"><span className="field-label">행사 입장 링크 · 방 선택 가능</span><div className="link-panel"><code>{eventUrl}</code><button className="btn btn-secondary btn-small" type="button" onClick={() => void handleCopy("event", eventUrl)}>행사 링크 복사</button></div><p className="inline-feedback" role="status" aria-live="polite">{copyState.event ?? ""}</p></div>
                      <div className="qr-layout"><div className="qr-frame">{qrUrl ? <img className="qr-image" src={qrUrl} alt={`${selectedRoom.title} 입장 QR 코드`} /> : <span className="muted small" role="status">QR 준비 중…</span>}</div><div className="field"><span className="field-label">{selectedRoom.title} 바로 입장 링크</span><div className="link-panel"><code>{roomUrl}</code><button className="btn btn-secondary btn-small" type="button" onClick={() => void handleCopy("room", roomUrl)}>방 링크 복사</button></div><p className="inline-feedback" role="status" aria-live="polite">{copyState.room ?? ""}</p><span className="field-hint">QR은 선택한 방을 포함한 공개 URL입니다.</span>{qrUrl && <div className="button-row"><button className="btn btn-secondary btn-small" type="button" onClick={() => void handleDownloadQr(roomUrl, `${event.name} ${selectedRoom.title}`)}>방 QR 이미지 저장</button></div>}</div></div>
                    </div>
                  </section>

                  <section className="card" aria-labelledby="invite-title">
                    <div className="card-head"><div><p className="section-kicker">Speaker access</p><h2 id="invite-title">발표자 초대</h2><p>{selectedRoom.title} 방으로 제한된 초대 링크를 발급하고 회수합니다.</p></div></div>
                    <div className="button-row"><button className="btn btn-primary" type="button" onClick={() => void handleIssueInvite()} disabled={inviteBusy || Boolean(hidingQuestion)}>{inviteBusy ? "처리 중…" : "초대 링크 발급"}</button></div>
                    {inviteUrl && <div className="form-stack mt-14"><div className="notice warning"><p><strong>비밀 초대 링크</strong></p><p>이 링크는 지금만 표시됩니다. 발표자에게 안전하게 전달하세요.</p></div><div className="link-panel"><code>{inviteUrl}</code><button className="btn btn-secondary btn-small" type="button" onClick={() => void handleCopy("invite", inviteUrl)}>초대 링크 복사</button></div><p className="inline-feedback" role="status" aria-live="polite">{copyState.invite ?? ""}</p></div>}
                    {invitesError && <p className="notice error" role="alert">{invitesError}</p>}
                    <hr className="divider" />
                    <h3>발급된 초대</h3>
                    {invitesLoading ? <div className="loading-state mt-12" role="status"><span className="loading-dot" />초대 목록 불러오는 중…</div> : invites.length === 0 ? <div className="empty-state mt-12"><strong>초대가 없습니다.</strong><p>발급한 초대 링크의 만료와 회수 상태가 여기에 표시됩니다.</p></div> : <ul className="invite-list mt-12">{invites.map((invite) => <li className="invite-item" key={invite.id}><div><strong>{invite.revoked_at ? "회수됨" : isInviteExpired(invite.expires_at) ? "만료됨" : "유효한 초대"}</strong><small>만료: {new Date(invite.expires_at).toLocaleString("ko-KR")} · <span className="mono">{invite.id}</span></small></div>{!invite.revoked_at && !isInviteExpired(invite.expires_at) && <button className="btn btn-danger btn-small" type="button" onClick={() => void handleRevokeInvite(invite.id)} disabled={inviteBusy || Boolean(hidingQuestion)}>회수</button>}</li>)}</ul>}
                  </section>

                  <section className="card" aria-labelledby="questions-title">
                    <div className="card-head"><div><p className="section-kicker">Moderation · refresh every 2 seconds</p><h2 id="questions-title">공개 Q&amp;A</h2><p>{selectedRoom.title} 질문은 자동으로 갱신됩니다.</p></div><button className="btn btn-secondary btn-small" type="button" onClick={() => void refreshQuestionsNow()}>지금 새로고침</button></div>
                    {questionsError && <p className="notice error" role="alert">질문을 불러오지 못했습니다: {questionsError}</p>}
                    {questionsLoading && questions.length === 0 ? <div className="loading-state" role="status"><span className="loading-dot" />질문 불러오는 중…</div> : questions.length === 0 ? <div className="empty-state"><strong>아직 질문이 없습니다.</strong><p>참가자의 질문이 도착하면 이 목록에서 검토하고 숨길 수 있습니다.</p></div> : <ul className="question-list">{questions.map((question) => <li className={`question-card${question.status === "hidden" ? " hidden" : ""}`} key={question.id}><div className="question-topline"><div className="question-copy"><strong>{question.nickname || "익명 참가자"}</strong><div className="question-meta"><span>{question.mode}</span><span className={`status-pill ${translationTone(question.translation_status)}`}>{translationLabel(question.translation_status)}</span><span>{question.status === "hidden" ? "숨김" : question.status}</span></div></div>{question.status !== "hidden" && <button className="btn btn-danger btn-small" type="button" onClick={() => void handleHide(question)} disabled={Boolean(hidingQuestion) || inviteBusy}>{hidingQuestion === question.id ? "숨기는 중…" : "질문 숨기기"}</button>}</div><p className="question-text">{question.source_text || "질문 내용이 없습니다."}</p>{question.translated_text && <p className="question-translation">{question.translated_text}</p>}</li>)}</ul>}
                  </section>
                </>
              )}
            </>
          )}
        </div>
      </div>
      <footer className="app-footer"><p className="muted small">서버 연결, 마이크 입력, AI 처리, 실제 재생 상태는 서로 다릅니다. 발표자 접근과 통역 제어권을 별도로 관리하세요.</p></footer>
    </main>
  );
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

function isInviteExpired(expiresAt: string): boolean {
  const expiry = Date.parse(expiresAt);
  return Number.isFinite(expiry) && expiry <= Date.now();
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);

function qrFileName(label: string): string {
  const name = label.replace(/[\\/:*?"<>|\u0000-\u001f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 80);
  return `${name || "parro"} QR.png`;
}
