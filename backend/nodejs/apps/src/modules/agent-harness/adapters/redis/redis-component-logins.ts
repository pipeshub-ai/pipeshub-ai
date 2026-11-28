import { createHash } from 'node:crypto';
import type { IRedisConnectionProvider } from '../../../../libs/services/redis/connectionProvider.interface';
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
 * install's namespace and in its database, is what says which old users are this install's.
 */
export const componentLoginRecordKey = (
  component: SandboxPlaneComponent,
  namespace: string,
): string =>
  `${namespace === '' ? '' : `${namespace}:`}harness:component-logins:${component}`;

/** The full `ACL SETUSER` command for a component: the password only as its SHA-256, as Redis stores it. */
export function componentAclCommand(
  component: SandboxPlaneComponent,
  key: string,
  namespace: string,
  kvPrefix: string,
): string[] {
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
    try {
      await this.setUser(component, key);
    } catch (refused) {
      // The operator manages the users on such a store (R38IDENT-FU-12): Node deletes none of them.
      if (await this.logsIn(username, password)) return;
      throw Object.assign(new ComponentLoginMissing(component, username), {
        cause: refused,
      });
    }
    const kept = [username];
    const previous = this.previousKey(component);
    if (previous !== null) {
      await this.setUser(component, previous);
      kept.push(componentRedisLogin(component, previous).username);
    }
    await this.retireOtherUsers(component, kept, stillCurrent);
  }

  private async setUser(
    component: SandboxPlaneComponent,
    key: string,
  ): Promise<void> {
    const [command, ...args] = componentAclCommand(
      component,
      key,
      this.provider.keyNamespace,
      this.kvPrefix,
    ) as [string, ...string[]];
    await this.provider.getClient().call(command, ...args);
  }

  /**
   * Records the `kept` users (the current key's, and the previous key's while a rotation runs), then deletes the
   * other users this install applied for `component`, but only when `stillCurrent` confirms, after the record was
   * read, that the document is sealed under this process's key. A replica that writes the document does so before
   * it records its user, so a replica still on an older key that finds the newer user in the record finds the newer
   * document too, and deletes nothing.
   */
  private async retireOtherUsers(
    component: SandboxPlaneComponent,
    kept: readonly string[],
    stillCurrent: (() => Promise<boolean>) | undefined,
  ): Promise<void> {
    const client = this.provider.getClient();
    const record = componentLoginRecordKey(
      component,
      this.provider.keyNamespace,
    );
    await client.call('SADD', record, ...kept);
    const members = await client.call('SMEMBERS', record);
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
      if (shape.test(member)) {
        await client.call('ACL', 'DELUSER', member);
        retired += 1;
      }
      await client.call('SREM', record, member);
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
