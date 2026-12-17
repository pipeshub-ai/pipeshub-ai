import type { SetupStepId, SetupStepSpec } from '@/app/(main)/components/setup-list/setup-status';

export type SetupProgressStep = SetupStepSpec & { done: boolean };

export interface SetupLine {
  id: string;
  who: 'pipeshub' | 'you';
  /** i18n key of the words. */
  key: string;
}

/** Steps the workspace works without, so they can be put off. A model, storage and an embedding model this admin can set cannot. */
export const SKIPPABLE_STEPS: readonly SetupStepId[] = ['app', 'mail', 'invite'];

/** The first step neither done nor put off, or null when the setup chat has nothing left to ask. */
export function currentSetupStep(steps: readonly SetupProgressStep[], skipped: readonly SetupStepId[]): SetupStepId | null {
  return steps.find((s) => !s.done && !skipped.includes(s.id))?.id ?? null;
}

/**
 * What the setup chat has said, worked out from what is set up: each step's ask, then its confirmation (or the
 * admin's "Not now"), up to the first open step, whose question waits above the composer. So a step done in
 * Settings moves the chat on too.
 */
export function setupTranscript(steps: readonly SetupProgressStep[], skipped: readonly SetupStepId[]): SetupLine[] {
  const lines: SetupLine[] = [{ id: 'hello', who: 'pipeshub', key: 'setupChat.lines.hello' }];
  const mailDone = steps.some((s) => s.id === 'mail' && s.done);
  for (const step of steps) {
    const ask = step.id === 'invite' && !mailDone ? 'askNoMail' : 'ask';
    lines.push({ id: `${step.id}-ask`, who: 'pipeshub', key: `setupChat.lines.${step.id}.${ask}` });
    if (step.done) {
      lines.push({ id: `${step.id}-done`, who: 'pipeshub', key: `setupChat.lines.${step.id}.done` });
    } else if (skipped.includes(step.id)) {
      lines.push({ id: `${step.id}-you`, who: 'you', key: 'setupChat.notNow' });
      lines.push({ id: `${step.id}-skip`, who: 'pipeshub', key: `setupChat.lines.${step.id}.skip` });
    } else {
      return lines;
    }
  }
  lines.push({ id: 'end', who: 'pipeshub', key: 'setupChat.lines.end' });
  return lines;
}
