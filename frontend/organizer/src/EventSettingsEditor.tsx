import { useEffect, useState } from "react";
import { api, ApiError, type EventSettings } from "../../shared/api";

function settingsError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401 || error.status === 403) return "권한이 없거나 세션이 만료되었습니다. 다시 로그인해 주세요.";
    return error.message;
  }
  return error instanceof Error ? error.message : "설정을 저장하지 못했습니다.";
}

const OPTIONS: { key: keyof EventSettings; label: string; on: string; off: string }[] = [
  {
    key: "audio_enabled",
    label: "음성으로 듣기",
    on: "참가자가 통역 음성을 들을 수 있습니다.",
    off: "참가자 화면에서 듣기 기능이 사라집니다. 자막만 제공하고 음성 합성을 하지 않아 비용도 줄어듭니다.",
  },
  {
    key: "questions_enabled",
    label: "질문 받기",
    on: "참가자가 질문을 보낼 수 있습니다.",
    off: "참가자와 발표자 화면에서 질문 기능이 사라지고, 새 질문은 거절됩니다.",
  },
];

export function EventSettingsEditor({ eventId }: { eventId: string }) {
  const [settings, setSettings] = useState<EventSettings | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void api.getEventSettings(eventId, controller.signal)
      .then(setSettings)
      .catch((caught: unknown) => {
        if (!(caught instanceof DOMException && caught.name === "AbortError")) setError(settingsError(caught));
      });
    return () => controller.abort();
  }, [eventId]);

  async function toggle(key: keyof EventSettings) {
    if (!settings) return;
    const previous = settings;
    setSettings({ ...settings, [key]: !settings[key] });  // Shown at once, reverted if saving fails.
    setSaving(true);
    setError("");
    setStatus("");
    try {
      const saved = await api.saveEventSettings(eventId, { ...previous, [key]: !previous[key] });
      setSettings(saved);
      setStatus("저장했습니다. 참가자 화면에는 몇 초 안에 반영됩니다.");
    } catch (caught) {
      setSettings(previous);
      setError(settingsError(caught));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="card" aria-labelledby="event-settings-title">
      <div className="card-head"><div><p className="section-kicker">Audience</p><h2 id="event-settings-title">참가자 기능</h2><p>행사 전체 방에 적용됩니다. 자막은 항상 제공됩니다.</p></div></div>
      <div className="form-stack">
        {OPTIONS.map(({ key, label, on, off }) => (
          <label className="field" key={key}>
            <span className="field-label">
              <input
                type="checkbox"
                checked={settings?.[key] ?? false}
                disabled={!settings || saving}
                onChange={() => void toggle(key)}
              />{" "}
              {label}
            </span>
            <span className="field-hint">{settings ? (settings[key] ? on : off) : "불러오는 중…"}</span>
          </label>
        ))}
        {error && <p className="notice error" role="alert">{error}</p>}
        <p className="inline-feedback" role="status" aria-live="polite">{status}</p>
      </div>
    </section>
  );
}
