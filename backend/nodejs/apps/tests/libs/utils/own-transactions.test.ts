import 'reflect-metadata'
import { expect } from 'chai'
import fs from 'node:fs'
import path from 'node:path'

// The records for the Python services that a write makes inside a transaction wait for its commit (`transaction-follow-up.ts`),
// and only the unit of work, or code that calls `commitAndFollowUp`, runs them. Code that opens its own transaction and writes
// users, organisations or sign-out activities without doing that leaves no record for the Python services. Every file that
// opens a transaction itself is listed here with why it is safe; a new one fails this test until it is.

const SRC = path.join(__dirname, '../../../src')
const OPENS = /\.startTransaction\(|\bstartSession\(|\.withTransaction\(/

const ALLOWED: Record<string, string> = {
  'libs/repositories/mongo.ts': 'the unit of work: runs the queue after the commit',
  'libs/repositories/agent-harness/audit-linking/mongo.ts': 'agent-harness audit rows only',
  'libs/repositories/agent-harness/run-admission-store/mongo.ts': 'agent-harness run rows only',
  'libs/repositories/agent-harness/durable-transaction/mongo.ts': 'the durable unit of work: runs the queue after the commit',
  'libs/repositories/agent-harness/audit/mongo.ts': 'agent-harness audit rows only',
  'libs/repositories/control-plane/control-plane-transaction/mongo.ts': 'control-plane rows only',
  'modules/enterprise_search/controller/es_controller.ts': 'conversation rows only',
  'modules/enterprise_search/services/conversation/sharing/conversation-sharing.ts': 'conversation rows only',
  'modules/enterprise_search/services/conversation/turn/fenced-write.ts': 'conversation rows only',
  'modules/enterprise_search/services/conversation/turn/turn-run.ts': 'conversation rows only',
}

// Code under an extension directory that mirrors this tree is checked by its own test next to its sources.
const IN_EXTENSION_DIR = /(^|\/)e{2}\//

function* walk(dir: string): Generator<string> {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name)
    if (e.isDirectory()) yield* walk(p)
    else if (e.name.endsWith('.ts')) yield p
  }
}

describe('code that opens its own document-store transaction', () => {
  const found = [...walk(SRC)]
    .map((f) => ({ rel: path.relative(SRC, f).split(path.sep).join('/'), text: fs.readFileSync(f, 'utf8') }))
    .filter(({ rel }) => !IN_EXTENSION_DIR.test(rel))
    .filter(({ text }) => OPENS.test(text.replace(/^\s*(\/\/|\*|\/\*).*$/gm, '')))

  it('is only code that is listed here, with its reason', () => {
    const unlisted = found.map((f) => f.rel).filter((rel) => !(rel in ALLOWED))
    expect(unlisted, 'opens a transaction of its own: run the follow-up queue after its commit, then list it').to.deep.equal([])
  })
})
