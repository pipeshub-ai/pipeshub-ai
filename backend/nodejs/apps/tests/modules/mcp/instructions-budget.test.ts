import 'reflect-metadata'
import { expect } from 'chai'
import { CODE_GRAPH_INSTRUCTIONS } from '../../../src/modules/mcp/code-graph.tools'
import {
  ALL_ENTITY_CAPABILITIES,
  ENTITY_TOOL_NAMES,
  EntityCapabilities,
  entityInstructions,
  unavailableEntityInstructions,
} from '../../../src/modules/mcp/entity.tools'

// Claude Code keeps only the first 4,096 characters of a server's instructions.
// /mcp serves the @pipeshub-ai/mcp package's text followed by the sections below
// (mcp.controller.ts), so the two share one budget: these sections stay within
// APPENDED_MAX, and the package holds its own text to 4,096 - 300 - APPENDED_MAX
// (mcp-server __tests__/toolDescriptions.test.ts). Change both numbers together.
// While the package's text is longer than that, `withSection` leaves out a
// section that would pass 4,096 rather than let the client cut it
// (instructions.test.ts).
const APPENDED_MAX = 1225

/** Every set of entity actions a deployment and an org can switch on. */
function everyCapabilitySet(): EntityCapabilities[] {
  const keys = Object.keys(ALL_ENTITY_CAPABILITIES) as (keyof EntityCapabilities)[]
  return Array.from({ length: 2 ** keys.length }, (_, bits) =>
    Object.fromEntries(keys.map((key, i) => [key, Boolean(bits & (1 << i))])) as unknown as EntityCapabilities,
  )
}

describe('the sections /mcp appends to the instructions', () => {
  it('fit the budget they share with the package text, whatever the caller is served', () => {
    let largest = 0
    for (const caps of everyCapabilitySet()) {
      for (const code of [true, false]) {
        // A caller with code repos gets the code section, then the entity section.
        const appended = (code ? CODE_GRAPH_INSTRUCTIONS : '') + entityInstructions(caps)
        largest = Math.max(largest, appended.length)
      }
    }
    // Sent instead of the entity section while the query service cannot be asked.
    const outage = CODE_GRAPH_INSTRUCTIONS + unavailableEntityInstructions(ENTITY_TOOL_NAMES)
    expect(outage.length, 'the outage notice').to.be.at.most(APPENDED_MAX)
    // `?tools=code` sends the code section alone, which the loop above covers.
    expect(largest, 'largest appended text').to.be.at.most(APPENDED_MAX)
    expect(largest).to.equal(CODE_GRAPH_INSTRUCTIONS.length + entityInstructions(ALL_ENTITY_CAPABILITIES).length)
  })
})
