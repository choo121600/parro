import { defineConfig } from "@playwright/test";
import normalConfig from "./playwright.config";

const webServers = normalConfig.webServer;
if (!Array.isArray(webServers)) throw new Error("Audio tests require the isolated API and frontend servers.");

export default defineConfig({
  ...normalConfig,
  testMatch: "**/audio-input.spec.ts",
  testIgnore: [],
  use: {
    ...normalConfig.use,
    permissions: ["microphone"],
    launchOptions: {
      args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
    },
  },
  webServer: webServers.map((server) => server.command.startsWith("uv run uvicorn ")
    ? {
      ...server,
      env: {
        ...server.env,
        OPENAI_API_KEY: "e2e-not-a-provider-key",
        LIVEKIT_URL: "ws://media.invalid",
        LIVEKIT_API_KEY: "test-key",
        LIVEKIT_API_SECRET: "test-secret-at-least-thirty-two-bytes",
        PARRO_LIVEKIT_PUBLIC_URL: "wss://media.invalid",
      },
    }
    : server),
});
