import 'reflect-metadata'
import { expect } from 'chai'
import {
  CHAT_REPOSITORIES,
  CHATS_NOT_SHADOWED,
  chatsSplitAcrossStores,
  defaultConversationEdition,
} from '../../../../../src/modules/enterprise_search/services/conversation/conversation-edition'

// Chats read and write through the repositories: the default edition starts on MongoDB and on PostgreSQL. It refuses
// shadow, whose chat reads are not compared yet, and a PostgreSQL store that keeps a chat repository on MongoDB.
describe('the default conversation edition and the document store', () => {
  const saved = { store: process.env.DOC_STORE, mongoRepos: process.env.DOC_STORE_MONGO_REPOS }
  const bind = () => defaultConversationEdition.bind({} as never, {} as never, {} as never)

  afterEach(() => {
    for (const [name, value] of [['DOC_STORE', saved.store], ['DOC_STORE_MONGO_REPOS', saved.mongoRepos]] as const) {
      if (value === undefined) delete process.env[name]
      else process.env[name] = value
    }
  })

  for (const store of [undefined, 'mongo', '', 'postgres', ' Postgres ']) {
    it(`starts with DOC_STORE=${JSON.stringify(store)}, and binds nothing`, () => {
      delete process.env.DOC_STORE_MONGO_REPOS
      if (store === undefined) delete process.env.DOC_STORE
      else process.env.DOC_STORE = store
      expect(bind()).to.equal(undefined)
    })
  }

  it('starts on PostgreSQL when DOC_STORE_MONGO_REPOS keeps only repositories chats do not write', () => {
    process.env.DOC_STORE = 'postgres'
    process.env.DOC_STORE_MONGO_REPOS = 'mail-log, *'
    expect(bind()).to.equal(undefined)
  })

  it('refuses DOC_STORE=shadow: chat reads are not compared yet', () => {
    delete process.env.DOC_STORE_MONGO_REPOS
    process.env.DOC_STORE = 'shadow'
    expect(bind).to.throw(Error, CHATS_NOT_SHADOWED)
  })

  for (const name of CHAT_REPOSITORIES) {
    it(`refuses PostgreSQL when DOC_STORE_MONGO_REPOS keeps ${name} on MongoDB`, () => {
      process.env.DOC_STORE = 'postgres'
      process.env.DOC_STORE_MONGO_REPOS = `mail-log,${name}`
      expect(bind).to.throw(Error, chatsSplitAcrossStores([name]))
    })
  }

  it('names every chat repository it keeps on MongoDB, and the fix', () => {
    process.env.DOC_STORE = 'postgres'
    process.env.DOC_STORE_MONGO_REPOS = 'user,conversation'
    expect(bind).to.throw(
      Error,
      'DOC_STORE=postgres keeps chats on PostgreSQL, but DOC_STORE_MONGO_REPOS keeps conversation, user on MongoDB: ' +
        'a chat would then write to two stores that do not commit together. Remove them from DOC_STORE_MONGO_REPOS.',
    )
  })

  it('the chat repositories are the ones a chat writes with the conversation', () => {
    expect([...CHAT_REPOSITORIES]).to.deep.equal(['conversation', 'project', 'notification', 'outbox', 'user'])
  })

  it('says it in words an operator can act on', () => {
    expect(CHATS_NOT_SHADOWED).to.equal(
      'Chats do not run with DOC_STORE=shadow in this version: chat reads are not compared yet. ' +
        'Set DOC_STORE=mongo or DOC_STORE=postgres. ' +
        'See "Document store on PostgreSQL" in deployment/docker-compose/postgres/README.md.',
    )
  })
})
