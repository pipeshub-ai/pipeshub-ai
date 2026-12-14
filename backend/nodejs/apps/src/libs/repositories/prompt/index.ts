import { MongoPromptRepository } from './mongo';
import { PgPromptRepository } from './pg';
import { pickStore } from '../store-select';
import type { PromptRepository } from './types';

export * from './types';

let current: PromptRepository | undefined;

export const getPromptRepository = (): PromptRepository =>
  (current ??= pickStore<PromptRepository>('prompt', {
    postgres: () => new PgPromptRepository(),
    mongo: () => new MongoPromptRepository(),
  }));

/** Replaces the repository (tests); no argument restores the default for the selected store. */
export const setPromptRepository = (r?: PromptRepository): void => {
  current = r;
};
