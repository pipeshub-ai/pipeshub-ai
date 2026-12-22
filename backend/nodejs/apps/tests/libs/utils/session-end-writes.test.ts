import 'reflect-metadata'
import { expect } from 'chai'
import fs from 'fs'
import path from 'path'

// The Python services learn that a session ended from the hooks on the activity, user and organisation models and from
// the PostgreSQL repositories. A write that goes round the model (bulkWrite, the raw collection) would end a session
// here without telling them, so no source file may make one. The check reads source text: it finds such a call on the
// models by their names (Users, Org, UserActivities), whatever the call writes; a write through another name for the
// model (an alias, mongoose.model(...), an injected model) is not seen here and is for review to catch.

const SRC = path.resolve(__dirname, '../../../src')

function sources(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) return sources(full)
    return entry.name.endsWith('.ts') ? [full] : []
  })
}

describe('writes that end a session all go through the models the Python services are told by', () => {
  it('no source file writes user, organisation or activity rows with bulkWrite or the raw collection', () => {
    const offending: string[] = []
    const around =
      /\b(Users|Org|UserActivities)\.(bulkWrite|collection\.(updateOne|updateMany|replaceOne|insertOne|insertMany|deleteOne|deleteMany|findOneAndUpdate|findOneAndReplace|bulkWrite))\b/
    for (const file of sources(SRC)) {
      const lines = fs.readFileSync(file, 'utf8').split('\n')
      lines.forEach((line, i) => {
        // Any such write, not only one whose update names the removal flag on a nearby line: a multi-line operations
        // array can set it far from the call.
        // A write reviewed as never ending a session says so on the line above: `// session-end-writes: <why>`.
        const reviewed = /\/\/ session-end-writes: \S/.test(lines[i - 1] ?? '')
        if (around.test(line) && !reviewed && !line.trim().startsWith('//') && !line.trim().startsWith('*')) {
          offending.push(`${path.relative(SRC, file)}:${i + 1}: ${line.trim()}`)
        }
      })
    }
    expect(offending, offending.join('\n')).to.deep.equal([])
  })

  it('the models and repositories that end sessions carry the hooks', () => {
    const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8')
    expect(read('modules/auth/schema/userActivities.schema.ts')).to.contain('markSessionEndingActivities')
    expect(read('libs/repositories/activity/pg.ts')).to.contain('markSessionEndingActivities')
    expect(read('libs/repositories/user/pg.ts')).to.contain('markMembershipsEnded')
    expect(read('libs/repositories/org/pg.ts')).to.contain('markOrgSessionsEnded')
    expect(read('modules/user_management/schema/users.schema.ts')).to.contain('attachMembershipEndHooks')
    expect(read('modules/user_management/schema/org.schema.ts')).to.contain('attachOrgRemovalHooks')
  })
})
