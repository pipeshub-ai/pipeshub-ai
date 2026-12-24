import { describe, expect, it } from 'vitest';
import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';
import {
  formFromSaved,
  isStorageFormValid,
  storageConfigBody,
  storageLocationChanged,
} from '../storage-form';
import type { SavedStorage } from '../types';

const savedS3: SavedStorage = {
  providerType: 's3',
  s3Region: 'us-east-1',
  s3BucketName: 'acme-files',
  hasS3KeyPair: true,
  hasAccountKey: false,
  usesAzureConnectionString: false,
};

const savedAzure: SavedStorage = {
  providerType: 'azureBlob',
  accountName: 'acct',
  containerName: 'files',
  hasS3KeyPair: false,
  hasAccountKey: true,
  usesAzureConnectionString: false,
};

const savedLocal: SavedStorage = {
  providerType: 'local',
  mountName: 'PipesHub',
  hasS3KeyPair: false,
  hasAccountKey: false,
  usesAzureConnectionString: false,
};

describe('storage form', () => {
  it('starts every credential field blank, whatever is stored, and keeps the stored pair by default', () => {
    const form = formFromSaved(savedS3);
    expect(form.s3AccessKeyId).toBe('');
    expect(form.s3SecretAccessKey).toBe('');
    expect(form.s3Credentials).toBe('stored');
    expect(formFromSaved(savedAzure).accountKey).toBe('');
  });

  it('keeps the stored pair by sending both keys as the placeholder', () => {
    const form = formFromSaved(savedS3);
    expect(isStorageFormValid(form, savedS3)).toBe(true);
    expect(storageConfigBody(form, savedS3)).toEqual({
      storageType: 's3',
      s3AccessKeyId: CONFIG_SECRET_PLACEHOLDER,
      s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
      s3Region: 'us-east-1',
      s3BucketName: 'acme-files',
    });
  });

  it('sends a new S3 key pair as typed, trimmed', () => {
    const form = { ...formFromSaved(savedS3), s3Credentials: 'new' as const, s3AccessKeyId: ' AKIANEW ', s3SecretAccessKey: ' new-secret ' };
    expect(storageConfigBody(form, savedS3)).toEqual({
      storageType: 's3',
      s3AccessKeyId: 'AKIANEW',
      s3SecretAccessKey: 'new-secret',
      s3Region: 'us-east-1',
      s3BucketName: 'acme-files',
    });
  });

  it('asks for both keys of a new pair', () => {
    const blank = { ...formFromSaved(savedS3), s3Credentials: 'new' as const };
    expect(isStorageFormValid(blank, savedS3)).toBe(false);
    expect(isStorageFormValid({ ...blank, s3AccessKeyId: 'AKIANEW' }, savedS3)).toBe(false);
  });

  it('sends no keys for the IAM role, chosen or (with nothing stored) left blank', () => {
    const chosen = { ...formFromSaved(savedS3), s3Credentials: 'iamRole' as const };
    expect(storageConfigBody(chosen, savedS3)).toEqual({ storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'acme-files' });
    const fresh = { providerType: 's3' as const, s3Region: 'us-east-1', s3BucketName: 'b' };
    expect(isStorageFormValid(fresh, savedLocal)).toBe(true);
    expect(storageConfigBody(fresh, savedLocal)).toEqual({ storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'b' });
  });

  it('keeps the stored Azure key only for the same account', () => {
    const same = formFromSaved(savedAzure);
    expect(isStorageFormValid(same, savedAzure)).toBe(true);
    expect(storageConfigBody(same, savedAzure).accountKey).toBe(CONFIG_SECRET_PLACEHOLDER);

    const other = { ...same, accountName: 'other' };
    expect(isStorageFormValid(other, savedAzure)).toBe(false);
  });

  it('keeps no stored pair for another bucket or region: the keys are asked for again', () => {
    for (const change of [{ s3BucketName: 'other' }, { s3Region: 'eu-west-1' }]) {
      const form = { ...formFromSaved(savedS3), ...change };
      expect(isStorageFormValid(form, savedS3)).toBe(false);
      const body = storageConfigBody({ ...form, s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 's' }, savedS3);
      expect(body).toMatchObject({ s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 's' });
    }
  });

  it('sends Azure fields trimmed, the values the stored key is matched against', () => {
    const form = { ...formFromSaved(savedAzure), accountName: ' acct ', containerName: ' files ' };
    expect(isStorageFormValid(form, savedAzure)).toBe(true);
    expect(storageConfigBody(form, savedAzure)).toEqual({
      storageType: 'azureBlob',
      accountName: 'acct',
      accountKey: CONFIG_SECRET_PLACEHOLDER,
      containerName: 'files',
    });
  });

  it('keeps the stored Azure key for the same container only', () => {
    expect(isStorageFormValid(formFromSaved(savedAzure), savedAzure)).toBe(true);
    const moved = { ...formFromSaved(savedAzure), containerName: 'other' };
    expect(isStorageFormValid(moved, savedAzure)).toBe(false);
    expect(storageConfigBody({ ...moved, accountKey: 'typed-key' }, savedAzure).accountKey).toBe('typed-key');
  });

  it('keeps no stored Azure key for another endpoint suffix or protocol', () => {
    expect(isStorageFormValid({ ...formFromSaved(savedAzure), endpointSuffix: 'other.example' }, savedAzure)).toBe(false);
    expect(isStorageFormValid({ ...formFromSaved(savedAzure), endpointProtocol: 'http' }, savedAzure)).toBe(false);
  });

  it('treats a new provider, bucket, region, container or mount as a move, and a new key as not', () => {
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), providerType: 'local' })).toBe(true);
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), s3BucketName: 'other' })).toBe(true);
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), s3Region: 'eu-west-1' })).toBe(true);
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), s3Credentials: 'new', s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 'x' })).toBe(false);
    expect(storageLocationChanged(savedAzure, { ...formFromSaved(savedAzure), containerName: 'other' })).toBe(true);
    expect(storageLocationChanged(savedLocal, { ...formFromSaved(savedLocal), mountName: '' })).toBe(false);
    expect(storageLocationChanged(savedLocal, { ...formFromSaved(savedLocal), mountName: 'uploads' })).toBe(true);
    expect(storageLocationChanged(null, { providerType: 's3' })).toBe(false);
  });
});

describe('keyless storage sign-in', () => {
  const savedGcs: SavedStorage = {
    providerType: 'gcs',
    gcsBucketName: 'acme-files',
    gcsAuth: 'serviceAccountKey',
    hasGcsKey: true,
    hasS3KeyPair: false,
    hasAccountKey: false,
    usesAzureConnectionString: false,
  };

  it('saves an Azure identity without any key, even one typed before switching', () => {
    const form = {
      providerType: 'azureBlob' as const,
      azureAuth: 'identity' as const,
      accountName: 'acct',
      accountKey: 'typed',
      containerName: 'files',
    };
    expect(isStorageFormValid({ ...form, accountKey: '' }, null)).toBe(true);
    const body = storageConfigBody(form, null);
    expect(body.azureAuthMethod).toBe('identity');
    expect(body).not.toHaveProperty('accountKey');
  });

  it('asks for a Google key unless the server identity is chosen', () => {
    const form = { providerType: 'gcs' as const, gcsBucketName: 'acme-files' };
    expect(isStorageFormValid(form, null)).toBe(false);
    expect(isStorageFormValid({ ...form, gcsAuth: 'applicationDefault' }, null)).toBe(true);
    expect(storageConfigBody({ ...form, gcsAuth: 'applicationDefault', gcsServiceAccountKey: '{}' }, null)).toEqual({
      storageType: 'gcs',
      gcsBucketName: 'acme-files',
      gcsAuthMethod: 'applicationDefault',
    });
  });

  it('keeps a stored Google key only for the bucket it was saved with', () => {
    const form = formFromSaved(savedGcs);
    expect(form.gcsServiceAccountKey).toBe('');
    expect(storageConfigBody(form, savedGcs).gcsServiceAccountKey).toBe(CONFIG_SECRET_PLACEHOLDER);
    expect(isStorageFormValid({ ...form, gcsBucketName: 'other' }, savedGcs)).toBe(false);
    expect(storageLocationChanged(savedGcs, { ...form, gcsBucketName: 'other' })).toBe(true);
  });
});
