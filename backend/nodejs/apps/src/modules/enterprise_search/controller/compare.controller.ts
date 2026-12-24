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
  InternalServerError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import { refuseRepeatedAction } from '../../agent-harness/application/started-actions';
import {
  withFailedTries,
  type StoredAnswer,
} from '../../agent-harness/domain/started-actions';
import type { ConversationTurnDeps } from '../services/conversation/turn/turn-deps';
import { CONVERSATION_STATUS } from '../constants/constants';
import { Logger } from '../../../libs/services/logger.service';
import {
  collectArtifactRefs,
  type ArtifactCopier,
} from '../utils/fork-artifacts';
import { MAX_COMPARE_MODELS } from '../utils/chat-compare-feature';
import { envFlag } from '../../../libs/utils/env-flags';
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

/** Same window reserveRun uses to tell a live run from a dead one. */
const ACTIVE_RUN_WINDOW_MS = 10 * 60 * 1000;
const isLive = (b: ChatSessionDto): boolean =>
  b.status === CONVERSATION_STATUS.INPROGRESS &&
  (b.lastActivityAt ?? 0) > Date.now() - ACTIVE_RUN_WINDOW_MS;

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
  for (;;) {
    const rows = await repo().listMessages(c._id, {
      orgId: c.orgId,
      skip,
      limit: 200,
    });
    for (const { dto } of rows) {
      if (dto.messageType !== 'bot_response' && dto.messageType !== 'error') {
        continue;
      }
      await refuseRepeatedAction(
        runJournal?.(),
        c.orgId,
        withFailedTries(
          dto as unknown as StoredAnswer & { _id: string },
          c.conversationErrors,
        ),
      );
    }
    if (rows.length < 200) return;
    skip += 200;
  }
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

/**
 * Refuses a choice that would remove an answer that carried out an action and keep one that did not: the kept one could
 * be asked for again, and nothing would tell of the action. When both acted, either may stay.
 */
const refuseLostAction = async (
  removed: ChatSessionDto,
  kept: ChatSessionDto,
  skip: number,
  runJournal: RunJournal,
): Promise<void> => {
  const acted = async (c: ChatSessionDto): Promise<boolean> => {
    try {
      await refuseActedFrom(c, skip, runJournal);
      return false;
    } catch (error) {
      // An action found; a journal that cannot be read stays a refusal of its own.
      if (error instanceof BadRequestError) return true;
      throw error;
    }
  };
  if ((await acted(removed)) && !(await acted(kept))) {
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

/** Removes the parent's branches and their artifacts. */
const discardWithArtifacts = async (
  parent: ChatSessionDto,
  actor: SessionActor,
  req: AuthenticatedUserRequest,
  artifacts: CompareArtifacts | undefined,
  keepLive = false,
): Promise<void> => {
  // A new question from another tab must not kill a branch that tab is still answering.
  const ids = (
    await repo().listBranches(parent.orgId, parent._id, actor.userId)
  )
    .filter((b) => !(keepLive && isLive(b)))
    .map((b) => b._id);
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

/** Sweeps the caller's branches older than a day, across all their chats. */
const sweepStaleBranches = async (
  actor: SessionActor,
  req: AuthenticatedUserRequest,
  artifacts: CompareArtifacts | undefined,
): Promise<void> => {
  try {
    const stale = await repo().listStaleBranches(
      actor.orgId,
      actor.userId,
      Date.now() - STALE_BRANCH_MS,
    );
    for (const b of stale) {
      if (!b.compareOf) continue;
      await repo().discardBranches(b.orgId, b.compareOf, [b._id]);
      await removeArtifacts(artifacts, [b._id], req);
    }
  } catch (error) {
    logger.warn('Could not sweep stale Compare branches', {
      error: error instanceof Error ? error.message : String(error),
    });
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
): Promise<RunReservation> => {
  try {
    // No settle wait: a running answer is an immediate 409, not a 15 second poll.
    const reservation = await repo().reserveRun(CHAT_SCOPE, id, actor, 0);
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

/** POST /:conversationId/compare/branch */
export const createCompareBranchHandler =
  (artifacts?: CompareArtifacts, runJournal?: RunJournal) =>
  async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      if (await refuseIfDraining(res)) return;
      const actor = actorOf(req);
      const { userMessageId } = req.body as { userMessageId: string };
      const parent = await loadParent(req);
      assertNotShared(parent);
      const question = await repo().findMessage(
        parent._id,
        parent.orgId,
        userMessageId,
      );
      if (!question || question.messageType !== 'user_query') {
        throw new NotFoundError('Message not found');
      }

      // A second model, or another try of it, would carry out again what an answer to this question already did.
      const before = await rowsBefore(parent, question.seq);
      await refuseActedFrom(parent, before, runJournal);
      for (const tried of await repo().listBranches(
        parent.orgId,
        parent._id,
        actor.userId,
      )) {
        if (tried.compareFromMessageId === question._id) {
          await refuseActedFrom(tried, before, runJournal);
        }
      }

      // A branch of an earlier try is stale the moment the question is asked again.
      await discardWithArtifacts(parent, actor, req, artifacts, true);
      await sweepStaleBranches(actor, req, artifacts);
      const { conversation } = await unitOfWork.run((tx) =>
        createCompareBranch(parent, question, actor.userId, actor.orgId, tx),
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
      const mine = (
        await repo().listBranches(parent.orgId, parent._id, actor.userId)
      ).filter((b) => b.compareFromMessageId === question._id);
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
        branches: branches.map((b) => ({
          branchConversationId: b._id,
          userMessageId: b.compareFromMessageId,
        })),
      });
    } catch (error) {
      next(error);
    }
  };

const fromSeqOf = (branch: ChatSessionDto): number => {
  const meta = branch.metadata;
  const value =
    meta instanceof Map ? meta.get('compareFromSeq') : meta?.compareFromSeq;
  if (typeof value !== 'number') {
    throw new InternalServerError('Compare branch is missing its start point');
  }
  return value;
};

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

      if (choice === 'primary') {
        for (const branch of await repo().listBranches(
          parent.orgId,
          parent._id,
          actor.userId,
        )) {
          const before = await rowsBefore(parent, fromSeqOf(branch));
          await refuseLostAction(branch, parent, before, runJournal);
        }
        await discardWithArtifacts(parent, actor, req, artifacts);
        res.status(200).json({ ok: true });
        return;
      }
      assertNotShared(parent);

      const branches = await repo().listBranches(
        parent.orgId,
        parent._id,
        actor.userId,
      );
      const branch = branches.find((b) => b._id === choice);
      if (!branch) {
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
      reservations.push(await reserve(branch._id, actor, 'The other answer'));
      reservations.push(await reserve(parent._id, actor, 'This conversation'));

      const keep = await rowsBefore(parent, fromSeqOf(branch));
      const total = await repo().countMessages(branch._id, branch.orgId);
      if (total - keep < 2) {
        throw new ConflictError('The other answer has no response to keep yet');
      }
      // Before anything is copied; checked again where the rows are replaced.
      await assertOnlyOwnersRowsFrom(parent, keep);
      await refuseLostAction(parent, branch, keep, runJournal);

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
      const branchIds = (
        await repo().listBranches(parent.orgId, parent._id, actor.userId)
      )
        .map((b) => b._id)
        .filter((id) => id !== branch._id || !moved?.failed);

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
        await repo().discardBranches(parent.orgId, parent._id, undefined, tx);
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
      // A no-op once the run state was rewritten or the branch deleted.
      await Promise.all(
        reservations.map((r) =>
          repo()
            .releaseRun(r)
            .catch(() => undefined),
        ),
      );
    }
  };
