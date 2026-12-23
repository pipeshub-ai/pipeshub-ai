import { DomainHttpError } from './domain-http.error';

export const SETUP_REQUIRED = 'SETUP_REQUIRED';

/** What an action needs set up first, in the names the client's setup card shows. */
export type SetupKind = 'llm' | 'embedding' | 'storage' | 'smtp';

// Slack and API callers get no setup card, only these words; they must read right to an admin and a member alike.
const MESSAGES: Record<SetupKind, string> = {
  llm: 'No AI model is connected yet. A workspace admin can add one in Settings → AI Models.',
  embedding:
    'No embedding model is chosen yet. A workspace admin can add one in Settings → AI Models.',
  storage:
    'File storage is not confirmed yet. A workspace admin can save it from the setup list in the PipesHub app.',
  smtp: 'Email is not set up yet. A workspace admin can set it up in Settings → Mail.',
};

/** The action needs settings an admin has not saved yet; the client shows its setup card for `missing`. */
export class SetupRequiredError extends DomainHttpError {
  /**
   * `canFix`: the caller is a workspace admin, so a surface without the setup card may link the settings.
   * `locked`: kinds in `missing` that the caller cannot set, admin or not.
   */
  constructor(
    missing: readonly SetupKind[],
    canFix = false,
    locked: readonly SetupKind[] = [],
  ) {
    super(
      SETUP_REQUIRED,
      missing.map((kind) => MESSAGES[kind]).join(' '),
      424,
      {
        missing,
        ...(canFix && { canFix }),
        ...(locked.length > 0 && { locked }),
      },
    );
  }
}
