import { StrictMode, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { api, connectCaptions, type CaptionMessage, type Direction } from "../../shared/api";

// Audience client: QR/URL join -> language select -> live captions (original +
// translation over the app WS) + text Q&A. Translated AUDIO arrives via the
// LiveKit track (wired when a live provider + media server are configured).
function App() {
  const params = new URLSearchParams(location.search);
  const eventId = params.get("event") ?? "";
  const sessionId = params.get("session") ?? "";

  const [language, setLanguage] = useState<string | null>(null);
  const [participantId, setParticipantId] = useState<string | null>(null);
  const [original, setOriginal] = useState("");
  const [translated, setTranslated] = useState("");
  const [question, setQuestion] = useState("");
  const wsRef = useRef<WebSocket | null>(null);

  async function joinAs(lang: string) {
    const p = await api.join(eventId, lang);
    setParticipantId(p.id);
    setLanguage(lang);
  }

  useEffect(() => {
    if (!language || !sessionId) return;
    const direction: Direction = language === "ko" ? "en-ko" : "ko-en";
    const ws = connectCaptions(sessionId, direction, (msg: CaptionMessage) => {
      if (msg.original !== undefined) setOriginal(msg.original);
      if (msg.caption !== undefined) setTranslated(msg.caption);
    });
    wsRef.current = ws;
    return () => ws.close();
  }, [language, sessionId]);

  if (!language) {
    return (
      <main style={{ fontFamily: "system-ui", padding: 24 }}>
        <h1>Parro Live</h1>
        <p>Choose your language</p>
        <button onClick={() => joinAs("ko")}>🇰🇷 한국어</button>{" "}
        <button onClick={() => joinAs("en")}>🇺🇸 English</button>
      </main>
    );
  }

  return (
    <main style={{ fontFamily: "system-ui", padding: 24, maxWidth: 640 }}>
      <h1>Parro Live</h1>
      <section aria-label="original"><small>Original</small><p>{original || "…"}</p></section>
      <section aria-label="translation"><small>Translation</small><p style={{ fontWeight: 600 }}>{translated || "…"}</p></section>
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          if (!participantId || !question.trim()) return;
          await api.postQuestion(sessionId, participantId, question);
          setQuestion("");
        }}
      >
        <input value={question} onChange={(e) => setQuestion(e.target.value)} placeholder="Ask a question" />
        <button type="submit">Ask</button>
      </form>
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
