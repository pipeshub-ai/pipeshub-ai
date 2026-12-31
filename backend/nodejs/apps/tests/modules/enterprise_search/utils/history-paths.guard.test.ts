import { expect } from 'chai'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

/**
 * Every way a stored conversation becomes model history, listed. Each one says which card options that name a
 * record its reader may see: the live follow-up passes the access its own reader check found (`historyCardAccess`,
 * after `historyForModel`), regenerate passes the turn extension the access its route's check found, and the durable
 * import, which no reader check guards, passes `NO_RECORD_OPTIONS`. A new
 * path fails here until it is added with the access it uses (`card-options-access.test.ts` tests the behaviour).
 *
 * Code a downstream build adds under src/ is scanned like any other. Its paths are listed in a `history-paths.json`
 * under a directory in SEAM_BASELINE_DIRS (separated by the path delimiter; default none):
 * `{ "paths": { file: { builder: uses } }, "toolRowTrimmers": [file] }`. Each builder call in a listed file passes
 * the reader's access as its second argument.
 */

const APPS = path.resolve(__dirname, '../../../..')
const SRC = path.join(APPS, 'src')
const rel = (file: string): string => path.relative(APPS, file).split(path.sep).join('/')

const sourceFiles = (dir: string): string[] =>
  fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) return sourceFiles(full)
    return entry.name.endsWith('.ts') && !entry.name.endsWith('.d.ts') ? [full] : []
  })

const withoutComments = (text: string): string =>
  text.replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:'"`])\/\/.*$/gm, '$1')

const read = (file: string): string => withoutComments(fs.readFileSync(path.join(APPS, file), 'utf8'))

/** Each use of `name` that is not its import or its declaration, with its call's argument text when it is called. */
const usesOf = (text: string, name: string): Array<{ called: boolean; args: string }> => {
  const out: Array<{ called: boolean; args: string }> = []
  const re = new RegExp(`(?<![\\w$])${name}(?![\\w$])`, 'g')
  for (let m = re.exec(text); m !== null; m = re.exec(text)) {
    const lineStart = text.lastIndexOf('\n', m.index) + 1
    const before = text.slice(lineStart, m.index)
    // A builder reached as a property (`utils.name(`) is a use like any other; a type (`typeof name`) builds nothing.
    if (/\btypeof\s+$/.test(before)) continue
    if (/^\s*(export\s+)?(const|function|type|interface)\s+$/.test(before)) continue
    const statement = text.slice(text.lastIndexOf(';', m.index) + 1, m.index)
    if (/\bimport\s*(type\s*)?\{[^}]*$/.test(statement)) continue
    let at = m.index + name.length
    while (/\s/.test(text[at] ?? '')) at += 1
    if (text[at] !== '(') {
      out.push({ called: false, args: '' })
      continue
    }
    let depth = 0
    let end = at
    for (; end < text.length; end += 1) {
      if (text[end] === '(') depth += 1
      else if (text[end] === ')' && --depth === 0) break
    }
    out.push({ called: true, args: text.slice(at + 1, end) })
  }
  return out
}

type Builder =
  | 'historyTurns'
  | 'sealedHistoryTurns'
  | 'checkedHistoryTurns'
  | 'formatPreviousConversations'
  | 'asHistory'
  | 'asStoredHistory'
const BUILDERS: readonly Builder[] = [
  'historyTurns',
  'sealedHistoryTurns',
  'checkedHistoryTurns',
  'formatPreviousConversations',
  'asHistory',
  'asStoredHistory',
]

/** Where model history is built, per file: the uses of each builder. */
const HISTORY_PATHS: Record<string, Partial<Record<Builder, number>>> = {
  // The builders of one message's turns (plain, sealed, as the reader check left the row), used by the whole history.
  'src/modules/enterprise_search/utils/utils.ts': { historyTurns: 1, sealedHistoryTurns: 1, checkedHistoryTurns: 1 },
  // The durable import, its ledger and its label: no reader check runs there.
  // asStoredHistory wraps asHistory with who wrote each turn; the ledger reads rows as stored, which asHistory wraps.
  'src/libs/repositories/agent-harness/history-source/mongo.ts': {
    historyTurns: 1,
    sealedHistoryTurns: 1,
    asHistory: 1,
    asStoredHistory: 1,
  },
  // PostgreSQL's ledger is mongo.ts's harnessLedgerAfter, counted there.
  'src/libs/repositories/agent-harness/history-source/pg.ts': { asStoredHistory: 1 },
  // Every follow-up (stream and not, chat and agent), after historyForModel.
  'src/modules/enterprise_search/utils/follow-up-turn.ts': { formatPreviousConversations: 1 },
  // Regenerate, with the access its route's check found.
  'src/modules/enterprise_search/services/conversation/turn/default-turn-extension.ts': { formatPreviousConversations: 1 },
  // The sender's own earlier answers a durable run is pinned with: journaled, so NO_RECORD_OPTIONS.
  'src/modules/enterprise_search/utils/own-answers.ts': { formatPreviousConversations: 1 },
}

/** The history paths and tool-row trimmers a downstream build lists for its own files (see the top of this file). */
interface DownstreamPaths {
  paths: Record<string, Partial<Record<Builder, number>>>
  toolRowTrimmers: string[]
}
const downstreamPaths = (
  dirs: string[] = (process.env.SEAM_BASELINE_DIRS ?? '').split(path.delimiter).filter(Boolean),
): DownstreamPaths => {
  const out: DownstreamPaths = { paths: {}, toolRowTrimmers: [] }
  for (const dir of dirs) {
    const file = path.resolve(APPS, dir, 'history-paths.json')
    if (!fs.existsSync(file)) continue
    const listed = JSON.parse(fs.readFileSync(file, 'utf8')) as Partial<DownstreamPaths>
    Object.assign(out.paths, listed.paths ?? {})
    out.toolRowTrimmers.push(...(listed.toolRowTrimmers ?? []))
  }
  return out
}

/** A call's arguments at its top level (commas inside brackets, braces or parentheses do not split). */
const topLevelArgs = (args: string): string[] => {
  const out: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < args.length; i += 1) {
    if ('([{'.includes(args[i]!)) depth += 1
    else if (')]}'.includes(args[i]!)) depth -= 1
    else if (args[i] === ',' && depth === 0) {
      out.push(args.slice(start, i).trim())
      start = i + 1
    }
  }
  out.push(args.slice(start).trim())
  return out
}

/** Every place a builder is given another name (`import { name as x }`, `{ name: x } =`, `export { name as x }`). */
const aliasesOf = (text: string, name: string): string[] =>
  [...text.matchAll(new RegExp(`(?<![\\w$.])${name}\\s*(?:as|:)\\s*[\\w$]+`, 'g'))].map((m) => m[0])

const found = (): Record<string, Partial<Record<Builder, number>>> => {
  const out: Record<string, Partial<Record<Builder, number>>> = {}
  for (const file of sourceFiles(SRC)) {
    const text = withoutComments(fs.readFileSync(file, 'utf8'))
    for (const name of BUILDERS) {
      const n = usesOf(text, name).length
      if (n > 0) (out[rel(file)] ??= {})[name] = n
    }
  }
  return out
}

describe('every model history path checks card options', () => {
  it('the guard sees a builder called as a property and one given another name', () => {
    const text = withoutComments(
      "import * as utils from './utils'\nimport { formatPreviousConversations as f } from './utils'\nconst { historyTurns: t } = utils\nutils.formatPreviousConversations(rows, NO_RECORD_OPTIONS)\n",
    )
    expect(usesOf(text, 'formatPreviousConversations')).to.deep.equal([{ called: true, args: 'rows, NO_RECORD_OPTIONS' }])
    expect(aliasesOf(text, 'formatPreviousConversations')).to.have.length(1)
    expect(aliasesOf(text, 'historyTurns')).to.have.length(1)
  })

  it('no file gives a builder another name, so every call is seen by its own name', () => {
    for (const file of sourceFiles(SRC)) {
      const text = withoutComments(fs.readFileSync(file, 'utf8'))
      for (const name of BUILDERS) expect(aliasesOf(text, name), `${rel(file)}: ${name} renamed`).to.deep.equal([])
    }
  })

  it('reads the paths a downstream build lists, from the directories it names', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'history-paths-'))
    try {
      fs.writeFileSync(
        path.join(dir, 'history-paths.json'),
        JSON.stringify({ paths: { 'src/x/a.ts': { formatPreviousConversations: 1 } }, toolRowTrimmers: ['src/x/b.ts'] }),
      )
      expect(downstreamPaths([dir])).to.deep.equal({
        paths: { 'src/x/a.ts': { formatPreviousConversations: 1 } },
        toolRowTrimmers: ['src/x/b.ts'],
      })
      expect(downstreamPaths([])).to.deep.equal({ paths: {}, toolRowTrimmers: [] })
      expect(downstreamPaths([path.join(dir, 'missing')])).to.deep.equal({ paths: {}, toolRowTrimmers: [] })
    } finally {
      fs.rmSync(dir, { recursive: true, force: true })
    }
    expect(topLevelArgs('rows.map((m) => f(m, 1)), access, (msg) => ({ a: [1, 2] })')).to.deep.equal([
      'rows.map((m) => f(m, 1))',
      'access',
      '(msg) => ({ a: [1, 2] })',
    ])
  })

  it('the paths that build model history are exactly the listed ones', () => {
    expect(found(), 'a history path was added or removed: list it in HISTORY_PATHS with the access it uses').to.deep.equal({
      ...HISTORY_PATHS,
      ...downstreamPaths().paths,
    })
  })

  it("a downstream build's listed builder calls pass the reader's access", () => {
    for (const [file, uses] of Object.entries(downstreamPaths().paths)) {
      const text = read(file)
      for (const name of Object.keys(uses) as Builder[])
        for (const use of usesOf(text, name))
          expect(topLevelArgs(use.args)[1], `${file}: ${name} without its reader's access`).to.match(
            /^(access|NO_RECORD_OPTIONS|historyCardAccess\(\w+\))$/,
          )
    }
  })

  it('a builder called without the access shows no option that names a record; the inner steps take it with no default', () => {
    const utils = read('src/modules/enterprise_search/utils/utils.ts')
    expect(utils).to.match(/export const historyTurns = \(\s*msg: IMessage,\s*access: CardOptionAccess = NO_RECORD_OPTIONS,/)
    expect(utils).to.match(
      /export const formatPreviousConversations = \(\s*messages: IMessage\[\],\s*access: CardOptionAccess = NO_RECORD_OPTIONS,\s*annotate\?: PreviousTurnAnnotator,?\s*\)/,
    )
    expect(utils).to.match(/export const sealedHistoryTurns = \(\s*msg: IMessage,\s*access: CardOptionAccess = NO_RECORD_OPTIONS,/)
    expect(utils).to.match(/const checkedHistoryTurns = \([^)]*?\baccess: CardOptionAccess,/)
    expect(utils).to.match(/const historyTurn = \(\s*msg: IMessage,\s*parts: IMessagePart\[\] \| undefined,\s*access: CardOptionAccess,/)
  })

  it('every tool row a history turn carries goes through the card check', () => {
    const utils = read('src/modules/enterprise_search/utils/utils.ts')
    const turn = utils.slice(utils.indexOf('const historyTurn = ('), utils.indexOf('export const historyTurns = ('))
    expect(turn).to.match(/readableHistoryToolResults\(\s*withSavedCard\(toolResultsFromParts\(parts\), askResults\),\s*access,\s*\)/)
    expect(turn.match(/tool_results/g) ?? [], 'tool_results set from anything but the checked rows').to.have.length(1)
    expect(turn).to.match(/tool_results: toolResults/)
  })

  it('nothing outside the builders makes model tool rows from stored cards', () => {
    const makers = sourceFiles(SRC)
      .filter((file) => /\btool_results\b/.test(withoutComments(fs.readFileSync(file, 'utf8'))))
      .map(rel)
      .sort()
    // earlier-turns.ts only drops rows from turns the builders made (a chat others read keeps the card answers alone).
    // run-history.ts only strips them from a redacted turn of a run's history.
    expect(makers).to.deep.equal(
      [
        'src/libs/utils/card-options-access.ts',
        'src/modules/agent-harness/domain/run-history.ts',
        'src/modules/enterprise_search/utils/earlier-turns.ts',
        'src/modules/enterprise_search/utils/utils.ts',
        ...downstreamPaths().toolRowTrimmers,
      ].sort(),
    )
    expect(read('src/modules/enterprise_search/utils/earlier-turns.ts')).to.not.match(/\btoolResult\b|\btools\b\s*[:?.]/)
    const runHistory = read('src/modules/agent-harness/domain/run-history.ts')
    expect(runHistory.match(/\btool_results\b/g) ?? [], 'run-history.ts names tool_results other than to strip them').to.have.length(2)
    expect(runHistory).to.include("'tool_results' in turn")
    expect(runHistory).to.match(/tool_results: _\w+,/)
    const utils = read('src/modules/enterprise_search/utils/utils.ts')
    for (const helper of ['toolResultsFromParts', 'askToolResults', 'historyTurn', 'withSavedCard'])
      expect(utils, `${helper} is exported`).to.not.match(new RegExp(`export (const|function) ${helper}\\b`))
  })

  it('the live routes pass the access their reader check found; the durable import passes none', () => {
    for (const [file, uses] of Object.entries(HISTORY_PATHS)) {
      const text = read(file)
      if (uses.formatPreviousConversations !== undefined) {
        // Regenerate's builder is given the access as an argument; the route that calls it is checked below.
        // The sender's own answers a durable run is pinned with are journaled, as the import is: they pass none.
        const access = file.endsWith('default-turn-extension.ts')
          ? /,\s*access,?\s*$/
          : file.endsWith('own-answers.ts')
            ? /,\s*NO_RECORD_OPTIONS,?\s*$/
            : /,\s*historyCardAccess\(\w+\),?\s*$/
        for (const use of usesOf(text, 'formatPreviousConversations'))
          expect(use.args, `${file}: formatPreviousConversations without its reader's access`).to.match(access)
      }
      if (file.includes('/history-source/')) {
        for (const name of ['historyTurns', 'sealedHistoryTurns'])
          for (const use of usesOf(text, name)) {
            const access = topLevelArgs(use.args)[1]
            expect(access, `${file}: ${name} without NO_RECORD_OPTIONS`).to.match(/^(NO_RECORD_OPTIONS|access)$/)
            // A caller may pass another access only by naming it: left out, the import reads none.
            if (access === 'access')
              expect(text, `${file}: ${name}'s access does not default to none`).to.match(
                /\baccess: CardOptionAccess = NO_RECORD_OPTIONS\b/,
              )
          }
      }
    }
    const regen = usesOf(read('src/modules/enterprise_search/controller/es_controller.ts'), 'regenerationContext')
    expect(regen.length, 'regenerate builds its history once').to.equal(1)
    expect(regen[0]!.args).to.match(/\baccess: historyCardAccess\((\w+)\)/)
    for (const use of usesOf(read('src/modules/enterprise_search/utils/utils.ts'), 'historyTurns'))
      expect(use.args).to.match(/^\s*msg,\s*access,/)
  })

  it('a history read with every stored card option only checks a card reply\'s ids and writes its neutral text', () => {
    const stores = [
      'src/libs/repositories/agent-harness/run-admission-store/mongo.ts',
      'src/libs/repositories/agent-harness/run-admission-store/pg.ts',
    ]
    const users = sourceFiles(SRC)
      .filter((file) => /\bSTORED_CARD_OPTIONS\b/.test(withoutComments(fs.readFileSync(file, 'utf8'))))
      .map(rel)
      .sort()
    expect(users).to.deep.equal(['src/libs/utils/card-options-access.ts', ...stores].sort())
    for (const file of stores) {
      const text = withoutComments(read(file))
      expect(text.match(/\bSTORED_CARD_OPTIONS\b/g), file).to.have.length(2) // its import and the one read
      expect(text, file).to.match(/cardTurns = runHistoryTurns\(\s*await this\.history\.read\([\s\S]{0,200}?,\s*STORED_CARD_OPTIONS,?\s*\)/)
      const rest = text
        .replace(/let cardTurns: Array<Record<string, unknown>> \| undefined;/, '')
        .replace(/cardTurns = runHistoryTurns\(/, '')
        .replace(/withCheckedCardAnswers\(\s*input,\s*turn,\s*cardTurns \?\? \[\],/, '')
        .replace(/storedHistoryCardReply\(\s*cardTurns \?\? previousConversations,/, '')
      expect(rest, `${file}: the stored card options reach something besides the reply's check`).to.not.match(/\bcardTurns\b/)
    }
    // The helper both stores check through hands them only to the check.
    const helper = withoutComments(read('src/libs/repositories/agent-harness/run-admission-store/history-turns.ts'))
    expect(
      helper.replace(/cardTurns: ReadonlyArray<Record<string, unknown>>,/, '').replace(/checkedHistoryCardAnswers\(cardTurns,/, ''),
      'history-turns.ts: the stored card options reach something besides the reply\'s check',
    ).to.not.match(/\bcardTurns\b/)
  })

  it('a live route formats only history its own reader check ran over, with that check\'s access', () => {
    for (const [file, builder] of [
      ['src/modules/enterprise_search/controller/es_controller.ts', 'regenerationContext'],
      ['src/modules/enterprise_search/utils/follow-up-turn.ts', 'formatPreviousConversations'],
    ] as const) {
      const text = read(file)
      for (const call of usesOf(text, builder)) {
        const memo = /historyCardAccess\((\w+)\)/.exec(call.args)?.[1]
        expect(memo, file).to.be.a('string')
        expect(text, `${file}: ${String(memo)} is not the memo a historyForModel check filled`).to.match(
          // The memo is the check's `known`: any argument of the call, the chat it reads (`chatOf`) may follow it.
          new RegExp(`historyForModel\\([^;]{0,400}?\\b${String(memo)}\\b\\s*[,)]`),
        )
      }
    }
    // The follow-up's memo is the one its sender's history check fills.
    expect(read('src/modules/enterprise_search/utils/follow-up-turn.ts')).to.match(
      /const known = newReadable\(\);[\s\S]{0,1200}?historyForSender\(deps, turn, rows, \{ known \}\)/,
    )
  })
})
