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

  const log = audience.getByRole("log", { name: "실시간 자막" });
  const draft = audience.getByTestId("caption-draft");
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 0, original_text: "Today we are going", text: null });
  await expect(draft).toHaveText("Today we are going");
  send({ type: "caption_draft", room_id: roomId, generation, utterance: 0, original_text: "Today we are going to talk", text: "오늘 우리는 이야기할" });
  await expect(draft).toHaveText("오늘 우리는 이야기할");
  expect(Number(await draft.locator(".caption-text").evaluate((node) => getComputedStyle(node).opacity))).toBeLessThan(0.6);
  await expect(draft).toHaveAttribute("aria-hidden", "true");
  // Tag the draft's element: the confirmed caption must reuse it (settle in place, no jump).
  await draft.evaluate((node) => { node.dataset.marker = "draft-0"; });

  send({ type: "caption", room_id: roomId, generation, sequence: 0, utterance: 0, text: "오늘은 Airflow에 대해 이야기하겠습니다.",
         original_text: "Today we are going to talk about Airflow.", source_language: "en", confirmed: true });
  await expect(draft).toHaveCount(0);
  await expect(log.locator(".caption-line .caption-text")).toHaveText(["오늘은 Airflow에 대해 이야기하겠습니다."]);
  await expect(log.locator('[data-marker="draft-0"]')).toHaveText("오늘은 Airflow에 대해 이야기하겠습니다.");
  await expect(log.locator('[data-marker="draft-0"]')).not.toHaveAttribute("aria-hidden");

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

test("captions stay scrollable at any size, size persists, full screen works without the fullscreen API", async ({ page, browser }) => {
  await page.goto("/organizer/");
  await page.getByLabel(/사용자 이름/).fill("e2e-admin");
  await page.getByLabel(/비밀번호/).fill("parro-e2e-password-only");
  await page.getByRole("button", { name: "로그인 / Sign in" }).click();
  await page.getByLabel("행사 이름", { exact: true }).fill("subtitle view browser test");
  const response = page.waitForResponse((r) => r.url().endsWith("/api/events") && r.request().method() === "POST");
  await page.getByRole("button", { name: "행사 만들기", exact: true }).click();
  const event = await (await response).json() as { join_token: string; rooms: { id: string }[] };

  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
  const audience = await context.newPage();
  // iPhone Safari offers no element full screen; the panel must still cover the screen.
  await audience.addInitScript(() => { Object.defineProperty(Element.prototype, "requestFullscreen", { value: undefined, configurable: true }); });
  let send: (message: object) => void = () => { throw new Error("caption stream not connected"); };
  let resolveConnected: () => void = () => {};
  let connected = new Promise<void>((resolve) => { resolveConnected = resolve; });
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

  const log = audience.getByRole("log", { name: "실시간 자막" });
  const lines = log.locator(".caption-line .caption-text");
  for (let index = 0; index < 5; index += 1) {
    send({ type: "caption", room_id: roomId, generation, sequence: index, utterance: index, text: `문장 ${index}`,
           original_text: `Sentence ${index}`, source_language: "en", confirmed: true });
  }
  await expect(lines).toHaveText(["문장 0", "문장 1", "문장 2", "문장 3", "문장 4"]);
  // A code-switched utterance arrives as two segments but reads as one line.
  send({ type: "caption", room_id: roomId, generation, sequence: 5, utterance: 5, text: "그리고", original_text: "and", source_language: "en", confirmed: true });
  send({ type: "caption", room_id: roomId, generation, sequence: 6, utterance: 5, text: "끝입니다.", original_text: "that's it.", source_language: "en", confirmed: true });
  await expect(lines).toHaveText(["문장 0", "문장 1", "문장 2", "문장 3", "문장 4", "그리고 끝입니다."]);
  await expect(audience.getByRole("button", { name: "이전 자막" })).toHaveCount(0);

  // At the smallest size older captions are still reachable by scrolling, and new captions follow the bottom.
  for (let index = 7; index < 40; index += 1) {
    send({ type: "caption", room_id: roomId, generation, sequence: index, utterance: index, text: `문장 ${index}`,
           original_text: `Sentence ${index}`, source_language: "en", confirmed: true });
  }
  await expect(lines).toHaveCount(39);
  await audience.getByRole("button", { name: "자막 작게" }).click();
  await expect(audience.getByTestId("caption-scale")).toHaveText("85%");
  const element = log.first();
  await expect.poll(() => element.evaluate((node) => node.scrollHeight - node.scrollTop - node.clientHeight)).toBeLessThan(2);
  expect(await element.evaluate((node) => node.scrollHeight > node.clientHeight)).toBe(true);
  await element.evaluate((node) => { node.scrollTop = 0; node.dispatchEvent(new Event("scroll")); });
  send({ type: "caption", room_id: roomId, generation, sequence: 40, utterance: 40, text: "새 문장", original_text: "New", source_language: "en", confirmed: true });
  await expect(lines.last()).toHaveText("새 문장");
  expect(await element.evaluate((node) => node.scrollTop)).toBe(0);  // Reading older lines is not interrupted.
  await audience.getByRole("button", { name: "자막 크게" }).click();
  await element.evaluate((node) => { node.scrollTop = node.scrollHeight; node.dispatchEvent(new Event("scroll")); });

  const size = async () => Number.parseFloat(await lines.first().evaluate((node) => getComputedStyle(node).fontSize));
  const before = await size();
  await audience.getByRole("button", { name: "자막 크게" }).click();
  await audience.getByRole("button", { name: "자막 크게" }).click();
  await expect(audience.getByTestId("caption-scale")).toHaveText("145%");
  expect(await size()).toBeCloseTo(before * 1.45, 0);

  // The chosen size survives a reload.
  connected = new Promise<void>((resolve) => { resolveConnected = resolve; });
  await audience.reload();
  await connected;  // The joined session reopens the room directly.
  await expect(audience.getByTestId("caption-scale")).toHaveText("145%");

  await audience.getByRole("button", { name: "전체 화면", exact: true }).click();
  const panel = audience.locator(".caption-panel");
  await expect(panel).toHaveClass(/caption-expanded/);
  const box = await panel.boundingBox();
  expect(box).toMatchObject({ x: 0, y: 0, width: 390, height: 844 });
  await expect.poll(() => element.evaluate((node) => node.scrollHeight - node.scrollTop - node.clientHeight)).toBeLessThan(2);
  await audience.screenshot({ path: "test-results/subtitle-view.png" });
  await audience.getByRole("button", { name: "전체 화면 닫기" }).click();
  await expect(panel).not.toHaveClass(/caption-expanded/);
  await context.close();
});
