import { expect } from 'chai'
import {
  type WorkTally,
  isAmbiguousUrl,
  redactAmbiguousUrls,
  urlEnd,
  urlSpans,
} from '../../../src/libs/utils/log-redaction-urls.utils'

const tally = (): WorkTally => ({ trimmed: 0, searches: 0 })

describe('log-redaction-urls.utils', () => {
  describe('isAmbiguousUrl', () => {
    it('reads a port that is not a number as not a host', () => {
      expect(isAmbiguousUrl('http://host:8080.')).to.equal(true)
      expect(isAmbiguousUrl('http://host:${PORT}/x')).to.equal(true)
      expect(isAmbiguousUrl('http://host:8080')).to.equal(false)
      expect(isAmbiguousUrl('https://host:/x')).to.equal(false)
    })

    it('reads a malformed bracket as not a host', () => {
      expect(isAmbiguousUrl('http://[::1/x')).to.equal(true)
      expect(isAmbiguousUrl('http://[nothex]/x')).to.equal(true)
      expect(isAmbiguousUrl('http://[::1]:80x/')).to.equal(true)
      expect(isAmbiguousUrl('http://[::1]:8080/')).to.equal(false)
      expect(isAmbiguousUrl('https://[fe80::1%25eth0]:80/x')).to.equal(false)
    })

    it('has nothing to disagree on without an authority', () => {
      expect(isAmbiguousUrl('mailto:a@b.com')).to.equal(false)
      expect(isAmbiguousUrl('file:///etc/hosts')).to.equal(false)
      expect(isAmbiguousUrl('/cb?code=abc')).to.equal(false)
    })
  })

  describe('urlSpans', () => {
    it('finds a URL glued to other text and cuts what trails it', () => {
      const text = 'see:(http://a.example/x), and "https://b.example/y".'
      const found = urlSpans(text).map(([s, e]) => text.slice(s, e))
      expect(found).to.deep.equal(['http://a.example/x', 'https://b.example/y'])
    })

    it('keeps a quote or a closer inside the URL, and cuts only an unbalanced one', () => {
      const text = "x https://u:p'a)b@h/p?q=(1) y"
      const [span] = urlSpans(text)
      // The `)` in the password stays; the last `)` closes nothing in the URL.
      expect(text.slice(...(span as [number, number]))).to.equal(
        "https://u:p'a)b@h/p?q=(1",
      )
    })
  })

  describe('redactAmbiguousUrls', () => {
    it('returns the same text when no URL is ambiguous', () => {
      const text = 'GET https://host/p?email=a@b.com 200'
      expect(redactAmbiguousUrls(text)).to.equal(text)
    })
  })

  // Counts what the scans examine, never seconds: each one is a constant
  // number of passes over the text however long the run is.
  describe('work is linear in the input', () => {
    const TAILS = ['!', ']', '.,;:!?]}>', ")'", "]\"", '](']
    for (const unit of TAILS) {
      it(`trims a run of ${JSON.stringify(unit)} in one pass`, () => {
        const work: Record<number, number> = {}
        for (const n of [1_000, 4_000, 64_000 / unit.length]) {
          const t = tally()
          urlSpans(`http://host/${unit.repeat(n)}`, t)
          work[unit.length * n] = t.trimmed
        }
        for (const [size, examined] of Object.entries(work)) {
          expect(examined, JSON.stringify(work)).to.be.at.most(
            4 * Number(size) + 100,
          )
        }
      })

      it(`urlEnd examines a run of ${JSON.stringify(unit)} once`, () => {
        const small = tally()
        const large = tally()
        urlEnd(`http://h/${unit.repeat(1_000)}`, small)
        urlEnd(`http://h/${unit.repeat(8_000)}`, large)
        expect(large.trimmed).to.be.at.most(8 * small.trimmed + 100)
      })
    }

    for (const head of ['http://h/', 'http://h/?x=1']) {
      it(`makes one search per "@" after ${head}`, () => {
        const calls: Record<number, number> = {}
        for (const n of [1_000, 4_000]) {
          const t = tally()
          isAmbiguousUrl(head + '@'.repeat(n), t)
          calls[n] = t.searches
        }
        expect(calls[4_000]).to.be.at.most(4 * (calls[1_000] as number) + 8)
        expect(calls[1_000]).to.be.at.most(3 * 1_000)
      })
    }

    const SHAPES: Array<[string, string]> = [
      ['http://a', ".'"],
      ['http://a', ")'"],
      ['', 'a://'],
      ['', 'http://'],
      ['', "'a://]("],
      ['http://a/', ']('],
      ['', `${'x'.repeat(40)}://`],
    ]
    for (const [head, unit] of SHAPES) {
      it(`scans ${JSON.stringify(head + unit)} repeated a constant number of times`, () => {
        const totals: Record<number, number> = {}
        for (const n of [1_000, 4_000, Math.floor(200_000 / unit.length)]) {
          const text = head + unit.repeat(n)
          const t = tally()
          for (const [s, e] of urlSpans(text, t)) {
            isAmbiguousUrl(text.slice(s, e), t)
          }
          totals[text.length] = t.trimmed + t.searches
        }
        for (const [size, examined] of Object.entries(totals)) {
          expect(examined, JSON.stringify(totals)).to.be.at.most(
            12 * Number(size) + 100,
          )
        }
      })
    }
  })
})
