import { useEffect, useState, type FormEvent } from "react";
import { api, ApiError, type GlossaryEntry } from "../../shared/api";

/** One entry per line: `term` keeps it untranslated, `term = translation` fixes its translation. */
export function parseGlossary(text: string): GlossaryEntry[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const split = line.indexOf("=");
      if (split < 0) return { term: line, translation: "" };
      return { term: line.slice(0, split).trim(), translation: line.slice(split + 1).trim() };
    });
}

export function formatGlossary(entries: GlossaryEntry[]): string {
  return entries.map(({ term, translation }) => (translation ? `${term} = ${translation}` : term)).join("\n");
}

function glossaryError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 422) return "용어집을 확인해 주세요. 빈 용어나 중복된 용어는 저장할 수 없고, 최대 200개·각 100자까지 저장됩니다.";
    if (error.status === 401 || error.status === 403) return "권한이 없거나 세션이 만료되었습니다. 다시 로그인해 주세요.";
    return error.message;
  }
  return error instanceof Error ? error.message : "용어집을 저장하지 못했습니다.";
}

export function GlossaryEditor({ eventId }: { eventId: string }) {
  const [text, setText] = useState("");
  const [saved, setSaved] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    void api.getGlossary(eventId, controller.signal)
      .then(({ entries }) => {
        const formatted = formatGlossary(entries);
        setText(formatted);
        setSaved(formatted);
      })
      .catch((caught: unknown) => {
        if (!(caught instanceof DOMException && caught.name === "AbortError")) setError(glossaryError(caught));
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [eventId]);

  async function save(submitted: FormEvent) {
    submitted.preventDefault();
    setSaving(true);
    setError("");
    setStatus("");
    try {
      const { entries } = await api.saveGlossary(eventId, parseGlossary(text));
      const formatted = formatGlossary(entries);
      setText(formatted);
      setSaved(formatted);
      setStatus(`용어 ${entries.length}개를 저장했습니다. 다음 발화부터 자막에 적용됩니다.`);
    } catch (caught) {
      setError(glossaryError(caught));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="card" aria-labelledby="glossary-title">
      <div className="card-head"><div><p className="section-kicker">Live captions</p><h2 id="glossary-title">용어집</h2><p>행사 전체 방의 실시간 자막에 적용됩니다. 음성 인식에도 힌트로 전달됩니다.</p></div></div>
      <form className="form-stack" onSubmit={(submitted) => void save(submitted)}>
        <label className="field">
          <span className="field-label">한 줄에 하나씩 · <code>용어</code>는 번역하지 않음, <code>용어 = 번역</code>은 그 번역으로 고정</span>
          <textarea
            className="textarea"
            rows={6}
            value={text}
            disabled={loading || saving}
            placeholder={"Airflow\nDAG = 대그\nscheduler = 스케줄러"}
            onChange={(changed) => { setText(changed.target.value); setStatus(""); }}
          />
        </label>
        {error && <p className="notice error" role="alert">{error}</p>}
        <div className="button-row">
          <button className="btn btn-primary" type="submit" disabled={loading || saving || text === saved}>{saving ? "저장 중…" : "용어집 저장"}</button>
          <p className="inline-feedback" role="status" aria-live="polite">{loading ? "용어집 불러오는 중…" : status}</p>
        </div>
      </form>
    </section>
  );
}
