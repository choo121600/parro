import { defineConfig } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { resolve } from "node:path";

const backend = resolve(import.meta.dirname, "../backend");
const database = resolve(mkdtempSync(resolve(tmpdir(), "parro-e2e-")), "test.sqlite3");
const passwordHash = execFileSync(
  "uv",
  ["run", "python", "-c", "from argon2 import PasswordHasher; print(PasswordHasher().hash('parro-e2e-password-only'))"],
  { cwd: backend, encoding: "utf8" },
).trim();

export default defineConfig({
  testDir: "./e2e",
  testIgnore: ["**/audio-input.spec.ts", "**/audio-playback.spec.ts"],
  fullyParallel: false,
  workers: 1,
  timeout: 30_000,
  // Speaker controls follow the browser language; the suite reads them in Korean.
  use: { baseURL: "http://127.0.0.1:44173", trace: "retain-on-failure", locale: "ko-KR" },
  webServer: [
    {
      command: "uv run uvicorn app.main:app --host 127.0.0.1 --port 44800",
      cwd: backend,
      url: "http://127.0.0.1:44800/healthz",
      reuseExistingServer: false,
      env: {
        PARRO_DB_PATH: database,
        PARRO_ADMIN_USERNAME: "e2e-admin",
        PARRO_ADMIN_PASSWORD_HASH: passwordHash,
        PARRO_WEB_ORIGIN: "http://127.0.0.1:44173",
        PARRO_PUBLIC_URL: "http://127.0.0.1:44173",
        OPENAI_API_KEY: "",
        GEMINI_API_KEY: "",
      },
    },
    {
      command: "npm run dev -- --host 127.0.0.1 --port 44173 --strictPort",
      url: "http://127.0.0.1:44173/organizer/",
      reuseExistingServer: false,
      env: { PARRO_API_UPSTREAM: "http://127.0.0.1:44800" },
    },
  ],
});
