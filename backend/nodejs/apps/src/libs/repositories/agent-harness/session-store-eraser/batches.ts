/** How many records one erasure statement or command names at most, on either store. */
export const ERASE_BATCH = 1_000;

/** Pinned specs one read or write carries: each is a few kilobytes, a large one megabytes. */
export const PIN_BATCH = 20;

export const chunks = <T>(items: readonly T[], size: number): T[][] =>
  Array.from({ length: Math.ceil(items.length / size) }, (_, index) =>
    items.slice(index * size, (index + 1) * size),
  );
