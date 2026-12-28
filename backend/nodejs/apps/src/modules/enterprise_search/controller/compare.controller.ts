import { NextFunction, Response } from 'express';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { createUnitOfWork } from '../../../libs/repositories/doc-store';
import { refuseIfDraining } from '../../../libs/repositories/drain';
import { isValidId } from '../../../libs/repositories/ids';
import {
  getConversationRepository,
  type ChatSessionDto,
  type ConversationRepository,
  type RunReservation,
  type SessionActor,
} from '../../../libs/repositories/conversation';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  BadRequestError,
  ConflictError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import { refuseRepeatedAction } from '../../agent-harness/application/started-actions';
import type { ConversationTurnDeps } from '../services/conversation/turn/turn-deps';
import { CONVERSATION_STATUS } from '../constants/constants';
import { Logger } from '../../../libs/services/logger.service';
import {
  collectArtifactRefs,
  type ArtifactCopier,
} from '../utils/fork-artifacts';
import { MAX_COMPARE_MODELS } from '../utils/chat-compare-feature';
import {
  answersFrom,
  comparedQuestionOf,
  comparesTurnOf,
  fromSeqOf,
  isLive,
} from '../utils/compared-answers';
import { isTemporarySession } from '../utils/temporary-chat';
import { envFlag } from '../../../libs/utils/env-flags';
import { callerIdentityOf } from '../../../libs/types/caller-identity';
import {
  assertOnlyOwnersRowsFrom,
  copyBranchTurnArtifacts,
  createCompareBranch,
  messagesUpTo,
  redactMarkedCitationRows,
  replaceTurnWithBranch,
} from '../utils/fork-conversation';

const repo = (): ConversationRepository => getConversationRepository();
const unitOfWork = createUnitOfWork(envFlag('REPLICA_SET_AVAILABLE'));
const CHAT_SCOPE = { kind: 'chat' } as const;

/** Branches one question may have next to the conversation itself. */
export const MAX_COMPARE_BRANCHES = MAX_COMPARE_MODELS - 1;

const logger = Logger.getInstance({ service: 'CompareController' });

/** Branches nobody chose (tab closed) are swept when their owner next opens one. */
const STALE_BRANCH_MS = 24 * 60 * 60 * 1000;

/** The artifact side of a branch's life; absent where there is no connectors service (tests). */
export interface CompareArtifacts {
  copier: (req: AuthenticatedUserRequest) => ArtifactCopier;
  /** Deletes what the caller owns under a conversation id. */
  remove: (
    conversationId: string,
    req: AuthenticatedUserRequest,
  ) => Promise<void>;
  /** Deletes one artifact the caller owns. */
  removeOne: (
    artifactId: string,
    req: AuthenticatedUserRequest,
  ) => Promise<void>;
}

/** Every message body from `skip` on, up to `end` (exclusive) when given. */
const contentsOf = async (
  c: ChatSessionDto,
  skip: number,
  end = Infinity,
): Promise<string[]> => {
  const out: string[] = [];
  for (;;) {
    const limit = Math.min(200, end - skip);
    if (limit <= 0) break;
    const rows = await repo().listMessages(c._id, {
      orgId: c.orgId,
      skip,
      limit,
    });
    for (const r of rows) {
      if (typeof r.dto.content === 'string') out.push(r.dto.content);
    }
    if (rows.length < limit) break;
    skip += limit;
  }
  return out;
};

/** The journal of the runs that wrote a chat's answers: it says whether such an answer acted. */
type RunJournal = ConversationTurnDeps['runJournal'];

/** Refuses when an answer from the `skip`th row on carried out an action: it is not asked for again. */
const refuseActedFrom = async (
  c: ChatSessionDto,
  skip: number,
  runJournal: RunJournal,
): Promise<void> => {
  for await (const answer of answersFrom(c, skip))
    await refuseRepeatedAction(runJournal?.(), c.orgId, answer);
};

/** How many rows of the chat come before the compared question; its branch begins with a copy of them. */
const rowsBefore = async (
  parent: ChatSessionDto,
  questionSeq: number,
): Promise<number> => {
  let count = 0;
  for await (const batch of messagesUpTo(
    parent._id,
    parent.orgId,
    questionSeq - 1,
  )) {
    count += batch.length;
  }
  return count;
};

/** Whether an answer from the `skip`th row on acted. A journal that cannot be read stays a refusal of its own. */
const actedFrom = async (
  c: ChatSessionDto,
  skip: number,
  runJournal: RunJournal,
): Promise<boolean> => {
  try {
    await refuseActedFrom(c, skip, runJournal);
    return false;
  } catch (error) {
    if (error instanceof BadRequestError) return true;
    throw error;
  }
};

/**
 * Refuses a choice that would remove an answer that carried out an action and keep one that did not: the kept one could
 * be asked for again, and nothing would tell of the action. When both acted, either may stay.
 */
const refuseLostAction = async (
  removed: ChatSessionDto,
  kept: ChatSessionDto,
  skip: number,
  runJournal: RunJournal,
  /** Where the kept answer starts, when it is not where the removed one does. */
  keptSkip = skip,
): Promise<void> => {
  if (
    (await actedFrom(removed, skip, runJournal)) &&
    !(await actedFrom(kept, keptSkip, runJournal))
  ) {
    throw new BadRequestError(
      "The other answer ran an action, so it can't be removed. Keep that answer instead.",
    );
  }
};

/** Best effort: a branch artifact left behind is invisible, never worth failing the request. */
const removeArtifacts = async (
  artifacts: CompareArtifacts | undefined,
  ids: string[],
  req: AuthenticatedUserRequest,
): Promise<void> => {
  if (!artifacts) return;
  for (const id of ids) {
    await artifacts.remove(id, req).catch((error: unknown) => {
      logger.warn('Could not delete the artifacts of a Compare branch', {
        branchId: id,
        error: error instanceof Error ? error.message : String(error),
      });
    });
  }
};

/** Removes these branches of the parent and their artifacts. */
const discardWithArtifacts = async (
  parent: ChatSessionDto,
  ids: string[],
  req: AuthenticatedUserRequest,
  artifacts: CompareArtifacts | undefined,
): Promise<void> => {
  if (ids.length === 0) return;
  await repo().discardBranches(parent.orgId, parent._id, ids);
  await removeArtifacts(artifacts, ids, req);
};

/** Route guard for archiving or deleting a chat: its branches' artifacts go with it. */
export const purgeBranchArtifacts =
  (artifacts: CompareArtifacts) =>
  async (
    req: AuthenticatedUserRequest,
    _res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const actor = actorOf(req);
      const id = req.params.conversationId as string;
      if (isValidId(id)) {
        const branches = await repo().listBranches(
          actor.orgId,
          id,
          actor.userId,
        );
        await removeArtifacts(
          artifacts,
          branches.map((b) => b._id),
          req,
        );
      }
      next();
    } catch (error) {
      next(error);
    }
  };

/**
 * Sweeps the caller's branches older than a day, across all their chats. One whose answer acted, or whose journal can't
 * be read, stays: nothing else keeps that action from being carried out again.
 */
const sweepStaleBranches = async (
  actor: SessionActor,
  req: AuthenticatedUserRequest,
  artifacts: CompareArtifacts | undefined,
  runJournal: RunJournal,
): Promise<void> => {
  const reservations: RunReservation[] = [];
  try {
    const stale = await repo().listStaleBranches(
      actor.orgId,
      actor.userId,
      Date.now() - STALE_BRANCH_MS,
    );
    for (const b of stale) {
      if (!b.compareOf) continue;
      const parent = await repo().findOwned(CHAT_SCOPE, b.compareOf, actor);
      if (
        parent &&
        !(await holdLeftover(parent, b, actor, reservations, runJournal))
      )
        continue;
      await repo().discardBranches(b.orgId, b.compareOf, [b._id]);
      await removeArtifacts(artifacts, [b._id], req);
    }
  } catch (error) {
    logger.warn('Could not sweep stale Compare branches', {
      error: error instanceof Error ? error.message : String(error),
    });
  } finally {
    await release(reservations);
  }
};

const actorOf = (req: AuthenticatedUserRequest): SessionActor => ({
  orgId: String(currentOrgContext().orgId),
  userId: String(req.user?.userId),
});

/** The caller's own plain chat. 404 when it is not theirs; 400 when it is an agent chat. */
const loadParent = async (
  req: AuthenticatedUserRequest,
): Promise<ChatSessionDto> => {
  const actor = actorOf(req);
  const id = req.params.conversationId as string;
  const found = isValidId(id)
    ? await repo().findOwned(CHAT_SCOPE, id, actor)
    : null;
  if (!found || found.isArchived || found.compareOf) {
    const agentChat = isValidId(id)
      ? await repo().findOwned({ kind: 'agent' }, id, actor)
      : null;
    if (agentChat) {
      throw new BadRequestError(
        'Compare models is not available in agent chats',
      );
    }
    throw new NotFoundError('Conversation not found');
  }
  return found;
};

/**
 * Compare copies the chat's rows into a branch of the caller's own and, when the branch is chosen, rewrites the
 * chat from the compared question on. Neither is for a chat others can read: refused while it is shared with
 * anyone or open to its project.
 */
const assertNotShared = (c: ChatSessionDto): void => {
  if ((c.sharedWith?.length ?? 0) > 0 || c.projectVisibility === 'project') {
    throw new BadRequestError(
      'Compare models is not available in shared chats',
    );
  }
};

const reserve = async (
  id: string,
  actor: SessionActor,
  what: string,
  /** How long a running answer may take to end; by default it is an immediate 409, not a 15 second poll. */
  settleMs = 0,
): Promise<RunReservation> => {
  try {
    const reservation = await repo().reserveRun(
      CHAT_SCOPE,
      id,
      actor,
      settleMs,
    );
    if (!reservation) throw new NotFoundError('Conversation not found');
    return reservation;
  } catch (error) {
    if (error instanceof ConflictError) {
      throw new ConflictError(
        `${what} is still being answered. Wait for it to finish, or stop it, then choose.`,
      );
    }
    throw error;
  }
};

const release = async (
  reservations: readonly RunReservation[],
): Promise<void> => {
  // A no-op once the run state was rewritten or the branch deleted.
  await Promise.all(
    reservations.map((r) =>
      repo()
        .releaseRun(r)
        .catch(() => undefined),
    ),
  );
};

/**
 * Holds a branch of a question that is not the one asked about, for it to be removed. False when it stays: another tab
 * is still answering it, or its answer acted (or nobody can say), and only that answer tells of the action.
 */
const holdLeftover = async (
  parent: ChatSessionDto,
  branch: ChatSessionDto,
  actor: SessionActor,
  reservations: RunReservation[],
  runJournal: RunJournal,
): Promise<boolean> => {
  if (isLive(branch)) return false;
  try {
    // Held before it is looked into, so nothing acts in it between the look and its removal.
    reservations.push(await reserve(branch._id, actor, 'The other answer'));
    const [held] = await branchesOf(parent, actor, [branch._id]);
    return (
      held !== undefined &&
      !(await actedFrom(
        held,
        await rowsBefore(parent, fromSeqOf(held)),
        runJournal,
      ))
    );
  } catch (error) {
    // Answering by now, gone, or its journal cannot be read.
    if (error instanceof ConflictError || error instanceof NotFoundError)
      return false;
    throw error;
  }
};

/** The caller's branches of the chat as they are stored now, or those of `ids`. */
const branchesOf = async (
  parent: ChatSessionDto,
  actor: SessionActor,
  ids?: string[],
): Promise<ChatSessionDto[]> =>
  (await repo().listBranches(parent.orgId, parent._id, actor.userId)).filter(
    (b) => ids === undefined || ids.includes(b._id),
  );

/** POST /:conversationId/compare/branch */
export const createCompareBranchHandler =
  (artifacts?: CompareArtifacts, runJournal?: RunJournal) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const reservations: RunReservation[] = [];
    try {
      if (await refuseIfDraining(res)) return;
      const actor = actorOf(req);
      const { userMessageId } = req.body as { userMessageId: string };
      const parent = await loadParent(req);
      assertNotShared(parent);
      // The branch is an ordinary chat: it would outlive the temporary one.
      if (isTemporarySession(parent)) {
        throw new BadRequestError(
          'Compare models is not available in temporary chats',
        );
      }
      const question = await repo().findMessage(
        parent._id,
        parent.orgId,
        userMessageId,
      );
      if (!question || question.messageType !== 'user_query') {
        throw new NotFoundError('Message not found');
      }

      // A second model, or another try of it, would carry out again what an answer to this question already did.
      await refuseActedFrom(
        parent,
        await rowsBefore(parent, question.seq),
        runJournal,
      );
      /** Whoever started them: the chat may have another owner since. Each is read from where it starts in the turn. */
      const refuseActedBranches = async (): Promise<void> => {
        for (const tried of await repo().listBranches(
          parent.orgId,
          parent._id,
          undefined,
        )) {
          if (await comparesTurnOf(parent, tried, question.seq))
            await refuseActedFrom(
              tried,
              await rowsBefore(parent, fromSeqOf(tried)),
              runJournal,
            );
        }
      };
      await refuseActedBranches();
      const stale: string[] = [];
      for (const tried of await branchesOf(parent, actor)) {
        if (await holdLeftover(parent, tried, actor, reservations, runJournal))
          stale.push(tried._id);
      }
      // One that acted while it was being held is refused as well.
      await refuseActedBranches();

      // A branch of an earlier try is stale the moment the question is asked again.
      await discardWithArtifacts(parent, stale, req, artifacts);
      await sweepStaleBranches(actor, req, artifacts, runJournal);
      const { conversation } = await unitOfWork.run((tx) =>
        createCompareBranch(
          parent,
          question,
          actor.userId,
          actor.orgId,
          tx,
          repo(),
          callerIdentityOf(req),
        ),
      );
      // After the commit: a redaction that cleared the parent after the copy read it. A branch whose repair failed is
      // removed, never kept with what the copy read.
      try {
        await redactMarkedCitationRows(conversation._id, actor.orgId);
      } catch (error) {
        await repo().discardBranches(parent.orgId, parent._id, [
          conversation._id,
        ]);
        throw error;
      }

      // Two requests racing past the discard: the older branch stays, the newer is dropped.
      const mine: ChatSessionDto[] = [];
      for (const b of await branchesOf(parent, actor)) {
        if (await comparesTurnOf(parent, b, question.seq)) mine.push(b);
      }
      if (
        !mine
          .slice(0, MAX_COMPARE_BRANCHES)
          .some((b) => b._id === conversation._id)
      ) {
        await repo().discardBranches(parent.orgId, parent._id, [
          conversation._id,
        ]);
        throw new ConflictError('This question already has a Compare branch');
      }
      res.status(200).json({ branchConversationId: conversation._id });
    } catch (error) {
      next(error);
    } finally {
      await release(reservations);
    }
  };

/** GET /:conversationId/compare */
export const listCompareBranches =
  () =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const parent = await loadParent(req);
      const branches = await repo().listBranches(
        parent.orgId,
        parent._id,
        actorOf(req).userId,
      );
      res.status(200).json({
        branches: await Promise.all(
          branches.map(async (b) => ({
            branchConversationId: b._id,
            userMessageId: await comparedQuestionOf(parent, b),
          })),
        ),
      });
    } catch (error) {
      next(error);
    }
  };

const STOPPED_RUN_SETTLE_MS = 5_000;

/** The chat with the failures it stores now: a try since it was read may have acted and failed. */
const withFailuresNow = async (
  parent: ChatSessionDto,
  req: AuthenticatedUserRequest,
): Promise<ChatSessionDto> => ({
  ...parent,
  conversationErrors: (await loadParent(req)).conversationErrors,
});

/** POST /:conversationId/compare/choose */
export const chooseCompare =
  (artifacts?: CompareArtifacts, runJournal?: RunJournal) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const reservations: RunReservation[] = [];
    try {
      if (await refuseIfDraining(res)) return;
      const actor = actorOf(req);
      const choice = (req.body as { choice: string }).choice.toLowerCase();
      const parent = await loadParent(req);

      /** Holds every branch the choice removes, those of the same question for certain, and says which they are. */
      const holdAll = async (
        branches: ChatSessionDto[],
        questionId: string | undefined,
        settleMs?: number,
      ): Promise<ChatSessionDto[]> => {
        const ids: string[] = [];
        for (const b of branches) {
          if (questionOf.get(b._id) === questionId) {
            reservations.push(
              await reserve(b._id, actor, 'The other answer', settleMs),
            );
          } else if (
            !(await holdLeftover(parent, b, actor, reservations, runJournal))
          )
            continue;
          ids.push(b._id);
        }
        // As they are now that nothing writes in them, with the state each had before it was held.
        return (await branchesOf(parent, actor, ids)).map((b) => ({
          ...b,
          status:
            reservations.find((r) => r.sessionId === b._id)?.previousStatus ??
            b.status,
        }));
      };

      const branches = await branchesOf(parent, actor);
      // As it stands now: branches of one turn can name different rows of a question that was written again.
      const questionOf = new Map<string, string | undefined>();
      for (const b of branches)
        questionOf.set(b._id, await comparedQuestionOf(parent, b));
      if (choice === 'primary') {
        if (branches.length > 0) {
          // Of branches of several questions, those of the last one are what the choice is between.
          const last = questionOf.get(
            branches.reduce((a, b) => (fromSeqOf(b) > fromSeqOf(a) ? b : a))
              ._id,
          );
          // A page that has just stopped the other answer discards it at once: its run gets the time to end.
          const going = await holdAll(branches, last, STOPPED_RUN_SETTLE_MS);
          const left = await withFailuresNow(parent, req);
          for (const b of going) {
            if (questionOf.get(b._id) !== last) continue;
            const before = await rowsBefore(parent, fromSeqOf(b));
            await refuseLostAction(b, left, before, runJournal);
          }
          await discardWithArtifacts(
            parent,
            going.map((b) => b._id),
            req,
            artifacts,
          );
        }
        res.status(200).json({ ok: true });
        return;
      }
      assertNotShared(parent);

      const chosen = branches.find((b) => b._id === choice);
      if (!chosen) {
        // A retry after the choice went through: nothing is left to choose from.
        if (branches.length === 0) {
          // The repair after the move may have failed on the first try: it runs again before the retry succeeds.
          await redactMarkedCitationRows(parent._id, parent.orgId);
          res.status(200).json({ ok: true, already: true });
          return;
        }
        throw new NotFoundError('Compare branch not found');
      }

      // The reservations also keep a second choose, or a new turn, out while this one writes.
      const going = await holdAll(branches, questionOf.get(chosen._id));
      const branch = going.find((b) => b._id === choice);
      if (!branch) throw new NotFoundError('Compare branch not found');
      reservations.push(await reserve(parent._id, actor, 'This conversation'));

      const keep = await rowsBefore(parent, fromSeqOf(branch));
      const total = await repo().countMessages(branch._id, branch.orgId);
      if (total - keep < 2) {
        throw new ConflictError('The other answer has no response to keep yet');
      }
      // Before anything is copied; checked again where the rows are replaced.
      await assertOnlyOwnersRowsFrom(parent, keep);
      await refuseLostAction(
        await withFailuresNow(parent, req),
        branch,
        keep,
        runJournal,
      );
      for (const b of going) {
        if (
          b !== branch &&
          questionOf.get(b._id) === questionOf.get(branch._id)
        )
          await refuseLostAction(
            b,
            branch,
            await rowsBefore(parent, fromSeqOf(b)),
            runJournal,
            keep,
          );
      }

      // Filed under the branch, which is deleted below: copy them under the parent first.
      const moved = artifacts
        ? await copyBranchTurnArtifacts(
            branch,
            keep,
            parent._id,
            artifacts.copier(req),
          )
        : undefined;
      // What the parent's discarded turn made, except what the kept thread also shows (an edited artifact).
      const kept = new Set(
        collectArtifactRefs(await contentsOf(parent, 0, keep)).map(
          (r) => r.artifactId,
        ),
      );
      const dropped = artifacts
        ? collectArtifactRefs(await contentsOf(parent, keep))
            .map((r) => r.artifactId)
            .filter((id) => !kept.has(id))
        : [];
      // The originals of an artifact that could not be copied stay: the moved card still points at them.
      const goingIds = going.map((b) => b._id);
      const branchIds = goingIds.filter(
        (id) => id !== branch._id || !moved?.failed,
      );

      await unitOfWork.run(async (tx) => {
        await replaceTurnWithBranch(
          parent,
          branch,
          keep,
          tx,
          undefined,
          moved?.copies,
        );
        await repo().recordRunState(
          parent._id,
          {
            // A branch whose run died mid-way still says Inprogress; the parent must not inherit that.
            status:
              !branch.status || branch.status === CONVERSATION_STATUS.INPROGRESS
                ? CONVERSATION_STATUS.FAILED
                : branch.status,
            failReason: branch.failReason ?? null,
            modelInfo: branch.modelInfo,
            lastActivityAt: Date.now(),
          },
          tx,
        );
        await repo().discardBranches(parent.orgId, parent._id, goingIds, tx);
      });
      // After the commit: a redaction that cleared the branch after the move read it.
      await redactMarkedCitationRows(parent._id, parent.orgId);
      await removeArtifacts(artifacts, branchIds, req);
      for (const id of dropped) {
        await artifacts?.removeOne(id, req).catch((error: unknown) => {
          logger.warn('Could not delete an artifact of the replaced answer', {
            artifactId: id,
            error: error instanceof Error ? error.message : String(error),
          });
        });
      }
      res.status(200).json({ ok: true });
    } catch (error) {
      next(error);
    } finally {
      await release(reservations);
    }
  };
