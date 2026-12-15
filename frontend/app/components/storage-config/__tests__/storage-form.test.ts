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
  s3AccessKeyId: 'AKIAOLD',
  s3Region: 'us-east-1',
  s3BucketName: 'acme-files',
  hasS3SecretAccessKey: true,
  hasAccountKey: false,
  usesAzureConnectionString: false,
};

const savedAzure: SavedStorage = {
  providerType: 'azureBlob',
  accountName: 'acct',
  containerName: 'files',
  hasS3SecretAccessKey: false,
  hasAccountKey: true,
  usesAzureConnectionString: false,
};

const savedLocal: SavedStorage = {
  providerType: 'local',
  mountName: 'PipesHub',
  hasS3SecretAccessKey: false,
  hasAccountKey: false,
  usesAzureConnectionString: false,
};

describe('storage form', () => {
  it('starts every secret field blank, whatever is stored', () => {
    expect(formFromSaved(savedS3).s3SecretAccessKey).toBe('');
    expect(formFromSaved(savedAzure).accountKey).toBe('');
    expect(formFromSaved(savedS3).s3AccessKeyId).toBe('AKIAOLD');
  });

  it('sends a new S3 key pair as typed, trimmed', () => {
    const form = { ...formFromSaved(savedS3), s3AccessKeyId: ' AKIANEW ', s3SecretAccessKey: ' new-secret ' };
    expect(storageConfigBody(form, savedS3)).toEqual({
      storageType: 's3',
      s3AccessKeyId: 'AKIANEW',
      s3SecretAccessKey: 'new-secret',
      s3Region: 'us-east-1',
      s3BucketName: 'acme-files',
    });
  });

  it('sends no keys when both are blank, so the API uses the IAM role', () => {
    const form = { ...formFromSaved(savedS3), s3AccessKeyId: '', s3SecretAccessKey: '' };
    const body = storageConfigBody(form, savedS3);
    expect(body).toEqual({ storageType: 's3', s3Region: 'us-east-1', s3BucketName: 'acme-files' });
    expect(isStorageFormValid(form, savedS3)).toBe(true);
  });

  it('keeps the stored S3 secret with a blank secret and the same access key', () => {
    const form = formFromSaved(savedS3);
    expect(isStorageFormValid(form, savedS3)).toBe(true);
    expect(storageConfigBody(form, savedS3)).toMatchObject({
      s3AccessKeyId: 'AKIAOLD',
      s3SecretAccessKey: CONFIG_SECRET_PLACEHOLDER,
    });
  });

  it('asks for the secret of a new access key instead of pairing it with the stored one', () => {
    const form = { ...formFromSaved(savedS3), s3AccessKeyId: 'AKIANEW' };
    expect(isStorageFormValid(form, savedS3)).toBe(false);
    expect(storageConfigBody(form, savedS3).s3SecretAccessKey).toBe('');
  });

  it('keeps the stored Azure key only for the same account', () => {
    const same = formFromSaved(savedAzure);
    expect(isStorageFormValid(same, savedAzure)).toBe(true);
    expect(storageConfigBody(same, savedAzure).accountKey).toBe(CONFIG_SECRET_PLACEHOLDER);

    const other = { ...same, accountName: 'other' };
    expect(isStorageFormValid(other, savedAzure)).toBe(false);
  });

  it('treats a new provider, bucket, region, container or mount as a move, and a new key as not', () => {
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), providerType: 'local' })).toBe(true);
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), s3BucketName: 'other' })).toBe(true);
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), s3Region: 'eu-west-1' })).toBe(true);
    expect(storageLocationChanged(savedS3, { ...formFromSaved(savedS3), s3AccessKeyId: 'AKIANEW', s3SecretAccessKey: 'x' })).toBe(false);
    expect(storageLocationChanged(savedAzure, { ...formFromSaved(savedAzure), containerName: 'other' })).toBe(true);
    expect(storageLocationChanged(savedLocal, { ...formFromSaved(savedLocal), mountName: '' })).toBe(false);
    expect(storageLocationChanged(savedLocal, { ...formFromSaved(savedLocal), mountName: 'uploads' })).toBe(true);
    expect(storageLocationChanged(null, { providerType: 's3' })).toBe(false);
  });
});
