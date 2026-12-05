import { expect } from 'chai';
import sinon from 'sinon';
import { StorageContainer } from '../../../../src/config';
import { deleteOrgFilesFromStorage } from '../../../../src/modules/user_management/services/org-erase.boot';

describe('deleteOrgFilesFromStorage', () => {
  afterEach(() => sinon.restore());

  const storage = (status = 200, left: unknown[] = []) => {
    const adapter = {
      deleteTree: sinon.stub().resolves({ statusCode: status }),
      listObjects: sinon.stub().resolves({ objects: left }),
    };
    const initializeStorageAdapter = sinon.stub().resolves(adapter);
    const get = sinon.stub().withArgs('StorageController').returns({ initializeStorageAdapter });
    sinon.stub(StorageContainer, 'getInstance').returns({ get } as never);
    return { adapter, initializeStorageAdapter };
  };

  it('deletes the org tree through the storage container the app initialises', async () => {
    const { adapter, initializeStorageAdapter } = storage();

    expect(await deleteOrgFilesFromStorage('a1')).to.equal(0);

    expect(initializeStorageAdapter.firstCall.args[0]).to.deep.equal({ user: { orgId: 'a1' } });
    expect(adapter.deleteTree.calledOnceWithExactly('a1/')).to.equal(true);
    expect(adapter.listObjects.calledOnceWithExactly('a1/', { limit: 1 })).to.equal(true);
  });

  it('reads the storage of the org it is told to, and deletes only the org tree there', async () => {
    const { adapter, initializeStorageAdapter } = storage(200, [{ key: 'a1/x' }]);

    expect(await deleteOrgFilesFromStorage('a1', 'p1')).to.equal(1);

    expect(initializeStorageAdapter.firstCall.args[0]).to.deep.equal({ user: { orgId: 'p1' } });
    expect(adapter.deleteTree.calledOnceWithExactly('a1/')).to.equal(true);
  });

  it('throws when the storage refuses the delete', async () => {
    storage(500);
    let thrown: unknown;
    try {
      await deleteOrgFilesFromStorage('a1');
    } catch (error) {
      thrown = error;
    }
    expect(String(thrown)).to.contain('status 500');
  });
});
