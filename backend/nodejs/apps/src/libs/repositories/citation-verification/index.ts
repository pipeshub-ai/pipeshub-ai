import { pickStore } from '../store-select';
import { MongoCitationVerificationStore } from './mongo';
import { PgCitationVerificationStore } from './pg';
import type {
  CitationVerificationReader,
  CitationVerificationWriter,
} from './types';

export * from './types';

let store: CitationVerificationWriter | undefined;

const selected = (): CitationVerificationWriter =>
  (store ??= pickStore<CitationVerificationWriter>('citation-verification', {
    mongo: () => new MongoCitationVerificationStore(),
    postgres: () => new PgCitationVerificationStore(),
  }));

/** What a citation's verification says, for anyone who shows or serves one. */
export const getCitationVerificationReader = (): CitationVerificationReader =>
  selected();

/** For the verifier alone (`tests/libs/repositories/citation-verification-writers.test.ts` holds the list). */
export const getCitationVerificationWriter = (): CitationVerificationWriter =>
  selected();
