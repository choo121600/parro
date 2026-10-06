import {
  ConnectionState,
  Room,
  RoomEvent,
  Track,
  TrackEvent,
  type RemoteTrack,
  type RemoteTrackPublication,
} from "livekit-client";

const PCM_CHUNK_SAMPLES = 2048;
const MAX_WEBSOCKET_BUFFERED_BYTES = 256 * 1024;
const MAX_RECONNECT_ATTEMPTS = 5;

export type StartMicrophoneOptions = {
  roomId: string;
  csrfToken: string;
  getGeneration: () => Promise<number>;
  onStatus: (status: string) => void;
  signal?: AbortSignal;
};

export type StartListeningOptions = {
  url: string;
  token: string;
  language: "en" | "ko";
  /** error and stopped are terminal, emitted after synchronous media teardown. */
  onStatus: (status: string) => void;
  signal?: AbortSignal;
};

type CaptureMessage = {
  type?: unknown;
  epoch?: unknown;
  pcm?: unknown;
  sample_count?: unknown;
};

type ReadyMessage = {
  type?: unknown;
  generation?: unknown;
};

function report(onStatus: (status: string) => void, status: string): void {
  try {
    onStatus(status);
  } catch {
    // A status observer must not break media cleanup or transport state.
  }
}

function abortError(): Error {
  const error = new Error("Audio startup was aborted.");
  error.name = "AbortError";
  return error;
}

function stopTracks(stream: MediaStream): void {
  for (const track of stream.getTracks()) {
    try {
      track.stop();
    } catch {
      // Continue stopping the remaining tracks if a browser track throws.
    }
  }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function pcmToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]!);
  }
  return btoa(binary);
}

function microphoneSocketUrl(roomId: string): string {
  const url = new URL(`/api/rooms/${encodeURIComponent(roomId)}/audio-input`, window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.toString();
}

/** Start the browser PCM capture and stream it to the room's owner-only input socket. */
export async function startMicrophone(
  options: StartMicrophoneOptions,
): Promise<{ stop: () => Promise<void>; analyser: AnalyserNode }> {
  if (options.signal?.aborted) {
    throw abortError();
  }

  let stopped = false;
  let cleanupPromise: Promise<void> | undefined;
  let stream: MediaStream | undefined;
  let context: AudioContext | undefined;
  let source: MediaStreamAudioSourceNode | undefined;
  let worklet: AudioWorkletNode | undefined;
  let silenceGain: GainNode | undefined;
  let socket: WebSocket | undefined;
  let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
  let reconnectAttempts = 0;
  let epoch = 0;
  let ready = false;
  let generationForSocket: number | undefined;
  let sequence = 0;
  let startSample = 0;

  let rejectAbort: ((reason: Error) => void) | undefined;
  const abortPromise = options.signal
    ? new Promise<never>((_resolve, reject) => {
        rejectAbort = reject;
        options.signal!.addEventListener("abort", onAbort, { once: true });
        if (options.signal!.aborted) {
          onAbort();
        }
      })
    : undefined;

  function reportStatus(status: string): void {
    report(options.onStatus, status);
  }

  function setWorkletConnection(nextEpoch: number, enabled: boolean): void {
    try {
      worklet?.port.postMessage({ type: "connection", epoch: nextEpoch, enabled });
    } catch {
      // A closing worklet has no further capture to forward.
    }
  }

  function removeSocketHandlers(current: WebSocket): void {
    current.onopen = null;
    current.onmessage = null;
    current.onerror = null;
    current.onclose = null;
  }

  function finish(status?: string): Promise<void> {
    if (cleanupPromise) {
      return cleanupPromise;
    }

    stopped = true;
    ready = false;
    epoch += 1;
    generationForSocket = undefined;
    if (reconnectTimer !== undefined) {
      clearTimeout(reconnectTimer);
      reconnectTimer = undefined;
    }
    options.signal?.removeEventListener("abort", onAbort);

    const currentSocket = socket;
    socket = undefined;
    if (currentSocket) {
      removeSocketHandlers(currentSocket);
      try {
        if (currentSocket.readyState === WebSocket.CONNECTING || currentSocket.readyState === WebSocket.OPEN) {
          currentSocket.close(1000, "stopped");
        }
      } catch {
        // The transport is no longer allowed to send, even if close throws.
      }
    }

    if (worklet) {
      worklet.port.onmessage = null;
      try {
        worklet.port.close();
      } catch {
        // Continue tearing down the capture graph.
      }
      try {
        worklet.disconnect();
      } catch {
        // Disconnecting an already-closed context is harmless.
      }
    }
    try {
      source?.disconnect();
    } catch {
      // Continue resource teardown.
    }
    try {
      silenceGain?.disconnect();
    } catch {
      // Continue resource teardown.
    }
    if (stream) {
      stopTracks(stream);
      stream = undefined;
    }

    if (status) {
      reportStatus(status);
    }
    let closeContext = Promise.resolve();
    if (context && context.state !== "closed") {
      try {
        closeContext = context.close().catch(() => undefined);
      } catch {
        // Track and graph teardown is already synchronous and complete.
      }
    }
    cleanupPromise = closeContext.then(() => undefined);
    return cleanupPromise;
  }

  function onAbort(): void {
    void finish("stopped");
    rejectAbort?.(abortError());
  }

  function awaitAbortable<T>(promise: Promise<T>): Promise<T> {
    return abortPromise ? Promise.race([promise, abortPromise]) : promise;
  }

  function disableCapture(): void {
    epoch += 1;
    ready = false;
    generationForSocket = undefined;
    setWorkletConnection(epoch, false);
  }

  function scheduleReconnect(stalled: boolean): void {
    if (stopped || reconnectTimer !== undefined) {
      return;
    }
    reconnectAttempts += 1;
    if (reconnectAttempts > MAX_RECONNECT_ATTEMPTS) {
      reportStatus("error");
      void finish();
      return;
    }

    reportStatus(stalled ? "stalled" : "reconnecting");
    const delayMs = Math.min(250 * 2 ** (reconnectAttempts - 1), 4000);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = undefined;
      if (stopped) {
        return;
      }
      reportStatus("reconnecting");
      void connectToServer();
    }, delayMs);
  }

  function failConnection(
    current: WebSocket | undefined,
    currentEpoch: number,
    stalled = false,
  ): void {
    if (stopped || currentEpoch !== epoch || (current && socket !== current)) {
      return;
    }

    ready = false;
    generationForSocket = undefined;
    if (current) {
      socket = undefined;
      removeSocketHandlers(current);
      try {
        if (current.readyState === WebSocket.CONNECTING || current.readyState === WebSocket.OPEN) {
          current.close();
        }
      } catch {
        // The attempt has already been invalidated.
      }
    }
    disableCapture();
    scheduleReconnect(stalled);
  }

  async function connectToServer(): Promise<void> {
    if (stopped) {
      return;
    }

    const currentEpoch = ++epoch;
    ready = false;
    generationForSocket = undefined;
    setWorkletConnection(currentEpoch, false);

    try {
      const generation = await options.getGeneration();
      if (stopped || currentEpoch !== epoch) {
        return;
      }
      const current = new WebSocket(microphoneSocketUrl(options.roomId));
      socket = current;

      current.onopen = () => {
        if (stopped || socket !== current || currentEpoch !== epoch || !context) {
          return;
        }
        try {
          current.send(JSON.stringify({
            type: "hello",
            csrf_token: options.csrfToken,
            generation,
            sample_rate: context.sampleRate,
          }));
        } catch {
          failConnection(current, currentEpoch);
        }
      };

      current.onmessage = (event: MessageEvent<unknown>) => {
        if (stopped || socket !== current || currentEpoch !== epoch || typeof event.data !== "string") {
          return;
        }
        let message: ReadyMessage;
        try {
          const parsed: unknown = JSON.parse(event.data);
          if (!isObject(parsed)) {
            return;
          }
          message = parsed;
        } catch {
          return;
        }
        if (message.type !== "ready" || message.generation !== generation || ready) {
          return;
        }

        generationForSocket = generation;
        ready = true;
        reconnectAttempts = 0;
        sequence = 0;
        startSample = 0;
        setWorkletConnection(currentEpoch, true);
        reportStatus("ready");
      };

      current.onerror = () => failConnection(current, currentEpoch);
      current.onclose = () => failConnection(current, currentEpoch);
    } catch {
      if (!stopped && currentEpoch === epoch) {
        failConnection(undefined, currentEpoch);
      }
    }
  }

  try {
    if (options.signal?.aborted) {
      throw abortError();
    }
    reportStatus("requesting-permission");
    if (stopped) {
      throw abortError();
    }
    context = new AudioContext();
    const resumePromise = context.resume();
    const mediaPromise = navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true },
      video: false,
    }).then((acquired) => {
      if (stopped) {
        stopTracks(acquired);
      } else {
        stream = acquired;
      }
      return acquired;
    });
    const mediaAndResume = Promise.all([mediaPromise, resumePromise]).then(([acquired]) => acquired);
    const acquired = await awaitAbortable(mediaAndResume);
    if (stopped) {
      stopTracks(acquired);
      throw abortError();
    }

    await awaitAbortable(context.audioWorklet.addModule("/pcm-worklet.js"));
    if (stopped) {
      stopTracks(acquired);
      throw abortError();
    }

    source = context.createMediaStreamSource(acquired);
    worklet = new AudioWorkletNode(context, "parro-pcm-capture", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      outputChannelCount: [1],
      channelCount: 1,
      channelCountMode: "explicit",
      channelInterpretation: "speakers",
    });
    silenceGain = context.createGain();
    silenceGain.gain.value = 0;
    // A tap on the captured signal so the speaker can see that the microphone picks up sound.
    const analyser = context.createAnalyser();
    analyser.fftSize = 2048;
    source.connect(analyser);
    source.connect(worklet);
    worklet.connect(silenceGain);
    silenceGain.connect(context.destination);

    worklet.port.onmessage = (event: MessageEvent<CaptureMessage>) => {
      if (stopped || !ready || !context || !worklet || !socket || generationForSocket === undefined) {
        return;
      }
      const message = event.data;
      if (!isObject(message) || message.epoch !== epoch) {
        return;
      }
      if (message.type === "overflow") {
        failConnection(socket, epoch, true);
        return;
      }
      if (
        message.type !== "pcm" ||
        !(message.pcm instanceof ArrayBuffer) ||
        message.sample_count !== PCM_CHUNK_SAMPLES ||
        message.pcm.byteLength !== PCM_CHUNK_SAMPLES * 2 ||
        socket.readyState !== WebSocket.OPEN
      ) {
        return;
      }

      const frame = JSON.stringify({
        type: "frame",
        generation: generationForSocket,
        sequence,
        start_sample: startSample,
        sample_count: PCM_CHUNK_SAMPLES,
        sample_rate: context.sampleRate,
        pcm: pcmToBase64(message.pcm),
      });
      const frameBytes = new TextEncoder().encode(frame).byteLength;
      if (socket.bufferedAmount + frameBytes > MAX_WEBSOCKET_BUFFERED_BYTES) {
        failConnection(socket, epoch, true);
        return;
      }

      try {
        socket.send(frame);
        sequence += 1;
        startSample += PCM_CHUNK_SAMPLES;
        worklet.port.postMessage({ type: "ack", epoch });
      } catch {
        failConnection(socket, epoch);
      }
    };

    reportStatus("connecting");
    if (stopped) {
      throw abortError();
    }
    void connectToServer();
    return { stop: () => finish("stopped"), analyser };
  } catch (error) {
    if (!stopped) {
      const name = isObject(error) && typeof error.name === "string" ? error.name : "";
      reportStatus(name === "NotAllowedError" || name === "PermissionDeniedError" ? "permission-denied" : "error");
      await finish();
    }
    throw error;
  }
}

type AudioPlaybackHandlers = {
  started: () => void;
  failed: () => void;
};

type ListeningSession = {
  room: Room;
  stopped: boolean;
  stopPromise?: Promise<void>;
  connectPromise: Promise<void>;
  attached: Map<RemoteTrack, HTMLAudioElement>;
  playbackHandlers: Map<RemoteTrack, AudioPlaybackHandlers>;
  roomHandlers: Array<[RoomEvent, (...args: never[]) => void]>;
};

let activeListeningStop: (() => Promise<void>) | undefined;
let listeningStartTail: Promise<void> = Promise.resolve();

function selectedTrackName(language: "en" | "ko"): string {
  return language === "en" ? "parro-en" : "parro-ko";
}

/** Subscribe only to the selected translated audio publication in a LiveKit room. */
export async function startListening(options: StartListeningOptions): Promise<{
  stop: () => Promise<void>;
  resumeAudio: () => Promise<void>;
}> {
  if (options.signal?.aborted) {
    throw abortError();
  }
  let releaseStart!: () => void;
  const previousStart = listeningStartTail;
  listeningStartTail = new Promise<void>((resolve) => {
    releaseStart = resolve;
  });
  await previousStart;

  try {
    if (options.signal?.aborted) {
      throw abortError();
    }
    if (activeListeningStop) {
      await activeListeningStop();
    }
    if (options.signal?.aborted) {
      throw abortError();
    }

    const room = new Room();
    const wantedName = selectedTrackName(options.language);
    const session: ListeningSession = {
      room,
      stopped: false,
      connectPromise: Promise.resolve(),
      attached: new Map(),
      playbackHandlers: new Map(),
      roomHandlers: [],
    };
    const reportSession = (status: string) => {
      if (!session.stopped) {
        report(options.onStatus, status);
      }
    };
    const isSelectedPublication = (publication: RemoteTrackPublication) =>
      publication.kind === Track.Kind.Audio && publication.trackName === wantedName;
    const detach = (track: RemoteTrack) => {
      const element = session.attached.get(track);
      const handlers = session.playbackHandlers.get(track);
      session.attached.delete(track);
      session.playbackHandlers.delete(track);
      if (handlers) {
        track.off(TrackEvent.AudioPlaybackStarted, handlers.started);
        track.off(TrackEvent.AudioPlaybackFailed, handlers.failed);
      }
      if (!element) {
        return;
      }
      element.muted = true;
      try {
        element.pause();
      } catch {
        // Muting and detaching still prevent playback if pause is unsupported.
      }
      try {
        track.detach(element);
      } catch {
        // Clear the media element even if the SDK track is already ended.
      } finally {
        element.srcObject = null;
        element.remove();
      }
    };
    const attach = (track: RemoteTrack, publication: RemoteTrackPublication) => {
      if (session.stopped || !isSelectedPublication(publication) || session.attached.has(track)) {
        return;
      }

      const element = document.createElement("audio");
      element.autoplay = true;
      const handlers: AudioPlaybackHandlers = {
        started: () => reportSession("playing"),
        failed: () => reportSession("autoplay-blocked"),
      };
      track.on(TrackEvent.AudioPlaybackStarted, handlers.started);
      track.on(TrackEvent.AudioPlaybackFailed, handlers.failed);
      session.attached.set(track, element);
      session.playbackHandlers.set(track, handlers);
      document.body.append(element);
      try {
        track.attach(element);
      } catch {
        detach(track);
        void stop("error").catch(() => undefined);
      }
    };
    const subscribe = (publication: RemoteTrackPublication) => {
      if (!session.stopped && isSelectedPublication(publication) && !publication.isSubscribed) {
        publication.setSubscribed(true);
      }
    };
    const onTrackPublished = (publication: RemoteTrackPublication) => subscribe(publication);
    const onTrackSubscribed = (track: RemoteTrack, publication: RemoteTrackPublication) => {
      if (track.kind === Track.Kind.Audio && isSelectedPublication(publication)) {
        attach(track, publication);
      } else {
        try {
          track.detach();
        } catch {
          // A non-selected track is never attached by this listener.
        }
      }
    };
    const onTrackUnsubscribed = (track: RemoteTrack) => detach(track);
    const onReconnecting = () => reportSession("reconnecting");
    const onReconnected = () => reportSession("connecting");
    const onDisconnected = () => {
      if (!session.stopped) {
        void stop("error").catch(() => undefined);
      }
    };
    const onConnectionStateChanged = (state: ConnectionState) => {
      if (state === ConnectionState.Reconnecting || state === ConnectionState.SignalReconnecting) {
        reportSession("reconnecting");
      }
    };
    const listen = <E extends RoomEvent>(event: E, handler: (...args: never[]) => void) => {
      session.roomHandlers.push([event, handler]);
      room.on(event, handler as never);
    };

    listen(RoomEvent.TrackPublished, onTrackPublished as (...args: never[]) => void);
    listen(RoomEvent.TrackSubscribed, onTrackSubscribed as (...args: never[]) => void);
    listen(RoomEvent.TrackUnsubscribed, onTrackUnsubscribed as (...args: never[]) => void);
    listen(RoomEvent.Reconnecting, onReconnecting as (...args: never[]) => void);
    listen(RoomEvent.Reconnected, onReconnected as (...args: never[]) => void);
    listen(RoomEvent.Disconnected, onDisconnected as (...args: never[]) => void);
    listen(RoomEvent.ConnectionStateChanged, onConnectionStateChanged as (...args: never[]) => void);

    function stop(status: "stopped" | "error" = "stopped"): Promise<void> {
      if (session.stopPromise) {
        return session.stopPromise;
      }

      session.stopped = true;
      for (const [track, element] of session.attached) {
        element.muted = true;
        try {
          element.pause();
        } catch {
          // Continue detaching other tracks before disconnecting.
        }
        const handlers = session.playbackHandlers.get(track);
        if (handlers) {
          track.off(TrackEvent.AudioPlaybackStarted, handlers.started);
          track.off(TrackEvent.AudioPlaybackFailed, handlers.failed);
        }
        try {
          track.detach(element);
        } catch {
          // Continue removing other selected tracks before disconnecting.
        } finally {
          element.srcObject = null;
          element.remove();
        }
      }
      session.attached.clear();
      session.playbackHandlers.clear();
      for (const [event, handler] of session.roomHandlers) {
        room.off(event, handler as never);
      }
      session.roomHandlers.length = 0;
      options.signal?.removeEventListener("abort", onAbort);

      let disconnectPromise: Promise<void>;
      try {
        disconnectPromise = room.disconnect();
      } catch (error) {
        disconnectPromise = Promise.reject(error);
      }
      session.stopPromise = Promise.all([disconnectPromise, session.connectPromise]).then(() => {
        if (activeListeningStop === stop) {
          activeListeningStop = undefined;
        }
        return undefined;
      });
      report(options.onStatus, status);
      return session.stopPromise;
    }

    function onAbort(): void {
      void stop().catch(() => report(options.onStatus, "error"));
    }

    activeListeningStop = stop;
    options.signal?.addEventListener("abort", onAbort, { once: true });
    if (options.signal?.aborted) {
      await stop();
      throw abortError();
    }
    const resumeAudio = async () => {
      if (session.stopped) {
        return;
      }
      try {
        await room.startAudio();
        if (!session.stopped && session.attached.size > 0) {
          reportSession("playing");
        }
      } catch (error) {
        reportSession("autoplay-blocked");
        throw error;
      }
    };

    reportSession("connecting");
    if (session.stopped) {
      await session.stopPromise;
      throw abortError();
    }
    let connection: Promise<void>;
    try {
      connection = room.connect(options.url, options.token, { autoSubscribe: false });
    } catch {
      connection = Promise.reject(new Error("Listener connection failed."));
    }
    session.connectPromise = connection
      .then(() => {
        if (session.stopped) {
          return;
        }
        for (const participant of room.remoteParticipants.values()) {
          for (const publication of participant.audioTrackPublications.values()) {
            subscribe(publication);
          }
        }
      })
      .catch(() => {
        if (!session.stopped) {
          void stop("error").catch(() => undefined);
        }
      });

    return { stop, resumeAudio };
  } finally {
    releaseStart();
  }
}
