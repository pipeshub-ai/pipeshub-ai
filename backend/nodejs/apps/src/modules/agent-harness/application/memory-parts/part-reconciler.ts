import {
  detachedInterval,
  forEnumeratedOrg,
  spawnDetached,
  systemTick,
} from '../../../../libs/context/orgContext';
import { networkCode } from '../../../../libs/http/upstream-call';
import type { ConversationRepository } from '../../../../libs/repositories/conversation/types';
import { classifyError } from '../../../../libs/utils/error-class';
import type { LeaderLease } from '../../ports/leader-lease';
import type { PartRegistry } from '../../ports/part-registry';
import { harnessLogMeta, type HarnessLogger } from '../harness-log';
import type { ChatNodeReconciler } from './chat-node-reconciler';
import type { PartIngestion } from './part-ingestion';

const statusCodeOf = (error: unknown): number | undefined => {
  const code =
    error !== null && typeof error === 'object'
      ? (error as { statusCode?: unknown }).statusCode
      : undefined;
  return typeof code === 'number' ? code : undefined;
};

/** An outage of the graph's service (no answer, a timeout, a 503) heals by itself; a refusal or a bug of ours does not. */
const isOutage = (error: unknown): boolean => {
  const errorClass = classifyError(error);
  return errorClass === 'unavailable' || errorClass === 'timeout';
};

/** N3 (design 10.1): the reconciliation period. */
export const PART_RECONCILE_INTERVAL_MS = 60 * 60 * 1000;
/**
 * The waits before each retry of the chat nodes an outage kept from being reconciled, after which the next period is
 * waited for. Together longer than the 15 minutes the connectors service may take to start behind this process.
 */
export const CHAT_NODE_RETRY_DELAYS_MS: readonly number[] = [
  60_000, 120_000, 300_000, 600_000,
];
const LEASE_NAME = 'memory-part-reconciler';
const LEASE_MS = 10 * 60 * 1000;
const PAGE = 100;
/** A stop comes before the running answers are saved, so it takes no longer than this, whatever the store does. */
const STOP_WAIT_MS = 2_000;

export interface PartReconcileReport {
  sessions: number;
  put: number;
  removed: number;
  /** Conversations that failed; logged, and tried again at the next pass. */
  skipped: number;
  /** Orgs the registry still held rows of after they were deleted (an erasure run by a node without the registry). */
  erasedOrgs: number;
}

/**
 * The part reconciler (design 3.9): the repair path that does not need the change rows. For each org it brings every
 * conversation the store has, and every conversation the registry still holds parts of, in line with the store, by the
 * same per-conversation sync the consumer runs, which compares content hashes. A dropped, late or never-written change
 * row (a standalone server's crash, a restore, a store tool, code rolled back to before change rows) is repaired by
 * one pass. Runs hourly under a lease, and at once after a bulk operation asks for its org.
 */
export class PartReconciler {
  private timer: NodeJS.Timeout | null = null;
  private running: Promise<unknown> | null = null;
  private readonly asked = new Set<string>();
  private stopping = false;
  /** Orgs whose last chat-node pass met an outage; each is reconciled under its own org again. */
  private readonly chatNodesOwed = new Set<string>();
  private chatNodeRetryTimer: NodeJS.Timeout | null = null;
  /** Retries scheduled since the last full pass. */
  private chatNodeRetries = 0;
  private retryingChatNodes = false;
  /** A full pass came due while a retry of the chat nodes ran: it runs as the retry ends, not a period later. */
  private fullPassDue = false;

  constructor(
    private readonly deps: {
      ingestion: PartIngestion;
      registry: PartRegistry;
      conversations: Pick<ConversationRepository, 'listSessionIdsAfter'>;
      orgs: () => Promise<string[]>;
      /**
       * Whether the org is positively deleted, by its own record (an erased org stays as a removed tombstone). A read
       * that fails throws: an outage is never read as "deleted".
       */
      orgDeleted: (orgId: string) => Promise<boolean>;
      lease: LeaderLease;
      holderId: string;
      logger: HarnessLogger;
      /** Memory's chat nodes (CHAT-3), reconciled in the same pass; absent: none are kept. */
      chatNodes?: Pick<ChatNodeReconciler, 'reconcileOrg' | 'eraseOrg'>;
    },
  ) {}

  start(intervalMs = PART_RECONCILE_INTERVAL_MS): void {
    if (this.timer) return;
    this.stopping = false;
    this.timer = detachedInterval(() => void this.tick(), intervalMs);
    // Once now: a conversation restored while the process was down (the offline backup CLI) registers at this start.
    spawnDetached(() => void this.tick());
  }

  /** The pass ends after the conversation it is at: what it leaves, the next pass brings in line. */
  async stop(): Promise<void> {
    this.stopping = true;
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    this.fullPassDue = false;
    this.dropChatNodeRetry();
    let timeUp: NodeJS.Timeout | undefined;
    await Promise.race([
      Promise.resolve(this.running)
        .catch(() => undefined)
        .then(() => this.giveUpLease()),
      new Promise<void>((resolve) => {
        timeUp = setTimeout(() => {
          void this.giveUpLease();
          resolve();
        }, STOP_WAIT_MS);
      }),
    ]).finally(() => clearTimeout(timeUp));
  }

  /** A call, so that a check after an await is not taken for the one before it. */
  private isStopping(): boolean {
    return this.stopping;
  }

  private async giveUpLease(): Promise<void> {
    await this.deps.lease
      .release(LEASE_NAME, this.deps.holderId)
      .catch(() => undefined);
  }

  /** After a bulk operation (a restore, an import, a store tool): the org is reconciled now, not at the next tick. */
  reconcileSoon(orgId: string): void {
    this.asked.add(orgId);
    void this.tick([orgId]);
  }

  async tick(only?: readonly string[]): Promise<PartReconcileReport | null> {
    if (this.running || this.stopping) {
      if (only === undefined && this.retryingChatNodes) this.fullPassDue = true;
      return null;
    }
    const pass = (async () => {
      if (
        !(await this.deps.lease.tryAcquire(
          LEASE_NAME,
          this.deps.holderId,
          LEASE_MS,
        ))
      )
        return null;
      // Taken only after the stop had given it up: nobody else would release it.
      if (this.isStopping()) {
        await this.giveUpLease();
        return null;
      }
      if (only === undefined) {
        // This pass covers what the pending retry was for; what fails in it starts the waits again.
        this.chatNodeRetries = 0;
        this.dropChatNodeRetry();
      }
      const orgs = only ?? (await this.deps.orgs());
      const total: PartReconcileReport = {
        sessions: 0,
        put: 0,
        removed: 0,
        skipped: 0,
        erasedOrgs: 0,
      };
      // A registry that cannot list its orgs fails only the sweep: no org is taken as deleted, and the chat nodes and
      // parts of the listed orgs are still reconciled below.
      if (only === undefined)
        total.erasedOrgs = await this.sweepGoneOrgs(orgs).catch(
          (error: unknown) => {
            this.deps.logger.warn(
              'memory_parts.sweep_failed',
              harnessLogMeta('memory_parts.sweep_failed', {
                errorType: error instanceof Error ? error.name : typeof error,
              }),
            );
            return 0;
          },
        );
      for (const orgId of orgs) {
        if (this.isStopping()) return total;
        this.asked.delete(orgId);
        try {
          const r = await forEnumeratedOrg(
            orgId,
            'memory-parts-reconcile',
            () => this.reconcileOrg(orgId),
          );
          total.sessions += r.sessions;
          total.put += r.put;
          total.removed += r.removed;
          total.skipped += r.skipped;
        } catch (error) {
          this.deps.logger.warn(
            'memory_parts.reconcile_failed',
            harnessLogMeta('memory_parts.reconcile_failed', {
              orgId,
              errorType: error instanceof Error ? error.name : typeof error,
            }),
          );
        }
        // A stop inside the org's parts ends the pass here: its chat nodes are a traversal of their own, left to the next pass.
        if (this.isStopping()) return total;
        // Apart from the parts: a registry that cannot be reached does not keep a deleted chat's node.
        await forEnumeratedOrg(orgId, 'memory-chat-nodes-reconcile', () =>
          this.reconcileChatNodes(orgId),
        );
      }
      if (this.isStopping()) return total;
      this.deps.logger.info(
        'memory_parts.reconciled',
        harnessLogMeta('memory_parts.reconciled', { ...total }),
      );
      return total;
    })();
    this.running = pass;
    try {
      return await pass;
    } finally {
      this.running = null;
      this.scheduleChatNodeRetry();
      if (this.asked.size > 0 && only === undefined)
        void this.tick([...this.asked]);
    }
  }

  private dropChatNodeRetry(): void {
    if (this.chatNodeRetryTimer) clearTimeout(this.chatNodeRetryTimer);
    this.chatNodeRetryTimer = null;
  }

  /** While started, the chat nodes an outage left are tried again soon, a bounded number of times per period. */
  private scheduleChatNodeRetry(): void {
    if (this.timer === null || this.chatNodeRetryTimer !== null) return;
    const delay = CHAT_NODE_RETRY_DELAYS_MS[this.chatNodeRetries];
    if (this.chatNodesOwed.size === 0 || delay === undefined) return;
    this.chatNodeRetries += 1;
    this.chatNodeRetryTimer = spawnDetached(() =>
      setTimeout(
        systemTick(() => {
          this.chatNodeRetryTimer = null;
          void this.retryChatNodes();
        }),
        delay,
      ),
    );
    this.chatNodeRetryTimer.unref();
  }

  /** The chat nodes only, of the owed orgs only, under the same lease and never beside a pass. */
  private async retryChatNodes(): Promise<void> {
    // The running pass schedules the next retry as it ends, if one is still owed.
    if (this.running || this.stopping) return;
    const pass = (async () => {
      if (
        !(await this.deps.lease.tryAcquire(
          LEASE_NAME,
          this.deps.holderId,
          LEASE_MS,
        ))
      ) {
        // Another process leads now, and its passes cover every org.
        this.chatNodesOwed.clear();
        return;
      }
      // Taken only after the stop had given it up: nobody else would release it.
      if (this.isStopping()) {
        await this.giveUpLease();
        return;
      }
      for (const orgId of [...this.chatNodesOwed]) {
        if (this.isStopping()) return;
        await forEnumeratedOrg(orgId, 'memory-chat-nodes-reconcile', () =>
          this.reconcileChatNodes(orgId),
        );
      }
    })();
    this.running = pass;
    this.retryingChatNodes = true;
    try {
      await pass;
    } catch (error) {
      this.deps.logger.warn(
        'memory_chat_nodes.retry_failed',
        harnessLogMeta('memory_chat_nodes.retry_failed', {
          errorType: error instanceof Error ? error.name : typeof error,
        }),
      );
    } finally {
      this.running = null;
      this.retryingChatNodes = false;
      if (this.fullPassDue && this.timer !== null) {
        // It covers every org, the asked and the owed ones too.
        this.fullPassDue = false;
        void this.tick();
      } else {
        this.scheduleChatNodeRetry();
        if (this.asked.size > 0) void this.tick([...this.asked]);
      }
    }
  }

  /**
   * Removes the registry rows of orgs that are deleted (an erasure run by a node without the registry). An org missing
   * from the active list is only a candidate: it is erased only when its own lookup says it is not active (deleted, or
   * purged with its record), so a short or failed list read never erases anything; a lookup that fails throws. The
   * rows are derived from the conversations: an org restored with them is registered again by the next pass. How many
   * orgs.
   */
  private async sweepGoneOrgs(active: readonly string[]): Promise<number> {
    const live = new Set(active);
    let erased = 0;
    for (const orgId of await this.deps.registry.orgs()) {
      if (this.stopping) break;
      if (live.has(orgId)) continue;
      try {
        const deleted = await forEnumeratedOrg(
          orgId,
          'memory-parts-reconcile',
          async () => {
            if (!(await this.deps.orgDeleted(orgId))) return false;
            await this.deps.registry.eraseOrg(orgId);
            return true;
          },
        );
        if (deleted) erased += 1;
      } catch (error) {
        this.deps.logger.warn(
          'memory_parts.reconcile_failed',
          harnessLogMeta('memory_parts.reconcile_failed', {
            orgId,
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
      }
    }
    return erased;
  }

  /** One org: every conversation of the store, then every one the registry holds that the store no longer lists. */
  async reconcileOrg(orgId: string): Promise<PartReconcileReport> {
    const report: PartReconcileReport = {
      sessions: 0,
      put: 0,
      removed: 0,
      skipped: 0,
      erasedOrgs: 0,
    };
    // First: a holder left without its content is removed here and put again by its conversation's sync below.
    await this.deps.registry.repairOrphans(orgId);
    const seen = new Set<string>();
    const sync = async (sessionId: string): Promise<void> => {
      if (seen.has(sessionId)) return;
      seen.add(sessionId);
      let r;
      try {
        r = await this.deps.ingestion.syncSession(orgId, sessionId);
      } catch (error) {
        // One conversation that cannot be processed does not stop its org; the next pass tries it again.
        report.skipped += 1;
        this.deps.logger.warn(
          'memory_parts.reconcile_skipped',
          harnessLogMeta('memory_parts.reconcile_skipped', {
            orgId,
            sessionId,
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
        return;
      }
      report.sessions += 1;
      report.put += r.put;
      report.removed += r.removed;
    };
    for (let after: string | null = null; ;) {
      const page = await this.deps.conversations.listSessionIdsAfter(
        orgId,
        after,
        PAGE,
      );
      for (const id of page) {
        if (this.stopping) return report;
        await sync(id);
      }
      const last = page.at(-1);
      if (page.length < PAGE || last === undefined) break;
      after = last;
    }
    for (let after: string | null = null; ;) {
      const page = await this.deps.registry.sessionsAfter(orgId, after, PAGE);
      for (const id of page) {
        if (this.stopping) return report;
        await sync(id);
      }
      const last = page.at(-1);
      if (page.length < PAGE || last === undefined) break;
      after = last;
    }
    return report;
  }

  /** A graph that cannot be reached fails only the chat nodes: the parts stand, and a retry or the next pass tries again. */
  private async reconcileChatNodes(orgId: string): Promise<void> {
    const chatNodes = this.deps.chatNodes;
    if (chatNodes === undefined) return;
    let failure: { error: unknown } | undefined;
    let r: Awaited<ReturnType<typeof chatNodes.reconcileOrg>> | undefined;
    let erased = false;
    try {
      r = await chatNodes.reconcileOrg(orgId, () => this.isStopping());
    } catch (error) {
      failure = { error };
    }
    try {
      // No pass visits a deleted org again, and its erasure may have run while this one wrote its nodes. Read after the
      // writes, its deletion either comes after them (the erasure then takes them) or is seen here. A pass that failed
      // part-way may still have written some, so the check runs after a failure too.
      if (await this.deps.orgDeleted(orgId)) {
        await chatNodes.eraseOrg(orgId);
        erased = true;
      }
    } catch (error) {
      failure ??= { error };
    }
    // An org erased just now has no nodes left to bring in line.
    if (!erased && failure !== undefined && isOutage(failure.error))
      this.chatNodesOwed.add(orgId);
    else this.chatNodesOwed.delete(orgId);
    if (failure === undefined) {
      // A stopped pass wrote only part of the org: nothing is reported as reconciled.
      if (r != null)
        this.deps.logger.info(
          'memory_chat_nodes.reconciled',
          harnessLogMeta('memory_chat_nodes.reconciled', { orgId, ...r }),
        );
      return;
    }
    const { error } = failure;
    this.deps.logger.warn(
      'memory_chat_nodes.reconcile_failed',
      harnessLogMeta('memory_chat_nodes.reconcile_failed', {
        orgId,
        errorType: error instanceof Error ? error.name : typeof error,
        // A 4xx from the graph's service is a bug that will not heal; a 503 is an outage that will.
        statusCode: statusCodeOf(error),
        // No answer at all: why (`ECONNREFUSED`), which the `TypeError` of a failed fetch does not say.
        networkCode: networkCode(error),
      }),
    );
  }
}
