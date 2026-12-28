import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { ForbiddenError } from '../../../../src/libs/errors/http.errors';
import { SecretUnavailable } from '../../../../src/libs/errors/encryption.errors';
import * as platformSettings from '../../../../src/modules/configuration_manager/utils/util';
import {
  PROJECTS_DISABLED_MESSAGE,
  ProjectsFeature,
  requireProjectsEnabled,
  setProjectsSettingsSource,
} from '../../../../src/modules/projects/utils/projects-feature';

function stubStore(connected: boolean): void {
  sinon.stub(ProjectsFeature, 'settingsStore').returns({ isConnected: () => connected } as any);
}

function stubFlags(featureFlags: Record<string, boolean>): sinon.SinonStub {
  return sinon
    .stub(platformSettings, 'getPlatformSettingsFromStore')
    .resolves({ fileUploadMaxSizeBytes: 1, featureFlags });
}

describe('projects/utils/projects-feature', () => {
  beforeEach(() => ProjectsFeature.resetCache());
  afterEach(() => {
    ProjectsFeature.useFlags();
    sinon.restore();
    setProjectsSettingsSource();
    ProjectsFeature.resetCache();
  });

  it('is on when the Labs flag is on', async () => {
    stubStore(true);
    stubFlags({ ENABLE_PROJECTS: true });

    expect(await ProjectsFeature.isEnabled()).to.equal(true);
  });

  it('is off when the Labs flag is off, and assertEnabled refuses with a message naming Labs', async () => {
    stubStore(true);
    stubFlags({ ENABLE_PROJECTS: false });

    expect(await ProjectsFeature.isEnabled()).to.equal(false);
    try {
      await ProjectsFeature.assertEnabled();
      expect.fail('expected ForbiddenError');
    } catch (error) {
      expect(error).to.be.instanceOf(ForbiddenError);
      expect((error as Error).message).to.equal(PROJECTS_DISABLED_MESSAGE);
    }
  });

  it('keeps Projects off (its safe value), without reading, while the settings store is not connected', async () => {
    stubStore(false);
    const read = stubFlags({ ENABLE_PROJECTS: true });

    expect(await ProjectsFeature.isEnabled()).to.equal(false);
    expect(read.called).to.equal(false);
  });

  it('keeps Projects off (its safe value) when the stored settings cannot be read, so an opt-out is not undone', async () => {
    stubStore(true);
    sinon
      .stub(platformSettings, 'getPlatformSettingsFromStore')
      .rejects(new SecretUnavailable('tag_failure', '/services/platform/settings'));

    expect(await ProjectsFeature.isEnabled()).to.equal(false);
  });

  it('keeps Projects off (its safe value) when the store cannot be reached, so an opt-out is not undone', async () => {
    stubStore(true);
    sinon.stub(platformSettings, 'getPlatformSettingsFromStore').rejects(new Error('connect ECONNREFUSED'));

    expect(await ProjectsFeature.isEnabled()).to.equal(false);
  });

  it('does not cache an answer it could not read, so Projects returns once the settings read again', async () => {
    stubStore(true);
    const read = sinon.stub(platformSettings, 'getPlatformSettingsFromStore');
    read.onFirstCall().rejects(new Error('connect ECONNREFUSED'));
    read.onSecondCall().resolves({ fileUploadMaxSizeBytes: 1, featureFlags: { ENABLE_PROJECTS: true } });

    expect(await ProjectsFeature.isEnabled()).to.equal(false);
    expect(await ProjectsFeature.isEnabled()).to.equal(true);
  });

  it('reads the settings once for calls close together', async () => {
    stubStore(true);
    const read = stubFlags({ ENABLE_PROJECTS: true });

    await ProjectsFeature.isEnabled();
    await ProjectsFeature.isEnabled();

    expect(read.calledOnce).to.equal(true);
  });

  it('the route guard passes the refusal to next while the flag is off', async () => {
    stubStore(true);
    stubFlags({ ENABLE_PROJECTS: false });
    const next = sinon.spy();

    await requireProjectsEnabled({} as any, {} as any, next);

    expect(next.calledOnce).to.equal(true);
    expect(next.firstCall.args[0]).to.be.instanceOf(ForbiddenError);
  });

  it('the route guard lets the request through while the flag is on', async () => {
    stubStore(true);
    stubFlags({ ENABLE_PROJECTS: true });
    const next = sinon.spy();

    await requireProjectsEnabled({} as any, {} as any, next);

    expect(next.calledOnceWithExactly()).to.equal(true);
  });

  describe('a supplied settings source', () => {
    // One store per workspace, told apart by the object the reader is handed.
    const workspaceStores = { on: { name: 'on' }, off: { name: 'off' } } as const;
    let current: keyof typeof workspaceStores;
    let lookups: number;

    beforeEach(() => {
      lookups = 0;
      setProjectsSettingsSource(() => ({
        cacheKey: current,
        store: async () => {
          lookups += 1;
          return workspaceStores[current] as any;
        },
      }));
      sinon.stub(platformSettings, 'getPlatformSettingsFromStore').callsFake(async (store: any) => ({
        fileUploadMaxSizeBytes: 1,
        featureFlags: { ENABLE_PROJECTS: store.name === 'on' },
      }));
    });

    it('answers for each cache key from its own store', async () => {
      current = 'on';
      expect(await ProjectsFeature.isEnabled()).to.equal(true);
      current = 'off';
      expect(await ProjectsFeature.isEnabled()).to.equal(false);
      current = 'on';
      expect(await ProjectsFeature.isEnabled()).to.equal(true);
    });

    it('looks the store up only when the key has no fresh answer', async () => {
      current = 'on';
      await ProjectsFeature.isEnabled();
      await ProjectsFeature.isEnabled();

      expect(lookups).to.equal(1);
    });

    it('holds at most 10,000 answers, dropping the oldest first', async () => {
      let key = '';
      setProjectsSettingsSource(() => ({
        cacheKey: key,
        store: async () => {
          lookups += 1;
          return workspaceStores.on as any;
        },
      }));
      for (let i = 0; i <= 10_000; i += 1) {
        key = `workspace-${i}`;
        await ProjectsFeature.isEnabled();
      }
      lookups = 0;

      key = 'workspace-10000';
      await ProjectsFeature.isEnabled();
      expect(lookups).to.equal(0);
      key = 'workspace-0';
      await ProjectsFeature.isEnabled();
      expect(lookups).to.equal(1);
    });

    it('keeps Projects off (its safe value), without reading, while the source has no store', async () => {
      setProjectsSettingsSource(() => null);

      expect(await ProjectsFeature.isEnabled()).to.equal(false);
      expect(lookups).to.equal(0);
    });
  });

  describe('with a flag source set', () => {
    const source = (answer: boolean) => ({ isEnabled: sinon.stub().resolves(answer) });

    it('reads ENABLE_PROJECTS from the source, not the shared settings', async () => {
      const read = stubFlags({ ENABLE_PROJECTS: false });
      const flags = source(true);
      ProjectsFeature.useFlags(flags);

      expect(await ProjectsFeature.isEnabled()).to.equal(true);
      expect(flags.isEnabled.calledOnceWithExactly('ENABLE_PROJECTS')).to.equal(true);
      expect(read.called).to.equal(false);
    });

    it('the route guard passes the refusal to next when the source says off, and lets the request through when on', async () => {
      ProjectsFeature.useFlags(source(false));
      const off = sinon.spy();
      await requireProjectsEnabled({} as any, {} as any, off);
      expect(off.firstCall.args[0]).to.be.instanceOf(ForbiddenError);

      ProjectsFeature.useFlags(source(true));
      const on = sinon.spy();
      await requireProjectsEnabled({} as any, {} as any, on);
      expect(on.calledOnceWithExactly()).to.equal(true);
    });

    it('asks the source on every call, so two callers with different answers do not share a cached value', async () => {
      const flags = { isEnabled: sinon.stub().onFirstCall().resolves(true).onSecondCall().resolves(false) };
      ProjectsFeature.useFlags(flags);

      expect(await ProjectsFeature.isEnabled()).to.equal(true);
      expect(await ProjectsFeature.isEnabled()).to.equal(false);
    });

    it('leaves Projects on when the source throws', async () => {
      ProjectsFeature.useFlags({ isEnabled: sinon.stub().rejects(new Error('boom')) });

      expect(await ProjectsFeature.isEnabled()).to.equal(true);
    });

    it('goes back to the shared settings after useFlags() with no source', async () => {
      ProjectsFeature.useFlags(source(true));
      ProjectsFeature.useFlags();
      stubStore(true);
      stubFlags({ ENABLE_PROJECTS: false });

      expect(await ProjectsFeature.isEnabled()).to.equal(false);
    });
  });
});
