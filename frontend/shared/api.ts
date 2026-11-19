// Same-origin typed client for the Stage 1 Parro HTTP contract.

const BASE = "/api";

export type Role = "admin" | "speaker" | "audience";
export type Language = "en" | "ko";
export type TranslationStatus = "pending" | "complete" | "failed" | "unavailable" | "legacy";

export interface SessionInfo {
  authenticated: boolean;
  setup_required: boolean;
  role: string | null;
  csrf_token?: string;
  event_id?: string;
  room_id?: string;
  participant_id?: string;
  chosen_language?: Language;
}

export interface EventInfo {
  id: string;
  name: string;
  join_token: string;
  status: string;
}

export interface RoomInfo {
  id: string;
  event_id?: string;
  title: string;
  is_live: boolean;
}

/** Audience features an organizer can switch off per event; captions are always on. */
export interface EventSettings {
  audio_enabled: boolean;
  questions_enabled: boolean;
}

export interface PublicEventInfo {
  event: EventInfo;
  rooms: RoomInfo[];
  settings: EventSettings;
}

export interface Question {
  id: string;
  mode: string;
  status: string;
  source_text: string | null;
  translated_text: string | null;
  nickname: string | null;
  translation_status: TranslationStatus;
  created_at: number | null;
}

/** Live caption terminology; an empty translation keeps the term as written. */
export interface GlossaryEntry {
  term: string;
  translation: string;
}

export interface SpeakerInvite {
  id: string;
  room_id: string;
  expires_at: string;
  revoked_at: string | null;
}

export interface SpeakerInviteIssue {
  id: string;
  room_id: string;
  expires_at: string;
  secret: string;
}

export interface SpeakerRoomInfo {
  room: RoomInfo;
  event: Pick<EventInfo, "id" | "name">;
  settings: EventSettings;
}

export interface RoomControlState {
  room_id: string;
  control_epoch: number;
  control_holder: "admin" | "speaker";
  holder_id: string | null;
  source_owner_id: string | null;
  source_generation: number;
  source_ready: boolean;
  running: boolean;
}

export interface RoomState extends RoomControlState {
  source_is_mine: boolean;
  can_control: boolean;
  audio_supported: boolean;
  audio_enabled: boolean;
  questions_enabled: boolean;
  input_connected: boolean;
  input_samples: number;
  provider_state: string;
  media_state: string;
  error: string | null;
}

export class ApiError extends Error {
  readonly status: number;
  readonly retryable: boolean;
  readonly retryAfterSeconds?: number;

  constructor(status: number, message: string, retryable = false, retryAfterSeconds?: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryable = retryable;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

const csrfTokens: Partial<Record<Role, string>> = {};

type RequestOptions = {
  role: Role;
  signal?: AbortSignal;
  body?: unknown;
  csrf?: boolean;
};

function formatDetail(value: unknown): { message: string; retryable: boolean } {
  if (typeof value === "string") return { message: value, retryable: false };
  if (Array.isArray(value)) {
    const issues = value.map((item) => {
      if (typeof item !== "object" || item === null) return String(item);
      const issue = item as { loc?: unknown[]; msg?: unknown };
      const location = Array.isArray(issue.loc)
        ? issue.loc.filter((part) => part !== "body" && part !== "query" && part !== "path").join(" → ")
        : "";
      const message = typeof issue.msg === "string" ? issue.msg : "Invalid value";
      return location ? `${location}: ${message}` : message;
    });
    return { message: issues.join("; ") || "The request is invalid.", retryable: false };
  }
  if (typeof value === "object" && value !== null) {
    const detail = value as { message?: unknown; code?: unknown; retryable?: unknown };
    const message = typeof detail.message === "string"
      ? detail.message
      : typeof detail.code === "string"
        ? detail.code
        : "The request could not be completed.";
    return { message, retryable: detail.retryable === true };
  }
  return { message: "The request could not be completed.", retryable: false };
}

async function request<T>(method: "GET" | "POST", path: string, options: RequestOptions): Promise<T> {
  const headers = new Headers({ "X-Parro-Role": options.role });
  const init: RequestInit = {
    method,
    headers,
    credentials: "same-origin",
    signal: options.signal,
  };
  if (method === "POST") {
    headers.set("content-type", "application/json");
    init.body = JSON.stringify(options.body ?? {});
  }
  if (options.csrf) {
    const token = csrfTokens[options.role];
    if (!token) throw new Error("Your secure session has expired. Sign in again.");
    headers.set("X-CSRF-Token", token);
  }

  const response = await fetch(`${BASE}${path}`, init);
  if (!response.ok) {
    const raw = await response.text();
    let detail: unknown = raw;
    try {
      const parsed: unknown = JSON.parse(raw);
      if (typeof parsed === "object" && parsed !== null && "detail" in parsed) {
        detail = (parsed as { detail: unknown }).detail;
      }
    } catch {
      // Keep plain-text server messages useful when no JSON body is provided.
    }
    const formatted = formatDetail(detail);
    const retryAfterHeader = response.headers.get("Retry-After");
    const retryAfter = retryAfterHeader && /^\d+$/.test(retryAfterHeader) ? Number(retryAfterHeader) : undefined;
    throw new ApiError(
      response.status,
      formatted.message || `Request failed (${response.status}).`,
      formatted.retryable || response.status === 429 || response.status === 503,
      retryAfter,
    );
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

function pathId(value: string): string {
  return encodeURIComponent(value);
}

export function newClientRequestId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function rememberSession(role: Role, session: SessionInfo): SessionInfo {
  if (session.authenticated && session.csrf_token) csrfTokens[role] = session.csrf_token;
  else delete csrfTokens[role];
  return session;
}

export const api = {
  roomState(roomId: string, role: Role, signal?: AbortSignal): Promise<RoomState> {
    return request("GET", `/rooms/${pathId(roomId)}/state`, { role, signal });
  },

  claimSource(roomId: string, signal?: AbortSignal): Promise<RoomControlState> {
    return request("POST", `/rooms/${pathId(roomId)}/source/claim`, { role: "speaker", csrf: true, signal });
  },

  releaseSource(roomId: string, generation: number): Promise<RoomControlState> {
    return request("POST", `/rooms/${pathId(roomId)}/source/release`, { role: "speaker", csrf: true, body: { generation } });
  },

  command(roomId: string, role: "admin" | "speaker", expected_epoch: number, action: "start" | "stop", command_id: string): Promise<RoomControlState> {
    return request("POST", `/rooms/${pathId(roomId)}/commands`, { role, csrf: true, body: { expected_epoch, action, command_id } });
  },

  delegateControl(roomId: string, expected_epoch: number, speaker_session_id: string): Promise<RoomControlState> {
    return request("POST", `/rooms/${pathId(roomId)}/control/delegate`, { role: "admin", csrf: true, body: { expected_epoch, speaker_session_id } });
  },

  reclaimControl(roomId: string, expected_epoch: number): Promise<RoomControlState> {
    return request("POST", `/rooms/${pathId(roomId)}/control/reclaim`, { role: "admin", csrf: true, body: { expected_epoch } });
  },

  renewControl(roomId: string, expected_epoch: number, signal?: AbortSignal): Promise<RoomControlState> {
    return request("POST", `/rooms/${pathId(roomId)}/control/renew`, { role: "speaker", csrf: true, signal, body: { expected_epoch } });
  },

  mediaToken(roomId: string, signal?: AbortSignal): Promise<{ url: string; token: string }> {
    return request("POST", `/rooms/${pathId(roomId)}/media-token`, { role: "audience", csrf: true, signal });
  },

  me(role: Role, signal?: AbortSignal): Promise<SessionInfo> {
    return request<SessionInfo>("GET", `/me?role=${role}`, { role, signal }).then((session) => rememberSession(role, session));
  },

  adminLogin(username: string, password: string, signal?: AbortSignal): Promise<SessionInfo> {
    return request<SessionInfo>("POST", "/admin/login", {
      role: "admin",
      signal,
      body: { username, password },
    }).then((session) => rememberSession("admin", session));
  },

  adminLogout(signal?: AbortSignal): Promise<void> {
    return request<void>("POST", "/admin/logout", { role: "admin", signal, csrf: true }).finally(() => {
      delete csrfTokens.admin;
    });
  },

  listEvents(signal?: AbortSignal): Promise<EventInfo[]> {
    return request<EventInfo[]>("GET", "/events", { role: "admin", signal });
  },

  createEvent(name: string, rooms: Array<{ title: string }>, signal?: AbortSignal): Promise<EventInfo> {
    return request<EventInfo>("POST", "/events", { role: "admin", signal, csrf: true, body: { name, rooms } });
  },

  getEvent(eventId: string, signal?: AbortSignal): Promise<EventInfo> {
    return request<EventInfo>("GET", `/events/${pathId(eventId)}`, { role: "admin", signal });
  },

  listRooms(eventId: string, signal?: AbortSignal, role: "admin" | "speaker" = "admin"): Promise<RoomInfo[]> {
    return request<RoomInfo[]>("GET", `/events/${pathId(eventId)}/sessions`, { role, signal });
  },

  getPublicEvent(publicToken: string, signal?: AbortSignal): Promise<PublicEventInfo> {
    return request<PublicEventInfo>("GET", `/join/${pathId(publicToken)}`, { role: "audience", signal });
  },

  join(eventId: string, joinToken: string, chosenLanguage: Language, signal?: AbortSignal): Promise<SessionInfo> {
    return request<SessionInfo>("POST", `/events/${pathId(eventId)}/join`, {
      role: "audience",
      signal,
      body: { join_token: joinToken, chosen_language: chosenLanguage },
    }).then((session) => rememberSession("audience", session));
  },

  listQuestions(roomId: string, role: "admin" | "speaker", signal?: AbortSignal): Promise<Question[]> {
    return request<Question[]>("GET", `/rooms/${pathId(roomId)}/questions`, { role, signal });
  },

  postQuestion(
    roomId: string,
    nickname: string,
    text: string,
    clientRequestId: string,
    signal?: AbortSignal,
  ): Promise<Question> {
    return request<Question>("POST", `/rooms/${pathId(roomId)}/questions`, {
      role: "audience",
      signal,
      csrf: true,
      body: { nickname, text, client_request_id: clientRequestId },
    });
  },

  hideQuestion(roomId: string, questionId: string, signal?: AbortSignal): Promise<{ id: string; status: "hidden" }> {
    return request<{ id: string; status: "hidden" }>("POST", `/rooms/${pathId(roomId)}/questions/${pathId(questionId)}/hide`, {
      role: "admin",
      signal,
      csrf: true,
      body: {},
    });
  },

  getGlossary(eventId: string, signal?: AbortSignal): Promise<{ entries: GlossaryEntry[] }> {
    return request<{ entries: GlossaryEntry[] }>("GET", `/events/${pathId(eventId)}/glossary`, { role: "admin", signal });
  },

  saveGlossary(eventId: string, entries: GlossaryEntry[], signal?: AbortSignal): Promise<{ entries: GlossaryEntry[] }> {
    return request<{ entries: GlossaryEntry[] }>("POST", `/events/${pathId(eventId)}/glossary`, {
      role: "admin",
      signal,
      csrf: true,
      body: { entries },
    });
  },

  getEventSettings(eventId: string, signal?: AbortSignal): Promise<EventSettings> {
    return request<EventSettings>("GET", `/events/${pathId(eventId)}/settings`, { role: "admin", signal });
  },

  saveEventSettings(eventId: string, settings: EventSettings, signal?: AbortSignal): Promise<EventSettings> {
    return request<EventSettings>("POST", `/events/${pathId(eventId)}/settings`, {
      role: "admin",
      signal,
      csrf: true,
      body: settings,
    });
  },

  listSpeakerInvites(roomId: string, signal?: AbortSignal): Promise<SpeakerInvite[]> {
    return request<SpeakerInvite[]>("GET", `/rooms/${pathId(roomId)}/speaker-invites`, { role: "admin", signal });
  },

  issueSpeakerInvite(roomId: string, signal?: AbortSignal): Promise<SpeakerInviteIssue> {
    return request<SpeakerInviteIssue>("POST", `/rooms/${pathId(roomId)}/speaker-invites`, {
      role: "admin",
      signal,
      csrf: true,
      body: {},
    });
  },

  revokeSpeakerInvite(inviteId: string, signal?: AbortSignal): Promise<void> {
    return request<void>("POST", `/speaker-invites/${pathId(inviteId)}/revoke`, {
      role: "admin",
      signal,
      csrf: true,
      body: {},
    });
  },

  speakerExchange(secret: string, signal?: AbortSignal): Promise<SessionInfo> {
    return request<SessionInfo>("POST", "/speaker/exchange", { role: "speaker", signal, body: { secret } })
      .then((session) => rememberSession("speaker", session));
  },

  /** A speaker invitation covers its event; this moves the speaker session to another of its rooms. */
  switchSpeakerRoom(roomId: string, signal?: AbortSignal): Promise<SessionInfo> {
    return request<SessionInfo>("POST", "/speaker/room", { role: "speaker", csrf: true, signal, body: { room_id: roomId } })
      .then((session) => rememberSession("speaker", session));
  },

  getSpeakerRoom(roomId: string, signal?: AbortSignal): Promise<SpeakerRoomInfo> {
    return request<SpeakerRoomInfo>("GET", `/rooms/${pathId(roomId)}`, { role: "speaker", signal });
  },
};
