/** Run `fn` with the process time zone set to `zone`, then put the previous zone back. */
export function inZone<T>(zone: string, fn: () => T): T {
  const before = process.env.TZ;
  process.env.TZ = zone;
  try {
    return fn();
  } finally {
    if (before === undefined) delete process.env.TZ;
    else process.env.TZ = before;
  }
}

/** Zones with a whole-hour, a half-hour and a negative half-hour offset in November. */
export const ZONES = ['UTC', 'Asia/Kolkata', 'America/St_Johns'] as const;
