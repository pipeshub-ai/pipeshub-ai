import { conversationTitleFromQuery } from '../../../libs/utils/quoted-selection';
import type { AskedAgain } from '../ports/asked-again';
import type { TurnRowFields } from './execution';
import type { ScheduleSessionOrigin } from './schedules';
import type { AdmissionQuotaCaps } from './admission-quotas';
import { runPolicyFields } from './run-policy-fields';
import type { RunAttribution } from './principal';
import type { RunNotice } from './execution';
import type { Heads, ResolvedRunConfig } from '../../control-plane';
import { HarnessConflictError, HistoryMovedError } from './errors';
import { workerCommand } from './commands';
import type { MemoryPin, MemoryPins } from './memory';
import type { PinnedModelAccess } from './model-access';
import { canonicalSha256 } from '../contracts/canonical-json';
import { HarnessRun, RunInputSnapshot, RunProfile } from './execution';
import { HarnessMajor } from './rollout';
import type { SourcesGiven } from './sources-given';
import { joinLabels, type TurnLabel } from './turn-labels';
import { AgentRunDefinition, bindsDescriptors } from './agent-definition';
import type { PinnedEngineProfile } from './engine-profiles';
import type { ExecutorKind, RunVia } from './run-spec';
import { SESSION_ROLES_FEATURE, type RunAudience } from './session-audience';
import {
  admissionRequirements,
  ANSWERS_ONLY_HISTORY_FEATURE,
  CHOSEN_RECORDS_FEATURE,
  PINNED_HISTORY_FEATURE,
  MODEL_FALLBACK_FEATURE,
  pinsSystemAssistant,
} from './worker-compat';
import type { SessionImportSummary } from './session-import';
import type { LabelledTurn } from './turn-labels';
import type { RunTrigger } from './schedules';
import { admittedRunKind } from './run-kind';
import { priorityClassForRunKind, priorityFields } from './priority-class';
import type { SessionRepository } from './repository';
import { RUN_GATES_FEATURE, type RunGates } from './run-gates';
import { pinsEnvironment } from './agent-environment';
import type { AnsweredRun, AnsweredRunPin } from './answered-run';

/**
 * Where a run was started: the web app, or an external surface that gets
 * what its legacy route rendered (REPORT 8 audiences). A log and audience
 * label; it never grants anything.
 */
export type RunSurface = 'web' | 'slack' | 'mcp';

/**
 * A chat message's length bound, a new turn's and a steering message's alike:
 * the legacy chat routes' (`enterpriseSearchCreateBodySchema.query`).
 */
export const CHAT_QUERY_MAX_CHARS = 100_000;
export type ExternalSurface = Exclude<RunSurface, 'web'>;

export interface AdmitRunCommand {
  orgId: string;
  actorId: string;
  agentKey?: string;
  sessionId: string | null;
  idempotencyKey: string;
  payloadHash: string;
  runId: string;
  dispatchCommandId: string;
  absoluteDeadlineAt: number;
  input: RunInputSnapshot;
  /** Decided once at admission; the run keeps it for its whole life. */
  harnessMajor: HarnessMajor;
  /**
   * How long no worker may claim the new run (ms): its admitted-history check holds it until it passed
   * (`withAdmittedHistoryCheck`), then `releaseClaimHold` makes it due. Never stored with a queued next turn.
   */
  claimHoldMs?: number;
  /**
   * What the agent granted this actor at admission: the upper bound the claim
   * resolves the RunSpec from. Kept off the idempotency hash, so a replay
   * after the agent changed still replays.
   */
  agentDefinition?: AgentRunDefinition;
  /**
   * The engine profile resolved at admission (E4a): release defaults under the
   * org ceiling and the agent's narrowing. The claim pins it; a later change
   * to the ceiling reaches the next run, never this one.
   */
  engineProfile?: PinnedEngineProfile;
  /**
   * The model access resolved at admission (A1): the concrete model and the
   * account route an engine run pins. Absent for a loop run.
   */
  modelAccess?: PinnedModelAccess;
  /** How the actor reached the run (x.pipeshub `via`). */
  via: RunVia;
  /** Who the run acts as, who started it and on whose authority (OWD-2); absent on commands queued before it. */
  attribution?: RunAttribution;
  /** Where the run was started; the claim pins it as `x.pipeshub.surface` only when `runSurface`. */
  surface?: RunSurface;
  /**
   * A live worker reads `x.pipeshub.surface` (FU4): the run requires `run_surface`. Absent: the spec carries no
   * surface and the run shows no MCP sign-in card, as before the feature.
   */
  runSurface?: boolean;
  /**
   * A live worker reads `x.pipeshub.release` (C2.07): the run requires `release_pin` and its claim pins the
   * contract, catalog and policy it was admitted under, and an engine run its image digest. Absent: none pinned.
   */
  releasePin?: boolean;
  /**
   * A live worker reads `x.pipeshub.deliverable` (ADR-RUN-01 D1): the run requires `deliverable_pin` and its claim
   * pins what the run owes, resolved once from its request. Absent: the worker resolves it when it loads.
   */
  deliverablePin?: boolean;
  /**
   * G-48: a live worker moves a loop run whose model provider is down to an alternate route (`model_fallback`): the
   * run requires it and its claim pins the agent's other models as alternates. Absent: one route, as before.
   */
  modelFallback?: boolean;
  /**
   * A live worker reads `x.pipeshub.chosenRecordIds`, and the configured source gave this turn's conversation a set of
   * chosen records, or failed to (the spec then pins `chosenRecordsUnavailable`): the run requires `chosen_records` and
   * its claim pins the set or the marker. Absent: none, and no requirement.
   */
  chosenRecords?: boolean;
  /**
   * A live worker reads a card reply's option ids (`card_answers`): a regenerate asks its question again with the ids
   * it was saved with. Absent: they stay off its run's input, which then reads the reply's text.
   */
  cardAnswersRead?: boolean;
  /**
   * A card reply's option ids as sent, while no live worker reads them (`cardAnswersRead` absent): kept off the run's
   * input, and still checked against the cards so the saved message keeps the pick and its text says it.
   */
  withheldCardAnswers?: RunInputSnapshot['cardAnswers'];
  /**
   * Only join the session's active run (T2): with none, RUN_NOT_ACTIVE and
   * nothing written, so a client that meant to steer never starts a run.
   */
  steerOnly?: boolean;
  /**
   * Regenerate (UX3): the conversation's last answer, `messageId`, and its
   * question leave the conversation in the admission's transaction, and the
   * question is this run's input as stored. Refused `REGENERATE_NOT_LAST`
   * when it is not the last answer, `RUN_ACTIVE` while a run is active.
   */
  regenerate?: {
    messageId: string;
    /** A stored `/review`'s fresh expansion, made by the route (LC2FIX): asked in place of what its message keeps. */
    query?: string;
    /** The question as the actor may ask it again; absent, it is asked as stored and has to be the actor's own. */
    asked?: AskedAgain;
  };
  /**
   * The earlier turns the host chose for this run's model (`previousConversations` entries), in place of the ones
   * the session's history would give: the run carries exactly these, requires `pinned_history`, and its worker gives
   * the model nothing else of the session's journal. Such a turn is never steered into an active run or queued
   * behind one (`RUN_ACTIVE`). Kept off the idempotency hash, as a resend replays the turn it named.
   */
  pinnedHistory?: ReadonlyArray<Record<string, unknown>>;
  /**
   * With `pinnedHistory`: the harness made it (`SenderHistoryCheck`), as the sender can't open a source of an earlier
   * answer now. The run stays an ordinary turn of the chat to everyone but its model (`HarnessRun.historyWithheld`).
   */
  historyWithheld?: true;
  /** With `historyWithheld`: names what was left out (`SenderHistory.withheld.key`), and so the workspace the run works in. */
  withheldKey?: string;
  /** What the earlier answers the run's model is given used (`SenderHistory.given`), kept on the answer it writes. */
  sourcesGiven?: SourcesGiven;
  /** With `sourcesGiven`: the last message it was made from (`SenderHistory.through`). */
  sourcesGivenThrough?: number;
  /**
   * The records of those the actor could open as the turn started (`openedByAsker`), also for a `/run`, whose answer
   * keeps none, and what they bring to an agent with this question (`broughtWithQuestion`): journaled with the run
   * (`historyEvents`), for the files it makes.
   */
  historySources?: string[];
  /**
   * With `pinnedHistory`: the fields the host stores on the turn's question and answer rows, and what its own answer
   * fields are made from. The question's are written with it; the rest are kept with the run (`HarnessRun.turnRows`).
   */
  turnRows?: TurnRowFields;
  /**
   * The caller may read every attachment and record the input names (C-21):
   * checked by the admission service before a steering message is queued.
   */
  referencesAuthorized?: boolean;
  /**
   * `inline`: the admitting process claims it; no dispatch until `T_CLAIM_MS`
   * passes unclaimed. Absent: dispatched at once.
   */
  profile?: RunProfile;
  /**
   * The actor is a collaborator of the session (SS2), as admission read it:
   * the store binds the session through the actor's share, checked again in
   * its own transaction. Absent: the actor must own the session.
   */
  asCollaborator?: boolean;
  /**
   * The next run this admission drains (SS2): with an active run in the
   * session it is refused `RUN_ACTIVE`, never queued again or joined.
   */
  nextRunId?: string;
  /**
   * Other participants' runs of the session whose label passed for the actor
   * (P2.5a), decided by the admission service with the actor's own credential
   * just before the store; pinned with the audience. Absent: none passed.
   */
  visibleRuns?: string[];
  /** Notices journaled with run.admitted (CTL-5b, `x.pipeshub.run.notice`). */
  notices?: RunNotice[];
  /**
   * The schedule firing this run is (P8a): kept on the run, store-only; the
   * claim pins `runKind: scheduled` and the firing's budget from it.
   */
  trigger?: RunTrigger;
  /**
   * The memories the actor may be given and the scopes the run may propose
   * to (P7.3), decided with the actor's own credential just before the
   * store, as one pin per audience; the store pins the one for the context
   * it reads. Absent: memory off.
   */
  memory?: MemoryPins;
  /**
   * An agent loop run admitted while the deployment proved a code sandbox
   * (P5.11): it requires `agent_code`, and its claim pins `agent-code` if
   * the capabilities it pins still prove one.
   */
  agentCode?: boolean;
  /**
   * CTL-6: an engine agent's turn runs on the loop and keeps `engineProfile` as its engine authority, which the
   * loop's `code_task` child narrows. The run requires `code_task_tool`; the claim pins it as `x.pipeshub.codeTask`.
   */
  codeTask?: boolean;
  /**
   * DEEPROUTE: the org turned off handing long work to the engine on its own; kept on the run and pinned as
   * `x.pipeshub.codeTask.autoRoute: false`. Absent: on. Only with `codeTask`.
   */
  codeTaskAutoRoute?: false;
  /**
   * GIT-FLOW (WP-26): the chat's GitHub repository, on a run that hands work to an engine; kept on the run and
   * pinned as `x.pipeshub.repository` (an engine run's and a code_task parent's, which its child inherits).
   */
  repository?: SessionRepository;
  /**
   * G-03..G-05: the run gates the turn asked for; kept on the run and pinned as `RunSpec.gates`. The run requires
   * `run_gates`, and so does every later run of its session (they fold what the gates journal).
   */
  gates?: RunGates;
  /**
   * WP-64: the run whose question this turn answers; its gates are already in `gates`. Kept on the run, store-only:
   * the claim narrows the run's budget to the cap it carries on, and a later answer to this run carries it again.
   */
  answered?: AnsweredRunPin;
  /**
   * The run's pin (CPD-5, `CONTROL_PLANE_PIN=on`): written on the run in this
   * admission's transaction, which first checks the pin is still current
   * (`PinStale` otherwise). The legacy pinned fields are derived from it at
   * claim. Absent: today's resolution.
   */
  resolved?: ResolvedRunConfig;
  /**
   * C4.10 `quotas.*`: the org's caps on its active runs, read before the
   * transaction (from the pin when there is one); absent: the release's.
   */
  quotaCaps?: AdmissionQuotaCaps;
  /**
   * The org head and the deployment's revision the pin was resolved at
   * (CPD-10). Beside the pin, not in it: a worker of the release before
   * refuses a pin member it does not know.
   */
  resolvedAt?: Heads;
  /**
   * A live worker reads the pin (CPD-6): the run requires `resolved_config`
   * and its claim carries `x.pipeshub.resolved`. Absent: the pin stays on the
   * run and the worker reads the spec's legacy fields, as before the feature.
   */
  resolvedConfig?: boolean;
}

/**
 * The org head or the deployment's revision moved between the pin and the
 * admission's transaction (02-lld §6.3, `CP_STALE`): nothing was written;
 * admission re-pins once on a refreshed snapshot.
 */
export class PinStale extends Error {
  readonly code = 'CP_STALE';

  constructor() {
    super('The control plane changed while the run was admitted');
    this.name = 'PinStale';
  }
}

/**
 * A pin is admissible only at the revisions it was resolved at: the org's
 * head, which every control-plane write of the org moves, and the
 * deployment's, which a write to a document all orgs read moves (an AI-model
 * save). One that does not say where it was resolved is not admissible.
 */
export function assertPinCurrent(
  command: Pick<AdmitRunCommand, 'resolved' | 'resolvedAt'>,
  heads: Heads,
): void {
  if (command.resolved === undefined) return;
  const at = command.resolvedAt;
  if (
    at?.org !== heads.org ||
    at.deployment !== heads.deployment ||
    command.resolved.headRevision !== heads.org
  ) {
    throw new PinStale();
  }
}

/** A message queued behind someone else's running task (SS2 `next_run`). */
export interface QueuedNextRun {
  id: string;
  /** The run it becomes, admitted as its sender when the active run ends. */
  runId: string;
  /** 1 for the first in line. */
  position: number;
}

export type AdmissionIdentity = Pick<
  AdmitRunCommand,
  'orgId' | 'actorId' | 'agentKey' | 'sessionId' | 'idempotencyKey'
>;

/** The receipt key an idempotent retry of the same submission maps to. */
export const admissionScopeKey = (command: AdmissionIdentity): string =>
  canonicalSha256([
    command.orgId,
    command.actorId,
    command.agentKey ?? 'plain-chat',
    command.sessionId ?? 'new-session',
    command.idempotencyKey,
  ]);

/** The title a conversation a turn starts is stored with: its first message, cut to 100 characters. */
export const durableSessionTitle = (
  command: Pick<AdmitRunCommand, 'input' | 'trigger'>,
): string =>
  // A schedule's run is titled with the schedule, as its classic turn is; a person's chat with its first ask.
  command.trigger?.scheduleName?.slice(0, 100) ||
  conversationTitleFromQuery(command.input.query);

/** The schedule a scheduled run's new conversation records as its origin (ADR-SCH-02 D3); none for a person's chat. */
export const durableSessionOrigin = (
  command: Pick<AdmitRunCommand, 'trigger'>,
): ScheduleSessionOrigin | undefined =>
  command.trigger === undefined
    ? undefined
    : {
        kind: 'schedule',
        scheduleId: command.trigger.scheduleId,
        firingId: command.trigger.firingId,
        scheduleName: command.trigger.scheduleName ?? '',
      };

export interface RunAdmissionResult {
  sessionId: string;
  userMessageKey: string;
  run: HarnessRun;
  firstEventSeq: number;
  lastEventSeq: number;
  created: boolean;
  /**
   * The message joined the session's active run (steering, T2) instead of
   * starting one: `run` is that run, `messageSeq` names the message in it.
   */
  queued?: { messageSeq: number };
  /** History the admission imported before the run (`session.imported`, T3). */
  imported?: SessionImportSummary;
  /**
   * The conversation this admission created, as stored: its creator's turn
   * streams without reading it back (WP88-FU-4). Never replayed: a replay
   * reads what is stored now.
   */
  createdSession?: { title: string };
  /**
   * The message waits for the session's active run, whose actor is someone
   * else, to end (SS2): `run` is that run, with no input.
   */
  nextRun?: QueuedNextRun;
}

export interface RunAdmissionStore {
  admit(command: AdmitRunCommand, now: number): Promise<RunAdmissionResult>;
  /**
   * The stored admission for this submission, or null. Lets a retry replay an
   * admitted run even after the rollout stopped admitting new ones; a
   * different payload under the same key is an idempotency conflict.
   */
  findAdmission(
    command: AdmissionIdentity & Pick<AdmitRunCommand, 'payloadHash'>,
  ): Promise<RunAdmissionResult | null>;
  /**
   * Makes a run admitted with `claimHoldMs` due now and tells the workers (a dispatched run), while it is still the
   * queued run its admission left (`run.revision`); false when it is not. A store without it takes no hold.
   */
  releaseClaimHold?(run: HarnessRun): Promise<boolean>;
  /**
   * The session's finished root runs someone other than `actorId` started
   * that carry a complete label (P2.5a), newest first, at most
   * `MAX_VISIBLE_RUNS`: what admission checks before the actor's run may see
   * them. Empty for a session the store does not hold. A store without it
   * lists none: every foreign turn stays a stub.
   */
  labelledTurns?(
    orgId: string,
    sessionId: string,
    actorId: string,
  ): Promise<LabelledTurn[]>;
  /**
   * The ids of the runs `labelledTurns` lists, further back: at most `limit`, newest first. Their answers say what the
   * later ones were made with. A store without it lists none, and every foreign turn stays a stub.
   */
  labelledRunIds?(
    orgId: string,
    sessionId: string,
    actorId: string,
    limit: number,
  ): Promise<string[]>;
  /**
   * Whether the chat holds what no run of its own made: a message copied from another chat, one that stands for another
   * person's turn, or an answer that names no run of this chat (one written before durable runs, or moved here). What
   * such an answer was made with is not known here, nor what a later one took from it. A store without it says nothing
   * of that, and every foreign turn stays a stub.
   */
  holdsOtherAnswers?(orgId: string, sessionId: string): Promise<boolean>;
  /**
   * WP-64: the root run of the session a turn answers, or null. With `runId` (the inbox names it): that run, if it is a
   * root run of this org's session. Without: the session's newest root run, if it ended asking the person
   * (`needs_input`). Its gates and its own spending cap, as the answer is held to them.
   */
  answeredRun(
    orgId: string,
    sessionId: string,
    runId?: string,
  ): Promise<AnsweredRun | null>;
}

/** Regenerate (UX3) named something other than the conversation's last answer. */
export const notLastAnswer = (): HarnessConflictError =>
  new HarnessConflictError(
    'REGENERATE_NOT_LAST',
    'Only the conversation’s last answer can be regenerated',
  );

/**
 * How an admitted run executes (R3 WP-10): on an engine exactly when admission
 * resolved an engine profile for it. The claim pins the same answer through
 * `profileExecutor`; both stores ask here for the run's requirements.
 */
export const executorKindOf = (
  command: Pick<AdmitRunCommand, 'engineProfile' | 'codeTask'>,
): ExecutorKind =>
  command.engineProfile === undefined || command.codeTask === true
    ? 'loop'
    : 'engine';

/** What only a store knows when it writes a root run. */
export interface RootRunPlacement {
  sessionId: string;
  userMessageKey: string;
  /** The idempotency key as the store keys it (`RunKeyDigest`). */
  idempotencyKey: string;
  absoluteDeadlineAt: number;
  /** The admitted input; it carries the history the store read only when no store keeps it by reference. */
  input: RunInputSnapshot;
  now: number;
}

/**
 * The root run an admission writes, queued and unclaimed (R3 WP-10, D13): one
 * construction for both stores, so the contract suite holds them to one shape.
 */
export function rootRunDocument(
  command: AdmitRunCommand,
  placement: RootRunPlacement,
): HarnessRun {
  return {
    runId: command.runId,
    orgId: command.orgId,
    sessionId: placement.sessionId,
    actorId: command.actorId,
    ...(command.agentKey !== undefined ? { agentKey: command.agentKey } : {}),
    ...(command.agentKey !== undefined &&
    command.agentDefinition?.agentKey === command.agentKey
      ? { agentVersion: command.agentDefinition.definitionVersion }
      : {}),
    ...(command.attribution !== undefined
      ? { attribution: { ...command.attribution } }
      : {}),
    userMessageKey: placement.userMessageKey,
    idempotencyKey: placement.idempotencyKey,
    payloadHash: command.payloadHash,
    harnessMajor: command.harnessMajor,
    profile: command.profile ?? 'dispatched',
    status: 'queued',
    outcome: null,
    ...priorityFields(
      priorityClassForRunKind(
        admittedRunKind(
          { input: placement.input },
          command.trigger !== undefined,
        ),
      ),
    ),
    revision: 0,
    fence: 0,
    attemptId: null,
    workerId: null,
    leaseExpiresAt: null,
    absoluteDeadlineAt: placement.absoluteDeadlineAt,
    checkpoint: null,
    attempts: 0,
    notBefore: placement.now + Math.max(0, command.claimHoldMs ?? 0),
    ...(command.gates !== undefined
      ? { gates: structuredClone(command.gates) }
      : {}),
    ...runPolicyFields(command.resolved),
    ...(command.pinnedHistory !== undefined && command.historyWithheld === true
      ? {
          historyWithheld: true as const,
          ...(command.withheldKey !== undefined
            ? { withheldKey: command.withheldKey }
            : {}),
        }
      : {}),
    ...(command.sourcesGiven !== undefined
      ? { sourcesGiven: structuredClone(command.sourcesGiven) }
      : {}),
    checkpointRef: null,
    input:
      placement.input.command !== undefined
        ? {
            ...placement.input,
            command: workerCommand(placement.input.command),
          }
        : placement.input,
    createdAt: placement.now,
    updatedAt: placement.now,
  };
}

/**
 * What every later run of the session must fold because of this one: its sessionRole (SS1), and what its gates
 * journal (G-03..G-05: `tool.outcome.shadow`, a plan's `tool.denied.toolId`, `verification.recorded`).
 */
export const sessionJournalFeatures = (
  run: Pick<HarnessRun, 'sessionRole'>,
  command: Pick<AdmitRunCommand, 'gates'>,
): string[] => [
  ...(run.sessionRole !== undefined ? [SESSION_ROLES_FEATURE] : []),
  ...(command.gates !== undefined ? [RUN_GATES_FEATURE] : []),
];

/**
 * What a worker must support to take a root run (RU-2), from the run, its
 * session's journal features and what admission decided; harness major 1 runs
 * record none.
 */
export function rootRunRequirements(
  run: HarnessRun,
  command: AdmitRunCommand,
  sessionFeatures: readonly string[],
  audience: Pick<RunAudience, 'visibleRuns'> | null,
  memory: MemoryPin | null,
): HarnessRun['requires'] {
  if (run.harnessMajor !== 2) return undefined;
  const requires = admissionRequirements(
    run,
    sessionFeatures,
    executorKindOf(command),
    audience,
    memory,
    command.agentCode === true,
    bindsDescriptors(command.agentDefinition ?? null),
    command.resolved !== undefined && command.resolvedConfig === true,
    pinsSystemAssistant(command.agentDefinition ?? null),
    command.codeTask === true,
    command.agentDefinition ?? null,
    command.runSurface === true,
    command.releasePin === true,
    command.gates !== undefined,
    command.deliverablePin === true,
    pinsEnvironment(
      command.agentDefinition?.environment,
      executorKindOf(command) === 'engine' || command.codeTask === true,
    ),
  );
  // G-48: only this run's spec pins alternates: not a session feature.
  // The same for the chosen records: only this run's spec carries them, and its child runs inherit them from it.
  const extra = [
    ...(command.modelFallback === true ? [MODEL_FALLBACK_FEATURE] : []),
    ...(command.chosenRecords === true ? [CHOSEN_RECORDS_FEATURE] : []),
  ];
  return extra.length > 0
    ? { ...requires, features: [...requires.features, ...extra].sort() }
    : requires;
}

/**
 * `requires` of a run admitted in a chat others read as the turn starts: its model gets the earlier answers' text only
 * (`answers_only_history`). Decided per run, not a session feature: a turn after the chat stops being read by others
 * is given its earlier turns whole again.
 */
export function withAnswersOnlyHistory(
  requires: HarnessRun['requires'],
  readByOthers: boolean,
): HarnessRun['requires'] {
  if (requires === undefined || !readByOthers) return requires;
  return {
    ...requires,
    features: [...requires.features, ANSWERS_ONLY_HISTORY_FEATURE].sort(),
  };
}

/**
 * `requires` of a run whose host pinned its earlier turns (`AdmitRunCommand.pinnedHistory`): the worker gives its model
 * exactly those and the run's own turn (`pinned_history`), never the session's journal; the earlier answers' text only
 * (`answers_only_history`) is then not asked for, the host having shaped the turns itself. Decided per run.
 */
export function withPinnedHistory(
  requires: HarnessRun['requires'],
  pinned: boolean,
): HarnessRun['requires'] {
  if (requires === undefined || !pinned) return requires;
  return {
    ...requires,
    features: [
      ...requires.features.filter(
        (feature) => feature !== ANSWERS_ONLY_HISTORY_FEATURE,
      ),
      PINNED_HISTORY_FEATURE,
    ].sort(),
  };
}

/** Whether the run's host pinned its earlier turns (`pinned_history`): its model saw those and its own turn only. */
export const pinsHistory = (run: Pick<HarnessRun, 'requires'>): boolean =>
  (run.requires?.features ?? []).includes(PINNED_HISTORY_FEATURE);

/** A run whose host made it its asker's alone (a group chat's); one that only leaves out withheld answers is not. */
export const pinnedByHost = (
  run: Pick<HarnessRun, 'requires' | 'historyWithheld'>,
): boolean => pinsHistory(run) && run.historyWithheld !== true;

/**
 * Whether a turn with pinned earlier turns can't go to the session's active run: the model of a run that already has
 * the session's earlier turns would answer it from them. A turn that only leaves out withheld answers may join its
 * sender's own run that leaves out the same ones, or wait behind another person's (its history is decided again then).
 */
export const pinnedTurnConflicts = (
  active: Pick<
    HarnessRun,
    'actorId' | 'requires' | 'historyWithheld' | 'withheldKey'
  >,
  command: Pick<
    AdmitRunCommand,
    'actorId' | 'pinnedHistory' | 'historyWithheld' | 'withheldKey'
  >,
): boolean =>
  command.pinnedHistory !== undefined &&
  (command.historyWithheld !== true ||
    (active.actorId === command.actorId &&
      !(
        pinsHistory(active) &&
        active.historyWithheld === true &&
        active.withheldKey === command.withheldKey
      )));

/**
 * What the run of `command` was given. An answer can be written between the check of the chat's history and the
 * admission that reads it (the run before it ends): nobody checked that one for the turn's sender, so the admission is
 * refused with nothing written, and the history is checked again. A run with pinned turns is given exactly those,
 * whatever the store read.
 */
export const sourcesGivenAsRead = (
  command: Pick<
    AdmitRunCommand,
    'sourcesGiven' | 'sourcesGivenThrough' | 'pinnedHistory'
  >,
  read: ReadonlyArray<{ seq: number }>,
): SourcesGiven | undefined => {
  const { sourcesGiven, sourcesGivenThrough: through, pinnedHistory } = command;
  if (
    through !== undefined &&
    pinnedHistory === undefined &&
    read.some(({ seq }) => seq > through)
  )
    throw new HistoryMovedError();
  return sourcesGiven;
};

/** A command to queue as a next turn, without what the harness found of its history: it is checked again at its start. */
export const withoutWithheldHistory = (
  command: AdmitRunCommand,
): AdmitRunCommand => {
  const {
    sourcesGiven: _given,
    sourcesGivenThrough: _through,
    historySources: _sources,
    ...own
  } = command;
  if (own.historyWithheld !== true) return own;
  const {
    pinnedHistory: _history,
    historyWithheld: _flag,
    withheldKey: _key,
    ...kept
  } = own;
  return kept;
};

/**
 * A run's stored label as anything but its host reads it: a later run's history join, a memory it wrote. A pinned
 * run's label counts its own work only, not the turns its host pinned, yet its answer and what it remembers can carry
 * them: it reads as unknown, never as complete.
 */
export const earlierRunLabel = (
  run: Pick<HarnessRun, 'requires'> | { requires?: unknown },
  label: TurnLabel | null,
): TurnLabel | null =>
  pinsHistory(run as Pick<HarnessRun, 'requires'>)
    ? joinLabels([label, null])
    : label;
