import { Prompt } from '../../../modules/prompt_library/schema/prompt.schema';
import { escapeRegExp } from '../../../utils/escape-regexp';
import { isValidId } from '../ids';
import { toPlain } from '../plain';
import type {
  NewPrompt,
  PromptDto,
  PromptListQuery,
  PromptPatch,
  PromptRepository,
  PromptWriter,
} from './types';

const allValid = (...ids: string[]): boolean =>
  ids.every((id) => isValidId(id));

/** The rows this writer may change; `null` when there are none. */
function writable(writer: PromptWriter): Record<string, unknown> | null {
  const branches = [
    ...(isValidId(writer.userId)
      ? [{ visibility: 'private', createdBy: writer.userId }]
      : []),
    ...(writer.isAdmin ? [{ visibility: 'org' }] : []),
  ];
  return branches.length > 0 ? { $or: branches } : null;
}

const dto = (row: unknown): PromptDto | null =>
  row ? toPlain<PromptDto>(row) : null;

export class MongoPromptRepository implements PromptRepository {
  async create(input: NewPrompt): Promise<PromptDto> {
    const created = await Prompt.create({
      orgId: input.orgId,
      createdBy: input.createdBy,
      title: input.title,
      content: input.content,
      visibility: 'private',
    });
    return toPlain<PromptDto>(created);
  }

  async list(
    orgId: string,
    viewerId: string,
    query: PromptListQuery,
  ): Promise<{ rows: PromptDto[]; total: number }> {
    if (!allValid(orgId, viewerId)) return { rows: [], total: 0 };
    const filter: Record<string, unknown> = {
      orgId,
      ...(query.scope === 'mine'
        ? { createdBy: viewerId }
        : { visibility: 'org' }),
    };
    if (query.search) {
      const text = new RegExp(escapeRegExp(query.search), 'i');
      filter.$or = [{ title: text }, { content: text }];
    }
    const [rows, total] = await Promise.all([
      Prompt.find(filter)
        .sort({ updatedAt: -1, _id: -1 })
        .skip(query.skip)
        .limit(query.limit)
        .lean(),
      Prompt.countDocuments(filter),
    ]);
    return { rows: rows.map((r) => toPlain<PromptDto>(r)), total };
  }

  async findVisible(
    orgId: string,
    viewerId: string,
    id: string,
  ): Promise<PromptDto | null> {
    if (!allValid(orgId, viewerId, id)) return null;
    return dto(
      await Prompt.findOne({
        _id: id,
        orgId,
        $or: [{ createdBy: viewerId }, { visibility: 'org' }],
      }).lean(),
    );
  }

  async update(
    orgId: string,
    id: string,
    writer: PromptWriter,
    patch: PromptPatch,
  ): Promise<PromptDto | null> {
    const may = writable(writer);
    if (!may || !allValid(orgId, id)) return null;
    const set: PromptPatch = {};
    if (patch.title !== undefined) set.title = patch.title;
    if (patch.content !== undefined) set.content = patch.content;
    return dto(
      await Prompt.findOneAndUpdate(
        { _id: id, orgId, ...may },
        { $set: set },
        { returnDocument: 'after', runValidators: true },
      ).lean(),
    );
  }

  async delete(
    orgId: string,
    id: string,
    writer: PromptWriter,
  ): Promise<boolean> {
    const may = writable(writer);
    if (!may || !allValid(orgId, id)) return false;
    const res = await Prompt.deleteOne({ _id: id, orgId, ...may });
    return res.deletedCount === 1;
  }

  async publish(
    orgId: string,
    creatorId: string,
    id: string,
  ): Promise<PromptDto | null> {
    if (!allValid(orgId, creatorId, id)) return null;
    return dto(
      await Prompt.findOneAndUpdate(
        { _id: id, orgId, createdBy: creatorId },
        { $set: { visibility: 'org' } },
        { returnDocument: 'after' },
      ).lean(),
    );
  }

  async unpublish(orgId: string, id: string): Promise<PromptDto | null> {
    if (!allValid(orgId, id)) return null;
    return dto(
      await Prompt.findOneAndUpdate(
        { _id: id, orgId, visibility: 'org' },
        { $set: { visibility: 'private' } },
        { returnDocument: 'after' },
      ).lean(),
    );
  }
}
