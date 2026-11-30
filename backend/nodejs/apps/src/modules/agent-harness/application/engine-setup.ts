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
export const AI_MODELS_PAGE = '/workspace/ai-models';
export const LABS_PAGE = '/workspace/labs';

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

/** What each source answered; `null` where it could not be read or did not say. */
export interface SetupReadings {
  /** The broker's `engineSandbox`: true missing, false present. */
  sandboxMissing: boolean | null;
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
  }>;
}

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
  const checks = SETUP_CHECK_ORDER.map((id): SetupCheck => {
    if (!PER_ENGINE.has(id)) {
      return withFix(id, orgWide[id as keyof typeof orgWide], viewer);
    }
    const key = id as 'isolation' | 'images' | 'models';
    const engines = readings.engines.map((engine) => ({
      kind: engine.kind,
      state: engine[key],
    }));
    return {
      ...withFix(id, worst(engines.map((e) => e.state)), viewer),
      engines,
    };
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
