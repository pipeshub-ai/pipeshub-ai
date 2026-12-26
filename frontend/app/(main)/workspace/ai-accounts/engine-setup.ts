/**
 * ENGINE-SETUP as the pages read it: the checklist's counts, each engine's card state, and which failing checks an
 * admin has already dismissed the banner for. The server decides every check; this only arranges its answer.
 */
import { isAcpEngine } from './access-copy';
import type { CodingEngineView, EngineSetup, SetupCheck, SetupCheckId } from './types';

/** Where an admin reads how engines are set up, Claude Code's own binary among them. */
export const ADMIN_GUIDE_URL =
  'https://github.com/pipeshub-ai/pipeshub-ai/blob/main/docs/agent-harness-v2/guides/admin-guide.md';
export const ENGINES_GUIDE_URL = `${ADMIN_GUIDE_URL}#which-engines-and-how-they-run`;
/** AI settings: where the checklist is. */
export const AI_SETTINGS_PAGE = '/workspace/ai-access';

/** Dispatched on `window` with the view a page just read, so the workspace banner follows a re-check. */
export const ENGINE_SETUP_READ = 'pipeshub:engine-setup-read';

/** The checks that hold for the whole org; the others are each engine's own. */
const ORG_WIDE: ReadonlySet<SetupCheckId> = new Set(['engine_sandbox', 'engine_runs', 'labs']);

/**
 * An engine the org's own rules turn off, not this server's setup: its AI rules refuse the route, its groups leave
 * the reader out, or its engine profile no longer allows it.
 */
export const OFF_FOR_ORG: ReadonlySet<string> = new Set(['org_policy_refused', 'engine_group_required', 'engine_profile_widening']);

/** The server answered a setup and it is not ready: people are told engines are not set up yet. */
export const isSetupPending = (view: Pick<CodingEngineView, 'setup'>): boolean => view.setup?.ready === false;

/** The checks that need an admin's action, in the server's order. */
export const failingChecks = (setup: EngineSetup): SetupCheckId[] =>
  setup.checks.filter((check) => check.state === 'action_needed').map((check) => check.id);

/** "3 of 5 ready": the checks that pass, of all of them. */
export function setupCounts(setup: EngineSetup): { ok: number; total: number } {
  return { ok: setup.checks.filter((check) => check.state === 'ok').length, total: setup.checks.length };
}

/** The engines a per-engine check is not ok for, in the server's order. */
export function enginesNotOk(check: SetupCheck): string[] {
  return (check.engines ?? []).filter((engine) => engine.state !== 'ok').map((engine) => engine.kind);
}

export type EngineCardState = 'ready' | 'needs_setup' | 'off_for_org';

export interface EngineCard {
  kind: string;
  /** Only for an engine not installed here: the release version its image must be built at. */
  version?: string;
  state: EngineCardState;
  /** For `needs_setup`: the checks that are not ok for this engine, org-wide ones included. */
  checks: SetupCheckId[];
}

/**
 * One card per engine the org allows: Ready when every check is ok for it, Off for your org when the org's own rules
 * turn it off, Needs setup otherwise (naming the checks). An ACP engine whose image check fails can never run here
 * (no signed profile on this server): it goes to `unavailable`, which the page keeps collapsed.
 */
export function engineCards(view: CodingEngineView): { cards: EngineCard[]; unavailable: EngineCard[] } {
  const setup = view.setup;
  const kinds = [...view.engines.map((engine) => engine.kind)];
  for (const check of setup?.checks ?? []) {
    for (const engine of check.engines ?? []) if (!kinds.includes(engine.kind)) kinds.push(engine.kind);
  }
  const cards: EngineCard[] = [];
  const unavailable: EngineCard[] = [];
  for (const kind of kinds) {
    const option = view.engines.find((engine) => engine.kind === kind);
    const notOk = (setup?.checks ?? [])
      .filter((check) =>
        ORG_WIDE.has(check.id)
          ? check.state !== 'ok'
          : (check.engines ?? []).some((engine) => engine.kind === kind && engine.state !== 'ok'),
      )
      .map((check) => check.id);
    const state: EngineCardState =
      option && !option.available && option.reason !== null && OFF_FOR_ORG.has(option.reason)
        ? 'off_for_org'
        : setup
          ? setup.readyEngines.includes(kind) && notOk.length === 0
            ? 'ready'
            : 'needs_setup'
          : option?.available
            ? 'ready'
            : 'needs_setup';
    const card: EngineCard = { kind, state, checks: state === 'needs_setup' ? notOk : [] };
    if (option?.version) card.version = option.version;
    const imageFails = (setup?.checks ?? []).some(
      (check) =>
        check.id === 'images' &&
        (check.engines ?? []).some((engine) => engine.kind === kind && engine.state === 'action_needed'),
    );
    if (isAcpEngine(kind) && (option?.reason === 'engine_profile_untrusted' || (!option && imageFails))) {
      unavailable.push(card);
    } else {
      cards.push(card);
    }
  }
  return { cards, unavailable };
}

const DISMISSED_PREFIX = 'pipeshub:engine-setup-dismissed:';

/** The failing checks the admin dismissed the banner for in this org; null when not dismissed or storage is closed. */
export function readDismissed(orgId: string): SetupCheckId[] | null {
  try {
    const raw = window.localStorage.getItem(`${DISMISSED_PREFIX}${orgId}`);
    const parsed: unknown = raw ? JSON.parse(raw) : null;
    return Array.isArray(parsed) ? parsed.filter((id): id is SetupCheckId => typeof id === 'string') : null;
  } catch {
    return null;
  }
}

export function writeDismissed(orgId: string, failing: readonly SetupCheckId[]): void {
  try {
    window.localStorage.setItem(`${DISMISSED_PREFIX}${orgId}`, JSON.stringify([...failing]));
  } catch {
    // Private mode or blocked storage: the banner is hidden for this page view only.
  }
}

/** The banner comes back only when a check fails that was not failing when it was dismissed. */
export const bannerDismissed = (failing: readonly SetupCheckId[], dismissed: readonly SetupCheckId[] | null): boolean =>
  dismissed !== null && failing.every((id) => dismissed.includes(id));
