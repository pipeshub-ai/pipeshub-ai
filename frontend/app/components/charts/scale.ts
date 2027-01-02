/** Whole, round numbers from 0 up to or past `max`, about four steps. */
export function ticks(max: number): number[] {
  const raw = Math.max(max, 1) / 4;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = Math.max(1, ([1, 2, 5, 10].find((n) => n * power >= raw) ?? 10) * power);
  const count = Math.max(1, Math.ceil(max / step));
  return Array.from({ length: count + 1 }, (_, i) => i * step);
}

/** The places of at most `most` labels among `length`, evenly apart and always with the last. */
export function everyNth(length: number, most: number): number[] {
  const step = Math.ceil(length / most);
  return Array.from({ length }, (_, i) => i).filter((i) => (length - 1 - i) % step === 0);
}
