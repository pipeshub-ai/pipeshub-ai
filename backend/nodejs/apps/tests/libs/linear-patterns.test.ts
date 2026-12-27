import { expect } from 'chai'
import { markdownToText } from '../../src/integrations/slack-bot/src/utils/md_to_mrkdwn'
import { requestFiltersSchema } from '../../src/libs/validators/request-filters'
import { rewriteGuidance } from '../../src/modules/mcp/entity.tools'

describe('patterns over text a caller sends stay fast on long runs', () => {
  // Each took between several seconds and many minutes before; the limit leaves room for a loaded machine.
  const runs: Record<string, () => unknown> = {
    'an address with a run of spaces inside': () =>
      requestFiltersSchema.safeParse({ people: [{ roles: ['owner'], emails: [`a${' '.repeat(200_000)}b`] }] }),
    'an answer that repeats an unfinished search call': () =>
      rewriteGuidance('knowledgegraph__search('.repeat(1000) + ' '.repeat(5000)),
    'an answer of blank lines before a table rule': () =>
      markdownToText(`${'\n\t'.repeat(1500)}\n${'\t'.repeat(1500)}|x`),
  }
  for (const [name, run] of Object.entries(runs)) {
    it(name, () => {
      const started = process.cpuUsage()
      run()
      const { user } = process.cpuUsage(started)
      expect(user / 1e6).to.be.lessThan(2.5)
    })
  }

  it('still drops the rule under a table header', () => {
    expect(markdownToText('| a | b |\n| :-- | --: |\n| 1 | 2 |')).not.to.include('--')
  })
})
