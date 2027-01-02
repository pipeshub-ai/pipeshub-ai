import type { NextFunction, RequestHandler, Response } from 'express';
import {
  AppSessionRequiredError,
  fromTheApp,
} from '../../../libs/middlewares/require-app-session.middleware';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { getDashboardRepository } from '../../../libs/repositories/dashboard';
import { ConflictError, NotFoundError } from '../../../libs/errors/http.errors';
import { audit } from '../../../libs/services/audit';
import { DASHBOARDS_AVAILABLE } from '../availability';
import type { DefinitionData } from '../contract/reader';
import { DashboardsFeature } from '../feature';
import { namesUnread, newerVersion } from '../refusals';
import {
  askSight,
  holdsKeys,
  withheldFrom,
  type KeySight,
} from '../services/key-sight';
import { notNow, type TileService } from '../services/tile-service';
import { livePersonOf } from './require-person.middleware';

/** What a chat turn is handed of the dashboard it is about to change. */
export interface AttachedDashboard {
  id: string;
  /** The version read for this turn: a save of what comes of it says it was made from this one. */
  version: number;
  definition: DefinitionData;
}

const ATTACHED = 'attachedDashboard';

/** The dashboard of this turn as the AI backend is sent it; nothing for a turn without one. Never read from the body. */
export const attachedDashboardPayload = (
  res: Response,
): { dashboard?: AttachedDashboard } => {
  const dashboard = (res.locals as Record<string, unknown> | undefined)?.[
    ATTACHED
  ] as AttachedDashboard | undefined;
  return dashboard === undefined ? {} : { dashboard };
};

/** Says which of the two is not there: the chat of the turn answers 404 as well. */
const noSuchDashboard = (): NotFoundError =>
  new NotFoundError('Dashboard not found', {
    reasonCode: 'dashboard_not_found',
  });

const notVisible = (): ConflictError =>
  new ConflictError(
    'This dashboard names something you can no longer see. Take that out of it first.',
    { reasonCode: 'not_all_visible' },
  );

/**
 * For a chat turn whose body names a dashboard (`dashboardId`): reads it as the person who asks, before anything of the turn is
 * stored or streamed. Only its owner is given it, and whole or not at all, since what comes back is saved in its place: one
 * that names what they cannot see is refused, for the model would be told it. Runs after `authenticate` and the route's checks.
 */
export const attachDashboard = (
  tiles: Pick<TileService, 'describe'>,
  available: boolean = DASHBOARDS_AVAILABLE,
): RequestHandler => {
  const sightNow = async (
    req: AuthenticatedUserRequest,
    data: DefinitionData,
  ): Promise<KeySight> => {
    try {
      return await askSight(tiles, req, data);
    } catch (error) {
      // Away is one refusal, however it is away; too many questions and a refusal of this person keep their own.
      throw notNow(error) === 'unavailable' ? namesUnread() : error;
    }
  };
  const read = async (
    req: AuthenticatedUserRequest,
    id: string,
  ): Promise<AttachedDashboard> => {
    if (!fromTheApp(req)) throw new AppSessionRequiredError();
    const person = await livePersonOf(req);
    if (!available || !(await DashboardsFeature.isOn(person.orgId)))
      throw noSuchDashboard();
    // Without principals it knows owners only; the relation is asked all the same.
    const found = await getDashboardRepository().findOpenable(person, id);
    if (found?.relation !== 'owner') {
      audit('dashboard.open', {
        target: id,
        outcome: 'failure',
        reason: 'not_found',
      });
      throw noSuchDashboard();
    }
    const { version, definition } = found.dashboard;
    if (!definition || definition.unsupported.size > 0) throw newerVersion();
    const { data } = definition;
    if (holdsKeys(data)) {
      const withheld = withheldFrom(data, await sightNow(req, data));
      if (withheld === 'unknown') throw namesUnread();
      if (withheld !== null) throw notVisible();
    }
    return { id: found.dashboard._id, version, definition: data };
  };

  return (req, res, next: NextFunction) => {
    const id = (req.body as { dashboardId?: unknown } | undefined)?.dashboardId;
    if (typeof id !== 'string') {
      next();
      return;
    }
    read(req as AuthenticatedUserRequest, id)
      .then((dashboard) => {
        res.locals[ATTACHED] = dashboard;
      })
      .then(() => {
        next();
      }, next);
  };
};
