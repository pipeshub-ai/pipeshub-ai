/**
 * Deployment settings of the AI modes, read from the environment at each call.
 * `PIPESHUB_PRIVATE_AI_MODES` (default off, from the contract) offers the
 * Private modes; `PIPESHUB_AI_MODE` names the deployment's floor, a Private
 * mode it runs instead of cloud: it replaces a stored or default cloud mode and
 * cloud cannot be chosen, while a stored Private mode, whichever it is, is kept.
 */
import { parseEnvFlag } from '../../libs/utils/env-flags';
import { DEPLOYMENT_ONLY, isPrivateMode, type AiMode } from './contract';

type Env = Readonly<Record<string, string | undefined>>;

export const PRIVATE_MODES_SWITCH = 'PIPESHUB_PRIVATE_AI_MODES';
export const DEPLOYMENT_MODE_ENV = 'PIPESHUB_AI_MODE';
const PRIVATE_ADDRESS_SWITCH = 'PIPESHUB_BLOCK_PRIVATE_ADDRESSES';

/** Whether an admin may choose a Private mode. */
export function privateModesAvailable(env: Env = process.env): boolean {
  return parseEnvFlag(
    PRIVATE_MODES_SWITCH,
    env[PRIVATE_MODES_SWITCH],
    DEPLOYMENT_ONLY[PRIVATE_MODES_SWITCH]?.default === true,
    env,
  );
}

/** `PIPESHUB_AI_MODE` names no mode this version knows. */
export class InvalidDeploymentModeError extends Error {
  readonly reasonCode = 'invalid_ai_mode_env';

  constructor() {
    super(
      `${DEPLOYMENT_MODE_ENV} must be empty, cloud, or a private mode (${(
        DEPLOYMENT_ONLY[DEPLOYMENT_MODE_ENV]?.values ?? []
      )
        .filter(Boolean)
        .join(', ')})`,
    );
    this.name = 'InvalidDeploymentModeError';
  }
}

/**
 * The deployment's Private floor, or null when it has none. A value that names
 * no known mode throws instead of reading as "no floor": a typo of a Private
 * mode must never let the deployment be read as cloud.
 */
export function deploymentFloor(env: Env = process.env): AiMode | null {
  const raw = (env[DEPLOYMENT_MODE_ENV] ?? '').trim();
  if (raw === '' || raw === 'cloud') return null;
  if (isPrivateMode(raw)) return raw as AiMode;
  throw new InvalidDeploymentModeError();
}

/**
 * Whether the deployment refuses model endpoints on private addresses (the
 * same switch and words the Python endpoint check reads), which no Private
 * mode can work under.
 */
export function privateEndpointsBlocked(env: Env = process.env): boolean {
  return ['true', '1', 'yes', 'on'].includes(
    (env[PRIVATE_ADDRESS_SWITCH] ?? '').trim().toLowerCase(),
  );
}
