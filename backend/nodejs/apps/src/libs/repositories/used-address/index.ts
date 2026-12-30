import { MongoUsedAddressRepository } from './mongo';
import { PgUsedAddressRepository } from './pg';
import type { UsedAddressRepository } from './types';
import { pickStore } from '../store-select';

export * from './types';

let repo: UsedAddressRepository | undefined;

export const getUsedAddressRepository = (): UsedAddressRepository =>
  (repo ??= pickStore<UsedAddressRepository>('used-address', {
    postgres: () => new PgUsedAddressRepository(),
    mongo: () => new MongoUsedAddressRepository(),
  }));

/** Replaces the repository (tests, container wiring); no argument restores the default for the selected store. */
export const setUsedAddressRepository = (r?: UsedAddressRepository): void => {
  repo = r;
};
