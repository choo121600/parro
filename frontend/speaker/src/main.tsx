import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { connectCaptions, type CaptionMessage } from "../../shared/api";

// Speaker console: connection status + original/translated transcript. Mic input
// and translated Q&A reception bind to the live provider + media server when
// configured; the transcript view already renders from the caption WS.
function App() {
  const params = new URLSearchParams(location.search);
  const sessionId = params.get("session") ?? "";
  const [connected, setConnected] = useState(false);
  const [original, setOriginal] = useState("");
  const [translated, setTranslated] = useState("");

  useEffect(() => {
    if (!sessionId) return;
    const ws = connectCaptions(sessionId, "en-ko", (msg: CaptionMessage) => {
      if (msg.original !== undefined) setOriginal(msg.original);
      if (msg.caption !== undefined) setTranslated(msg.caption);
    });
    ws.onopen = () => setConnected(true);
    ws.onclose = () => setConnected(false);
    return () => ws.close();
  }, [sessionId]);

  return (
    <main style={{ fontFamily: "system-ui", padding: 24, maxWidth: 640 }}>
      <h1>Parro — Speaker</h1>
      <p>Translation: {connected ? "● LIVE" : "○ offline"}</p>
      <section><small>Original</small><p>{original || "…"}</p></section>
      <section><small>Translated</small><p>{translated || "…"}</p></section>
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
