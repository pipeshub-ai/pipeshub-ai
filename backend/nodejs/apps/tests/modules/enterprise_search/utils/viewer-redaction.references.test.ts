import { expect } from 'chai'
import { othersReferencesFor, referenceIdsOf } from '../../../../src/modules/enterprise_search/utils/viewer-redaction'

describe("viewer-redaction: another person's references", () => {
  const byRecord = { name: 'Plan', recordId: 'rec-open' }
  const byMetadata = { name: 'Budget', id: '10017', metadata: { recordId: 'rec-closed' } }
  // `id` is the source's own id (an issue, a page): that it equals a record's id says nothing about that record.
  const bySourceId = { name: 'Issue', id: 'rec-open' }

  it('only the record a reference names is asked about and decides it, never the id its source gave it', () => {
    const references = [byRecord, byMetadata, bySourceId, null]
    expect(referenceIdsOf(references)).to.deep.equal(['rec-open', 'rec-closed'])
    const shown = othersReferencesFor(references, (id) => id === 'rec-open')
    expect(shown[0]).to.equal(byRecord)
    for (const hidden of [shown[1], shown[2]]) expect(hidden).to.include({ redacted: true, name: 'Restricted source' })
  })
})
