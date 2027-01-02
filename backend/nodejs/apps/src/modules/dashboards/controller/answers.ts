import type { NextFunction, Response } from 'express';
import { getDashboardSharing } from '../../../libs/edition/dashboard-sharing';
import { ConflictError, NotFoundError } from '../../../libs/errors/http.errors';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import type {
  DashboardDto,
  DashboardPerson,
} from '../../../libs/repositories/dashboard';
import { getUserRepository } from '../../../libs/repositories/user';
import { audit } from '../../../libs/services/audit';
import { Logger } from '../../../libs/services/logger.service';
import { DefinitionRefused } from '../contract/reader';
import { personOf } from '../middlewares/require-person.middleware';
import { ownDefinition } from '../owner-form';
import { refusedDefinition } from '../refusals';
import { NOT_ASKED, type KeySight } from '../services/key-sight';

const logger = Logger.getInstance({ service: 'Dashboards' });

/** The same for a dashboard of somebody else, of another organisation, for none and for an id that is no id. */
export const DASHBOARD_NOT_FOUND = 'Dashboard not found';

export type Handler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

export type Act =
  | 'open'
  | 'save'
  | 'restore'
  | 'delete'
  | 'share'
  | 'unshare'
  | 'admin_unshare';

export const paginationOf = (
  page: number,
  limit: number,
  totalCount: number,
): Record<string, number> => ({
  page,
  limit,
  totalCount,
  totalPages: Math.ceil(totalCount / limit),
});

export const handle =
  (
    run: (
      person: DashboardPerson,
      req: AuthenticatedUserRequest,
      res: Response,
    ) => Promise<void>,
  ): Handler =>
  async (req, res, next) => {
    try {
      await run(personOf(req), req, res);
    } catch (error) {
      next(
        error instanceof DefinitionRefused
          ? refusedDefinition(error.refusal)
          : error,
      );
    }
  };

export const idIn = (req: AuthenticatedUserRequest): string =>
  (req.params as { dashboardId: string }).dashboardId;

/** The one answer for whatever this person may not have, and the one line that says somebody asked. */
export const notTheirs = (act: Act, id: string): NotFoundError => {
  audit(`dashboard.${act}`, {
    target: id,
    outcome: 'failure',
    reason: 'not_found',
  });
  return new NotFoundError(DASHBOARD_NOT_FOUND);
};

export const changedMeanwhile = (): ConflictError =>
  new ConflictError('This dashboard has changed since it was opened.', {
    reasonCode: 'version_changed',
  });

export const newerVersion = (): ConflictError =>
  new ConflictError(
    'This dashboard was saved by a newer version of PipesHub.',
    { reasonCode: 'newer_version' },
  );

/** For its owner. Its keys go out only as far as this answer asked what they can see (`sight`). */
export const shown = async (
  d: DashboardDto,
  sight: KeySight = NOT_ASKED,
): Promise<Record<string, unknown>> => ({
  id: d._id,
  relation: 'owner',
  version: d.version,
  shareRevision: d.shareRevision,
  ...ownDefinition(d.definition?.data ?? null, sight),
  savedAt: d.savedAt,
  createdAt: d.createdAt,
  // While it is not, nobody but the owner opens this, whoever stands among the readers.
  sharingAvailable: await getDashboardSharing().available(),
});

/** The names of live people, by id: whoever has left has none. */
export const namesOf = async (
  orgId: string,
  ids: string[],
): Promise<Map<string, string>> => {
  if (ids.length === 0) return new Map();
  const people = await getUserRepository().listNamesByIds(orgId, [
    ...new Set(ids),
  ]);
  return new Map(
    people.flatMap((p) => (p.fullName ? [[p._id, p.fullName] as const] : [])),
  );
};

/** For the owner: with who reads it, and who stopped that. */
export const shownWithReaders = async (
  d: DashboardDto,
  sight?: KeySight,
): Promise<Record<string, unknown>> => {
  const { sharingStopped: stopped } = d;
  const readers = d.shares.filter((s) => s.principal.id !== d.ownerUserId);
  const names = await namesOf(d.orgId, [
    ...readers.map((s) => s.principal.id),
    ...(stopped?.by ? [stopped.by] : []),
  ]);
  return {
    ...(await shown(d, sight)),
    readers: readers.map(({ principal, sharedAt }) => ({
      ...principal,
      name: names.get(principal.id) ?? null,
      since: sharedAt,
    })),
    sharingStopped: stopped && {
      by: stopped.by === null ? null : (names.get(stopped.by) ?? null),
      at: stopped.at,
    },
    ownedSince: d.ownedSince,
  };
};

/**
 * For the owner once a change is stored, which is then never answered with a failure: where the names cannot be read, the
 * readers stay out, and the page opens the dashboard again.
 */
export const shownAfterChange = (
  d: DashboardDto,
  sight?: KeySight,
): Promise<Record<string, unknown>> =>
  shownWithReaders(d, sight).catch((error: unknown) => {
    logger.warn('dashboard.readers_unread', {
      error_type: error instanceof Error ? error.name : typeof error,
    });
    return shown(d, sight);
  });
