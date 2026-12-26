/**
 * Shared behaviour for list tables (records, users, groups, teams): shift-click
 * range selection and a row click that leaves text selection and drags alone.
 */

/**
 * The ids between `anchorId` and `targetId` in screen order, both included.
 * Returns only `[targetId]` when the anchor is missing or no longer on screen.
 */
export function idsInRange(orderedIds: readonly string[], anchorId: string | null, targetId: string): string[] {
  const to = orderedIds.indexOf(targetId);
  const from = anchorId === null ? -1 : orderedIds.indexOf(anchorId);
  if (to === -1) return [];
  if (from === -1) return [targetId];
  const [lo, hi] = from <= to ? [from, to] : [to, from];
  return orderedIds.slice(lo, hi + 1);
}

/**
 * The selection after a click on `targetId`'s checkbox: a plain click toggles that row; a
 * shift-click sets every row from the anchor to the target to the target's new state.
 */
export function nextSelection(
  selected: ReadonlySet<string>,
  orderedIds: readonly string[],
  anchorId: string | null,
  targetId: string,
  shiftKey: boolean,
): Set<string> {
  const next = new Set(selected);
  const select = !selected.has(targetId);
  const ids = shiftKey ? idsInRange(orderedIds, anchorId, targetId) : [targetId];
  for (const id of ids) {
    if (select) next.add(id);
    else next.delete(id);
  }
  return next;
}

/** How far the pointer may travel between press and release and still count as a click. */
const CLICK_SLOP_PX = 4;

/**
 * Whether a click on a row should open it: not when the click ends a text selection
 * (someone copying a name or email) and not when the press turned into a drag.
 */
export function isPlainRowClick(
  down: { x: number; y: number } | null,
  up: { clientX: number; clientY: number },
  selectedText: string,
): boolean {
  if (selectedText.trim() !== '') return false;
  if (!down) return true;
  return Math.abs(up.clientX - down.x) <= CLICK_SLOP_PX && Math.abs(up.clientY - down.y) <= CLICK_SLOP_PX;
}
