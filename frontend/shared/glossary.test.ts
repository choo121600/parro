import { describe, expect, it } from "vitest";
import { formatGlossary, parseGlossary } from "../organizer/src/GlossaryEditor";

describe("glossary text", () => {
  it("reads one term per line with an optional fixed translation", () => {
    expect(parseGlossary(" Airflow \n\nDAG = 대그\nURL = a=b\n")).toEqual([
      { term: "Airflow", translation: "" },
      { term: "DAG", translation: "대그" },
      { term: "URL", translation: "a=b" },
    ]);
  });

  it("round-trips through the editor format", () => {
    const entries = [{ term: "Airflow", translation: "" }, { term: "DAG", translation: "대그" }];
    expect(parseGlossary(formatGlossary(entries))).toEqual(entries);
  });
});
