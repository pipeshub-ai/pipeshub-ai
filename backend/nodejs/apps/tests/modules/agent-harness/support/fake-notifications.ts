/**
 * Main's notification repository in memory, as its Mongo and PostgreSQL implementations behave: newest first by
 * (createdAt, id), `limit + 1` rows, archived only when asked for, deleted never; every call scoped to its person.
 */
import { RUN_NOTICE_TYPES } from '../../../../src/libs/repositories/notification/types';
import type {
  InsertNewResult,
  NewNotification,
  NotificationRepository,
  NotificationRow,
  NotificationScope,
} from '../../../../src/libs/repositories/notification/types';

export class FakeNotifications implements NotificationRepository {
  readonly rows: NotificationRow[] = [];
  private next = 1;

  seed(scope: NotificationScope, over: Partial<NotificationRow> & { createdAt: Date }): NotificationRow {
    const row: NotificationRow = {
      _id: `n${String(this.next++).padStart(6, '0')}`,
      orgId: scope.orgId,
      assignedTo: scope.userId,
      type: 'X',
      status: 'unread',
      isDeleted: false,
      ...over,
    };
    this.rows.push(row);
    return row;
  }

  async insert(row: NewNotification): Promise<NotificationRow> {
    return this.seed({ orgId: row.orgId, userId: row.assignedTo }, { ...(row as Partial<NotificationRow>), createdAt: new Date() });
  }

  async insertMany(rows: NewNotification[]): Promise<NotificationRow[]> {
    return Promise.all(rows.map((row) => this.insert(row)));
  }

  async invalidPaths(): Promise<string[]> {
    return [];
  }

  /** A row whose recipient already has its `dedupeKey`, or whose `_id` the org already has, was delivered before. */
  async insertNew(rows: readonly NewNotification[]): Promise<InsertNewResult> {
    const inserted: NotificationRow[] = [];
    let duplicates = 0;
    for (const row of rows) {
      const { _id: id, dedupeKey } = row as { _id?: unknown; dedupeKey?: unknown };
      const taken = this.rows.some(
        (r) =>
          r.orgId === row.orgId &&
          ((typeof id === 'string' && r._id === id) ||
            (dedupeKey !== undefined && r.assignedTo === row.assignedTo && r.dedupeKey === dedupeKey)),
      );
      if (taken) duplicates += 1;
      else inserted.push(await this.insert(row));
    }
    return { inserted, duplicates, refused: [] };
  }

  async deleteByIds(orgId: string, ids: readonly string[]): Promise<number> {
    const before = this.rows.length;
    this.rows.splice(0, this.rows.length, ...this.rows.filter((r) => r.orgId !== orgId || !ids.includes(r._id)));
    return before - this.rows.length;
  }

  async exists(scope: NotificationScope, id: string): Promise<boolean> {
    return this.rows.some((r) => r.orgId === scope.orgId && r.assignedTo === scope.userId && r._id === id);
  }

  private mine(scope: NotificationScope): NotificationRow[] {
    return this.rows
      .filter((r) => r.orgId === scope.orgId && r.assignedTo === scope.userId && !r.isDeleted)
      .filter(
        (r) =>
          scope.onlySources === undefined ||
          scope.onlySources.includes(String(r.payload?.['connectorId'])) ||
          !(/^(CONNECTOR_|collection\.)/.test(r.type) || ['Connector Service', 'Indexing Service'].includes(String(r.originService))),
      )
      .filter((r) => !(scope.withoutRuns && new RegExp(RUN_NOTICE_TYPES).test(r.type)))
      .sort((a, b) => b.createdAt.getTime() - a.createdAt.getTime() || (a._id < b._id ? 1 : -1));
  }

  async list(
    scope: NotificationScope,
    query: { status: string | null; cursor?: { createdAt: Date; id: string }; limit: number },
  ): Promise<NotificationRow[]> {
    return this.mine(scope)
      .filter((r) => (query.status === null ? r.status !== 'archived' : r.status === query.status))
      .filter(
        (r) =>
          query.cursor === undefined ||
          r.createdAt.getTime() < query.cursor.createdAt.getTime() ||
          (r.createdAt.getTime() === query.cursor.createdAt.getTime() && r._id < query.cursor.id),
      )
      .slice(0, query.limit + 1)
      .map((r) => ({ ...r }));
  }

  async counts(scope: NotificationScope): Promise<{ unread: number; read: number; archived: number }> {
    const mine = this.mine(scope);
    return {
      unread: mine.filter((r) => r.status === 'unread').length,
      read: mine.filter((r) => r.status === 'read').length,
      archived: mine.filter((r) => r.status === 'archived').length,
    };
  }

  async markAllRead(scope: NotificationScope): Promise<number> {
    const unread = this.mine(scope).filter((r) => r.status === 'unread');
    for (const r of unread) r.status = 'read';
    return unread.length;
  }

  async setStatus(scope: NotificationScope, id: string, status: 'read' | 'unread' | 'archived'): Promise<NotificationRow | null> {
    const row = this.mine(scope).find((r) => r._id === id && r.status !== 'archived');
    if (row === undefined) return null;
    row.status = status;
    return { ...row };
  }

  async unarchive(scope: NotificationScope, id: string): Promise<NotificationRow | null> {
    const row = this.mine(scope).find((r) => r._id === id && r.status === 'archived');
    if (row === undefined) return null;
    row.status = 'read';
    return { ...row };
  }

  async softDelete(scope: NotificationScope, id: string): Promise<NotificationRow | null> {
    const row = this.mine(scope).find((r) => r._id === id);
    if (row === undefined) return null;
    row.isDeleted = true;
    return { ...row };
  }

  async eraseForConversation(): Promise<number> {
    return 0;
  }

  async eraseForOrg(): Promise<number> {
    return 0;
  }
}
