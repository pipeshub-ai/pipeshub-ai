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
    'File storage is not confirmed yet. A workspace admin can save it in Settings → Storage.',
  smtp: 'Email is not set up yet. A workspace admin can set it up in Settings → Mail.',
};

/** The action needs settings an admin has not saved yet; the client shows its setup card for `missing`. */
export class SetupRequiredError extends DomainHttpError {
  constructor(missing: readonly SetupKind[]) {
    super(
      SETUP_REQUIRED,
      missing.map((kind) => MESSAGES[kind]).join(' '),
      424,
      { missing },
    );
  }
}
