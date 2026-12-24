import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import { createServer, Socket } from 'node:net'
import { PassThrough } from 'node:stream'
import { ForcedStop, Stop, forcedEscape, readWord, takeDocsHold, trapSignals, waitForWord } from '../../../src/scripts/docstore-migrate/hold'
import type { MigrationRuntime } from '../../../src/scripts/docstore-migrate/runtime'

/**
 * Runs `emits` with no other handler of these signals. The tests emit them in their own process: another file of the same
 * worker may have loaded the app, whose handler shuts the process down.
 */
function withoutOtherSignalHandlers(emits: () => void): void {
  const others = (['SIGTERM', 'SIGINT'] as const).map((signal) => ({ signal, handlers: process.rawListeners(signal) as NodeJS.SignalsListener[] }))
  for (const { signal } of others) process.removeAllListeners(signal)
  try {
    emits()
  } finally {
    for (const { signal, handlers } of others) for (const handler of handlers) process.on(signal, handler)
  }
}

describe('docstore-migrate: the words of a held cut-over', () => {
  it('only an exact `flip <run job> <generation>` is a flip', () => {
    expect(readWord('flip 12 3')).to.deep.equal({ kind: 'flip', runJob: '12', gen: '3' })
    expect(readWord('flip 12 3\r')).to.deep.equal({ kind: 'flip', runJob: '12', gen: '3' })
    // surrounding blanks are trimmed for a flip as for an abort
    for (const line of [' flip 12 3', 'flip 12 3 ', '\tflip 12 3\r']) expect(readWord(line), JSON.stringify(line)).to.deep.equal({ kind: 'flip', runJob: '12', gen: '3' })
    for (const line of ['flip 12', 'flip 12 3 4', 'FLIP 12 3', 'flip 0 3', 'flip 12 03', 'flip -1 3', 'flip 12 x', 'flip  12 3', 'flip 12345678901234567890 1', '', 'go'])
      expect(readWord(line), JSON.stringify(line)).to.deep.include({ kind: 'abort', resumable: false })
    expect(readWord('abort')).to.deep.equal({ kind: 'abort', why: 'the caller asked to abort', resumable: false })
  })

  it('the first line is read; the end of the input and a stop are aborts to start again; the budget is not', async () => {
    const line = new PassThrough()
    const first = waitForWord(line, 5000)
    line.write('flip 4 2\nabort\n')
    expect(await first).to.deep.equal({ kind: 'flip', runJob: '4', gen: '2' })

    const split = new PassThrough()
    const joined = waitForWord(split, 5000)
    split.write('fli')
    split.write('p 4 2\r')
    split.write('\n')
    expect(await joined, 'a line split across writes, ended by CRLF').to.deep.equal({ kind: 'flip', runJob: '4', gen: '2' })

    const ended = new PassThrough()
    const eof = waitForWord(ended, 5000)
    ended.end()
    expect(await eof).to.include({ kind: 'abort', resumable: true })

    const stop = new Stop()
    const stopped = waitForWord(new PassThrough(), 5000, stop)
    stop.trip('the cut was held and got SIGTERM')
    stop.trip('a later reason is not kept')
    expect(await stopped).to.deep.equal({ kind: 'abort', resumable: true, why: 'the cut was held and got SIGTERM' })
    expect(await waitForWord(new PassThrough(), 5000, stop), 'a stop that already fired ends the wait at once').to.deep.include({ resumable: true })

    const clock = sinon.useFakeTimers()
    try {
      const spent = waitForWord(new PassThrough(), 50)
      await clock.tickAsync(50)
      expect(await spent).to.deep.include({ kind: 'abort', resumable: false, why: 'the freeze budget was used up while the cut was held' })
    } finally {
      clock.restore()
    }
    expect(await waitForWord(new PassThrough(), -5)).to.deep.include({ kind: 'abort', resumable: false })
  })

  it('a last line without its newline is not a flip: a writer that died mid-line is the end of the input', async () => {
    const cut = new PassThrough()
    const w = waitForWord(cut, 5000)
    cut.end('flip 4 2')
    expect(await w).to.deep.include({ kind: 'abort', resumable: true, why: 'the input ended while the cut was held' })
  })

  it('a line longer than 4 KiB is a protocol error, with or without its newline: the input is not read past it', async () => {
    for (const tail of ['', '\n']) {
      const big = new PassThrough()
      const w = waitForWord(big, 5000)
      big.write('x'.repeat(4097) + tail)
      expect(await w, `tail ${JSON.stringify(tail)}`).to.deep.include({ kind: 'abort', resumable: false, badInput: true, why: 'the caller sent a line longer than 4096 characters' })
    }
    const fits = new PassThrough()
    const w = waitForWord(fits, 5000)
    fits.write(' '.repeat(4000) + 'flip 4 2\n')
    expect(await w, 'a long line within the cap is read').to.deep.equal({ kind: 'flip', runJob: '4', gen: '2' })
  })

  it('the third signal calls the trap\'s escape once; the first two only trip the stop', () => withoutOtherSignalHandlers(() => {
    const stop = new Stop()
    let forced = 0
    const off = trapSignals(stop, () => void (forced += 1))
    try {
      process.emit('SIGTERM', 'SIGTERM')
      process.emit('SIGINT', 'SIGINT')
      expect(forced).to.equal(0)
      process.emit('SIGTERM', 'SIGTERM')
      process.emit('SIGTERM', 'SIGTERM')
      expect(forced).to.equal(1)
      expect(stop.word).to.include({ why: 'the cut was held and got SIGTERM' })
    } finally {
      off()
    }
  }))

  it('the way out tries the unfreeze, then by default fails the cut-over with ForcedStop instead of ending the process', async () => {
    for (const unfreezeFails of [false, true]) {
      const calls: string[] = []
      const f = forcedEscape(async () => {
        calls.push('unfreeze')
        if (unfreezeFails) throw new Error('MongoDB is unreachable')
        return true
      })
      f.escape()
      const e = await f.forced.then(() => null, (x: unknown) => x)
      expect(e, `unfreeze fails: ${String(unfreezeFails)}`).to.be.instanceOf(ForcedStop)
      expect(calls).to.deep.equal(['unfreeze'])
    }
  })

  it('a caller that passes onForced gets it called after the unfreeze attempt, and the cut-over is not failed for it', async () => {
    const calls: string[] = []
    const f = forcedEscape(
      async () => void calls.push('unfreeze'),
      (() => void calls.push('onForced')) as () => never,
    )
    f.escape()
    const settled = await Promise.race([f.forced.then(() => 'settled', () => 'settled'), new Promise((r) => setTimeout(() => r('pending'), 100))])
    expect(calls).to.deep.equal(['unfreeze', 'onForced'])
    expect(settled).to.equal('pending')
  })

  it('SIGINT and SIGTERM trip the stop until the trap is taken off, and a second signal does not end the process', () => withoutOtherSignalHandlers(() => {
    const termBefore = process.listenerCount('SIGTERM')
    const intBefore = process.listenerCount('SIGINT')
    const stop = new Stop()
    const off = trapSignals(stop)
    expect([process.listenerCount('SIGTERM'), process.listenerCount('SIGINT')]).to.deep.equal([termBefore + 1, intBefore + 1])
    process.emit('SIGTERM', 'SIGTERM')
    process.emit('SIGINT', 'SIGINT')
    expect(stop.word).to.deep.equal({ kind: 'abort', resumable: true, why: 'the cut was held and got SIGTERM' })
    expect(process.listenerCount('SIGTERM'), 'still trapped after the first signal').to.equal(termBefore + 1)
    off()
    expect([process.listenerCount('SIGTERM'), process.listenerCount('SIGINT')]).to.deep.equal([termBefore, intBefore])
  }))

  it('the hold connection gives up on a server that never answers instead of waiting for the OS', async function () {
    this.timeout(30_000)
    const sockets: Socket[] = []
    const silent = createServer((s) => void sockets.push(s))
    await new Promise<void>((r) => silent.listen(0, '127.0.0.1', r))
    const port = (silent.address() as { port: number }).port
    try {
      const rt = { cfg: { pgMigrateUrl: `postgres://nobody@127.0.0.1:${port}/none` } } as unknown as MigrationRuntime
      const t0 = Date.now()
      const e = await takeDocsHold(rt).then(() => null, (x: unknown) => x)
      expect(e, 'the connect was refused').to.be.instanceOf(Error)
      expect(Date.now() - t0).to.be.lessThan(20_000) // wall-clock-ok: a real socket; only guards against the OS connect timeout
    } finally {
      for (const s of sockets) s.destroy()
      await new Promise((r) => silent.close(r))
    }
  })
})
