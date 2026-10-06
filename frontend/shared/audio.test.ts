import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { startListening, startMicrophone } from "./audio";

const sdk = vi.hoisted(() => ({
  rooms: [] as unknown[],
  events: {
    TrackPublished: "trackPublished",
    TrackSubscribed: "trackSubscribed",
    TrackUnsubscribed: "trackUnsubscribed",
    Reconnecting: "reconnecting",
    Reconnected: "reconnected",
    Disconnected: "disconnected",
    ConnectionStateChanged: "connectionStateChanged",
  },
  trackEvents: {
    AudioPlaybackStarted: "audioPlaybackStarted",
    AudioPlaybackFailed: "audioPlaybackFailed",
  },
  connectionState: {
    Reconnecting: "reconnecting",
    SignalReconnecting: "signalReconnecting",
  },
  order: [] as string[],
  nextConnect: undefined as Promise<void> | undefined,
  startAudioError: undefined as Error | undefined,
  disconnectOnConnect: false,
}));

vi.mock("livekit-client", () => {
  class MockRoom {
    options: unknown;
    listeners = new Map<string, Set<(...args: unknown[]) => void>>();
    remoteParticipants = new Map<string, { audioTrackPublications: Map<string, unknown> }>();
    connectCalls: unknown[][] = [];

    constructor(options: unknown) {
      this.options = options;
      sdk.rooms.push(this);
    }

    on(event: string, callback: (...args: unknown[]) => void): this {
      const callbacks = this.listeners.get(event) ?? new Set();
      callbacks.add(callback);
      this.listeners.set(event, callbacks);
      return this;
    }

    off(event: string, callback: (...args: unknown[]) => void): this {
      this.listeners.get(event)?.delete(callback);
      return this;
    }

    emit(event: string, ...args: unknown[]): void {
      for (const callback of [...(this.listeners.get(event) ?? [])]) {
        callback(...args);
      }
    }

    connect(...args: unknown[]): Promise<void> {
      this.connectCalls.push(args);
      if (sdk.disconnectOnConnect) this.emit(sdk.events.Disconnected);
      return sdk.nextConnect ?? Promise.resolve();
    }

    disconnect(): Promise<void> {
      sdk.order.push("disconnect");
      return Promise.resolve();
    }

    startAudio(): Promise<void> {
      return sdk.startAudioError ? Promise.reject(sdk.startAudioError) : Promise.resolve();
    }
  }

  return {
    Room: MockRoom,
    RoomEvent: sdk.events,
    TrackEvent: sdk.trackEvents,
    Track: { Kind: { Audio: "audio", Video: "video" } },
    ConnectionState: sdk.connectionState,
  };
});

type FakeRoom = {
  options: { autoSubscribe: boolean };
  listeners: Map<string, Set<(...args: unknown[]) => void>>;
  remoteParticipants: Map<string, { audioTrackPublications: Map<string, unknown> }>;
  connectCalls: unknown[][];
  emit: (event: string, ...args: unknown[]) => void;
};

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  bufferedAmount = 0;
  sent: string[] = [];
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  send = vi.fn((data: string) => this.sent.push(data));
  close = vi.fn(() => {
    this.readyState = FakeWebSocket.CLOSING;
  });

  constructor(readonly url: string) {
    FakeWebSocket.instances.push(this);
  }

  open(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.(new Event("open"));
  }

  receive(data: string): void {
    this.onmessage?.({ data } as MessageEvent);
  }

  serverClose(): void {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({} as CloseEvent);
  }
}

class FakeAudioNode {
  connect = vi.fn();
  disconnect = vi.fn();
}

class FakeAudioContext {
  static instances: FakeAudioContext[] = [];
  sampleRate = 48000;
  state: AudioContextState = "suspended";
  destination = {};
  audioWorklet = { addModule: vi.fn(async () => undefined) };
  resume = vi.fn(async () => {
    this.state = "running";
  });
  close = vi.fn(async () => {
    this.state = "closed";
  });
  createMediaStreamSource = vi.fn(() => new FakeAudioNode());
  createGain = vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }));
  createAnalyser = vi.fn(() => ({ fftSize: 2048, connect: vi.fn(), disconnect: vi.fn() }));

  constructor() {
    FakeAudioContext.instances.push(this);
  }
}

class FakeWorkletNode {
  static instances: FakeWorkletNode[] = [];
  connect = vi.fn();
  disconnect = vi.fn();
  port = {
    onmessage: null as ((event: MessageEvent) => void) | null,
    postMessage: vi.fn(),
    close: vi.fn(),
  };

  constructor(_context: FakeAudioContext, readonly name: string, readonly options: unknown) {
    FakeWorkletNode.instances.push(this);
  }
}

type FakeElement = {
  autoplay: boolean;
  playsInline: boolean;
  muted: boolean;
  srcObject: unknown;
  pause: ReturnType<typeof vi.fn>;
  remove: ReturnType<typeof vi.fn>;
};

const elements: FakeElement[] = [];
const appendedElements: FakeElement[] = [];

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function fakeStream() {
  const track = { stop: vi.fn() };
  return {
    track,
    stream: { getTracks: () => [track] } as unknown as MediaStream,
  };
}

function makePublication(trackName: string, kind = "audio") {
  const publication: {
    kind: string;
    trackName: string;
    isSubscribed: boolean;
    setSubscribed: ReturnType<typeof vi.fn>;
  } = {
    kind,
    trackName,
    isSubscribed: false,
    setSubscribed: vi.fn(),
  };
  publication.setSubscribed.mockImplementation(() => {
    publication.isSubscribed = true;
  });
  return publication;
}

type FakeTrack = {
  kind: string;
  on: (event: string, callback: (...args: unknown[]) => void) => FakeTrack;
  off: (event: string, callback: (...args: unknown[]) => void) => FakeTrack;
  emit: (event: string, ...args: unknown[]) => void;
  attach: (element: FakeElement) => FakeElement;
  detach: (element?: FakeElement) => void;
};

function makeTrack(onAttach?: (track: FakeTrack, element: FakeElement) => void): FakeTrack {
  const listeners = new Map<string, Set<(...args: unknown[]) => void>>();
  const track = {} as FakeTrack;
  track.kind = "audio";
  track.on = vi.fn((event: string, callback: (...args: unknown[]) => void) => {
    const callbacks = listeners.get(event) ?? new Set();
    callbacks.add(callback);
    listeners.set(event, callbacks);
    return track;
  });
  track.off = vi.fn((event: string, callback: (...args: unknown[]) => void) => {
    listeners.get(event)?.delete(callback);
    return track;
  });
  track.emit = (event: string, ...args: unknown[]) => {
    for (const callback of [...(listeners.get(event) ?? [])]) {
      callback(...args);
    }
  };
  track.attach = vi.fn((element: FakeElement) => {
    onAttach?.(track, element);
    return element;
  });
  track.detach = vi.fn(() => {
    sdk.order.push("track-detach");
  });
  return track;
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 8; i += 1) {
    await Promise.resolve();
  }
}

function lastRoom(): FakeRoom {
  return sdk.rooms[sdk.rooms.length - 1] as FakeRoom;
}

async function startReadyMicrophone() {
  const statuses: string[] = [];
  const stream = fakeStream();
  vi.stubGlobal("navigator", {
    mediaDevices: { getUserMedia: vi.fn(async () => stream.stream) },
  });
  const handle = await startMicrophone({
    roomId: "room / id",
    csrfToken: "csrf",
    getGeneration: async () => 9,
    onStatus: (status) => statuses.push(status),
  });
  await flushMicrotasks();
  const socket = FakeWebSocket.instances[0]!;
  const node = FakeWorkletNode.instances[0]!;
  socket.open();
  socket.receive(JSON.stringify({ type: "ready", generation: 9 }));
  await flushMicrotasks();
  return { handle, socket, node, statuses, stream };
}

beforeEach(() => {
  sdk.rooms.length = 0;
  sdk.order.length = 0;
  sdk.nextConnect = undefined;
  sdk.startAudioError = undefined;
  sdk.disconnectOnConnect = false;
  FakeWebSocket.instances.length = 0;
  FakeAudioContext.instances.length = 0;
  FakeWorkletNode.instances.length = 0;
  elements.length = 0;
  appendedElements.length = 0;

  const source = fakeStream();
  vi.stubGlobal("navigator", {
    mediaDevices: { getUserMedia: vi.fn(async () => source.stream) },
  });
  vi.stubGlobal("window", { location: { href: "https://parro.example/" } });
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal("AudioContext", FakeAudioContext);
  vi.stubGlobal("AudioWorkletNode", FakeWorkletNode);
  vi.stubGlobal("document", {
    body: {
      append: vi.fn((element: FakeElement) => appendedElements.push(element)),
    },
    createElement: vi.fn(() => {
      const element: FakeElement = {
        autoplay: false,
        playsInline: false,
        muted: false,
        srcObject: {},
        pause: vi.fn(() => sdk.order.push("pause")),
        remove: vi.fn(() => {
          sdk.order.push("remove");
          const index = appendedElements.indexOf(element);
          if (index >= 0) {
            appendedElements.splice(index, 1);
          }
        }),
      };
      elements.push(element);
      return element;
    }),
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("startMicrophone", () => {
  it("stops a media stream that resolves after startup is aborted", async () => {
    const pendingMedia = deferred<MediaStream>();
    const lateTrack = { stop: vi.fn() };
    vi.stubGlobal("navigator", {
      mediaDevices: { getUserMedia: vi.fn(() => pendingMedia.promise) },
    });
    const controller = new AbortController();
    const start = startMicrophone({
      roomId: "r1",
      csrfToken: "csrf",
      getGeneration: async () => 1,
      onStatus: vi.fn(),
      signal: controller.signal,
    });

    expect(navigator.mediaDevices.getUserMedia).toHaveBeenCalledWith({
      audio: { channelCount: 1, echoCancellation: true },
      video: false,
    });
    controller.abort();
    await expect(start).rejects.toMatchObject({ name: "AbortError" });
    expect(FakeAudioContext.instances[0]!.close).toHaveBeenCalledOnce();

    pendingMedia.resolve({ getTracks: () => [lateTrack] } as unknown as MediaStream);
    await flushMicrotasks();
    expect(lateTrack.stop).toHaveBeenCalledOnce();
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it("sends only ready PCM chunks with consecutive per-connection offsets", async () => {
    const { handle, socket, node, stream } = await startReadyMicrophone();
    expect(socket.url).toBe("wss://parro.example/api/rooms/room%20%2F%20id/audio-input");
    expect(JSON.parse(socket.sent[0]!)).toEqual({
      type: "hello",
      csrf_token: "csrf",
      generation: 9,
      sample_rate: 48000,
    });

    const epoch = node.port.postMessage.mock.calls
      .map(([message]) => message as { epoch: number; enabled?: boolean })
      .filter((message) => message.enabled === true)
      .at(-1)!.epoch;
    const chunk = new Int16Array(2048).fill(13).buffer;
    node.port.onmessage?.({ data: { type: "pcm", epoch, pcm: chunk, sample_count: 2048 } } as MessageEvent);
    node.port.onmessage?.({
      data: { type: "pcm", epoch, pcm: new Int16Array(2048).fill(-13).buffer, sample_count: 2048 },
    } as MessageEvent);

    const frames = socket.sent.slice(1).map((packet) => JSON.parse(packet));
    expect(frames).toHaveLength(2);
    expect(frames.map((frame) => [frame.sequence, frame.start_sample])).toEqual([[0, 0], [1, 2048]]);
    expect(frames.map((frame) => frame.sample_count)).toEqual([2048, 2048]);
    expect(frames.map((frame) => frame.sample_rate)).toEqual([48000, 48000]);
    expect(frames.map((frame) => frame.generation)).toEqual([9, 9]);
    expect(node.port.postMessage).toHaveBeenCalledWith({ type: "ack", epoch });

    await handle.stop();
    expect(stream.track.stop).toHaveBeenCalledOnce();
  });

  it("waits for a ready reply matching the generation before sending PCM", async () => {
    const statuses: string[] = [];
    const stream = fakeStream();
    vi.stubGlobal("navigator", {
      mediaDevices: { getUserMedia: vi.fn(async () => stream.stream) },
    });
    const handle = await startMicrophone({
      roomId: "r2",
      csrfToken: "csrf",
      getGeneration: async () => 9,
      onStatus: (status) => statuses.push(status),
    });
    await flushMicrotasks();
    const socket = FakeWebSocket.instances[0]!;
    const node = FakeWorkletNode.instances[0]!;
    socket.open();
    const epoch = node.port.postMessage.mock.calls
      .map(([message]) => message as { epoch: number; enabled?: boolean })
      .find((message) => message.enabled === false)!.epoch;
    const pcm = new Int16Array(2048).buffer;
    const sendChunk = () => node.port.onmessage?.({
      data: { type: "pcm", epoch, pcm, sample_count: 2048 },
    } as MessageEvent);

    sendChunk();
    socket.receive(JSON.stringify({ type: "ready", generation: 8 }));
    sendChunk();
    expect(socket.sent).toHaveLength(1);

    socket.receive(JSON.stringify({ type: "ready", generation: 9 }));
    sendChunk();
    expect(socket.sent).toHaveLength(2);
    expect(JSON.parse(socket.sent[1]!).sequence).toBe(0);
    expect(statuses).toContain("ready");
    await handle.stop();
  });

  it("stops sending at the websocket buffer bound and reports a stalled reconnect", async () => {
    const { handle, socket, node, statuses } = await startReadyMicrophone();
    const epoch = node.port.postMessage.mock.calls
      .map(([message]) => message as { epoch: number; enabled?: boolean })
      .filter((message) => message.enabled === true)
      .at(-1)!.epoch;
    socket.bufferedAmount = 256 * 1024;
    node.port.onmessage?.({
      data: { type: "pcm", epoch, pcm: new Int16Array(2048).buffer, sample_count: 2048 },
    } as MessageEvent);

    expect(socket.sent).toHaveLength(1);
    expect(socket.close).toHaveBeenCalledOnce();
    expect(statuses).toContain("stalled");
    await handle.stop();
  });

  it("cancels a scheduled reconnect when stopped", async () => {
    vi.useFakeTimers();
    const { handle, socket, statuses } = await startReadyMicrophone();
    socket.serverClose();
    expect(statuses).toContain("reconnecting");
    await handle.stop();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("resets sample counters and discards old worklet epochs after reconnect", async () => {
    vi.useFakeTimers();
    const { handle, socket: oldSocket, node, statuses } = await startReadyMicrophone();
    const oldEpoch = node.port.postMessage.mock.calls
      .map(([message]) => message as { epoch: number; enabled?: boolean })
      .filter((message) => message.enabled === true)
      .at(-1)!.epoch;
    node.port.onmessage?.({
      data: { type: "pcm", epoch: oldEpoch, pcm: new Int16Array(2048).buffer, sample_count: 2048 },
    } as MessageEvent);
    oldSocket.serverClose();
    await vi.advanceTimersByTimeAsync(250);
    await flushMicrotasks();
    const newSocket = FakeWebSocket.instances[1]!;
    newSocket.open();
    newSocket.receive(JSON.stringify({ type: "ready", generation: 9 }));
    const newEpoch = node.port.postMessage.mock.calls
      .map(([message]) => message as { epoch: number; enabled?: boolean })
      .filter((message) => message.enabled === true)
      .at(-1)!.epoch;

    node.port.onmessage?.({
      data: { type: "pcm", epoch: oldEpoch, pcm: new Int16Array(2048).buffer, sample_count: 2048 },
    } as MessageEvent);
    node.port.onmessage?.({
      data: { type: "pcm", epoch: newEpoch, pcm: new Int16Array(2048).buffer, sample_count: 2048 },
    } as MessageEvent);
    const frame = JSON.parse(newSocket.sent[1]!);
    expect(frame.sequence).toBe(0);
    expect(frame.start_sample).toBe(0);
    expect(statuses).toContain("reconnecting");
    await handle.stop();
  });
});

describe("startListening", () => {
  it("notifies terminal error before return and never overwrites it on idempotent stop", async () => {
    sdk.disconnectOnConnect = true;
    const statuses: string[] = [];
    const handle = await startListening({
      url: "wss://live.example", token: "failed-token", language: "ko",
      onStatus: (status) => statuses.push(status),
    });
    expect(statuses).toEqual(["connecting", "error"]);
    await handle.stop();
    await handle.resumeAudio();
    expect(statuses).toEqual(["connecting", "error"]);
    expect(sdk.order.filter((entry) => entry === "disconnect")).toHaveLength(1);
  });

  it("releases a rejected connection for one fresh start without a reconnect stack", async () => {
    const rejection = deferred<void>();
    sdk.nextConnect = rejection.promise;
    const statuses: string[] = [];
    const first = await startListening({
      url: "wss://live.example", token: "first", language: "en",
      onStatus: (status) => statuses.push(status),
    });
    rejection.reject(new Error("initial connection rejected"));
    await flushMicrotasks();
    expect(statuses).toEqual(["connecting", "error"]);
    sdk.nextConnect = undefined;
    const second = await startListening({
      url: "wss://live.example", token: "fresh", language: "en", onStatus: vi.fn(),
    });
    expect(sdk.rooms).toHaveLength(2);
    expect(lastRoom().connectCalls).toEqual([["wss://live.example", "fresh", { autoSubscribe: false }]]);
    await first.stop();
    expect(statuses).toEqual(["connecting", "error"]);
    await second.stop();
  });

  it("ignores retained old callbacks after terminal teardown and replacement", async () => {
    const statuses: string[] = [];
    const first = await startListening({
      url: "wss://live.example", token: "first", language: "ko",
      onStatus: (status) => statuses.push(status),
    });
    const oldRoom = lastRoom();
    const oldSubscribe = [...oldRoom.listeners.get(sdk.events.TrackSubscribed)!][0]!;
    const oldDisconnect = [...oldRoom.listeners.get(sdk.events.Disconnected)!][0]!;
    oldRoom.emit(sdk.events.Disconnected);
    expect(statuses.at(-1)).toBe("error");
    const replacementStatuses: string[] = [];
    const second = await startListening({
      url: "wss://live.example", token: "replacement", language: "ko",
      onStatus: (status) => replacementStatuses.push(status),
    });
    const staleTrack = makeTrack();
    oldSubscribe(staleTrack, makePublication("parro-ko"), {});
    oldDisconnect();
    await first.stop();
    expect(staleTrack.attach).not.toHaveBeenCalled();
    expect(statuses).toEqual(["connecting", "error"]);
    expect(replacementStatuses).toEqual(["connecting"]);
    const liveTrack = makeTrack();
    lastRoom().emit(sdk.events.TrackSubscribed, liveTrack, makePublication("parro-ko"), {});
    expect(liveTrack.attach).toHaveBeenCalledOnce();
    await second.stop();
  });

  it("emits one terminal notification after detach and preserves failure on later abort", async () => {
    const controller = new AbortController();
    const statuses: string[] = [];
    const terminalSnapshots: Array<{ elements: number; detachIndex: number; disconnectIndex: number }> = [];
    const handle = await startListening({
      url: "wss://live.example", token: "first", language: "en", signal: controller.signal,
      onStatus: (status) => {
        if (status === "error") {
          terminalSnapshots.push({
            elements: appendedElements.length,
            detachIndex: sdk.order.indexOf("track-detach"),
            disconnectIndex: sdk.order.indexOf("disconnect"),
          });
        }
        statuses.push(status);
      },
    });
    const room = lastRoom();
    const track = makeTrack();
    room.emit(sdk.events.TrackSubscribed, track, makePublication("parro-en"), {});
    room.emit(sdk.events.Disconnected);
    controller.abort();
    await handle.stop();
    expect(statuses).toEqual(["connecting", "error"]);
    expect(terminalSnapshots).toHaveLength(1);
    expect(terminalSnapshots[0]!.elements).toBe(0);
    expect(terminalSnapshots[0]!.detachIndex).toBeGreaterThanOrEqual(0);
    expect(terminalSnapshots[0]!.detachIndex).toBeLessThan(terminalSnapshots[0]!.disconnectIndex);
    expect(track.detach).toHaveBeenCalledOnce();
    expect([...room.listeners.values()].flatMap((handlers) => [...handlers])).toHaveLength(0);
  });

  it("subscribes and attaches only the exact selected-language audio track", async () => {
    const statuses: string[] = [];
    const handle = await startListening({
      url: "wss://live.example",
      token: "listener-token",
      language: "ko",
      onStatus: (status) => statuses.push(status),
    });
    const room = lastRoom();
    const english = makePublication("parro-en");
    const korean = makePublication("parro-ko");
    const original = makePublication("microphone");
    const participant = {};
    room.emit(sdk.events.TrackPublished, english, participant);
    room.emit(sdk.events.TrackPublished, korean, participant);
    room.emit(sdk.events.TrackPublished, original, participant);

    expect(room.connectCalls[0]).toEqual(["wss://live.example", "listener-token", { autoSubscribe: false }]);
    expect(english.setSubscribed).not.toHaveBeenCalled();
    expect(original.setSubscribed).not.toHaveBeenCalled();
    expect(korean.setSubscribed).toHaveBeenCalledOnce();
    expect((navigator.mediaDevices.getUserMedia as ReturnType<typeof vi.fn>)).not.toHaveBeenCalled();

    const englishTrack = makeTrack();
    const koreanTrack = makeTrack();
    room.emit(sdk.events.TrackSubscribed, englishTrack, english, participant);
    room.emit(sdk.events.TrackSubscribed, koreanTrack, korean, participant);
    expect(englishTrack.attach).not.toHaveBeenCalled();
    expect(koreanTrack.attach).toHaveBeenCalledOnce();
    expect(appendedElements).toHaveLength(1);
    expect(statuses).toContain("connecting");
    await handle.stop();
  });

  it("mutes, pauses, detaches, and removes audio before disconnect", async () => {
    const handle = await startListening({
      url: "wss://live.example",
      token: "listener-token",
      language: "en",
      onStatus: vi.fn(),
    });
    const room = lastRoom();
    const publication = makePublication("parro-en");
    const track = makeTrack();
    room.emit(sdk.events.TrackSubscribed, track, publication, {});
    const element = elements[0]!;

    await handle.stop();
    expect(element.muted).toBe(true);
    expect(element.pause).toHaveBeenCalledOnce();
    expect(track.detach).toHaveBeenCalledOnce();
    expect(element.remove).toHaveBeenCalledOnce();
    expect(sdk.order.indexOf("pause")).toBeLessThan(sdk.order.indexOf("disconnect"));
    expect(sdk.order.indexOf("track-detach")).toBeLessThan(sdk.order.indexOf("disconnect"));
    expect(sdk.order.indexOf("remove")).toBeLessThan(sdk.order.indexOf("disconnect"));
  });

  it("reports autoplay blocking from both attachment and the user-gesture resume call", async () => {
    const statuses: string[] = [];
    const handle = await startListening({
      url: "wss://live.example",
      token: "listener-token",
      language: "en",
      onStatus: (status) => statuses.push(status),
    });
    const room = lastRoom() as FakeRoom & { startAudio: () => Promise<void> };
    const denied = Object.assign(new Error("gesture required"), { name: "NotAllowedError" });
    const track = makeTrack((current) => current.emit(sdk.trackEvents.AudioPlaybackFailed, denied));
    room.emit(sdk.events.TrackSubscribed, track, makePublication("parro-en"), {});
    expect(statuses).toContain("autoplay-blocked");

    sdk.startAudioError = denied;
    await expect(handle.resumeAudio()).rejects.toBe(denied);
    expect(statuses.filter((status) => status === "autoplay-blocked")).toHaveLength(2);
    await handle.stop();
  });

  it("prevents a pending room connection from attaching audio after signal abort", async () => {
    const pendingConnect = deferred<void>();
    sdk.nextConnect = pendingConnect.promise;
    const controller = new AbortController();
    const handle = await startListening({
      url: "wss://live.example",
      token: "listener-token",
      language: "ko",
      onStatus: vi.fn(),
      signal: controller.signal,
    });
    const room = lastRoom();
    const publication = makePublication("parro-ko");
    const participant = { audioTrackPublications: new Map([["track", publication]]) };
    room.remoteParticipants.set("speaker", participant);
    const track = makeTrack();

    controller.abort();
    room.emit(sdk.events.TrackSubscribed, track, publication, participant);
    pendingConnect.resolve();
    await handle.stop();
    await flushMicrotasks();

    expect(track.attach).not.toHaveBeenCalled();
    expect(publication.setSubscribed).not.toHaveBeenCalled();
    expect(appendedElements).toHaveLength(0);
    expect([...room.listeners.values()].flatMap((handlers) => [...handlers])).toHaveLength(0);
  });
});
