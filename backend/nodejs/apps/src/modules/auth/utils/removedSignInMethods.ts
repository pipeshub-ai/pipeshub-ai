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
}

/**
 * Rewrites a stored sign-in policy without the removed methods. A policy that
 * named one also gets password sign-in, so nobody is left without a way in.
 * `unavailable` (the edition's sign-in gate) is read the same way, for reading
 * only: callers never store the result, so the saved policy is kept.
 */
export function withoutRemovedSignInMethods(
  stored: readonly SavedAuthStep[] | undefined | null,
  unavailable: readonly string[] = [],
): CleanedAuthSteps {
  const removed: string[] = [];
  const seen = new Set<string>();
  const steps: StoredAuthStep[] = [];

  const byOrder = [...(stored ?? [])].sort(
    (a, b) => (a.order ?? 0) - (b.order ?? 0),
  );
  for (const step of byOrder) {
    const allowedMethods: { type: string }[] = [];
    for (const { type: storedType } of step.allowedMethods ?? []) {
      const type = RENAMED_SIGN_IN_METHODS[storedType] ?? storedType;
      if (
        REMOVED_SIGN_IN_METHODS.includes(type) ||
        unavailable.includes(type)
      ) {
        if (!removed.includes(type)) removed.push(type);
        continue;
      }
      // A method may appear once per policy; a rename can create a repeat.
      if (seen.has(type)) continue;
      seen.add(type);
      allowedMethods.push({ type });
    }
    if (allowedMethods.length > 0) {
      steps.push({ order: steps.length + 1, allowedMethods });
    }
  }

  const [firstStep] = steps;
  if (!firstStep) {
    steps.push({ order: 1, allowedMethods: [{ type: 'password' }] });
  } else if (removed.length > 0 && !seen.has('password')) {
    firstStep.allowedMethods.push({ type: 'password' });
  }

  const comparable = (s: readonly SavedAuthStep[] | undefined | null): string =>
    JSON.stringify(
      (s ?? []).map((step) => ({
        order: step.order,
        allowedMethods: (step.allowedMethods ?? []).map((m) => m.type),
      })),
    );
  return { steps, removed, changed: comparable(stored) !== comparable(steps) };
}

/**
 * The policy an admin saves while the edition holds methods back: the held
 * methods the stored policy names go back into the same step at the same
 * place, so a save made without seeing them keeps them. Null when they cannot
 * be kept: SAML in a policy of more than one step (SAML_IN_MULTI_STEP_POLICY).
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
  const byOrder = [...(stored ?? [])].sort(
    (a, b) => (a.order ?? 0) - (b.order ?? 0),
  );
  let kept = false;
  byOrder.forEach((storedStep, stepIndex) => {
    (storedStep.allowedMethods ?? []).forEach(({ type }, place) => {
      if (!unavailable.includes(type)) return;
      if (steps.some((s) => s.allowedMethods.some((m) => m.type === type))) {
        return;
      }
      // The same step when the new policy has it, else its last step.
      const target = steps[Math.min(stepIndex, steps.length - 1)];
      if (!target) return;
      target.allowedMethods.splice(
        Math.min(place, target.allowedMethods.length),
        0,
        { type },
      );
      kept = true;
    });
  });
  if (
    kept &&
    steps.length > 1 &&
    steps.some((s) => s.allowedMethods.some((m) => m.type === 'samlSso'))
  ) {
    return null;
  }
  return steps;
}
