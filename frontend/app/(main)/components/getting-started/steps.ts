import type { GuideId } from './store';

export type GoalId = 'answers' | 'knowledge' | 'projects' | 'agents' | 'automate';

export const GOALS: ReadonlyArray<{ id: GoalId; icon: string }> = [
  { id: 'answers', icon: 'assistant' },
  { id: 'knowledge', icon: 'menu_book' },
  { id: 'projects', icon: 'folder' },
  { id: 'agents', icon: 'smart_toy' },
  { id: 'automate', icon: 'schedule' },
];

export interface Target {
  on: string;
  /** Another `gettingStarted.guides` string for this stop. */
  text?: string;
  /** Clicking it is doing what the guide asks, so the guide ends. Otherwise the step's tick ends it. */
  click?: boolean;
  /** Beside it rather than under it: for a tall target, or one in a dialog with fields under it. */
  side?: 'left' | 'right';
}

export interface GuideSpec {
  route: (isAdmin: boolean) => string;
  /** First one on screen wins, so a bubble moves on as the person gets closer to the control. */
  targets: ReadonlyArray<Target>;
  /** A click anywhere in here also ends the guide; without it only the first target does. */
  end?: string;
}

export interface Step {
  /** Names the step's `gettingStarted.steps.<id>` strings and its tick. */
  id: string;
  goal: GoalId;
  /** Start tour: the bubble to show, a `GuideId` or, with `spec`, an edition's own. A step without one has no button. */
  guide?: string;
  /** A shortcut straight to the guide's page, without the bubble. */
  action?: boolean;
  /** For a step an edition adds, whose guide `GUIDES` does not know. */
  spec?: GuideSpec;
}

export const STEPS: readonly Step[] = [
  { id: 'ask', goal: 'answers', guide: 'ask' },
  { id: 'connector', goal: 'answers', guide: 'connector', action: true },
  { id: 'askConnector', goal: 'answers', guide: 'askConnector' },
  { id: 'skill', goal: 'answers', guide: 'skill' },
  { id: 'collection', goal: 'knowledge', guide: 'collection', action: true },
  { id: 'upload', goal: 'knowledge', guide: 'upload', action: true },
  { id: 'askCollection', goal: 'knowledge', guide: 'askCollection' },
  {
    id: 'createProject',
    goal: 'projects',
    guide: 'createProject',
    action: true,
  },
  { id: 'instructions', goal: 'projects', guide: 'instructions' },
  { id: 'askProject', goal: 'projects', guide: 'askProject' },
  { id: 'createAgent', goal: 'agents', guide: 'createAgent', action: true },
  { id: 'callAgent', goal: 'agents', guide: 'callAgent' },
  { id: 'approveAction', goal: 'agents' },
  { id: 'createSchedule', goal: 'automate', guide: 'createSchedule', action: true },
  { id: 'runSchedule', goal: 'automate', guide: 'runSchedule' },
];

export const COMPOSER = '[data-composer-shell]';
const tour = (name: string) => `[data-tour="${name}"]`;
const first = (name: string) => `${tour(name)} > :first-child`;
const chat: GuideSpec = { route: () => '/chat/', targets: [{ on: COMPOSER }] };
const openProject = (text: string): Target[] => [
  { on: first('project-list'), text },
  { on: tour('new-project'), text: 'createFirst' },
];

export const GUIDES: Partial<Record<GuideId, GuideSpec>> = {
  ask: chat,
  askConnector: chat,
  skill: chat,
  askCollection: chat,
  // Set up opens a panel with its own steps; its button is the next stop until the connector is made, and the tick ends it.
  connector: {
    route: (isAdmin) => `/workspace/connectors/${isAdmin ? 'team' : 'personal'}/`,
    targets: [{ on: tour('drawer-primary'), text: 'connectorPanel', click: true }, { on: first('connector-grid') }],
  },
  // A collection is made with + beside My collections; files go in from New inside one.
  collection: { route: () => '/knowledge-base/', targets: [{ on: tour('kb-add'), click: true, side: 'right' }] },
  upload: {
    route: () => '/knowledge-base/',
    targets: [
      { on: tour('kb-new'), click: true },
      { on: first('kb-private'), text: 'openCollection', side: 'right' },
      { on: tour('kb-add'), text: 'createCollectionFirst', side: 'right' },
    ],
  },
  createProject: {
    route: () => '/projects/',
    targets: [{ on: tour('project-form'), text: 'createProjectName', side: 'right' }, { on: tour('new-project') }],
  },
  instructions: {
    route: () => '/projects/',
    targets: [{ on: tour('project-side'), side: 'left' }, ...openProject('openProject')],
  },
  askProject: {
    route: () => '/projects/',
    targets: [{ on: COMPOSER }, ...openProject('openProjectAsk')],
  },
  createAgent: {
    route: () => '/agents/',
    targets: [{ on: tour('new-agent'), click: true }],
  },
  callAgent: {
    route: () => '/agents/',
    targets: [
      { on: first('agent-list'), click: true },
      { on: tour('new-agent'), text: 'createAgentFirst', click: true },
    ],
  },
  createSchedule: {
    route: () => '/workspace/schedules/',
    targets: [{ on: tour('new-schedule'), click: true }],
  },
  runSchedule: {
    route: () => '/workspace/schedules/',
    targets: [
      { on: tour('run-schedule'), click: true },
      { on: tour('new-schedule'), text: 'createScheduleFirst', click: true },
    ],
  },
};

/** The page a route is on, without the team or personal tail. */
export const pageOf = (route: string) => route.replace(/\/(team|personal)?\/?$/, '');

/**
 * Which goal each page is about: the card opens there. Chat is `quiet`: it does not open by itself on
 * arrival, so the person can get on with asking.
 */
export const GOAL_PAGES: ReadonlyArray<{
  path: string;
  goal: GoalId;
  step?: string;
  quiet?: boolean;
}> = [
  { path: '/chat', goal: 'answers', quiet: true },
  { path: '/workspace/connectors', goal: 'answers', step: 'connector' },
  { path: '/knowledge-base', goal: 'knowledge' },
  { path: '/projects', goal: 'projects' },
  { path: '/agents', goal: 'agents' },
  { path: '/workspace/schedules', goal: 'automate' },
];
