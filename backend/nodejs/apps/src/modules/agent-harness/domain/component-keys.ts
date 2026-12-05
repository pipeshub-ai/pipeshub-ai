import { createHash, createHmac, hkdfSync, timingSafeEqual } from 'node:crypto';
import { readFileSync } from 'node:fs';
import type { EncryptionService } from '../../../libs/encryptor/encryptor';
import {
  SecretKeyRing,
  weakSecretReason,
} from '../../../libs/encryptor/secret-key-ring';
import {
  DecryptionError,
  SecretUnavailable,
} from '../../../libs/errors/encryption.errors';
import {
  HarnessCredentialRole,
  SandboxPlaneComponent,
} from './credential-roles';
import { WorkerCredentialSet } from './authority';

/**
 * ADR-KEY-02 (SEC-D-03): the egress proxy and the sandbox broker face sandbox code, so they never hold `SECRET_KEY`.
 * Each has its own random key, which Node holds too (`EGRESS_PROXY_COMPONENT_KEY`, `SANDBOX_BROKER_COMPONENT_KEY`,
 * or a `_FILE` naming one). Under subkeys HKDF derives from it Node seals, for that component alone, what it needs:
 * its role credential, digests of the credentials it admits, and (the proxy) the egress sealing keys derived from the
 * `SECRET_KEY` ring. The component derives its Redis ACL login from the same key. Python's twin is
 * `app/utils/encryption/component_key.py`; both derive alike.
 */
export const COMPONENT_NAMES: Readonly<Record<SandboxPlaneComponent, string>> =
  {
    egressProxy: 'egress-proxy',
    sandboxBroker: 'sandbox-broker',
  };

export const COMPONENT_KEY_ENV: Readonly<
  Record<SandboxPlaneComponent, string>
> = {
  egressProxy: 'EGRESS_PROXY_COMPONENT_KEY',
  sandboxBroker: 'SANDBOX_BROKER_COMPONENT_KEY',
};

const SALT = Buffer.from('pipeshub/component', 'utf8');
// harness_core/sandbox/egress/state.py STATE_KEY_LABEL and sealed.py CREDENTIAL_KEY_LABEL: keep in step.
export const EGRESS_STATE_LABEL = 'harness.egress.state.v1';
export const EGRESS_CREDENTIAL_LABEL = 'pipeshub egress sealed credential v1';

type Env = Readonly<Record<string, string | undefined>>;

export class ComponentKeyError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'ComponentKeyError';
  }
}

export function componentSubkey(
  component: SandboxPlaneComponent,
  key: string,
  purpose: 'config' | 'redis' | 'binding',
): Buffer {
  return Buffer.from(
    hkdfSync(
      'sha256',
      Buffer.from(key, 'utf8'),
      SALT,
      Buffer.from(`${COMPONENT_NAMES[component]}/${purpose}/v1`, 'utf8'),
      32,
    ),
  );
}

/**
 * The key a component was rotated from, which Node holds only while a rotation runs (ADR-KEY-02, "Rotating a
 * component key"): it opens a document the old key sealed, so Node re-seals it, and keeps the old key's Redis user
 * while components still run with it. Nothing is written under it.
 */
export const COMPONENT_PREVIOUS_KEY_ENV: Readonly<
  Record<SandboxPlaneComponent, string>
> = {
  egressProxy: 'EGRESS_PROXY_COMPONENT_KEY_PREVIOUS',
  sandboxBroker: 'SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS',
};

/** A key named by `name`, or by the file `<name>_FILE` names; null when neither is set. A weak key is refused. */
function readComponentKey(
  name: string,
  env: Env,
  remedy: string,
): string | null {
  const file = env[`${name}_FILE`]?.trim();
  let key = env[name] ?? '';
  if (file !== undefined && file !== '') {
    try {
      key = readFileSync(file, 'utf8').trim();
    } catch (error) {
      throw new ComponentKeyError(
        `${name}_FILE cannot be read (${error instanceof Error ? error.name : 'error'})`,
      );
    }
  }
  if (key === '') return null;
  const reason = weakSecretReason(key);
  if (reason !== null) {
    throw new ComponentKeyError(
      `${name} is not a random key (${reason}): ${remedy}`,
    );
  }
  return key;
}

/** The component's key as Node holds it; null when the deployment runs no such component. A weak key is refused. */
export function componentKey(
  component: SandboxPlaneComponent,
  env: Env = process.env,
): string | null {
  return readComponentKey(
    COMPONENT_KEY_ENV[component],
    env,
    `set it to the output of \`openssl rand -base64 32\` (install.sh generates it), here and on the ${COMPONENT_NAMES[component]}`,
  );
}

/**
 * The component's previous key, set only while its key is rotated; null otherwise. It is held to the same strength
 * rule as the current key: Node re-creates its Redis user on every publish, and every key that was ever current
 * passed the rule, so a weak one here is a mistake, not a key being moved off. It must differ from the current key
 * and needs one.
 */
export function componentPreviousKey(
  component: SandboxPlaneComponent,
  env: Env = process.env,
): string | null {
  const name = COMPONENT_PREVIOUS_KEY_ENV[component];
  const previous = readComponentKey(
    name,
    env,
    `set it to the key ${COMPONENT_KEY_ENV[component]} held before the rotation, or remove it`,
  );
  if (previous === null) return null;
  const current = componentKey(component, env);
  if (current === null) {
    throw new ComponentKeyError(
      `${name} is set without ${COMPONENT_KEY_ENV[component]}: set the new key there, or remove ${name}`,
    );
  }
  // Compared by digest so the comparison neither leaks length nor depends on content.
  const digest = (key: string): Buffer =>
    createHash('sha256').update(key, 'utf8').digest();
  if (timingSafeEqual(digest(previous), digest(current))) {
    throw new ComponentKeyError(
      `${name} is the same as ${COMPONENT_KEY_ENV[component]}: a rotation needs a new key`,
    );
  }
  return previous;
}

/**
 * The stored component document opens under neither the current key nor a previous one: another key sealed it. Node
 * refuses to overwrite it, since a replica still holding an older key must not take the document back from one that
 * already holds the new key (two replicas mid-roll). The message is the operator's next step; it names variables,
 * never a value.
 */
export class ComponentDocumentForeignKey extends Error {
  override readonly name = 'ComponentDocumentForeignKey';
  constructor(
    readonly component: SandboxPlaneComponent,
    documentPath: string,
  ) {
    const current = COMPONENT_KEY_ENV[component];
    const previous = COMPONENT_PREVIOUS_KEY_ENV[component];
    super(
      `The ${COMPONENT_NAMES[component]} document is sealed under a key this replica does not hold. If another ` +
        `replica already runs with a newer ${current}, roll this one. If ${current} was just rotated, set ` +
        `${previous} to the old key beside it. If the old key is lost, delete ${documentPath} from the ` +
        `configuration store; Node writes it again under ${current}.`,
    );
  }
}

/**
 * Opens a stored component document with the component's key ring (current key first). `current` is false when
 * only the previous key opened it. A value neither key opens is `ComponentDocumentForeignKey`; any other failure
 * is thrown as it is.
 */
export function openComponentDocument(
  ring: Pick<EncryptionService, 'decryptDetailed'>,
  ciphertext: string,
  component: SandboxPlaneComponent,
  documentPath: string,
): { plaintext: string; current: boolean } {
  try {
    return ring.decryptDetailed(ciphertext);
  } catch (error) {
    // The cipher answers a value its keys cannot open as SecretUnavailable.
    if (!(
      error instanceof DecryptionError || error instanceof SecretUnavailable
    ))
      throw error;
    throw Object.assign(
      new ComponentDocumentForeignKey(component, documentPath),
      {
        cause: error,
      },
    );
  }
}

export const componentCipherKey = (
  component: SandboxPlaneComponent,
  key: string,
): string => componentSubkey(component, key, 'config').toString('hex');

/**
 * The component's Redis ACL login. The user name carries a fingerprint of the key, so two installs sharing one Redis
 * (lane stacks on one host) never overwrite each other's user.
 */
export function componentRedisLogin(
  component: SandboxPlaneComponent,
  key: string,
): { username: string; password: string } {
  const password = componentSubkey(component, key, 'redis').toString('hex');
  const fingerprint = createHash('sha256')
    .update(password, 'utf8')
    .digest('hex')
    .slice(0, 12);
  return {
    username: `pipeshub-${COMPONENT_NAMES[component]}-${fingerprint}`,
    password,
  };
}

/** A credential a component admits, as it may hold it: a digest, and when it stops being accepted (null: current). */
export interface AcceptedDigest {
  digest: string;
  validUntil: number | null;
}

/** The sandbox-plane part of `/services/endpoints`, as `<service>: { <key>: url }` (R38IDENT-FU-10). */
export type SealedEndpoints = Partial<
  Record<
    'sandboxBroker' | 'egressProxy' | 'modelGateway' | 'toolGateway',
    Record<string, string>
  >
>;

export interface ComponentDocument {
  role: HarnessCredentialRole;
  credential: WorkerCredentialSet;
  accepts: Partial<Record<HarnessCredentialRole, AcceptedDigest[]>>;
  egressSealing?: { state: string[]; credentials: string[] };
  /**
   * Where the component's peers answer, sealed with the rest (R38IDENT-FU-10): the component reads them here and
   * never from the plain `/services/endpoints`, which any holder of the store's default login could rewrite.
   */
  endpoints?: SealedEndpoints;
}

export const credentialDigest = (credential: string): string =>
  createHash('sha256').update(credential, 'utf8').digest('hex');

export function acceptedDigests(set: WorkerCredentialSet): AcceptedDigest[] {
  const digests: AcceptedDigest[] = [
    { digest: credentialDigest(set.current), validUntil: null },
  ];
  if (set.previous !== null && set.previousValidUntil !== null) {
    digests.push({
      digest: credentialDigest(set.previous),
      validUntil: set.previousValidUntil,
    });
  }
  return digests;
}

/**
 * The egress proxy's sealing keys, derived from each ring secret exactly as `AeadRing` derives them (HMAC-SHA256 of
 * the secret under the sealer's label), the writer's first: the proxy opens what it and the worker sealed, and holds
 * no key that opens anything else.
 */
export function egressSealingKeys(ring: SecretKeyRing): {
  state: string[];
  credentials: string[];
} {
  const secrets = [
    ring.current,
    ...(ring.other !== null ? [ring.other.secret] : []),
  ];
  const derive = (label: string): string[] =>
    secrets.map((secret) =>
      createHmac('sha256', Buffer.from(secret, 'utf8'))
        .update(label, 'utf8')
        .digest('hex'),
    );
  return {
    state: derive(EGRESS_STATE_LABEL),
    credentials: derive(EGRESS_CREDENTIAL_LABEL),
  };
}
