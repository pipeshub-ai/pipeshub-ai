import type { NextFunction, Response } from 'express';
import { leaveTimeOutOfLogs } from '../../../libs/context/request-context';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import {
  ConflictError,
  NotFoundError,
  UnprocessableEntityError,
} from '../../../libs/errors/http.errors';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  getDashboardRepository,
  MAX_DASHBOARDS,
  type DashboardDto,
  type DashboardPerson,
} from '../../../libs/repositories/dashboard';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { audit } from '../../../libs/services/audit';
import { getIdempotencyKey } from '../../storage/utils/idempotency';
import {
  DefinitionRefused,
  queryKeys,
  type DefinitionData,
} from '../contract/reader';
import { personOf } from '../middlewares/require-person.middleware';
import { refusedDefinition } from '../refusals';
import { proposalsInChats } from '../services/proposal-origin';
import {
  notNow,
  type TileDescription,
  type TileService,
} from '../services/tile-service';
import type {
  CreateBody,
  ListQuery,
  PreviewBody,
  ResultsBody,
  SaveBody,
} from '../validators/dashboards.validators';

/** The same for a dashboard of somebody else, of another organisation, for none and for an id that is no id. */
export const DASHBOARD_NOT_FOUND = 'Dashboard not found';

/** Asks what can be counted for the person at all: every record they can open, by no name. */
export const PROBE = {
  schemaVersion: 1,
  title: 'Records',
  layout: 'grid',
  timezone: 'viewer',
  weekStartsOn: 'monday',
  refreshSeconds: null,
  queries: { all: { where: [] } },
  tiles: [
    {
      id: 't1',
      type: 'number',
      title: 'Records',
      width: 'third',
      query: 'all',
    },
  ],
};

type Handler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

/** Read after the save, for its audit line alone: neither kept with the dashboard nor told to anybody. */
const origins = proposalsInChats(getConversationRepository);

type Act = 'open' | 'save' | 'delete';

const handle =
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

const idIn = (req: AuthenticatedUserRequest): string =>
  (req.params as { dashboardId: string }).dashboardId;

/** The one answer for whatever this person may not have, and the one line that says somebody asked. */
const notTheirs = (act: Act, id: string): NotFoundError => {
  audit(`dashboard.${act}`, {
    target: id,
    outcome: 'failure',
    reason: 'not_found',
  });
  return new NotFoundError(DASHBOARD_NOT_FOUND);
};

const changedMeanwhile = (): ConflictError =>
  new ConflictError('This dashboard has changed since it was opened.', {
    reasonCode: 'version_changed',
  });

const shown = (d: DashboardDto): Record<string, unknown> => ({
  id: d._id,
  version: d.version,
  shareRevision: d.shareRevision,
  definition: d.definition?.data ?? null,
  savedAt: d.savedAt,
  createdAt: d.createdAt,
});

/** Whether one of these tiles, or any of them, counts by a person, a container or a parent. */
const holdsKeys = (data: DefinitionData, tiles?: readonly string[]): boolean =>
  data.tiles.some(({ id, query }) => {
    const asked = query === undefined ? undefined : data.queries[query];
    return (
      asked !== undefined &&
      (tiles === undefined || tiles.includes(id)) &&
      queryKeys(asked).length > 0
    );
  });

const mayReadRecords = ({ user }: AuthenticatedUserRequest): boolean =>
  user?.isOAuth !== true ||
  ((user.oauthScopes ?? []) as string[]).includes(OAuthScopeNames.KB_READ);

export type DashboardsController = Record<
  | 'capabilities'
  | 'list'
  | 'open'
  | 'create'
  | 'save'
  | 'remove'
  | 'results'
  | 'preview',
  Handler
>;

export function createDashboardsController(
  tiles: TileService,
): DashboardsController {
  return {
    /** Whether anything can be counted for this person here, and why not. The query service decides, as for every tile. */
    capabilities: handle(async (_person, req, res) => {
      const said = await tiles.describe(req, {
        definition: PROBE,
        timezone: 'UTC',
      });
      const reasons = said.tiles.flatMap((t) =>
        t.status === 'unsupported' && t.reason !== undefined ? [t.reason] : [],
      );
      res.json({ available: reasons.length === 0, reasons });
    }),

    list: handle(async (person, req, res) => {
      const { search, page, limit } = req.query as unknown as ListQuery;
      const { rows, total } = await getDashboardRepository().list(person, {
        skip: (page - 1) * limit,
        limit,
        search,
      });
      res.json({
        items: rows.map((r) => ({
          id: r._id,
          title: r.title,
          savedAt: r.savedAt,
        })),
        pagination: {
          page,
          limit,
          totalCount: total,
          totalPages: Math.ceil(total / limit),
        },
      });
    }),

    /**
     * With what each tile counts, in words; without them for a token that may not read records, and while the query service
     * cannot say them: what a person kept can always be seen, and deleted.
     */
    open: handle(async (person, req, res) => {
      const id = idIn(req);
      const found = await getDashboardRepository().findOpenable(person, id);
      if (!found) throw notTheirs('open', id);
      let description: TileDescription | null = null;
      let descriptionReason: ReturnType<typeof notNow>;
      if (found.definition && mayReadRecords(req)) {
        const { data } = found.definition;
        if (holdsKeys(data)) leaveTimeOutOfLogs();
        try {
          description = await tiles.describe(req, {
            definition: data,
            timezone: req.query.timezone,
          });
        } catch (error) {
          descriptionReason = notNow(error);
          if (descriptionReason === undefined) throw error;
        }
      }
      res.json({ ...shown(found), description, descriptionReason });
    }),

    create: handle(async (person, req, res) => {
      const { definition, suggestedIn } = req.body as CreateBody;
      const made = await getDashboardRepository().create({
        owner: person,
        definition,
        repeatKey: getIdempotencyKey(req),
      });
      if (made === 'key-reused')
        throw new UnprocessableEntityError(
          'Idempotency-Key was already used for a different request',
        );
      if (made === 'too-many')
        throw new ConflictError(
          `One person can make ${String(MAX_DASHBOARDS)} dashboards, and you have as many. Delete some to make another.`,
          { reasonCode: 'too_many_dashboards' },
        );
      // One line for one dashboard: a request sent again made nothing.
      if (!made.repeated)
        audit('dashboard.create', {
          target: made._id,
          outcome: 'success',
          version: made.version,
          origin: await origins.originOf({
            ...suggestedIn,
            ...person,
            definition,
          }),
        });
      res
        .status(201)
        .json({ ...shown(made), ...(made.repeated && { repeated: true }) });
    }),

    save: handle(async (person, req, res) => {
      const id = idIn(req);
      const { definition, version, shareRevision, suggestedIn } =
        req.body as SaveBody;
      const saved = await getDashboardRepository().saveVersion(
        person,
        id,
        { version, shareRevision },
        definition,
      );
      if (saved === null) throw notTheirs('save', id);
      if (saved === 'conflict') throw changedMeanwhile();
      audit('dashboard.save', {
        target: saved._id,
        outcome: 'success',
        version: saved.version,
        origin: await origins.originOf({
          ...suggestedIn,
          ...person,
          dashboardId: saved._id,
          definition,
        }),
      });
      res.json(shown(saved));
    }),

    remove: handle(async (person, req, res) => {
      const id = idIn(req);
      if (!(await getDashboardRepository().remove(person, id)))
        throw notTheirs('delete', id);
      audit('dashboard.delete', { target: id, outcome: 'success' });
      res.status(204).end();
    }),

    /** What the tiles of a stored dashboard show now: its stored definition is counted, never one that was sent. */
    results: handle(async (person, req, res) => {
      const id = idIn(req);
      const { version, ...ask } = req.body as ResultsBody;
      const found = await getDashboardRepository().findOpenable(person, id);
      if (!found) throw notTheirs('open', id);
      if (found.version !== version) throw changedMeanwhile();
      if (!found.definition)
        throw new ConflictError(
          'This dashboard was saved by a newer version of PipesHub.',
          { reasonCode: 'newer_version' },
        );
      const { data } = found.definition;
      if (holdsKeys(data, ask.tiles)) leaveTimeOutOfLogs();
      res.json(
        await tiles.evaluate(req, {
          ...ask,
          definition: data,
          dashboardId: found._id,
        }),
      );
    }),

    /** The same for a definition that is not stored: what its tiles count in words or, for the tiles named, what they show. */
    preview: handle(async (_person, req, res) => {
      const {
        definition,
        timezone,
        tiles: asked,
        ...rest
      } = req.body as PreviewBody;
      // It was read by nobody yet, so it may hold keys.
      leaveTimeOutOfLogs();
      const draft = { definition, timezone, draft: true };
      res.json(
        await (asked === undefined
          ? tiles.describe(req, draft)
          : tiles.evaluate(req, { ...rest, ...draft, tiles: asked })),
      );
    }),
  };
}
