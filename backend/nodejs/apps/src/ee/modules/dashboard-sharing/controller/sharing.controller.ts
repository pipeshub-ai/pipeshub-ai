// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { getDashboardSharing } from '../../../../libs/edition/dashboard-sharing';
import {
  ConflictError,
  ForbiddenError,
  UnprocessableEntityError,
} from '../../../../libs/errors/http.errors';
import {
  getDashboardRepository,
  MAX_SHARES,
} from '../../../../libs/repositories/dashboard';
import { audit } from '../../../../libs/services/audit';
import { isReplicaSet } from '../../../../libs/utils/replica-set';
import {
  changedMeanwhile,
  handle,
  idIn,
  newerVersion,
  notTheirs,
  paginationOf,
  shownAfterChange,
  type Handler,
} from '../../../../modules/dashboards/controller/answers';
import type {
  PeopleBody,
  SharedQuery,
} from '../../../../modules/dashboards/validators/dashboards.validators';
import {
  DASHBOARD_SHARED,
  DASHBOARD_SHARING_STOPPED,
  notifyAboutDashboard,
} from '../../../../modules/notification/registry/dashboard-events';
import { shareWith } from '../services/sharing';

export type SharingController = Record<
  'share' | 'unshare' | 'listShared' | 'adminUnshare',
  Handler
>;

/** Only giving needs the licence. Taking off, and an administrator's look and stop, work whatever it says. */
const needsLicence = async (): Promise<void> => {
  if (await getDashboardSharing().available()) return;
  throw new ForbiddenError(
    'Sharing dashboards is not available: the license here does not cover it, or this installation has more users than its license covers. Ask an admin to check the License page.',
    { reasonCode: 'sharing_not_licensed' },
  );
};

export const createSharingController = (): SharingController => ({
  /** Gives more people the right to read it. The version is the one whose words the owner was shown. */
  share: handle(async (person, req, res) => {
    const id = idIn(req);
    const { people, ...expected } = req.body as PeopleBody;
    await needsLicence();
    const shared = await shareWith(
      person,
      id,
      expected,
      people,
      isReplicaSet(),
    );
    if (shared === null) throw notTheirs('share', id);
    if (shared === 'conflict') throw changedMeanwhile();
    if (shared === 'newer-version') throw newerVersion();
    if (shared === 'too-many')
      throw new ConflictError(
        `A dashboard can be shared with ${String(MAX_SHARES)} people at most.`,
        { reasonCode: 'too_many_readers' },
      );
    if (shared === 'not-members')
      throw new UnprocessableEntityError(
        'One of these people is no member of your organization any more. Choose them again.',
        { reasonCode: 'not_members' },
      );
    audit('dashboard.share', {
      target: id,
      outcome: 'success',
      version: shared.dashboard.version,
      count: people.length,
    });
    await notifyAboutDashboard(
      DASHBOARD_SHARED,
      person.orgId,
      id,
      shared.added,
    );
    res.json(await shownAfterChange(shared.dashboard));
  }),

  /** Ends at their next request. Copies they made stay theirs. */
  unshare: handle(async (person, req, res) => {
    const id = idIn(req);
    const { people, ...expected } = req.body as PeopleBody;
    const left = await getDashboardRepository().setShares(
      person,
      id,
      expected,
      { remove: people.map((p) => ({ type: 'user', id: p })) },
    );
    if (left === null) throw notTheirs('unshare', id);
    if (left === 'conflict' || left === 'too-many') throw changedMeanwhile();
    audit('dashboard.unshare', {
      target: id,
      outcome: 'success',
      version: left.version,
      count: people.length,
    });
    res.json(await shownAfterChange(left));
  }),

  /** For an administrator: that somebody shares, with how many and since when. Never a word of what. */
  listShared: handle(async (person, req, res) => {
    const { owner, page, limit } = req.query as unknown as SharedQuery;
    const { rows, total } = await getDashboardRepository().listShared(
      person.orgId,
      owner,
      { skip: (page - 1) * limit, limit },
    );
    res.json({
      items: rows.map((r) => ({
        id: r._id,
        owner: { id: r.ownerUserId },
        readers: r.readers,
        changedAt: r.changedAt,
      })),
      pagination: paginationOf(page, limit, total),
    });
  }),

  adminUnshare: handle(async (person, req, res) => {
    const id = idIn(req);
    const stopped = await getDashboardRepository().unshareAll(
      person.orgId,
      id,
      person.userId,
    );
    if (!stopped) throw notTheirs('admin_unshare', id);
    audit('dashboard.admin_unshare', {
      target: id,
      outcome: 'success',
      count: stopped.readers,
    });
    if (stopped.ownerUserId !== person.userId.toLowerCase())
      await notifyAboutDashboard(DASHBOARD_SHARING_STOPPED, person.orgId, id, [
        stopped.ownerUserId,
      ]);
    res.json({ id, readersRemoved: stopped.readers });
  }),
});
