import { defineConfig } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { isIP } from "node:net";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { resolve } from "node:path";

const enabled = process.env.PARRO_RTC_E2E === "1";
const backend = resolve(import.meta.dirname, "../backend");
const webOrigin = "http://127.0.0.1:44173";
const livekitUrl = process.env.PARRO_RTC_E2E_LIVEKIT_URL ?? "ws://localhost:43780";
const livekitApiKey = process.env.PARRO_RTC_E2E_LIVEKIT_API_KEY ?? "devkey";
const livekitApiSecret = process.env.PARRO_RTC_E2E_LIVEKIT_API_SECRET ?? "secret";

function assertLoopbackLiveKitUrl(value: string): void {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error("PARRO_RTC_E2E_LIVEKIT_URL must be a loopback ws:// or wss:// URL.");
  }
  const hostname = url.hostname.replace(/^\[|\]$/g, "").toLowerCase().replace(/\.$/, "");
  const loopback = hostname === "localhost" || hostname === "::1"
    || (isIP(hostname) === 4 && hostname.startsWith("127."));
  if (!loopback || !["ws:", "wss:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error("RTC E2E is restricted to a loopback ws:// or wss:// LiveKit URL without credentials.");
  }
}

if (enabled) {
  assertLoopbackLiveKitUrl(livekitUrl);
  if (!livekitApiKey || !livekitApiSecret) {
    throw new Error("RTC E2E requires non-empty test LiveKit API credentials.");
  }
}

const webServer = enabled
  ? (() => {
      const database = resolve(mkdtempSync(resolve(tmpdir(), "parro-rtc-e2e-")), "test.sqlite3");
      const passwordHash = execFileSync(
        "uv",
        ["run", "python", "-c", "from argon2 import PasswordHasher; print(PasswordHasher().hash('parro-e2e-password-only'))"],
        { cwd: backend, encoding: "utf8" },
      ).trim();
      return [
        {
          command: "uv run uvicorn app.main:app --host 127.0.0.1 --port 44800",
          cwd: backend,
          url: "http://127.0.0.1:44800/healthz",
          reuseExistingServer: false,
          env: {
            PARRO_DB_PATH: database,
            PARRO_ADMIN_USERNAME: "e2e-admin",
            PARRO_ADMIN_PASSWORD_HASH: passwordHash,
            PARRO_WEB_ORIGIN: webOrigin,
            PARRO_PUBLIC_URL: webOrigin,
            OPENAI_API_KEY: "rtc-e2e-not-a-real-provider-key",
            GEMINI_API_KEY: "",
            LIVEKIT_URL: livekitUrl,
            LIVEKIT_API_KEY: livekitApiKey,
            LIVEKIT_API_SECRET: livekitApiSecret,
            PARRO_LIVEKIT_PUBLIC_URL: livekitUrl,
          },
        },
        {
          command: "npm run dev -- --host 127.0.0.1 --port 44173 --strictPort",
          url: `${webOrigin}/organizer/`,
          reuseExistingServer: false,
          env: { PARRO_API_UPSTREAM: "http://127.0.0.1:44800" },
        },
      ];
    })()
  : [];

export default defineConfig({
  testDir: "./e2e",
  testMatch: "**/audio-playback.spec.ts",
  fullyParallel: false,
  workers: 1,
  timeout: 90_000,
  use: {
    baseURL: webOrigin,
    browserName: "chromium",
    locale: "ko-KR",
    launchOptions: { args: ["--autoplay-policy=no-user-gesture-required"] },
    trace: "retain-on-failure",
  },
  webServer,
});
