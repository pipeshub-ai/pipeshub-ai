import { expect } from 'chai';
import {
  buildSlackTableBlocksFromMarkdownSegment,
  parseMarkdownTableCells,
  splitMarkdownMessageIntoTableAwareSegments,
} from '../../../src/integrations/slack-bot/src/helpers';
import { markdownToSlackMrkdwn, markdownToText } from '../../../src/integrations/slack-bot/src/utils/md_to_mrkdwn';

describe('slack-bot/utils/md_to_mrkdwn headings', () => {
  it('drop their closing #s and keep the rest', () => {
    expect(markdownToSlackMrkdwn('## Plan for C# ##  ')).to.equal('*Plan for C#*');
    expect(markdownToText('## Plan for C# ##  ')).to.equal('Plan for C#');
  });

  for (const [markdown, heading] of [
    ['# C#', 'C#'], ['## F#', 'F#'], ['# C# and F#  ', 'C# and F#'], ['# Title #', 'Title'], ['## Title ##', 'Title'],
    ['# Title\t#', 'Title'], ['# Title ## #', 'Title ##'],
  ] as const) {
    it(`closing #s need a space or tab before them: ${JSON.stringify(markdown)}`, () => {
      expect(markdownToSlackMrkdwn(markdown)).to.equal(`*${heading}*`);
      expect(markdownToText(markdown)).to.equal(heading);
    });
  }

  it('a heading of only #s is empty', () => {
    expect(markdownToSlackMrkdwn('a\n## ##\nb')).to.equal('a\n\nb');
    expect(markdownToText('## ##')).to.equal('');
  });

  for (const convert of [markdownToSlackMrkdwn, markdownToText]) {
    it(`a long run of spaces inside one is read once: ${convert.name}`, () => {
      const started = process.cpuUsage();
      expect(convert(`# a${' '.repeat(3_000)}x`)).to.match(/^\*?a +x\*?$/);
      const used = process.cpuUsage(started);
      expect((used.user + used.system) / 1e6).to.be.below(3); // CPU seconds; it took over 5
    });
  }
});

describe('slack-bot tables', () => {
  const table = '| Ticket | Status |\n|---|---|\n| Pay \\| now | Open |\n| C:\\dir | Done |';

  it('keep a cell that holds a pipe in one piece', () => {
    expect(markdownToSlackMrkdwn(table)).to.equal(
      '```\n| Ticket    | Status |\n| --------- | ------ |\n| Pay | now | Open   |\n| C:\\dir    | Done   |\n```',
    );
    expect(parseMarkdownTableCells('| Pay \\| now | Open |')).to.deep.equal(['Pay | now', 'Open']);
    expect(parseMarkdownTableCells('| a | b |')).to.deep.equal(['a', 'b']);
  });

  it('leave out no row of a long table', () => {
    const rows = Array.from({ length: 500 }, (_, i) => `| T-${i} | Open |`);
    const [segment] = splitMarkdownMessageIntoTableAwareSegments(
      ['| Ticket | Status |', '|---|---|', ...rows].join('\n'),
    );
    if (segment?.type !== 'table') throw new Error('not a table');
    const shown = JSON.stringify(buildSlackTableBlocksFromMarkdownSegment(segment)).match(/T-\d+/g) ?? [];
    expect(shown).to.deep.equal(rows.map((row) => /T-\d+/.exec(row)?.[0]));
  });
});
