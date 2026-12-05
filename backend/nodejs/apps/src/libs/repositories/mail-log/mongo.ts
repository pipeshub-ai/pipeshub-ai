import { MailModel } from '../../../modules/mail/schema/mailInfo.schema';
import type { MailLogEntry, MailLogRepository } from './types';

export class MongoMailLogRepository implements MailLogRepository {
  async record(entry: MailLogEntry): Promise<void> {
    await new MailModel(entry).save();
  }

  async purgeBatch(
    orgId: string | null,
    opts: { cutoff: Date; limit: number; dryRun: boolean },
  ): Promise<{ deleted: number }> {
    const ids = (
      await MailModel.find(
        { orgId: orgId ?? null, createdAt: { $lt: opts.cutoff } },
        { _id: 1 },
      )
        .sort({ createdAt: 1 })
        .limit(opts.limit)
        .lean()
        .exec()
    ).map((d) => d._id);
    if (opts.dryRun || ids.length === 0) return { deleted: ids.length };
    const { deletedCount } = await MailModel.deleteMany({ _id: { $in: ids } });
    return { deleted: deletedCount };
  }
}
