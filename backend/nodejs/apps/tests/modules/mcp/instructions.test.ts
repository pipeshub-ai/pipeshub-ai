import 'reflect-metadata'
import { expect } from 'chai'
import { CODE_GRAPH_INSTRUCTIONS } from '../../../src/modules/mcp/code-graph.tools'
import {
  ALL_ENTITY_CAPABILITIES,
  EntityCapabilities,
  entityInstructions,
} from '../../../src/modules/mcp/entity.tools'
import { INSTRUCTIONS_MAX, withSection } from '../../../src/modules/mcp/instructions'

function everyCapabilitySet(): EntityCapabilities[] {
  const keys = Object.keys(ALL_ENTITY_CAPABILITIES) as (keyof EntityCapabilities)[]
  return Array.from({ length: 2 ** keys.length }, (_, bits) =>
    Object.fromEntries(keys.map((key, i) => [key, Boolean(bits & (1 << i))])) as unknown as EntityCapabilities,
  )
}

// The lengths @pipeshub-ai/mcp 5.0.0 renders (chat and actions on, actions off, chat off), and the two ends of the range.
const PACKAGE_LENGTHS = [0, 2571, 2873, 3384, 3492, INSTRUCTIONS_MAX - 10, INSTRUCTIONS_MAX]

describe('the instructions /mcp serves', () => {
  it('never pass what a client keeps, and never hold a section cut short', () => {
    for (const length of PACKAGE_LENGTHS) {
      const packageText = 'p'.repeat(length)
      for (const caps of everyCapabilitySet()) {
        for (const code of [true, false]) {
          const sections = [code ? CODE_GRAPH_INSTRUCTIONS : '', entityInstructions(caps)].filter(Boolean)
          const served = sections.reduce(withSection, packageText)
          expect(served.length, `package ${length}, code ${code}`).to.be.at.most(INSTRUCTIONS_MAX)
          expect(served.startsWith(packageText)).to.equal(true)
          // What follows the package text is some of the sections, each whole, in their order.
          let rest = served.slice(packageText.length)
          for (const section of sections) {
            if (rest.startsWith(section)) rest = rest.slice(section.length)
          }
          expect(rest, `package ${length}, code ${code}`).to.equal('')
        }
      }
    }
  })

  it('serve every section while they fit', () => {
    const packageText = 'p'.repeat(2571)
    const served = withSection(withSection(packageText, CODE_GRAPH_INSTRUCTIONS), entityInstructions(ALL_ENTITY_CAPABILITIES))
    expect(served).to.equal(packageText + CODE_GRAPH_INSTRUCTIONS + entityInstructions(ALL_ENTITY_CAPABILITIES))
  })

  it('leave out a section that would pass the limit, and keep a later one that fits', () => {
    const packageText = 'p'.repeat(INSTRUCTIONS_MAX - 100)
    expect(withSection(packageText, 'x'.repeat(101))).to.equal(packageText)
    expect(withSection(packageText, 'x'.repeat(100))).to.equal(packageText + 'x'.repeat(100))
    expect(withSection(packageText, '')).to.equal(packageText)
  })
})
