import { useEffect, useRef, useState } from "react";

// Below this RMS (full scale = 1) the microphone is treated as picking up nothing.
const SILENT_RMS = 0.01;
// How long the level must stay silent before the speaker is warned.
const SILENT_WARNING_MS = 3000;
// How long "sound is coming in" stays after the last sound.
const SOUND_HOLD_MS = 1500;

/** Live waveform of what the microphone captures, plus a plain-language hint when nothing arrives. */
export function MicWaveform({ analyser, t }: { analyser: AnalyserNode; t: (ko: string, en: string) => string }) {
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const [hearing, setHearing] = useState<"sound" | "quiet" | "silent">("quiet");

  useEffect(() => {
    const samples = new Float32Array(analyser.fftSize);
    let frame = 0;
    let lastSound: number | null = null;
    const started = performance.now();
    let shown: "sound" | "quiet" | "silent" = "quiet";
    const draw = () => {
      frame = requestAnimationFrame(draw);
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const value of samples) sum += value * value;
      const rms = Math.sqrt(sum / samples.length);
      const now = performance.now();
      if (rms >= SILENT_RMS) lastSound = now;
      // Pauses between words keep the hint steady instead of flickering.
      const next = lastSound !== null && now - lastSound < SOUND_HOLD_MS ? "sound"
        : now - (lastSound ?? started) > SILENT_WARNING_MS ? "silent" : "quiet";
      if (next !== shown) { shown = next; setHearing(next); }

      const element = canvas.current;
      const context = element?.getContext("2d");
      if (!element || !context) return;
      const { width, height } = element;
      context.clearRect(0, 0, width, height);
      context.lineWidth = 2 * devicePixelRatio;
      context.strokeStyle = rms >= SILENT_RMS ? "#1c5a4c" : "#9aa8a3";
      context.beginPath();
      const step = samples.length / width;
      for (let x = 0; x < width; x += 1) {
        // Quiet speech is small at full scale; a fixed gain keeps it readable without clipping loud input.
        const value = Math.max(-1, Math.min(1, samples[Math.floor(x * step)]! * 4));
        const y = (1 - value) * height / 2;
        if (x === 0) context.moveTo(x, y);
        else context.lineTo(x, y);
      }
      context.stroke();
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
