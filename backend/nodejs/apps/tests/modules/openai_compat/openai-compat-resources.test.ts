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
  let brokenRead: string | null = null;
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
      res.json({
        items: [...records.values()]
          .filter((r) => r.kbId === req.params.kbId && !listingLags)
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
      res.setHeader('content-type', r.mime);
      res.end(r.bytes);
    });
    // As the real collection has it: a path makes folders, and one place holds a name once.
    const intoFolder: express.RequestHandler = (req, res, next) => {
      const path = String(JSON.parse(req.body.files_metadata)[0].file_path).split('/');
      const leaf = path.pop()!;
      const folder = path.join('/') || undefined;
      const f = (req.files as Express.Multer.File[])[0]!;
      const name = leaf.slice(0, leaf.lastIndexOf('.'));
      const taken = [...records.values()].some((r) => r.kbId === req.params.kbId && r.folder === folder && r.name === name && r.mime === f.mimetype);
      if (!taken && folder === undefined) return next();
      const id = `rec${++seq}`;
      if (!taken) records.set(id, { id, kbId: req.params.kbId as string, name, ext: leaf.slice(leaf.lastIndexOf('.') + 1), bytes: f.buffer, mime: f.mimetype, status: 'COMPLETED', folder });
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.end(`event: ${taken ? 'file:failed' : 'file:succeeded'}\ndata: ${JSON.stringify({ recordId: id, ...(taken ? { errors: ['name taken'], reason: 'DUPLICATE_NAME' } : {}) })}\n\nevent: done\ndata: {}\n\n`);
    };
    fake.post('/api/v1/knowledgeBase/:kbId/upload', up.array('files'), intoFolder, (req, res) => {
      const f = (req.files as Express.Multer.File[])[0]!;
      const id = `rec${++seq}`;
      const dot = f.originalname.lastIndexOf('.');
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
    });
    afterEach(() => {
      listingLags = false;
      brokenRead = null;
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

    it('finds the copy when the name holds a slash or the copy was renamed', async () => {
      const id = place('slash', 'plan 1/2');
      const vs = await newStore([id]);
      const [copy] = inKb(kbIdFromVectorStoreId(vs.id)!);
      expect(copy).to.include({ name: 'plan 1_2', folder: id });
      copy!.name = 'renamed';
      expect((await get(vs.id, id)).status).to.equal(200);
      expect((await remove(vs.id, id)).status).to.equal(200);
      expect(deleteCalls).to.deep.equal([copy!.id]);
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

    it('refuses to delete when the folder of a copy holds another file too', async () => {
      const id = place('mine');
      const vs = await newStore([id]);
      const kbId = kbIdFromVectorStoreId(vs.id)!;
      records.get(recordIdFromFileId(place('extra', 'extra', kbId))!)!.folder = id;
      expect((await remove(vs.id, id)).status).to.equal(409);
      expect(deleteCalls).to.deep.equal([]);
    });

    describe('with a copy that does not record its file id', () => {
      it('finds it by name and content, and deletes it only by its own id', async () => {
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
        expect((await get(vs.id, two)).status).to.equal(404);
        expect((await remove(vs.id, two)).status).to.equal(404);
        expect((await add(vs.id, two)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['text1', 'text2']);
        expect((await remove(vs.id, two)).status).to.equal(200);
        expect(texts(vs.id)).to.deep.equal(['text1']);
      });

      it('adds a file with the same content as a copy of its own', async () => {
        const two = place('equal');
        const vs = await newStore();
        const copy = place('equal', 'same', kbIdFromVectorStoreId(vs.id)!);
        await add(vs.id, two);
        expect(texts(vs.id)).to.deep.equal(['equal', 'equal']);
        expect((await remove(vs.id, two)).status).to.equal(200);
        expect(inKb(kbIdFromVectorStoreId(vs.id)!).map((r) => `file-${r.id}`)).to.deep.equal([copy]);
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
