import 'reflect-metadata'
import { expect } from 'chai'
import { z } from 'zod'
import { Schema } from 'mongoose'
import { defaultConversationEdition } from '../../../../../src/modules/enterprise_search/services/conversation/conversation-edition'
import {
  conversationExtensions,
  useConversationExtensions,
  viewWriters,
} from '../../../../../src/modules/enterprise_search/services/conversation/conversation-extensions'
import { defaultTurnExtension } from '../../../../../src/modules/enterprise_search/services/conversation/turn/default-turn-extension'
import { RecordPermissionChatContentAccess } from '../../../../../src/modules/enterprise_search/services/conversation/sharing/chat-content-access'
import { withBodyFields } from '../../../../../src/modules/enterprise_search/validators/es_validators'
import { defaultListSelect, noSchemaExtensions } from '../../../../../src/modules/enterprise_search/schema/schema-extensions'
import { schemaExtensions } from '../../../../../src/edition-schemas'
import { mergeSpecFragment, useSpecFragment, withSpecFragments } from '../../../../../src/modules/api-docs/spec-fragments'
import { getEmailContent, useEmailTemplates } from '../../../../../src/modules/mail/utils/email-content'
import { noNotificationEmails } from '../../../../../src/modules/notification/service/notification-email.port'

describe('conversation edition defaults', () => {
  afterEach(() => useConversationExtensions(undefined))

  it('the default edition exposes no extra headers, binds nothing and mounts no routes', () => {
    expect(defaultConversationEdition.exposedHeaders).to.deep.equal([])
    expect(defaultConversationEdition.bind({} as never, {} as never, {} as never)).to.equal(undefined)
    expect(defaultConversationEdition.mountRoutes({} as never, {} as never)).to.equal(undefined)
  })

  it('the default extensions answer as a single-author conversation', async () => {
    const ext = conversationExtensions()
    expect(ext.turns).to.equal(defaultTurnExtension)
    expect(ext.content).to.be.instanceOf(RecordPermissionChatContentAccess)
    expect(ext.acl.versionBump()).to.deep.equal({})
    expect(ext.routes.requestFields('firstSend')).to.deep.equal({})
    expect(ext.routes.firstSend({} as never)).to.deep.equal([])
    // A list row stays as the default edition stores it, whatever fields this build's schema adds.
    expect(ext.lists.select({} as never)).to.equal(defaultListSelect(schemaExtensions))
    expect(ext.archives.decide({} as never, { isArchived: true } as never, 'u', 'unarchive')).to.deep.equal({ archived: true })
    expect(ext.views.displayTitle('t')).to.equal('t')
    expect(await ext.lifecycle.userDeleted('o', 'u', {} as never)).to.deep.equal({})
    // Nothing reacts to the chats a project delete took.
    expect(await ext.events.chatsDeletedWithProject({ orgId: 'o', projectId: 'p', projectName: 'P', deletedBy: 'u', chatIds: ['c'], access: { userId: 'u', members: [], visibility: 'private' } })).to.equal(undefined)
  })

  it('by default a row, and a saved failure, name who wrote or asked for it only to that person', () => {
    const rows = [
      { _id: 'q', authorUserId: 'ann', senderId: 'ann' },
      { _id: 'a', requestedBy: { toString: () => 'ann' } },
      { _id: 'old' },
    ]
    expect(viewWriters(rows, 'ann')).to.deep.equal(rows)
    expect(viewWriters(rows, 'bob')).to.deep.equal([{ _id: 'q', senderId: 'ann' }, { _id: 'a' }, { _id: 'old' }])

    const chat = { userId: 'bob', failedRunBy: 'ann', conversationErrors: [{ message: 'busy', requestedBy: 'ann' }, { message: 'slow', requestedBy: 'bob' }] }
    expect(conversationExtensions().views.viewRunFailures(chat, 'bob')).to.deep.equal({
      userId: 'bob', conversationErrors: [{ message: 'slow', requestedBy: 'bob' }],
    })
  })

  it("by default the chat's copy of a failure goes to its owner while the failure names them and says the same", () => {
    const view = (failReason: string, conversationErrors?: object[]) =>
      conversationExtensions().views.viewRunFailures({ userId: 'bob', failReason, ...(conversationErrors && { conversationErrors }) }, 'bob')
    const bobs = { message: 'slow', requestedBy: 'bob' }
    expect(view('slow', [bobs])).to.deep.equal({ userId: 'bob', failReason: 'slow', conversationErrors: [bobs] })
    // One that names no one, someone else's, and a reason no failure says.
    expect(view('slow', [{ message: 'slow' }])).to.deep.equal({ userId: 'bob', conversationErrors: [] })
    expect(view('slow', [bobs, { message: 'slow', requestedBy: 'ann' }])).to.deep.equal({ userId: 'bob', conversationErrors: [bobs] })
    expect(view('busy', [bobs])).to.deep.equal({ userId: 'bob', conversationErrors: [bobs] })
    expect(view('busy')).to.deep.equal({ userId: 'bob' })
    const stored = { userId: 'bob', failReason: 'slow', conversationErrors: [bobs] }
    expect(conversationExtensions().views.viewRunFailures(stored, 'ann')).to.deep.equal({ userId: 'bob' })
  })

  it('the default turn extension answers with the target and adds nothing to the payload', async () => {
    const target = { kind: 'chat' } as never
    expect(defaultTurnExtension.responderFor({} as never, target)).to.deep.equal({ target })
    expect(await defaultTurnExtension.prepareFirstSend({ target } as never)).to.deep.equal({ responder: { target } })
    expect(defaultTurnExtension.aiPayloadFields({} as never)).to.deep.equal({})
    expect(defaultTurnExtension.toolCardFor('anything')).to.equal(undefined)
    expect(defaultTurnExtension.queryForValidation('q')).to.equal('q')
    const titleOf = await defaultTurnExtension.titleRule({} as never)
    // Whitespace collapses to one space, then the first 100 characters.
    expect(titleOf(`a\n${'b'.repeat(120)}`)).to.equal(`a ${'b'.repeat(98)}`)
  })

  it('an override replaces only its area, and undefined restores every default', () => {
    const acl = { versionBump: () => ({ $inc: { v: 1 } }), bumpDocument: () => undefined, projectPlacement: () => ({ set: {}, unset: [] }) }
    useConversationExtensions({ acl })
    expect(conversationExtensions().acl).to.equal(acl)
    expect(conversationExtensions().turns).to.equal(defaultTurnExtension)
    useConversationExtensions(undefined)
    expect(conversationExtensions().acl.versionBump()).to.deep.equal({})
  })
})

describe('withBodyFields', () => {
  const schema = z.object({ body: z.object({ query: z.string() }) })

  it('returns the schema itself when there are no fields', () => {
    expect(withBodyFields(schema, {})).to.equal(schema)
  })

  it('adds the fields to the body and keeps stripping unknown ones', () => {
    const extended = withBodyFields(schema, { extra: z.number().optional() })
    const parsed = extended.parse({ body: { query: 'q', extra: 1, other: true } })
    expect(parsed.body).to.deep.equal({ query: 'q', extra: 1 })
  })
})

describe('mergeSpecFragment', () => {
  it('merges objects key by key, replaces other values and removes null keys', () => {
    const base = { paths: { '/a': { get: { summary: 'a' } }, '/b': {} }, tags: ['x'] }
    const merged = mergeSpecFragment(base, { paths: { '/a': { post: { summary: 'p' } }, '/b': null }, tags: ['y'] })
    expect(merged).to.deep.equal({ paths: { '/a': { get: { summary: 'a' }, post: { summary: 'p' } } }, tags: ['y'] })
    expect(base.paths).to.have.property('/b')
  })

  it('merges the top-level tag list by name, keeping the tags the fragment does not name', () => {
    const base = { tags: [{ name: 'Users', description: 'old' }, { name: 'Admin Indexing', description: 'edition' }] }
    const merged = mergeSpecFragment(base, { tags: [{ name: 'Users', description: 'new' }, { name: 'Authorization' }] })
    expect(merged.tags).to.deep.equal([
      { name: 'Users', description: 'new' },
      { name: 'Admin Indexing', description: 'edition' },
      { name: 'Authorization' },
    ])
  })

  it('ignores a registered fragment whose files do not exist', () => {
    useSpecFragment(['/nonexistent/fragment.yaml'])
    expect(withSpecFragments({ openapi: '3.0.0' })).to.deep.equal({ openapi: '3.0.0' })
  })
})

describe('extension defaults outside conversations', () => {
  it('a registered email template renders, and an unknown type still throws', () => {
    useEmailTemplates({ testOnlyTemplate: (data) => `hello ${String(data.name)}` })
    expect(getEmailContent('testOnlyTemplate', { name: 'Ada' })).to.equal('hello Ada')
    expect(() => getEmailContent('noSuchTemplate', {})).to.throw()
  })

  it('no schema extensions leave a schema unchanged', () => {
    const schema = new Schema({ a: String })
    noSchemaExtensions.chatSession(schema)
    noSchemaExtensions.chatSessionMessage(schema)
    noSchemaExtensions.project(schema)
    expect(Object.keys(schema.paths).sort()).to.deep.equal(['_id', 'a'])
  })

  it('the default email dispatcher sends nothing and never throws', async () => {
    await noNotificationEmails.dispatch({ orgId: 'o', assignedTo: 'u', emailIntent: { template: 't' } } as never)
  })
})
