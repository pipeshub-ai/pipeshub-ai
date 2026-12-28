import { shownTitle } from '../../../libs/utils/quoted-selection';
import { performance } from 'perf_hooks';
import { mapWithConcurrency } from '../../../libs/utils/concurrency.util';
import {
  CopyUncheckedError,
  HarnessConflictError,
  HarnessNotFoundError,
  HarnessUnavailableError,
} from '../domain/errors';
import { TERMINAL_RUN_STATUSES } from '../domain/execution';
import { withToldAction } from '../domain/started-actions';
import {
  ForkCitationLink,
  ForkCounts,
  ForkedMessage,
  ForkKey,
  ForkOutcome,
  ForkResult,
  answerOfChecked,
  answersToOthers,
  foreignAnswers,
  foreignEarlier,
  ForkSourceMessage,
  forkTranscript,
  indexesOf,
  SESSION_FORK_ARTIFACT_PAGE,
  SESSION_FORK_MAX_MESSAGES,
} from '../domain/session-forks';
import { SessionRole, sessionRoleOf } from '../domain/session-roles';
import { parseSourcesGiven } from '../domain/sources-given';
import { WorkspaceError } from '../domain/workspace';
import { JournalStore } from '../ports/journal-store';
import { SessionRunLookup } from '../ports/session-erasure';
import {
  ArtifactCopier,
  ForkAlreadyCommittedError,
  SessionForkStore,
  ShownAnswers,
  SourcesForCopier,
} from '../ports/session-forks';
import { SessionParticipantRecorder } from '../ports/session-participants';
import {
  ArtifactCopyRef,
  artifactVersionKey,
  MarkerArtifactRef,
  markerArtifactRefs,
  NEUTRAL_FILE_NAME,
  rewriteArtifactMarkers,
} from '../projection/artifact-access';
import { checkedSources } from '../projection/citation-source';
import {
  elapsedMs,
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';
import {
  CheckUnavailable,
  CitationViewer,
  NEVER_SETTLED,
  SharedCitationService,
} from './shared-citations';
import type { SessionWorkspaceService } from './session-workspace-service';
import { SharedArtifactService } from './shared-artifacts';
import { WorkspaceObjectResealer } from './workspace-object-resealer';
import { type ActionJournal, actionToldToCopy } from './started-actions';
import { WorkspaceService } from './workspace-service';

/** Runs of a source asked at once whether they ran an action. */
const RUNS_ASKED = 8;

export interface ForkRequest {
  orgId: string;
  /** The source session. */
  sessionId: string;
  /** The verified caller; never a body field. */
  actorId: string;
  agentKey?: string;
  requestKey: string;
  /**
   * Every other participant's turn is a stub, whatever its label: a group chat's reader rules (who joined when, what
   * was shared with whom) are its edition's, which no label carries.
   */
  stubOthers?: boolean;
  /** The caller's own credential, for the checks of their own turns. */
  authorization?: string;
  requestId?: string;
}

export interface SessionForkServiceOptions<Tx> {
  store: SessionForkStore<Tx>;
  runs: SessionRunLookup;
  journal: Pick<JournalStore<Tx>, 'lastSeq'>;
  /** Says whether a copied answer ran an action. Absent: an answer that names a run tells that nobody could say. */
  actions?: ActionJournal<Tx>;
  recorder: SessionParticipantRecorder<Tx>;
  citations: SharedCitationService;
  /**
   * What the chat's page shows the forker. Absent: only the label decides another participant's turn, and the forker's
   * answers to other people's questions stay behind.
   */
  shown?: ShownAnswers;
  /** The sources another participant's copied turns were asked with, as the forker may see them. */
  sources: SourcesForCopier;
  artifacts: SharedArtifactService;
  /** Absent: a fork with artifacts to copy is refused (503). */
  copier: ArtifactCopier | null;
  /** Absent: an owner's fork is refused (503): their workspace would be left behind. */
  workspaces: {
    service: Pick<WorkspaceService, 'forkSession'>;
    objects: WorkspaceObjectResealer;
    /** The source's files its owner is shown: none a hidden answer's run wrote. */
    shown: SessionWorkspaceService['shownFiles'];
  } | null;
  transaction: <T>(work: (tx: Tx) => Promise<T>) => Promise<T>;
  newSessionId: () => string;
  logger?: HarnessLogger;
  now?: () => number;
}

/**
 * "Continue privately" (SS3): a participant copies a shared session into a
 * new one of their own. Their own turns as they see them (an owner's
 * unchecked, anyone else's citations and artifacts re-checked with their
 * credential), but an answer of theirs to someone else's question only if the
 * chat's page shows it to them; another participant's turn whose label passes
 * for them (P2.5a, checked with their credential whoever owns the session) and
 * which the page shows them (a label names only its run's own work), every
 * other participant's turn a stub; citations, artifacts
 * and workspace objects copied, never shared; one transaction commits the
 * conversation and `session.forked` on both streams.
 */
export class SessionForkService<Tx> {
  private readonly logger: HarnessLogger;
  private readonly now: () => number;

  constructor(private readonly options: SessionForkServiceOptions<Tx>) {
    this.logger = options.logger ?? silentHarnessLogger;
    this.now = options.now ?? Date.now;
  }

  async fork(request: ForkRequest): Promise<ForkOutcome> {
    const started = performance.now();
    const { store } = this.options;
    const source = await store.source({
      orgId: request.orgId,
      sessionId: request.sessionId,
      actorId: request.actorId,
      ...(request.agentKey !== undefined ? { agentKey: request.agentKey } : {}),
    });
    const role =
      source === null
        ? null
        : sessionRoleOf(source.participants, request.actorId);
    if (source === null || role === null) {
      throw this.refused(request, 'not_found', new HarnessNotFoundError());
    }
    const key: ForkKey = {
      orgId: request.orgId,
      sourceSessionId: request.sessionId,
      actorId: request.actorId,
      requestKey: request.requestKey,
    };
    const done = await store.find(key);
    if (done?.result) return this.replayed(request, done.result, started);
    // A copy is for good: neither a stub nor the answer is written for one that could not be checked.
    const notNow = (): HarnessUnavailableError =>
      this.refused(request, 'unavailable', new CopyUncheckedError());
    if (source.unchecked === true) throw notNow();
    await this.assertNoActiveRun(request);
    if (source.messages.length > SESSION_FORK_MAX_MESSAGES) {
      throw this.refused(
        request,
        'too_long',
        new HarnessConflictError(
          'SESSION_HISTORY_TOO_LARGE',
          'This conversation is too long to copy',
        ),
      );
    }
    // The page's own decision, never a second one: it knows what a turn was given by the turns before it.
    const page = await this.options.shown?.({
      orgId: request.orgId,
      sessionId: request.sessionId,
      actorId: request.actorId,
    });
    const shown = page && indexesOf(source.messages, page.shown);
    const unconfirmed = page && indexesOf(source.messages, page.unconfirmed);
    const foreign =
      request.stubOthers === true
        ? []
        : foreignAnswers(
            source.messages,
            request.actorId,
            source.participants.ownerId,
          );
    const foreignReplies =
      request.stubOthers === true
        ? []
        : foreignEarlier(
            source.messages,
            request.actorId,
            source.participants.ownerId,
          );
    // One that trying again would not settle is a stub: its label is not whole, or it was given more than it can list.
    const mayStillShow = (id: string): boolean =>
      unconfirmed?.has(id) === true &&
      parseSourcesGiven(source.messages[Number(id)]?.fields.sourcesGiven)
        ?.tooMany !== true;
    const answersOfOthers = answersToOthers(
      source.messages,
      request.actorId,
      source.participants.ownerId,
    );
    if (
      answersOfOthers.some(mayStillShow) ||
      foreign.some(
        ({ id, label }) => label?.complete === true && mayStillShow(id),
      )
    )
      throw notNow();
    const unchecked = (reason: string): void => {
      if (!NEVER_SETTLED.has(reason)) throw notNow();
    };
    const forker: CitationViewer = {
      authorization: request.authorization,
      orgId: request.orgId,
      userId: request.actorId,
      sessionId: request.sessionId,
      ...(request.requestId !== undefined
        ? { requestId: request.requestId }
        : {}),
      surface: 'conversation',
    };
    // Another participant's turn is copied only when the page shows it and its label passes for the
    // forker, decided now with the forker's own credential (P2.5a).
    const passing = await this.options.citations.passingAnswers(
      forker,
      [...foreign, ...foreignReplies].filter(
        ({ id }) => shown?.has(answerOfChecked(id)) ?? true,
      ),
      unchecked,
    );
    const transcript = forkTranscript(
      await this.tellingActions(request.orgId, source.messages),
      request.actorId,
      source.participants.ownerId,
      passing,
      shown,
      source.agentKey,
    );
    const viewer: CitationViewer | null = role === 'owner' ? null : forker;
    const own = transcript.filter(
      (message) => !message.foreignTurn && message.passed !== true,
    );
    const passed = transcript.filter((message) => message.passed === true);
    const shownOwn = await this.citationCheck(viewer, own, unchecked);
    const shownPassed = await this.citationCheck(forker, passed, unchecked);
    const unnamed = new Set<string>();
    const wanted = [
      ...(await this.shownArtifacts(viewer, refsOf(own), unnamed, unchecked)),
      ...(await this.shownArtifacts(
        forker,
        refsOf(passed),
        unnamed,
        unchecked,
      )),
    ];
    const withSources = await this.options.sources(
      { userId: request.actorId, orgId: request.orgId },
      passed,
    );
    const copyOf = new Map(passed.map((m, i) => [m, withSources[i]]));
    // Every check is made: only now is anything written.
    const record = await store.begin(
      key,
      this.options.newSessionId(),
      this.now(),
    );
    if (record.result) return this.replayed(request, record.result, started);
    const forkSessionId = record.forkSessionId;
    const copies = await this.copyArtifacts(
      request,
      forkSessionId,
      dedupe(wanted),
      unnamed,
    );
    const refs = dedupe([...refsOf(own), ...refsOf(passed)]);
    const files = await this.forkWorkspace(
      request,
      role,
      forkSessionId,
      source.takenOver === true,
    );

    let citations = 0;
    let citationsHidden = 0;
    const messages: ForkedMessage[] = transcript.map((original) => {
      if (original.foreignTurn) return original;
      const message = copyOf.get(original) ?? original;
      const kept =
        message.hidden === true
          ? message.citations
          : message.citations.filter(
              message.passed === true ? shownPassed : shownOwn,
            );
      citations += kept.length;
      citationsHidden += message.citations.length - kept.length;
      return {
        ...message,
        content: rewriteArtifactMarkers(message.content, copies),
        ...(message.earlier !== undefined && {
          earlier: message.earlier.map((part) => ({
            ...part,
            content: rewriteArtifactMarkers(part.content, copies),
          })),
        }),
        citations: kept,
      };
    });
    const counts: ForkCounts = {
      messages: own.length + passed.length,
      stubs: transcript.length - own.length - passed.length,
      citations,
      citationsHidden,
      artifacts: copies.size,
      artifactsHidden: refs.length - copies.size,
      files,
    };
    let result: ForkResult;
    try {
      result = await this.options.transaction(async (tx) => {
        const atSeq =
          (
            await this.options.journal.lastSeq(
              request.orgId,
              [request.sessionId],
              tx,
            )
          )[request.sessionId] ?? 0;
        const committed: ForkResult = {
          sessionId: forkSessionId,
          fromSessionId: request.sessionId,
          atSeq,
          role,
          counts,
        };
        await store.commit(
          {
            key,
            forkSessionId,
            source: {
              sessionType: source.sessionType,
              agentKey: source.agentKey,
              // The copy sits next to its source in Recents, where one title twice reads as one chat listed twice.
              title: source.title
                ? `${shownTitle(source.title)} (copy)`
                : source.title,
              modelInfo: source.modelInfo,
              durable: source.durable,
            },
            messages,
            result: committed,
            now: this.now(),
          },
          tx,
        );
        await this.options.recorder.forked(
          request.orgId,
          forkSessionId,
          { actorId: request.actorId, fromSessionId: request.sessionId, atSeq },
          tx,
        );
        return committed;
      });
    } catch (error) {
      if (error instanceof ForkAlreadyCommittedError) {
        const winner = await store.find(key);
        if (winner?.result)
          return this.replayed(request, winner.result, started);
      }
      throw error;
    }
    this.logger.info(
      'session.fork_completed',
      harnessLogMeta('session.fork_completed', {
        orgId: request.orgId,
        sessionId: request.sessionId,
        forkSessionId,
        actorId: request.actorId,
        requestId: request.requestId,
        role,
        atSeq: result.atSeq,
        replayed: false,
        ...counts,
        ms: elapsedMs(started),
      }),
    );
    return { ...result, replayed: false };
  }

  /** The source's messages, each answer with what its copy has to tell of an action it ran. */
  private tellingActions(
    orgId: string,
    messages: readonly ForkSourceMessage[],
  ): Promise<ForkSourceMessage[]> {
    return mapWithConcurrency(messages, RUNS_ASKED, async (message) =>
      message.stored === undefined
        ? message
        : {
            ...message,
            fields: withToldAction(
              message.fields,
              await actionToldToCopy(
                this.options.actions,
                orgId,
                message.stored,
              ),
            ),
          },
    );
  }

  private async assertNoActiveRun(request: ForkRequest): Promise<void> {
    const runs = await this.options.runs.runsOf(
      request.orgId,
      request.sessionId,
    );
    if (runs.some((run) => !TERMINAL_RUN_STATUSES.has(run.status))) {
      throw this.refused(
        request,
        'run_active',
        new HarnessConflictError(
          'RUN_ACTIVE',
          'A task is running in this conversation; continue privately once it ends',
        ),
      );
    }
  }

  /** Which of the own turns' citations the fork keeps: all of an owner's, the readable ones otherwise. */
  private async citationCheck(
    viewer: CitationViewer | null,
    own: readonly ForkedMessage[],
    unavailable: CheckUnavailable,
  ): Promise<(citation: ForkCitationLink) => boolean> {
    if (viewer === null) return () => true;
    const data = own.flatMap((message) =>
      message.citations.map((citation) => citation.data),
    );
    if (data.length === 0) return () => false;
    const access = await this.options.citations.decide(
      viewer,
      checkedSources(data),
      unavailable,
    );
    return (citation) => access.shows(citation.data);
  }

  /**
   * The artifacts the fork copies: all of an owner's, else those the viewer can open at their version. Into `unnamed`
   * go those whose first version is closed to them: a file is named with it, as the copy's own record is.
   */
  private async shownArtifacts(
    viewer: CitationViewer | null,
    refs: readonly MarkerArtifactRef[],
    unnamed: Set<string>,
    unavailable: CheckUnavailable,
  ): Promise<readonly MarkerArtifactRef[]> {
    if (viewer === null || refs.length === 0) return refs;
    const access = await this.options.artifacts.decide(
      viewer,
      refs.map((ref) => ref.artifactId),
      unavailable,
    );
    const open = refs.filter((ref) =>
      access.shows(ref.artifactId, ref.version),
    );
    for (const { artifactId } of open)
      if (!access.shows(artifactId, 1)) unnamed.add(artifactId);
    return open;
  }

  private async copyArtifacts(
    request: ForkRequest,
    forkSessionId: string,
    wanted: readonly MarkerArtifactRef[],
    unnamed: ReadonlySet<string>,
  ): Promise<Map<string, ArtifactCopyRef>> {
    const copies = new Map<string, ArtifactCopyRef>();
    if (wanted.length === 0) return copies;
    const copier = this.options.copier;
    if (copier === null) {
      throw this.refused(
        request,
        'unavailable',
        new HarnessUnavailableError('Artifacts cannot be copied right now'),
      );
    }
    for (let at = 0; at < wanted.length; at += SESSION_FORK_ARTIFACT_PAGE) {
      const outcomes = await copier.copy({
        orgId: request.orgId,
        fromConversationId: request.sessionId,
        toConversationId: forkSessionId,
        actorId: request.actorId,
        artifacts: wanted.slice(at, at + SESSION_FORK_ARTIFACT_PAGE),
      });
      for (const outcome of outcomes) {
        if (outcome.copy !== null) {
          copies.set(artifactVersionKey(outcome), {
            ...outcome.copy,
            ...(unnamed.has(outcome.artifactId) && { name: NEUTRAL_FILE_NAME }),
          });
        }
      }
    }
    return copies;
  }

  /**
   * The owner's files under the fork's key; nobody else sees the source workspace (U3, v1). A chat that was somebody
   * else's first (`takenOver`): the session's workspace holds that person's files, the owner's are in their own.
   */
  private async forkWorkspace(
    request: ForkRequest,
    role: SessionRole,
    forkSessionId: string,
    takenOver: boolean,
  ): Promise<number> {
    if (role !== 'owner') return 0;
    const workspaces = this.options.workspaces;
    if (workspaces === null) {
      throw this.refused(
        request,
        'unavailable',
        new HarnessUnavailableError('The workspace cannot be copied right now'),
      );
    }
    // In a chat that was somebody else's first, its owner's files are their own runs'.
    const own = takenOver ? { own: request.actorId } : {};
    try {
      const forked = await workspaces.service.forkSession(
        {
          orgId: request.orgId,
          fromSessionId: request.sessionId,
          toSessionId: forkSessionId,
          actorId: request.actorId,
          ...own,
        },
        () =>
          workspaces.objects.between(
            request.orgId,
            request.sessionId,
            forkSessionId,
          ),
        (revision) =>
          workspaces.shown(
            {
              orgId: request.orgId,
              sessionId: request.sessionId,
              actorId: request.actorId,
              ...own,
            },
            revision,
          ),
      );
      return forked?.files ?? 0;
    } catch (error) {
      if (error instanceof WorkspaceError) {
        throw this.refused(request, error.code.toLowerCase(), error);
      }
      throw error;
    }
  }

  private replayed(
    request: ForkRequest,
    result: ForkResult,
    started: number,
  ): ForkOutcome {
    this.logger.info(
      'session.fork_completed',
      harnessLogMeta('session.fork_completed', {
        orgId: request.orgId,
        sessionId: request.sessionId,
        forkSessionId: result.sessionId,
        actorId: request.actorId,
        requestId: request.requestId,
        role: result.role,
        atSeq: result.atSeq,
        replayed: true,
        ms: elapsedMs(started),
      }),
    );
    return { ...result, replayed: true };
  }

  private refused<E extends Error>(
    request: ForkRequest,
    reason: string,
    error: E,
  ): E {
    this.logger.warn(
      'session.fork_refused',
      harnessLogMeta('session.fork_refused', {
        orgId: request.orgId,
        sessionId: request.sessionId,
        actorId: request.actorId,
        requestId: request.requestId,
        reason,
      }),
    );
    return error;
  }
}

const dedupe = (refs: readonly MarkerArtifactRef[]): MarkerArtifactRef[] => [
  ...new Map(refs.map((ref) => [artifactVersionKey(ref), ref])).values(),
];

const refsOf = (messages: readonly ForkedMessage[]): MarkerArtifactRef[] =>
  dedupe(
    messages.flatMap((message) =>
      [message, ...(message.earlier ?? [])].flatMap(({ content }) =>
        markerArtifactRefs(content),
      ),
    ),
  );
