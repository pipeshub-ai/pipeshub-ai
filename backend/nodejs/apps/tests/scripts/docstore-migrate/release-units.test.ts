/**
 * The release after a hand-over (`releaseAfterHandOver`) with the online rollback's job, without a database: when the job cannot
 * save which carriers are left, every carrier still runs, every name stays pending, the job stays open, and the caller's later save
 * writes the list. carry-released.itest.ts runs the offline rollback on a real MongoDB and PostgreSQL.
 */
import { MAPPINGS } from '../../../src/scripts/docstore-migrate/mapping';
import 'reflect-metadata';
import { expect } from 'chai';
import { CARRIERS } from '../../../src/scripts/docstore-migrate/carry';
import type { Carrier } from '../../../src/scripts/docstore-migrate/carry/types';
import { releaseAfterHandOver } from '../../../src/scripts/docstore-migrate/reverse';
import { replaceOp, unfinishedJob } from '../../../src/scripts/docstore-migrate/reverse';
import mongoose, { Schema } from 'mongoose';
import { BSON, ObjectId } from 'mongodb';
import type { MigrationRuntime } from '../../../src/scripts/docstore-migrate/runtime';
import {
  JobState,
  type Progress,
} from '../../../src/scripts/docstore-migrate/state';

describe('docstore-migrate: the online rollback lets the carriers go when its job cannot save the release', () => {
  const ran: string[] = [];
  const carrier = (name: string, fail = false): Carrier => ({
    name,
    reason: 'test: records when it is released',
    collections: [],
    fields: {},
    tables: [],
    write: async () => undefined,
    remove: async () => undefined,
    expected: () => [],
    actual: async () => new Map(),
    restore: async () => ({ written: 0, removed: 0 }),
    clear: async () => undefined,
    async released() {
      ran.push(name);
      if (fail) throw new Error('not this time');
    },
  });
  const all = CARRIERS as Carrier[];
  let kept: Carrier[] = [];
  beforeEach(() => {
    ran.length = 0;
    kept = all.splice(0);
  });
  afterEach(() => {
    all.splice(0, all.length, ...kept);
  });

  /** A job whose first `failing` saves fail; the saves that succeed are recorded. */
  const job = (
    failing: number,
  ): { js: JobState; saved: Progress[]; ended: string[] } => {
    const saved: Progress[] = [];
    const ended: string[] = [];
    let left = failing;
    const js = {
      id: 7,
      progress: { phase: 'handed' } as Progress,
      async checkpoint() {
        if (left > 0) {
          left -= 1;
          throw new Error('injected: the save failed');
        }
        saved.push(JSON.parse(JSON.stringify(this.progress)) as Progress);
      },
      async finish(status: string) {
        ended.push(status);
      },
    };
    return { js: js as unknown as JobState, saved, ended };
  };
  const rt = {
    jobs: (fn: (tx: unknown, k: unknown) => Promise<unknown>) => fn({}, {}),
  } as unknown as MigrationRuntime;

  it('when no save succeeds: every carrier runs once, every name stays pending, the job stays open, and a later save writes the list', async () => {
    all.push(carrier('qa-a'), carrier('qa-b', true));
    const { js, saved, ended } = job(2);
    const r = await releaseAfterHandOver(rt, { js, phase: 'rolled_back' });
    expect(ran).to.deep.equal(['qa-a', 'qa-b']);
    expect(r.open, r.note).to.equal(true);
    expect(r.left).to.equal(undefined);
    // only the caller's save can write the list; if it fails, this is what is left
    expect(r.unsaved?.left).to.equal(true);
    expect(r.unsaved?.note)
      .to.contain('qa-b: not this time')
      .and.contain('reset --yes');
    expect(r.unsaved?.note).to.not.contain('run `rollback` again');
    expect(r.note).to.contain('stays open for qa-a, qa-b');
    expect(js.progress.release).to.deep.equal({
      pending: ['qa-a', 'qa-b'],
      end: true,
    });
    expect(saved, 'nothing saved yet').to.deep.equal([]);
    expect(ended, 'the job is not ended').to.deep.equal([]);
    // the online rollback's own checkpoint (finalize-checkpoint) throws too: a carrier still holds and nothing retries it
    const unfinished = unfinishedJob({
      why: 'injected: the save failed',
      open: r.open,
      saved: false,
      after: '',
      released: r.note,
      ...(r.unsaved ? { unsaved: r.unsaved } : {}),
    });
    expect(unfinished.ok).to.equal(false);
    expect(unfinished.message)
      .to.contain('end the job and')
      .and.contain('qa-b: not this time')
      .and.contain('reset --yes');
    expect(unfinished.message)
      .to.not.contain('run `rollback` again')
      .and.not.contain('stays open for');
    await js.checkpoint(); // the online rollback's own save after the release
    expect(saved.map((p) => p.release)).to.deep.equal([
      { pending: ['qa-a', 'qa-b'], end: true },
    ]);
  });

  it('when only the first save fails: the shrunk list is saved after the carriers ran, and only the one that did not let go stays', async () => {
    all.push(carrier('qa-a'), carrier('qa-b', true));
    const { js, saved, ended } = job(1);
    const r = await releaseAfterHandOver(rt, { js, phase: 'rolled_back' });
    expect(ran).to.deep.equal(['qa-a', 'qa-b']);
    expect(r.open, r.note).to.equal(true);
    expect(r.unsaved).to.equal(undefined);
    expect(saved.map((p) => p.release)).to.deep.equal([
      { pending: ['qa-b'], end: true },
    ]);
    expect(ended).to.deep.equal([]);
  });

  describe('the offline rollback, attached to a running job it did not start', () => {
    const orig = JobState.attachOrStart.bind(JobState);
    afterEach(() => {
      JobState.attachOrStart = orig;
    });
    const attach = (js: JobState): void => {
      JobState.attachOrStart = (async () => ({
        js,
        created: false,
      })) as typeof JobState.attachOrStart;
    };

    it('when neither save succeeds and a carrier did not let go: not done, and it names reset --yes (nothing would retry it)', async () => {
      all.push(carrier('qa-a'), carrier('qa-b', true));
      const { js, saved } = job(2);
      attach(js);
      const r = await releaseAfterHandOver(rt, {});
      expect(ran).to.deep.equal(['qa-a', 'qa-b']);
      expect(r.left, r.note).to.equal(true);
      expect(r.open).to.equal(false);
      expect(r.note)
        .to.contain('qa-b: not this time')
        .and.contain('reset --yes');
      expect(saved).to.deep.equal([]);
      expect(
        js.progress.release,
        'no list in memory that no row holds',
      ).to.equal(undefined);
    });

    it('when neither save succeeds but every carrier let go: done, and it says so', async () => {
      all.push(carrier('qa-a'), carrier('qa-b'));
      const { js } = job(2);
      attach(js);
      const r = await releaseAfterHandOver(rt, {});
      expect(r.left).to.equal(undefined);
      expect(r.open).to.equal(false);
      expect(r.note).to.contain('every carrier let go (qa-a, qa-b)');
    });

    it('when only the first save fails: the shrunk list is saved, and the job stays open for a rollback run again, which ends it as rolled back', async () => {
      all.push(carrier('qa-a'), carrier('qa-b', true));
      const { js, saved } = job(1);
      attach(js);
      const r = await releaseAfterHandOver(rt, {});
      expect(r.left).to.equal(undefined);
      expect(r.open).to.equal(true);
      expect(saved.map((p) => [p.release, p.phase])).to.deep.equal([
        [{ pending: ['qa-b'], end: true }, 'rolled_back'],
      ]);
    });
  });

  describe('the online rollback whose job cannot be finished (unfinishedJob)', () => {
    const base = {
      why: 'the save failed',
      after: '',
      released: ' job 7 stays open for qa-b: run `rollback` again.',
    };

    it('a list only in memory whose checkpoint did not land: not done, the job is to be ended, and what is left replaces the retry', () => {
      const r = unfinishedJob({
        ...base,
        open: true,
        saved: false,
        unsaved: {
          note: ' … (qa-b: still holding): … run `reset --yes` before a move again.',
          left: true,
        },
      });
      expect(r.ok).to.equal(false);
      expect(r.message)
        .to.contain('end the job and')
        .and.contain('reset --yes');
      expect(r.message).to.not.contain('run `rollback` again');
    });

    it('a list only in memory, every carrier let go: done, but the running job is to be ended', () => {
      const r = unfinishedJob({
        ...base,
        open: true,
        saved: false,
        unsaved: { note: ' … but every carrier let go (qa-a).' },
      });
      expect(r.ok).to.equal(true);
      expect(r.message)
        .to.contain('end the job and')
        .and.contain('every carrier let go');
    });

    it('the checkpoint landed and a later step failed: the list is in the row, so a rollback run again resumes it', () => {
      const r = unfinishedJob({
        ...base,
        open: true,
        saved: true,
        unsaved: { note: ' … reset --yes …', left: true },
      });
      expect(r.ok).to.equal(true);
      expect(r.message)
        .to.contain('run `rollback` again')
        .and.not.contain('reset --yes');
      expect(r.message).to.not.contain('end the job and');
      expect(r.message).to.not.contain('by hand');
    });

    it('a saved list whose carriers all let go (no note): the sentence still says to run the rollback again, once', () => {
      const r = unfinishedJob({ ...base, open: true, saved: true, released: '' });
      expect(r.ok).to.equal(true);
      expect(r.message).to.contain('run `rollback` again').and.not.contain('by hand');
      const pending = unfinishedJob({ ...base, open: true, saved: true, released: ' job 7 stays open for qa-b: run `rollback` again: it does only what is left of the release.' });
      expect(pending.message.split('run `rollback` again').length - 1, 'named once').to.equal(1);
    });

    it('a list the release saved itself: unchanged (the job stays open for the retry)', () => {
      expect(unfinishedJob({ ...base, open: true, saved: false })).to.include({
        ok: true,
      });
      expect(
        unfinishedJob({ ...base, open: true, saved: false }).message,
      ).to.not.contain('by hand');
      expect(
        unfinishedJob({ ...base, open: false, saved: false, released: '' })
          .message,
      ).to.contain('end the job and');
    });
  });
});

describe('docstore-migrate: the reverse write of one document', () => {
  it('gives a list entry back the _id its row stored, also when the schema of the entry declares none', () => {
    const entry = new Schema({ userId: { type: Schema.Types.ObjectId } }, { _id: false });
    const model = mongoose.model<unknown>('ReverseOpEntryIds', new Schema({ list: [entry] }), 'reverseOpEntryIds');
    const [id, user] = [new ObjectId(), new ObjectId()];
    // the decoder gives an entry id back as lower-case hex text
    const op = replaceOp(model, { _id: String(new ObjectId()), list: [{ _id: id.toHexString(), userId: user }, { userId: user }] });
    const list = (op.replaceOne.replacement as { list: Array<{ _id?: ObjectId; userId: ObjectId }> }).list;
    expect(list[0]!._id, 'an ObjectId, as the source held it').to.be.instanceOf(ObjectId);
    expect(list.map((e) => e._id && e._id.toHexString())).to.deep.equal([id.toHexString(), undefined]);
    expect(String(list[0]!.userId)).to.equal(String(user));
  });

  it('an account change that comes back is one whose holds are written', () => {
    const activities = MAPPINGS.find((m) => m.collection === 'userActivities')!;
    const model = mongoose.model<unknown>('ReverseOpActivities', new Schema({ activityType: String, holdsDone: Boolean }), 'reverseOpActivities');
    const op = replaceOp(model, { _id: String(new ObjectId()), activityType: 'ACCOUNT RESTORED' }, activities.setOnReverse);
    expect(op.replaceOne.replacement).to.deep.equal({ activityType: 'ACCOUNT RESTORED', holdsDone: true });
  });

  it('nulls and empty objects inside a nested object are written back, as at the top', () => {
    const model = mongoose.model<unknown>(
      'ReverseOpNestedNulls',
      new Schema({ top: Number, policy: { mode: String, maxAgeMs: { type: Number }, extra: { type: Schema.Types.Mixed } } }),
      'reverseOpNestedNulls',
    );
    const doc = { top: null, policy: { mode: 'ttl', maxAgeMs: null, extra: {} } };
    const op = replaceOp(model, { _id: String(new ObjectId()), ...doc });
    expect(op.replaceOne.replacement).to.deep.equal(doc);
  });

  it('and so are those inside the entries of a list', () => {
    const entry = new Schema({ by: { type: Schema.Types.ObjectId }, at: Number, what: Schema.Types.Mixed }, { _id: false });
    const model = mongoose.model<unknown>('ReverseOpListNulls', new Schema<unknown>({ list: [entry] }), 'reverseOpListNulls');
    const by = new ObjectId();
    const list = [{ by: null, at: 1, what: { of: null } }, { by, at: null, what: null }];
    const op = replaceOp(model, { _id: String(new ObjectId()), list });
    const stored = BSON.deserialize(BSON.serialize(op.replaceOne.replacement));
    expect(stored).to.deep.equal({ list });
  });
});
