import { NextFunction, Response } from 'express';
import { BadRequestError } from '../../../libs/errors/http.errors';
import type { AuthenticatedServiceRequest } from '../../../libs/middlewares/types';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { carriedAttachmentsSchema } from '../validators/es_validators';

/**
 * The connectors service's abandoned-upload sweep asks which of the token's org's chat uploads a message carries,
 * a deleted conversation's included (those go with its purge). The org is the token's, never the body's.
 */
export async function carriedAttachments(
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    const orgId: unknown = req.tokenPayload?.orgId;
    if (typeof orgId !== 'string' || orgId === '')
      throw new BadRequestError('Service token must carry orgId');
    const body = carriedAttachmentsSchema.shape.body.safeParse(req.body);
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
