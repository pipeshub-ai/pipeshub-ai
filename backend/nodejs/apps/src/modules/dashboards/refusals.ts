import type { NextFunction, Request, Response } from 'express';
import { withLogMessage } from '../../libs/errors/base.error';
import {
  BadRequestError,
  ConflictError,
  HttpError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../libs/errors/http.errors';
import { ValidationError } from '../../libs/errors/validation.error';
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
  for (const said of [metadata, error] as Array<object | undefined>)
    for (const name of ['relayedDetails', 'fieldErrors', 'errors'])
      if (said && Object.hasOwn(said, name))
        Object.defineProperty(said, name, { enumerable: false });
  return withLogMessage(error, logMessage);
}

/**
 * For somebody a dashboard is shared with: a refusal of the query service can quote the definition, such as the name of a query,
 * which no reader is told. They get its status, its code and when to ask again.
 */
export function codeAlone(error: unknown): unknown {
  if (!(error instanceof HttpError)) return error;
  const { metadata } = error as { metadata?: Record<string, unknown> };
  delete metadata?.relayedDetails;
  delete metadata?.fieldErrors;
  error.message = 'This dashboard could not be read just now.';
  return error;
}

/** The same for a dashboard of somebody else, of another organisation, for none and for an id that is no id. */
export const dashboardNotFound = (): NotFoundError =>
  new NotFoundError('Dashboard not found');

export const newerVersion = (): ConflictError =>
  new ConflictError(
    'This dashboard was saved by a newer version of PipesHub.',
    { reasonCode: 'newer_version' },
  );

/** Nobody could say whether this person can see what it names. */
export const namesUnread = (): ServiceUnavailableError =>
  new ServiceUnavailableError(
    'What this dashboard names could not be read now. Try again in a minute.',
    { reasonCode: 'unavailable' },
  );

export const refusedDefinition = (refusal: Refusal): BadRequestError =>
  forTheClientOnly(
    new BadRequestError(
      'This dashboard says something that is not understood.',
      { reasonCode: 'definition_refused', relayedDetails: { refusal } },
    ),
    `Dashboard definition refused: ${refusal.code}`,
  );

/**
 * After every route: the checks they share name the place in the request, and a query's name can stand there. The log gets
 * their codes alone.
 */
export function quietValidation(
  error: unknown,
  _req: Request,
  _res: Response,
  next: NextFunction,
): void {
  if (!(error instanceof ValidationError)) {
    next(error);
    return;
  }
  const codes = [...new Set(error.errors.map(({ code }) => code))].sort();
  next(
    forTheClientOnly(error, `Dashboard request refused: ${codes.join(', ')}`),
  );
}
