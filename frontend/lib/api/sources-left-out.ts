/** Rows of a list, marked when the server did not read every source the person can open records in for it. */
export type Listed<T> = T[] & { leftOut?: true };

/** `rows` with the mark the response's headers carry; without it they stay the plain list. */
export function listedWith<T>(rows: T[], headers: unknown): Listed<T> {
  const said = (headers as Record<string, unknown> | undefined)?.['x-pipeshub-sources-left-out'];
  return said === 'true' ? Object.assign(rows, { leftOut: true as const }) : rows;
}
