import {
  MAX_KEPT_PINS,
  MAX_PINS,
  type PinnedItem,
  type PinsSeen,
} from './types';

export type KeptPin = PinnedItem & { place: number };

const nameOf = ({ kind, id }: PinnedItem): string => `${kind}/${id}`;

/**
 * Where one more pin of a person goes, given all they have now, the latest first. `giveUp`: every place is taken, and the new pin
 * takes that of this one. Both stores decide by this alone, on the pins they read a moment before they write.
 *
 * A pin that nobody asked about was made since, so its item was open then: it counts as one they see.
 */
export function roomFor<Pin extends KeptPin>(
  pins: readonly Pin[],
  { hidden, unread }: PinsSeen,
): { place: number } | { giveUp: Pin } | 'too-many' | 'unsure' {
  const [closed, unknown] = [hidden, unread].map(
    (items) => new Set(items.map(nameOf)),
  ) as [Set<string>, Set<string>];
  const others = pins.filter((pin) => !closed.has(nameOf(pin)));
  const seen = others.filter((pin) => !unknown.has(nameOf(pin)));
  if (seen.length >= MAX_PINS) return 'too-many';
  if (others.length >= MAX_PINS) return 'unsure';
  const taken = new Set(pins.map((pin) => pin.place));
  for (let place = 1; place <= MAX_KEPT_PINS; place += 1)
    if (!taken.has(place)) return { place };
  // More places than they can see pins: the rest are hidden ones.
  const oldest = pins.filter((pin) => closed.has(nameOf(pin))).at(-1);
  return oldest ? { giveUp: oldest } : 'too-many';
}
