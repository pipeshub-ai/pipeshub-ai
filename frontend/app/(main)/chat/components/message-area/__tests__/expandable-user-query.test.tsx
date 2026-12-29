import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import {
  ExpandableUserQuery,
  QUESTION_CHAR_LIMIT,
  EXPANDED_MAX_HEIGHT_PX,
} from '../expandable-user-query';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { formatQuotedSelection } from '@/chat/utils/quoted-selection';
import '@/lib/__tests__/test-i18n';

afterEach(() => cleanup());

const h = React.createElement;

function renderQuery(props: Partial<React.ComponentProps<typeof ExpandableUserQuery>> & { question: string }) {
  return render(h(Theme, null, h(ExpandableUserQuery, props)));
}

function longQuestion(overBy = 20): string {
  return 'x'.repeat(QUESTION_CHAR_LIMIT + overBy);
}

const chipsIn = (el: HTMLElement) =>
  Array.from(el.querySelectorAll('[data-testid="source-chip"]')).map((c) => c.getAttribute('data-source-id'));

describe('ExpandableUserQuery', () => {
  it('renders a short question as a heading without Show more', () => {
    renderQuery({ question: 'How do I reset my password?' });
    expect(screen.getByText('How do I reset my password?')).toBeTruthy();
    expect(screen.queryByText('Show more')).toBeNull();
    expect(screen.queryByText('Show less')).toBeNull();
  });

  it('treats whitespace-only as short (no Show more)', () => {
    renderQuery({ question: '   \n\t  ' });
    expect(screen.queryByText('Show more')).toBeNull();
  });

  it('keeps a question of exactly the limit whole, with no Show more', () => {
    const q = 'y'.repeat(QUESTION_CHAR_LIMIT);
    renderQuery({ question: q });
    expect(screen.getByTestId('user-query-heading').textContent).toBe(q);
    expect(screen.queryByText('Show more')).toBeNull();
  });

  it('shows truncated heading and Show more for a long question (no bubble)', () => {
    const q = longQuestion();
    const { container } = renderQuery({ question: q });
    expect(screen.getByText('Show more')).toBeTruthy();
    expect(container.querySelector('[data-testid="user-query-bubble"]')).toBeNull();
    expect(container.querySelector('[data-testid="user-query-text"]')).toBeNull();
    const preview = q.slice(0, QUESTION_CHAR_LIMIT).trimEnd() + '…';
    expect(screen.getByText(preview)).toBeTruthy();
  });

  it('preserves newlines in the collapsed heading preview', () => {
    const q = `Line one\nLine two\n${'x'.repeat(QUESTION_CHAR_LIMIT)}`;
    const { container } = renderQuery({ question: q });
    const heading = container.querySelector('[data-testid="user-query-heading"]') as HTMLElement;
    expect(heading).toBeTruthy();
    // The heading sits in its line box, which keeps the newlines.
    expect((heading.parentElement as HTMLElement).style.whiteSpace).toBe('pre-wrap');
    expect(heading.textContent).toContain('Line one\nLine two');
  });

  it('shows polished bubble with actions only after Show more, then collapses', () => {
    const q = longQuestion();
    const { container } = renderQuery({
      question: q,
      messageId: 'msg-1',
      onEdit: vi.fn(),
    });
    fireEvent.click(screen.getByText('Show more'));
    expect(screen.getByText('Show less')).toBeTruthy();
    expect(container.querySelector('[data-testid="user-query-bubble"]')).toBeTruthy();
    const textBox = container.querySelector('[data-testid="user-query-text"]') as HTMLElement;
    expect(textBox.textContent).toBe(q);
    expect(textBox.style.maxHeight).toBe(`${EXPANDED_MAX_HEIGHT_PX}px`);
    expect(textBox.style.overflowY).toBe('auto');
    const actions = container.querySelector('[data-testid="user-query-actions"]') as HTMLElement;
    expect(actions).toBeTruthy();
    expect(actions.contains(screen.getByText('Show less'))).toBe(true);
    expect(actions.contains(screen.getByRole('button', { name: /edit/i }))).toBe(true);
    fireEvent.click(screen.getByText('Show less'));
    expect(screen.getByText('Show more')).toBeTruthy();
    expect(container.querySelector('[data-testid="user-query-bubble"]')).toBeNull();
  });

  it('keeps edit always visible in the bottom action row when expanded', () => {
    const q = longQuestion();
    renderQuery({
      question: q,
      messageId: 'msg-1',
      isStreaming: false,
      onEdit: vi.fn(),
    });
    fireEvent.click(screen.getByText('Show more'));
    const editBtn = screen.getByRole('button', { name: /edit/i });
    expect(editBtn.style.opacity).toBe('1');
  });

  it('resets expanded state when question changes', () => {
    const q1 = longQuestion(20);
    const q2 = longQuestion(30);
    const { container, rerender } = renderQuery({ question: q1 });
    fireEvent.click(screen.getByText('Show more'));
    expect(screen.getByText('Show less')).toBeTruthy();
    rerender(h(Theme, null, h(ExpandableUserQuery, { question: q2 })));
    expect(screen.getByText('Show more')).toBeTruthy();
    expect(screen.queryByText('Show less')).toBeNull();
    expect(container.querySelector('[data-testid="user-query-bubble"]')).toBeNull();
  });

  it('shows the whole question as a 14 px heading that a keyboard can scroll, and says whether it is open', () => {
    renderQuery({ question: longQuestion(), headline: { compact: true } });
    const more = screen.getByRole('button', { name: /Show more/ });
    expect(more.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(more);
    const whole = screen.getByRole('heading', { level: 1 });
    expect(whole.getAttribute('data-testid')).toBe('user-query-text');
    expect(whole.className).toContain('rt-r-size-2');
    expect(whole.className).not.toMatch(/rt-r-size-[45]/);
    expect(whole.tabIndex).toBe(0);
    expect(screen.getByRole('button', { name: /Show less/ }).getAttribute('aria-expanded')).toBe('true');
  });

  it('hands the focus from Show more to Show less and back, when the toggle had it', () => {
    renderQuery({ question: longQuestion() });
    const more = screen.getByRole('button', { name: /Show more/ });
    more.focus();
    fireEvent.click(more);
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /Show less/ }));
    fireEvent.click(screen.getByRole('button', { name: /Show less/ }));
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /Show more/ }));
  });

  it('leaves the focus alone when the toggle did not have it (a click that does not focus, as in Safari)', () => {
    renderQuery({ question: longQuestion() });
    fireEvent.click(screen.getByRole('button', { name: /Show more/ }));
    expect(document.activeElement).toBe(document.body);
  });

  it('calls onEdit when the edit control is clicked (not streaming, has messageId)', () => {
    const onEdit = vi.fn();
    renderQuery({
      question: 'Edit me',
      messageId: 'msg-1',
      isStreaming: false,
      onEdit,
    });
    fireEvent.click(screen.getByRole('button', { name: /edit/i }));
    expect(onEdit).toHaveBeenCalledTimes(1);
  });

  it('does not render the edit control while streaming', () => {
    renderQuery({
      question: 'Edit me',
      messageId: 'msg-1',
      isStreaming: true,
      onEdit: vi.fn(),
    });
    expect(screen.queryByRole('button', { name: /edit/i })).toBeNull();
  });

  it("keeps Edit's place while the answer runs, unseen and out of reach, so the question does not re-wrap when it ends", () => {
    const view = renderQuery({ question: 'Edit me', isStreaming: true, onEdit: vi.fn() });
    const holder = screen.getByTestId('user-query-edit-placeholder');
    expect(holder.getAttribute('aria-hidden')).toBe('true');
    expect(holder.hasAttribute('inert')).toBe(true);
    expect(holder.style.visibility).toBe('hidden');
    // The same box as the real Edit: the same button inside.
    const ghost = holder.querySelector('button') as HTMLButtonElement;
    expect(ghost.className).toContain('rt-BaseButton');
    expect(ghost.className).toContain('rt-r-size-1');
    view.rerender(h(Theme, null, h(ExpandableUserQuery, { question: 'Edit me', messageId: 'msg-1', isStreaming: false, onEdit: vi.fn() })));
    expect(screen.queryByTestId('user-query-edit-placeholder')).toBeNull();
    expect(screen.getByRole('button', { name: /edit/i })).toBeTruthy();
    cleanup();

    // No place is kept where Edit will not be offered.
    renderQuery({ question: 'Edit me', isStreaming: true });
    expect(screen.queryByTestId('user-query-edit-placeholder')).toBeNull();
  });

  it('copies the full question when the copy control is clicked', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const q = 'Copy this query please';
    renderQuery({ question: q, messageId: 'msg-1', onEdit: vi.fn() });
    fireEvent.click(screen.getByRole('button', { name: /copy/i }));
    expect(writeText).toHaveBeenCalledWith(q);
  });

  it('copies the whole long question, folded or shown whole', () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const q = `Summarise this transcript. ${'x'.repeat(600)}`;
    renderQuery({ question: q, messageId: 'msg-1', onEdit: vi.fn() });
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
    expect(writeText).toHaveBeenLastCalledWith(q);
    fireEvent.click(screen.getByText('Show more'));
    fireEvent.click(within(screen.getByTestId('user-query-actions')).getByRole('button', { name: 'Copy' }));
    expect(writeText).toHaveBeenLastCalledWith(q);
  });

  it('shows copy beside edit in the expanded action row', () => {
    const q = longQuestion();
    const { container } = renderQuery({
      question: q,
      messageId: 'msg-1',
      onEdit: vi.fn(),
    });
    fireEvent.click(screen.getByText('Show more'));
    const actions = container.querySelector('[data-testid="user-query-actions"]') as HTMLElement;
    expect(actions.contains(screen.getByRole('button', { name: /copy/i }))).toBe(true);
    expect(actions.contains(screen.getByRole('button', { name: /edit/i }))).toBe(true);
  });

  it('shows a pasted URL as an underlined short link with the full URL on hover', () => {
    const url = 'https://github.com/pipeshub-ai/pipeshub-ai/pull/1234';
    renderQuery({ question: `Review ${url}, please` });
    const link = screen.getByRole('link', { name: '#1234' });
    expect(link.getAttribute('href')).toBe(url);
    expect(link.getAttribute('title')).toBe(url);
    expect(link.getAttribute('target')).toBe('_blank');
    expect(screen.getByTestId('user-query-heading').textContent).toContain(', please');
  });

  it('links URLs around a mention chip', () => {
    renderQuery({
      question: 'See https://example.com/a then compare report.pdf with https://github.com/o/r/issues/7',
      mentions: [{ id: 'n1', name: 'report.pdf', nodeType: 'record', connector: 'KB' }],
    });
    expect(screen.getByText('report.pdf')).toBeTruthy();
    expect(screen.getByRole('link', { name: '#7' }).getAttribute('href')).toBe('https://github.com/o/r/issues/7');
    expect(screen.getByRole('link', { name: 'example.com/a' }).getAttribute('href')).toBe('https://example.com/a');
  });

  it('opens a mentioned file or folder on click or Enter', () => {
    const onOpenNode = vi.fn();
    const file = { id: 'n1', name: 'report.pdf', nodeType: 'record', connector: 'KB' };
    renderQuery({
      question: 'Compare report.pdf with Specs',
      mentions: [file, { id: 'n2', name: 'Specs', nodeType: 'folder', connector: 'KB' }],
      onOpenNode,
    });
    const chip = screen.getByRole('button', { name: 'report.pdf' });
    fireEvent.click(chip);
    fireEvent.keyDown(chip, { key: 'Enter' });
    expect(onOpenNode).toHaveBeenCalledTimes(2);
    expect(onOpenNode).toHaveBeenCalledWith(file);
    fireEvent.click(screen.getByRole('button', { name: 'Specs' }));
    expect(onOpenNode).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'n2', nodeType: 'folder' }));
  });

  it('does not cut a URL in half when truncating a long question', () => {
    const url = 'https://example.com/docs/guide';
    const q = 'x'.repeat(QUESTION_CHAR_LIMIT - 10) + ' ' + url + ' ' + 'y'.repeat(40);
    renderQuery({ question: q });
    // In the heading: "Save as command" beside it is a link too.
    expect(within(screen.getByTestId('user-query-heading')).getByRole('link').getAttribute('href')).toBe(url);
  });

  it('offers "Save as command" only where typing / calls one', () => {
    for (const harnessOn of [false, true]) {
      useFeatureFlagsStore.setState({ agentHarness: { harnessOn } as never });
      const view = renderQuery({ question: 'Write the weekly report', messageId: 'msg-1' });
      expect(screen.queryAllByRole('link', { name: 'Save as command' })).toHaveLength(harnessOn ? 1 : 0);
      view.unmount();
    }
    useFeatureFlagsStore.setState({ agentHarness: null });
  });

  it('copies the original URL, not its short label', () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const q = 'See https://github.com/o/r/issues/7';
    renderQuery({ question: q, messageId: 'msg-1', onEdit: vi.fn() });
    fireEvent.click(screen.getByRole('button', { name: /copy/i }));
    expect(writeText).toHaveBeenCalledWith(q);
  });

  it('Q5: draws every source the question named with @ as its chip in the heading, icon and name, of every kind', () => {
    const named = [
      { id: 'a1', name: 'S3', nodeType: 'app', connector: 'S3' },
      { id: 'k1', name: 'Engineering handbook', nodeType: 'kb', connector: 'KB' },
      { id: 'g1', name: 'Platform space', nodeType: 'recordGroup', connector: 'CONFLUENCE' },
      { id: 'f1', name: 'Q3 plans', nodeType: 'folder', connector: 'KB' },
      { id: 'r1', name: 'report.pdf', nodeType: 'record', connector: 'KB', extension: 'pdf' },
    ];
    renderQuery({
      // As sent: the composer leaves a space after every chip.
      question: 'Compare S3 with Engineering handbook and Platform space and Q3 plans and report.pdf against https://acme.atlassian.net/browse/PROJ-12',
      mentions: named,
    });
    const heading = screen.getByTestId('user-query-heading');
    const chips = Array.from(heading.querySelectorAll('[data-testid="source-chip"]')) as HTMLElement[];
    expect(chips.map((c) => [c.getAttribute('data-source-id'), c.textContent])).toEqual(named.map((n) => [n.id, n.name]));
    // Each carries its icon, drawn as the composer draws it.
    for (const chip of chips) expect(chip.querySelector('[aria-hidden] svg, [aria-hidden] img, [aria-hidden] .material-icons-outlined, [aria-hidden] span')).toBeTruthy();
    // The name is said once: as the chip, not also as words.
    expect(heading.textContent?.match(/report\.pdf/g)).toHaveLength(1);
    expect(screen.getByRole('link', { name: 'PROJ-12' })).toBeTruthy();
  });

  it('leaves a name that is not in the question, or a question that names no source, as it was', () => {
    renderQuery({ question: 'What changed?', mentions: [{ id: 'r1', name: 'report.pdf', nodeType: 'record', connector: 'KB' }] });
    expect(screen.queryByTestId('source-chip')).toBeNull();
    expect(screen.getByTestId('user-query-heading').textContent).toBe('What changed?');
  });

  it('is an h1 holding only the question: Copy and Edit sit beside it, not inside it', () => {
    renderQuery({ question: 'How do I reset my password?', messageId: 'msg-1', onEdit: vi.fn() });
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading.textContent).toBe('How do I reset my password?');
    expect(heading.contains(screen.getByRole('button', { name: 'Copy' }))).toBe(false);
    expect(heading.contains(screen.getByRole('button', { name: 'Edit' }))).toBe(false);
  });

  it('under a byline is 20 px whatever its length, and 18 px when compact, with no space above it', () => {
    for (const question of ['How do I reset my password?', 'word '.repeat(60).trim()]) {
      renderQuery({ question, headline: { compact: false } });
      const heading = screen.getByTestId('user-query-heading');
      expect(heading.className).toContain('rt-r-size-5');
      expect(heading.className).not.toMatch(/rt-r-size-[67]/);
      expect(heading.style.paddingTop).toBe('');
      cleanup();
      renderQuery({ question, headline: { compact: true } });
      expect(screen.getByTestId('user-query-heading').className).toContain('rt-r-size-4');
      cleanup();
    }
  });

  it('without a byline is 18 px below the desktop width and 20 px from it, whatever its length', () => {
    for (const question of ['How do I reset my password?', 'word '.repeat(60).trim()]) {
      renderQuery({ question });
      const heading = screen.getByTestId('user-query-heading');
      expect(heading.className).toContain('rt-r-size-4');
      expect(heading.className).toContain('md:rt-r-size-5');
      expect(heading.className).not.toMatch(/rt-r-size-[67]/);
      cleanup();
    }
  });

  it('tracks the question by the size it resolves to: 18 px is -0.04 px and 20 px is -0.08 px', () => {
    renderQuery({ question: 'How do I reset my password?' });
    const heading = screen.getByTestId('user-query-heading');
    expect(heading.style.letterSpacing).toBe('');
    expect(heading.style.getPropertyValue('--letter-spacing-4')).toBe('-0.04px');
    expect(heading.style.getPropertyValue('--letter-spacing-5')).toBe('-0.08px');
  });

  it('keeps code fences inside the text, folded and whole, with no pasted chips', () => {
    const q = `Fix this: \`\`\`js\n${'const a = 1;\n'.repeat(30)}\`\`\``;
    renderQuery({ question: q });
    expect(screen.getByTestId('user-query-heading').textContent).toMatch(/^Fix this: ```js\nconst a = 1;/);
    expect(screen.queryByRole('button', { name: /^Pasted/ })).toBeNull();
    fireEvent.click(screen.getByText('Show more'));
    expect(screen.getByTestId('user-query-text').textContent).toBe(q);
  });

  it('shows a short question of many lines whole, as written', () => {
    const q = Array.from({ length: 10 }, (_, i) => `line ${i + 1}`).join('\n');
    renderQuery({ question: q });
    expect(screen.getByTestId('user-query-heading').textContent).toBe(q);
    expect(screen.queryByText('Show more')).toBeNull();
    expect(screen.queryByRole('button', { name: /^Pasted/ })).toBeNull();
  });
});

describe('ExpandableUserQuery: what a long question names', () => {
  const HANDBOOK = { id: 'k1', name: 'Engineering handbook', nodeType: 'kb', connector: 'KB' };
  const REPORT = { id: 'r1', name: 'report.pdf', nodeType: 'record', connector: 'KB', extension: 'pdf' };

  it('draws a source named before the cut as its chip folded and whole, and one named after it only whole', () => {
    const q = `Compare ${HANDBOOK.name} with the plan ${'w '.repeat(130)}and then ${REPORT.name} please`;
    renderQuery({ question: q, mentions: [HANDBOOK, REPORT] });
    expect(chipsIn(screen.getByTestId('user-query-heading'))).toEqual(['k1']);
    expect(screen.getByTestId('user-query-heading').textContent).not.toContain('report');
    fireEvent.click(screen.getByText('Show more'));
    expect(chipsIn(screen.getByTestId('user-query-text'))).toEqual(['k1', 'r1']);
  });

  it('keeps a named source the cut would split whole, as its chip', () => {
    const start = QUESTION_CHAR_LIMIT - 5;
    const q = `${'p'.repeat(start - 1)} ${HANDBOOK.name} and more words after it`;
    renderQuery({ question: q, mentions: [HANDBOOK] });
    const heading = screen.getByTestId('user-query-heading');
    expect(chipsIn(heading)).toEqual(['k1']);
    expect(heading.textContent?.endsWith(`${HANDBOOK.name}…`)).toBe(true);
  });

  it("draws a source the reader can't open as its locked chip folded and whole, never as words", () => {
    const q = `${'w '.repeat(20)}compare a source with the plan ${'z '.repeat(150)}`;
    const at = q.indexOf('a source');
    renderQuery({ question: q, withheldSources: [at] });
    const folded = screen.getByTestId('user-query-heading');
    expect(folded.querySelectorAll('[data-testid="withheld-source-chip"]')).toHaveLength(1);
    expect(folded.textContent).not.toContain('a source');
    fireEvent.click(screen.getByText('Show more'));
    const whole = screen.getByTestId('user-query-text');
    expect(whole.querySelectorAll('[data-testid="withheld-source-chip"]')).toHaveLength(1);
    expect(whole.textContent).not.toContain('a source');
    expect(whole.textContent).toContain('Private source');
  });

  it("keeps a source the reader can't open whole where the cut would split it: a locked chip, not 'a sou…'", () => {
    const at = QUESTION_CHAR_LIMIT - 3;
    const q = `${'p'.repeat(at - 1)} a source and the rest of the question`;
    renderQuery({ question: q, withheldSources: [at] });
    const folded = screen.getByTestId('user-query-heading');
    expect(folded.querySelectorAll('[data-testid="withheld-source-chip"]')).toHaveLength(1);
    expect(folded.textContent).not.toMatch(/a sou/);
    expect(folded.textContent?.endsWith('Private source…')).toBe(true);
  });

  it('keeps the same words typed by the author as words, folded and whole', () => {
    const q = `Not a source, just words ${'z '.repeat(150)}`;
    renderQuery({ question: q, withheldSources: [] });
    expect(screen.queryByTestId('withheld-source-chip')).toBeNull();
    expect(screen.getByTestId('user-query-heading').textContent).toContain('Not a source');
  });
});

describe('ExpandableUserQuery quoted excerpt', () => {
  it('shows the excerpt as a quote card and the follow-up as the heading', () => {
    const stored = formatQuotedSelection('the SLA is 99.9%', 'What does this cover?');
    renderQuery({ question: stored });
    expect(screen.getByTestId('user-query-quote').textContent).toBe('the SLA is 99.9%');
    expect(screen.getByTestId('user-query-heading').textContent).toContain('What does this cover?');
    expect(screen.queryByText(/Quoted excerpt/)).toBeNull();
  });

  it('keeps the quote card above a long follow-up, folded and whole, and folds only the follow-up', () => {
    const follow = `Explain ${'v'.repeat(QUESTION_CHAR_LIMIT)}`;
    const stored = formatQuotedSelection('the SLA is 99.9%', follow);
    renderQuery({ question: stored });
    expect(screen.getByTestId('user-query-quote').textContent).toBe('the SLA is 99.9%');
    expect(screen.getByTestId('user-query-heading').textContent).toBe(`${follow.slice(0, QUESTION_CHAR_LIMIT)}…`);
    fireEvent.click(screen.getByText('Show more'));
    expect(screen.getByTestId('user-query-quote').textContent).toBe('the SLA is 99.9%');
    expect(screen.getByTestId('user-query-text').textContent).toBe(follow);
  });

  it('copies a readable quote plus the question', () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const stored = formatQuotedSelection('line one\nline two', 'Explain');
    renderQuery({ question: stored, isMobile: true });
    fireEvent.click(screen.getByRole('button', { name: /copy/i }));
    expect(writeText).toHaveBeenCalledWith('> line one\n> line two\n\nExplain');
  });
});

describe('ExpandableUserQuery on touch', () => {
  it('shows Copy without hovering when isMobile', () => {
    renderQuery({ question: 'How do I reset my password?', isMobile: true });
    expect(screen.getByRole('button', { name: 'Copy' }).style.opacity).toBe('1');
  });

  it('keeps Copy and Edit apart with a mouse, so their 28 px boxes do not overlap', () => {
    renderQuery({ question: 'How do I reset my password?', messageId: 'msg-1', onEdit: vi.fn() });
    expect(screen.getByRole('button', { name: 'Copy' }).parentElement?.className).toContain('rt-r-gap-2');
  });

  it("puts an extension's actions (a room's Reply) first, next to the question, before Copy and Edit", () => {
    renderQuery({ question: 'Q?', messageId: 'm1', onEdit: vi.fn(), extraActions: h('button', { type: 'button' }, 'Reply') });
    const group = screen.getByTestId('user-query-inline-actions');
    expect(group.firstElementChild?.textContent).toBe('Reply');
    expect(Array.from(group.querySelectorAll('button')).map((b) => b.getAttribute('aria-label') ?? b.textContent)[0]).toBe('Reply');
  });

  it('keeps Copy hidden until hover on desktop', () => {
    renderQuery({ question: 'How do I reset my password?' });
    expect(screen.getByRole('button', { name: 'Copy' }).style.opacity).toBe('0');
  });

  it('shows Copy without hovering on a touch tablet (no hover pointer)', () => {
    const original = window.matchMedia;
    window.matchMedia = ((query: string) =>
      ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }) as unknown as MediaQueryList);
    try {
      renderQuery({ question: 'How do I reset my password?' });
      expect(screen.getByRole('button', { name: 'Copy' }).style.opacity).toBe('1');
    } finally {
      window.matchMedia = original;
    }
  });

  it('spreads Copy and Edit on touch so their 44 px tap areas do not overlap, and keeps them close with a mouse', () => {
    const original = window.matchMedia;
    window.matchMedia = ((query: string) =>
      ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }) as unknown as MediaQueryList);
    try {
      renderQuery({ question: 'How do I reset my password?', messageId: 'msg-1', onEdit: vi.fn() });
      expect(screen.getByRole('button', { name: 'Copy' }).parentElement?.className).toContain('rt-r-gap-5');
    } finally {
      window.matchMedia = original;
    }
  });
});
