import { withLogMessage } from '../../libs/errors/base.error';
import { BadRequestError } from '../../libs/errors/http.errors';
import type { Refusal } from './contract/reader';

/**
 * Leaves out of the log what a refusal says to the person: where a definition is wrong can be told only with the author's own
 * words, such as the name of a query. The client still gets the sentence and the details.
 */
export function forTheClientOnly<E extends Error>(
  error: E,
  logMessage: string,
): E {
  const { metadata } = error as { metadata?: Record<string, unknown> };
  for (const name of ['relayedDetails', 'fieldErrors'])
    if (metadata?.[name] !== undefined)
      Object.defineProperty(metadata, name, { enumerable: false });
  return withLogMessage(error, logMessage);
}

export const refusedDefinition = (refusal: Refusal): BadRequestError =>
  forTheClientOnly(
    new BadRequestError(
      'This dashboard says something that is not understood.',
      { reasonCode: 'definition_refused', relayedDetails: { refusal } },
    ),
    `Dashboard definition refused: ${refusal.code}`,
  );
