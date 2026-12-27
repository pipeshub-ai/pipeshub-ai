import 'reflect-metadata'
import { expect } from 'chai'
import mongoose from 'mongoose'
import { Project } from '../../../../src/modules/projects/schema/project.schema'
import { validationErrorOf } from '../../../helpers/validation-error'

const oid = () => new mongoose.Types.ObjectId()
const base = () => ({ orgId: oid(), userId: oid(), name: 'p' })

describe('project schema: display mirror of the knowledge scope', () => {
  const project = (node: Record<string, unknown>) =>
    new Project({
      orgId: new mongoose.Types.ObjectId(),
      userId: new mongoose.Types.ObjectId(),
      name: 'Scoped',
      appliedFilters: { records: [node] },
    })

  it('stores an entry whose connector name is not known', async () => {
    const doc = project({ id: 'folder-1', name: 'A', nodeType: 'folder', connector: '' })
    expect(await validationErrorOf(doc)).to.equal(undefined)
    expect(doc.appliedFilters?.records?.[0]?.connector).to.equal('')
  })

  it('still requires a name and a node type', async () => {
    const error = await validationErrorOf(project({ id: 'folder-1', name: '', nodeType: '', connector: 'KB' }))
    expect(Object.keys(error?.errors ?? {})).to.have.members([
      'appliedFilters.records.0.name',
      'appliedFilters.records.0.nodeType',
    ])
  })
})

describe('projects/schema/project.schema members', () => {
  it('keeps existing member fields under strict mode', async () => {
    const uid = oid()
    const doc = new Project({ ...base(), members: [{ principalType: 'user', principalId: uid, role: 'editor', addedBy: oid() }] })
    expect(await validationErrorOf(doc)).to.equal(undefined)
    expect(doc.toObject().members[0]).to.include.keys('principalType', 'principalId', 'role')
  })
})

describe('project schema: access version', () => {
  it('counts the access version up in the save that changes the project', () => {
    const project = Project.hydrate({ _id: oid(), ...base(), aclVersion: 2 })
    project.$inc('aclVersion')
    expect(project.isModified('aclVersion')).to.equal(true)
    expect(project.get('aclVersion')).to.equal(3)
  })
})
