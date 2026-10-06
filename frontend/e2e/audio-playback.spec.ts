import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { spawn, type ChildProcess } from "node:child_process";
import { resolve } from "node:path";

const RTC_E2E_ENABLED = process.env.PARRO_RTC_E2E === "1";
const WEB_ORIGIN = "http://127.0.0.1:44173";
const API_URL = `${WEB_ORIGIN}/api`;
const BACKEND = resolve(import.meta.dirname, "../../backend");
const LIVEKIT_URL = process.env.PARRO_RTC_E2E_LIVEKIT_URL ?? "ws://localhost:43780";
const LIVEKIT_API_KEY = process.env.PARRO_RTC_E2E_LIVEKIT_API_KEY ?? "devkey";
const LIVEKIT_API_SECRET = process.env.PARRO_RTC_E2E_LIVEKIT_API_SECRET ?? "secret";
const ADMIN_HEADERS = { "X-Parro-Role": "admin", Origin: WEB_ORIGIN };

type PeerSnapshot = { state: string; audioTracks: number; openPeersAtCreation: number };
type ToneSnapshot = { peakHz: number; peakDb: number; rms: number };

type RtcPeerRecord = {
  pc: RTCPeerConnection;
  trackEvents: Array<{ kind: string; id: string; label: string }>;
  openPeersAtCreation: number;
};

type RtcProbe = {
  peers: RtcPeerRecord[];
  analysis?: { context: AudioContext; analyser: AnalyserNode; source: MediaStreamAudioSourceNode; sink: GainNode };
};

declare global {
  interface Window {
    __parroRtcProbe?: RtcProbe;
    __parroListenerProbe?: {
      rooms: Array<{ closed: boolean; token: string; overlap: number; selected: string[] }>;
      disconnect: (index: number) => void;
      stale: (index: number) => void;
    };
  }
}

async function instrumentRtc(context: BrowserContext): Promise<void> {
  await context.addInitScript(() => {
    const probe: RtcProbe = { peers: [] };
    window.__parroRtcProbe = probe;
    const NativePeerConnection = window.RTCPeerConnection;
    const WrappedPeerConnection = new Proxy(NativePeerConnection, {
      construct(native, args, newTarget) {
        const pc = Reflect.construct(native, args, newTarget) as RTCPeerConnection;
        const record = {
          pc,
          trackEvents: [] as Array<{ kind: string; id: string; label: string }>,
          openPeersAtCreation: probe.peers.filter((peer) => peer.pc.connectionState !== "closed").length,
        };
        pc.addEventListener("track", (event) => {
          record.trackEvents.push({ kind: event.track.kind, id: event.track.id, label: event.track.label });
        });
        probe.peers.push(record);
        return pc;
      },
    });
    Object.defineProperty(window, "RTCPeerConnection", { configurable: true, value: WrappedPeerConnection });
  });
}

async function peerSnapshots(page: Page): Promise<PeerSnapshot[]> {
  return page.evaluate(() => {
    const probe = window.__parroRtcProbe;
    return (probe?.peers ?? []).map(({ pc, trackEvents, openPeersAtCreation }) => ({
      state: pc.connectionState,
      audioTracks: trackEvents.filter((track) => track.kind === "audio").length,
      openPeersAtCreation,
    }));
  });
}

async function receivedAudioPackets(page: Page): Promise<number> {
  return page.evaluate(async () => {
    const peer = window.__parroRtcProbe?.peers.at(-1)?.pc;
    if (!peer) throw new Error("RTC peer was not created.");
    let packets = 0;
    (await peer.getStats()).forEach((report) => {
      if (report.type === "inbound-rtp" && report.kind === "audio") {
        packets += report.packetsReceived ?? 0;
      }
    });
    return packets;
  });
}

async function beginToneAnalysis(page: Page): Promise<void> {
  const attached = await page.evaluate(async () => {
    const probe = window.__parroRtcProbe;
    const elements = Array.from(document.querySelectorAll("audio"));
    if (!probe || elements.length !== 1) return { audioElements: elements.length, streamTracks: 0 };
    const stream = elements[0]?.srcObject;
    if (!(stream instanceof MediaStream)) return { audioElements: elements.length, streamTracks: 0 };
    elements[0]!.muted = true;
    const context = new AudioContext();
    await context.resume();
    const source = context.createMediaStreamSource(stream);
    const analyser = context.createAnalyser();
    const sink = context.createGain();
    analyser.fftSize = 16_384;
    sink.gain.value = 0;
    source.connect(analyser);
    analyser.connect(sink);
    sink.connect(context.destination);
    probe.analysis = { context, analyser, source, sink };
    return { audioElements: elements.length, streamTracks: stream.getAudioTracks().length };
  });
  expect(attached.audioElements).toBe(1);
  expect(attached.streamTracks).toBe(1);
}

async function toneSnapshot(page: Page): Promise<ToneSnapshot | null> {
  return page.evaluate(() => {
    const analysis = window.__parroRtcProbe?.analysis;
    if (!analysis || analysis.context.state !== "running") return null;
    const frequencyBins = new Float32Array(analysis.analyser.frequencyBinCount);
    const waveform = new Float32Array(analysis.analyser.fftSize);
    analysis.analyser.getFloatFrequencyData(frequencyBins);
    analysis.analyser.getFloatTimeDomainData(waveform);
    let peakBin = 0;
    let peakDb = Number.NEGATIVE_INFINITY;
    const minimumBin = Math.ceil(300 * analysis.analyser.fftSize / analysis.context.sampleRate);
    const maximumBin = Math.floor(1_100 * analysis.analyser.fftSize / analysis.context.sampleRate);
    for (let bin = minimumBin; bin <= maximumBin; bin += 1) {
      if (frequencyBins[bin]! > peakDb) {
        peakBin = bin;
        peakDb = frequencyBins[bin]!;
      }
    }
    const rms = Math.sqrt(waveform.reduce((sum, sample) => sum + sample * sample, 0) / waveform.length);
    return { peakHz: peakBin * analysis.context.sampleRate / analysis.analyser.fftSize, peakDb, rms };
  });
}

async function expectTone(page: Page, expectedHz: number): Promise<void> {
  let latest: ToneSnapshot | null = null;
  await expect.poll(async () => {
    latest = await toneSnapshot(page);
    return latest !== null && latest.peakDb > -45 && latest.rms > 0.02
      && Math.abs(latest.peakHz - expectedHz) <= 20;
  }, { timeout: 15_000, intervals: [100, 250, 500] }).toBe(true);
}

async function closeToneAnalysis(page: Page): Promise<void> {
  await page.evaluate(async () => {
    const probe = window.__parroRtcProbe;
    if (probe?.analysis) {
      await probe.analysis.context.close();
      delete probe.analysis;
    }
  });
}

async function waitForProbeReady(child: ChildProcess): Promise<void> {
  await new Promise<void>((resolveReady, rejectReady) => {
    let stdout = "";
    let stderr = "";
    const timeout = setTimeout(() => fail(new Error("RTC publisher did not become ready within 25 seconds.")), 25_000);
    const fail = (error: Error) => {
      clearTimeout(timeout);
      child.stdout?.off("data", onData);
      child.stderr?.off("data", onErrorOutput);
      child.off("error", onError);
      child.off("exit", onExit);
      rejectReady(error);
    };
    const onData = (chunk: Buffer | string) => {
      stdout += chunk.toString();
      let newline = stdout.indexOf("\n");
      while (newline >= 0) {
        const line = stdout.slice(0, newline).trim();
        stdout = stdout.slice(newline + 1);
        try {
          const message = JSON.parse(line) as { event?: string };
          if (message.event === "ready") {
            clearTimeout(timeout);
            child.stdout?.off("data", onData);
            child.stderr?.off("data", onErrorOutput);
            child.off("error", onError);
            child.off("exit", onExit);
            resolveReady();
            return;
          }
        } catch {
          fail(new Error("RTC publisher emitted non-metadata stdout."));
          return;
        }
        newline = stdout.indexOf("\n");
      }
      if (stdout.length > 2_048) fail(new Error("RTC publisher readiness metadata exceeded its bound."));
    };
    const onErrorOutput = (chunk: Buffer | string) => { stderr = (stderr + chunk.toString()).slice(-1_024); };
    const onError = (error: Error) => fail(error);
    const onExit = (code: number | null, signal: NodeJS.Signals | null) => {
      fail(new Error(`RTC publisher exited before readiness (code=${code}, signal=${signal}, stderr=${stderr}).`));
    };
    child.stdout?.setEncoding("utf8");
    child.stderr?.setEncoding("utf8");
    child.stdout?.on("data", onData);
    child.stderr?.on("data", onErrorOutput);
    child.on("error", onError);
    child.on("exit", onExit);
  });
}

function signalProbe(child: ChildProcess, signal: NodeJS.Signals): void {
  if (process.platform !== "win32" && child.pid) {
    try {
      process.kill(-child.pid, signal);
      return;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ESRCH") throw error;
    }
  }
  if (child.exitCode === null && child.signalCode === null) child.kill(signal);
}

async function stopProbe(child: ChildProcess): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return;
  const exited = new Promise<void>((resolveExit) => child.once("close", () => resolveExit()));
  signalProbe(child, "SIGTERM");
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const graceful = await Promise.race([
    exited.then(() => true),
    new Promise<false>((resolveTimeout) => { timeout = setTimeout(() => resolveTimeout(false), 8_000); }),
  ]);
  if (timeout !== undefined) clearTimeout(timeout);
  if (!graceful) {
    signalProbe(child, "SIGKILL");
    await exited;
  }
}

test("audience receives only the selected room and language from local LiveKit RTC", async ({ page, browser }) => {
  test.skip(!RTC_E2E_ENABLED, "Set PARRO_RTC_E2E=1 to run the local-native LiveKit RTC playback probe.");
  test.setTimeout(90_000);
  let audienceContext: BrowserContext | undefined;
  let publisher: ChildProcess | undefined;

  try {
    const login = await page.request.post(`${API_URL}/admin/login`, {
      headers: { Origin: WEB_ORIGIN },
      data: { username: "e2e-admin", password: "parro-e2e-password-only" },
    });
    expect(login.status()).toBe(200);
    const admin = await login.json() as { csrf_token: string };
    const createEvent = await page.request.post(`${API_URL}/events`, {
      headers: { ...ADMIN_HEADERS, "X-CSRF-Token": admin.csrf_token },
      data: {
        name: "Isolated RTC playback probe",
        rooms: [{ title: "RTC Room A" }, { title: "RTC Room B" }],
      },
    });
    expect(createEvent.status()).toBe(200);
    const event = await createEvent.json() as {
      id: string;
      join_token: string;
      rooms: Array<{ id: string; title: string }>;
    };
    expect(event.rooms.map((room) => room.title)).toEqual(["RTC Room A", "RTC Room B"]);
    const [roomA, roomB] = event.rooms;
    expect(roomA).toBeTruthy();
    expect(roomB).toBeTruthy();

    publisher = spawn(
      "uv",
      ["run", "--quiet", "python", "tests/rtc_probe_publisher.py", "--room-id", roomA!.id, "--max-lifetime-seconds", "45"],
      {
        cwd: BACKEND,
        detached: process.platform !== "win32",
        stdio: ["ignore", "pipe", "pipe"],
        env: {
          PATH: process.env.PATH,
          HOME: process.env.HOME,
          TMPDIR: process.env.TMPDIR,
          PYTHONPATH: BACKEND,
          PARRO_RTC_PROBE_LIVEKIT_URL: LIVEKIT_URL,
          PARRO_RTC_PROBE_LIVEKIT_API_KEY: LIVEKIT_API_KEY,
          PARRO_RTC_PROBE_LIVEKIT_API_SECRET: LIVEKIT_API_SECRET,
        },
      },
    );
    publisher.stderr?.on("data", (chunk) => process.stderr.write(chunk));
    await waitForProbeReady(publisher);

    audienceContext = await browser.newContext();
    await instrumentRtc(audienceContext);
    const audience = await audienceContext.newPage();
    await audience.goto(`/audience/?event=${encodeURIComponent(event.join_token)}&room=${encodeURIComponent(roomA!.id)}`);
    await audience.getByRole("button", { name: "한국어 Korean · 한국어" }).click();
    await expect(audience.getByRole("heading", { name: /Isolated RTC playback probe · RTC Room A/ })).toBeVisible();
    const audio = audience.locator('section[aria-label="실시간 자막과 통역 상태"]');
    await expect(audio.getByRole("button", { name: "통역 시작 / Start interpretation" })).toHaveCount(0);
    await expect(audio.getByRole("log", { name: "실시간 자막 / Live captions" })).toContainText("통역이 시작되면");
    await expect(audio.getByRole("button", { name: "듣기 / Listen · 재생 허용" })).toBeEnabled();
    const firstPeerCount = (await peerSnapshots(audience)).length;
    const firstTokenResponse = audience.waitForResponse((response) =>
      response.url().endsWith(`/rooms/${roomA!.id}/media-token`) && response.request().method() === "POST");
    await audio.getByRole("button", { name: "듣기 / Listen · 재생 허용" }).click();
    const firstToken = await (await firstTokenResponse).json() as { room_id: string; url: string };
    expect(firstToken.room_id).toBe(roomA!.id);
    expect(firstToken.url).toBe(LIVEKIT_URL);
    await expect(audio.getByText("재생 / Playback: playing", { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(audience.locator("audio")).toHaveCount(1);
    await expect.poll(async () => (await peerSnapshots(audience)).length).toBeGreaterThan(firstPeerCount);
    await beginToneAnalysis(audience);
    await expectTone(audience, 880);
    const koreanPeerIndex = (await peerSnapshots(audience)).length - 1;

    await closeToneAnalysis(audience);
    await audience.getByLabel("표시 언어 / Language", { exact: true }).selectOption("en");
    await expect(audience.getByRole("heading", { name: /Isolated RTC playback probe · RTC Room A/ })).toBeVisible();
    await expect(audience.locator("audio")).toHaveCount(0);
    await expect.poll(async () => (await peerSnapshots(audience))[koreanPeerIndex]?.state).toBe("closed");

    const englishTokenResponse = audience.waitForResponse((response) =>
      response.url().endsWith(`/rooms/${roomA!.id}/media-token`) && response.request().method() === "POST");
    await audio.getByRole("button", { name: "듣기 / Listen · 재생 허용" }).click();
    const englishToken = await (await englishTokenResponse).json() as { room_id: string; url: string };
    expect(englishToken.room_id).toBe(roomA!.id);
    expect(englishToken.url).toBe(LIVEKIT_URL);
    await expect(audio.getByText("재생 / Playback: playing", { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(audience.locator("audio")).toHaveCount(1);
    await expect.poll(async () => (await peerSnapshots(audience)).length).toBeGreaterThan(koreanPeerIndex + 1);
    const englishPeers = await peerSnapshots(audience);
    const englishPeerIndex = englishPeers.length - 1;
    expect(englishPeers[englishPeerIndex]!.openPeersAtCreation).toBe(0);
    await beginToneAnalysis(audience);
    await expectTone(audience, 440);

    await closeToneAnalysis(audience);
    await audience.getByRole("button", { name: /^RTC Room B/ }).click();
    await expect(audience.getByRole("heading", { name: /Isolated RTC playback probe · RTC Room B/ })).toBeVisible();
    await expect(audience.locator("audio")).toHaveCount(0);
    await expect.poll(async () => (await peerSnapshots(audience))[englishPeerIndex]?.state).toBe("closed");

    const roomBTokenResponse = audience.waitForResponse((response) =>
      response.url().endsWith(`/rooms/${roomB!.id}/media-token`) && response.request().method() === "POST");
    await audio.getByRole("button", { name: "듣기 / Listen · 재생 허용" }).click();
    const roomBToken = await (await roomBTokenResponse).json() as { room_id: string; url: string };
    expect(roomBToken.room_id).toBe(roomB!.id);
    expect(roomBToken.url).toBe(LIVEKIT_URL);
    await expect.poll(async () => {
      const peers = await peerSnapshots(audience);
      return peers.length > englishPeerIndex + 1 && peers.at(-1)?.state === "connected";
    }, { timeout: 15_000 }).toBe(true);
    const roomBPeers = await peerSnapshots(audience);
    expect(roomBPeers.at(-1)?.openPeersAtCreation).toBe(0);
    await audience.waitForTimeout(1_000);
    expect(await audience.locator("audio").count()).toBe(0);
    // LiveKit preallocates receiver tracks even in an empty room. Track events
    // are not media receipt; the new room must receive no audio RTP packets.
    expect(await receivedAudioPackets(audience)).toBe(0);
  } finally {
    try {
      await audienceContext?.close();
    } finally {
      if (publisher) await stopProbe(publisher);
    }
  }
});

// Real React owner and browser module loading; the SDK is deliberately mocked.
// This is lifecycle evidence, not physical acoustic or native RTC evidence.
test("listener owner retries initial rejection and terminal disconnect with one fresh Listen", async ({ page }) => {
  let tokens = 0;
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown;
    if (path === "/api/join/lifecycle") {
      body = {
        event: { id: "lifecycle", name: "Listener lifecycle", status: "active", join_token: "lifecycle" },
        rooms: [{ id: "lifecycle-room", title: "Lifecycle room", is_live: true }],
        settings: { audio_enabled: true, questions_enabled: true },
      };
    } else if (path === "/api/me") {
      body = { authenticated: true, setup_required: false, role: "audience", event_id: "lifecycle", chosen_language: "ko", csrf_token: "fixture-csrf" };
    } else if (path.endsWith("/state")) {
      body = {
        room_id: "lifecycle-room", control_epoch: 1, control_holder: "admin", holder_id: null,
        source_owner_id: null, source_generation: 1, source_ready: false, running: false,
        source_is_mine: false, can_control: false, audio_supported: true, audio_enabled: true, questions_enabled: true, input_connected: false,
        input_samples: 0, provider_state: "idle", media_state: "idle", error: null,
      };
    } else if (path.endsWith("/media-token")) {
      tokens += 1;
      body = { url: "wss://fixture.invalid", token: `fixture-token-${tokens}` };
    } else {
      throw new Error(`Unexpected fixture API request: ${path}`);
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.addInitScript(() => {
    class StatusSocket {
      onopen: (() => void) | null = null;
      onclose: (() => void) | null = null;
      constructor() { queueMicrotask(() => this.onopen?.()); }
      close() { /* Isolated status stream has no external transport. */ }
    }
    Object.defineProperty(window, "WebSocket", { configurable: true, value: StatusSocket });
  });
  await page.route(/\/node_modules\/\.vite\/deps\/livekit-client\.js(?:\?|$)/, (route) => route.fulfill({
    status: 200, contentType: "text/javascript", body: `
      export const RoomEvent = { TrackPublished: 'trackPublished', TrackSubscribed: 'trackSubscribed', TrackUnsubscribed: 'trackUnsubscribed', Reconnecting: 'reconnecting', Reconnected: 'reconnected', Disconnected: 'disconnected', ConnectionStateChanged: 'connectionStateChanged' };
      export const TrackEvent = { AudioPlaybackStarted: 'audioPlaybackStarted', AudioPlaybackFailed: 'audioPlaybackFailed' };
      export const ConnectionState = { Reconnecting: 'reconnecting', SignalReconnecting: 'signalReconnecting' };
      export const Track = { Kind: { Audio: 'audio', Video: 'video' } };
      const instances = [];
      const probe = window.__parroListenerProbe = { rooms: [], disconnect: i => instances[i].emit('disconnected'), stale: i => instances[i].stale?.() };
      class FakeTrack {
        kind = 'audio'; handlers = new Map();
        on(event, callback) { this.handlers.set(event, callback); return this; }
        off(event, callback) { if (this.handlers.get(event) === callback) this.handlers.delete(event); return this; }
        attach(element) { this.element = element; this.handlers.get('audioPlaybackStarted')?.(); return element; }
        detach(element) { if (element) element.srcObject = null; }
      }
      export class Room {
        handlers = new Map(); remoteParticipants = new Map();
        constructor() {
          this.record = { closed: false, token: '', overlap: probe.rooms.filter(r => !r.closed).length, selected: [] };
          probe.rooms.push(this.record); instances.push(this);
        }
        on(event, callback) { this.handlers.set(event, callback); return this; }
        off(event, callback) { if (this.handlers.get(event) === callback) this.handlers.delete(event); return this; }
        emit(event, ...args) { this.handlers.get(event)?.(...args); }
        connect(url, token, options) {
          this.record.token = token;
          if (options.autoSubscribe !== false) throw new Error('Unexpected auto subscription');
          if (instances.length === 1) return Promise.reject(new Error('Initial connect rejected'));
          const track = new FakeTrack();
          const publication = { kind: 'audio', trackName: 'parro-ko', isSubscribed: false,
            setSubscribed: selected => { if (selected) { this.record.selected.push(publication.trackName); this.emit('trackSubscribed', track, publication, {}); } } };
          queueMicrotask(() => {
            this.stale = () => { this.handlersBeforeStop?.subscribed?.(new FakeTrack(), publication, {}); this.handlersBeforeStop?.disconnected?.(); };
            this.handlersBeforeStop = { subscribed: this.handlers.get('trackSubscribed'), disconnected: this.handlers.get('disconnected') };
            this.emit('trackPublished', publication, {});
          });
          return Promise.resolve();
        }
        disconnect() { this.record.closed = true; return Promise.resolve(); }
        startAudio() { return Promise.resolve(); }
      }
    `,
  }));

  await page.goto("/audience/?event=lifecycle&room=lifecycle-room");
  const audio = page.locator('section[aria-label="실시간 자막과 통역 상태"]');
  const listen = audio.getByRole("button", { name: "듣기 / Listen · 재생 허용" });
  const stop = audio.getByRole("button", { name: "청취 중지 / Stop listening" });
  await expect(listen).toBeEnabled();
  await listen.click();
  await expect(audio.getByText("재생 / Playback: error", { exact: true })).toBeVisible();
  await expect(stop).toBeDisabled();
  expect(tokens).toBe(1);

  await listen.click();
  await expect(audio.getByText("재생 / Playback: playing", { exact: true })).toBeVisible();
  await expect(page.locator("audio")).toHaveCount(1);
  expect(tokens).toBe(2);
  await page.evaluate(() => window.__parroListenerProbe!.disconnect(1));
  await expect(audio.getByText("재생 / Playback: error", { exact: true })).toBeVisible();
  await expect(page.locator("audio")).toHaveCount(0);
  await expect(stop).toBeDisabled();

  await listen.click();
  await expect(audio.getByText("재생 / Playback: playing", { exact: true })).toBeVisible();
  expect(tokens).toBe(3);
  await page.evaluate(() => window.__parroListenerProbe!.stale(1));
  await expect(page.locator("audio")).toHaveCount(1);
  await expect(stop).toBeEnabled();
  await expect(audio.getByText("재생 / Playback: playing", { exact: true })).toBeVisible();
  const rooms = await page.evaluate(() => window.__parroListenerProbe!.rooms);
  expect(rooms.map((room) => room.token)).toEqual(["fixture-token-1", "fixture-token-2", "fixture-token-3"]);
  expect(rooms.map((room) => room.overlap)).toEqual([0, 0, 0]);
  expect(rooms[2]!.selected).toEqual(["parro-ko"]);
  await stop.click();
  await expect(page.locator("audio")).toHaveCount(0);
  await expect(audio.getByText("재생 / Playback: stopped", { exact: true })).toBeVisible();
});
