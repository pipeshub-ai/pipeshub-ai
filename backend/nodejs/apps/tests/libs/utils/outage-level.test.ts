import { expect } from 'chai'
import { OutageLevel } from '../../../src/libs/utils/outage-level'

describe('OutageLevel: a WARNING per failure, one ERROR once it has lasted', () => {
  let now: number
  const outage = () => new OutageLevel(30_000, () => now)

  beforeEach(() => {
    now = 1_000_000
  })

  it('warns until the failures have lasted 30 s, then alerts once', () => {
    const o = outage()
    const levels: string[] = []
    for (let t = 0; t <= 60_000; t += 2_000) {
      now = 1_000_000 + t
      levels.push(o.failed())
    }
    expect(levels.indexOf('error')).to.equal(15) // 30 s in
    expect(levels.filter((l) => l === 'error')).to.have.length(1)
    expect(o.downMs()).to.equal(60_000)
  })

  it('a recovery ends the outage, so the next one can alert again', () => {
    const o = outage()
    const failFor = (ms: number): string[] => {
      const levels = [o.failed()]
      for (let t = 10_000; t <= ms; t += 10_000) {
        now += 10_000
        levels.push(o.failed())
      }
      return levels
    }
    expect(failFor(30_000)).to.deep.equal(['warn', 'warn', 'warn', 'error'])
    o.recovered()
    expect(o.downMs()).to.equal(0)
    expect(failFor(30_000)).to.deep.equal(['warn', 'warn', 'warn', 'error'])
  })

  it('failures far apart are separate blips, never an outage', () => {
    const o = outage()
    for (let i = 0; i < 5; i += 1) {
      expect(o.failed()).to.equal('warn')
      now += 31_000
    }
  })
})
