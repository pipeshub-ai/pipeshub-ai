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
   * Records the key's user, then creates it and records it again in one transaction, as retirement deletes and
   * unrecords one: another replica's retirement can then fall only before or after both, so a user exists only while
   * it is recorded. A user change is an ACL command, which a script may not run, hence MULTI. Redis does not roll back
   * the other commands of a transaction when one fails as it runs, so the record is written on its own first: a record
   * Redis cannot write (WRONGTYPE) fails the apply before any user exists, and a record write that fails inside the
   * transaction fails it with the user already recorded. Returns what refused the user, or null. A user Redis refuses
   * while queueing aborts the transaction; a recorded user that does not exist is harmless: retiring it deletes nothing.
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
      results = await this.transaction([command, ['SADD', record, username]]);
    } catch (refused) {
      return refused instanceof Error ? refused : new Error(String(refused));
    }
    const recordFailed = results[1]?.[0] ?? null;
    if (recordFailed !== null) throw recordFailed;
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
   * nothing. Each user is deleted and unrecorded in one transaction (see `applyUser`).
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
    for (const member of others) {
      if (!shape.test(member)) {
        await this.client().call('SREM', record, member);
        continue;
      }
      const results = await this.transaction([
        ['ACL', 'DELUSER', member],
        ['SREM', record, member],
      ]);
      const refused = results[0]?.[0] ?? null;
      if (refused !== null) {
        // The user may still exist, so it stays recorded for the next publish to retire. An ACL denial aborts the
        // transaction while queueing; one as it runs needs the ACL rules changed between MULTI and EXEC.
        await this.client().call('SADD', record, member);
        throw refused;
      }
      retired += 1;
    }
    if (retired > 0) {
      this.logger.info('agent_harness.component_login_retired', {
        component,
        retired,
      });
    }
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
