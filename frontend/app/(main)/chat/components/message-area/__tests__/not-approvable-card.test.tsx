/**
 * 8f: an honest card. In a shared chat whose answer used sources not everyone in it can open, the server already
 * knows an approval can't make the call run, and says so with the ask (its reason's `notApprovable`) and on the
 * card's authority read. The card shows Allow disabled with a short reason that names no source and no person, keeps
 * Deny, and offers no Edit, no "for this conversation", no "Don't ask again" and no "Allow all". Without the flag
 * (a one-person chat, or every source open to everyone) the card is as before.
 */
import React from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { ApprovalCard } from '../approval-card';
import { ApprovalInteraction } from '../interaction-card';
import { mayApprove, mayApproveCard } from '../../../approval-authority';
import { toApprovalReason } from '../../../approval-preview';
import { groupApprovals } from '../../../interactions';
import {
  APPROVAL_NOT_POSSIBLE,
  NOT_APPROVABLE_KEYS,
  notApprovableAsksOf,
  notApprovableOf,
  toNotApprovable,
} from '../../../not-approvable';
import type { ApprovalReason, DecisionAuthority, PendingApproval } from '../../../types';
import enUS from '@/lib/i18n/locales/en-US.json';
import enIN from '@/lib/i18n/locales/en-IN.json';
import csCZ from '@/lib/i18n/locales/cs-CZ.json';
import deDE from '@/lib/i18n/locales/de-DE.json';
import esES from '@/lib/i18n/locales/es-ES.json';
import hiIN from '@/lib/i18n/locales/hi-IN.json';
import koKR from '@/lib/i18n/locales/ko-KR.json';
import zhCN from '@/lib/i18n/locales/zh-CN.json';
import zhSG from '@/lib/i18n/locales/zh-SG.json';
import zhTW from '@/lib/i18n/locales/zh-TW.json';

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});
afterEach(() => cleanup());

const SHARED_SOURCES =
  "This chat is shared, and this answer used sources not everyone here can open, so the action can't run here.";

const REASON: ApprovalReason = {
  rule: 'flow_external_write',
  sensitivity: 'private',
  sources: [{ title: 'Q3 plan', recordId: 'rec-1' }],
  moreSources: 0,
  destination: 'PROJ',
  conversationGrant: true,
  editable: true,
  ruleGrant: true,
};

const BLOCKED_REASON: ApprovalReason = {
  ...REASON,
  conversationGrant: false,
  editable: undefined,
  ruleGrant: undefined,
  notApprovable: 'shared_sources',
};

function approval(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return {
    interactionId: 'ix.approve.t1.0',
    toolCallId: 'call-1',
    toolName: 'jira__create_issue',
    args: JSON.stringify({ project: 'PROJ', summary: 'Follow up on Q3' }),
    argsSummary: null,
    status: 'pending',
    errorCode: null,
    reason: BLOCKED_REASON,
    ...overrides,
  };
}

const ASKER: DecisionAuthority = { approve: true, deny: true, edit: true };

function renderCard(props: Partial<React.ComponentProps<typeof ApprovalCard>> = {}) {
  const onDecide = vi.fn();
  const onApproveEdited = vi.fn();
  const view = render(
    <Theme>
      <ApprovalCard
        approval={approval()}
        authority={ASKER}
        onDecide={onDecide}
        conversationChoice
        editAllowed
        onApproveEdited={onApproveEdited}
        active
        {...props}
      />
    </Theme>,
  );
  return { ...view, onDecide, onApproveEdited };
}

const buttonTexts = () => screen.getAllByRole('button').map((b) => b.textContent);

describe('8f: the card when approving cannot make the call run', () => {
  it('shows Allow disabled with a short reason, keeps Deny, and offers no Edit, conversation or rule choice', () => {
    renderCard();
    expect(buttonTexts()).toEqual(['Allow once', 'Deny']);
    const allow = screen.getByTestId('approval-allow-disabled');
    expect((allow as HTMLButtonElement).disabled).toBe(true);
    const why = screen.getByTestId('approval-not-approvable');
    expect(why.textContent).toBe(SHARED_SOURCES);
    expect(allow.getAttribute('aria-describedby')).toBe(why.id);
    expect(screen.queryByTestId('approval-edit')).toBeNull();
    expect(screen.queryByRole('button', { name: /for this conversation/ })).toBeNull();
    expect(screen.queryByRole('checkbox')).toBeNull();
  });

  it('the reason names no source and no person', () => {
    renderCard();
    const why = screen.getByTestId('approval-not-approvable').textContent ?? '';
    expect(why).not.toContain('Q3 plan');
    expect(why).not.toContain('rec-1');
    expect(why).not.toMatch(/@/);
  });

  it('a click on the disabled Allow, or Enter, decides nothing; Deny still denies', () => {
    const { onDecide } = renderCard();
    fireEvent.click(screen.getByTestId('approval-allow-disabled'));
    fireEvent.keyDown(screen.getByRole('region'), { key: 'Enter' });
    expect(onDecide).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /^Deny/ }));
    fireEvent.click(screen.getByTestId('deny-confirm'));
    expect(onDecide.mock.calls).toEqual([['denied']]);
  });

  it('the authority read alone is enough (a reason that lacks it, e.g. read before the flag arrived)', () => {
    renderCard({
      approval: approval({ reason: REASON }),
      authority: { ...ASKER, notApprovable: { 'ix.approve.t1.0': 'shared_answer' } },
    });
    expect((screen.getByTestId('approval-allow-disabled') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId('approval-not-approvable').getAttribute('data-reason')).toBe('shared_answer');
    expect(screen.queryByTestId('approval-edit')).toBeNull();
    expect(screen.queryByRole('button', { name: /for this conversation/ })).toBeNull();
    expect(screen.queryByRole('checkbox')).toBeNull();
  });

  it('an Allow the server refused as one that cannot run turns into the same card, said once', () => {
    renderCard({ approval: approval({ reason: REASON, errorCode: APPROVAL_NOT_POSSIBLE }) });
    expect((screen.getByTestId('approval-allow-disabled') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    expect(screen.getByRole('alert').textContent).toBe(SHARED_SOURCES);
  });

  it('each reason has its own words', () => {
    renderCard({ approval: approval({ reason: { ...BLOCKED_REASON, notApprovable: 'shared_skill' } }) });
    expect(screen.getByTestId('approval-not-approvable').textContent).toContain("the skill can't be saved here");
    cleanup();
    renderCard({ approval: approval({ reason: { ...BLOCKED_REASON, notApprovable: 'shared_answer' } }) });
    expect(screen.getByTestId('approval-not-approvable').textContent).toContain('shared only with you');
    cleanup();
    // A code this build does not know still disables Allow, with the general words.
    renderCard({ approval: approval({ reason: { ...BLOCKED_REASON, notApprovable: 'brand_new' as never } }) });
    expect(screen.getByTestId('approval-not-approvable').textContent).toBe(SHARED_SOURCES);
  });

  it('once decided, the receipt shows no reason line', () => {
    renderCard({ approval: approval({ status: 'denied' }), onDecide: undefined });
    expect(screen.queryByTestId('approval-not-approvable')).toBeNull();
    expect(screen.queryByTestId('approval-allow-disabled')).toBeNull();
  });
});

describe('8f: without the flag the card is as before', () => {
  it('a one-person chat, or a shared one whose sources everyone can open: Allow once works', () => {
    const { onDecide } = renderCard({ approval: approval({ reason: REASON }) });
    expect(screen.queryByTestId('approval-not-approvable')).toBeNull();
    expect(screen.queryByTestId('approval-allow-disabled')).toBeNull();
    expect(buttonTexts()).toEqual(['Allow once', 'Allow PROJ for this conversation', 'Edit', 'Deny']);
    fireEvent.click(screen.getByRole('button', { name: /^Allow once/ }));
    expect(onDecide.mock.calls).toEqual([['approved']]);
  });

  it('an authority that names another ask leaves this one alone', () => {
    renderCard({
      approval: approval({ reason: REASON }),
      authority: { ...ASKER, notApprovable: { 'ix.approve.t9.0': 'shared_sources' } },
    });
    expect(screen.queryByTestId('approval-allow-disabled')).toBeNull();
    expect(screen.getByRole('button', { name: /^Allow once/ })).toBeTruthy();
  });

  it('a viewer who may only deny sees Deny alone, as before (no reason line to explain an Allow they never had)', () => {
    renderCard({ approval: approval({ reason: REASON }), authority: { approve: false, deny: true } });
    expect(buttonTexts()).toEqual(['Deny']);
  });
});

describe('8f: a group of asks', () => {
  const asked = (id: string, reason: ApprovalReason): PendingApproval =>
    approval({ interactionId: id, toolCallId: id, reason, afterTurns: 1, decidedBefore: 0, runId: 'run-1' });

  it('an ask nobody may approve is never in an "Allow all": it gets its own card', () => {
    const groups = groupApprovals([
      asked('ix.a', { ...REASON, editable: undefined, ruleGrant: undefined }),
      asked('ix.b', BLOCKED_REASON),
      asked('ix.c', { ...REASON, editable: undefined, ruleGrant: undefined }),
    ]);
    expect(groups.map((g) => g.items.map((i) => i.interactionId))).toEqual([['ix.a', 'ix.c'], ['ix.b']]);
  });

  it('a group whose authority names one of its asks offers no Allow all', () => {
    const plain = { ...REASON, editable: undefined, ruleGrant: undefined, conversationGrant: false };
    const group = groupApprovals([asked('ix.a', plain), asked('ix.b', plain)])[0]!;
    render(
      <Theme>
        <ApprovalInteraction
          group={group}
          state="active"
          authority={{ approve: true, deny: true, notApprovable: { 'ix.b': 'shared_sources' } }}
          onDecide={vi.fn()}
          onDecideAll={vi.fn()}
          conversationChoice
          paused={false}
        />
      </Theme>,
    );
    expect(screen.queryByRole('button', { name: /^Allow all/ })).toBeNull();
    expect(screen.getByRole('button', { name: /^Deny/ })).toBeTruthy();
    // The card says why, and "Review each" keeps the blocked row's Allow disabled beside its sibling's.
    const why = screen.getByTestId('approval-not-approvable');
    expect(why.textContent).toBe(SHARED_SOURCES);
    fireEvent.click(screen.getByRole('button', { name: 'Review each' }));
    const disabled = screen.getByTestId('approval-allow-disabled') as HTMLButtonElement;
    expect(disabled.disabled).toBe(true);
    expect(disabled.getAttribute('aria-describedby')).toBe(why.id);
    const allows = screen.getAllByRole('button', { name: /^Allow once: / }) as HTMLButtonElement[];
    expect(allows.filter((b) => !b.disabled)).toHaveLength(1);
  });
});

describe('8f: what the page reads from the server', () => {
  it('the reason carries its code; an unknown code is the general one; none stays none', () => {
    expect(toApprovalReason({ rule: 'flow_external_write', notApprovable: 'shared_answer' })?.notApprovable).toBe(
      'shared_answer',
    );
    expect(toApprovalReason({ rule: 'flow_external_write', notApprovable: 'x' })?.notApprovable).toBe('shared_sources');
    expect(toApprovalReason({ rule: 'flow_external_write' })).not.toHaveProperty('notApprovable');
    expect(toApprovalReason({ rule: 'flow_external_write', notApprovable: 'shared_answer' })).not.toHaveProperty(
      'sources',
    );
    expect(toNotApprovable(null)).toBeUndefined();
    expect(toNotApprovable(3)).toBe('shared_sources');
  });

  it('the authority read keeps only well-formed asks', () => {
    expect(notApprovableAsksOf({ 'ix.a': 'shared_skill', 'ix.b': 'nope', '': 'shared_sources' })).toEqual({
      'ix.a': 'shared_skill',
      'ix.b': 'shared_sources',
    });
    expect(notApprovableAsksOf({ 'ix.a': null })).toBeUndefined();
    expect(notApprovableAsksOf(['ix.a'])).toBeUndefined();
    expect(notApprovableAsksOf(undefined)).toBeUndefined();
    const many = Object.fromEntries(Array.from({ length: 250 }, (_, i) => [`ix.${i}`, 'shared_sources']));
    expect(Object.keys(notApprovableAsksOf(many) ?? {})).toHaveLength(200);
  });

  it('mayApprove and mayApproveCard say no for such an ask, whoever reads it', () => {
    const card = approval();
    expect(mayApprove(ASKER, BLOCKED_REASON)).toBe(false);
    expect(mayApproveCard(ASKER, card)).toBe(false);
    expect(mayApproveCard({ ...ASKER }, { ...card, reason: REASON })).toBe(true);
    expect(mayApproveCard({ ...ASKER, notApprovable: { [card.interactionId]: 'shared_sources' } }, { ...card, reason: REASON })).toBe(
      false,
    );
    expect(mayApproveCard(ASKER, { ...card, reason: REASON, errorCode: APPROVAL_NOT_POSSIBLE })).toBe(false);
    // The fallback authority (the read failed) still reads the ask's own reason.
    expect(notApprovableOf({ approve: true, deny: true }, card)).toBe('shared_sources');
  });

  it('every language has the words', () => {
    const locales = { enUS, enIN, csCZ, deDE, esES, hiIN, koKR, zhCN, zhSG, zhTW };
    for (const [name, locale] of Object.entries(locales)) {
      const block = (locale as { approvalCard: { notApprovable?: Record<string, string> } }).approvalCard.notApprovable;
      for (const key of [...Object.values(NOT_APPROVABLE_KEYS), 'approvalCard.notApprovable.refused']) {
        const leaf = key.split('.').pop()!;
        expect(block?.[leaf], `${name} ${key}`).toBeTruthy();
      }
    }
  });
});
