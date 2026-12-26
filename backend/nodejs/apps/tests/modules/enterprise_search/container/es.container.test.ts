import 'reflect-metadata'
import { expect } from 'chai'
import { EnterpriseSearchAgentContainer } from '../../../../src/modules/enterprise_search/container/es.container'

// Imported above, not inside the test: a cold ts-node load of the container takes seconds and would count against its limit.
describe('enterprise_search/container/es.container', () => {
  it('exports the container', () => {
    expect(EnterpriseSearchAgentContainer.initialize).to.be.a('function')
  })
})
