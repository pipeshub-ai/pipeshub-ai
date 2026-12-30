/** A run's question put to someone other than the reader: its steps name them ("Asked Maya a question"), never "you". */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { MessagePart } from '../../../types';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));

import { AskedPerson, buildActivitySummary, CollapsibleActivitySection, ToolCallCard } from '../agent-activity';
import i18n from '@/lib/i18n/config';

const ASK = { type: 'tool_call', toolCallId: 'ask-1', toolName: 'internaltools__ask_user_question', status: 'completed' } as MessagePart;
const SEARCH = { type: 'tool_call', toolCallId: 's-1', toolName: 'knowledgegraph__search', status: 'completed' } as MessagePart;
const t = i18n.t.bind(i18n);

afterEach(cleanup);

describe('the steps of a run that asked a question', () => {
  it('say it asked you, unless told whom it asked', () => {
    expect(buildActivitySummary([SEARCH, ASK], t)).toContain('Asked you a question');
    const theirs = buildActivitySummary([SEARCH, ASK], t, null, undefined, [], null, 'Maya Chen');
    expect(theirs).toContain('Asked Maya Chen a question');
    expect(theirs).not.toContain('you');
  });

  it('name whom it asked in the header and on the ask row', () => {
    render(
      <Theme>
        <AskedPerson.Provider value="Maya Chen">
          <CollapsibleActivitySection parts={[SEARCH, ASK]}>{null}</CollapsibleActivitySection>
          <ToolCallCard part={ASK} />
        </AskedPerson.Provider>
      </Theme>,
    );
    expect(screen.getByTestId('activity-summary').textContent).toContain('Asked Maya Chen a question');
    expect(screen.getByTestId('ask-row').textContent).toContain('Asked Maya Chen a question');
    expect(document.body.textContent).not.toContain('Asked you');
  });

  it('keep the row as it was for the person it asked', () => {
    render(
      <Theme>
        <ToolCallCard part={ASK} />
      </Theme>,
    );
    expect(screen.getByTestId('ask-row').textContent).toContain('Asked you a question');
  });
});
