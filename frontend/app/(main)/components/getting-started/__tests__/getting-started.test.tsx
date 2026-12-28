import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig } from 'swr';

const api = vi.hoisted(() => ({
  fetchConversations: vi.fn(),
  getActiveConnectors: vi.fn(),
}));
const nav = vi.hoisted(() => ({ path: '/somewhere' }));
const flags = vi.hoisted(() => ({ projects: false, schedules: false }));
vi.mock('@/chat/api', () => ({
  ChatApi: { fetchConversations: api.fetchConversations },
}));
vi.mock('@/app/(main)/workspace/connectors/api', () => ({
  ConnectorsApi: { getActiveConnectors: api.getActiveConnectors },
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => nav.path,
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('@/config', () => ({
  gettingStartedExtraSteps: [],
  useUserPermission: () => true,
}));
vi.mock('@/lib/hooks/use-is-mobile', () => ({
  useIsBelowDesktop: () => false,
}));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (select: (s: unknown) => unknown) => select({ profile: { userId: 'u1' } }),
  selectIsAdmin: () => false,
}));
vi.mock('@/lib/store/feature-flags-store', () => ({
  useFeatureFlagsStore: (select: (s: unknown) => unknown) => select({}),
  selectAgentHarnessOn: () => false,
  selectSkillsEnabled: () => true,
  selectProjectsEnabled: () => flags.projects,
  selectScheduledRunsEnabled: () => flags.schedules,
}));

import { GettingStartedCard } from '../getting-started-card';
import { recordAsk, recordStep, useGettingStartedStore } from '../store';
import { GUIDES } from '../steps';

const KEY = 'pipeshub:getting-started:u1';
const saved = () => JSON.parse(localStorage.getItem(KEY) ?? 'null');
const mount = () =>
  render(
    <SWRConfig value={{ provider: () => new Map() }}>
      <Theme>
        <GettingStartedCard />
      </Theme>
    </SWRConfig>,
  );
const chats = (totalCount: number) => ({
  conversations: [],
  pagination: { totalCount },
});

beforeEach(() => {
  localStorage.clear();
  useGettingStartedStore.setState({
    userId: null,
    progress: null,
    guide: null,
    early: [],
  });
  api.fetchConversations.mockReset().mockResolvedValue(chats(0));
  api.getActiveConnectors.mockReset().mockResolvedValue({ connectors: [] });
  flags.projects = false;
  flags.schedules = false;
  nav.path = '/somewhere';
  useGettingStartedStore.setState({ fresh: null });
});
afterEach(cleanup);

describe('Getting started', () => {
  it('shows for someone with no chats, without the skill step while / commands are off', async () => {
    mount();
    fireEvent.click(await screen.findByText('gettingStarted.title'));
    expect(screen.queryByText('gettingStarted.goals.projects')).toBeNull();
    expect(screen.queryByText('gettingStarted.goals.automate')).toBeNull();
    fireEvent.click(await screen.findByText('gettingStarted.goals.answers'));
    expect(await screen.findByText('gettingStarted.steps.askConnector.label')).toBeTruthy();
    expect(screen.queryByText('gettingStarted.steps.skill.label')).toBeNull();
  });

  it('lists a goal for each thing that is switched on, and goes back from its steps', async () => {
    flags.projects = true;
    flags.schedules = true;
    mount();
    fireEvent.click(await screen.findByText('gettingStarted.title'));
    for (const goal of ['answers', 'projects', 'knowledge', 'agents', 'automate']) {
      expect(await screen.findByText(`gettingStarted.goals.${goal}`)).toBeTruthy();
    }
    fireEvent.click(screen.getByText('gettingStarted.goals.projects'));
    expect(screen.getByText('gettingStarted.steps.createProject.label')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('gettingStarted.back'));
    expect(screen.getByText('gettingStarted.goals.agents')).toBeTruthy();
    fireEvent.click(screen.getByText('gettingStarted.goals.automate'));
    expect(screen.getByText('gettingStarted.steps.createSchedule.label')).toBeTruthy();
  });

  it('can be hidden before it is finished, and then stays away', async () => {
    mount();
    fireEvent.click(await screen.findByText('gettingStarted.title'));
    fireEvent.click(await screen.findByLabelText('gettingStarted.hide'));
    await waitFor(() => expect(saved()).toEqual({ on: false, done: [] }));
    expect(screen.queryByText('gettingStarted.title')).toBeNull();
  });

  it('stays away from someone who already has chats', async () => {
    api.fetchConversations.mockResolvedValue(chats(3));
    mount();
    await waitFor(() => expect(saved()).toEqual({ on: false, done: [] }));
    expect(screen.queryByText('gettingStarted.title')).toBeNull();
  });

  it.each([
    ['put away', { on: false, done: [] }],
    ['still on', { on: true, done: ['connector'] }],
  ])('asks nothing in a browser that has decided before (%s)', async (_what, progress) => {
    localStorage.setItem(KEY, JSON.stringify(progress));
    mount();
    if (progress.on) expect(await screen.findByText('gettingStarted.title')).toBeTruthy();
    await Promise.resolve();
    expect(api.fetchConversations).not.toHaveBeenCalled();
    expect(saved()).toEqual(progress);
  });

  it('decides nothing when the chat list cannot be read', async () => {
    api.fetchConversations.mockRejectedValue(new Error('down'));
    mount();
    await waitFor(() => expect(api.fetchConversations).toHaveBeenCalled());
    expect(saved()).toBeNull();
  });

  it('guides the connector panel after Set up, and a click in the grid does not end the guide', () => {
    const { targets, end } = GUIDES.connector!;
    expect(targets[0]).toEqual({ on: '[data-tour="drawer-primary"]', text: 'connectorPanel', click: true });
    expect(targets[1].on).toBe('[data-tour="connector-grid"] > :first-child');
    expect(end).toBeUndefined();
  });

  it('ticks what a sent question shows, and a connector the server lists', async () => {
    api.getActiveConnectors.mockResolvedValue({ connectors: [{}] });
    mount();
    await waitFor(() => expect(saved()?.done).toContain('connector'));
    recordAsk({ apps: [{ connector: 'Slack' }] });
    expect(saved().done).toEqual(['connector', 'ask', 'askConnector']);
  });

  it('does not count the demo data or an app never signed in to as added', async () => {
    api.getActiveConnectors.mockResolvedValue({
      connectors: [{ type: 'Demo' }, { type: 'Slack', isAuthenticated: false }],
    });
    mount();
    await waitFor(() => expect(api.getActiveConnectors).toHaveBeenCalled());
    expect(saved().done).toEqual([]);
  });

  it('counts a collection as asked within, and a project\u2019s own sources as nobody\u2019s pick', async () => {
    mount();
    await waitFor(() => expect(saved()?.on).toBe(true));
    recordAsk({ apps: [{ connector: 'Slack' }] }, { projectId: 'p1' });
    expect(saved().done).toEqual(['ask', 'askProject']);
    recordAsk({ recordGroups: [{ connector: 'KB' }] }, { skill: true });
    expect(saved().done).toEqual(['ask', 'askProject', 'askCollection', 'skill']);
  });

  it('ticks the files and instructions step only once both are there', async () => {
    mount();
    await waitFor(() => expect(saved()?.on).toBe(true));
    recordStep('projectInstructions:p1');
    recordStep('projectFiles:p2');
    expect(saved().done).not.toContain('instructions');
    useGettingStartedStore.getState().setGuide('instructions');
    recordStep('projectFiles:p1');
    expect(saved().done).toContain('instructions');
    expect(useGettingStartedStore.getState().guide).toBeNull();
  });

  it('asks again, and ticks nothing, when what is stored is not its own shape', () => {
    localStorage.setItem(KEY, JSON.stringify({ on: true }));
    useGettingStartedStore.getState().hydrate('u1');
    expect(useGettingStartedStore.getState().progress).toBeNull();
    expect(() => recordStep('createSchedule')).not.toThrow();
  });

  it('ends a repeated tour, and keeps ticks that could not be written', async () => {
    mount();
    await waitFor(() => expect(saved()?.on).toBe(true));
    recordStep('projectInstructions:p1');
    recordStep('projectFiles:p1');
    useGettingStartedStore.getState().setGuide('instructions');
    recordStep('projectInstructions:p1');
    expect(useGettingStartedStore.getState().guide).toBeNull();
    recordStep('createAgent');
    useGettingStartedStore.getState().setGuide('createAgent');
    recordStep('createAgent');
    expect(useGettingStartedStore.getState().guide).toBeNull();
    localStorage.setItem(KEY, JSON.stringify({ on: true, done: [] }));
    useGettingStartedStore.getState().hydrate('u1');
    expect(useGettingStartedStore.getState().progress?.done).toContain('createAgent');
  });

  it.each([{ done: [null] }, { done: [], visited: 1 }])('ignores stored progress shaped %j', (stored) => {
    localStorage.setItem(KEY, JSON.stringify({ on: true, ...stored }));
    useGettingStartedStore.getState().hydrate('u1');
    expect(useGettingStartedStore.getState().progress).toBeNull();
  });

  it('keeps what was done before it knew whether to show', async () => {
    let answer: (value: unknown) => void = () => {};
    api.fetchConversations.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    mount();
    recordStep('createProject');
    expect(saved()).toBeNull();
    answer(chats(0));
    await waitFor(() => expect(saved()?.done).toContain('createProject'));
  });

  it('opens on the goal of the page the first time there', async () => {
    nav.path = '/knowledge-base/';
    mount();
    expect(await screen.findByText('gettingStarted.steps.upload.label')).toBeTruthy();
    expect(saved().visited).toEqual(['/knowledge-base']);
  });
});
