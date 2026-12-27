/**
 * CJ-5, a shared chat's viewer, on the harness lane: the owner's turn hands its work to a loop sub-agent; a shared answer that
 * a sub-agent worked on is shown to its asker. A second member of the org, with the chat shared read-only, sees a notice in its
 * place and is given none of the job: no card, status, Stop or Details (shared-chat privacy, O-121). A link to the job's panel
 * says whose details they are. No button leads to a refusal: the page asks for nothing the server answers with 403 or 404.
 *
 * The first test checks the viewer setup on today's chat (a member made by the admin, the share, the viewer's
 * sign-in and their read of the shared chat), so phase 1 proves it before the cards exist.
 */
import { randomBytes } from 'crypto';
import type { Page } from '@playwright/test';
import { test, expect } from '../fixtures/api-context.fixture';
import { loopHeld, loopWithoutTools, READ_TOOL, WRITE_TOOL } from '../fixtures/classic-jobs-scenarios';
import { adminApi } from '../helpers/labs-flag.helper';
import { lane, ScriptedModel, ScriptedSaas, type Lane } from './support/lane';
import {
  createViewer,
  DESKTOP,
  detailsButton,
  grantTools,
  handedOffJob,
  jobCard,
  jobPanel,
  jobTimeline,
  jumpRow,
  panelOwnerOnly,
  releaseUntil,
  removeViewer,
  sendJobTurn,
  shareWith,
  shoot,
  stopButton,
  viewerPage,
  type Viewer,
} from './support/classic-jobs';

// Each test sends its own turn, so one failing leaves the others to run (one worker: they share the scripted model).

let l: Lane;
let model: ScriptedModel;
let saas: ScriptedSaas;
let viewer: Viewer;
test.beforeAll(async () => {
  l = lane();
  model = await ScriptedModel.open(l);
  saas = await ScriptedSaas.open(l);
  const api = await adminApi();
  await grantTools(api, l.toolAgentKey, [READ_TOOL, WRITE_TOOL]);
  viewer = await createViewer(api);
  await api.dispose();
});
test.afterAll(async () => {
  await model.close();
  await saas.close();
  const api = await adminApi();
  await removeViewer(api, viewer);
  await api.dispose();
});
test.beforeEach(async ({ page }) => {
  test.setTimeout(300_000);
  await model.reset();
  await saas.reset();
  await page.setViewportSize(DESKTOP);
});

const tag = (): string => randomBytes(3).toString('hex');

/**
 * The page's own question "may this person open the chat's agent?" (`GET /agents/:key`): a viewer the agent is shared
 * with gets its name and menu, anyone else a quiet 404 and a read-only header (`chat-page.test.tsx`); no button sits
 * behind it. Everything else a viewer's page is refused would be a read it should not make (CJFIX-B, F3).
 */
const agentProbe = (agentKey: string) => (refused: string) => refused === `404 /api/v1/agents/${agentKey}`;

/** Every API answer the viewer's page got that refused it: a button behind one would be dead. */
function refusals(page: Page): string[] {
  const refused: string[] = [];
  page.on('response', (response) => {
    const path = new URL(response.url()).pathname;
    if (path.startsWith('/api/') && [403, 404].includes(response.status())) refused.push(`${response.status()} ${path}`);
  });
  return refused;
}

/** The answer's place in the shared chat holds a notice, not the answer (the question above it quotes the whole script). */
async function expectNoticeInsteadOf(page: Page, answer: string): Promise<void> {
  await expect(page.getByTestId('answer-hidden')).toBeVisible({ timeout: 60_000 });
  await expect(page.getByText(answer, { exact: true })).toHaveCount(0);
}

/** What a shared viewer must never be given of a job: its card, its status, Stop, Details (shared-chat privacy, O-121). */
async function expectNoJobDetails(page: Page, jobRunId: string): Promise<void> {
  const card = jobCard(page, jobRunId);
  await expect(card).toHaveCount(0);
  await expect(page.getByTestId('job-card')).toHaveCount(0);
  await expect(stopButton(page.locator('body'))).toHaveCount(0);
  await expect(detailsButton(page.locator('body'))).toHaveCount(0);
}

for (const [what, scenarioOf] of [
  ['read a note', loopHeld],
  ['used no tool', loopWithoutTools],
] as const)
  test(`CJ-5 scenario (shared): the answer of a turn whose sub-agent ${what} is its asker's; a member the chat is shared with signs in and sees a notice`, async ({ page, browser, apiContext }) => {
    const scenario = scenarioOf(tag());
    const { agentKey, conversationId } = await sendJobTurn(page, l, scenario);
    const { turnRunId, jobRunId } = await handedOffJob(apiContext, agentKey, conversationId);
    await releaseUntil(model, async () => (await jobTimeline(apiContext, agentKey, conversationId, turnRunId)).status === 'completed', 'the turn completes');
    await shareWith(apiContext, agentKey, conversationId, viewer);
    await expect(page.getByText(scenario.answer, { exact: true }).first()).toBeVisible({ timeout: 60_000 });

    const theirs = await viewerPage(browser, viewer);
    try {
      await theirs.goto(`/chat/?agentId=${agentKey}&conversationId=${conversationId}`);
      await expectNoticeInsteadOf(theirs, scenario.answer);
      await expectNoJobDetails(theirs, jobRunId);
    } finally {
      await theirs.context().close();
    }
  });

test("CJ-5 shared viewer (O-121), a finished job: the viewer sees a notice in the answer's place, never the job's card or details", async ({ page, browser, apiContext }) => {
  const scenario = loopHeld(tag());
  const { agentKey, conversationId } = await sendJobTurn(page, l, scenario);
  const { turnRunId, jobRunId } = await handedOffJob(apiContext, agentKey, conversationId);
  await releaseUntil(model, async () => (await jobTimeline(apiContext, agentKey, conversationId, turnRunId)).status === 'completed', 'the turn completes');
  await shareWith(apiContext, agentKey, conversationId, viewer);

  const theirs = await viewerPage(browser, viewer);
  try {
    await theirs.setViewportSize(DESKTOP);
    const refused = refusals(theirs);
    await theirs.goto(`/chat/?agentId=${agentKey}&conversationId=${conversationId}`);
    // Shared-chat privacy: nothing of the job itself either: no card, no status, no Stop, no Details.
    await expectNoticeInsteadOf(theirs, scenario.answer);
    await expectNoJobDetails(theirs, jobRunId);
    await shoot(theirs, 'shared-viewer-done-desktop-light');

    // A link to the job's panel still opens, and says whose details they are instead of sections it cannot read.
    await theirs.goto(`/chat/?agentId=${agentKey}&conversationId=${conversationId}&job=${jobRunId}`);
    await expect(panelOwnerOnly(theirs)).toHaveText('Only the person who started this job can see its details', { timeout: 30_000 });
    await expect(jumpRow(theirs)).toHaveCount(0);
    await expect(stopButton(jobPanel(theirs))).toHaveCount(0);
    await shoot(theirs, 'shared-viewer-panel-desktop-light');
    // No owner-only route of the job is asked for: Brief, activity, steps, terminal logs and Stop sit behind
    // controls the viewer is not offered.
    const ownerOnly = refused.filter((r) => r.includes(`/runs/${jobRunId}/`) && /\/(brief|activity|steps|commands|cancel)/.test(r));
    expect(ownerOnly, `the viewer page asked for owner-only job routes: ${refused.join(', ')}`).toEqual([]);
    // CJFIX-B (F3): nothing else either (the job's timeline, the workspace's versions); the agent probe is above.
    expect(refused.filter((r) => !agentProbe(agentKey)(r)), 'the viewer page was refused').toEqual([]);
  } finally {
    await theirs.context().close();
  }
});

test("CJ-5 shared viewer (O-121), a live job: the viewer is offered no Stop or Details while the owner's job runs, and after it ends sees a notice in the answer's place", async ({ page, browser, apiContext }) => {
  const scenario = loopHeld(tag());
  const { agentKey, conversationId } = await sendJobTurn(page, l, scenario);
  const { turnRunId, jobRunId } = await handedOffJob(apiContext, agentKey, conversationId);
  await expect.poll(() => model.holding(), { message: 'the job is held working', timeout: 120_000 }).toBe(true);
  await shareWith(apiContext, agentKey, conversationId, viewer);

  const theirs = await viewerPage(browser, viewer);
  try {
    await theirs.setViewportSize(DESKTOP);
    const refused = refusals(theirs);
    await theirs.goto(`/chat/?agentId=${agentKey}&conversationId=${conversationId}`);
    // While the run is live the viewer follows it: a card for the live job may be drawn (its status only). The owner-only controls are never offered.
    await expect(stopButton(theirs.locator('body'))).toHaveCount(0);
    await expect(detailsButton(theirs.locator('body'))).toHaveCount(0);
    await shoot(theirs, 'shared-viewer-working-desktop-light');
    await releaseUntil(model, async () => (await jobTimeline(apiContext, agentKey, conversationId, turnRunId)).status === 'completed', 'the turn completes');
    await expectNoticeInsteadOf(theirs, scenario.answer);
    // The same once the page is read again, and no card (shared-chat privacy).
    await theirs.reload();
    await expectNoticeInsteadOf(theirs, scenario.answer);
    await expectNoJobDetails(theirs, jobRunId);
    expect(refused.filter((r) => !agentProbe(agentKey)(r)), 'the viewer page was refused').toEqual([]);
  } finally {
    await theirs.context().close();
  }
});
