import {
  readerForm,
  resultsForm,
} from '../../../ee/modules/dashboard-sharing/reader-form';
import { readersSeeChanges } from '../../../ee/modules/dashboard-sharing/services/audience';
import { leaveTimeOutOfLogs } from '../../../libs/context/request-context';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import {
  ConflictError,
  ServiceUnavailableError,
  UnprocessableEntityError,
} from '../../../libs/errors/http.errors';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  getDashboardRepository,
  MAX_DASHBOARDS,
  type DashboardDto,
  type DashboardPerson,
  type ExpectedState,
  type MadeDashboard,
  type OpenDashboard,
} from '../../../libs/repositories/dashboard';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import { audit } from '../../../libs/services/audit';
import { getIdempotencyKey } from '../../storage/utils/idempotency';
import {
  queryKeys,
  type DashboardDefinition,
  type DefinitionData,
  type StoredQuery,
} from '../contract/reader';
import { principalsOf } from '../principals';
import { ownWords } from '../owner-form';
import { codeAlone } from '../refusals';
import {
  NOT_ASKED,
  sightOf,
  withheldFrom,
  withoutUnseen,
  type KeySight,
  type Withheld,
} from '../services/key-sight';
import { definitionToCopy, makeCopy } from '../services/copying';
import { proposalsInChats } from '../services/proposal-origin';
import {
  notNow,
  type TileDescription,
  type TileService,
} from '../services/tile-service';
import type {
  CopyBody,
  CreateBody,
  ListQuery,
  PreviewBody,
  RestoreBody,
  ResultsBody,
  SaveBody,
  TakeOutBody,
} from '../validators/dashboards.validators';

import {
  changedMeanwhile,
  handle,
  idIn,
  namesOf,
  newerVersion,
  notTheirs,
  paginationOf,
  shown,
  shownAfterChange,
  shownWithReaders,
  type Handler,
} from './answers';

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

/** Read after the save, for its audit line alone: neither kept with the dashboard nor told to anybody. */
const origins = proposalsInChats(getConversationRepository);

/** The dashboard as this person may have it now: theirs, or shared with them. Read again at every request. */
const openedBy = async (
  person: DashboardPerson,
  id: string,
): Promise<OpenDashboard> => {
  const found = await getDashboardRepository().findOpenable(
    { ...person, principals: await principalsOf(person) },
    id,
  );
  if (!found) throw notTheirs('open', id);
  return found;
};

const namesByKey = (query: StoredQuery | undefined): boolean =>
  query !== undefined && queryKeys(query).length > 0;

/** Whether it names a person, a container or a parent anywhere, also for a tile that only a newer version knows. */
const holdsKeys = ({ queries }: DefinitionData): boolean =>
  Object.values(queries).some(namesByKey);

/** Whether one of these tiles counts by one. */
const countByKey = (data: DefinitionData, tiles: readonly string[]): boolean =>
  data.tiles.some(
    ({ id, query }) =>
      query !== undefined &&
      tiles.includes(id) &&
      namesByKey(data.queries[query]),
  );

const mayReadRecords = ({ user }: AuthenticatedUserRequest): boolean =>
  user?.isOAuth !== true ||
  ((user.oauthScopes ?? []) as string[]).includes(OAuthScopeNames.KB_READ);

export type DashboardsController = Record<
  | 'capabilities'
  | 'list'
  | 'open'
  | 'create'
  | 'copy'
  | 'takeOutUnseen'
  | 'save'
  | 'versions'
  | 'restore'
  | 'remove'
  | 'results'
  | 'preview',
  Handler
>;

export function createDashboardsController(
  tiles: TileService,
): DashboardsController {
  /** One more dashboard of this person, or the one this key made before. */
  const madeOr = (
    made: MadeDashboard | 'key-reused' | 'too-many',
  ): MadeDashboard => {
    if (made === 'key-reused')
      throw new UnprocessableEntityError(
        'Idempotency-Key was already used for a different request',
      );
    if (made === 'too-many')
      throw new ConflictError(
        `You have ${String(MAX_DASHBOARDS)} dashboards, the most one person can have. Delete one to make another.`,
        { reasonCode: 'too_many_dashboards' },
      );
    return made;
  };

  /** The one way to a next version: refused when somebody reads it and their yes is missing. */
  const saveAs = async (
    person: DashboardPerson,
    req: AuthenticatedUserRequest,
    save: {
      id: string;
      expected: ExpectedState;
      definition: unknown;
      confirmed: boolean;
    },
    act: 'save' | 'restore' = 'save',
  ): Promise<DashboardDto> => {
    const { id, expected, definition, confirmed } = save;
    const saved = await getDashboardRepository().saveVersion(
      person,
      id,
      expected,
      definition,
      confirmed,
    );
    if (saved === null) throw notTheirs(act, id);
    if (saved === 'conflict') throw changedMeanwhile();
    if ('unconfirmed' in saved)
      throw await readersSeeChanges(
        tiles,
        req,
        { definition, shareRevision: expected.shareRevision },
        saved,
      );
    return saved;
  };

  /**
   * The definition without the keys this person cannot see now, with the mark in their place; `whole`: they see them all.
   * Refused when that is not known, or when a part of it is from a newer version and would be lost.
   */
  const cutToSight = async (
    req: AuthenticatedUserRequest,
    definition: DashboardDefinition | null,
  ): Promise<{ data: DefinitionData; sight: KeySight; whole: boolean }> => {
    if (!definition || definition.unsupported.size > 0) throw newerVersion();
    const { data } = definition;
    if (!holdsKeys(data)) return { data, sight: NOT_ASKED, whole: true };
    leaveTimeOutOfLogs();
    // The names do not depend on the zone.
    const sight = sightOf(
      await tiles.describe(req, { definition: data, timezone: 'UTC' }),
    );
    const cut = withoutUnseen(data, sight);
    if (cut === null)
      throw new ServiceUnavailableError(
        'What this dashboard names could not be read now. Try again in a minute.',
        { reasonCode: 'unavailable' },
      );
    return { data: cut, sight, whole: withheldFrom(data, sight) === null };
  };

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
      const { rows, total } = await getDashboardRepository().list(
        { ...person, principals: await principalsOf(person) },
        { skip: (page - 1) * limit, limit, search },
      );
      const names = await namesOf(
        person.orgId,
        rows.map((r) => r.ownerUserId).filter((id) => id !== person.userId),
      );
      res.json({
        items: rows.map((r) => ({
          id: r._id,
          title: r.title,
          savedAt: r.savedAt,
          // How many read it is for its owner alone.
          ...(r.ownerUserId === person.userId.toLowerCase()
            ? { relation: 'owner', readers: r.readers }
            : {
                relation: 'reader',
                owner: { name: names.get(r.ownerUserId) ?? null },
              }),
        })),
        pagination: paginationOf(page, limit, total),
      });
    }),

    /**
     * With what each tile counts, in words; without them for a token that may not read records, and while the query service
     * cannot say them: what a person kept can always be seen, and deleted.
     */
    open: handle(async (person, req, res) => {
      const id = idIn(req);
      const found = await openedBy(person, id);
      const { definition } = found.dashboard;
      let description: TileDescription | null = null;
      let descriptionReason: ReturnType<typeof notNow>;
      if (definition && mayReadRecords(req)) {
        const { data } = definition;
        if (holdsKeys(data)) leaveTimeOutOfLogs();
        try {
          description = await tiles.describe(req, {
            definition: data,
            timezone: req.query.timezone,
          });
        } catch (error) {
          descriptionReason = notNow(error);
          if (descriptionReason === undefined)
            throw found.relation === 'owner' ? error : codeAlone(error);
        }
      }
      if (found.relation === 'owner') {
        const own = await shownWithReaders(
          found.dashboard,
          sightOf(description),
        );
        res.json({
          ...own,
          description: ownWords(description, own.withheld as Withheld | null),
          descriptionReason,
        });
        return;
      }
      const { orgId, ownerUserId } = found.dashboard;
      const names = await namesOf(orgId, [ownerUserId]);
      res.json({
        ...readerForm(
          found.dashboard,
          description,
          names.get(ownerUserId) ?? null,
        ),
        descriptionReason,
      });
    }),

    create: handle(async (person, req, res) => {
      const { definition, suggestedIn } = req.body as CreateBody;
      const made = madeOr(
        await getDashboardRepository().create({
          owner: person,
          definition,
          repeatKey: getIdempotencyKey(req),
        }),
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
      res.status(201).json({
        ...(await shown(made)),
        ...(made.repeated && { repeated: true }),
      });
    }),

    /**
     * The asker's own from now on, of the words they were shown. Where it named something they cannot see stands the
     * contract's mark, never nothing: without a filter it would count more.
     */
    copy: handle(async (person, req, res) => {
      const id = idIn(req);
      const { version } = req.body as CopyBody;
      const { dashboard: found, relation } = await openedBy(person, id);
      if (found.version !== version) throw changedMeanwhile();
      const { data, sight } = await cutToSight(req, found.definition).catch(
        (error: unknown) => {
          throw relation === 'owner' ? error : codeAlone(error);
        },
      );
      const made = await makeCopy(
        person,
        { id, version },
        {
          definition: definitionToCopy(data),
          repeatKey: getIdempotencyKey(req),
        },
        isReplicaSet(),
      );
      if (made === null) throw notTheirs('open', id);
      if (made === 'conflict') throw changedMeanwhile();
      const mine = madeOr(made);
      if (!mine.repeated)
        audit('dashboard.create', {
          target: mine._id,
          outcome: 'success',
          version: mine.version,
          origin: 'copy',
        });
      res.status(201).json({
        ...(await shown(mine, sight)),
        ...(mine.repeated && { repeated: true }),
      });
    }),

    /** The owner's own act to edit again what names something they cannot see: one save with the mark in its place. */
    takeOutUnseen: handle(async (person, req, res) => {
      const id = idIn(req);
      const { confirmAudience, ...expected } = req.body as TakeOutBody;
      const found = await getDashboardRepository().findOpenable(person, id);
      if (found?.relation !== 'owner') throw notTheirs('save', id);
      const { version, shareRevision, definition } = found.dashboard;
      if (
        version !== expected.version ||
        shareRevision !== expected.shareRevision
      )
        throw changedMeanwhile();
      const { data, sight, whole } = await cutToSight(req, definition);
      if (whole) {
        res.json(await shownWithReaders(found.dashboard, sight));
        return;
      }
      const saved = await saveAs(person, req, {
        id,
        expected,
        definition: data,
        confirmed: confirmAudience === shareRevision,
      });
      audit('dashboard.save', {
        target: saved._id,
        outcome: 'success',
        version: saved.version,
        origin: 'page',
      });
      res.json(await shownAfterChange(saved, sight));
    }),

    save: handle(async (person, req, res) => {
      const id = idIn(req);
      const {
        definition,
        version,
        shareRevision,
        confirmAudience,
        suggestedIn,
      } = req.body as SaveBody;
      const saved = await saveAs(person, req, {
        id,
        expected: { version, shareRevision },
        definition,
        // A word given for another list of readers is none for this one.
        confirmed: confirmAudience === shareRevision,
      });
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
      res.json(await shownAfterChange(saved));
    }),

    /** What it was before, the version of now first. For its owner alone: who else reads it reads the one of now. */
    versions: handle(async (person, req, res) => {
      const id = idIn(req);
      const kept = await getDashboardRepository().history(person, id);
      if (kept.length === 0) throw notTheirs('open', id);
      res.json({
        items: kept.map(({ version, title, savedAt }) => ({
          version,
          title,
          savedAt,
        })),
      });
    }),

    /** Saves an earlier version once more, as the next one: nothing is lost, and it can be taken back the same way. */
    restore: handle(async (person, req, res) => {
      const id = idIn(req);
      const { restore, confirmAudience, ...expected } = req.body as RestoreBody;
      const repository = getDashboardRepository();
      const kept = await repository.findVersion(person, id, restore);
      if (!kept) {
        const found = await repository.findOpenable(person, id);
        if (found?.relation !== 'owner') throw notTheirs('restore', id);
        throw new ConflictError('This version is no longer kept.', {
          reasonCode: 'version_not_kept',
        });
      }
      const { definition } = kept;
      // Of a tile it does not know this version holds the id alone: a save would lose the rest.
      if (!definition || definition.unsupported.size > 0) throw newerVersion();
      const saved = await saveAs(
        person,
        req,
        {
          id,
          expected,
          definition: definition.data,
          confirmed: confirmAudience === expected.shareRevision,
        },
        'restore',
      );
      audit('dashboard.restore', {
        target: saved._id,
        outcome: 'success',
        version: saved.version,
      });
      res.json(await shownAfterChange(saved));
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
      const { dashboard: found, relation } = await openedBy(person, id);
      if (found.version !== version) throw changedMeanwhile();
      if (!found.definition) throw newerVersion();
      const { data } = found.definition;
      if (countByKey(data, ask.tiles)) leaveTimeOutOfLogs();
      const answer = await tiles
        .evaluate(req, { ...ask, definition: data, dashboardId: found._id })
        .catch((error: unknown) => {
          throw relation === 'owner' ? error : codeAlone(error);
        });
      res.json(relation === 'owner' ? answer : resultsForm(answer));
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
