import 'reflect-metadata'
import { generateKeyPairSync } from 'crypto'
import { expect } from 'chai'
import {
  azureSettingsForService,
  decodeStoredStorageSettings,
  restoreStorageSecretPlaceholders,
  storageSettingsForAdmin,
} from '../../../../src/modules/configuration_manager/utils/storageSettings'
import { storageValidationSchema } from '../../../../src/modules/configuration_manager/validator/validators'
import { CONFIG_SECRET_PLACEHOLDER } from '../../../../src/modules/configuration_manager/utils/maskConfigSecrets'

const plain = (text: string): string => text
const { privateKey } = generateKeyPairSync('rsa', {
  modulusLength: 2048,
  privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
  publicKeyEncoding: { type: 'spki', format: 'pem' },
})
const KEY = JSON.stringify({ type: 'service_account', client_email: 'a@b.c', private_key: privateKey })

const valid = (body: object): boolean => storageValidationSchema.safeParse({ body }).success

describe('cloud identity storage settings', () => {
  it('reads Azure settings saved before there was a choice exactly as before', () => {
    const saved = {
      endpointProtocol: 'https',
      accountName: 'acct',
      accountKey: 'key',
      endpointSuffix: 'core.windows.net',
      containerName: 'files',
    }

    const stored = decodeStoredStorageSettings({ storageType: 'azureBlob', azureBlob: JSON.stringify(saved) }, plain)

    expect(stored?.storageType).to.equal('azureBlob')
    const forService = azureSettingsForService((stored as Extract<typeof stored, { storageType: 'azureBlob' }>)!.azureBlob)
    expect(forService).to.not.have.property('authMethod')
    expect(forService).to.include(saved)
    expect(storageSettingsForAdmin(stored!)).to.not.have.property('azureAuthMethod')
  })

  it('gives the service the identity choice and the admin its name', () => {
    const saved = { authMethod: 'identity', accountName: 'acct', containerName: 'files', endpointProtocol: 'https', endpointSuffix: 'core.windows.net' }

    const stored = decodeStoredStorageSettings({ storageType: 'azureBlob', azureBlob: JSON.stringify(saved) }, plain)!

    expect(azureSettingsForService((stored as Extract<typeof stored, { storageType: 'azureBlob' }>).azureBlob)).to.include({ authMethod: 'identity' })
    expect(storageSettingsForAdmin(stored)).to.include({ azureAuthMethod: 'identity' }).and.not.have.property('accountKey')
  })

  it('never shows a stored Google key, and keeps it only for its own bucket', async () => {
    const stored = decodeStoredStorageSettings(
      { storageType: 'gcs', gcs: JSON.stringify({ bucketName: 'files', authMethod: 'serviceAccountKey', serviceAccountKey: KEY }) },
      plain,
    )!

    expect(storageSettingsForAdmin(stored)).to.include({ gcsServiceAccountKey: CONFIG_SECRET_PLACEHOLDER })
    const restore = (bucket: string) =>
      restoreStorageSecretPlaceholders(
        { storageType: 'gcs', gcsBucketName: bucket, gcsServiceAccountKey: CONFIG_SECRET_PLACEHOLDER },
        async () => ({ raw: 'raw', settings: stored }),
      )
    expect((await restore('files')).config.gcsServiceAccountKey).to.equal(KEY)
    await restore('elsewhere').then(() => expect.fail(), (error: Error) => expect(error.message).to.include('No service account key'))
  })

  const azure = { storageType: 'azureBlob', accountName: 'acct', containerName: 'files' }
  const gcs = { storageType: 'gcs', gcsBucketName: 'my-bucket' }

  for (const [name, body, accepted] of [
    ['Azure with a managed identity', { ...azure, azureAuthMethod: 'identity' }, true],
    ['Azure with a key', { ...azure, accountKey: 'k' }, true],
    ['Azure with neither', azure, false],
    ['Azure with an identity and a key', { ...azure, azureAuthMethod: 'identity', accountKey: 'k' }, false],
    ['Azure identity toward another host', { ...azure, azureAuthMethod: 'identity', endpointSuffix: 'attacker.example' }, false],
    ['Azure identity over http', { ...azure, azureAuthMethod: 'identity', endpointProtocol: 'http' }, false],
    ['GCS with application default credentials', { ...gcs, gcsAuthMethod: 'applicationDefault' }, true],
    ['GCS with a key', { ...gcs, gcsAuthMethod: 'serviceAccountKey', gcsServiceAccountKey: KEY }, true],
    ['GCS with no method', gcs, false],
    ['GCS asking for a key and giving none', { ...gcs, gcsAuthMethod: 'serviceAccountKey' }, false],
    ['GCS with a bad key', { ...gcs, gcsAuthMethod: 'serviceAccountKey', gcsServiceAccountKey: '{}' }, false],
    ['GCS with an identity and a key', { ...gcs, gcsAuthMethod: 'applicationDefault', gcsServiceAccountKey: KEY }, false],
  ] as const) {
    it(`${accepted ? 'accepts' : 'refuses'} ${name}`, () => {
      expect(valid(body)).to.equal(accepted)
    })
  }
})
