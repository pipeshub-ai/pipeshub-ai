'use client';

/**
 * Fields an edition adds to the add-model form and its requests (none here). Editions plug in via config.ts.
 * Shown after the model's capabilities; the edition draws its own card, so an edition that adds nothing leaves no box.
 * `onChange` sets the extra request fields, which are sent with every add request of this dialog (each model of a
 * batch and its retries); `{}` sends none.
 */
export function AddModelFormExtras(_props: {
  /** The model type being added (`llm`, `embedding`, …). */
  modelType: string;
  /** No model of this type exists yet, so the one added becomes the default. */
  becomesDefault: boolean;
  /** How many models this add saves (one, or the size of a batch). */
  modelCount: number;
  disabled: boolean;
  onChange: (fields: Record<string, unknown>) => void;
}) {
  return null;
}
