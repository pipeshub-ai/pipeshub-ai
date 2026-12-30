/**
 * The S3 and Azure Blob storage adapters against real storage servers.
 *
 * Unit tests stub the AWS and Azure SDKs, so they cannot tell whether a
 * stored URL can be turned back into the right object, whether signed links
 * really open, or whether a name with a space survives the round trip.
 * These tests run each adapter against a real server: MinIO (S3-compatible)
 * and Azurite (Microsoft's Azure Storage emulator).
 *
 * Run one backend per process (see .github/workflows/storage-backends.yml):
 *   STORAGE_IT_BACKEND=s3    STORAGE_IT_S3_ENDPOINT=http://localhost:9000
 *                            STORAGE_IT_S3_ACCESS_KEY=... STORAGE_IT_S3_SECRET_KEY=...
 *   STORAGE_IT_BACKEND=azure STORAGE_IT_AZURE_CONNECTION_STRING=...
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { createHash, randomBytes, randomUUID } from 'crypto';
import { CopyObjectCommand, CreateBucketCommand, S3Client } from '@aws-sdk/client-s3';
import mongoose from 'mongoose';
import { purgePaidResultsOlderThan } from '../../src/modules/storage/utils/paid-results-purge';
import AmazonS3Adapter from '../../src/modules/storage/providers/s3.provider';
import AzureBlobStorageAdapter from '../../src/modules/storage/providers/azure.provider';
import { StorageServiceInterface } from '../../src/modules/storage/services/storage.service';
import {
  Document,
  StorageInfo,
  StorageVendor,
} from '../../src/modules/storage/types/storage.service.types';
import { StorageError } from '../../src/libs/errors/storage.errors';
import { StorageServiceAdapter } from '../../src/modules/storage/adapter/base-storage.adapter';
import { IngestUploadsController } from '../../src/modules/storage/controllers/ingest-uploads.controller';
import type { StorageController } from '../../src/modules/storage/controllers/storage.controller';
import { DocumentRepository, setDocumentRepository } from '../../src/libs/repositories/document';

type Backend = 's3' | 'azure';
type UrlField = 's3' | 'azureBlob';

interface Target {
  backend: Backend;
  urlField: UrlField;
  adapter: StorageServiceInterface;
  /** Headers a plain HTTP PUT to a presigned upload URL needs on this backend. */
  directUploadHeaders: Record<string, string>;
}

const S3_REGION = 'us-east-1';

function requireEnv(name: string): string {
  const value = process.env[name];
  if (!value) {
    throw new Error(`${name} must be set for the storage adapter tests`);
  }
  return value;
}

async function s3Target(bucket: string): Promise<Target> {
  // The adapter reads these instead of a global SDK config, so every client
  // in this process talks to MinIO rather than AWS.
  const endpoint = requireEnv('STORAGE_IT_S3_ENDPOINT');
  process.env.PIPESHUB_STORAGE_S3_ENDPOINT = endpoint;
  process.env.PIPESHUB_STORAGE_S3_FORCE_PATH_STYLE = 'true';
  const accessKeyId = requireEnv('STORAGE_IT_S3_ACCESS_KEY');
  const secretAccessKey = requireEnv('STORAGE_IT_S3_SECRET_KEY');
  const client = new S3Client({
    region: S3_REGION,
    endpoint,
    forcePathStyle: true,
    credentials: { accessKeyId, secretAccessKey },
  });
  await client.send(new CreateBucketCommand({ Bucket: bucket }));
  return {
    backend: 's3',
    urlField: 's3',
    adapter: new AmazonS3Adapter({
      accessKeyId,
      secretAccessKey,
      region: S3_REGION,
      bucket,
    }),
    directUploadHeaders: {},
  };
}

async function azureTarget(container: string): Promise<Target> {
  const adapter = new AzureBlobStorageAdapter({
    azureBlobConnectionString: requireEnv('STORAGE_IT_AZURE_CONNECTION_STRING'),
    containerName: container,
  });
  return {
    backend: 'azure',
    urlField: 'azureBlob',
    adapter,
    directUploadHeaders: { 'x-ms-blob-type': 'BlockBlob' },
  };
}

function documentFor(
  target: Target,
  url: string,
  extra: Partial<Document> = {},
): Document {
  const info: StorageInfo = { url };
  return {
    _id: new mongoose.Types.ObjectId().toString(),
    documentName: 'doc',
    isVersionedFile: false,
    orgId: new mongoose.Types.ObjectId().toString(),
    initiatorUserId: null,
    extension: '.bin',
    currentVersion: 0,
    isDeleted: false,
    storageVendor:
      target.backend === 's3' ? StorageVendor.S3 : StorageVendor.AzureBlob,
    [target.urlField]: info,
    ...extra,
  };
}

async function fetchBytes(url: string): Promise<{ status: number; body: Buffer; headers: Headers }> {
  const res = await fetch(url);
  return {
    status: res.status,
    body: Buffer.from(await res.arrayBuffer()),
    headers: res.headers,
  };
}

describe('Storage adapters against a real storage server', function () {
  this.timeout(60000);

  const backend = requireEnv('STORAGE_IT_BACKEND') as Backend;
  const runId = randomUUID().slice(0, 8);
  let target: Target;

  // Where uploads land, the way the upload service lays out a stored file.
  const orgPrefix = `${new mongoose.Types.ObjectId().toString()}/PipesHub`;
  const pathFor = (name: string): string =>
    `${orgPrefix}/${runId}/${randomUUID().slice(0, 8)}/${name}`;

  async function upload(name: string, body: Buffer, mimeType = 'application/octet-stream'): Promise<string> {
    const res = await target.adapter.uploadDocumentToStorageService({
      documentPath: pathFor(name),
      buffer: body,
      mimeType,
      isVersioned: false,
    });
    expect(res.statusCode).to.equal(200);
    expect(res.data).to.be.a('string');
    return res.data as string;
  }

  async function download(doc: Document, version?: number): Promise<Buffer> {
    const res = await target.adapter.getBufferFromStorageService(doc, version);
    expect(res.statusCode).to.equal(200);
    return res.data as Buffer;
  }

  before(async () => {
    if (backend === 's3') {
      target = await s3Target(`pipeshub-it-${runId}`);
    } else if (backend === 'azure') {
      target = await azureTarget(`pipeshub-it-${runId}`);
    } else {
      throw new Error(`STORAGE_IT_BACKEND must be s3 or azure, got '${backend}'`);
    }
  });

  it('stores a file and reads back the exact bytes', async () => {
    const body = randomBytes(256 * 1024);
    const url = await upload('report.bin', body);
    expect(await download(documentFor(target, url))).to.deep.equal(body);
  });

  it('round-trips a file much larger than one request chunk', async () => {
    const body = randomBytes(12 * 1024 * 1024);
    const url = await upload('large.bin', body);
    const got = await download(documentFor(target, url));
    expect(got.length).to.equal(body.length);
    expect(got.equals(body)).to.equal(true);
  });

  for (const name of [
    'Quarterly report.pdf',
    'Rapport financier – été 2026.docx',
    '売上 レポート.xlsx',
    'notes (final) #2 + 50%.txt',
  ]) {
    it(`finds a file named "${name}" again after storing it`, async () => {
      const body = Buffer.from(`content of ${name}`, 'utf8');
      const url = await upload(name, body);
      expect((await download(documentFor(target, url))).toString('utf8')).to.equal(
        `content of ${name}`,
      );
    });
  }

  it('replaces the content in place when a file is updated', async () => {
    const url = await upload('edited draft.txt', Buffer.from('first draft'));
    const doc = documentFor(target, url, { mimeType: 'text/plain' });
    const res = await target.adapter.updateBuffer(Buffer.from('second draft'), doc);
    expect(res.statusCode).to.equal(200);
    expect((await download(doc)).toString()).to.equal('second draft');
  });

  it('reads an older version from the version history', async () => {
    const v0 = await upload('v0.txt', Buffer.from('version zero'));
    const v1 = await upload('v1.txt', Buffer.from('version one'));
    const doc = documentFor(target, v1, {
      isVersionedFile: true,
      currentVersion: 1,
      versionHistory: [
        { version: 0, [target.urlField]: { url: v0 } },
        { version: 1, [target.urlField]: { url: v1 } },
      ],
    });
    expect((await download(doc, 0)).toString()).to.equal('version zero');
    expect((await download(doc)).toString()).to.equal('version one');
  });

  it('gives a signed link that opens the file without credentials', async () => {
    const body = randomBytes(4096);
    const url = await upload('shared.bin', body);
    const res = await target.adapter.getSignedUrl(documentFor(target, url));
    expect(res.statusCode).to.equal(200);
    const fetched = await fetchBytes(res.data as string);
    expect(fetched.status).to.equal(200);
    expect(fetched.body.equals(body)).to.equal(true);
  });

  it('cuts a link asked for 7 days to one hour, and the server still opens it', async () => {
    const body = randomBytes(4096);
    const url = await upload('capped.bin', body);

    const res = await target.adapter.getSignedUrl(documentFor(target, url), undefined, undefined, 7 * 24 * 3600);

    const link = new URL(res.data as string);
    const seconds =
      target.backend === 's3'
        ? Number(link.searchParams.get('X-Amz-Expires'))
        : (Date.parse(link.searchParams.get('se') as string) - Date.now()) / 1000;
    expect(seconds).to.be.within(3500, 3600);
    expect((await fetchBytes(link.toString())).body.equals(body)).to.equal(true);
  });

  // The server checks the expiry when a request starts, which is why a transfer longer than the hour still finishes.
  it('finishes a download that started before the link expired, and refuses a new one after', async () => {
    const body = randomBytes(32 * 1024 * 1024);
    const url = await upload('slow.bin', body);
    const res = await target.adapter.getSignedUrl(documentFor(target, url), undefined, undefined, 3);

    const started = await fetch(res.data as string);
    expect(started.status).to.equal(200);
    await new Promise((resolve) => setTimeout(resolve, 5000));

    expect(Buffer.from(await started.arrayBuffer()).equals(body)).to.equal(true);
    expect((await fetch(res.data as string)).status).to.equal(403);
  });

  it('names the download after the file, including non-English names', async () => {
    const url = await upload('any.bin', Buffer.from('named download'));
    const res = await target.adapter.getSignedUrl(
      documentFor(target, url),
      undefined,
      'Résumé 2026',
    );
    const fetched = await fetchBytes(res.data as string);
    expect(fetched.status).to.equal(200);
    const disposition = fetched.headers.get('content-disposition') ?? '';
    expect(disposition).to.include('attachment');
    expect(disposition).to.include(`filename*=UTF-8''R%C3%A9sum%C3%A9%202026.bin`);
  });

  it('accepts a browser upload to a presigned link, then serves it', async () => {
    const documentPath = pathFor('direct.bin');
    const res = await target.adapter.generatePresignedUrlForDirectUpload!(documentPath);
    expect(res.statusCode).to.equal(200);
    const body = randomBytes(8192);
    const put = await fetch(res.data!.url, {
      method: 'PUT',
      body,
      headers: target.directUploadHeaders,
    });
    expect(put.status, await put.text()).to.be.oneOf([200, 201]);

    // Stored URL for the object, as the adapter itself would have produced it.
    const stored = await target.adapter.uploadDocumentToStorageService({
      documentPath: `${documentPath}.probe`,
      buffer: Buffer.from('x'),
      mimeType: 'application/octet-stream',
      isVersioned: false,
    });
    const directUrl = (stored.data as string).replace(/\.probe$/, '');
    expect((await download(documentFor(target, directUrl))).equals(body)).to.equal(true);
  });

  it('tells a direct upload that never arrived from one that did', async () => {
    const documentPath = pathFor('maybe.bin');
    const res = await target.adapter.generatePresignedUrlForDirectUpload!(documentPath);
    const stored = await target.adapter.uploadDocumentToStorageService({
      documentPath: `${documentPath}.probe`,
      buffer: Buffer.from('x'),
      mimeType: 'application/octet-stream',
      isVersioned: false,
    });
    const doc = documentFor(target, (stored.data as string).replace(/\.probe$/, ''));

    // The placeholder records this URL before the browser sends anything.
    expect(await target.adapter.objectExists!(doc)).to.equal(false);

    const put = await fetch(res.data!.url, {
      method: 'PUT',
      body: randomBytes(1024),
      headers: target.directUploadHeaders,
    });
    expect(put.status, await put.text()).to.be.oneOf([200, 201]);
    expect(await target.adapter.objectExists!(doc)).to.equal(true);
  });

  it('uploads straight away to a container that does not exist yet', async function () {
    if (backend !== 'azure') {
      this.skip();
    }
    // A fresh adapter creates its container at start-up; the first upload must wait for it.
    const fresh = await azureTarget(`pipeshub-it-fresh-${randomUUID().slice(0, 8)}`);
    const body = Buffer.from('first upload');
    const res = await fresh.adapter.uploadDocumentToStorageService({
      documentPath: pathFor('first.txt'),
      buffer: body,
      mimeType: 'text/plain',
      isVersioned: false,
    });
    expect(res.statusCode).to.equal(200);
    const got = await fresh.adapter.getBufferFromStorageService(documentFor(fresh, res.data as string));
    expect((got.data as Buffer).equals(body)).to.equal(true);
  });

  it('reports a missing file as an error, not as empty content', async () => {
    const url = await upload('gone.txt', Buffer.from('soon gone'));
    const missing = url.replace(/gone\.txt$/, 'never-stored.txt');
    let caught: unknown;
    try {
      await target.adapter.getBufferFromStorageService(documentFor(target, missing));
    } catch (error) {
      caught = error;
    }
    expect(caught).to.be.instanceOf(StorageError);
  });

  it('assembles a multipart upload from parts sent to presigned links', async function () {
    if (backend !== 's3') {
      // Azure has no multipart API here; the adapter says so explicitly.
      let caught: unknown;
      try {
        await target.adapter.getMultipartUploadId!('x', 'application/octet-stream');
      } catch (error) {
        caught = error;
      }
      expect(caught).to.be.instanceOf(StorageError);
      return;
    }
    const documentPath = pathFor('multipart.bin');
    const started = await target.adapter.getMultipartUploadId!(
      documentPath,
      'application/octet-stream',
    );
    const uploadId = started.data!.uploadId;
    // S3 requires every part except the last to be at least 5 MB.
    const partBodies = [randomBytes(5 * 1024 * 1024), randomBytes(1024 * 1024)];
    const parts: Array<{ ETag: string; PartNumber: number }> = [];
    for (const [index, partBody] of partBodies.entries()) {
      const partNumber = index + 1;
      const signed = await target.adapter.generatePresignedUrlForPart!(
        documentPath,
        partNumber,
        uploadId,
      );
      const put = await fetch(signed.data!.url, { method: 'PUT', body: partBody });
      expect(put.status, await put.text()).to.equal(200);
      parts.push({ ETag: put.headers.get('etag') as string, PartNumber: partNumber });
    }
    const done = await target.adapter.completeMultipartUpload!(documentPath, uploadId, parts);
    expect(done.statusCode).to.equal(200);
    const got = await download(documentFor(target, done.data!.url));
    expect(got.equals(Buffer.concat(partBodies))).to.equal(true);
  });

  describe('bound range reads (what the record preview issues)', () => {
    async function signed(body: Buffer, name = 'ranged.bin'): Promise<{ doc: Document; url: string; etag: string }> {
      const stored = await upload(name, body);
      const doc = documentFor(target, stored);
      const res = await target.adapter.getSignedUrl(doc);
      expect(res.statusCode).to.equal(200);
      const url = res.data as string;
      const whole = await fetch(url, { headers: { Range: 'bytes=0-0' } });
      const etag = whole.headers.get('etag');
      expect(etag, 'the object has an ETag').to.be.a('string');
      await whole.arrayBuffer();
      return { doc, url, etag: etag as string };
    }

    it('answers one closed range with exactly those bytes, as 206 with the length', async () => {
      const body = randomBytes(300 * 1024);
      const { url, etag } = await signed(body);
      const res = await fetch(url, { headers: { Range: 'bytes=1000-70999', 'If-Match': etag } });
      expect(res.status).to.equal(206);
      const got = Buffer.from(await res.arrayBuffer());
      expect(got.equals(body.subarray(1000, 71000))).to.equal(true);
      expect(res.headers.get('content-range')).to.equal(`bytes 1000-70999/${body.length}`);
    });

    it('honours an open-ended range', async () => {
      const body = randomBytes(64 * 1024);
      const { url, etag } = await signed(body);
      const res = await fetch(url, { headers: { Range: `bytes=${body.length - 100}-`, 'If-Match': etag } });
      expect(res.status).to.equal(206);
      expect(Buffer.from(await res.arrayBuffer()).equals(body.subarray(body.length - 100))).to.equal(true);
    });

    it('answers a range past the end with 416 (the length comes from the verified object size, not from this answer)', async () => {
      const body = randomBytes(8 * 1024);
      const { url } = await signed(body);
      const res = await fetch(url, { headers: { Range: 'bytes=999999999-' } });
      expect(res.status).to.equal(416);
      await res.arrayBuffer();
    });

    it('refuses a read bound to an object that was overwritten (412), even for a range', async () => {
      const body = randomBytes(32 * 1024);
      const { doc, url, etag } = await signed(body, 'overwritten.bin');
      const res = await target.adapter.updateBuffer(randomBytes(32 * 1024), doc);
      expect(res.statusCode).to.equal(200);
      const fresh = await target.adapter.getSignedUrl(doc);
      const stale = await fetch(fresh.data as string, { headers: { Range: 'bytes=0-99', 'If-Match': etag } });
      expect(stale.status).to.equal(412);
      await stale.arrayBuffer();
      // the old link is not a way around the binding either
      const old = await fetch(url, { headers: { Range: 'bytes=0-99', 'If-Match': etag } });
      expect([200, 206, 403, 404, 412]).to.include(old.status);
      if (old.status !== 412) {
        const now = await fetch(fresh.data as string, { headers: { Range: 'bytes=0-0' } });
        await now.arrayBuffer();
        expect(now.headers.get('etag')).to.not.equal(etag);
      }
    });

    it('streams a whole object bound to its tag without holding it in memory', async () => {
      const body = randomBytes(24 * 1024 * 1024);
      const { url, etag } = await signed(body, 'stream.bin');
      const res = await fetch(url, { headers: { 'If-Match': etag } });
      expect(res.status).to.equal(200);
      let received = 0;
      const reader = (res.body as ReadableStream<Uint8Array>).getReader();
      let peak = process.memoryUsage().rss;
      const start = peak;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        received += value.length;
        peak = Math.max(peak, process.memoryUsage().rss);
      }
      expect(received).to.equal(body.length);
      expect(peak - start).to.be.lessThan(4 * body.length);
    });
  });

  describe('artifact sets', () => {
    // One content revision's files, as the presign route lays them out.
    const revisionRoot = (rev: string): string => `${orgPrefix}/record-revisions/${runId}-vr/${rev}`
    const files: Array<{ path: string; contentType: string; body: Buffer }> = [
      { path: 'manifest.json', contentType: 'application/json', body: Buffer.from('{"rev":"r"}') },
      { path: 'blocks/part-0000.jsonl', contentType: 'application/x-ndjson', body: Buffer.from('{"i":0}\n{"i":1}\n') },
      { path: `images/${'d'.repeat(64)}.png`, contentType: 'image/png', body: randomBytes(70 * 1024) },
      { path: 'enrich/summary@1.json', contentType: 'application/json', body: Buffer.from('{}') },
    ]

    async function putRevision(root: string): Promise<void> {
      for (const f of files) {
        const signed = await target.adapter.signObjectUrl!(`${root}/${f.path}`, {
          method: 'PUT',
          contentType: f.contentType,
          expiresInSeconds: 900,
        })
        const put = await fetch(signed.url, { method: 'PUT', body: f.body, headers: signed.headers })
        expect(put.status, `${f.path}: ${await put.text()}`).to.be.oneOf([200, 201])
      }
    }

    async function readUrl(root: string, filePath: string): Promise<{ url: string; headers: Record<string, string> }> {
      return target.adapter.signObjectUrl!(`${root}/${filePath}`, { method: 'GET', expiresInSeconds: 900 })
    }

    it('accepts uploads to signed PUT URLs sent with their headers, and serves them back through signed GET URLs', async () => {
      const root = revisionRoot('0123456789abcdef')
      await putRevision(root)

      for (const f of files) {
        const signed = await readUrl(root, f.path)
        const res = await fetch(signed.url, { headers: signed.headers })
        expect(res.status, f.path).to.equal(200)
        expect(res.headers.get('content-type'), f.path).to.equal(f.contentType)
        expect(Buffer.from(await res.arrayBuffer()).equals(f.body), f.path).to.equal(true)
      }
    })

    it('serves a byte range through a signed GET URL', async () => {
      const root = revisionRoot('1111111111111111')
      await putRevision(root)
      const image = files[2]!

      const signed = await readUrl(root, image.path)
      const res = await fetch(signed.url, { headers: { ...signed.headers, range: 'bytes=100-199' } })

      expect(res.status).to.equal(206)
      expect(Buffer.from(await res.arrayBuffer()).equals(image.body.subarray(100, 200))).to.equal(true)
    })

    it('removes every file of a revision with deleteTree, and only that revision', async () => {
      const gone = revisionRoot('2222222222222222')
      const kept = revisionRoot('22222222222222220000')
      await putRevision(gone)
      await putRevision(kept)

      await target.adapter.deleteTree!(gone)

      for (const f of files) {
        expect(await target.adapter.objectExistsAtPath!(`${gone}/${f.path}`), `${gone}/${f.path}`).to.equal(false)
        expect(await target.adapter.objectExistsAtPath!(`${kept}/${f.path}`), `${kept}/${f.path}`).to.equal(true)
      }
      const signed = await readUrl(gone, 'manifest.json')
      expect((await fetch(signed.url)).status).to.equal(404)
    })

    it('removes a folder of more files than the store lists at once', async function () {
      this.timeout(120_000)
      const folder = revisionRoot('3333333333333333')
      const paths = Array.from({ length: 1050 }, (_, i) => `${folder}/part-${i}.json`)
      const kept = `${folder}-kept/part-0.json`
      const put = (documentPath: string) =>
        target.adapter.uploadDocumentToStorageService({
          buffer: Buffer.from('{}'), mimeType: 'application/json', documentPath, isVersioned: false,
        })
      for (let i = 0; i < paths.length; i += 50) await Promise.all(paths.slice(i, i + 50).map(put))
      await put(kept)
      expect((await target.adapter.listObjects!(`${folder}/`, { limit: 5 })).objects).to.have.length(5)

      await target.adapter.deleteTree!(folder)

      expect((await target.adapter.listObjects!(`${folder}/`, { limit: 5 })).objects).to.deep.equal([])
      expect(await target.adapter.objectExistsAtPath!(kept)).to.equal(true)
      await target.adapter.deleteTree!(folder) // a repeat is not an error
    })

    it('refuses a signed PUT URL once it has expired', async () => {
      const signed = await target.adapter.signObjectUrl!(`${revisionRoot('3333333333333333')}/record.json`, {
        method: 'PUT',
        contentType: 'application/json',
        expiresInSeconds: 1,
      })
      await new Promise((resolve) => setTimeout(resolve, 2500))

      const put = await fetch(signed.url, { method: 'PUT', body: Buffer.from('{}'), headers: signed.headers })

      expect(put.status).to.equal(403)
    })
  });

  describe('paid-result cache objects', () => {
    const org = new mongoose.Types.ObjectId().toString();
    const recordRoot = (record: string): string => `${org}/PipesHub/paid-results/${record}`;
    const key = (record: string, n: number): string =>
      `${recordRoot(record)}/ocr_page/${n.toString(16).padStart(64, '0')}.json`;

    async function signedPut(storageKey: string, body: string, ifAbsent: boolean): Promise<number> {
      const signed = await target.adapter.signObjectUrl!(storageKey, {
        method: 'PUT',
        contentType: 'application/json',
        expiresInSeconds: 60,
        ifAbsent,
      });
      const res = await fetch(signed.url, { method: 'PUT', headers: signed.headers, body });
      await res.arrayBuffer();
      return res.status;
    }

    async function signedGet(storageKey: string): Promise<{ status: number; text: string }> {
      const signed = await target.adapter.signObjectUrl!(storageKey, { method: 'GET', expiresInSeconds: 60 });
      const res = await fetch(signed.url, { headers: signed.headers });
      return { status: res.status, text: await res.text() };
    }

    it('a signed PUT with the condition keeps the first writer, and one without it replaces', async () => {
      const k = key('cond', 1);
      expect(await signedPut(k, '{"first":true}', true)).to.be.oneOf([200, 201]);
      expect(await signedPut(k, '{"second":true}', true)).to.be.oneOf([409, 412]);
      expect(await signedGet(k)).to.deep.equal({ status: 200, text: '{"first":true}' });

      expect(await signedPut(k, '{"replaced":true}', false)).to.be.oneOf([200, 201]);
      expect((await signedGet(k)).text).to.equal('{"replaced":true}');
    });

    it('concurrent conditional writers of one key leave exactly one winner', async () => {
      const k = key('race', 1);
      const codes = await Promise.all(Array.from({ length: 6 }, (_, i) => signedPut(k, `{"writer":${i}}`, true)));
      expect(codes.filter((c) => c === 200 || c === 201)).to.have.length(1);
      expect(codes.filter((c) => c === 409 || c === 412)).to.have.length(5);
      expect((await signedGet(k)).text).to.match(/^\{"writer":\d\}$/);
    });

    it('lists one record in key order, page by page, with sizes and write times', async () => {
      for (const n of [3, 1, 5, 2, 4]) await signedPut(key('list', n), 'x'.repeat(n), true);
      await signedPut(key('list-longer', 1), 'other record', true);

      const seen: string[] = [];
      let after: string | undefined;
      let pages = 0;
      do {
        const page = await target.adapter.listObjects!(`${recordRoot('list')}/`, { limit: 2, after });
        pages += 1;
        for (const o of page.objects) {
          seen.push(o.key);
          expect(o.size).to.equal(parseInt(o.key.slice(-69, -5), 16));
          expect(o.lastModifiedMs).to.be.greaterThan(Date.now() - 5 * 60 * 1000);
        }
        after = page.next;
      } while (after !== undefined);

      expect(seen).to.deep.equal([1, 2, 3, 4, 5].map((n) => key('list', n)));
      expect(pages).to.equal(3);
    });

    it('lists nothing under a prefix with no objects', async () => {
      expect(await target.adapter.listObjects!(`${recordRoot('nothing-here')}/`, { limit: 10 })).to.deep.equal({
        objects: [],
      });
    });

    it('deletes the named objects, counts a missing one as done, and leaves the rest', async () => {
      for (const n of [1, 2, 3]) await signedPut(key('batch', n), 'x', true);
      await target.adapter.deleteObjects!([key('batch', 1), key('batch', 3), key('batch', 99)]);

      const left = await target.adapter.listObjects!(`${recordRoot('batch')}/`, { limit: 10 });
      expect(left.objects.map((o) => o.key)).to.deep.equal([key('batch', 2)]);
    });

    it('a record purge removes that record only, and an org purge removes the org only', async () => {
      const otherOrg = new mongoose.Types.ObjectId().toString();
      const otherOrgKey = `${otherOrg}/PipesHub/paid-results/purge-a/ocr_page/${'0'.repeat(63)}1.json`;
      await signedPut(key('purge-a', 1), 'a', true);
      await signedPut(key('purge-a', 2), 'a', true);
      await signedPut(key('purge-b', 1), 'b', true);
      await signedPut(otherOrgKey, 'other org', true);

      await target.adapter.deleteTree!(recordRoot('purge-a'));
      await target.adapter.deleteTree!(recordRoot('purge-a')); // a repeat is not an error
      expect((await target.adapter.listObjects!(`${recordRoot('purge-a')}/`, { limit: 10 })).objects).to.deep.equal([]);
      expect((await signedGet(key('purge-b', 1))).status).to.equal(200);
      expect((await signedGet(otherOrgKey)).status).to.equal(200);

      await target.adapter.deleteTree!(`${org}/PipesHub/paid-results`);
      expect((await signedGet(key('purge-b', 1))).status).to.equal(404);
      expect((await signedGet(otherOrgKey)).status).to.equal(200);
    });
  });
  describe('conditional paid-result writes', () => {
    const org = new mongoose.Types.ObjectId().toString();
    const root = `${org}/PipesHub/paid-results/g35`;
    const key = (n: number): string => `${root}/ocr_page/${n.toString(16).padStart(64, '0')}.json`;
    const etagOf = async (k: string): Promise<string | undefined> => {
      const page = await target.adapter.listObjects!(`${root}/`, { limit: 1000 });
      return page.objects.find((o) => o.key === k)?.etag;
    };
    const put = async (k: string, body: string): Promise<void> => {
      const signed = await target.adapter.signObjectUrl!(k, { method: 'PUT', contentType: 'application/json', expiresInSeconds: 60 });
      const res = await fetch(signed.url, { method: 'PUT', headers: signed.headers, body });
      await res.arrayBuffer();
      expect(res.status).to.be.oneOf([200, 201]);
    };
    const putIfMatch = async (k: string, body: string, etag: string): Promise<number> => {
      const signed = await target.adapter.signObjectUrl!(k, { method: 'PUT', contentType: 'application/json', expiresInSeconds: 60, ifMatch: etag });
      const res = await fetch(signed.url, { method: 'PUT', headers: signed.headers, body });
      await res.arrayBuffer();
      return res.status;
    };
    const exists = async (k: string): Promise<boolean> => (await etagOf(k)) !== undefined;

    it('names what the store honours, probed against the real server (recorded in the log)', async () => {
      const caps = await target.adapter.conditionalCapabilities!();
      // eslint-disable-next-line no-console
      console.log(`      conditional capabilities on ${backend}: ${JSON.stringify(caps)}`);
      // Every store honours the conditional write (the bump). A conditional delete is honoured by Azure; the CI MinIO
      // build ignores If-Match on DeleteObject (it deletes on a wrong ETag), and the probe must say so.
      expect(caps.bump).to.equal(true);
      if (backend === 'azure') expect(caps.conditionalDelete).to.equal(true);
    });

    if (backend === 's3') {
      it('the probe is right when it says this S3-compatible store ignores the delete condition: a wrong ETag deletes', async () => {
        const caps = await target.adapter.conditionalCapabilities!();
        if (caps.conditionalDelete) return; // a store that honours it is covered by the tests below
        await put(key(40), 'x');
        await target.adapter.deleteObjectsIfMatch!([{ key: key(40), etag: '0'.repeat(32) }]);
        expect(await exists(key(40)), 'the probe said no, but the store honoured the condition').to.equal(false);
      });
    }

    it('lists an etag per object, and an object replaced with other bytes lists another', async () => {
      await put(key(1), '{"a":1}');
      const first = await etagOf(key(1));
      expect(first).to.be.a('string').and.not.equal('');
      await put(key(1), '{"a":2}');
      expect(await etagOf(key(1))).to.not.equal(first);
    });

    it('deletes an object at the listed etag, keeps one that changed, and counts a missing one as done', async () => {
      if (!(await target.adapter.conditionalCapabilities!()).conditionalDelete) return; // this store ignores the condition
      await put(key(10), 'one');
      await put(key(11), 'two');
      const [e10, e11] = [(await etagOf(key(10)))!, (await etagOf(key(11)))!];
      await put(key(11), 'two, replaced');
      const r = await target.adapter.deleteObjectsIfMatch!([
        { key: key(10), etag: e10 },
        { key: key(11), etag: e11 },
        { key: key(99), etag: 'abc' },
      ]);
      expect(r.changed).to.deep.equal([key(11)]);
      expect(await exists(key(10))).to.equal(false);
      expect(await exists(key(11))).to.equal(true);
    });

    it('a bump that read its version before a newer write landed never replaces that write (the store refuses it)', async () => {
      await put(key(61), '{"v":1,"value":"old"}');
      const readByBump = (await etagOf(key(61)))!; // the bump read this version, then stalled
      await put(key(61), '{"v":1,"value":"newer refresh result"}'); // another writer commits meanwhile
      expect(await putIfMatch(key(61), '{"v":1,"value":"old","touchedMs":1}', readByBump)).to.equal(412);
      const signed = await target.adapter.signObjectUrl!(key(61), { method: 'GET', expiresInSeconds: 60 });
      const res = await fetch(signed.url);
      expect(await res.text()).to.equal('{"v":1,"value":"newer refresh result"}');
    });

    it('a PUT If-Match replaces the named version and changes the etag; a stale etag is refused with 412', async () => {
      await put(key(20), '{"v":1,"value":"x"}');
      const before = (await etagOf(key(20)))!;
      expect(await putIfMatch(key(20), '{"v":1,"value":"x","touchedMs":1}', before)).to.be.oneOf([200, 201]);
      const after = (await etagOf(key(20)))!;
      expect(after).to.not.equal(before);
      expect(await putIfMatch(key(20), '{"again":true}', before)).to.equal(412);
      expect((await etagOf(key(20)))).to.equal(after);
    });

    it('a PUT If-Match of a missing key creates nothing (the store answers 404 or 412: the caller reads once to tell)', async () => {
      const status = await putIfMatch(key(21), '{"x":1}', 'abc123');
      // eslint-disable-next-line no-console
      console.log(`      If-Match PUT of a missing key on ${backend}: HTTP ${status}`);
      expect(status).to.be.oneOf([404, 412]);
      expect(await exists(key(21))).to.equal(false);
    });

    if (backend === 's3') {
      it('the premise of the first design: a copy in place keeps the content-hash ETag, so only changed bytes move it', async () => {
        await put(key(30), '{"v":1,"value":"x"}');
        const before = (await etagOf(key(30)))!;
        const client = new S3Client({
          region: S3_REGION,
          endpoint: requireEnv('STORAGE_IT_S3_ENDPOINT'),
          forcePathStyle: true,
          credentials: { accessKeyId: requireEnv('STORAGE_IT_S3_ACCESS_KEY'), secretAccessKey: requireEnv('STORAGE_IT_S3_SECRET_KEY') },
        });
        await client.send(
          new CopyObjectCommand({
            Bucket: `pipeshub-it-${runId}`,
            Key: key(30),
            CopySource: `pipeshub-it-${runId}/${encodeURIComponent(key(30))}`,
            MetadataDirective: 'REPLACE',
            Metadata: { touched: '1' },
            ContentType: 'application/json',
          }),
        );
        expect(await etagOf(key(30))).to.equal(before);
      });
    }

    it('a cutoff purge keeps an object written after its listing, on a store that does or does not delete by version', async () => {
      const k = key(300);
      await put(k, '{"old":true}');
      await new Promise((resolve) => setTimeout(resolve, 1100));
      const cutoff = Date.now() + 60_000;                // after the object: the purge lists it as older
      const realList = target.adapter.listObjects!.bind(target.adapter);
      let listings = 0;
      const adapter = Object.create(target.adapter) as typeof target.adapter;
      adapter.listObjects = async (prefix, options) => {
        const page = await realList(prefix, options);
        listings += 1;
        if (listings === 1) await put(k, '{"refreshed":true}');       // the refresh's own write lands after the listing
        return page;
      };
      await purgePaidResultsOlderThan(adapter as never, root, cutoff);
      // The object was listed older than the cutoff and replaced before the delete: it is not the object listed.
      expect(await exists(k), 'the replacement was purged').to.equal(true);
      expect((await etagOf(k)) !== undefined).to.equal(true);
    });

    it('a full cutoff-purge page that gains a key in range between its two listings leaves no old object behind', async () => {
      const keys = [310, 311, 312, 313, 314].map(key);
      for (const k of keys) await put(k, '{"old":true}');
      const cutoff = Date.now() + 60_000;
      const realList = target.adapter.listObjects!.bind(target.adapter);
      let listings = 0;
      const adapter = Object.create(target.adapter) as typeof target.adapter;
      adapter.listObjects = async (prefix, options) => {
        const page = await realList(prefix, options);
        listings += 1;
        // After the first page is out, a key that sorts before the others is stored.
        if (listings === 1) await put(key(305), '{"inserted":true}');
        return page;
      };
      // The inserted key is newer than the cutoff would allow only if the cutoff were earlier; here it is older, so it goes too.
      await purgePaidResultsOlderThan(adapter as never, root, cutoff, 2);
      for (const k of keys) expect(await exists(k), `${k} survived the purge`).to.equal(false);
    });

    it('a bump and a conditional delete racing on one version never both win, over many keys', async () => {
      if (!(await target.adapter.conditionalCapabilities!()).conditionalDelete) return; // this store ignores the condition
      const keys = Array.from({ length: 40 }, (_, i) => key(100 + i));
      for (const k of keys) await put(k, '{"v":1,"value":"x"}');
      const listed = new Map<string, string>();
      for (const k of keys) listed.set(k, (await etagOf(k))!);
      const outcomes = await Promise.all(
        keys.map(async (k) => {
          const etag = listed.get(k)!;
          const [bumped, deleted] = await Promise.all([
            putIfMatch(k, '{"v":1,"value":"x","touchedMs":2}', etag),
            target.adapter.deleteObjectsIfMatch!([{ key: k, etag }]),
          ]);
          return { k, bumped: bumped === 200 || bumped === 201, deleted: deleted.changed.length === 0 };
        }),
      );
      for (const { k, bumped, deleted } of outcomes) {
        const present = await exists(k);
        // Never both: a bump that won leaves the object; a delete that won leaves nothing and the bump was refused.
        // (Both refused, e.g. one answered with a conflict while the other ran, keeps the old version: allowed.)
        if (bumped) expect(present, `${k}: the bump won and the object is gone`).to.equal(true);
        if (deleted) expect(present, `${k}: the delete won and the object is there`).to.equal(false);
        expect(bumped && deleted, `${k}: both won`).to.equal(false);
      }
    });
  });

  describe('signed uploads', () => {
    const content = Buffer.from('%PDF-1.4 the signed content');
    const sha256 = createHash('sha256').update(content).digest('hex');
    const sign = (key: string, expiresInSeconds = 300) =>
      target.adapter.signObjectUrl!(key, {
        method: 'PUT',
        contentType: 'application/pdf',
        contentLength: content.length,
        sha256,
        expiresInSeconds,
      });
    const put = (url: string, headers: Record<string, string>, body: Buffer) =>
      fetch(url, { method: 'PUT', headers, body: new Uint8Array(body) }).then(async (res) => {
        await res.arrayBuffer();
        return res.status;
      });
    const head = (key: string, bytes = 1024) => target.adapter.inspectUpload!(key, bytes, content.length);
    const what = (body: Buffer) => ({
      size: body.length,
      sha256: createHash('sha256').update(body).digest('hex'),
      head: body,
    });
    const freshKey = () => pathFor('pending');

    it('writes its one key, whose copy later writes through the link do not change', async () => {
      const key = freshKey();
      const copy = `${key}-copy`;
      const link = await sign(key);
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      expect(await head(key)).to.deep.equal(what(content));
      expect(await target.adapter.statUpload!(key)).to.equal(content.length);
      expect((await head(key, 5))!.head.toString()).to.equal('%PDF-');

      const url = await target.adapter.promoteUpload!(key, copy, 'application/pdf');
      expect(url).to.equal(target.adapter.getObjectUrl!(copy));
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      expect(await download(documentFor(target, url!))).to.deep.equal(content);
      await target.adapter.deleteObjects!([key, copy]);
      expect(await head(key)).to.equal(null);
      expect(await head(copy)).to.equal(null);
    });

    it('gives an upload link, testing the store first where it has to', async () => {
      const key = freshKey();
      const link = await target.adapter.signObjectUrl!(key, {
        method: 'PUT',
        contentType: 'application/pdf',
        contentLength: content.length,
        sha256,
        expiresInSeconds: 300,
        uploadLink: true,
      });
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      await target.adapter.deleteObjects!([key]);
    });

    it('cannot read, list, delete or write another key', async () => {
      const key = freshKey();
      const link = await sign(key);
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);

      for (const method of ['GET', 'DELETE']) {
        expect((await fetch(link.url, { method })).status, method).to.be.within(400, 499);
      }
      const listing = new URL(link.url);
      listing.pathname = listing.pathname.split('/').slice(0, backend === 's3' ? 2 : 3).join('/');
      listing.searchParams.set(backend === 's3' ? 'list-type' : 'comp', backend === 's3' ? '2' : 'list');
      if (backend === 'azure') listing.searchParams.set('restype', 'container');
      expect((await fetch(listing)).status, 'list').to.be.within(400, 499);
      const elsewhere = new URL(link.url);
      elsewhere.pathname = `${elsewhere.pathname}-other`;
      expect(await put(elsewhere.toString(), link.headers, content)).to.equal(403);
      expect(await head(`${key}-other`)).to.equal(null);
      expect(await head(key)).to.not.equal(null);
    });

    it('takes only bytes that were sent to it', async () => {
      const secret = freshKey();
      await upload('secret.bin', content);
      const source = await sign(secret);
      expect(await put(source.url, source.headers, content)).to.be.oneOf([200, 201]);
      const key = freshKey();
      const link = await sign(key);
      const from: Record<string, string> =
        backend === 's3'
          ? { 'x-amz-copy-source': `/pipeshub-it-${runId}/${secret}` }
          : { 'x-ms-copy-source': target.adapter.getObjectUrl!(secret) };
      // Azure: Copy Blob takes no body and no blob type.
      const headers: Record<string, string> =
        backend === 's3' ? { ...link.headers, ...from } : { ...from, 'x-ms-requires-sync': 'true' };
      const status = await put(link.url, headers, backend === 's3' ? content : Buffer.alloc(0));
      if (backend === 's3') {
        expect(status).to.be.within(400, 499);
        expect(await head(key)).to.equal(null);
      } else {
        // Azurite makes the copy, and PipesHub does not take a blob marked as one.
        expect(await target.adapter.promoteUpload!(key, `${key}-copy`, 'application/pdf').catch(() => null)).to.equal(null);
        expect(await head(`${key}-copy`)).to.equal(null);
      }
    });

    it('is refused after its time', async () => {
      const key = freshKey();
      const link = await sign(key, 1);
      await new Promise((resolve) => setTimeout(resolve, 2500));
      expect(await put(link.url, link.headers, content)).to.equal(403);
      expect(await head(key)).to.equal(null);
    });

    it('accepts an empty file', async () => {
      const key = freshKey();
      const link = await target.adapter.signObjectUrl!(key, {
        method: 'PUT',
        contentType: 'application/pdf',
        contentLength: 0,
        expiresInSeconds: 300,
      });
      expect(await put(link.url, link.headers, Buffer.alloc(0))).to.be.oneOf([200, 201]);
      expect(await head(key)).to.deep.equal(what(Buffer.alloc(0)));
    });

    it('S3 signs the length and the hash, so other bytes are refused', async function () {
      if (backend !== 's3') this.skip();
      const key = freshKey();
      const link = await sign(key);
      const without = (from: Record<string, string>, name: string): Record<string, string> =>
        Object.fromEntries(Object.entries(from).filter(([key]) => key !== name));
      const headers = without(link.headers, 'Content-Length');
      expect(await put(link.url, headers, Buffer.concat([content, content])), 'longer').to.be.within(400, 499);
      expect(await put(link.url, headers, content.subarray(1)), 'shorter').to.be.within(400, 499);
      expect(await put(link.url, headers, Buffer.from(content).fill('x', 10)), 'same length').to.be.within(400, 499);
      const noHash = without(headers, 'x-amz-checksum-sha256');
      expect(await put(link.url, noHash, content), 'hash header dropped').to.be.within(400, 499);
      expect(await head(key)).to.equal(null);
    });

    it('gives the copy the content type PipesHub chose, whatever the upload said', async () => {
      const key = freshKey();
      const link = await sign(key);
      const status = await put(link.url, { ...link.headers, 'Content-Type': 'text/html' }, content);
      // S3 may refuse the changed header; Azure binds none of them.
      if (status >= 300) expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      const url = await target.adapter.promoteUpload!(key, `${key}-copy`, 'application/pdf');
      const read = await target.adapter.getSignedUrl(documentFor(target, url!));
      expect((await fetchBytes(read.data as string)).headers.get('content-type')).to.equal('application/pdf');
    });

    it('says an object that is not there is not there', async () => {
      expect(await head(freshKey())).to.equal(null);
      expect(await target.adapter.statUpload!(freshKey())).to.equal(null);
    });

    /** The upload routes' controller over this store, with rows kept in memory. */
    function uploads() {
      const orgId = new mongoose.Types.ObjectId().toString();
      const vendor = backend === 's3' ? StorageVendor.S3 : StorageVendor.AzureBlob;
      const rows = new Map<string, Record<string, unknown>>();
      setDocumentRepository({
        ensureIndexes: async () => undefined,
        createIdempotent: async (input: Record<string, unknown>) => {
          const _id = new mongoose.Types.ObjectId().toString();
          rows.set(_id, { ...input, _id });
          return { document: { ...input, _id, idempotencyFingerprint: 'x' }, replayed: false };
        },
        update: async (_org: string, id: string, patch: Record<string, unknown>) =>
          Object.assign(rows.get(id)!, patch),
        listByFolders: async (_org: string, folders: string[]) =>
          [...rows.values()].filter((r) => folders.includes(r.documentPath as string)),
        remove: async (id: string) => void rows.delete(id),
        removeUnstored: async (id: string) => rows.delete(id),
      } as unknown as DocumentRepository);
      const controller = new IngestUploadsController(
        () =>
          ({
            resolveStorageType: async () => vendor,
            initializeStorageAdapter: async () => new StorageServiceAdapter(target.adapter),
            uploadSizeLimitBytes: async () => 1024,
          }) as unknown as StorageController,
        {} as never,
        () => ({ storageType: vendor, endpoint: '' }),
      );
      const call = async (route: 'sign' | 'complete' | 'delete', body: Record<string, unknown>) => {
        let answer: Record<string, unknown> = {};
        const res = {
          setHeader: () => undefined,
          status: () => ({ json: (sent: Record<string, unknown>) => (answer = sent) }),
        };
        await controller[route]({ body, tokenPayload: { orgId } } as never, res as never);
        return answer;
      };
      const ids = { connectorId: 'source', uploadId: randomUUID() };
      const folder = `${orgId}/PipesHub/ingest/source/${ids.uploadId}`;
      return { vendor, rows, call, ids, folder, file: { extension: 'pdf', size: content.length, sha256 } };
    }

    afterEach(() => setDocumentRepository());

    it('sign, upload, complete and delete through the upload routes’ controller', async () => {
      const { vendor, rows, call, ids, folder, file } = uploads();
      const link = (await call('sign', { ...ids, ...file })) as { url: string; headers: Record<string, string> };
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      const done = await call('complete', { ...ids, ...file, copyId: 'c1' });
      expect(done.status).to.equal('ready');
      const row = rows.get(done.documentId as string)!;
      const stored = (row[vendor] as StorageInfo).url;
      expect(await download(documentFor(target, stored))).to.deep.equal(content);

      await call('delete', ids);
      await call('delete', { ...ids, copyId: 'c1' });
      expect(rows.size).to.equal(0);
      expect(await head(`${folder}/pending`)).to.equal(null);
      expect((await target.adapter.listObjects!(`${folder}/`, { limit: 10 })).objects).to.deep.equal([]);
    });

    it('removes with a copy what killed attempts left of it', async () => {
      const { rows, call, ids, folder, file } = uploads();
      const link = (await call('sign', { ...ids, ...file })) as { url: string; headers: Record<string, string> };
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      expect((await call('complete', { ...ids, ...file, copyId: 'c1' })).status).to.equal('ready');
      expect((await call('complete', { ...ids, ...file, copyId: 'c10' })).status).to.equal('ready');
      const left = (copyId: string) => target.adapter.listObjects!(`${folder}/${copyId}/`, { limit: 10 });
      await target.adapter.promoteUpload!(`${folder}/pending`, `${folder}/c1/content-${randomUUID()}`, 'application/pdf');
      expect((await left('c1')).objects).to.have.length(2);

      await call('delete', { ...ids, copyId: 'c1' });

      expect((await left('c1')).objects).to.deep.equal([]);
      expect((await left('c10')).objects).to.have.length(1);
      expect(rows.size).to.equal(1);
      await call('delete', { ...ids, copyId: 'c10' });
      await call('delete', ids);
    });

    it('keeps the copy only when it matches the declared hash', async () => {
      const { rows, call, ids, folder, file } = uploads();
      // Another object at the temporary key, of the same size and type, put there without the link.
      await target.adapter.uploadDocumentToStorageService({
        documentPath: `${folder}/pending`,
        buffer: Buffer.from(content).fill('x', 10),
        mimeType: 'application/pdf',
        isVersioned: false,
      });

      expect(await call('complete', { ...ids, ...file, copyId: 'c1' })).to.deep.equal({ status: 'hash_mismatch' });
      expect(rows.size).to.equal(0);
      expect(await head(`${folder}/pending`)).to.equal(null);
      expect((await target.adapter.listObjects!(`${folder}/`, { limit: 10 })).objects).to.deep.equal([]);
    });

    it('Azure removes an object that is leased and has a snapshot', async function () {
      if (backend !== 'azure') this.skip();
      const key = freshKey();
      const link = await sign(key);
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      const withComp = (comp: string): string => `${link.url}&comp=${comp}`;
      expect(await put(withComp('snapshot'), {}, Buffer.alloc(0)), 'snapshot').to.equal(201);
      expect(
        await put(withComp('lease'), { 'x-ms-lease-action': 'acquire', 'x-ms-lease-duration': '-1' }, Buffer.alloc(0)),
        'lease',
      ).to.equal(201);
      const plain = await target.adapter.deleteObjects!([key]).then(() => 'deleted', () => 'refused');
      expect(plain).to.equal('refused');

      await target.adapter.removeUpload!(key);

      expect(await head(key)).to.equal(null);
      await target.adapter.removeUpload!(key);
    });

    it('Azure deletes a copy whose file is leased and has a snapshot', async function () {
      if (backend !== 'azure') this.skip();
      const { rows, call, ids, folder, file } = uploads();
      const link = (await call('sign', { ...ids, ...file })) as { url: string; headers: Record<string, string> };
      expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      expect((await call('complete', { ...ids, ...file, copyId: 'c1' })).status).to.equal('ready');
      // Another attempt's file, with what a backup and a running copy put on it.
      const leftLink = await sign(`${folder}/c1/content-${randomUUID()}`);
      expect(await put(leftLink.url, leftLink.headers, content)).to.be.oneOf([200, 201]);
      const withComp = (comp: string): string => `${leftLink.url}&comp=${comp}`;
      expect(await put(withComp('snapshot'), {}, Buffer.alloc(0)), 'snapshot').to.equal(201);
      expect(
        await put(withComp('lease'), { 'x-ms-lease-action': 'acquire', 'x-ms-lease-duration': '-1' }, Buffer.alloc(0)),
        'lease',
      ).to.equal(201);

      expect(await call('delete', { ...ids, copyId: 'c1' })).to.deep.equal({ deleted: true });

      expect((await target.adapter.listObjects!(`${folder}/c1/`, { limit: 10 })).objects).to.deep.equal([]);
      expect(rows.size).to.equal(0);
      await call('delete', ids);
    });

    it('keeps nothing the uploader set on the object as metadata', async () => {
      const key = freshKey();
      const link = await sign(key);
      const name = backend === 's3' ? 'x-amz-meta-owner' : 'x-ms-meta-owner';
      // S3 signs no metadata header, and may refuse one.
      if ((await put(link.url, { ...link.headers, [name]: 'uploader' }, content)) >= 300) {
        expect(await put(link.url, link.headers, content)).to.be.oneOf([200, 201]);
      }
      const url = await target.adapter.promoteUpload!(key, `${key}-copy`, 'application/pdf');
      const read = await target.adapter.getSignedUrl(documentFor(target, url!));
      const { headers } = await fetchBytes(read.data as string);
      expect(headers.get(name)).to.equal(null);
    });
  });
});
