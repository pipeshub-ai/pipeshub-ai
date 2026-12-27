import mongoose, { QueryFilter } from 'mongoose';
import {
  IProjectDocument,
  Project,
} from '../../../modules/projects/schema/project.schema';
import { ambientOrgId, mapMongoError, sessionOf } from '../mongo';
import { toPlain } from '../plain';
import type { Tx } from '../uow';
import { assertExpected, projectChangedError } from './expected';
import type {
  NewProject,
  ProjectDto,
  ProjectListQuery,
  ProjectMemberInput,
  ProjectMemberRole,
  ProjectPatch,
  ProjectRepository,
} from './types';

const Types = mongoose.Types;
/** Tries of one compared save, when other saves of the project land between its read and its write. */
const UPDATE_ATTEMPTS = 5;
const dto = (row: unknown): ProjectDto => {
  const { accessMark: _, ...project } = toPlain<
    ProjectDto & { accessMark?: string }
  >(row);
  return project;
};
/** Rejects with `VersionConflictError` when another save changed the members since `project` was read. */
const saveMembers = async (project: IProjectDocument): Promise<ProjectDto> => {
  try {
    return dto(await project.save());
  } catch (error) {
    throw mapMongoError(error);
  }
};

/**
 * Filter clauses matching projects where the person is a member directly or
 * through a team. `$elemMatch` keeps type and id on the same member row. Team
 * ids are graph id strings and are matched as stored.
 */
function memberClauses(
  userObjId: mongoose.Types.ObjectId,
  teamIds: string[],
): QueryFilter<IProjectDocument>[] {
  const clauses: QueryFilter<IProjectDocument>[] = [
    {
      members: {
        $elemMatch: { principalType: 'user', principalId: userObjId },
      },
    },
  ];
  if (teamIds.length > 0) {
    clauses.push({
      members: {
        $elemMatch: { principalType: 'team', principalId: { $in: teamIds } },
      },
    });
  }
  return clauses;
}

export class MongoProjectRepository implements ProjectRepository {
  async getLive(id: string): Promise<ProjectDto | null> {
    const row = await Project.findOne({
      _id: id,
      orgId: ambientOrgId(),
      isDeleted: false,
    });
    return row ? dto(row) : null;
  }

  async getDeleted(id: string): Promise<ProjectDto | null> {
    const row = await Project.findOne({
      _id: id,
      orgId: ambientOrgId(),
      isDeleted: true,
    });
    return row ? dto(row) : null;
  }

  async create(
    orgId: string,
    userId: string,
    input: NewProject,
  ): Promise<ProjectDto> {
    const project = new Project({
      orgId: new Types.ObjectId(orgId),
      userId: new Types.ObjectId(userId),
      name: input.name,
      description: input.description,
      icon: input.icon,
      color: input.color,
      instructions: input.instructions,
      knowledgeScope: input.knowledgeScope,
      appliedFilters: input.appliedFilters,
      tools: input.tools,
      linkedKnowledgeBaseId: null,
      members: [],
      lastActivityAt: Date.now(),
    });
    return dto(await project.save());
  }

  async list(
    orgId: string,
    userId: string,
    q: ProjectListQuery,
  ): Promise<{ rows: ProjectDto[]; total: number }> {
    const orgObjId = new Types.ObjectId(orgId);
    const userObjId = new Types.ObjectId(userId);
    const scopeOr: QueryFilter<IProjectDocument>[] = [];
    if (q.scope === 'mine' || q.scope === 'all') {
      scopeOr.push({ userId: userObjId });
    }
    if (q.scope === 'shared' || q.scope === 'all') {
      scopeOr.push(...memberClauses(userObjId, q.teamIds));
    }
    if (q.scope === 'all') {
      scopeOr.push({ visibility: 'org' });
    }

    const filter: QueryFilter<IProjectDocument> = {
      orgId: orgObjId,
      isDeleted: false,
      $or: scopeOr,
    };
    if (q.isArchived !== undefined) {
      // Compare rather than assign so no request-derived value reaches the query.
      // eslint-disable-next-line @typescript-eslint/no-unnecessary-boolean-literal-compare
      filter.isArchived = q.isArchived === true;
    } else if (!q.includeArchived) {
      filter.isArchived = false;
    }
    if (q.search !== undefined && q.search !== '') {
      const escaped = q.search.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      filter.name = { $regex: escaped, $options: 'i' };
    }

    // Pins are per person, so the sort key is computed for this caller.
    const [rows, total] = await Promise.all([
      Project.aggregate<Record<string, unknown>>([
        { $match: filter },
        {
          $addFields: {
            callerPinned: {
              $or: [
                { $in: [userObjId, { $ifNull: ['$pinnedBy', []] }] },
                {
                  $and: [
                    { $eq: ['$isPinned', true] },
                    { $eq: ['$userId', userObjId] },
                  ],
                },
              ],
            },
          },
        },
        { $sort: { callerPinned: -1, lastActivityAt: -1, _id: -1 } },
        { $skip: q.skip },
        { $limit: q.limit },
        { $project: { callerPinned: 0 } },
      ]),
      Project.countDocuments(filter),
    ]);
    return { rows: rows.map(dto), total };
  }

  async update(
    id: string,
    patch: ProjectPatch,
    expected?: ProjectPatch,
    bumpAcl = false,
  ): Promise<ProjectDto | null> {
    for (let attempt = 1; attempt <= UPDATE_ATTEMPTS; attempt++) {
      const project = await Project.findOne({
        _id: id,
        orgId: ambientOrgId(),
        isDeleted: false,
      });
      if (!project) return null;
      if (bumpAcl) project.$inc('aclVersion');
      if (!expected) {
        Object.assign(project, patch);
        return dto(await project.save());
      }
      assertExpected(dto(project), expected);
      Object.assign(project, patch);
      // Saves only at the version just read, and moves it on.
      project.increment();
      try {
        return dto(await project.save());
      } catch (error) {
        // Another save landed in between. It may have changed something else, so what is expected is compared again.
        if (!(error instanceof mongoose.Error.VersionError)) throw error;
      }
    }
    throw projectChangedError();
  }

  async setPinned(
    id: string,
    userId: string,
    pinned: boolean,
    clearLegacyPin: boolean,
  ): Promise<ProjectDto | null> {
    const userObjId = new Types.ObjectId(userId);
    const update = pinned
      ? { $addToSet: { pinnedBy: userObjId } }
      : {
          $pull: { pinnedBy: userObjId },
          ...(clearLegacyPin ? { $set: { isPinned: false } } : {}),
        };
    const row = await Project.findOneAndUpdate(
      { _id: id, orgId: ambientOrgId(), isDeleted: false },
      update,
      { returnDocument: 'after' },
    );
    return row ? dto(row) : null;
  }

  async markDeleted(
    id: string,
    deletedBy: string,
    tx?: Tx,
  ): Promise<ProjectDto | null> {
    const project = await Project.findOne({
      _id: id,
      orgId: ambientOrgId(),
      isDeleted: false,
    });
    if (!project) return null;
    const session = sessionOf(tx);
    project.isDeleted = true;
    project.deletedBy = new Types.ObjectId(deletedBy);
    project.deletedAt = Date.now();
    return dto(await project.save(session ? { session } : undefined));
  }

  async listPurgeable(
    orgId: string,
    deletedBefore: Date,
    deletedSince: Date | null,
    limit: number,
    afterId?: string,
  ): Promise<string[]> {
    // Not updatedAt: removing a person from the org's projects rewrites it on deleted ones too.
    const rows = await Project.find(
      {
        orgId: new Types.ObjectId(orgId),
        isDeleted: true,
        deletedAt: {
          $lte: deletedBefore.getTime(),
          ...(deletedSince ? { $gte: deletedSince.getTime() } : {}),
        },
        ...(afterId ? { _id: { $gt: new Types.ObjectId(afterId) } } : {}),
      },
      { _id: 1 },
    )
      .sort({ _id: 1 })
      .limit(limit)
      .lean()
      .exec();
    return rows.map((r) => String(r._id));
  }

  async dateUndatedDeletes(orgId: string, at: Date): Promise<number> {
    const result = await Project.updateMany(
      {
        orgId: new Types.ObjectId(orgId),
        isDeleted: true,
        deletedAt: { $exists: false },
      },
      { $set: { deletedAt: at.getTime() } },
      { timestamps: false },
    );
    return result.modifiedCount;
  }

  async purge(orgId: string, id: string): Promise<boolean> {
    if (!Types.ObjectId.isValid(id)) return false;
    const result = await Project.deleteOne({
      _id: new Types.ObjectId(id),
      orgId: new Types.ObjectId(orgId),
      isDeleted: true,
    });
    return result.deletedCount === 1;
  }

  async upsertMembers(
    id: string,
    members: ProjectMemberInput[],
    addedBy: string,
    opts: { onlyNew?: boolean; ownerUserId?: string; tx?: Tx } = {},
  ): Promise<ProjectDto | null> {
    const session = sessionOf(opts.tx) ?? null;
    const owned =
      opts.ownerUserId === undefined
        ? {}
        : { userId: new Types.ObjectId(opts.ownerUserId) };
    const project = await Project.findOne(
      { _id: id, orgId: ambientOrgId(), isDeleted: false, ...owned },
      null,
      { session },
    );
    if (!project) return null;
    // The write asks again: the project may pass to someone else after the read.
    project.$where = owned;
    const existingByPrincipal = new Map(
      project.members.map((m) => [
        `${m.principalType}:${m.principalId.toString()}`,
        m,
      ]),
    );
    for (const incoming of members) {
      if (
        incoming.principalType === 'user' &&
        incoming.principalId === project.userId.toString()
      ) {
        continue; // owner is implicit, never a member row
      }
      const key = `${incoming.principalType}:${incoming.principalId}`;
      const existing = existingByPrincipal.get(key);
      if (existing) {
        if (!opts.onlyNew) existing.role = incoming.role;
      } else {
        project.members.push({
          principalType: incoming.principalType,
          principalId:
            incoming.principalType === 'team'
              ? incoming.principalId
              : new Types.ObjectId(incoming.principalId),
          role: incoming.role,
          addedBy: new Types.ObjectId(addedBy),
          addedAt: new Date(),
        });
      }
    }
    // A changed role alone would not move the version, and a removal that read the older members would undo it.
    project.increment();
    try {
      return dto(await project.save({ session }));
    } catch (error) {
      // A save that matched nothing: the project passed on, or someone else changed its members.
      const missed =
        error instanceof mongoose.Error.VersionError ||
        error instanceof mongoose.Error.DocumentNotFoundError;
      if (opts.ownerUserId === undefined || !missed) throw mapMongoError(error);
      const still = await Project.exists({
        _id: id,
        orgId: ambientOrgId(),
        isDeleted: false,
        ...owned,
      }).session(session ?? null);
      if (still) throw mapMongoError(error);
      return null;
    }
  }

  async removeMember(
    id: string,
    principalId: string,
    principalType: 'user' | 'team',
  ): Promise<ProjectDto | null> {
    const project = await Project.findOne({
      _id: id,
      orgId: ambientOrgId(),
      isDeleted: false,
    });
    if (!project) return null;
    project.members = project.members.filter(
      (m) =>
        !(
          m.principalType === principalType &&
          m.principalId.toString() === principalId
        ),
    );
    return saveMembers(project);
  }

  async listWithLinkedKb(
    orgId: string,
    onlyIds?: string[],
  ): Promise<ProjectDto[]> {
    const rows = await Project.find({
      orgId: new Types.ObjectId(orgId),
      isDeleted: false,
      linkedKnowledgeBaseId: { $ne: null },
      ...(onlyIds
        ? {
            _id: {
              $in: onlyIds
                .filter((id) => Types.ObjectId.isValid(id))
                .map((id) => new Types.ObjectId(id)),
            },
          }
        : {}),
    }).sort({ _id: 1 });
    return rows.map(dto);
  }

  async listWithLinkedKbForMember(
    orgId: string,
    userId: string,
  ): Promise<ProjectDto[]> {
    const rows = await Project.find({
      orgId: new Types.ObjectId(orgId),
      isDeleted: false,
      members: {
        $elemMatch: {
          principalType: 'user',
          principalId: new Types.ObjectId(userId),
        },
      },
      linkedKnowledgeBaseId: { $ne: null },
    });
    return rows.map(dto);
  }

  async removeUserFromAll(
    orgId: string,
    userId: string,
    onRemoved?: (projectId: string) => void,
    tx?: Tx,
  ): Promise<string[]> {
    const session = sessionOf(tx);
    const member = {
      principalType: 'user',
      principalId: new Types.ObjectId(userId),
    };
    // `principalId` is Mixed (a team's id is a string), so a user's id is not cast for us. One conditional write per
    // project, so every project the person is pulled from is one it returns (a project they joined meanwhile too).
    const ids: string[] = [];
    for (;;) {
      const row = await Project.findOneAndUpdate(
        { orgId: new Types.ObjectId(orgId), members: { $elemMatch: member } },
        // The version moves, so a save that read the older members is refused and can't bring the person back.
        { $pull: { members: member }, $inc: { __v: 1 } },
        { projection: { _id: 1 }, ...(session ? { session } : {}) },
      ).lean();
      if (!row) return ids;
      ids.push(String(row._id));
      onRemoved?.(String(row._id));
    }
  }

  async bumpAclVersion(orgId: string, ids: string[]): Promise<void> {
    if (ids.length === 0) return;
    await Project.updateMany(
      {
        orgId: new Types.ObjectId(orgId),
        _id: { $in: ids.map((id) => new Types.ObjectId(id)) },
      },
      { $inc: { aclVersion: 1 } },
      { strict: false },
    );
  }

  async transferOwner(
    orgId: string,
    fromUserId: string,
    toUserId: string,
    onlyIds?: string[],
    signal?: AbortSignal,
    tx?: Tx,
    onMemberDropped?: (projectId: string, role: ProjectMemberRole) => void,
  ): Promise<string[]> {
    const session = sessionOf(tx);
    const filter = {
      orgId: new Types.ObjectId(orgId),
      userId: new Types.ObjectId(fromUserId),
      isDeleted: false,
      ...(onlyIds
        ? {
            _id: {
              $in: onlyIds
                .filter((id) => Types.ObjectId.isValid(id))
                .map((id) => new Types.ObjectId(id)),
            },
          }
        : {}),
    };
    const owned = await Project.find(filter, null, { session })
      .select('_id')
      .lean();
    if (owned.length === 0) return [];
    const to = new Types.ObjectId(toUserId);
    const moved: string[] = [];
    // One conditional write per project: a concurrent transfer that moved it first is not reported twice.
    for (const { _id } of owned) {
      signal?.throwIfAborted();
      const before = await Project.findOneAndUpdate(
        { ...filter, _id },
        {
          $set: { userId: to },
          // The owner is implicit, never a member row.
          $pull: { members: { principalType: 'user', principalId: to } },
          $inc: { __v: 1 },
        },
        { returnDocument: 'before', session },
      ).lean();
      if (!before) continue;
      moved.push(String(_id));
      const row = before.members.find(
        (m) => m.principalType === 'user' && String(m.principalId) === toUserId,
      );
      if (row) onMemberDropped?.(String(_id), row.role);
    }
    return moved;
  }

  async listAccessibleIds(
    orgId: string,
    userId: string,
    teamIds: string[],
  ): Promise<string[]> {
    const orgObjId = new Types.ObjectId(orgId);
    const userObjId = new Types.ObjectId(userId);
    const rows = await Project.find(
      {
        orgId: orgObjId,
        isDeleted: false,
        $or: [
          { userId: userObjId },
          ...memberClauses(userObjId, teamIds),
          { visibility: 'org' },
        ],
      },
      { _id: 1 },
    ).lean();
    return rows.map((p) => String(p._id));
  }

  async orgHasTeamMembers(orgId: string): Promise<boolean> {
    const found = await Project.exists({
      orgId: new Types.ObjectId(orgId),
      isDeleted: false,
      'members.principalType': 'team',
    });
    return found !== null;
  }

  async isLiveWithoutTeamMembers(id: string): Promise<boolean> {
    const found = await Project.exists({
      _id: new Types.ObjectId(id),
      orgId: ambientOrgId(),
      isDeleted: false,
      'members.principalType': { $ne: 'team' },
    });
    return found !== null;
  }

  async touchActivity(id: string): Promise<void> {
    await Project.updateOne(
      { _id: new Types.ObjectId(id), orgId: ambientOrgId() },
      { $set: { lastActivityAt: Date.now() } },
    );
  }

  async claimLinkedKb(
    id: string,
    previousKbId: string | null,
    kbId: string,
    sharedAs?: ProjectDto,
  ): Promise<ProjectDto | null> {
    const row = await Project.findOneAndUpdate(
      {
        _id: id,
        orgId: ambientOrgId(),
        linkedKnowledgeBaseId: previousKbId,
        ...(sharedAs && {
          isDeleted: false,
          userId: new Types.ObjectId(sharedAs.userId),
          // An old project may lack either field: private, without members.
          visibility: sharedAs.visibility === 'org' ? 'org' : { $ne: 'org' },
          ...(sharedAs.members.length === 0
            ? { 'members.0': { $exists: false } }
            : {
                members: {
                  $size: sharedAs.members.length,
                  $all: sharedAs.members.map((m) => ({
                    $elemMatch: {
                      // An old member row may lack its type: a user.
                      principalType:
                        m.principalType === 'team' ? 'team' : { $ne: 'team' },
                      principalId:
                        m.principalType === 'team'
                          ? m.principalId
                          : new Types.ObjectId(m.principalId),
                      role: m.role,
                    },
                  })),
                },
              }),
        }),
      },
      { $set: { linkedKnowledgeBaseId: kbId } },
      { returnDocument: 'after' },
    );
    return row ? dto(row) : null;
  }

  async accessMark(id: string): Promise<string | null | undefined> {
    const row = await Project.findOne(
      { _id: id, orgId: ambientOrgId(), isDeleted: false },
      { accessMark: 1 },
    ).lean();
    return row ? (row.accessMark ?? null) : undefined;
  }

  async moveAccessMark(
    id: string,
    from: string | null,
    to: string,
  ): Promise<boolean> {
    const done = await Project.updateOne(
      { _id: id, orgId: ambientOrgId(), isDeleted: false, accessMark: from },
      { $set: { accessMark: to } },
      { timestamps: false },
    );
    return done.matchedCount === 1;
  }

  async listAccessToCheck(
    orgId: string,
    neverChecked: boolean,
    limit: number,
    afterId?: string,
  ): Promise<Array<{ projectId: string; mark: string | null }>> {
    const rows = await Project.find(
      {
        orgId: new Types.ObjectId(orgId),
        isDeleted: false,
        linkedKnowledgeBaseId: { $ne: null },
        accessMark: neverChecked
          ? null
          : {
              $gt: '',
              $not: { $gt: `wait:${String(Date.now())}`, $lt: 'wait;' },
            },
        ...(afterId && { _id: { $gt: new Types.ObjectId(afterId) } }),
      },
      { accessMark: 1 },
    )
      .sort({ _id: 1 })
      .limit(limit)
      .lean();
    return rows.map((r) => ({
      projectId: String(r._id),
      mark: r.accessMark ?? null,
    }));
  }
}
