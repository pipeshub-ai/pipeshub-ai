import { expect } from 'chai'
import {
  KB_DIRECT_DOWNLOAD_ENV,
  kbDirectDownloadEnabled,
} from '../../../../src/modules/knowledge_base/utils/direct-download-switch'

describe('KB_DIRECT_DOWNLOAD_ENABLED switch', () => {
  it('is off unless the operator turns it on', () => {
    expect(KB_DIRECT_DOWNLOAD_ENV).to.equal('KB_DIRECT_DOWNLOAD_ENABLED')
    expect(kbDirectDownloadEnabled({})).to.equal(false)
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: '' })).to.equal(false)
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: 'false' })).to.equal(false)
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: ' TRUE ' })).to.equal(true)
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: '1' })).to.equal(true)
  })

  it('reads any other value as off and never throws, on the hardened profile too', () => {
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: 'enabled' })).to.equal(false)
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: 'yes', PIPESHUB_HARDENED: 'true' })).to.equal(true)
    expect(kbDirectDownloadEnabled({ KB_DIRECT_DOWNLOAD_ENABLED: 'maybe', PIPESHUB_HARDENED: 'true' })).to.equal(false)
  })
})
