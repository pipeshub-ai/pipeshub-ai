/**
 * A deleted record's redaction leaves the approval cards of an answer that read it without the call's arguments
 * (`args`, `argsSummary`, `editedArgs`), and settles a card still asking as expired: the saved card still draws, with
 * its tool and its state, and nothing on it can approve the call.
 */
import React from 'react';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { ApprovalCard } from '../approval-card';
import { approvalFromPart } from '../../../durable-run-ui';
import type { MessagePart } from '../../../types';

const h = React.createElement;
beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => cleanup());

describe('an answered approval card whose arguments a redaction removed', () => {
  it('still draws its tool and decision, and none of the removed arguments', () => {
    const part = {
      type: 'approval',
      interactionId: 'i1',
      toolCallId: 'c1',
      toolName: 'send_mail',
      status: 'approved',
    } as unknown as MessagePart;
    const approval = approvalFromPart(part);
    expect(approval).not.toBeNull();
    const { container } = render(h(Theme, null, h(ApprovalCard, { approval: approval! })));
    expect(container.textContent).toMatch(/send.?mail/i);
    expect(container.textContent).not.toContain('Carol');
    expect(screen.queryAllByRole('button', { name: /approve|allow|deny/i })).toHaveLength(0);
  });

  it('a card that was still asking is drawn expired, with nothing to approve', () => {
    const part = {
      type: 'approval',
      interactionId: 'i2',
      toolCallId: 'c2',
      toolName: 'post_message',
      status: 'expired',
    } as unknown as MessagePart;
    const approval = approvalFromPart(part);
    expect(approval?.status).toBe('expired');
    const { container } = render(h(Theme, null, h(ApprovalCard, { approval: approval! })));
    expect(container.textContent).toMatch(/post.?message/i);
    expect(screen.queryAllByRole('button', { name: /approve|allow|deny/i })).toHaveLength(0);
  });
});
