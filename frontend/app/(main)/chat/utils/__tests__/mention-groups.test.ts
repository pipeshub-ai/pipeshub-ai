import { describe, expect, it } from 'vitest';
import {
  MENTION_MENU_MAX_ROWS,
  filterMentionItems,
  layoutMentionGroups,
  mentionMatches,
  rankMentionItems,
  sourcesOverCap,
  type MentionGroupView,
  type MentionMenuItem,
} from '../mention-groups';

const item = (label: string, extra: Partial<MentionMenuItem> = {}): MentionMenuItem => ({ key: label, label, value: label, ...extra });
const group = (key: string, count: number, limit: number, extra: Partial<MentionGroupView> = {}): MentionGroupView => ({
  key,
  items: Array.from({ length: count }, (_, i) => item(`${key}-${i}`)),
  limit,
  status: 'ready',
  ...extra,
});
const shown = (sections: ReturnType<typeof layoutMentionGroups>) =>
  sections.map((s) => [s.group.key, s.rows.filter((r) => r.type === 'item').length, s.rows.find((r) => r.type === 'more')]);

describe('mentionMatches', () => {
  it('matches the start of any word, or of the handle', () => {
    expect(mentionMatches('Priya Nair', 'na')).toBe(true);
    expect(mentionMatches('Priya Nair', 'ir')).toBe(false);
    expect(mentionMatches('Sales Bot', 'sb', 'sbot')).toBe(true);
    expect(mentionMatches('Q3_budget.xlsx', 'bud')).toBe(true);
  });

  it('reads several words as a name typed in order', () => {
    expect(mentionMatches('John Michael Smith', 'jo sm')).toBe(true);
    expect(mentionMatches('John Michael Smith', 'sm jo')).toBe(false);
  });

  // "src-45" was split into "src" and "45", and no single word starts with "src-45".
  it('finds a name typed whole or in part with its hyphens, underscores or dots', () => {
    expect(mentionMatches('src-45', 'src-45')).toBe(true);
    expect(mentionMatches('src-45', 'src-4')).toBe(true);
    expect(mentionMatches('src-45', 'src-')).toBe(true);
    expect(mentionMatches('src_45', 'src_45')).toBe(true);
    expect(mentionMatches('src_45', 'src_4')).toBe(true);
    expect(mentionMatches('q4.report.pdf', 'q4.report')).toBe(true);
    expect(mentionMatches('q4.report.pdf', 'q4.rep')).toBe(true);
    expect(mentionMatches('q4.report.pdf', 'q4.report.pdf')).toBe(true);
    expect(mentionMatches('fold-25/2024_notes.md', 'fold-25/2024_no')).toBe(true);
  });

  it('ignores case on both sides', () => {
    expect(mentionMatches('SRC-45', 'src-45')).toBe(true);
    expect(mentionMatches('src-45', 'SRC-45')).toBe(true);
    expect(mentionMatches('Q4.Report', 'q4.REP')).toBe(true);
    expect(mentionMatches('Team_Docs', 'TEAM_d')).toBe(true);
  });

  it('reads any run of separators, spaces included, as one break between words', () => {
    expect(mentionMatches('src-45', 'src_45')).toBe(true);
    expect(mentionMatches('src-45', 'src.45')).toBe(true);
    expect(mentionMatches('src 45', 'src-45')).toBe(true);
    expect(mentionMatches('src -- 45', 'src-45')).toBe(true);
    expect(mentionMatches('src-45', 'src 45')).toBe(true);
  });

  it('with spaces typed, each part is a name typed in order, and a part may hold separators', () => {
    expect(mentionMatches('Q4 plan.docx', 'q4 plan.do')).toBe(true);
    expect(mentionMatches('src-45 weekly notes', 'src-45 no')).toBe(true);
    expect(mentionMatches('src-45 weekly notes', 'notes src-45')).toBe(false);
    expect(mentionMatches('Team docs 2024', 'team docs 20')).toBe(true);
  });

  // Only spaces split what was typed: a part typed with a separator keeps its words next to each other.
  it('keeps the words of a part typed with a separator next to each other', () => {
    expect(mentionMatches('Q4_plan review', 'q4-plan')).toBe(true);
    expect(mentionMatches('Q4 planning', 'q4-plan')).toBe(true);
    expect(mentionMatches('Q4 review plan', 'q4-plan')).toBe(false);
    expect(mentionMatches('src 1 45', 'src-45')).toBe(false);
  });

  it('still matches only from the start of a word', () => {
    expect(mentionMatches('src-45', '45')).toBe(true);
    expect(mentionMatches('src-45', 'rc-45')).toBe(false);
    expect(mentionMatches('src-45', 'src-5')).toBe(false);
    expect(mentionMatches('src-45', 'src-45-a')).toBe(false);
    expect(mentionMatches('src-450', 'src-45')).toBe(true);
    expect(mentionMatches('mysrc-45', 'src-45')).toBe(false);
    expect(mentionMatches('src-45', 'src-46')).toBe(false);
  });

  it('a query of separators alone narrows nothing, as an empty one', () => {
    expect(mentionMatches('src-45', '-')).toBe(true);
    expect(mentionMatches('src-45', '@')).toBe(true);
  });
});

describe('rankMentionItems', () => {
  it('puts recent rows first, latest first, then keeps the given order with nothing typed', () => {
    const rows = [item('Ana'), item('Ben', { recentAt: 10 }), item('Cy'), item('Dee', { recentAt: 20 })];
    expect(rankMentionItems(rows, '').map((r) => r.label)).toEqual(['Dee', 'Ben', 'Ana', 'Cy']);
  });

  it('for a typed name: recent, then first name or handle, then any word, then alphabetical', () => {
    const rows = [item('Zed Park'), item('Al Parker'), item('Paula Diaz'), item('Pat Ng'), item('Bo Pak', { recentAt: 5 }), item('Xi', { handle: 'pamela' })];
    expect(rankMentionItems(rows, 'pa').map((r) => r.label)).toEqual(['Bo Pak', 'Pat Ng', 'Paula Diaz', 'Xi', 'Al Parker', 'Zed Park']);
  });

  it('ranks a name that starts with what was typed, separators and all, first', () => {
    const rows = [item('copy of src-45'), item('src-45'), item('src-450 old'), item('other')];
    expect(filterMentionItems(rows, 'src-45').map((r) => r.label)).toEqual(['src-45', 'src-450 old', 'copy of src-45']);
  });

  it('filters to what matches, keeping pinned rows', () => {
    const rows = [item('Assistant', { pinned: true }), item('Ana'), item('Ben')];
    expect(filterMentionItems(rows, 'an').map((r) => r.label)).toEqual(['Assistant', 'Ana']);
  });
});

describe('layoutMentionGroups', () => {
  it('keeps an empty group that carries a notice, and drops an empty one without', () => {
    const notice = { text: 'Some could not be loaded', onRetry: () => {} };
    const sections = layoutMentionGroups([group('sources', 0, 6, { notice }), group('files', 0, 6)]);
    expect(sections.map((section) => section.group.key)).toEqual(['sources']);
    expect(sections[0].group.notice).toBe(notice);
    expect(sections[0].rows).toEqual([]);
  });

  it('keeps an empty group that carries a note', () => {
    const sections = layoutMentionGroups([group('sources', 0, 6, { note: 'Some were not searched' }), group('files', 0, 6)]);
    expect(sections.map((section) => section.group.key)).toEqual(['sources']);
    expect(sections[0].group.note).toBe('Some were not searched');
  });

  it('shows each group up to its limit, with "N more" for the rest, and leaves empty groups out', () => {
    const sections = layoutMentionGroups([group('people', 7, 5), group('agents', 0, 3), group('sources', 2, 6)]);
    expect(shown(sections)).toEqual([
      ['people', 5, { type: 'more', groupKey: 'people', count: 2 }],
      ['sources', 2, undefined],
    ]);
  });

  it(`keeps a bare menu to ${MENTION_MENU_MAX_ROWS} rows: the group showing most gives one up first, the later on a tie`, () => {
    const sections = layoutMentionGroups([
      group('inChat', 10, 8, { items: [item('Assistant', { pinned: true }), item('Private', { pinned: true }), item('everyone', { pinned: true }), ...Array.from({ length: 7 }, (_, i) => item(`m${i}`))] }),
      group('notInChat', 5, 3),
      group('agents', 5, 3),
      group('apps', 5, 3),
      group('collections', 5, 3),
    ]);
    const counts = shown(sections).map(([key, n]) => [key, n]);
    expect(counts).toEqual([['inChat', 6], ['notInChat', 2], ['agents', 2], ['apps', 2], ['collections', 2]]);
    expect(counts.reduce((sum, [, n]) => sum + (n as number), 0)).toBe(MENTION_MENU_MAX_ROWS);
  });

  it('a group still loading or failed keeps its place; one with a way on shows that row', () => {
    const open = () => {};
    const sections = layoutMentionGroups([
      group('people', 0, 5, { status: 'loading' }),
      group('agents', 0, 3, { status: 'error' }),
      { key: 'browse', items: [], limit: 0, status: 'ready', browse: { label: 'Browse all sources', open } },
    ]);
    expect(sections.map((s) => s.group.key)).toEqual(['people', 'agents', 'browse']);
    expect(sections[2].rows).toEqual([{ type: 'more', groupKey: 'browse', count: null, browse: { label: 'Browse all sources', open } }]);
  });

  it('a searched group the server has more of says Show more (no count)', () => {
    const [section] = layoutMentionGroups([group('sources', 20, 5, { hasMore: true })]);
    expect(section.rows.at(-1)).toEqual({ type: 'more', groupKey: 'sources', count: null });
  });

  it('opened, a group shows whole', () => {
    const sections = layoutMentionGroups([group('people', 9, 5), group('agents', 3, 3)], { expanded: 'people' });
    expect(shown(sections)).toEqual([['people', 9, undefined]]);
  });
});

describe('sourcesOverCap', () => {
  it('counts the sources past ten', () => {
    expect(sourcesOverCap(10)).toBe(0);
    expect(sourcesOverCap(12)).toBe(2);
  });
});
