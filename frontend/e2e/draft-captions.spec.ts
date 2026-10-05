import { expect, test } from "@playwright/test";

// The caption stream is mocked: this checks how drafts render and are replaced,
// not provider transcription or live audio.
test("in-progress draft is faint and replaced by the confirmed caption", async ({ page, browser }) => {
  await page.goto("/organizer/");
  await page.getByLabel(/사용자 이름/).fill("e2e-admin");
  await page.getByLabel(/비밀번호/).fill("parro-e2e-password-only");
  await page.getByRole("button", { name: "로그인 / Sign in" }).click();
  await page.getByLabel("행사 이름", { exact: true }).fill("draft caption browser test");
  const response = page.waitForResponse((r) => r.url().endsWith("/api/events") && r.request().method() === "POST");
  await page.getByRole("button", { name: "행사 만들기", exact: true }).click();
  const event = await (await response).json() as { join_token: string; rooms: { id: string }[] };

  const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const audience = await context.newPage();
  let send: (message: object) => void = () => { throw new Error("caption stream not connected"); };
  let resolveConnected: () => void = () => {};
  const connected = new Promise<void>((resolve) => { resolveConnected = resolve; });
  await audience.routeWebSocket(/\/api\/rooms\/[^/]+\/stream/, (socket) => {
    send = (message) => socket.send(JSON.stringify(message));
    resolveConnected();
  });
  await audience.goto(`/audience/?event=${event.join_token}`);
  await audience.getByRole("button", { name: /^Talk 1/ }).click();
  await audience.getByRole("button", { name: "한국어 Korean · 한국어" }).click();
  await connected;
  const roomId = event.rooms[0].id;
  const state = await audience.evaluate(async (id) => (await fetch(`/api/rooms/${id}/state`, { headers: { "X-Parro-Role": "audience" } })).json(), roomId);
  const generation = state.source_generation;
  send({ type: "state", snapshot: { ...state, running: true, audio_supported: true, input_connected: true } });

  const log = audience.getByRole("log", { name: "실시간 자막 / Live captions" });
  const draft = audience.getByTestId("caption-draft");
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 0, original_text: "Today we are going", text: null });
  await expect(draft).toHaveText("Today we are going");
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 0, original_text: "Today we are going to talk", text: "오늘 우리는 이야기할" });
  await expect(draft).toHaveText("오늘 우리는 이야기할");
  expect(Number(await draft.locator(".caption-text").evaluate((node) => getComputedStyle(node).opacity))).toBeLessThan(0.6);
  await expect(draft).toHaveAttribute("aria-hidden", "true");

  send({ type: "caption", room_id: roomId, generation, sequence: 0, utterance: 0, text: "오늘은 Airflow에 대해 이야기하겠습니다.",
         original_text: "Today we are going to talk about Airflow.", source_language: "en", confirmed: true });
  await expect(draft).toHaveCount(0);
  await expect(log.locator(".caption-line .caption-text")).toHaveText(["오늘은 Airflow에 대해 이야기하겠습니다."]);

  // A late draft of a confirmed utterance is ignored; the next utterance drafts again.
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 0, original_text: "stale", text: "늦은 초안" });
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 1, original_text: "Next", text: "다음" });
  await expect(draft).toHaveText("다음");
  // A new utterance starts before the previous one is confirmed: both stay visible, in order.
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 2, original_text: "After", text: null });
  await expect(draft).toHaveText(["다음", "After"]);
  send({ type: "caption_draft_clear", room_id: roomId, generation, utterance: 1 });
  await expect(draft).toHaveText(["After"]);
  send({ type: "caption_draft_clear", room_id: roomId, generation, utterance: 2 });
  await expect(draft).toHaveCount(0);
  await expect(log).not.toContainText("늦은 초안");
  await audience.screenshot({ path: "test-results/draft-captions.png", fullPage: true });
  await context.close();
});
