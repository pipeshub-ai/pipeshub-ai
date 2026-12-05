import 'reflect-metadata'
import { expect } from 'chai'
import sinon from 'sinon'
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils'
import { unreachableLimitIdsVia } from '../../../../src/modules/oauth_provider/utils/knowledge-limit-reach'
import { ServiceUnavailableError } from '../../../../src/libs/errors/http.errors'

const APP = '3f1c2a4e-9b7d-4c1a-8e2f-5a6b7c8d9e0f'
const GROUP = '46b0644b-4dfd-4c5c-9fc3-2fde10ca1f8f'
const RECORD = 'b7354e2e-bd50-4498-9753-8417f6fd2ec3'

describe('unreachableLimitIdsVia', () => {
  let execute: sinon.SinonStub
  const mint = sinon.stub().returns('browse-token')
  const find = unreachableLimitIdsVia('http://connector:8088', mint)

  beforeEach(() => {
    execute = sinon.stub(connectorUtils, 'executeConnectorCommand')
  })
  afterEach(() => sinon.restore())

  const answer = (statusByType: Record<string, number>) =>
    execute.callsFake(async (url: string) => ({
      statusCode: statusByType[url.split('/nodes/')[1]!.split('/')[0]!],
    }))

  it('asks for each node by its type, as the account, with a browse token for it', async () => {
    answer({ app: 200, recordGroup: 200, record: 200 })

    const unreachable = await find('sa-1', 'org-1', { apps: [APP], recordGroups: [GROUP], records: [RECORD] })

    expect(unreachable).to.deep.equal([])
    expect(mint.calledWith('sa-1', 'org-1')).to.be.true
    const urls = execute.getCalls().map((c) => c.args[0] as string)
    expect(urls).to.have.members([
      `http://connector:8088/api/v1/knowledge-hub/nodes/app/${APP}?limit=1&flattened=false`,
      `http://connector:8088/api/v1/knowledge-hub/nodes/recordGroup/${GROUP}?limit=1&flattened=false`,
      `http://connector:8088/api/v1/knowledge-hub/nodes/record/${RECORD}?limit=1&flattened=false`,
    ])
    expect(execute.firstCall.args[2]).to.deep.equal({ authorization: 'Bearer browse-token' })
  })

  it('returns the ids the knowledge hub answers 404 for', async () => {
    answer({ app: 404, recordGroup: 200, record: 404 })

    const unreachable = await find('sa-1', 'org-1', { apps: [APP], recordGroups: [GROUP], records: [RECORD] })

    expect(unreachable).to.deep.equal([APP, RECORD])
  })

  it('fails rather than guessing when the knowledge hub gives no verdict', async () => {
    answer({ app: 503, recordGroup: 200, record: 200 })

    let thrown: unknown
    try {
      await find('sa-1', 'org-1', { apps: [APP], recordGroups: [GROUP], records: [RECORD] })
    } catch (error) {
      thrown = error
    }

    expect(thrown).to.be.instanceOf(ServiceUnavailableError)
  })

  it('checks a full limit in batches, so no id is skipped', async () => {
    answer({ record: 404 })
    const records = Array.from({ length: 23 }, (_, i) => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`)

    const unreachable = await find('sa-1', 'org-1', { apps: [], recordGroups: [], records })

    expect(execute.callCount).to.equal(23)
    expect(unreachable).to.deep.equal(records)
  })
})
