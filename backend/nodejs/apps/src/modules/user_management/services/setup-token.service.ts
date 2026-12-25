import {
  createHash,
  createHmac,
  randomBytes,
  timingSafeEqual,
} from 'node:crypto';
import { ForbiddenError } from '../../../libs/errors/http.errors';
import type { Logger } from '../../../libs/services/logger.service';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  ringSecret,
  SECRET_KEY_ENV,
} from '../../../libs/encryptor/secret-key-ring';

/**
 * Holds the random seed of the generated token, never the token: the token also needs SECRET_KEY. A plain key in
 * secret_key_registry.json.
 */
export const SETUP_TOKEN_KEY = '/system/setupTokenSeed';
export const SETUP_TOKEN_ENV = 'PIPESHUB_SETUP_TOKEN';
export const MIN_SETUP_TOKEN_LENGTH = 16;
export const MAX_SETUP_TOKEN_LENGTH = 256;

const HOW_TO_FIND =
  `It is shown at the end of the installer, is the setup-token key of the app's Kubernetes Secret, or is the value of ` +
  `${SETUP_TOKEN_ENV}; a generated one is written to the application log at every start until the first account exists ` +
  `(search for "Setup token").`;

type SetupTokenStore = Pick<KeyValueStoreService, 'get' | 'compareAndSet'>;

/** Stripped from both ends of a token: bytes 0x09 to 0x0D and 0x20, the same in the chart and the install scripts. */
const isBlank = (code: number): boolean =>
  code === 0x20 || (code >= 0x09 && code <= 0x0d);

// Not `trim()`, which also removes characters only Unicode calls blank; not a regex, which backtracks on long input.
const stripToken = (value: string): string => {
  let start = 0;
  let end = value.length;
  while (start < end && isBlank(value.charCodeAt(start))) start += 1;
  while (end > start && isBlank(value.charCodeAt(end - 1))) end -= 1;
  return value.slice(start, end);
};

/** Why a stripped preset token is not one: it must be MIN to MAX printable ASCII characters (0x20 to 0x7E). */
const presetFault = (preset: string): string | undefined => {
  const other = /[^\x20-\x7e]/.exec(preset)?.[0];
  if (other !== undefined) {
    return other.charCodeAt(0) < 0x80
      ? 'holds a control character (a tab or line break, for example), which a setup token may not'
      : 'holds a character outside ASCII (an accented letter, a non-breaking space or a byte order mark, for example), which a setup token may not';
  }
  if (preset.length < MIN_SETUP_TOKEN_LENGTH) {
    return `is shorter than ${String(MIN_SETUP_TOKEN_LENGTH)} characters`;
  }
  if (preset.length > MAX_SETUP_TOKEN_LENGTH) {
    return `is longer than ${String(MAX_SETUP_TOKEN_LENGTH)} characters`;
  }
  return undefined;
};

const sha256 = (value: string): Buffer =>
  createHash('sha256').update(value, 'utf8').digest();

const isSeed = (value: unknown): value is string =>
  typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);

/** To stdout, not through the logger: LOG_LEVEL must not be able to drop the only way to learn the token. */
const printLine = (line: string): void => {
  process.stdout.write(`${line}\n`);
};

/**
 * The token that the first organisation of an install needs, so that whoever reaches a new instance first cannot claim
 * it. `PIPESHUB_SETUP_TOKEN` sets it, and it stays valid until the operator changes it. Otherwise it is derived from
 * SECRET_KEY, a random seed kept in the key-value store and the number of organisations the install has ever had, so
 * every replica and every start can show the same one, and making an organisation ends it: no write has to succeed for
 * that, because a removed organisation keeps its record. Callers check it only while no organisation exists.
 */
export class SetupTokenService {
  /** The generated token this process last showed, so a failed attempt does not print it again. */
  private shown: string | undefined;

  constructor(
    private readonly store: SetupTokenStore,
    private readonly logger: Pick<Logger, 'warn' | 'error'>,
    /** Every organisation the install has had, removed ones too. */
    private readonly organisationsEver: () => Promise<number>,
    private readonly env: NodeJS.ProcessEnv = process.env,
    private readonly print: (line: string) => void = printLine,
  ) {}

  private preset(): string {
    return stripToken(this.env[SETUP_TOKEN_ENV] ?? '');
  }

  /** Throws when the preset token could never be accepted, so that a new install stops at start-up. */
  assertPresetUsable(): void {
    const preset = this.preset();
    const fault = preset === '' ? undefined : presetFault(preset);
    if (fault !== undefined) {
      throw new Error(
        `${SETUP_TOKEN_ENV} ${fault}, so no organisation could be created. Set a random value ` +
          '(openssl rand -hex 16), or unset it, and restart.',
      );
    }
  }

  /** Makes sure a token exists and tells the operator what it is. Call only while no organisation exists. */
  async announce(): Promise<void> {
    const preset = this.preset();
    this.assertPresetUsable();
    if (preset !== '') {
      this.logger.warn(
        `Creating the first organisation needs the setup token: the value of ${SETUP_TOKEN_ENV}.`,
      );
      return;
    }
    this.show(await this.generated());
  }

  private show(token: string): void {
    this.print(`Setup token for creating the first organisation: ${token}`);
    this.shown = token;
  }

  private async generated(): Promise<string> {
    const secretKey = ringSecret(SECRET_KEY_ENV, this.env);
    if (secretKey === '') {
      throw new Error(`${SECRET_KEY_ENV} is needed to make the setup token`);
    }
    const seed = await this.seed();
    const made = await this.organisationsEver();
    return createHmac('sha256', secretKey)
      .update(`pipeshub/setup-token/v1:${seed}:${String(made)}`)
      .digest('hex')
      .slice(0, 32);
  }

  /** The stored seed, made first if there is none. It is never removed. */
  private async seed(): Promise<string> {
    const current = await this.store.get<string>(SETUP_TOKEN_KEY);
    if (isSeed(current)) return current;
    let failure: unknown;
    try {
      // Compare-and-set, so replicas starting together keep one seed.
      // secret-writes: not a configuration key (the setup token's random seed, plain text by the key registry)
      await this.store.compareAndSet<string>(
        SETUP_TOKEN_KEY,
        current,
        randomBytes(16).toString('hex'),
      );
    } catch (error) {
      // The write may have been kept all the same (the notice after it can fail): the read below tells.
      failure = error;
    }
    const stored = await this.store.get<string>(SETUP_TOKEN_KEY);
    if (!isSeed(stored)) {
      // The write's own error when there was one, so an outage stays an outage to the caller.
      if (failure instanceof Error) throw failure;
      throw new Error('The setup token could not be stored');
    }
    return stored;
  }

  private async expectedHash(): Promise<Buffer | null> {
    const preset = this.preset();
    if (preset !== '') {
      return presetFault(preset) === undefined ? sha256(preset) : null;
    }
    const token = await this.generated();
    // Start-up may not have shown this one: its count failed, or an organisation has been made and removed since.
    if (token !== this.shown) this.show(token);
    return sha256(token);
  }

  /** Throws unless `presented` is the setup token. */
  async verify(presented: unknown): Promise<void> {
    const expected = await this.expectedHash();
    const given = typeof presented === 'string' ? stripToken(presented) : '';
    if (given === '') {
      throw new ForbiddenError(`A setup token is required. ${HOW_TO_FIND}`, {
        reasonCode: 'setup_token_required',
      });
    }
    // Both sides are SHA-256 digests, so the comparison takes the same time whatever was sent.
    if (expected === null || !timingSafeEqual(sha256(given), expected)) {
      throw new ForbiddenError(
        `The setup token is not correct. ${HOW_TO_FIND}`,
        {
          reasonCode: 'setup_token_invalid',
        },
      );
    }
  }
}
