/// <reference types="mocha" />
import { expect } from 'chai';
import express from 'express';
import multer from 'multer';
import { AddressInfo } from 'net';
import { Server } from 'http';

import {
  createChatCompletion,
  createResponse,
} from '../../../src/modules/openai_compat/controller/openai_compat.controller';
import {
  createFile,
  fileContent,
  listFiles,
  removeFile,
  retrieveFile,
} from '../../../src/modules/openai_compat/controller/files.controller';
import {
  createFileBatch,
  createVectorStore,
  createVectorStoreFile,
  listVectorStoreFiles,
  modifyVectorStore,
  removeVectorStore,
  removeVectorStoreFile,
  retrieveFileBatch,
  retrieveVectorStore,
  retrieveVectorStoreFile,
} from '../../../src/modules/openai_compat/controller/vector-stores.controller';
import { listProjects, projectObject } from '../../../src/modules/openai_compat/controller/projects.controller';
import {
  attachedFileIds,
  fileSearchStoreIds,
  kbIdFromVectorStoreId,
  recordIdFromFileId,
} from '../../../src/modules/openai_compat/utils/openai-format';
import {
  fileObject,
  listPage,
  listParams,
  vectorStoreObject,
} from '../../../src/modules/openai_compat/utils/openai-objects';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';

const file = (recordId: string, indexingStatus = 'COMPLETED') => ({
  recordId,
  filename: `${recordId}.md`,
  bytes: 10,
  createdAt: 5000,
  indexingStatus,
  kbId: 'kb',
});

describe('openai_compat resource shapes', () => {
  it('maps record and collection ids both ways and rejects ids we did not issue', () => {
    expect(recordIdFromFileId('file-abc-123')).to.equal('abc-123');
    expect(recordIdFromFileId('file-../x')).to.equal(null);
    expect(recordIdFromFileId('abc')).to.equal(null);
    expect(kbIdFromVectorStoreId('vs_kb-1')).to.equal('kb-1');
    expect(kbIdFromVectorStoreId('vs_a/b')).to.equal(null);
  });

  it('builds file and vector store objects from records', () => {
    expect(fileObject(file('r1', 'FAILED'), 'assistants')).to.include({
      id: 'file-r1',
      object: 'file',
      purpose: 'assistants',
      status: 'error',
      created_at: 5,
    });
    const store = vectorStoreObject(
      { id: 'kb', name: 'Docs', createdAt: 1000, updatedAt: 3000 },
      [file('a'), file('b', 'QUEUED'), file('c', 'FAILED')],
    );
    expect(store).to.include({ id: 'vs_kb', status: 'in_progress', usage_bytes: 30, last_active_at: 3 });
    expect(store.file_counts).to.deep.equal({ in_progress: 1, completed: 1, failed: 1, cancelled: 0, total: 3 });
  });

  it('pages lists with limit, after, before and order', () => {
    const items = ['a', 'b', 'c', 'd'].map((id) => ({ id }));
    const page = listPage(items, listParams({ limit: '2', after: 'a' }, 20, 100));
    expect(page).to.deep.include({ first_id: 'b', last_id: 'c', has_more: true });
    expect(listPage(items, listParams({ order: 'asc', limit: '1' }, 20, 100)).first_id).to.equal('d');
    expect(listPage(items, listParams({ before: 'c' }, 20, 100)).data).to.deep.equal([{ id: 'a' }, { id: 'b' }]);
    expect(listParams({ limit: '999' }, 20, 100).limit).to.equal(100);
  });

  it('reads files from message parts and stores from file_search tools', () => {
    expect(
      attachedFileIds([
        { role: 'user', content: [{ type: 'text', text: 'x' }, { type: 'file', file: { file_id: 'file-1' } }] },
        { role: 'user', content: [{ type: 'input_file', file_id: 'file-2' }, { type: 'input_file', file_data: 'b64' }] },
        { role: 'user', content: 'plain' },
      ]),
    ).to.deep.equal(['file-1', 'file-2']);
    expect(
      fileSearchStoreIds([{ type: 'web_search' }, { type: 'file_search', vector_store_ids: ['vs_a', 'vs_b'] }]),
    ).to.deep.equal(['vs_a', 'vs_b']);
  });

  it('maps a project to an organization.project', () => {
    expect(
      projectObject({ _id: 'p1', name: 'Launch', createdAt: '1970-01-01T00:00:10.000Z', isArchived: true, updatedAt: 20000 }),
    ).to.deep.equal({ id: 'p1', object: 'organization.project', name: 'Launch', created_at: 10, archived_at: 20, status: 'archived' });
  });
});

describe('openai_compat files, vector stores and projects against a fake collection API', () => {
  const CONV = '0123456789abcdef01234567';
  const PROJECT = 'aaaaaaaaaaaaaaaaaaaaaaaa';
  let upstream: Server;
  let api: Server;
  let base = '';
  const kbs = new Map<string, { id: string; name: string; createdAtTimestamp: number; owner: boolean }>();
  const records = new Map<string, { id: string; kbId: string; name: string; ext: string; bytes: Buffer; mime: string; status: string; folder?: string }>();
  const deleteCalls: string[] = [];
  let listingLags = false;
  /** How many listings to come still answer without any file. */
  let staleListings = 0;
  let brokenRead: string | null = null;
  let brokenStream: string | null = null;
  /** The ids whose content was asked for. */
  const streamed: string[] = [];
  /** False when the storage cannot name the version of a file, as while it is being written. */
  let tagged = true;
  /** Runs once the content of this file was sent. */
  let afterStream: { id: string; run: () => void } | null = null;
  const chatBodies: any[] = [];
  let seq = 0;

  before(async () => {
    const fake = express();
    fake.use(express.json());
    const up = multer({ storage: multer.memoryStorage() });
    fake.get('/api/v1/knowledgeBase', (req, res) => {
      const search = typeof req.query.search === 'string' ? req.query.search : '';
      const owned = req.query.permissions === 'OWNER';
      res.json({
        knowledgeBases: [...kbs.values()]
          .filter((kb) => (search === '' || kb.name.includes(search)) && (!owned || kb.owner))
          .map((kb) => ({ id: kb.id, name: kb.name, createdAtTimestamp: kb.createdAtTimestamp })),
        pagination: { hasNext: false },
      });
    });
    fake.post('/api/v1/knowledgeBase', (req, res) => {
      const id = `kb${++seq}`;
      kbs.set(id, { id, name: req.body.kbName, createdAtTimestamp: 1000 + seq, owner: true });
      res.json({ id, name: req.body.kbName, createdAtTimestamp: 1000 + seq });
    });
    fake.get('/api/v1/knowledgeBase/knowledge-hub/nodes/app/:kbId', (req, res) => {
      const behind = listingLags || staleListings-- > 0;
      res.json({
        items: [...records.values()]
          .filter((r) => r.kbId === req.params.kbId && !behind)
          .map((r) => ({ id: r.id, name: r.name, extension: r.ext, nodeType: 'record', recordType: 'FILE', sizeInBytes: r.bytes.length, createdAt: 2000, indexingStatus: r.status,
            parent: r.folder ? { id: `folder-${r.folder}`, nodeType: 'folder', name: r.folder } : { id: r.kbId, nodeType: 'app', name: kbs.get(r.kbId)?.name } })),
        pagination: { hasNext: false },
      });
    });
    fake.get('/api/v1/knowledgeBase/record/:id', (req, res) => {
      const r = records.get(req.params.id);
      if (brokenRead === req.params.id) return void res.status(503).json({ error: { message: 'Try again later' } });
      if (!r) return void res.status(404).json({ error: { message: 'Record not found' } });
      res.json({ record: { recordName: r.name, sizeInBytes: r.bytes.length, createdAtTimestamp: 2000, indexingStatus: r.status, mimeType: r.mime }, knowledgeBase: { id: r.kbId } });
    });
    fake.get('/api/v1/knowledgeBase/:kbId', (req, res) => {
      const kb = kbs.get(req.params.kbId);
      if (!kb) return void res.status(404).json({ error: { message: 'Not found' } });
      res.json({ id: kb.id, name: kb.name, createdAtTimestamp: kb.createdAtTimestamp });
    });
    fake.put('/api/v1/knowledgeBase/:kbId', (req, res) => {
      kbs.get(req.params.kbId)!.name = req.body.kbName;
      res.json({});
    });
    fake.delete('/api/v1/knowledgeBase/:kbId', (req, res) => {
      kbs.delete(req.params.kbId);
      res.json({});
    });
    fake.delete('/api/v1/knowledgeBase/record/:id', (req, res) => {
      deleteCalls.push(req.params.id);
      records.delete(req.params.id);
      res.json({});
    });
    fake.get('/api/v1/knowledgeBase/stream/record/:id', (req, res) => {
      const r = records.get(req.params.id)!;
      streamed.push(r.id);
      if (brokenStream === r.id) return void res.status(502).json({ error: 'Storage did not answer' });
      const etag = `"${r.id}-${r.bytes.toString('base64url')}"`;
      const asked = req.headers['if-none-match'] !== undefined || req.headers['x-record-content-open'] === '1';
      if (asked && tagged) res.setHeader('etag', etag);
      if (tagged && req.headers['if-none-match'] === etag) return void res.status(304).end();
      res.setHeader('content-type', r.mime);
      res.end(r.bytes);
      if (afterStream?.id === r.id) {
        afterStream.run();
        afterStream = null;
      }
    });
    // As the real collection has it: a path makes folders, and one place holds a name once.
    const intoFolder: express.RequestHandler = (req, res, next) => {
      const path = String(JSON.parse(req.body.files_metadata)[0].file_path).split('/');
      const leaf = path.pop()!;
      const folder = path.join('/') || undefined;
      const f = (req.files as Express.Multer.File[])[0]!;
      const name = leaf.slice(0, leaf.lastIndexOf('.'));
      const taken = [...records.values()].some((r) => r.kbId === req.params.kbId && r.folder === folder && r.name === name && r.mime === f.mimetype);
      if (taken) {
        res.writeHead(200, { 'Content-Type': 'text/event-stream' });
        return void res.end(`event: file:failed\ndata: ${JSON.stringify({ recordId: `rec${++seq}`, errors: ['name taken'], reason: 'DUPLICATE_NAME' })}\n\nevent: done\ndata: {}\n\n`);
      }
      f.originalname = leaf;
      next();
      const added = records.get(`rec${seq}`);
      if (added) added.folder = folder;
    };
    fake.post('/api/v1/knowledgeBase/:kbId/upload', up.array('files'), intoFolder, (req, res) => {
      const f = (req.files as Express.Multer.File[])[0]!;
      const id = `rec${++seq}`;
      const dot = f.originalname.lastIndexOf('.');
      if (f.originalname.endsWith('.exe')) {
        // As the upload route says it: the reasons are a list.
        res.writeHead(200, { 'Content-Type': 'text/event-stream' });
        res.end(`event: file:failed\ndata: ${JSON.stringify({ fileName: f.originalname, errors: ['Files of this type are not supported'], stage: 'upload' })}\n\nevent: done\ndata: {}\n\n`);
        return;
      }
      records.set(id, { id, kbId: req.params.kbId!, name: f.originalname.slice(0, dot), ext: f.originalname.slice(dot + 1), bytes: f.buffer, mime: f.mimetype, status: 'COMPLETED' });
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.end(`event: file:succeeded\ndata: ${JSON.stringify({ recordId: id })}\n\nevent: done\ndata: {}\n\n`);
    });
    fake.get('/api/v1/projects', (_req, res) => {
      res.json({ projects: [{ _id: PROJECT, name: 'Launch', createdAt: 1000 }], pagination: { hasNext: false } });
    });
    fake.post(/\/api\/v1\/conversations(\/.*)?\/stream$/, (req, res) => {
      chatBodies.push(req.body);
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.write(`event: CUSTOM\ndata: ${JSON.stringify({ type: 'CUSTOM', name: 'conversation_created', value: { conversationId: CONV } })}\n\n`);
      res.end(`event: RUN_FINISHED\ndata: ${JSON.stringify({ type: 'RUN_FINISHED', result: { conversation: { _id: CONV, messages: [{ messageType: 'bot_response', content: 'ok', citations: [] }] } } })}\n\n`);
    });
    upstream = await new Promise<Server>((r) => {
      const s = fake.listen(0, '127.0.0.1', () => r(s));
    });
    const deps = {
      appConfig: { esBackend: `http://127.0.0.1:${(upstream.address() as AddressInfo).port}`, frontendUrl: 'https://app.test' } as any,
      readModels: async () => ({ llm: [{ modelKey: 'k', provider: 'openAI', isDefault: true, configuration: { model: 'gpt-5' } }] }),
    };
    const app = express();
    app.use(express.json());
    const u = multer({ storage: multer.memoryStorage() });
    app.post('/files', u.single('file'), createFile(deps));
    app.get('/files', listFiles(deps));
    app.get('/files/:fileId', retrieveFile(deps));
    app.get('/files/:fileId/content', fileContent(deps));
    app.delete('/files/:fileId', removeFile(deps));
    app.get('/vector_stores/:vectorStoreId', retrieveVectorStore(deps));
    app.post('/vector_stores/:vectorStoreId', modifyVectorStore(deps));
    app.delete('/vector_stores/:vectorStoreId', removeVectorStore(deps));
    app.delete('/vector_stores/:vectorStoreId/files/:fileId', removeVectorStoreFile(deps));
    app.post('/vector_stores', createVectorStore(deps));
    app.post('/vector_stores/:vectorStoreId/files', createVectorStoreFile(deps));
    app.get('/vector_stores/:vectorStoreId/files', listVectorStoreFiles(deps));
    app.get('/vector_stores/:vectorStoreId/files/:fileId', retrieveVectorStoreFile(deps));
    app.post('/vector_stores/:vectorStoreId/file_batches', createFileBatch(deps));
    app.get('/vector_stores/:vectorStoreId/file_batches/:batchId', retrieveFileBatch(deps));
    app.get('/organization/projects', listProjects(deps));
    app.post('/chat/completions', createChatCompletion(deps));
    app.post('/responses', createResponse(deps));
    api = await new Promise<Server>((r) => {
      const s = app.listen(0, '127.0.0.1', () => r(s));
    });
    base = `http://127.0.0.1:${(api.address() as AddressInfo).port}`;
  });

  after(() => {
    api.close();
    upstream.close();
  });

  // The calls to our own API go through upstreamFetch, which sends only to a registered PipesHub service. The registry is
  // global to the mocha worker, so each test registers the fake and clears it after.
  beforeEach(() => registerUpstreams({ nodejs: [`http://127.0.0.1:${(upstream.address() as AddressInfo).port}`] }));
  afterEach(() => registerUpstreams({}));

  const json = (method: string, path: string, body?: unknown, headers: Record<string, string> = {}) =>
    fetch(`${base}${path}`, {
      method,
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer t', ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  const upload = async (name: string, text: string) => {
    const form = new FormData();
    form.append('purpose', 'assistants');
    form.append('file', new Blob([text], { type: 'text/markdown' }), name);
    return (await fetch(`${base}/files`, { method: 'POST', headers: { Authorization: 'Bearer t' }, body: form })).json();
  };

  it('uploads into one owned files collection, created once, and lists, reads and downloads the file', async () => {
    kbs.set('shared', { id: 'shared', name: 'OpenAI API files', createdAtTimestamp: 1, owner: false });
    const a = await upload('a.md', 'alpha');
    const b = await upload('b.md', 'beta');
    expect(a).to.include({ object: 'file', filename: 'a.md', purpose: 'assistants', bytes: 5 });
    const filesKbs = [...kbs.values()].filter((k) => k.name === 'OpenAI API files' && k.owner);
    expect(filesKbs).to.have.length(1);
    expect(records.get(recordIdFromFileId(b.id)!)!.kbId).to.equal(filesKbs[0]!.id);
    const list = await (await json('GET', '/files')).json();
    expect(list.data.map((f: any) => f.id).sort()).to.deep.equal([a.id, b.id].sort());
    expect((await (await json('GET', `/files/${a.id}`)).json()).filename).to.equal('a.md');
    expect(await (await json('GET', `/files/${a.id}/content`)).text()).to.equal('alpha');
    expect((await json('GET', '/files/not-ours')).status).to.equal(404);
  });

  it('says why a file was refused', async () => {
    const refused = await upload('setup.exe', 'x');
    expect(refused.error.message).to.equal('Files of this type are not supported');
  });

  it('copies a file into a new vector store and finds it again by its original id', async () => {
    const f = await upload('c.md', 'gamma');
    const vs = await (await json('POST', '/vector_stores', { name: 'Store', file_ids: [f.id] })).json();
    expect(vs).to.include({ object: 'vector_store', name: 'Store' });
    expect(vs.file_counts.total).to.equal(1);
    const kbId = kbIdFromVectorStoreId(vs.id)!;
    const copies = [...records.values()].filter((r) => r.kbId === kbId);
    expect(copies).to.have.length(1);
    expect(copies[0]!.bytes.toString()).to.equal('gamma');
    const got = await (await json('GET', `/vector_stores/${vs.id}/files/${f.id}`)).json();
    expect(got).to.include({ id: f.id, object: 'vector_store.file', status: 'completed', vector_store_id: vs.id });
    // Adding it again does not copy it twice.
    await json('POST', `/vector_stores/${vs.id}/files`, { file_id: f.id });
    expect([...records.values()].filter((r) => r.kbId === kbId)).to.have.length(1);
    const batch = await (await json('POST', `/vector_stores/${vs.id}/file_batches`, { file_ids: [f.id] })).json();
    expect(batch).to.include({ object: 'vector_store.files_batch', status: 'completed' });
    const again = await (await json('GET', `/vector_stores/${vs.id}/file_batches/${batch.id}`)).json();
    expect(again.file_counts).to.include({ completed: 1, total: 1 });
    expect((await json('POST', `/vector_stores/${vs.id}/files`, { file_id: 'nope' })).status).to.equal(400);
  });

  describe('files that share a name', () => {
    const inKb = (kbId: string) => [...records.values()].filter((r) => r.kbId === kbId);
    const texts = (vsId: string) => inKb(kbIdFromVectorStoreId(vsId)!).map((r) => r.bytes.toString()).sort();
    const newStore = async (fileIds: string[] = []) =>
      (await json('POST', '/vector_stores', { name: 'Same names', file_ids: fileIds })).json();
    /** A file kept in a place of its own, as in another collection. */
    const place = (text: string, name = 'same', kbId = `place${++seq}`) => {
      const id = `rec${++seq}`;
      records.set(id, { id, kbId, name, ext: 'md', bytes: Buffer.from(text), mime: 'text/markdown', status: 'COMPLETED' });
      return `file-${id}`;
    };
    const add = (vsId: string, fileId: string) => json('POST', `/vector_stores/${vsId}/files`, { file_id: fileId });
    const get = (vsId: string, fileId: string) => json('GET', `/vector_stores/${vsId}/files/${fileId}`);
    const remove = (vsId: string, fileId: string) => json('DELETE', `/vector_stores/${vsId}/files/${fileId}`);

    beforeEach(() => {
      deleteCalls.length = 0;
      streamed.length = 0;
    });
    afterEach(() => {
      listingLags = false;
      staleListings = 0;
      brokenRead = null;
      brokenStream = null;
      tagged = true;
      afterStream = null;
    });

    it('adds both files of the same name and size, and deletes only the one asked for', async () => {
      const [one, two] = [place('text1'), place('text2')];
      const vs = await newStore();
      expect((await add(vs.id, one)).status).to.equal(200);
      expect((await get(vs.id, two)).status).to.equal(404);
      expect((await remove(vs.id, two)).status).to.equal(404);
      expect((await add(vs.id, two)).status).to.equal(200);
      expect(texts(vs.id)).to.deep.equal(['text1', 'text2']);
      expect((await remove(vs.id, two)).status).to.equal(200);
      expect(texts(vs.id)).to.deep.equal(['text1']);
      expect((await get(vs.id, two)).status).to.equal(404);
      expect((await get(vs.id, one)).status).to.equal(200);
    });

    it('keeps two files with the same name and the same content apart', async () => {
      const [one, two] = [place('equal'), place('equal')];
      const vs = await newStore([one]);
      const [first] = inKb(kbIdFromVectorStoreId(vs.id)!);
      expect((await get(vs.id, two)).status).to.equal(404);
      expect((await remove(vs.id, two)).status).to.equal(404);
      await add(vs.id, two);
      await add(vs.id, two);
      expect(texts(vs.id)).to.deep.equal(['equal', 'equal']);
      expect((await remove(vs.id, two)).status).to.equal(200);
      expect(inKb(kbIdFromVectorStoreId(vs.id)!).map((r) => r.id)).to.deep.equal([first!.id]);
    });

    it('takes files of the same name and other sizes, in a new store and in a batch', async () => {
      const ids = [place('a'), place('bb'), place('cc')];
      const vs = await newStore(ids.slice(0, 2));
      expect(vs.file_counts.total).to.equal(2);
      const batch = await (await json('POST', `/vector_stores/${vs.id}/file_batches`, { file_ids: ids })).json();
      expect(batch.file_counts).to.include({ completed: 3, failed: 0, total: 3 });
      expect(texts(vs.id)).to.deep.equal(['a', 'bb', 'cc']);
      await remove(vs.id, ids[2]!);
      const after = await (await json('GET', `/vector_stores/${vs.id}/file_batches/${batch.id}`)).json();
      expect(after.file_counts).to.include({ completed: 2, failed: 1, total: 3 });
    });

    it('counts the files of a new batch before the listing shows them', async () => {
      const id = place('late');
      const vs = await newStore();
      listingLags = true;
      const batch = await (await json('POST', `/vector_stores/${vs.id}/file_batches`, { file_ids: [id] })).json();
      expect(batch).to.include({ status: 'completed' });
    });

    it('adds a file once when it is added twice before the listing shows it', async () => {
      const id = place('twice');
      const vs = await newStore([id]);
      staleListings = 1;
      const again = await add(vs.id, id);
      expect(again.status).to.equal(200);
      expect(await again.json()).to.include({ id, status: 'completed' });
      const other = place('at once', 'other');
      const both = await Promise.all([add(vs.id, other), add(vs.id, other)]);
      expect(both.map((r) => r.status)).to.deep.equal([200, 200]);
      expect(texts(vs.id)).to.deep.equal(['at once', 'twice']);
    });

    it('asks to try again when the listing does not show the file yet', async () => {
      const id = place('behind');
      const vs = await newStore([id]);
      listingLags = true;
      const again = await add(vs.id, id);
      expect(again.status).to.equal(409);
      const { error } = await again.json();
      expect(error).to.include({ code: 'conflict' });
      expect(error.message).to.contain('Try again in a few seconds');
      listingLags = false;
      expect(texts(vs.id)).to.deep.equal(['behind']);
      expect((await add(vs.id, id)).status).to.equal(200);
    });

    it('finds and deletes the copy of a file whose name the collection stores differently', async () => {
      for (const name of ['plan 1/2', ' Padded']) {
        const id = place('odd', name);
        const vs = await newStore([id]);
        const [copy] = inKb(kbIdFromVectorStoreId(vs.id)!);
        copy!.name = copy!.name.trim();
        expect(copy).to.include({ folder: id });
        expect((await get(vs.id, id)).status).to.equal(200);
        expect((await remove(vs.id, id)).status).to.equal(200);
        expect(deleteCalls.pop()).to.equal(copy!.id);
      }
    });

    it('finds a renamed copy, and deletes it only by its own id', async () => {
      const id = place('text');
      const vs = await newStore([id]);
      const [copy] = inKb(kbIdFromVectorStoreId(vs.id)!);
      copy!.name = 'renamed';
      expect((await get(vs.id, id)).status).to.equal(200);
      expect((await add(vs.id, id)).status).to.equal(200);
      expect(texts(vs.id)).to.deep.equal(['text']);
      expect((await remove(vs.id, id)).status).to.equal(409);
      expect(deleteCalls).to.deep.equal([]);
      expect((await remove(vs.id, `file-${copy!.id}`)).status).to.equal(200);
    });

    it('does not take a store named like a file id for the folder of a copy', async () => {
      const id = place('named');
      const vs = await newStore();
      const kbId = kbIdFromVectorStoreId(vs.id)!;
      kbs.get(kbId)!.name = id;
      place('other', 'other', kbId);
      expect((await get(vs.id, id)).status).to.equal(404);
      expect((await remove(vs.id, id)).status).to.equal(404);
    });

    describe('with another file in the folder of a copy', () => {
      const putInFolder = (vsId: string, folder: string, text: string, name: string) => {
        const id = place(text, name, kbIdFromVectorStoreId(vsId)!);
        records.get(recordIdFromFileId(id)!)!.folder = folder;
        return id;
      };

      it('deletes the copy and leaves the other file', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        putInFolder(vs.id, id, 'other', 'other');
        expect((await remove(vs.id, id)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['other']);
      });

      it('does not take the other file for the copy once the copy is gone', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        records.delete(inKb(kbIdFromVectorStoreId(vs.id)!)[0]!.id);
        putInFolder(vs.id, id, 'other', 'other');
        expect((await remove(vs.id, id)).status).to.equal(404);
        expect(deleteCalls).to.deep.equal([]);
        expect((await get(vs.id, id)).status).to.equal(404);
        expect((await add(vs.id, id)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['mine', 'other']);
      });

      it('neither deletes nor returns a file with other content that has the name of the copy', async () => {
        for (const text of ['theirs, longer', 'yours']) {
          const id = place('mine!');
          const vs = await newStore([id]);
          records.delete(inKb(kbIdFromVectorStoreId(vs.id)!)[0]!.id);
          const other = putInFolder(vs.id, id, text, 'same');
          expect((await remove(vs.id, id)).status).to.equal(409);
          expect(deleteCalls).to.deep.equal([]);
          const again = await add(vs.id, id);
          expect(again.status).to.equal(409);
          expect((await again.json()).error).to.include({ code: 'conflict' }).and.to.have.property('message').that.contains(other);
          expect(texts(vs.id)).to.deep.equal([text]);
          // Without that file the add works again.
          expect((await remove(vs.id, other)).status).to.equal(200);
          expect((await add(vs.id, id)).status).to.equal(200);
          expect(texts(vs.id)).to.deep.equal(['mine!']);
          deleteCalls.length = 0;
        }
      });

      it('returns the renamed copy on add, not the file that took its name', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        inKb(kbIdFromVectorStoreId(vs.id)!)[0]!.name = 'renamed';
        putInFolder(vs.id, id, 'theirs', 'same');
        expect((await add(vs.id, id)).status).to.equal(200);
        expect((await remove(vs.id, id)).status).to.equal(409);
        expect(texts(vs.id)).to.deep.equal(['mine', 'theirs']);
      });

      it('deletes nothing when the original file changed since it was added', async () => {
        const id = place('first');
        const vs = await newStore([id]);
        records.get(recordIdFromFileId(id)!)!.bytes = Buffer.from('later');
        expect((await remove(vs.id, id)).status).to.equal(409);
        expect((await add(vs.id, id)).status).to.equal(409);
        expect((await get(vs.id, id)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['first']);
      });

      it('deletes nothing when the copy is replaced while it is compared', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        const [copy] = inKb(kbIdFromVectorStoreId(vs.id)!);
        afterStream = { id: copy!.id, run: () => { copy!.bytes = Buffer.from('new!'); } };
        expect((await remove(vs.id, id)).status).to.equal(409);
        expect(texts(vs.id)).to.deep.equal(['new!']);
      });

      it('deletes nothing when a file cannot be read, or its version is not known', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        const [copy] = inKb(kbIdFromVectorStoreId(vs.id)!);
        for (const unreadable of [recordIdFromFileId(id)!, copy!.id]) {
          brokenStream = unreadable;
          expect((await remove(vs.id, id)).status).to.equal(409);
        }
        brokenStream = null;
        tagged = false;
        expect((await remove(vs.id, id)).status).to.equal(409);
        expect(deleteCalls).to.deep.equal([]);
        tagged = true;
        expect((await remove(vs.id, id)).status).to.equal(200);
      });

      it('deletes nothing when two files there have the name of the copy', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        putInFolder(vs.id, id, 'twin', 'same');
        expect((await remove(vs.id, id)).status).to.equal(409);
        expect(deleteCalls).to.deep.equal([]);
      });

      it('deletes nothing when the original file is gone', async () => {
        const id = place('mine');
        const vs = await newStore([id]);
        records.delete(recordIdFromFileId(id)!);
        expect((await get(vs.id, id)).status).to.equal(200);
        expect((await add(vs.id, id)).status).to.equal(404);
        expect((await remove(vs.id, id)).status).to.equal(409);
        expect(deleteCalls).to.deep.equal([]);
      });
    });

    describe('with a copy that does not record its file id', () => {
      it('reads it and polls a batch of it without a download', async () => {
        const ids = [place('older'), place('elder', 'second')];
        const vs = await newStore();
        const kbId = kbIdFromVectorStoreId(vs.id)!;
        place('older', 'same', kbId);
        place('elder', 'second', kbId);
        const batch = await (await json('POST', `/vector_stores/${vs.id}/file_batches`, { file_ids: ids })).json();
        streamed.length = 0;
        for (let i = 0; i < 5; i++) {
          expect((await get(vs.id, ids[0]!)).status).to.equal(200);
          const polled = await (await json('GET', `/vector_stores/${vs.id}/file_batches/${batch.id}`)).json();
          expect(polled.file_counts).to.include({ completed: 2, failed: 0, total: 2 });
        }
        expect(streamed).to.deep.equal([]);
      });

      it('finds it by name and size, and deletes it only by its own id', async () => {
        const one = place('older');
        const vs = await newStore();
        const copy = place('older', 'same', kbIdFromVectorStoreId(vs.id)!);
        expect((await get(vs.id, one)).status).to.equal(200);
        const refused = await remove(vs.id, one);
        expect(refused.status).to.equal(409);
        expect((await refused.json()).error).to.include({ code: 'conflict', param: 'file_id' });
        expect(deleteCalls).to.deep.equal([]);
        expect((await remove(vs.id, copy)).status).to.equal(200);
        expect(deleteCalls).to.deep.equal([recordIdFromFileId(copy)]);
      });

      it('does not take it for a file with other content', async () => {
        const two = place('text2');
        const vs = await newStore();
        place('text1', 'same', kbIdFromVectorStoreId(vs.id)!);
        // Reading goes by name and size; adding and deleting compare the content.
        expect((await get(vs.id, two)).status).to.equal(200);
        expect((await remove(vs.id, two)).status).to.equal(404);
        expect((await add(vs.id, two)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['text1', 'text2']);
        expect((await remove(vs.id, two)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['text1']);
      });

      it('does not copy a file again when it has the same name and content', async () => {
        const one = place('equal');
        const vs = await newStore();
        const copy = place('equal', 'same', kbIdFromVectorStoreId(vs.id)!);
        expect((await add(vs.id, one)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['equal']);
        expect((await remove(vs.id, one)).status).to.equal(409);
        expect((await get(vs.id, one)).status).to.equal(200);
        // Once it is deleted by its own id, nothing is left under the original one.
        expect((await remove(vs.id, copy)).status).to.equal(200);
        expect((await get(vs.id, one)).status).to.equal(404);
        const two = place('equal');
        await add(vs.id, one);
        await add(vs.id, two);
        expect(texts(vs.id)).to.deep.equal(['equal', 'equal']);
      });
    });

    it('does not answer "not found" when the file could not be read', async () => {
      const id = place('down');
      const vs = await newStore();
      brokenRead = recordIdFromFileId(id);
      expect((await get(vs.id, id)).status).to.equal(503);
    });
  });

  it('reads, renames and deletes a vector store, its files and plain files', async () => {
    const f = await upload('d.md', 'delta');
    const vs = await (await json('POST', '/vector_stores', { name: 'Old', file_ids: [f.id] })).json();
    const kbId = kbIdFromVectorStoreId(vs.id)!;
    expect(await (await json('GET', `/vector_stores/${vs.id}`)).json()).to.include({ id: vs.id, name: 'Old' });
    const renamed = await (await json('POST', `/vector_stores/${vs.id}`, { name: 'New' })).json();
    expect(renamed).to.include({ id: vs.id, name: 'New' });
    expect(renamed.file_counts.total).to.equal(1);
    expect(await (await json('DELETE', `/vector_stores/${vs.id}/files/${f.id}`)).json()).to.include({ id: f.id, object: 'vector_store.file.deleted', deleted: true });
    expect([...records.values()].filter((r) => r.kbId === kbId)).to.have.length(0);
    expect(await (await json('DELETE', `/vector_stores/${vs.id}`)).json()).to.include({ id: vs.id, object: 'vector_store.deleted', deleted: true });
    expect(kbs.has(kbId)).to.equal(false);
    expect(await (await json('DELETE', `/files/${f.id}`)).json()).to.include({ id: f.id, object: 'file', deleted: true });
    expect(records.has(recordIdFromFileId(f.id)!)).to.equal(false);
  });

  it('takes several uploads of one name, beside a file from before they had folders', async () => {
    const first = await upload('report.md', 'one');
    const filesKb = records.get(recordIdFromFileId(first.id)!)!.kbId;
    records.set('old', { id: 'old', kbId: filesKb, name: 'report', ext: 'md', bytes: Buffer.from('old'), mime: 'text/markdown', status: 'COMPLETED' });
    const second = await upload('report.md', 'two');
    const third = await upload('report.md', 'two');
    const files = { [first.id]: 'one', 'file-old': 'old', [second.id]: 'two', [third.id]: 'two' };
    expect(Object.keys(files)).to.have.length(4);
    const listed = (await (await json('GET', '/files')).json()).data.map((f: any) => f.id);
    expect(listed).to.include.members(Object.keys(files));
    for (const [id, text] of Object.entries(files)) {
      expect(await (await json('GET', `/files/${id}`)).json()).to.include({ id, filename: 'report.md' });
      expect(await (await json('GET', `/files/${id}/content`)).text()).to.equal(text);
    }
    // The files collection is a vector store too: a file from elsewhere is not taken for one of these.
    records.set('else', { id: 'else', kbId: 'elsewhere', name: 'report', ext: 'md', bytes: Buffer.from('other'), mime: 'text/markdown', status: 'COMPLETED' });
    expect((await json('GET', `/vector_stores/vs_${filesKb}/files/file-else`)).status).to.equal(404);
    expect((await json('DELETE', `/files/${second.id}`)).status).to.equal(200);
    expect((await json('DELETE', '/files/file-old')).status).to.equal(200);
    expect((await json('GET', `/files/${second.id}`)).status).to.equal(404);
    expect(await (await json('GET', `/files/${third.id}/content`)).text()).to.equal('two');
    expect(await (await json('GET', `/files/${first.id}/content`)).text()).to.equal('one');
  });

  it('lists projects as organization.project objects', async () => {
    const list = await (await json('GET', '/organization/projects')).json();
    expect(list.data).to.deep.equal([{ id: PROJECT, object: 'organization.project', name: 'Launch', created_at: 1, archived_at: null, status: 'active' }]);
  });

  it('runs a chat in the OpenAI-Project project with file parts as attachments', async () => {
    chatBodies.length = 0;
    const res = await json('POST', '/chat/completions', {
      model: 'gpt-5',
      messages: [{ role: 'user', content: [{ type: 'text', text: 'read it' }, { type: 'file', file: { file_id: 'file-r1' } }] }],
    }, { 'OpenAI-Project': PROJECT });
    expect(res.status).to.equal(200);
    expect(chatBodies[0]).to.deep.include({ projectId: PROJECT, attachments: [{ recordId: 'r1' }], query: 'read it' });
  });

  it('scopes a Responses chat to its file_search vector stores and keeps a follow-up out of the header project', async () => {
    chatBodies.length = 0;
    const first = await (await json('POST', '/responses', {
      model: 'gpt-5',
      input: [{ role: 'user', content: [{ type: 'input_file', file_id: 'file-r2' }] }],
      tools: [{ type: 'file_search', vector_store_ids: ['vs_kb1', 'vs_kb1'] }],
    })).json();
    expect(chatBodies[0]).to.deep.include({ filters: { apps: ['kb1'] }, attachments: [{ recordId: 'r2' }], query: 'Use the attached files.' });
    await json('POST', '/responses', { model: 'gpt-5', input: 'more', previous_response_id: first.id }, { 'OpenAI-Project': PROJECT });
    expect(chatBodies[1]).to.not.have.property('projectId');
  });

  it('refuses a malformed project header, file id or vector store id', async () => {
    const msg = [{ role: 'user', content: 'hi' }];
    const bad = async (body: any, headers = {}) => (await json('POST', body.messages ? '/chat/completions' : '/responses', body, headers)).json();
    expect((await bad({ model: 'gpt-5', messages: msg }, { 'OpenAI-Project': 'x' })).error.param).to.equal('OpenAI-Project');
    expect((await bad({ model: 'gpt-5', messages: [{ role: 'user', content: [{ type: 'file', file: { file_id: 'x' } }] }] })).error.param).to.equal('messages');
    expect((await bad({ model: 'gpt-5', input: 'hi', tools: [{ type: 'file_search', vector_store_ids: ['nope'] }] })).error.param).to.equal('tools');
  });
});
