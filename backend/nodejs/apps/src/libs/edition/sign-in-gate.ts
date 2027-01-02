/**
 * Sign-in methods an edition offers only while something outside the saved
 * policy allows them, such as a licence key. Supplied by the edition boot
 * (`EditionBoot.signInGate`); app.ts installs it at start-up.
 */
export interface SignInGate {
  /**
   * Methods not offered right now. A saved policy that names one keeps it
   * untouched; sign-in and the settings read the policy as if it were absent.
   * A gate that cannot tell names its methods, so sign-in never fails on it. With `strict`, for a check that decides
   * whether a change may be made, it raises instead: methods held back by mistake would make someone look locked out
   * already, and the change would be let through.
   */
  unavailable(options?: { strict: boolean }): Promise<readonly string[]>;
}

/** Nothing held back: what this code does when no edition supplies a gate. */
export const noopSignInGate: SignInGate = {
  unavailable: () => Promise.resolve([]),
};

let gate: SignInGate = noopSignInGate;

/** app.ts installs the edition's gate at start-up; no argument puts the no-op one back (tests). */
export const setSignInGate = (
  replacement: SignInGate = noopSignInGate,
): void => {
  gate = replacement;
};

export const getSignInGate = (): SignInGate => gate;
