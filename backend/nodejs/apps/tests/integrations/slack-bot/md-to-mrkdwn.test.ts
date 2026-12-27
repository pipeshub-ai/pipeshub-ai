import { expect } from 'chai';
import { markdownToSlackMrkdwn, markdownToText } from '../../../src/integrations/slack-bot/src/utils/md_to_mrkdwn';

describe('slack-bot/utils/md_to_mrkdwn headings', () => {
  it('drop their closing #s and keep the rest', () => {
    expect(markdownToSlackMrkdwn('## Plan for C# ##  ')).to.equal('*Plan for C#*');
    expect(markdownToText('## Plan for C# ##  ')).to.equal('Plan for C#');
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
