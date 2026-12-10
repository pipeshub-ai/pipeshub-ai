import 'reflect-metadata'
import { expect } from 'chai'
import { enterpriseSearchRecordsByPersonSchema } from '../../../../src/modules/enterprise_search/validators/es_validators'
import { PERSON_ROLES } from '../../../../src/libs/validators/person-roles'

const parse = (roles?: unknown) =>
  enterpriseSearchRecordsByPersonSchema.safeParse({ body: { person: 'me', ...(roles === undefined ? {} : { roles }) } })

describe('enterpriseSearchRecordsByPersonSchema roles', () => {
  it('takes every registered role', () => {
    expect(parse([...PERSON_ROLES]).success).to.equal(true)
  })

  it('takes no roles, or an empty list, as every role', () => {
    expect(parse().success).to.equal(true)
    expect(parse([]).success).to.equal(true)
  })

  it('refuses a role the registry does not list', () => {
    expect(parse(['author', 'pilot']).success).to.equal(false)
  })

  it('reads a role the way the query service does: trimmed and lower-cased', () => {
    const result = parse(['Author', ' author ', 'SHARED_WITH'])
    expect(result.success).to.equal(true)
    if (result.success) expect(result.data.body.roles).to.deep.equal(['author', 'author', 'shared_with'])
  })

  it('takes 20 roles and refuses 21', () => {
    expect(parse(Array(20).fill('author')).success).to.equal(true)
    expect(parse(Array(21).fill('author')).success).to.equal(false)
  })
})
