import { StrictMode, useState } from "react";
import { createRoot } from "react-dom/client";
import { api, type EventInfo, type Question, type SessionInfo } from "../../shared/api";

// Organizer / Admin console: create event, manage sessions, moderate the Q&A
// public thread. Live status monitoring binds to the reliability StatusBoard
// once a live event is running.
function App() {
  const [event, setEvent] = useState<EventInfo | null>(null);
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [thread, setThread] = useState<Question[]>([]);
  const [name, setName] = useState("Apache Community Meetup");
  const [title, setTitle] = useState("Keynote");

  async function createEvent() {
    setEvent(await api.createEvent(name));
  }
  async function addSession() {
    if (!event) return;
    await api.createSession(event.id, title);
    setSessions(await api.listSessions(event.id));
  }
  async function refreshThread(sessionId: string) {
    setThread(await api.thread(sessionId));
  }

  return (
    <main style={{ fontFamily: "system-ui", padding: 24, maxWidth: 720 }}>
      <h1>Parro — Organizer / Admin</h1>
      {!event ? (
        <div>
          <input value={name} onChange={(e) => setName(e.target.value)} />
          <button onClick={createEvent}>Create event</button>
        </div>
      ) : (
        <>
          <p>
            Event <code>{event.id}</code> · join token <code>{event.join_token}</code>
          </p>
          <div>
            <input value={title} onChange={(e) => setTitle(e.target.value)} />
            <button onClick={addSession}>Add session</button>
          </div>
          <ul>
            {sessions.map((s) => (
              <li key={s.id}>
                {s.title} {s.is_live ? "● LIVE" : ""}{" "}
                <button onClick={() => refreshThread(s.id)}>Q&amp;A</button>
              </li>
            ))}
          </ul>
          <ul>
            {thread.map((q) => (
              <li key={q.id}>
                [{q.mode}] {q.translated_text ?? q.source_text}{" "}
                <button onClick={() => api.hideQuestion(q.id)}>Hide</button>
              </li>
            ))}
          </ul>
        </>
      )}
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
