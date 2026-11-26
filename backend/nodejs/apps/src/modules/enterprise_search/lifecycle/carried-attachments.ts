import { NextFunction, Response } from 'express';
import { z } from 'zod/v3';
import { BadRequestError } from '../../../libs/errors/http.errors';
import type { AuthenticatedServiceRequest } from '../../../libs/middlewares/types';
import { getConversationRepository } from '../../../libs/repositories/conversation';

/** As many ids as the connectors service's abandoned-upload sweep reads in one page. */
export const CARRIED_ATTACHMENTS_MAX = 200;

const carriedSchema = z
  .object({
    recordIds: z
      .array(z.string().min(1).max(128))
      .min(1)
      .max(CARRIED_ATTACHMENTS_MAX),
  })
  .strict();

/**
 * The connectors service's abandoned-upload sweep (D14) asks which of the token's org's chat uploads a message carries,
 * a deleted conversation's included (those go with its purge). The org is the token's, never the body's.
 */
export async function carriedAttachments(
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    const orgId = req.tokenPayload?.orgId;
    if (typeof orgId !== 'string' || orgId === '')
      throw new BadRequestError('Service token must carry orgId');
    const body = carriedSchema.safeParse(req.body);
    if (!body.success) throw new BadRequestError('Invalid request payload');
    const carried = await getConversationRepository().listCarriedAttachments(
      orgId,
      body.data.recordIds,
    );
    res.status(200).json({ carried });
  } catch (error) {
    next(error);
  }
}
