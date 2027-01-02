/**
 * ENGINE-SETUP: every check coding engines need, from what the picker already reads, as one answer the settings
 * page and the operator's CLI show alike. Each check is `ok`, `action_needed` (with its fix) or `unknown`: a source
 * that could not be read is unknown, never ok and never "not installed" (AGENTS.md: an outage is not an absence).
 */
import type { CodingEngineView } from '../contracts/generated/ext/pipeshub/api/coding-engine-view';

export type CodingEngineSetup = NonNullable<CodingEngineView['setup']>;
export type SetupCheck = CodingEngineSetup['checks'][number];
export type SetupCheckId = SetupCheck['id'];
export type SetupState = SetupCheck['state'];
export type SetupFix = NonNullable<SetupCheck['fix']>;
export type SetupReasonCode = NonNullable<SetupCheck['reasonCode']>;
export type ImagesReasonCode = NonNullable<
  NonNullable<SetupCheck['engines']>[number]['reasonCode']
>;
const ENGINE_PROFILE_UNTRUSTED: ImagesReasonCode = 'engine_profile_untrusted';
const ENGINE_IMAGE_MISSING: ImagesReasonCode = 'engine_image_missing';

/** Org-wide checks first, then each engine's: the order the contract lists them in. */
export const SETUP_CHECK_ORDER: readonly SetupCheckId[] = [
  'engine_sandbox',
  'engine_runs',
  'isolation',
  'images',
  'models',
  'labs',
];
const PER_ENGINE: ReadonlySet<SetupCheckId> = new Set([
  'isolation',
  'images',
  'models',
]);

export const ADMIN_GUIDE_URL =
  'https://github.com/pipeshub-ai/pipeshub-ai/blob/main/docs/agent-harness-v2/guides/admin-guide.md';
export const GVISOR_GUIDE_URL =
  'https://github.com/pipeshub-ai/pipeshub-ai/blob/main/deployment/docker-compose/GVISOR.md';
export const ENABLE_ENGINES_COMMAND = './install.sh --enable-engines';
export const INSTALL_GVISOR_COMMAND = './install.sh --install-gvisor';
export const RECONFIGURE_COMMAND = './install.sh --reconfigure';
export const AI_MODELS_PAGE = '/workspace/ai-models';
export const LABS_PAGE = '/workspace/labs';
/** What an admin does for an ACP engine whose profile no key this deployment trusts signed: no installer flag does it. */
export const ACP_PROFILES_GUIDE_URL = `${ADMIN_GUIDE_URL}#acp-engines-on-a-source-build`;

const doc = (value: string): SetupFix => ({ kind: 'doc_link', value });
const app = (value: string): SetupFix => ({ kind: 'app_link', value });
const command = (value: string): SetupFix => ({
  kind: 'server_command',
  value,
});

/**
 * Each check's fix for an org admin, and for anyone else. A server command is the operator's (the Compose installer's
 * flags, checked by tests/cohesion/test_install_flags_exist.py); anyone else gets the guide that names it. The engine
 * sandbox is missing only where the broker says so (Helm today), where the installer is not the fix.
 */
const FIXES: Readonly<
  Record<SetupCheckId, { admin: SetupFix; member: SetupFix }>
> = {
  engine_sandbox: {
    admin: doc(`${ADMIN_GUIDE_URL}#gvisor`),
    member: doc(`${ADMIN_GUIDE_URL}#gvisor`),
  },
  engine_runs: {
    admin: command(ENABLE_ENGINES_COMMAND),
    member: doc(`${ADMIN_GUIDE_URL}#turning-the-harness-on`),
  },
  isolation: {
    admin: command(INSTALL_GVISOR_COMMAND),
    member: doc(GVISOR_GUIDE_URL),
  },
  images: {
    admin: command(ENABLE_ENGINES_COMMAND),
    member: doc(`${ADMIN_GUIDE_URL}#which-engines-and-how-they-run`),
  },
  models: { admin: app(AI_MODELS_PAGE), member: app(AI_MODELS_PAGE) },
  labs: { admin: app(LABS_PAGE), member: app(LABS_PAGE) },
};

/** Why this server leaves engines no sandbox: code execution off, or no sandbox broker (by SANDBOX_MODE, or no address for one). */
export type SandboxModeGap = 'code_execution_off' | 'no_sandbox_broker';

/**
 * What SANDBOX_MODE says of the engine sandbox, as the installer reads it (install.sh `engines_unsupported_reason`):
 * `broker` and `docker` (a docker install may run the broker, and does while it migrates to it) leave the answer to
 * the broker; `e2b`, `local` and `boxd` run code without it; blank, or a value no service knows (code execution then refuses
 * to start, app/agent_loop_lib/sandbox/coding/settings.py), turns code execution off. Unset: the broker answers.
 */
export function sandboxModeGap(
  mode: string | undefined,
): SandboxModeGap | null {
  if (mode === undefined) return null;
  const value = mode.trim().toLowerCase();
  if (value === 'broker' || value === 'docker') return null;
  return value === 'e2b' || value === 'local' || value === 'boxd'
    ? 'no_sandbox_broker'
    : 'code_execution_off';
}

/** What each source answered; `null` where it could not be read or did not say. */
export interface SetupReadings {
  /** The broker's `engineSandbox`: true missing, false present. */
  sandboxMissing: boolean | null;
  /** This server leaves engines no sandbox: the broker is not asked, and the checks that need it wait on it. */
  sandboxGap?: SandboxModeGap | null;
  /** The broker could not be reached (no such host, refused, timed out): its unknown checks say so. */
  brokerUnreachable?: boolean;
  /** Live workers: one runs engines (`live`), live workers run none (`absent`), or no worker told (`unknown`). */
  engineRuns: 'live' | 'absent' | 'unknown';
  /** The org's Labs Agent harness switch. */
  labs: boolean | null;
  /** The engines the org may use, in release order, each with its per-engine checks. */
  engines: ReadonlyArray<{
    kind: string;
    isolation: SetupState;
    images: SetupState;
    models: SetupState;
    /** Its profile is signed by no key this deployment trusts (the broker's enginesUntrusted), whatever its image. */
    untrusted?: boolean;
    /** The server has no image for it (the broker's enginesUnavailable). */
    missing?: boolean;
  }>;
}

/** Each SANDBOX_MODE gap's fix: the installer's for blank (an admin's command), the guide otherwise. */
const GAP_FIXES: Readonly<
  Record<SandboxModeGap, { admin: SetupFix; member: SetupFix }>
> = {
  code_execution_off: {
    admin: command(RECONFIGURE_COMMAND),
    member: doc(`${ADMIN_GUIDE_URL}#turning-the-harness-on`),
  },
  no_sandbox_broker: {
    admin: doc(`${ADMIN_GUIDE_URL}#turning-the-harness-on`),
    member: doc(`${ADMIN_GUIDE_URL}#turning-the-harness-on`),
  },
};

/** The checks that read the broker; with no engine sandbox the first three wait on engine_sandbox. */
const BROKER_CHECKS: ReadonlySet<SetupCheckId> = new Set([
  'engine_sandbox',
  'isolation',
  'images',
]);
const WAIT_ON_SANDBOX: ReadonlySet<SetupCheckId> = new Set([
  'engine_runs',
  'isolation',
  'images',
]);

const known = (value: boolean | null, okWhen: boolean): SetupState =>
  value === null ? 'unknown' : value === okWhen ? 'ok' : 'action_needed';

const RANK: Readonly<Record<SetupState, number>> = {
  ok: 0,
  unknown: 1,
  action_needed: 2,
};

/**
 * The worst of the engines' states. With no engine listed (the org's ceiling allows none) no engine fails the check;
 * `ready` is still false, as `readyEngines` is empty.
 */
const worst = (states: readonly SetupState[]): SetupState =>
  states.reduce<SetupState>((a, b) => (RANK[b] > RANK[a] ? b : a), 'ok');

/**
 * The setup answer. Ready: every org-wide check ok and one engine at least ok on every per-engine check. Only an
 * admin's answer carries a `server_command`; anyone else's has the guide in its place.
 */
export function deriveSetup(
  readings: SetupReadings,
  viewer: { admin: boolean },
): CodingEngineSetup {
  const gap = readings.sandboxGap ?? null;
  if (gap !== null) return withoutSandbox(readings, gap, viewer);
  const orgWide: Record<'engine_sandbox' | 'engine_runs' | 'labs', SetupState> =
    {
      engine_sandbox: known(readings.sandboxMissing, false),
      engine_runs:
        readings.engineRuns === 'live'
          ? 'ok'
          : readings.engineRuns === 'absent'
            ? 'action_needed'
            : 'unknown',
      labs: known(readings.labs, true),
    };
  const unreachable = readings.brokerUnreachable === true;
  const checks = SETUP_CHECK_ORDER.map((id): SetupCheck => {
    const check = checkOf(id, readings, orgWide, viewer);
    return unreachable && check.state === 'unknown' && BROKER_CHECKS.has(id)
      ? { ...check, reasonCode: 'broker_unreachable' }
      : check;
  });
  const readyEngines = readings.engines
    .filter(
      (e) => e.isolation === 'ok' && e.images === 'ok' && e.models === 'ok',
    )
    .map((e) => e.kind);
  const ready =
    Object.values(orgWide).every((state) => state === 'ok') &&
    readyEngines.length > 0;
  return { ready, readyEngines, checks };
}

function checkOf(
  id: SetupCheckId,
  readings: SetupReadings,
  orgWide: Record<'engine_sandbox' | 'engine_runs' | 'labs', SetupState>,
  viewer: { admin: boolean },
): SetupCheck {
  if (!PER_ENGINE.has(id)) {
    return withFix(id, orgWide[id as keyof typeof orgWide], viewer);
  }
  const key = id as 'isolation' | 'images' | 'models';
  const engines = readings.engines.map((engine) => {
    const reasonCode = key === 'images' ? imagesCause(engine) : undefined;
    return {
      kind: engine.kind,
      state: engine[key],
      ...(reasonCode === undefined ? {} : { reasonCode }),
    };
  });
  const check = {
    ...withFix(id, worst(engines.map((e) => e.state)), viewer),
    engines,
  };
  // --enable-engines builds images and trusts no profile: offered for an untrusted engine alone, it would send the
  // admin back to the command they just ran.
  const failing = engines.filter((engine) => engine.state === 'action_needed');
  return key === 'images' &&
    failing.length > 0 &&
    failing.every((engine) => engine.reasonCode === ENGINE_PROFILE_UNTRUSTED)
    ? { ...check, fix: doc(ACP_PROFILES_GUIDE_URL) }
    : check;
}

/**
 * Why an engine fails images, so no client infers it from the picker (which leaves out an ACP engine with no image).
 * Trust first: an untrusted engine stays refused once its image is built.
 */
function imagesCause(
  engine: SetupReadings['engines'][number],
): ImagesReasonCode | undefined {
  if (engine.images !== 'action_needed') return undefined;
  if (engine.untrusted === true) return ENGINE_PROFILE_UNTRUSTED;
  return engine.missing === true ? ENGINE_IMAGE_MISSING : undefined;
}

/**
 * This server leaves engines no sandbox: engine_sandbox needs action with the gap's own fix, and the checks that
 * need a sandbox (engine runs, isolation, images) wait on it with no fix of their own, so the page shows one fix and
 * no dead one (`./install.sh --enable-engines` refuses such an install). Models and Labs read as ever.
 */
function withoutSandbox(
  readings: SetupReadings,
  gap: SandboxModeGap,
  viewer: { admin: boolean },
): CodingEngineSetup {
  const labs = known(readings.labs, true);
  const checks = SETUP_CHECK_ORDER.map((id): SetupCheck => {
    if (id === 'engine_sandbox') {
      const fixes = GAP_FIXES[gap];
      return {
        id,
        state: 'action_needed',
        reasonCode: gap,
        fix: viewer.admin ? fixes.admin : fixes.member,
      };
    }
    if (WAIT_ON_SANDBOX.has(id)) {
      return {
        id,
        state: 'action_needed',
        reasonCode: 'needs_engine_sandbox',
        ...(PER_ENGINE.has(id)
          ? {
              engines: readings.engines.map((engine) => ({
                kind: engine.kind,
                state: 'action_needed' as const,
              })),
            }
          : {}),
      };
    }
    if (id === 'labs') return withFix(id, labs, viewer);
    const engines = readings.engines.map((engine) => ({
      kind: engine.kind,
      state: engine.models,
    }));
    return {
      ...withFix(id, worst(engines.map((e) => e.state)), viewer),
      engines,
    };
  });
  return { ready: false, readyEngines: [], checks };
}

function withFix(
  id: SetupCheckId,
  state: SetupState,
  viewer: { admin: boolean },
): SetupCheck {
  if (state !== 'action_needed') return { id, state };
  const fixes = FIXES[id];
  return { id, state, fix: viewer.admin ? fixes.admin : fixes.member };
}

const LABELS: Readonly<Record<SetupCheckId, string>> = {
  engine_sandbox: 'Engine sandbox',
  engine_runs: 'Engine runs',
  isolation: 'Sandbox isolation',
  images: 'Engine images',
  models: 'Model access',
  labs: 'Labs: Agent harness',
};

/** The installer's own sentences (install.sh `engines_unsupported_reason`), for the CLI. */
const REASON_LINES: Readonly<Partial<Record<SetupReasonCode, string>>> = {
  code_execution_off:
    'code execution is off on this install (SANDBOX_MODE is blank, or not a mode the app knows); coding engines need the sandbox broker (./install.sh --reconfigure, slim or full)',
  no_sandbox_broker:
    'this install runs code without the sandbox broker; coding engines need it (set SANDBOX_MODE=broker in .env and re-run)',
  needs_engine_sandbox: 'waits on the engine sandbox',
  broker_unreachable: 'the sandbox broker could not be reached',
};

const STATE_WORDS: Readonly<Record<SetupState, string>> = {
  ok: 'ok',
  action_needed: 'action needed',
  unknown: 'unknown (could not be read)',
};

/** The setup as the CLI prints it: one line per check, its engines and its fix beneath it. */
export function setupLines(setup: CodingEngineSetup): string[] {
  const lines = [
    setup.ready
      ? `Coding engines are ready: ${setup.readyEngines.join(', ')}`
      : 'Coding engines are not ready',
  ];
  // The per-engine checks list every engine the org's ceiling allows, installed or not, read or not.
  if (!setup.checks.some((check) => (check.engines ?? []).length > 0)) {
    lines.push("  This organization's engine profile allows no coding engine");
  }
  for (const check of setup.checks) {
    lines.push(`  ${LABELS[check.id].padEnd(20)} ${STATE_WORDS[check.state]}`);
    const reason =
      check.reasonCode !== undefined
        ? REASON_LINES[check.reasonCode]
        : undefined;
    if (reason !== undefined) lines.push(`      ${reason}`);
    for (const engine of check.engines ?? []) {
      if (engine.state !== 'ok') {
        lines.push(`      ${engine.kind}: ${STATE_WORDS[engine.state]}`);
      }
    }
    if (check.fix !== undefined) {
      const how =
        check.fix.kind === 'server_command'
          ? 'run'
          : check.fix.kind === 'app_link'
            ? 'open'
            : 'read';
      lines.push(`      fix: ${how} ${check.fix.value}`);
    }
  }
  return lines;
}
