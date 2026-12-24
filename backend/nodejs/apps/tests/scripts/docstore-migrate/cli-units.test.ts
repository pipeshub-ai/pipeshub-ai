import 'reflect-metadata'
import { expect } from 'chai'
import { readFileSync } from 'fs'
import { join } from 'path'
import { FLAGS, HELP, UsageError, VALUE_FLAGS, checkFlags, cutoverExit, importLoginWarning, numFlag, parse, runCli, strFlag } from '../../../src/scripts/docstore-migrate/cli'
import type { CutoverReport } from '../../../src/scripts/docstore-migrate/online'
import { MIGRATION_JOB_KINDS } from '../../../src/scripts/docstore-migrate/state'
import { MAPPINGS } from '../../../src/scripts/docstore-migrate/mapping'
import { Logger } from '../../../src/libs/services/logger.service'

const flag = (...argv: string[]) => parse(['drain', ...argv])

describe('command line flags', () => {
  it('a text operand must be there: no value, an empty one, or a flag in its place is refused', () => {
    expect(strFlag(flag(), 'only')).to.equal(undefined)
    expect(strFlag(flag('--only', 'users,org'), 'only')).to.equal('users,org')
    for (const bad of [flag('--only'), flag('--only', ''), flag('--only', '   '), flag('--only', '--force')])
      expect(() => strFlag(bad, 'only')).to.throw(UsageError, '--only needs a value')
  })

  it('a number operand must be a finite number inside the range of the option', () => {
    const wait = (...argv: string[]) => numFlag(flag(...argv), 'wait', { min: 0, max: 100 })
    expect(wait()).to.equal(undefined)
    expect(wait('--wait', '0')).to.equal(0)
    expect(wait('--wait', '2.5')).to.equal(2.5)
    for (const bad of [['--wait'], ['--wait', '']]) expect(() => wait(...bad), bad.join(' ')).to.throw(UsageError, '--wait needs a value')
    for (const bad of [['--wait', 'abc'], ['--wait', 'Infinity'], ['--wait', 'NaN'], ['--wait', '-1'], ['--wait', '101']])
      expect(() => wait(...bad), bad.join(' ')).to.throw(UsageError, '--wait must be a number from 0 to 100')
  })

  it('a whole number must be whole', () => {
    expect(numFlag(flag('--n', '3'), 'n', { min: 1, int: true })).to.equal(3)
    expect(() => numFlag(flag('--n', '1.5'), 'n', { min: 1, int: true })).to.throw(UsageError, 'whole number')
  })
})

describe('what the command line refuses before it reads a configuration or opens a connection', () => {
  // no environment at all: any attempt to reach a server would throw instead of returning a code
  const run = (...argv: string[]) => {
    const w = process.stdout.write
    const e = process.stderr.write
    process.stdout.write = (() => true) as never
    process.stderr.write = (() => true) as never
    return runCli(argv, {}).finally(() => {
      process.stdout.write = w
      process.stderr.write = e
    })
  }

  it('help succeeds and an unknown command exits 2', async () => {
    expect(await run('help')).to.equal(0)
    expect(await run('verify', '--help')).to.equal(0)
    for (const cmd of ['nonsense']) expect(await run(cmd), cmd).to.equal(2)
  })

  it('reset without --yes and migrate without --online or --offline exit 2', async () => {
    expect(await run('reset')).to.equal(2)
    expect(await run('migrate')).to.equal(2)
  })

  it('a flag that cannot be read exits 2: a drain with a wait that is not a number does not interrupt anything', async () => {
    for (const argv of [
      ['drain', '--wait', 'abc', '--force'],
      ['drain', '--wait', '-5'],
      ['bulk', '--only'],
      ['verify', '--only', 'nosuch'],
      ['bulk', '--only', `${MAPPINGS[0]!.collection}, nosuch`],
      ['follow', 'run', '--until-idle', 'abc'],
      ['reverse', '--until-idle', 'abc'],
      ['rollback', '--online', '--max-freeze', '-1'],
      ['verify', '--sample', '2'],
      ['verify', '--sample', 'x'],
      ['bulk', '--stop-after-batches', '0'],
      ['cutover', '--max-freeze', 'Infinity'],
    ])
      expect(await run(...argv), argv.join(' ')).to.equal(2)
  })
})

describe('flags the command line does not have, and words that do not go together', () => {
  const ok = (...argv: string[]) => checkFlags(parse(argv))

  it('every flag a command has is accepted, with --help allowed everywhere', () => {
    for (const [cmd, flags] of Object.entries(FLAGS)) {
      const sub = cmd === 'follow' ? ['run'] : []
      ok(cmd, ...sub)
      for (const f of flags) {
        if (cmd === 'migrate' && f === 'online') continue
        // these belong to the online rollback and are refused without it
        if (cmd === 'rollback' && ['sample', 'max-freeze', 'fail-at'].includes(f)) ok(cmd, '--online', `--${f}`)
        // the hold and the run job it names go together
        else if (cmd === 'cutover' && ['hold-before-flip', 'run-job'].includes(f)) ok(cmd, '--hold-before-flip', '--run-job', '7')
        else ok(cmd, ...sub, `--${f}`)
      }
      ok(cmd, ...sub, '--help')
    }
  })

  it('every flag the help text documents belongs to a command', () => {
    const documented = new Set([...HELP.matchAll(/--([a-z][a-z-]*)/g)].map((m) => m[1]!))
    const known = new Set(Object.values(FLAGS).flat())
    for (const f of documented) if (f !== 'help') expect(known.has(f), `--${f}`).to.equal(true)
  })

  it('a flag the command does not have is refused: a typo is not ignored', () => {
    expect(() => ok('migrate', '--offline', '--dryrun')).to.throw(UsageError, "--dryrun is not a flag of 'migrate'")
    expect(() => ok('bulk', '--onyl', 'x')).to.throw(UsageError, "--onyl is not a flag of 'bulk'")
    expect(() => ok('verify', '--force')).to.throw(UsageError, "--force is not a flag of 'verify'")
    expect(() => ok('status', '--yes')).to.throw(UsageError, 'it has none')
  })

  it('a flag given twice, or a word the command does not take, is refused: the last one would otherwise win', () => {
    expect(() => ok('reset', '--yes', '--force', 'false', '--force')).to.throw(UsageError, '--force is given more than once')
    expect(() => ok('bulk', '--only', 'users', '--only', 'orgs')).to.throw(UsageError, '--only is given more than once')
    expect(() => ok('reset', 'now', '--yes')).to.throw(UsageError, "'reset' does not take 'now'")
    expect(() => ok('follow', 'run', 'start')).to.throw(UsageError, "'follow' does not take 'start'")
    ok('follow', 'run', '--until-idle', '5')
  })

  it('a switch takes no value: --force false does not turn force on', () => {
    expect(() => ok('reset', '--yes', '--force', 'false')).to.throw(UsageError, '--force takes no value')
    expect(() => ok('migrate', '--offline', '--allow-writers', 'false')).to.throw(UsageError, '--allow-writers takes no value')
    expect(() => ok('reset', '--yes', 'no')).to.throw(UsageError, '--yes takes no value')
    ok('reset', '--yes', '--force')
    // every flag of every command is either a switch or listed as taking a value, and each kind parses as such
    for (const [cmd, flags] of Object.entries(FLAGS))
      for (const k of flags) {
        if (k === 'hold-before-flip') expect(() => ok(cmd, '--run-job', '7', `--${k}`, 'x')).to.throw(UsageError, 'takes no value')
        else if (VALUE_FLAGS.has(k)) expect(() => ok(cmd, `--${k}`, 'x'), `${cmd} --${k} x`).to.not.throw(/takes no value/)
        else expect(() => ok(cmd, `--${k}`, 'x'), `${cmd} --${k} x`).to.throw(UsageError, 'takes no value')
      }
  })

  it('follow wants start or run, and migrate one mode, and an incremental verify has no collection scope', () => {
    for (const bad of [['follow'], ['follow', 'stop']]) expect(() => ok(...bad), bad.join(' ')).to.throw(UsageError, 'follow needs')
    expect(() => ok('migrate', '--offline', '--online')).to.throw(UsageError, 'not both')
    expect(() => ok('verify', '--incremental', '--only', 'users')).to.throw(UsageError, 'no collection scope')
    ok('follow', 'start')
    ok('verify', '--incremental', '--sample', '0.1')
  })

  it('the two ways to roll back do not mix: --online follows the log, --reverse is the offline copy, and the online flags need --online', () => {
    expect(() => ok('rollback', '--online', '--reverse')).to.throw(UsageError, '--reverse')
    expect(() => ok('rollback', '--sample', '0.1')).to.throw(UsageError, '`rollback --online`')
    expect(() => ok('rollback', '--max-freeze', '5')).to.throw(UsageError, '`rollback --online`')
    ok('rollback', '--online', '--sample', '0.1', '--max-freeze', '5')
    ok('rollback', '--reverse')
  })

  it('a held cut-over names its run job, and only a held one does', () => {
    expect(() => ok('cutover', '--hold-before-flip')).to.throw(UsageError, '--hold-before-flip and --run-job go together')
    expect(() => ok('cutover', '--run-job', '7')).to.throw(UsageError, '--hold-before-flip and --run-job go together')
    ok('cutover', '--hold-before-flip', '--run-job', '7', '--max-freeze', '60')
  })

  it('a cut-over exits 0 flipped, 75 to start again, 2 for a protocol error on its input, 1 otherwise', () => {
    const r = (x: Partial<CutoverReport>): CutoverReport => ({ ok: false, stage: 'hold', message: '', steps: [], ...x })
    expect(cutoverExit(r({ ok: true }))).to.equal(0)
    expect(cutoverExit(r({ aborted: true, resumable: true }))).to.equal(75)
    expect(cutoverExit(r({ aborted: true, badInput: true }))).to.equal(2)
    expect(cutoverExit(r({ aborted: true }))).to.equal(1)
  })

  it('--help as the first word is help', async () => {
    const w = process.stdout.write
    process.stdout.write = (() => true) as never
    try {
      expect(await runCli(['--help'], {})).to.equal(0)
    } finally {
      process.stdout.write = w
    }
  })

  it('each of them exits 2 from the command line before anything is read', async () => {
    const w = process.stdout.write
    const e = process.stderr.write
    process.stdout.write = (() => true) as never
    process.stderr.write = (() => true) as never
    try {
      for (const argv of [
        ['migrate', '--offline', '--dryrun'],
        ['bulk', '--onyl', 'x'],
        ['verify', '--force'],
        ['follow'],
        ['rollback', '--reversee'],
        ['rollback', '--online', '--reverse'],
        ['rollback', '--sample', '0.5'],
        ['reverse', '--force'],
        ['migrate', '--offline', '--online'],
        ['verify', '--incremental', '--only', 'users'],
        ['cutover', '--hold-before-flip'],
        ['cutover', '--run-job', '7'],
        ['cutover', '--hold-before-flip', '--run-job', '0'],
        ['cutover', '--hold-before-flip', '--run-job', '1.5'],
        ['cutover', '--hold-before-flip', '--run-job', 'abc'],
        // past 2^31-1 ms a Node timer fires at once: a budget that large would be no budget
        ['cutover', '--max-freeze', '2147484'],
        ['rollback', '--online', '--max-freeze', '2147484'],
        ['cutover', '--grace', '2147484'],
      ])
        expect(await runCli(argv, {}), argv.join(' ')).to.equal(2)
    } finally {
      process.stdout.write = w
      process.stderr.write = e
    }
  })
})

describe('standard output carries only the report', () => {
  // the reports are JSON on stdout; a log line there (a pool warning, say) would make it unparseable
  it('log lines written while a command runs go to stderr', async () => {
    const out: string[] = []
    const err: string[] = []
    const w = process.stdout.write
    const e = process.stderr.write
    process.stdout.write = ((s: unknown) => (out.push(String(s)), true)) as never
    process.stderr.write = ((s: unknown) => (err.push(String(s)), true)) as never
    try {
      expect(await runCli(['help'], {})).to.equal(0)
      Logger.getInstance({ service: 'PgPool' }).warn('pool warning from the command')
      await new Promise((r) => setTimeout(r, 50))
    } finally {
      process.stdout.write = w
      process.stderr.write = e
    }
    expect(out.join('')).to.include('commands:')
    expect(out.join('')).to.not.include('pool warning from the command')
    expect(err.join('')).to.include('pool warning from the command')
  })
})

describe('the import login warning of status', () => {
  it('says to shut the login only when it is open and no migration job of any kind runs', () => {
    expect(importLoginWarning(true, false)).to.match(/NOLOGIN/)
    expect(importLoginWarning(true, true)).to.equal(undefined)       // the graph store's copy needs the login as much as this move
    expect(importLoginWarning(false, false)).to.equal(undefined)
  })

  it('knows the same migration jobs as the database check that admits the login', () => {
    const surface = readFileSync(join(__dirname, '../../../../../db/surface.py'), 'utf8')
    const line = /^MIGRATION_JOBS = \(([^)]*)\)/m.exec(surface)
    expect(line, 'MIGRATION_JOBS in backend/db/surface.py').to.not.equal(null)
    expect([...line![1]!.matchAll(/"([a-z_]+)"/g)].map((m) => m[1])).to.deep.equal([...MIGRATION_JOB_KINDS])
  })
})
