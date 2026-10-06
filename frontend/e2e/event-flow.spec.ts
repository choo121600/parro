import { expect, test, type Page } from "@playwright/test";

async function signIn(page: Page) {
  await page.goto("/organizer/");
  await page.getByLabel(/사용자 이름/).fill("e2e-admin");
  await page.getByLabel(/비밀번호/).fill("parro-e2e-password-only");
  await page.getByRole("button", { name: "로그인 / Sign in" }).click();
  await expect(page.getByRole("button", { name: "로그아웃" })).toBeVisible();
}

async function createEvent(page: Page, name: string) {
  await page.getByLabel("행사 이름", { exact: true }).fill(name);
  const response = page.waitForResponse((r) => r.url().endsWith("/api/events") && r.request().method() === "POST");
  await page.getByRole("button", { name: "행사 만들기", exact: true }).click();
  const event = await (await response).json();
  await expect(page.locator("#current-event-title")).toHaveText(name);
  return event as { id: string; join_token: string; rooms: { id: string; title: string }[] };
}

test("three-room event survives refresh, questions stay isolated, invites revoke", async ({ page, browser }) => {
  await signIn(page);
  const event = await createEvent(page, "airflow asia meetup browser test");
  expect(event.rooms.map((room) => room.title)).toEqual(["Talk 1", "Talk 2", "Workshop"]);
  await expect(page.getByAltText("행사 전체 입장 QR 코드")).toHaveAttribute("src", /^data:image\/png/);
  await page.getByRole("button", { name: /^Workshop/ }).click();
  const selectedUrl = page.url();
  await page.reload();
  await expect(page.getByRole("button", { name: /^Workshop/ })).toHaveAttribute("aria-pressed", "true");
  expect(page.url()).toBe(selectedUrl);
  await page.screenshot({ path: "test-results/organizer-stage1.png", fullPage: true });

  const audienceContext = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const audience = await audienceContext.newPage();
  await audience.goto(`/audience/?event=${event.join_token}`);
  await expect(audience.getByLabel(/첫 질문의 닉네임/)).toHaveCount(0);
  await audience.getByRole("button", { name: /^Talk 1/ }).click();
  await audience.getByRole("button", { name: "한국어 Korean · 한국어" }).click();
  await audience.getByLabel(/첫 질문의 닉네임/).fill("모바일 참가자");
  for (const room of event.rooms) {
    await audience.getByRole("button", { name: new RegExp(`^${room.title}`) }).click();
    await audience.getByLabel("질문 · Question", { exact: true }).fill(`[E2E] ${room.title} 세션은 언제 시작하나요?`);
    await audience.getByRole("button", { name: "질문 보내기 / Send question" }).click();
    await expect(audience.getByText("질문을 전송했습니다.", { exact: false })).toBeVisible();
    await page.getByRole("button", { name: new RegExp(`^${room.title}`) }).click();
    await expect(page.locator(".question-card")).toHaveCount(1);
    await expect(page.locator(".question-card")).toContainText(`[E2E] ${room.title}`);
    await expect(page.locator(".question-card")).toContainText("번역 없음");
  }
  await expect(audience.getByText("통역 기능이 아직 설정되지 않았습니다. / Interpretation is not configured yet.", { exact: true })).toBeVisible();
  expect(await audience.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await audience.screenshot({ path: "test-results/audience-mobile-stage1.png", fullPage: true });
  await audience.reload();
  await expect(audience.getByRole("heading", { name: /airflow asia meetup browser test · Workshop/ })).toBeVisible();
  await audience.getByLabel("표시 언어 / Language", { exact: true }).selectOption("en");
  await expect(audience.getByText("Display language set to English.", { exact: true })).toBeVisible();

  const invitationResponse = page.waitForResponse((r) => r.url().endsWith("/speaker-invites") && r.request().method() === "POST");
  await page.getByRole("button", { name: "초대 링크 발급" }).click();
  const invite = await (await invitationResponse).json();
  const speakerContext = await browser.newContext();
  const speaker = await speakerContext.newPage();
  await speaker.goto(`/speaker/#invite=${invite.secret}`);
  await expect(speaker.locator(".question-card")).toHaveCount(1);
  await expect(speaker.locator(".question-card")).toContainText("Workshop");
  expect(new URL(speaker.url()).hash).toBe("");
  await speaker.reload();
  await expect(speaker.locator(".question-card")).toHaveCount(1);
  await page.getByRole("button", { name: "질문 숨기기", exact: true }).click();
  await expect(page.locator(".question-card")).toHaveCount(0);
  await expect(speaker.locator(".question-card")).toHaveCount(0);
  await page.getByRole("button", { name: "회수", exact: true }).click();
  await expect(speaker.getByRole("alert")).toContainText(/초대.*유효하지|세션이 만료/);
  await speaker.goto(`/speaker/#invite=${invite.secret}`);
  await expect(speaker.getByRole("alert")).toContainText(/invalid|expired|revoked/);
  await audienceContext.close();
  await speakerContext.close();
});

test("room count is configurable and network failure preserves question text", async ({ page, browser }) => {
  await signIn(page);
  await page.getByRole("button", { name: "방 3 삭제" }).click();
  await page.getByLabel("방 1 이름", { exact: true }).fill("Main");
  await page.getByLabel("방 2 이름", { exact: true }).fill("Lab");
  const event = await createEvent(page, "Custom rooms browser test");
  expect(event.rooms.map((room) => room.title)).toEqual(["Main", "Lab"]);
  const context = await browser.newContext();
  const audience = await context.newPage();
  await audience.goto(`/audience/?event=${event.join_token}&room=${event.rooms[0].id}`);
  await audience.getByRole("button", { name: "한국어 Korean · 한국어" }).click();
  await audience.getByLabel(/첫 질문의 닉네임/).fill("Retry participant");
  await audience.getByLabel("질문 · Question", { exact: true }).fill("Retry must not lose this question");
  await audience.route("**/api/rooms/*/questions", (route) => route.abort("failed"));
  await audience.getByRole("button", { name: "질문 보내기 / Send question" }).click();
  await expect(audience.getByRole("alert")).toBeVisible();
  await expect(audience.getByLabel("질문 · Question", { exact: true })).toHaveValue("Retry must not lose this question");
  await audience.unroute("**/api/rooms/*/questions");
  await audience.getByRole("button", { name: "질문 보내기 / Send question" }).click();
  await expect(audience.getByText("질문을 전송했습니다.", { exact: false })).toBeVisible();
  await page.getByRole("button", { name: /^Main/ }).click();
  await expect(page.locator(".question-card")).toHaveCount(1);
  await context.close();
});

test("organizer saves the caption glossary and it survives a reload", async ({ page }) => {
  await signIn(page);
  await createEvent(page, "glossary browser test");
  const glossary = page.getByLabel(/한 줄에 하나씩/);
  await expect(glossary).toHaveValue("");
  const save = page.getByRole("button", { name: "용어집 저장" });
  await expect(save).toBeDisabled();

  await glossary.fill("Airflow\nAirflow = 에어플로우");
  await save.click();
  await expect(page.getByRole("alert")).toContainText("중복된 용어");

  await glossary.fill("  Airflow  \n\nDAG=대그\n");
  await save.click();
  await expect(page.getByText("용어 2개를 저장했습니다.", { exact: false })).toBeVisible();
  await expect(glossary).toHaveValue("Airflow\nDAG = 대그");
  await expect(save).toBeDisabled();

  await page.reload();
  await expect(page.getByLabel(/한 줄에 하나씩/)).toHaveValue("Airflow\nDAG = 대그");
});

test("organizer turns audience questions off and the joined audience follows live", async ({ page, browser }) => {
  await signIn(page);
  const event = await createEvent(page, "audience settings browser test");
  const listening = page.getByLabel("음성으로 듣기");
  const questions = page.getByLabel("질문 받기");
  await expect(listening).toBeChecked();
  await expect(questions).toBeChecked();

  const context = await browser.newContext();
  const audience = await context.newPage();
  await audience.goto(`/audience/?event=${event.join_token}&room=${event.rooms[0].id}`);
  await audience.getByRole("button", { name: "한국어 Korean · 한국어" }).click();
  const questionBox = audience.getByLabel("질문 · Question", { exact: true });
  await expect(questionBox).toBeVisible();

  await questions.uncheck();
  await expect(page.getByText("참가자 화면에서 질문 입력이 사라지고", { exact: false })).toBeVisible();
  await expect(audience.getByRole("heading", { name: /질문 받지 않음/ })).toBeVisible({ timeout: 10_000 });
  await expect(questionBox).toHaveCount(0);

  await listening.uncheck();
  await page.reload();
  await expect(page.getByLabel("음성으로 듣기")).not.toBeChecked();
  await expect(page.getByLabel("질문 받기")).not.toBeChecked();

  await page.getByLabel("질문 받기").check();
  await expect(audience.getByLabel("질문 · Question", { exact: true })).toBeVisible({ timeout: 10_000 });
  await context.close();
});
