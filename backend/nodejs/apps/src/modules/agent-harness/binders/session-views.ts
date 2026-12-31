import type { StoreSession } from '../../../libs/repositories/agent-harness/durable-transaction';
import { ChainTranscriptReadAudit } from '../adapters/chain-transcript-read-audit';
import { inDurableTransaction } from '../../../libs/repositories/agent-harness/durable-transaction';
import {
  ApprovalQueueService,
  ownRunsOnly,
  type ApprovalQueueReach,
} from '../application/approval-queue';
import {
  actorOnlyApprovers,
  type ApproverDirectory,
} from '../ports/approver-directory';
import type { ApprovalRules } from '../ports/approval-rules';
import type {
  ToolRuleWriter,
  ToolRuleWriterDecorator,
} from '../ports/tool-rules';
import type { WaitingRunNotices } from '../ports/approval-links';
import { QuestionInboxService } from '../application/question-inbox';
import { ApprovalSourceCheck } from '../application/approval-source-check';
import { ExecutionService } from '../application/execution-service';
import { ConversationGrantReach } from '../application/conversation-grant-reach';
import { InteractionService } from '../application/interaction-service';
import type { LiveFrameIngest } from '../application/live-frame-ingest';
import { RunActivityService } from '../application/run-activity-service';
import { RunContentService } from '../application/run-content-service';
import { RunFollowupsService } from '../application/run-followups-service';
import { RunTimelineService } from '../application/run-timeline-service';
import {
  SessionInteractionService,
  type SessionInteractionServiceOptions,
} from '../application/session-interactions';
import { SessionRunService } from '../application/session-run-service';
import { SharedArtifactService } from '../application/shared-artifacts';
import { SharedCitationService } from '../application/shared-citations';
import { WorkspaceService } from '../application/workspace-service';
import { createSessionRunLookup } from '../../../libs/repositories/agent-harness/session-erasure';
import { createJournalRecordIndex } from '../../../libs/repositories/agent-harness/journal-record-index';
import type { ErasureJobStore } from '../ports/session-erasure';
import type { RunAdmissionStore } from '../domain/admission';
import { HistoryUncheckedError } from '../domain/errors';
import type { ExecutionStore } from '../ports/execution-store';
import { RunStreamService } from '../projection/stream-service';
import type {
  OwnBroughtCheck,
  OwnSourceCheck,
} from '../projection/live-sources';
import { RunSpendReader } from '../application/run-spend';
import type { interfaces } from 'inversify';
import { boundOrNull, HarnessBinder, ownRunViewsOf } from './context';
import {
  AGENT_HARNESS_ADMISSION_STORE,
  AGENT_HARNESS_APPROVAL_QUEUE,
  AGENT_HARNESS_APPROVAL_QUEUE_REACH,
  AGENT_HARNESS_APPROVAL_RULES,
  AGENT_HARNESS_APPROVER_LINK_NOTICES,
  AGENT_HARNESS_APPROVERS,
  AGENT_HARNESS_EXECUTION_SERVICE,
  AGENT_HARNESS_EXECUTION_STORE,
  AGENT_HARNESS_LIVE_FRAMES,
  AGENT_HARNESS_RUN_ACTIVITY,
  AGENT_HARNESS_RUN_CONTENT,
  AGENT_HARNESS_RUN_FOLLOWUPS,
  AGENT_HARNESS_RUN_STREAMS,
  AGENT_HARNESS_QUESTION_INBOX,
  AGENT_HARNESS_RUN_TIMELINES,
  AGENT_HARNESS_SESSION_ERASURES,
  AGENT_HARNESS_SESSION_INTERACTIONS,
  AGENT_HARNESS_SESSION_RUN_SERVICE,
  AGENT_HARNESS_SHARED_ARTIFACTS,
  AGENT_HARNESS_SHARED_CITATIONS,
  AGENT_HARNESS_TOOL_RULE_WRITER,
  AGENT_HARNESS_WORKSPACES,
  AGENT_HARNESS_OWN_BROUGHT_CHECK,
  AGENT_HARNESS_OWN_SOURCE_CHECK,
} from './tokens';

export const bindRunContent: HarnessBinder = ({
  container,
  journal,
  logger,
}) => {
  if (container.isBound(AGENT_HARNESS_RUN_CONTENT)) return;
  container
    .bind<RunContentService>(AGENT_HARNESS_RUN_CONTENT)
    .toDynamicValue(
      (context) =>
        new RunContentService(
          context.container.get<ExecutionService>(
            AGENT_HARNESS_EXECUTION_SERVICE,
          ),
          journal.cipher,
          journal.payloads,
          logger,
        ),
    )
    .inSingletonScope();
};

export const bindSessionRuns: HarnessBinder = ({
  container,
  dependencies,
  journal,
  budgets,
  admissionStore,
}) => {
  if (!container.isBound(AGENT_HARNESS_SESSION_RUN_SERVICE)) {
    container
      .bind<SessionRunService>(AGENT_HARNESS_SESSION_RUN_SERVICE)
      .toDynamicValue(
        (context) =>
          new SessionRunService(
            context.container.get<ExecutionService>(
              AGENT_HARNESS_EXECUTION_SERVICE,
            ),
            dependencies.sessions,
            context.container.get<ErasureJobStore<StoreSession>>(
              AGENT_HARNESS_SESSION_ERASURES,
            ),
            admissionStore,
          ),
      )
      .inSingletonScope();
  }
  if (!container.isBound(AGENT_HARNESS_RUN_TIMELINES)) {
    container
      .bind<RunTimelineService>(AGENT_HARNESS_RUN_TIMELINES)
      .toDynamicValue((context) => {
        const runs = context.container.get<SessionRunService>(
          AGENT_HARNESS_SESSION_RUN_SERVICE,
        );
        return new RunTimelineService({
          runs,
          journal: journal.store,
          journals: journal.service,
          workspaces: context.container.get<WorkspaceService>(
            AGENT_HARNESS_WORKSPACES,
          ),
          ledger: budgets,
          usage: { access: runs, runs: createSessionRunLookup() },
          ownRuns: ownRunViewsOf(context.container, journal),
          citations: context.container.get<SharedCitationService>(
            AGENT_HARNESS_SHARED_CITATIONS,
          ),
        });
      })
      .inSingletonScope();
  }
};

/** The rules beyond the usual one an edition bound for the session's decisions, if any. */
const rulesOf = (
  container: interfaces.Container,
): { rules?: ApprovalRules } => {
  const rules = boundOrNull<ApprovalRules>(
    container,
    AGENT_HARNESS_APPROVAL_RULES,
  );
  return rules !== null ? { rules } : {};
};

/** Where "Don't ask again" saves a rule: an edition's writer over the dependencies' when it bound one. */
export const toolRulesOf = (
  container: interfaces.Container,
  base: ToolRuleWriter | undefined,
): { toolRules?: ToolRuleWriter } => {
  const decorate = boundOrNull<ToolRuleWriterDecorator>(
    container,
    AGENT_HARNESS_TOOL_RULE_WRITER,
  );
  const toolRules = decorate !== null ? decorate(base) : base;
  return toolRules !== undefined ? { toolRules } : {};
};

/** Who besides a run's actor decides its approvals: an edition's directory if it bound one, else the dependencies'. */
export const bindApprovers: HarnessBinder = ({ container, dependencies }) => {
  if (container.isBound(AGENT_HARNESS_APPROVERS)) return;
  container
    .bind<ApproverDirectory>(AGENT_HARNESS_APPROVERS)
    .toConstantValue(dependencies.approvers ?? actorOnlyApprovers);
};

/**
 * The check of what a run was given of its chat, before a decision sets it going. With its actor's credential, the
 * other participants' answers pass by the rule its admission held them to (`SharedCitationService.passingAnswers`).
 */
const recheckHistoryWith =
  (
    container: interfaces.Container,
    executions: ExecutionService,
  ): NonNullable<SessionInteractionServiceOptions['recheckHistory']> =>
  (run, authorization) =>
    executions.recheckHistory(
      run.orgId,
      run.runId,
      authorization === undefined
        ? undefined
        : async (runIds) => {
            const given = new Set(runIds);
            const labelled = await container
              .get<RunAdmissionStore>(AGENT_HARNESS_ADMISSION_STORE)
              .labelledTurns?.(run.orgId, run.sessionId, run.actorId);
            const check = { isAnswered: true };
            const passed = await container
              .get<SharedCitationService>(AGENT_HARNESS_SHARED_CITATIONS)
              .passingAnswers(
                {
                  authorization,
                  orgId: run.orgId,
                  userId: run.actorId,
                  sessionId: run.sessionId,
                  runId: run.runId,
                  surface: 'approval',
                },
                (labelled ?? []).filter(({ id }) => given.has(id)),
                () => {
                  check.isAnswered = false;
                },
              );
            if (!check.isAnswered) throw new HistoryUncheckedError();
            return runIds.every((runId) => passed.has(runId));
          },
    );

export const bindInteractions: HarnessBinder = ({
  container,
  dependencies,
  journal,
  logger,
}) => {
  const transcriptReads = new ChainTranscriptReadAudit<StoreSession>(
    journal.audit,
    inDurableTransaction,
  );
  if (!container.isBound(AGENT_HARNESS_SESSION_INTERACTIONS)) {
    container
      .bind<SessionInteractionService>(AGENT_HARNESS_SESSION_INTERACTIONS)
      .toDynamicValue((context) => {
        const executions = context.container.get<ExecutionService>(
          AGENT_HARNESS_EXECUTION_SERVICE,
        );
        const interactions = new InteractionService(
          executions,
          dependencies.wakeup ?? undefined,
          logger,
        );
        const sources = new ApprovalSourceCheck({
          executions,
          runs: context.container.get<ExecutionStore>(
            AGENT_HARNESS_EXECUTION_STORE,
          ),
          held: createJournalRecordIndex(),
          access: context.container.get<SharedCitationService>(
            AGENT_HARNESS_SHARED_CITATIONS,
          ),
          actors: dependencies.schedules?.actors,
        });
        return new SessionInteractionService({
          executions,
          interactions,
          sources,
          grants: new ConversationGrantReach<StoreSession>(
            executions,
            interactions,
            journal.store,
            journal.service,
            inDurableTransaction,
            logger,
            sources,
          ),
          sessions: dependencies.sessions,
          roles: dependencies.roles,
          approvers: context.container.get<ApproverDirectory>(
            AGENT_HARNESS_APPROVERS,
          ),
          logger,
          recheckHistory: recheckHistoryWith(context.container, executions),
          ...rulesOf(context.container),
          ...toolRulesOf(context.container, dependencies.toolRules),
        });
      })
      .inSingletonScope();
    // WP115-FU-2: an ask a worker raises that a grant its run already holds answers is answered by Node, the grants'
    // authority, whether the run is the loop or an engine; resolved when an ask is raised, not while binding.
    if (container.isBound(AGENT_HARNESS_EXECUTION_SERVICE)) {
      container
        .get<ExecutionService>(AGENT_HARNESS_EXECUTION_SERVICE)
        .onGrantableAsks((run, interactionIds, commandId) =>
          container
            .get<SessionInteractionService>(AGENT_HARNESS_SESSION_INTERACTIONS)
            .answerHeldGrants(run, interactionIds, commandId),
        );
    }
  }
  if (!container.isBound(AGENT_HARNESS_APPROVAL_QUEUE)) {
    container
      .bind<ApprovalQueueService>(AGENT_HARNESS_APPROVAL_QUEUE)
      .toDynamicValue(
        (context) =>
          new ApprovalQueueService(
            context.container.get<ExecutionStore>(
              AGENT_HARNESS_EXECUTION_STORE,
            ),
            context.container.get<SessionInteractionService>(
              AGENT_HARNESS_SESSION_INTERACTIONS,
            ),
            context.container.get<RunTimelineService>(
              AGENT_HARNESS_RUN_TIMELINES,
            ),
            transcriptReads.record,
            boundOrNull<ApprovalQueueReach>(
              context.container,
              AGENT_HARNESS_APPROVAL_QUEUE_REACH,
            ) ?? ownRunsOnly,
          ),
      )
      .inSingletonScope();
  }
  // AP-08: what an edition sends when a commit makes a run wait for a person; resolved when it waits, not while binding.
  if (
    container.isBound(AGENT_HARNESS_APPROVER_LINK_NOTICES) &&
    container.isBound(AGENT_HARNESS_EXECUTION_SERVICE)
  ) {
    container
      .get<ExecutionService>(AGENT_HARNESS_EXECUTION_SERVICE)
      .onRunWaiting((run) => {
        void container
          .get<WaitingRunNotices>(AGENT_HARNESS_APPROVER_LINK_NOTICES)
          .runWaiting({
            orgId: run.orgId,
            runId: run.runId,
            revision: run.revision,
          });
      });
  }
  if (!container.isBound(AGENT_HARNESS_QUESTION_INBOX)) {
    container
      .bind<QuestionInboxService>(AGENT_HARNESS_QUESTION_INBOX)
      .toDynamicValue(
        (context) =>
          new QuestionInboxService(
            context.container.get<ExecutionStore>(
              AGENT_HARNESS_EXECUTION_STORE,
            ),
            dependencies.sessions,
            context.container.get<RunTimelineService>(
              AGENT_HARNESS_RUN_TIMELINES,
            ),
          ),
      )
      .inSingletonScope();
  }
};

export const bindRunViews: HarnessBinder = ({
  container,
  dependencies,
  journal,
  journalTail,
  logger,
  budgets,
}) => {
  const liveFrames = dependencies.liveFrames ?? null;
  if (liveFrames !== null && !container.isBound(AGENT_HARNESS_LIVE_FRAMES)) {
    container
      .bind<LiveFrameIngest>(AGENT_HARNESS_LIVE_FRAMES)
      .toConstantValue(liveFrames);
    container
      .get<ExecutionService>(AGENT_HARNESS_EXECUTION_SERVICE)
      .onRunEnded((run) => {
        liveFrames.ended(run);
      });
  }
  const activity = dependencies.activity;
  if (
    activity !== undefined &&
    !container.isBound(AGENT_HARNESS_RUN_ACTIVITY)
  ) {
    container
      .bind<RunActivityService>(AGENT_HARNESS_RUN_ACTIVITY)
      .toDynamicValue(
        (context) =>
          new RunActivityService({
            runs: context.container.get<SessionRunService>(
              AGENT_HARNESS_SESSION_RUN_SERVICE,
            ),
            executions: context.container.get<ExecutionService>(
              AGENT_HARNESS_EXECUTION_SERVICE,
            ),
            journal: journal.store,
            journals: journal.service,
            tail: journalTail(),
            bus: activity.bus,
            setting: activity.setting,
            content: context.container.get<RunContentService>(
              AGENT_HARNESS_RUN_CONTENT,
            ),
            citations: context.container.get<SharedCitationService>(
              AGENT_HARNESS_SHARED_CITATIONS,
            ),
            ownRuns: ownRunViewsOf(context.container, journal),
            logger,
          }),
      )
      .inSingletonScope();
  }
  if (!container.isBound(AGENT_HARNESS_RUN_FOLLOWUPS)) {
    container
      .bind<RunFollowupsService>(AGENT_HARNESS_RUN_FOLLOWUPS)
      .toDynamicValue(
        (context) =>
          new RunFollowupsService({
            runs: context.container.get<SessionRunService>(
              AGENT_HARNESS_SESSION_RUN_SERVICE,
            ),
            executions: context.container.get<ExecutionService>(
              AGENT_HARNESS_EXECUTION_SERVICE,
            ),
            bus: activity?.bus ?? null,
            ...(dependencies.recordAccess !== undefined
              ? { recordAccess: dependencies.recordAccess }
              : {}),
            ownRuns: ownRunViewsOf(context.container),
            logger,
          }),
      )
      .inSingletonScope();
  }
  const conversationReader = dependencies.conversationReader;
  if (
    conversationReader === undefined ||
    container.isBound(AGENT_HARNESS_RUN_STREAMS)
  ) {
    return;
  }
  container.bind<RunStreamService>(AGENT_HARNESS_RUN_STREAMS).toConstantValue(
    new RunStreamService({
      journal: journal.store,
      journals: journal.service,
      runJournal: journal.runJournal,
      tail: journalTail(),
      conversations: conversationReader,
      ...(dependencies.conversationView !== undefined
        ? { conversationView: dependencies.conversationView }
        : {}),
      liveBus: dependencies.liveBus ?? null,
      logger,
      sharedCitations: container.get<SharedCitationService>(
        AGENT_HARNESS_SHARED_CITATIONS,
      ),
      sharedArtifacts: container.get<SharedArtifactService>(
        AGENT_HARNESS_SHARED_ARTIFACTS,
      ),
      spend: new RunSpendReader(budgets),
      ownRuns: ownRunViewsOf(container, journal),
      ownSources: (asked) =>
        boundOrNull<OwnSourceCheck>(
          container,
          AGENT_HARNESS_OWN_SOURCE_CHECK,
        )?.(asked) ??
        // Nothing can say it: no source is open and none is known to be closed.
        Promise.resolve({
          open: new Set(),
          denied: new Set(),
        }),
      ownBrought: (asked) =>
        boundOrNull<OwnBroughtCheck>(
          container,
          AGENT_HARNESS_OWN_BROUGHT_CHECK,
        )?.(asked) ??
        Promise.reject(new Error('Nothing can say what the asker brought')),
    }),
  );
};
