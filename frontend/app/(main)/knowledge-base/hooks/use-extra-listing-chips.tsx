import type { ReactNode } from 'react';
import type { ListingExtraNotice, ListingExtras } from '../listing-extras';

const NO_KEYS: readonly string[] = [];

/**
 * Which extra parameters the link and the filter carry (`keys`), whether that is settled (`known`: while it is not, the listing
 * waits and nothing is dropped; a parameter leaves the link only once `known` is true and it is not in `keys`, so a failed read, which is
 * never `known`, never deletes a link), and whether the answer could not be read for good (`unreadable`).
 */
export interface ListingExtraKeys {
  keys: readonly string[];
  known: boolean;
  unreadable?: boolean;
}

export function useListingExtraKeys(): ListingExtraKeys {
  return { keys: NO_KEYS, known: true };
}

/** Puts the extras read from a link into the shape the edition accepts (this edition: as they are). */
export function normalizeListingExtras(bag: ListingExtras | undefined): ListingExtras | undefined {
  return bag;
}

export interface ExtraListingChipsArgs {
  /** The extra parameters being edited (staged until the bar's Apply). */
  bag: ListingExtras;
  setBag: (next: ListingExtras) => void;
  /** The rows the listing shows now, for chips whose options come from them. */
  rows?: readonly object[];
}

/** Extra filter chips for the filter bar, after Author (none). */
export function useExtraListingChips(_args: ExtraListingChipsArgs): ReactNode {
  return null;
}

/** What to say about a listing's error or answer while extra parameters are active (nothing). */
export function interpretExtraListing(_input: { error?: unknown; data?: unknown; bag: ListingExtras | undefined }): ListingExtraNotice | null {
  return null;
}
