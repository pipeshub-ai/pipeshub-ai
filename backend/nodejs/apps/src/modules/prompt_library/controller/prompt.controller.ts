import { Response, NextFunction } from 'express';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { currentOrgContext } from '../../../libs/context/orgContext';
import {
  ForbiddenError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import {
  getPromptRepository,
  type PromptWriter,
} from '../../../libs/repositories/prompt';
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service';

export const PROMPT_NOT_FOUND_MESSAGE = 'Prompt not found';
export const PUBLISHED_PROMPT_ADMIN_ONLY_MESSAGE =
  'Only an organisation admin can change a published prompt.';
export const PUBLISH_OWN_ONLY_MESSAGE =
  'You can publish only your own prompts.';

type Handler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

interface Caller {
  orgId: string;
  userId: string;
}

const handle =
  (
    run: (
      caller: Caller,
      req: AuthenticatedUserRequest,
      res: Response,
    ) => Promise<void>,
  ): Handler =>
  async (req, res, next) => {
    try {
      const userId = req.user?.userId as string | undefined;
      if (!userId) throw new NotFoundError('Account not found');
      const orgId = String(currentOrgContext().orgId);
      await run({ orgId, userId }, req, res);
    } catch (error) {
      next(error);
    }
  };

const idOfRequest = (req: AuthenticatedUserRequest): string =>
  (req.params as { promptId: string }).promptId;

const writerOf = async ({ orgId, userId }: Caller): Promise<PromptWriter> => ({
  userId,
  isAdmin: await isUserOrgAdmin(userId, orgId),
});

/**
 * Why a write matched nothing: `refusal` when the caller can see the prompt, else "not found", so another person's
 * private prompt is never confirmed to exist.
 */
async function refuse(
  { orgId, userId }: Caller,
  id: string,
  refusal: string,
): Promise<never> {
  const visible = await getPromptRepository().findVisible(orgId, userId, id);
  if (visible) throw new ForbiddenError(refusal);
  throw new NotFoundError(PROMPT_NOT_FOUND_MESSAGE);
}

export const createPrompt: Handler = handle(
  async ({ orgId, userId }, req, res) => {
    const { title, content } = req.body as { title: string; content: string };
    const prompt = await getPromptRepository().create({
      orgId,
      createdBy: userId,
      title,
      content,
    });
    res.status(201).json({ prompt });
  },
);

export const listPrompts: Handler = handle(
  async ({ orgId, userId }, req, res) => {
    const { scope, search, page, limit } = req.query as unknown as {
      scope: 'mine' | 'org';
      search?: string;
      page: number;
      limit: number;
    };
    const { rows, total } = await getPromptRepository().list(orgId, userId, {
      scope,
      search: search || undefined,
      skip: (page - 1) * limit,
      limit,
    });
    res.status(200).json({
      prompts: rows,
      pagination: {
        page,
        limit,
        totalCount: total,
        totalPages: Math.ceil(total / limit),
      },
    });
  },
);

export const updatePrompt: Handler = handle(async (caller, req, res) => {
  const id = idOfRequest(req);
  const prompt = await getPromptRepository().update(
    caller.orgId,
    id,
    await writerOf(caller),
    req.body as { title?: string; content?: string },
  );
  if (!prompt) await refuse(caller, id, PUBLISHED_PROMPT_ADMIN_ONLY_MESSAGE);
  res.status(200).json({ prompt });
});

export const deletePrompt: Handler = handle(async (caller, req, res) => {
  const id = idOfRequest(req);
  const deleted = await getPromptRepository().delete(
    caller.orgId,
    id,
    await writerOf(caller),
  );
  if (!deleted) await refuse(caller, id, PUBLISHED_PROMPT_ADMIN_ONLY_MESSAGE);
  res.status(204).end();
});

/** Behind `userAdminCheck`. */
export const publishPrompt: Handler = handle(async (caller, req, res) => {
  const id = idOfRequest(req);
  const prompt = await getPromptRepository().publish(
    caller.orgId,
    caller.userId,
    id,
  );
  if (!prompt) await refuse(caller, id, PUBLISH_OWN_ONLY_MESSAGE);
  res.status(200).json({ prompt });
});

/** Behind `userAdminCheck`. Unpublishing a prompt that is already private (and the caller's own) changes nothing. */
export const unpublishPrompt: Handler = handle(async (caller, req, res) => {
  const id = idOfRequest(req);
  const repo = getPromptRepository();
  const prompt =
    (await repo.unpublish(caller.orgId, id)) ??
    (await repo.findVisible(caller.orgId, caller.userId, id));
  if (!prompt) throw new NotFoundError(PROMPT_NOT_FOUND_MESSAGE);
  res.status(200).json({ prompt });
});
