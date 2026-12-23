import 'reflect-metadata'
import { expect } from 'chai'
import { PassThrough } from 'node:stream'
import { readWord, waitForWord } from '../../../src/scripts/docstore-migrate/hold'

describe('docstore-migrate: the words of a held cut-over', () => {
  it('only an exact `flip <run job> <generation>` is a flip', () => {
    expect(readWord('flip 12 3')).to.deep.equal({ kind: 'flip', runJob: '12', gen: '3' })
    expect(readWord('flip 12 3\r')).to.deep.equal({ kind: 'flip', runJob: '12', gen: '3' })
    for (const line of ['flip 12', 'flip 12 3 4', ' flip 12 3', 'flip 12 3 ', 'FLIP 12 3', 'flip 0 3', 'flip 12 03', 'flip -1 3', 'flip 12 x', 'flip  12 3', 'flip 12345678901234567890 1', '', 'go'])
      expect(readWord(line), JSON.stringify(line)).to.deep.include({ kind: 'abort', resumable: false })
    expect(readWord('abort')).to.deep.equal({ kind: 'abort', why: 'the caller asked to abort', resumable: false })
  })

  it('the first line is read; the end of the input and a signal are aborts to start again; the budget is not', async () => {
    const line = new PassThrough()
    const first = waitForWord(line, 5000)
    line.write('flip 4 2\nabort\n')
    expect(await first).to.deep.equal({ kind: 'flip', runJob: '4', gen: '2' })

    const ended = new PassThrough()
    const eof = waitForWord(ended, 5000)
    ended.end()
    expect(await eof).to.include({ kind: 'abort', resumable: true })

    const before = process.listenerCount('SIGTERM')
    const beforeInt = process.listenerCount('SIGINT')
    const signalled = waitForWord(new PassThrough(), 5000)
    expect(process.listenerCount('SIGTERM')).to.equal(before + 1)
    process.emit('SIGTERM', 'SIGTERM')
    expect(await signalled).to.deep.include({ kind: 'abort', resumable: true, why: 'the cut was held and got SIGTERM' })
    expect(process.listenerCount('SIGTERM'), 'the handler is gone after the wait').to.equal(before)
    expect(process.listenerCount('SIGINT')).to.equal(beforeInt)

    const t0 = Date.now()
    expect(await waitForWord(new PassThrough(), 50)).to.deep.include({ kind: 'abort', resumable: false, why: 'the freeze budget was used up while the cut was held' })
    expect(Date.now() - t0).to.be.lessThan(2000)
    expect(await waitForWord(new PassThrough(), -5)).to.deep.include({ kind: 'abort', resumable: false })
  })
})
