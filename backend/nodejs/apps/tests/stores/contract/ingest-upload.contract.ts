/**
 * What the upload routes rely on in every DocumentRepository: a copy that says "ready" has its file, whatever became of
 * the attempts before it. The real controller over the store's own rows; the files are kept in memory.
 */
import { createHash } from 'crypto';
import { expect } from 'chai';
import sinon from 'sinon';
import { setDocumentRepository, type DocumentRepository, type DocumentRow } from '../../../src/libs/repositories/document';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import type { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { StorageServiceAdapter } from '../../../src/modules/storage/adapter/base-storage.adapter';
import { IngestUploadsController } from '../../../src/modules/storage/controllers/ingest-uploads.controller';
import type { StorageController } from '../../../src/modules/storage/controllers/storage.controller';
import type { StorageServiceInterface } from '../../../src/modules/storage/services/storage.service';
import { StorageVendor } from '../../../src/modules/storage/types/storage.service.types';
import { UPLOAD_LEASE_MS } from '../../../src/modules/storage/utils/idempotency';

const CONTENT = Buffer.from('%PDF-1.7 the renewal of the contract');
const lost = (): never => {
  throw new Error('connection lost');
};

export function describeIngestUploadContract(repo: DocumentRepository, newId: () => string): void {
  describe('upload attempts', () => {
    let org: string;
    let files: Map<string, Buffer>;
    /** Runs before each copy; may wait, or throw. */
    let beforeCopy: () => Promise<void> | void;
    let clock: sinon.SinonFakeTimers;

    const asOrg = <T>(fn: () => Promise<T>): Promise<T> =>
      runWithOrgContext(makeOrgContext({ orgId: org, userId: newId(), kind: 'user', source: 'jwt' }), fn);
    const folder = (): string => `${org}/PipesHub/ingest/source/u1`;
    const copies = (): string[] => [...files.keys()].filter((key) => key.startsWith(`${folder()}/c1/`));

    /** The answer's body, or the status of the refusal. */
    const complete = (): Promise<Record<string, unknown>> =>
      asOrg(async () => {
        const adapter = new StorageServiceAdapter({
          statUpload: async (key: string) => files.get(key)?.length ?? null,
          inspectUpload: async (key: string) => {
            const data = files.get(key);
            return data ? { size: data.length, sha256: createHash('sha256').update(data).digest('hex'), head: data } : null;
          },
          promoteUpload: async (from: string, to: string) => {
            await beforeCopy();
            files.set(to, files.get(from)!);
            return `https://bucket.s3.us-east-1.amazonaws.com/${to}`;
          },
          removeUpload: async (key: string) => void files.delete(key),
        } as unknown as StorageServiceInterface);
        const controller = new IngestUploadsController(
          () =>
            ({
              resolveStorageType: async () => StorageVendor.S3,
              initializeStorageAdapter: async () => adapter,
              uploadSizeLimitBytes: async () => 1024,
            }) as unknown as StorageController,
          {} as KeyValueStoreService,
          () => ({ storageType: StorageVendor.S3, endpoint: '' }),
        );
        let answer: Record<string, unknown> = {};
        const res = { setHeader: () => undefined, status: () => ({ json: (sent: Record<string, unknown>) => (answer = sent) }) };
        const body = {
          connectorId: 'source', uploadId: 'u1', copyId: 'c1', extension: 'pdf', size: CONTENT.length,
          sha256: createHash('sha256').update(CONTENT).digest('hex'),
        };
        try {
          await controller.complete({ body, tokenPayload: { orgId: org } } as never, res as never);
        } catch (error) {
          answer = { refused: (error as { statusCode?: number }).statusCode };
        }
        return answer;
      });

    /** The same request once more is ready, and its row names the only file there is. */
    const expectSound = async (): Promise<void> => {
      const last = await complete();
      expect(last.status, JSON.stringify(last)).to.equal('ready');
      const row = (await asOrg(() => repo.get(org, last.documentId as string))) as DocumentRow;
      expect(copies()).to.have.length(1);
      expect(row.s3?.url).to.match(new RegExp(`${copies()[0]}$`));
      expect(await asOrg(() => repo.listByFolders(org, [`${folder()}/c1`]))).to.have.length(1);
    };

    /** The first attempt stops before its copy until `goOn`. */
    const stopFirst = async () => {
      let goOn!: () => void;
      const held = new Promise<void>((resolve) => (goOn = resolve));
      let begun!: () => void;
      const started = new Promise<void>((resolve) => (begun = resolve));
      beforeCopy = () => {
        beforeCopy = () => undefined;
        begun();
        return held;
      };
      const slow = complete();
      await started;
      clock.tick(UPLOAD_LEASE_MS + 1);
      return { slow, goOn };
    };

    beforeEach(() => {
      org = newId();
      files = new Map([[`${folder()}/pending`, CONTENT]]);
      beforeCopy = () => undefined;
      setDocumentRepository(repo);
      clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] });
    });
    afterEach(() => {
      sinon.restore();
      setDocumentRepository();
    });

    it('a late first attempt harms nothing of the one that took over', async () => {
      const { slow, goOn } = await stopFirst();
      expect((await complete()).status).to.equal('ready');
      goOn();
      expect(await slow).to.deep.equal({ refused: 409 });
      await expectSound();
    });

    it('nor of a third one, made after the second had failed', async () => {
      const { slow, goOn } = await stopFirst();
      beforeCopy = lost;
      expect(await complete()).to.deep.equal({ refused: 503 });
      beforeCopy = () => undefined;
      expect((await complete()).status).to.equal('ready');
      goOn();
      await slow;
      await expectSound();
    });

    it('a finish that was stored although its answer was lost keeps its file', async () => {
      const update = repo.update.bind(repo);
      setDocumentRepository(
        new Proxy(repo, {
          get: (target, prop) =>
            prop === 'update'
              ? async (...args: Parameters<DocumentRepository['update']>) => {
                  await update(...args);
                  lost();
                }
              : (Reflect.get(target, prop) as unknown),
        }),
      );
      expect(await complete()).to.deep.equal({ refused: 503 });
      setDocumentRepository(repo);
      expect(copies()).to.have.length(1);
      await expectSound();
    });

    it('a finish that was not stored leaves neither row nor file', async () => {
      setDocumentRepository(
        new Proxy(repo, { get: (target, prop) => (prop === 'update' ? lost : (Reflect.get(target, prop) as unknown)) }),
      );
      expect(await complete()).to.deep.equal({ refused: 503 });
      setDocumentRepository(repo);
      expect(copies()).to.deep.equal([]);
      expect(await asOrg(() => repo.listByFolders(org, [`${folder()}/c1`]))).to.deep.equal([]);
      await expectSound();
    });
  });
}
