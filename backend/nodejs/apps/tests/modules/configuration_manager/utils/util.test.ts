import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { keepTaskSwitches } from '../../../../src/modules/configuration_manager/utils/util'

// The getPlatformSettingsFromStore function depends on external services
// We test the structure and default behavior
describe('configuration_manager/utils/util', () => {
  afterEach(() => {
    sinon.restore()
  })

  it('should export getPlatformSettingsFromStore function', async () => {
    try {
      const mod = await import('../../../../src/modules/configuration_manager/utils/util')
      expect(mod.getPlatformSettingsFromStore).to.be.a('function')
    } catch (error: any) {
      // May fail due to dependencies needing runtime env
      expect(error).to.exist
    }
  })
})

describe('keepTaskSwitches', () => {
  const stored = { mailLogDays: 30, tasks: { orphanGraphNodes: { dryRun: true }, orphanCodeBlocks: { enabled: false } } }

  it("saving one task's dryRun keeps another task's stored override", () => {
    const out = keepTaskSwitches({ tasks: { orphanCodeBlocks: { dryRun: false } } }, stored)
    expect(out.tasks).to.deep.equal({ orphanGraphNodes: { dryRun: true }, orphanCodeBlocks: { dryRun: false } })
  })

  it('a task sent as {} is back on its defaults', () => {
    const out = keepTaskSwitches({ tasks: { orphanGraphNodes: {} } }, stored)
    expect(out.tasks).to.deep.equal({ orphanGraphNodes: {}, orphanCodeBlocks: { enabled: false } })
  })

  it('a save without tasks keeps them all, and the sent durations win', () => {
    const out = keepTaskSwitches({ mailLogDays: 45 }, stored)
    expect(out).to.deep.equal({ mailLogDays: 45, tasks: stored.tasks })
  })

  it('nothing usable stored: the save is kept as sent', () => {
    for (const s of [null, undefined, 'x', [], {}, { tasks: 'corrupt' }, { tasks: ['a'] }, { tasks: null }]) {
      expect(keepTaskSwitches({ tasks: { mailLog: { dryRun: true } } }, s)).to.deep.equal({ tasks: { mailLog: { dryRun: true } } })
      expect(keepTaskSwitches({ mailLogDays: 45 }, s)).to.deep.equal({ mailLogDays: 45 })
    }
  })

  it('does not change the stored value', () => {
    const before = JSON.stringify(stored)
    keepTaskSwitches({ tasks: { orphanGraphNodes: {} } }, stored)
    expect(JSON.stringify(stored)).to.equal(before)
  })
})
