import { DomainHttpError } from './domain-http.error';

export const SETUP_REQUIRED = 'SETUP_REQUIRED';

/** What an action needs set up first, in the names the client's setup card shows. */
export type SetupKind = 'llm' | 'embedding' | 'storage' | 'smtp';

/** The action needs settings an admin has not saved yet; the client shows its setup card for `missing`. */
export class SetupRequiredError extends DomainHttpError {
  constructor(missing: readonly SetupKind[]) {
    super(SETUP_REQUIRED, 'Finish setup to do this', 424, { missing });
  }
}
