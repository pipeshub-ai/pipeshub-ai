import {
  REMOVED_SIGN_IN_METHODS,
  RENAMED_SIGN_IN_METHODS,
} from '../../../edition';

export interface StoredAuthStep {
  order: number;
  allowedMethods: { type: string }[];
}

/** A step as read back from the database, where older documents may lack fields. */
interface SavedAuthStep {
  order?: number;
  allowedMethods?: { type: string }[];
}

export interface CleanedAuthSteps {
  steps: StoredAuthStep[];
  /** Removed methods the policy named, in the order first seen. */
  removed: string[];
  /** True when the policy differs from what was stored. */
  changed: boolean;
  /** The steps of `steps` that lost a held method. */
  heldSteps: StoredAuthStep[];
}

/**
 * Rewrites a stored sign-in policy without the removed methods. A policy that
 * named one also gets password sign-in, so nobody is left without a way in.
 * `unavailable` (the edition's sign-in gate) is read for reading only: callers
 * never store the result, so the saved policy is kept. A step that loses a held
 * method gets password only when nothing else in it remains.
 */
export function withoutRemovedSignInMethods(
  stored: readonly SavedAuthStep[] | undefined | null,
  unavailable: readonly string[] = [],
): CleanedAuthSteps {
  const removed: string[] = [];
  const seen = new Set<string>();
  let removedFor1_0 = false;
  // Each step's methods, and whether it lost a held method.
  const read: { allowedMethods: { type: string }[]; lostHeld: boolean }[] = [];

  const byOrder = [...(stored ?? [])].sort(
    (a, b) => (a.order ?? 0) - (b.order ?? 0),
  );
  for (const step of byOrder) {
    const allowedMethods: { type: string }[] = [];
    let lostHeld = false;
    for (const { type: storedType } of step.allowedMethods ?? []) {
      const type = RENAMED_SIGN_IN_METHODS[storedType] ?? storedType;
      const isRemoved = REMOVED_SIGN_IN_METHODS.includes(type);
      if (isRemoved || unavailable.includes(type)) {
        if (!removed.includes(type)) removed.push(type);
        if (isRemoved) removedFor1_0 = true;
        else lostHeld = true;
        continue;
      }
      // A method may appear once per policy; a rename can create a repeat.
      if (seen.has(type)) continue;
      seen.add(type);
      allowedMethods.push({ type });
    }
    read.push({ allowedMethods, lostHeld });
  }

  const steps: StoredAuthStep[] = [];
  const heldSteps: StoredAuthStep[] = [];
  for (const { allowedMethods, lostHeld } of read) {
    // A step that held back its only methods offers password in their place, once per policy.
    if (allowedMethods.length === 0 && lostHeld && !seen.has('password')) {
      seen.add('password');
      allowedMethods.push({ type: 'password' });
    }
    if (allowedMethods.length > 0) {
      const step = { order: steps.length + 1, allowedMethods };
      steps.push(step);
      if (lostHeld) heldSteps.push(step);
    }
  }

  const [firstStep] = steps;
  if (!firstStep) {
    steps.push({ order: 1, allowedMethods: [{ type: 'password' }] });
  } else if (removedFor1_0 && !seen.has('password')) {
    firstStep.allowedMethods.push({ type: 'password' });
  }

  const comparable = (s: readonly SavedAuthStep[] | undefined | null): string =>
    JSON.stringify(
      (s ?? []).map((step) => ({
        order: step.order,
        allowedMethods: (step.allowedMethods ?? []).map((m) => m.type),
      })),
    );
  return {
    steps,
    removed,
    changed: comparable(stored) !== comparable(steps),
    heldSteps,
  };
}

/**
 * The policy an admin saves while the edition holds methods back: the held
 * methods the stored policy names go back into the one step at the same
 * place, so a save made without seeing them keeps them. Null when they cannot
 * be kept as they were: the stored policy or the new one has more than one
 * step. Folding a held method into another step would turn a second factor
 * into an alternative, so the save is refused and the stored policy kept.
 */
export function withHeldMethodsKept(
  next: readonly StoredAuthStep[],
  stored: readonly SavedAuthStep[] | undefined | null,
  unavailable: readonly string[],
): StoredAuthStep[] | null {
  const steps = next.map((step) => ({
    order: step.order,
    allowedMethods: step.allowedMethods.map(({ type }) => ({ type })),
  }));
  const storedSteps = stored ?? [];
  const held = storedSteps.flatMap((step) =>
    (step.allowedMethods ?? [])
      .map(({ type }, place) => ({ type, place }))
      .filter(({ type }) => unavailable.includes(type)),
  );
  if (held.length === 0) return steps;
  const [only] = steps;
  if (storedSteps.length !== 1 || steps.length !== 1 || !only) return null;
  for (const { type, place } of held) {
    if (only.allowedMethods.some((m) => m.type === type)) continue;
    only.allowedMethods.splice(Math.min(place, only.allowedMethods.length), 0, {
      type,
    });
  }
  return steps;
}
