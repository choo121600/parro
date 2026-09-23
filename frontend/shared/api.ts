// Shared typed client for the Parro backend (REST + caption WebSocket).
// Provider-independent: these surfaces work without live translation credentials.

const BASE: string = (import.meta.env.VITE_BACKEND_URL as string) ?? "http://localhost:8000";

export type Direction = "en-ko" | "ko-en";

export interface EventInfo {
  id: string;
  name: string;
  join_token: string;
  status: string;
}
export interface SessionInfo {
  id: string;
  title: string;
  is_live: boolean;
}
export interface Participant {
  id: string;
  event_id: string;
  chosen_language: string;
  role: string;
}
export interface Question {
  id: string;
  mode: string;
  status: string;
  source_text: string | null;
  translated_text: string | null;
}
export interface CaptionMessage {
  segment_id?: string;
  original?: string;
  caption?: string;
  confirmed?: boolean;
}

async function post<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return (await res.json()) as T;
}

async function get<T>(path: string): Promise<T> {
  const res = await fetch(`${BASE}${path}`);
  if (!res.ok) throw new Error(`${res.status}`);
  return (await res.json()) as T;
}

export const api = {
  createEvent: (name: string, source = "en", target = "ko") =>
    post<EventInfo>("/events", { name, source_language: source, target_language: target }),
  createSession: (eventId: string, title: string) =>
    post<SessionInfo>(`/events/${eventId}/sessions`, { title }),
  listSessions: (eventId: string) => get<SessionInfo[]>(`/events/${eventId}/sessions`),
  join: (eventId: string, chosenLanguage: string, role = "audience") =>
    post<Participant>(`/events/${eventId}/join`, { chosen_language: chosenLanguage, role }),
  postQuestion: (sessionId: string, participantId: string, text: string) =>
    post<{ id: string; status: string; translated_text: string | null }>(
      `/sessions/${sessionId}/questions`,
      { participant_id: participantId, text },
    ),
  thread: (sessionId: string) => get<Question[]>(`/sessions/${sessionId}/questions`),
  hideQuestion: (questionId: string) => post(`/questions/${questionId}/hide`, {}),
};

/** Subscribe to the caption/state WebSocket for a session+direction. */
export function connectCaptions(
  sessionId: string,
  direction: Direction,
  onMessage: (msg: CaptionMessage) => void,
): WebSocket {
  const wsBase = BASE.replace(/^http/, "ws");
  const ws = new WebSocket(`${wsBase}/sessions/${sessionId}/captions/${direction}`);
  ws.onmessage = (ev) => {
    try {
      onMessage(JSON.parse(ev.data) as CaptionMessage);
    } catch {
      /* ignore malformed frames */
    }
  };
  return ws;
}
