import { expect } from 'chai'
import sinon from 'sinon'
import {
  upgradeTag,
  UpdateChecker,
  isNewer,
  parseRelease,
  updateCheckEnabled,
} from '../../../src/libs/utils/update-check.utils'

const HOUR = 60 * 60 * 1000

const release = (tag: string, extra: Record<string, unknown> = {}) => ({
  tag_name: tag,
  name: `PipesHub ${tag}`,
  html_url: `https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/${tag}`,
  published_at: '2026-12-01T10:00:00Z',
  draft: false,
  prerelease: false,
  ...extra,
})

describe('update-check.utils', () => {
  describe('isNewer', () => {
    it('compares major, minor and patch as numbers', () => {
      expect(isNewer('1.10.0', '1.9.9')).to.equal(true)
      expect(isNewer('2.0.0', '1.99.99')).to.equal(true)
      expect(isNewer('1.3.1', '1.3.0')).to.equal(true)
      expect(isNewer('1.3.0', '1.3.0')).to.equal(false)
      expect(isNewer('1.2.9', '1.3.0')).to.equal(false)
    })

    it('treats a release as newer than its own release candidate', () => {
      expect(isNewer('1.4.0', '1.4.0-rc.12345')).to.equal(true)
      expect(isNewer('1.3.0', '1.4.0-rc.1')).to.equal(false)
    })

    it('never offers an update to a build that is not a release', () => {
      for (const current of [null, '', 'dev', 'local', 'latest', 'abc1234']) {
        expect(isNewer('9.9.9', current), String(current)).to.equal(false)
      }
    })
  })

  describe('parseRelease', () => {
    it('keeps the version, name, page and date', () => {
      expect(parseRelease(release('v1.4.0'))).to.deep.equal({
        version: '1.4.0',
        name: 'PipesHub v1.4.0',
        url: 'https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v1.4.0',
        publishedAt: '2026-12-01T10:00:00Z',
      })
    })

    it('refuses drafts, pre-releases and tags that are not versions', () => {
      expect(parseRelease(release('v1.4.0', { draft: true }))).to.equal(null)
      expect(parseRelease(release('v1.4.0', { prerelease: true }))).to.equal(null)
      expect(parseRelease(release('v1.4.0-rc.1'))).to.equal(null)
      expect(parseRelease(release('nightly'))).to.equal(null)
      expect(parseRelease(null)).to.equal(null)
      expect(parseRelease('v1.4.0')).to.equal(null)
    })

    it('never links anywhere but this repository on GitHub', () => {
      for (const html_url of [
        'https://evil.example/releases/v1.4.0',
        'https://github.com/pipeshub-ai/pipeshub-ai/releases/../../../evil',
      ]) {
        const parsed = parseRelease(release('v1.4.0', { html_url }))
        expect(parsed?.url).to.equal('https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v1.4.0')
      }
    })

    it('falls back to the version for a missing name and to null for a bad date', () => {
      const parsed = parseRelease(release('v1.4.0', { name: '  ', published_at: 'soon' }))
      expect(parsed?.name).to.equal('1.4.0')
      expect(parsed?.publishedAt).to.equal(null)
    })
  })

  describe('updateCheckEnabled', () => {
    it('is on unless UPDATE_CHECK says off', () => {
      expect(updateCheckEnabled({})).to.equal(true)
      expect(updateCheckEnabled({ UPDATE_CHECK: '' })).to.equal(true)
      expect(updateCheckEnabled({ UPDATE_CHECK: 'on' })).to.equal(true)
      for (const off of ['off', 'OFF', 'false', '0', 'no', ' disabled ']) {
        expect(updateCheckEnabled({ UPDATE_CHECK: off }), off).to.equal(false)
      }
    })
  })

  describe('UpdateChecker', () => {
    let now: number
    const clock = () => now
    beforeEach(() => {
      now = Date.parse('2026-12-18T00:00:00Z')
    })

    it('keeps a slim install on slim images when naming the tag to upgrade to', async () => {
      expect(upgradeTag('1.4.0', { PIPESHUB_COMPOSE_IMAGE_TAG: 'slim' })).to.equal('1.4.0-slim')
      expect(upgradeTag('1.4.0', { PIPESHUB_COMPOSE_IMAGE_TAG: '1.3.0-slim' })).to.equal('1.4.0-slim')
      for (const tag of [undefined, '', 'latest', '1.3.0', 'local']) {
        expect(upgradeTag('1.4.0', { PIPESHUB_COMPOSE_IMAGE_TAG: tag })).to.equal('1.4.0')
      }
      const checker = new UpdateChecker(sinon.stub().resolves(release('v1.4.0')), clock, { PIPESHUB_COMPOSE_IMAGE_TAG: 'slim' })
      expect((await checker.status('1.3.0')).upgradeTag).to.equal('1.4.0-slim')
    })

    it('reports an update and asks GitHub once a day', async () => {
      const fetch = sinon.stub().resolves(release('v1.4.0'))
      const checker = new UpdateChecker(fetch, clock, {})
      const first = await checker.status('1.3.0')
      expect(first).to.include({ enabled: true, current: '1.3.0', updateAvailable: true })
      expect(first.latest?.version).to.equal('1.4.0')
      expect(first.checkedAt).to.equal('2026-12-18T00:00:00.000Z')
      expect(first.upgradeTag).to.equal('1.4.0')

      now += 23 * HOUR
      await checker.status('1.3.0')
      expect(fetch.callCount).to.equal(1)

      now += 2 * HOUR
      await checker.status('1.3.0')
      expect(fetch.callCount).to.equal(2)
    })

    it('reports no update when the install runs the latest release', async () => {
      const checker = new UpdateChecker(sinon.stub().resolves(release('v1.3.0')), clock, {})
      expect((await checker.status('1.3.0')).updateAvailable).to.equal(false)
    })

    it('sends nothing when UPDATE_CHECK is off', async () => {
      const fetch = sinon.stub().resolves(release('v1.4.0'))
      const status = await new UpdateChecker(fetch, clock, { UPDATE_CHECK: 'off' }).status('1.3.0')
      expect(status).to.deep.equal({ enabled: false, current: '1.3.0', latest: null, updateAvailable: false, checkedAt: null, upgradeTag: null })
      expect(fetch.called).to.equal(false)
    })

    it('keeps the last answer through a failure and retries after an hour', async () => {
      const fetch = sinon.stub()
      fetch.onFirstCall().resolves(release('v1.4.0'))
      fetch.onSecondCall().rejects(new Error('offline'))
      fetch.onThirdCall().resolves(release('v1.5.0'))
      const checker = new UpdateChecker(fetch, clock, {})
      await checker.status('1.3.0')

      now += 25 * HOUR
      const kept = await checker.status('1.3.0')
      expect(kept.latest?.version).to.equal('1.4.0')

      now += 30 * 60 * 1000
      await checker.status('1.3.0')
      expect(fetch.callCount).to.equal(2)

      now += HOUR
      expect((await checker.status('1.3.0')).latest?.version).to.equal('1.5.0')
    })

    it('replies with the new release once a day-old answer is out of date', async () => {
      const fetch = sinon.stub()
      fetch.onFirstCall().resolves(release('v1.3.0'))
      fetch.onSecondCall().resolves(release('v1.4.0'))
      const checker = new UpdateChecker(fetch, clock, {})
      expect((await checker.status('1.3.0')).updateAvailable).to.equal(false)

      now += 25 * HOUR
      expect(await checker.status('1.3.0')).to.include({ updateAvailable: true })
    })

    it('answers with no release when the first check fails, and waits an hour to retry', async () => {
      const fetch = sinon.stub().rejects(new Error('blocked'))
      const checker = new UpdateChecker(fetch, clock, {})
      expect(await checker.status('1.3.0')).to.include({ updateAvailable: false, latest: null, checkedAt: null })
      await checker.status('1.3.0')
      expect(fetch.callCount).to.equal(1)
    })

    it('asks once when several admins load the page at the same moment', async () => {
      const fetch = sinon.stub().resolves(release('v1.4.0'))
      const checker = new UpdateChecker(fetch, clock, {})
      await Promise.all([checker.status('1.3.0'), checker.status('1.3.0'), checker.status('1.3.0')])
      expect(fetch.callCount).to.equal(1)
    })
  })
})
