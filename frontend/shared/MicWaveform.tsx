import { useEffect, useRef, useState } from "react";

// Room noise sits well below speech; levels under this RMS (full scale = 1) count as no sound.
const SOUND_RMS = 0.03;
// Bars map this dBFS range to empty..full, so background hiss stays flat and normal speech fills about half.
const FLOOR_DB = -45;
const CEILING_DB = -10;
// One bar per this interval scrolls across the meter, so the trace moves calmly instead of jittering.
const BAR_INTERVAL_MS = 80;
// Bar width and gap in CSS pixels.
const BAR_WIDTH = 3;
const BAR_GAP = 2;
// How long the level must stay below SOUND_RMS before the speaker is warned.
const SILENT_WARNING_MS = 3000;
// How long "sound is coming in" stays after the last sound.
const SOUND_HOLD_MS = 1500;

function levelOf(rms: number): number {
  const db = 20 * Math.log10(Math.max(rms, 1e-6));
  return Math.max(0, Math.min(1, (db - FLOOR_DB) / (CEILING_DB - FLOOR_DB)));
}

/** Scrolling microphone level meter, plus a plain-language hint when nothing arrives. */
export function MicWaveform({ analyser, t }: { analyser: AnalyserNode; t: (ko: string, en: string) => string }) {
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const [hearing, setHearing] = useState<"sound" | "quiet" | "silent">("quiet");

  useEffect(() => {
    const samples = new Float32Array(analyser.fftSize);
    const bars: number[] = [];
    let frame = 0;
    let peak = 0;
    let lastBar = performance.now();
    let lastSound: number | null = null;
    const started = performance.now();
    let shown: "sound" | "quiet" | "silent" = "quiet";
    const draw = () => {
      frame = requestAnimationFrame(draw);
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const value of samples) sum += value * value;
      const rms = Math.sqrt(sum / samples.length);
      peak = Math.max(peak, rms);
      const now = performance.now();
      if (rms >= SOUND_RMS) lastSound = now;
      // Pauses between words keep the hint steady instead of flickering.
      const next = lastSound !== null && now - lastSound < SOUND_HOLD_MS ? "sound"
        : now - (lastSound ?? started) > SILENT_WARNING_MS ? "silent" : "quiet";
      if (next !== shown) { shown = next; setHearing(next); }
      if (now - lastBar < BAR_INTERVAL_MS) return;
      lastBar = now;
      bars.push(peak);
      peak = 0;

      const element = canvas.current;
      const context = element?.getContext("2d");
      if (!element || !context) return;
      const { width, height } = element;
      const pitch = (BAR_WIDTH + BAR_GAP) * devicePixelRatio;
      const visible = Math.ceil(width / pitch);
      if (bars.length > visible) bars.splice(0, bars.length - visible);
      context.clearRect(0, 0, width, height);
      const minimum = 2 * devicePixelRatio;
      bars.forEach((value, index) => {
        const barHeight = Math.max(minimum, levelOf(value) * (height - minimum * 2));
        context.fillStyle = value >= SOUND_RMS ? "#1c5a4c" : "#c9d3cf";
        context.fillRect(width - (bars.length - index) * pitch, (height - barHeight) / 2, BAR_WIDTH * devicePixelRatio, barHeight);
      });
    };
    draw();
    return () => cancelAnimationFrame(frame);
  }, [analyser]);

  useEffect(() => {
    const element = canvas.current;
    if (!element) return;
    const resize = () => {
      element.width = Math.max(1, Math.round(element.clientWidth * devicePixelRatio));
      element.height = Math.max(1, Math.round(element.clientHeight * devicePixelRatio));
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  return <div className="mic-meter">
    <canvas ref={canvas} className="mic-waveform" role="img" aria-label={t("마이크 입력 파형", "Microphone waveform")} />
    <p className={`mic-hint${hearing === "silent" ? " mic-hint-silent" : ""}`} data-testid="mic-hearing" data-hearing={hearing}>
      {hearing === "silent"
        ? t("소리가 들어오지 않습니다. 마이크가 음소거되었거나 다른 장치가 선택되지 않았는지 확인하세요.", "No sound is coming in. Check that the microphone is not muted and the right device is selected.")
        : hearing === "sound" ? t("소리가 잘 들어오고 있습니다.", "Sound is coming in.")
        : t("말하면 파형이 움직입니다.", "The waveform moves when you speak.")}
    </p>
  </div>;
}
