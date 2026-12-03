/**
 * E3: a card's refused send says the server's readable reason when this build has no words of its own for the code:
 * an approval's refusal line, and a question card's notice.
 */
import React from 'react';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { RefusalLine } from '../components/message-area/approval-card';
import { CardSendNotice } from '../components/message-area/card-send-notice';
import { useCardSends } from '../card-send';
import { admissionRefusalText } from '../harness-errors';

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => {
  cleanup();
  useCardSends.setState({ sends: {} });
});

const SAID = 'Only the agent owner can approve this action.';

describe('E3: the refusal line under an approval card', () => {
  it("says the server's reason for a code it has no words for", () => {
    render(<Theme><RefusalLine code="HTTP_AGENT_HARNESS_SOMETHING_NEW" message={SAID} /></Theme>);
    expect(screen.getByRole('alert').textContent).toBe(SAID);
  });

  it('says the generic line without one, and its own words for a code it knows', () => {
    render(<Theme><RefusalLine code="HTTP_AGENT_HARNESS_SOMETHING_NEW" /></Theme>);
    expect(screen.getByRole('alert').textContent).toBe(i18n.t('approvalCard.failed'));
    cleanup();
    render(<Theme><RefusalLine code="HTTP_AGENT_HARNESS_RUN_ENDED" message={SAID} /></Theme>);
    expect(screen.getByRole('alert').textContent).toBe(i18n.t('approvalCard.refusedEnded'));
  });
});

describe("E3: a question card's refused answer", () => {
  it("says the server's reason for a code this build has no words for", () => {
    act(() => useCardSends.getState().put('question:a1', { phase: 'refused', code: 'HTTP_AGENT_HARNESS_SOMETHING_NEW', message: SAID }));
    render(
      <Theme>
        <CardSendNotice sendKey="question:a1" refusalText={(code, message) => admissionRefusalText(code ?? 'FAILED', null, message)} />
      </Theme>,
    );
    expect(screen.getByTestId('card-send-notice').textContent).toBe(SAID);
  });
});
