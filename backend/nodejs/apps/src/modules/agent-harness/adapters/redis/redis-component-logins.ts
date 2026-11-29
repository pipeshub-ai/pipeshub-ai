import { createHash } from 'node:crypto';
import type {
  IRedisConnectionProvider,
  RedisClient,
} from '../../../../libs/services/redis/connectionProvider.interface';
import { componentDocumentPath } from '../configuration/encrypted-config-document-store';
import type { ComponentStoreLogins } from '../../application/component-credential-publisher';
import {
  COMPONENT_NAMES,
  componentRedisLogin,
} from '../../domain/component-keys';
import {
  HarnessLogger,
  silentHarnessLogger,
} from '../../application/harness-log';
import type { SandboxPlaneComponent } from '../../domain/credential-roles';

const READ_COMMANDS = [
  '+get',
  '+mget',
  '+exists',
  '+ttl',
  '+pttl',
  '+scan',
  '+ping',
  '+hello',
  '+auth',
  '+select',
  '+client|setname',
  '+subscribe',
  '+unsubscribe',
  '+psubscribe',
  '+punsubscribe',
  '+quit',
  '+reset',
];
export type Command = readonly [string, ...string[]];

// The proxy's durable state (bindings, grants, stops, the TLS authority): written with a compare-and-set script.
const EGRESS_STATE_COMMANDS = ['+set', '+del', '+eval', '+evalsha'];

/**
 * A store that refuses `ACL SETUSER` (some managed Redis offerings) and on which the component's user does not log
 * in either: its operator must create the user (R38IDENT-FU-12). The message says how; it names the user, never
 * the password.
 */
export class ComponentLoginMissing extends Error {
  override readonly name = 'ComponentLoginMissing';
  constructor(
    readonly component: SandboxPlaneComponent,
    readonly username: string,
  ) {
    super(
      `The Redis store refused to create the ${component} login and it does not exist yet. Create it on the store ` +
        `with the commands \`node dist/scripts/component-acl.js\` prints in the app container, then restart nothing: Node ` +
        `retries every five minutes.`,
    );
  }
}

/**
 * The set of user names Node has applied for a component on this install. User names carry only a fingerprint of
 * the key, so another install sharing the Redis (lanes on one host) has users of the same shape; this set, under the
 * install's namespace and KV prefix, is what says which old users are this install's. Installs that share a database
 * and a namespace but not a KV prefix keep apart, as their configuration does.
 */
export const componentLoginRecordKey = (
  component: SandboxPlaneComponent,
  namespace: string,
  kvPrefix: string,
): string =>
  `${namespace === '' ? '' : `${namespace}:`}harness:component-logins:${kvPrefix}${component}`;

/** The full `ACL SETUSER` command for a component: the password only as its SHA-256, as Redis stores it. */
export function componentAclCommand(
  component: SandboxPlaneComponent,
  key: string,
  namespace: string,
  kvPrefix: string,
): Command {
  const { username, password } = componentRedisLogin(component, key);
  return [
    'ACL',
    'SETUSER',
    username,
    'reset',
    'on',
    `#${createHash('sha256').update(password, 'utf8').digest('hex')}`,
    ...componentAclRules(component, namespace, kvPrefix),
  ];
}

/**
 * ADR-KEY-02 D3 (SEC-D-03): a Redis ACL user per sandbox-plane component, whose password both sides derive from the
 * component's key. It reads its own document (which carries the endpoints it calls), writes only the proxy's egress state, subscribes to
 * the configuration-change channel, and nothing else: every configuration secret is NOPERM, so a foothold in the
 * proxy cannot dump the KV store even before it would have to decrypt it. Applied idempotently on every publish.
 *
 * A user exists only while it is recorded (`componentLoginRecordKey`): it is recorded before it is created and
 * unrecorded only after it is deleted, so a failed or interrupted step, on this replica or another, leaves at worst a
 * recorded user that no longer exists, which a later publish unrecords.
 *
 * A store that refuses `ACL SETUSER` (R38IDENT-FU-12) is accepted when the component's own login already works
 * there: its operator created the user. Otherwise `ComponentLoginMissing` says what the operator must do.
 */
export class RedisComponentLogins implements ComponentStoreLogins {
  constructor(
    private readonly provider: IRedisConnectionProvider,
    private readonly key: (component: SandboxPlaneComponent) => string | null,
    private readonly kvPrefix: string,
    private readonly logger: HarnessLogger = silentHarnessLogger,
    /** The key the component is being rotated from (ADR-KEY-02): its user stays while components still use it. */
    private readonly previousKey: (
      component: SandboxPlaneComponent,
    ) => string | null = () => null,
  ) {}

  async apply(
    component: SandboxPlaneComponent,
    stillCurrent?: () => Promise<boolean>,
  ): Promise<void> {
    const key = this.key(component);
    if (key === null) return;
    const { username, password } = componentRedisLogin(component, key);
    const refused = await this.applyUser(component, key);
    if (refused !== null) {
      // The operator manages the users on such a store (R38IDENT-FU-12): Node deletes none of them.
      if (await this.logsIn(username, password)) return;
      throw Object.assign(new ComponentLoginMissing(component, username), {
        cause: refused,
      });
    }
    const kept = [username];
    const previous = this.previousKey(component);
    if (previous !== null) {
      const refusedPrevious = await this.applyUser(component, previous);
      if (refusedPrevious !== null) throw refusedPrevious;
      kept.push(componentRedisLogin(component, previous).username);
    }
    await this.retireOtherUsers(component, kept, stillCurrent);
  }

  private client(): RedisClient {
    return this.provider.getClient();
  }

  private record(component: SandboxPlaneComponent): string {
    return componentLoginRecordKey(
      component,
      this.provider.keyNamespace,
      this.kvPrefix,
    );
  }

  /**
   * Records the key's user, then creates it in one transaction that rewrites the record entry: retirement unrecords a
   * user only once it is gone and the record is unchanged since it looked (`unrecordIfGone`), and an `SADD` of a member
   * already there leaves the key untouched for WATCH, hence `SREM` then `SADD`. A user change is an ACL command, which a
   * script may not run, hence MULTI. Redis does not roll back the other commands of a transaction when one fails as it
   * runs, so the record is written on its own first: a record Redis cannot write (WRONGTYPE) fails the apply before any
   * user exists, and one that fails inside the transaction is written again before the apply fails, since a retirement
   * may have unrecorded the user in between. Returns what refused the user, or null. A user Redis refuses while
   * queueing aborts the transaction; a recorded user that does not exist is harmless: retiring it deletes nothing.
   */
  private async applyUser(
    component: SandboxPlaneComponent,
    key: string,
  ): Promise<Error | null> {
    const command = componentAclCommand(
      component,
      key,
      this.provider.keyNamespace,
      this.kvPrefix,
    );
    const { username } = componentRedisLogin(component, key);
    const record = this.record(component);
    await this.client().call('SADD', record, username);
    let results: Array<[Error | null, unknown]>;
    try {
      results = await this.transaction([
        command,
        ['SREM', record, username],
        ['SADD', record, username],
      ]);
    } catch (refused) {
      return refused instanceof Error ? refused : new Error(String(refused));
    }
    const recordFailed = results[1]?.[0] ?? results[2]?.[0] ?? null;
    if (recordFailed !== null) {
      await this.client().call('SADD', record, username);
      throw recordFailed;
    }
    return results[0]?.[0] ?? null;
  }

  /** Runs `commands` as one MULTI/EXEC; each result as `[error, reply]`. A transaction Redis aborted throws. */
  private async transaction(
    commands: readonly Command[],
  ): Promise<Array<[Error | null, unknown]>> {
    const multi = this.client().multi();
    for (const [command, ...args] of commands) multi.call(command, ...args);
    const results = await multi.exec();
    if (results === null)
      throw new Error('component login transaction discarded');
    return results;
  }

  /**
   * Deletes the users this install recorded for `component` other than `kept` (the current key's, and the previous
   * key's while a rotation runs), but only when `stillCurrent` confirms, after the record was read, that the document
   * is sealed under this process's key. A replica that writes the document does so before it records its user, so a
   * replica still on an older key that finds the newer user in the record finds the newer document too, and deletes
   * nothing. A user is deleted first and unrecorded only once it is gone (`unrecordIfGone`), never in one step: a
   * failed or interrupted retirement leaves it recorded, and the next publish finishes it.
   */
  private async retireOtherUsers(
    component: SandboxPlaneComponent,
    kept: readonly string[],
    stillCurrent: (() => Promise<boolean>) | undefined,
  ): Promise<void> {
    const record = this.record(component);
    const members = await this.client().call('SMEMBERS', record);
    const others = (Array.isArray(members) ? members : []).filter(
      (member): member is string =>
        typeof member === 'string' && !kept.includes(member),
    );
    if (others.length === 0) return;
    if (stillCurrent === undefined || !(await stillCurrent())) return;
    const shape = new RegExp(
      `^pipeshub-${COMPONENT_NAMES[component]}-[0-9a-f]{12}$`,
    );
    let retired = 0;
    let watching: WatchingConnection | null = null;
    try {
      for (const member of others) {
        if (!shape.test(member)) {
          await this.client().call('SREM', record, member);
          continue;
        }
        await this.client().call('ACL', 'DELUSER', member);
        watching ??= this.watchingConnection();
        if (await unrecordIfGone(watching, record, member)) retired += 1;
      }
    } finally {
      watching?.client.disconnect();
    }
    if (retired > 0) {
      this.logger.info('agent_harness.component_login_retired', {
        component,
        retired,
      });
    }
  }

  /**
   * A connection of its own for WATCH, which the shared client cannot hold: any EXEC or UNWATCH on it clears every
   * watch. Commands in flight when it drops are failed, not resent (`maxRetriesPerRequest: 0`), and `lost` says it
   * dropped, so a transaction never runs on a reconnected socket that no longer watches.
   */
  private watchingConnection(): WatchingConnection {
    const client = this.provider.createClient({
      connectTimeoutMs: 5_000,
      maxRetriesPerRequest: 0,
    });
    const watching = { client, lost: false };
    client.on('close', () => {
      watching.lost = true;
    });
    return watching;
  }

  /** The component's own login, on a connection of its own: the shared client's identity never changes. */
  private async logsIn(username: string, password: string): Promise<boolean> {
    const client = this.provider.createClient({
      connectTimeoutMs: 5_000,
      maxRetriesPerRequest: 1,
    });
    try {
      return (await client.call('AUTH', username, password)) === 'OK';
    } catch {
      return false;
    } finally {
      client.disconnect();
    }
  }
}

interface WatchingConnection {
  readonly client: RedisClient;
  lost: boolean;
}

/**
 * Unrecords `member` only if it no longer exists and no replica re-applied it since this looked: every apply rewrites
 * the record entry in the transaction that creates the user, so one that lands after the WATCH aborts the EXEC. A user
 * that still exists, a re-apply and a dropped connection all leave it recorded. True when it was unrecorded.
 */
async function unrecordIfGone(
  watching: WatchingConnection,
  record: string,
  member: string,
): Promise<boolean> {
  const { client } = watching;
  await client.call('WATCH', record);
  if ((await client.call('ACL', 'GETUSER', member)) !== null) {
    await client.call('UNWATCH');
    return false;
  }
  if (watching.lost || client.status !== 'ready') return false;
  const results = await client.multi().call('SREM', record, member).exec();
  if (results === null) return false;
  const failed = results[0]?.[0] ?? null;
  if (failed !== null) throw failed;
  return true;
}

/** The user's key, channel and command rules (without the password), for the lane test and the ADR's table. */
export function componentAclRules(
  component: SandboxPlaneComponent,
  namespace: string,
  kvPrefix: string,
): string[] {
  const scoped = namespace ? `${namespace}:` : '';
  const kv = `${scoped}${kvPrefix}`;
  // Not the plain endpoints document: the component reads its peers' addresses from its sealed one (R38IDENT-FU-10).
  const keys = [
    `~${kv}${componentDocumentPath(component)}`,
    ...(component === 'egressProxy' ? [`~${namespace}harness:egress:*`] : []),
  ];
  return [
    ...keys,
    `&${scoped}pipeshub:cache:invalidate`,
    '-@all',
    ...READ_COMMANDS,
    ...(component === 'egressProxy' ? EGRESS_STATE_COMMANDS : []),
  ];
}
