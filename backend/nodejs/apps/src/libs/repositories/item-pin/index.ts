import { pickStore } from '../store-select';
import { MongoItemPinRepository } from './mongo';
import { PgItemPinRepository } from './pg';
import type { ItemPinRepository } from './types';

export * from './types';

let current: ItemPinRepository | undefined;

export const getItemPinRepository = (): ItemPinRepository =>
  (current ??= pickStore<ItemPinRepository>('item-pin', {
    postgres: () => new PgItemPinRepository(),
    mongo: () => new MongoItemPinRepository(),
  }));

/** Replaces the repository (tests); no argument restores the default for the selected store. */
export const setItemPinRepository = (r?: ItemPinRepository): void => {
  current = r;
};
