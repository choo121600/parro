import { expect, test, type APIRequestContext, type BrowserContext, type Page } from "@playwright/test";
import type { RoomState } from "../shared/api";

declare global {
  interface Window {
    __parroCapturedAudioTracks: MediaStreamTrack[];
  }
}

const WEB_ORIGIN = "http://127.0.0.1:44173";
const API_URL = `${WEB_ORIGIN}/api`;
const ADMIN_ROLE_HEADERS = { "X-Parro-Role": "admin", Origin: WEB_ORIGIN };

async function readRoomState(request: APIRequestContext, roomId: string): Promise<RoomState> {
  const response = await request.get(`${API_URL}/rooms/${encodeURIComponent(roomId)}/state`, {
    headers: { "X-Parro-Role": "admin" },
  });
  expect(response.status()).toBe(200);
  return await response.json() as RoomState;
}

async function instrumentCapture(context: BrowserContext): Promise<void> {
  await context.addInitScript(() => {
    window.__parroCapturedAudioTracks = [];

    const mediaDevices = navigator.mediaDevices;
    const originalGetUserMedia = mediaDevices.getUserMedia.bind(mediaDevices);
    Object.defineProperty(mediaDevices, "getUserMedia", {
      configurable: true,
      value: async (constraints?: MediaStreamConstraints) => {
        const stream = await originalGetUserMedia(constraints);
        window.__parroCapturedAudioTracks.push(...stream.getAudioTracks());
        return stream;
      },
    });

    const originalStop = MediaStreamTrack.prototype.stop;
    MediaStreamTrack.prototype.stop = function (this: MediaStreamTrack) {
      if (this.kind === "audio") {
        const count = Number(sessionStorage.getItem("parro-e2e-audio-stopped-tracks") ?? "0") + 1;
        sessionStorage.setItem("parro-e2e-audio-stopped-tracks", String(count));
      }
      originalStop.call(this);
    };
  });
}

async function capturedTrackStates(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    return window.__parroCapturedAudioTracks.map((track) => track.readyState);
  });
}

test("browser audio input reaches the room, respects owner and control lifecycle", async ({ page, browser }) => {
  test.setTimeout(60_000);
  // Evidence scope: Chromium's fake device exercises getUserMedia, AudioWorklet, and the app WebSocket/PCM path.
  // This does not test a physical microphone, provider calls, LiveKit RTC, or playback; interpretation stays stopped.
  const loginResponse = await page.request.post(`${API_URL}/admin/login`, {
    headers: { Origin: WEB_ORIGIN },
    data: { username: "e2e-admin", password: "parro-e2e-password-only" },
  });
  expect(loginResponse.status()).toBe(200);
  const adminSession = await loginResponse.json() as { csrf_token: string };
  const adminHeaders = { ...ADMIN_ROLE_HEADERS, "X-CSRF-Token": adminSession.csrf_token };

  const eventResponse = await page.request.post(`${API_URL}/events`, {
    headers: adminHeaders,
    data: { name: "Browser audio input test", rooms: [{ title: "Room A" }, { title: "Room B" }] },
  });
  expect(eventResponse.status()).toBe(200);
  const event = await eventResponse.json() as {
    id: string;
    rooms: Array<{ id: string; title: string }>;
  };
  expect(event.rooms.map((room) => room.title)).toEqual(["Room A", "Room B"]);
  const roomId = event.rooms[0]!.id;

  const inviteResponse = await page.request.post(`${API_URL}/rooms/${roomId}/speaker-invites`, {
    headers: adminHeaders,
    data: {},
  });
  expect(inviteResponse.status()).toBe(200);
  const invite = await inviteResponse.json() as { secret: string };

  let speakerContextToClose: BrowserContext | undefined;
  let reloadContextToClose: BrowserContext | undefined;
  try {
  const speakerContext = speakerContextToClose = await browser.newContext({ permissions: ["microphone"] });
  await instrumentCapture(speakerContext);
  expect((await speakerContext.cookies(WEB_ORIGIN)).some((cookie) => cookie.name === "parro_admin_session")).toBe(false);
  const speaker = await speakerContext.newPage();
  await speaker.goto(`${WEB_ORIGIN}/speaker/#invite=${encodeURIComponent(invite.secret)}`);
  const speakerAudio = speaker.locator('section[aria-label="실시간 자막과 통역 상태"]');
  await expect(speaker.getByRole("button", { name: "마이크 연결", exact: true })).toBeVisible();
  await expect(speakerAudio.getByRole("button", { name: "통역 시작", exact: true })).toHaveCount(0);
  await expect(speakerAudio.getByRole("button", { name: "통역 정지", exact: true })).toHaveCount(0);
  await speaker.getByRole("button", { name: "마이크 연결", exact: true }).click();
  await expect(speaker.getByRole("button", { name: "마이크 끄기", exact: true })).toBeVisible();

  await expect.poll(async () => {
    const state = await readRoomState(page.request, roomId);
    return state.input_connected && state.input_samples > 0 && state.source_ready && !state.running;
  }, { timeout: 20_000 }).toBe(true);
  await expect(speaker.getByText("마이크 연결됨", { exact: true })).toBeVisible();
  // Chromium's fake device plays a periodic tone; the waveform must register it as sound.
  await expect(speaker.getByRole("img", { name: "마이크 입력 파형" })).toBeVisible();
  await expect(speaker.getByTestId("mic-hearing")).toHaveAttribute("data-hearing", "sound", { timeout: 10_000 });
  await speaker.waitForTimeout(4000);
  await speaker.screenshot({ path: "test-results/speaker-mic-waveform.png", fullPage: true });
  await expect.poll(() => capturedTrackStates(speaker)).toEqual(["live"]);
  let state = await readRoomState(page.request, roomId);
  expect(state.audio_supported).toBe(true);
  expect(state.input_connected).toBe(true);
  expect(state.input_samples).toBeGreaterThan(0);
  expect(state.running).toBe(false);
  expect(state.can_control).toBe(true);
  expect(state.source_owner_id).not.toBeNull();

  // A second page shares the speaker session, but must not replace its active mic socket/source.
  const secondSpeaker = await speakerContext.newPage();
  await secondSpeaker.goto(`${WEB_ORIGIN}/speaker/`);
  await expect(secondSpeaker.getByRole("button", { name: "마이크 연결", exact: true })).toBeVisible();
  const firstOwner = state.source_owner_id;
  const firstGeneration = state.source_generation;
  const priorSamples = state.input_samples;
  await secondSpeaker.getByRole("button", { name: "마이크 연결", exact: true }).click();
  await expect(secondSpeaker.getByText("마이크를 연결하지 못했습니다. 다시 시도해 주세요.", { exact: true })).toBeVisible({ timeout: 25_000 });
  await expect.poll(async () => {
    const retained = await readRoomState(page.request, roomId);
    return retained.input_connected && retained.input_samples > priorSamples && !retained.running
      && retained.source_owner_id === firstOwner && retained.source_generation === firstGeneration;
  }, { timeout: 10_000 }).toBe(true);
  state = await readRoomState(page.request, roomId);
  expect(state.running).toBe(false);
  expect(state.input_connected).toBe(true);
  expect(state.input_samples).toBeGreaterThan(priorSamples);

  // Exercise the organizer UI's explicit delegation and reclaim; never activate either interpretation button.
  await page.goto(`${WEB_ORIGIN}/organizer/?event=${event.id}&room=${roomId}`);
  const organizerAudio = page.locator('section[aria-label="실시간 자막과 통역 상태"]');
  await expect(organizerAudio).toBeVisible();
  await expect(organizerAudio.getByRole("button", { name: "발표자에게 제어 위임" })).toBeEnabled();
  await expect(organizerAudio.getByRole("button", { name: "제어권 갱신" })).toBeVisible();
  await expect(organizerAudio.getByRole("button", { name: "통역 시작 / Start interpretation" })).toBeVisible();
  await organizerAudio.getByRole("button", { name: "발표자에게 제어 위임" }).click();
  await expect(organizerAudio.getByRole("button", { name: "제어권 회수" })).toBeVisible();
  await expect(speakerAudio.getByRole("button", { name: "통역 시작", exact: true })).toBeVisible();
  // One button at a time: stop replaces start once interpretation runs.
  await expect(speakerAudio.getByRole("button", { name: "통역 정지", exact: true })).toHaveCount(0);
  await expect.poll(async () => {
    const delegated = await readRoomState(page.request, roomId);
    return delegated.control_holder === "speaker" && !delegated.running
      && delegated.input_connected && delegated.source_ready;
  }).toBe(true);

  await organizerAudio.getByRole("button", { name: "제어권 회수" }).click();
  await expect.poll(async () => {
    const reclaimed = await readRoomState(page.request, roomId);
    return reclaimed.control_holder === "admin" && !reclaimed.running
      && reclaimed.input_connected && reclaimed.source_ready;
  }).toBe(true);
  await expect(speakerAudio.getByRole("button", { name: "통역 시작", exact: true })).toHaveCount(0);
  await expect(speakerAudio.getByRole("button", { name: "통역 정지", exact: true })).toHaveCount(0);
  state = await readRoomState(page.request, roomId);
  expect(state.running).toBe(false);
  expect(state.input_connected).toBe(true);
  expect(state.input_samples).toBeGreaterThan(priorSamples);

  // Reissuing the invite through the admin API revokes the old UI session and cleans up the active source.
  const replacementResponse = await page.request.post(`${API_URL}/rooms/${roomId}/speaker-invites`, {
    headers: adminHeaders,
    data: {},
  });
  expect(replacementResponse.status()).toBe(200);
  const replacementInvite = await replacementResponse.json() as { secret: string };
  await expect.poll(async () => {
    const revoked = await readRoomState(page.request, roomId);
    return !revoked.input_connected && !revoked.source_ready && !revoked.running;
  }).toBe(true);
  await expect(speaker.getByRole("alert").filter({ hasText: /expired|revoked|만료|회수/ })).toBeVisible({ timeout: 15_000 });
  await expect.poll(() => capturedTrackStates(speaker)).toEqual(["ended"]);
  expect(await speaker.evaluate(() => Number(sessionStorage.getItem("parro-e2e-audio-stopped-tracks") ?? "0"))).toBeGreaterThan(0);
  state = await readRoomState(page.request, roomId);
  expect(state.input_connected).toBe(false);
  expect(state.source_ready).toBe(false);
  expect(state.running).toBe(false);

  // Reload with a newly issued invite while capture is active; server receipt and disconnect state are observable.
  const reloadContext = reloadContextToClose = await browser.newContext({ permissions: ["microphone"] });
  await instrumentCapture(reloadContext);
  expect((await reloadContext.cookies(WEB_ORIGIN)).some((cookie) => cookie.name === "parro_admin_session")).toBe(false);
  const reloadSpeaker = await reloadContext.newPage();
  await reloadSpeaker.goto(`${WEB_ORIGIN}/speaker/#invite=${encodeURIComponent(replacementInvite.secret)}`);
  await expect(reloadSpeaker.getByRole("button", { name: "마이크 연결", exact: true })).toBeVisible();
  await reloadSpeaker.getByRole("button", { name: "마이크 연결", exact: true }).click();
  await expect.poll(async () => {
    const connected = await readRoomState(page.request, roomId);
    return connected.input_connected && connected.input_samples > 0 && connected.source_ready && !connected.running;
  }, { timeout: 20_000 }).toBe(true);
  state = await readRoomState(page.request, roomId);
  expect(state.running).toBe(false);
  expect(state.input_samples).toBeGreaterThan(0);
  await expect.poll(() => capturedTrackStates(reloadSpeaker)).toEqual(["live"]);

  await reloadSpeaker.reload();
  await expect(reloadSpeaker.getByRole("button", { name: "마이크 연결", exact: true })).toBeVisible();
  await expect.poll(async () => {
    const unloaded = await readRoomState(page.request, roomId);
    return !unloaded.input_connected && !unloaded.source_ready && !unloaded.running;
  }).toBe(true);
  state = await readRoomState(page.request, roomId);
  expect(state.input_connected).toBe(false);
  expect(state.source_ready).toBe(false);
  expect(state.running).toBe(false);
  } finally {
    await Promise.all([reloadContextToClose?.close(), speakerContextToClose?.close()]);
  }
});
