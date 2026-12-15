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
