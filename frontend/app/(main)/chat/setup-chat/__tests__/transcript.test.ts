import { describe, expect, it } from 'vitest';
import { SETUP_STEPS, type SetupStepId } from '@/app/(main)/components/setup-list/setup-status';
import { currentSetupStep, setupTranscript } from '../transcript';
import i18n from '@/lib/i18n/config';

const progress = (...done: SetupStepId[]) => SETUP_STEPS.map((s) => ({ ...s, done: done.includes(s.id) }));
const ids = (lines: { id: string }[]) => lines.map((l) => l.id);

describe('setupTranscript', () => {
  it('greets, then asks the first step and stops there', () => {
    const steps = progress();
    expect(ids(setupTranscript(steps, []))).toEqual(['hello', 'model-ask']);
    expect(currentSetupStep(steps, [])).toBe('model');
  });

  it('confirms the steps the server says are done, in order', () => {
    const steps = progress('model', 'embeddings');
    expect(ids(setupTranscript(steps, []))).toEqual([
      'hello', 'model-ask', 'model-done', 'embeddings-ask', 'embeddings-done', 'storage-ask',
    ]);
    expect(currentSetupStep(steps, [])).toBe('storage');
  });

  it('does not pass an open step, even when a later one is done', () => {
    const steps = progress('app', 'mail');
    expect(ids(setupTranscript(steps, []))).toEqual(['hello', 'model-ask']);
  });

  it('moves past a step put off, with the admin saying "Not now"', () => {
    const steps = progress('model', 'embeddings', 'storage');
    const lines = setupTranscript(steps, ['app']);
    expect(ids(lines).slice(-3)).toEqual(['app-you', 'app-skip', 'mail-ask']);
    expect(lines.find((l) => l.id === 'app-you')).toMatchObject({ who: 'you', key: 'setupChat.notNow' });
    expect(currentSetupStep(steps, ['app'])).toBe('mail');
  });

  it('asks for invites differently while email is off', () => {
    const noMail = setupTranscript(progress('model', 'embeddings', 'storage', 'app'), ['mail']);
    expect(noMail.find((l) => l.id === 'invite-ask')?.key).toBe('setupChat.lines.invite.askNoMail');
    const mail = setupTranscript(progress('model', 'embeddings', 'storage', 'app', 'mail'), []);
    expect(mail.find((l) => l.id === 'invite-ask')?.key).toBe('setupChat.lines.invite.ask');
  });

  it('ends once every step is done or put off', () => {
    const steps = progress('model', 'embeddings', 'storage', 'mail');
    const lines = setupTranscript(steps, ['app', 'invite']);
    expect(lines[lines.length - 1].id).toBe('end');
    expect(currentSetupStep(steps, ['app', 'invite'])).toBeNull();
    expect(ids(setupTranscript(progress(...SETUP_STEPS.map((s) => s.id)), [])).at(-1)).toBe('end');
  });
});

describe('a skipped embeddings step', () => {
  it('has words to answer with', () => {
    const steps = SETUP_STEPS.map((spec) => ({ ...spec, done: spec.id !== 'embeddings' }));
    const line = setupTranscript(steps, ['embeddings']).find((l) => l.id === 'embeddings-skip');
    expect(i18n.exists(line!.key)).toBe(true);
  });
});
