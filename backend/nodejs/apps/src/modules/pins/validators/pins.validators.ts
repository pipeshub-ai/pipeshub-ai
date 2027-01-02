import { z } from 'zod';

/**
 * The address names the item and the session the person, so a body could only claim to be about somebody else: any field is refused.
 * The kind and the id are not checked here: a 400 would tell an id that is none from an item that is closed.
 */
export const pinItemSchema = z.object({
  body: z.object({}).strict().optional(),
});
