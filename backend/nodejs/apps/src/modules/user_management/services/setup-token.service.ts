import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { ForbiddenError } from '../../../libs/errors/http.errors';
import type { Logger } from '../../../libs/services/logger.service';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';

/** Holds the SHA-256 of a generated token, never the token. A plain key in secret_key_registry.json. */
export const SETUP_TOKEN_KEY = '/system/setupTokenHash';
export const SETUP_TOKEN_ENV = 'PIPESHUB_SETUP_TOKEN';
export const MIN_SETUP_TOKEN_LENGTH = 16;

const HOW_TO_FIND =
  `It is shown at the end of the installer, is the setup-token key of the app's Kubernetes Secret, or is the value of ` +
  `${SETUP_TOKEN_ENV}; a generated one is in the application log (search for "Setup token").`;

type SetupTokenStore = Pick<
  KeyValueStoreService,
  'get' | 'compareAndSet' | 'delete'
>;

const sha256 = (value: string): Buffer =>
  createHash('sha256').update(value, 'utf8').digest();

const isStoredHash = (value: unknown): value is string =>
  typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);

/**
 * The one-time token that the first organisation of an install needs, so that whoever reaches a new instance first
 * cannot claim it. `PIPESHUB_SETUP_TOKEN` sets it; otherwise one is generated once for all replicas, its hash kept in
 * the key-value store and the token itself written to the log once. Callers check it only while no organisation exists.
 */
export class SetupTokenService {
  constructor(
    private readonly store: SetupTokenStore,
    private readonly logger: Pick<Logger, 'warn' | 'error'>,
    private readonly hasOrganisation: () => Promise<boolean>,
    private readonly env: NodeJS.ProcessEnv = process.env,
  ) {}

  private preset(): string {
    return this.env[SETUP_TOKEN_ENV]?.trim() ?? '';
  }

  /** Throws when the preset token could never be accepted, so that a new install stops at start-up. */
  assertPresetUsable(): void {
    const preset = this.preset();
    if (preset !== '' && preset.length < MIN_SETUP_TOKEN_LENGTH) {
      throw new Error(
        `${SETUP_TOKEN_ENV} is shorter than ${String(MIN_SETUP_TOKEN_LENGTH)} characters, so no organisation ` +
          'could be created. Set a longer random value (openssl rand -hex 16), or unset it, and restart.',
      );
    }
  }

  /** Makes sure a token exists and tells the operator where it is. Call only while no organisation exists. */
  async announce(): Promise<void> {
    const preset = this.preset();
    this.assertPresetUsable();
    if (preset !== '') {
      this.logger.warn(
        `Creating the first organisation needs the setup token: the value of ${SETUP_TOKEN_ENV}.`,
      );
      return;
    }
    if (!(await this.generateOnce())) {
      this.logger.warn(
        'Creating the first organisation needs the setup token that was written to the log when it was generated. ' +
          `If that log is gone, set ${SETUP_TOKEN_ENV} and restart.`,
      );
    }
  }

  /** True when this call generated the token (and logged it). */
  private async generateOnce(): Promise<boolean> {
    const current = await this.store.get<string>(SETUP_TOKEN_KEY);
    if (isStoredHash(current)) return false;
    const token = randomBytes(16).toString('hex');
    // Compare-and-set, so replicas starting together keep one token and only its writer logs it.
    // secret-writes: not a configuration key (the SHA-256 of the setup token, plain text by the key registry)
    const stored = await this.store.compareAndSet<string>(
      SETUP_TOKEN_KEY,
      current,
      sha256(token).toString('hex'),
    );
    if (!stored) return false;
    // A sign-up that counted no organisation may get here after another has created it and removed its token: a new
    // token must not be left behind, to work if that organisation is ever deleted. If that cannot be told, the token is
    // logged: a stored token that nobody was shown would leave a new install with no way to sign up.
    if (await this.hasOrganisation().catch(() => false)) {
      await this.store.delete(SETUP_TOKEN_KEY);
      return false;
    }
    this.logger.warn(
      `Setup token for creating the first organisation (shown only once): ${token}`,
    );
    return true;
  }

  private async expectedHash(): Promise<Buffer | null> {
    const preset = this.preset();
    if (preset !== '') {
      return preset.length < MIN_SETUP_TOKEN_LENGTH ? null : sha256(preset);
    }
    // An install whose token was never generated (or was retired before its organisation was deleted) gets one now.
    await this.generateOnce();
    const stored = await this.store.get<string>(SETUP_TOKEN_KEY);
    return isStoredHash(stored) ? Buffer.from(stored, 'hex') : null;
  }

  /** Throws unless `presented` is the setup token. */
  async verify(presented: unknown): Promise<void> {
    const expected = await this.expectedHash();
    const given = typeof presented === 'string' ? presented.trim() : '';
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

  /** Forgets a generated token once the organisation exists, so it can never be used again. */
  async retire(): Promise<void> {
    await this.store.delete(SETUP_TOKEN_KEY);
  }
}
