import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Logger } from '../../../../src/libs/services/logger.service';
import { setNotificationRepository, type NewNotification } from '../../../../src/libs/repositories/notification';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { NotificationContainer } from '../../../../src/modules/notification/container/notification.container';
import type { IProjectMember, ProjectDto } from '../../../../src/modules/projects/types/project.interfaces';
import { notifyAddedToProject } from '../../../../src/modules/projects/utils/project-added-notice';

const [ORG, PROJECT, OWNER, ANN, BOB] = ['a', 'b', 'c', 'd', 'e'].map((c) => c.repeat(24)) as [string, string, string, string, string];
const AT = new Date('2026-12-01T00:00:00Z');

const member = (principalId: string, over: Partial<IProjectMember> = {}): IProjectMember => ({
  principalType: 'user',
  principalId,
  role: 'viewer',
  addedBy: OWNER,
  addedAt: AT,
  ...over,
});
const project = (...members: IProjectMember[]): ProjectDto =>
  ({ _id: PROJECT, orgId: ORG, userId: OWNER, name: 'Q4 Launch', members }) as unknown as ProjectDto;

/** The inbox notice of someone newly added to a project. */
describe('project added notice', () => {
  let stored: NewNotification[];
  let pushed: Array<[string, string]>;
  let insertNew: sinon.SinonStub;

  beforeEach(() => {
    stored = [];
    pushed = [];
    insertNew = sinon.stub().callsFake(async (rows: NewNotification[]) => {
      stored.push(...rows);
      return { inserted: rows, duplicates: 0, refused: [] };
    });
    setNotificationRepository({ insertNew } as never);
    setUserRepository({ getAny: async () => ({ _id: OWNER, fullName: 'Asha' }) } as never);
    sinon.stub(NotificationContainer, 'getNotificationService').returns({
      sendToUser: (userId: string, event: string) => {
        pushed.push([userId, event]);
        return true;
      },
    } as never);
  });
  afterEach(() => {
    sinon.restore();
    setNotificationRepository();
    setUserRepository();
  });

  it('tells each person newly added once, with a link that opens the project', async () => {
    await notifyAddedToProject(project(member(ANN)), project(member(ANN), member(BOB)), OWNER);

    expect(stored).to.have.length(1);
    expect(stored[0]).to.include({
      orgId: ORG,
      assignedTo: BOB,
      type: 'projectAdded',
      status: 'unread',
      title: 'Asha added you to the project Q4 Launch',
      redirectLink: `/chat/?projectId=${PROJECT}&orgId=${ORG}`,
      dedupeKey: `projectAdded:${PROJECT}:${AT.getTime()}`,
    });
    expect(stored[0]!.payload).to.deep.equal({ projectId: PROJECT, projectName: 'Q4 Launch', addedBy: OWNER, adderName: 'Asha' });
    expect(pushed).to.deep.equal([[BOB, 'newNotification']]);
  });

  it('tells nobody of a new role, a member saved again, a team, or their own add', async () => {
    await notifyAddedToProject(
      project(member(ANN)),
      project(member(ANN, { role: 'editor' }), member('team-1', { principalType: 'team' }), member(OWNER)),
      OWNER,
    );
    expect(insertNew.called).to.equal(false);
    expect(pushed).to.deep.equal([]);
  });

  it('pushes nothing for a notice another request already stored', async () => {
    insertNew.resolves({ inserted: [], duplicates: 1, refused: [] });
    await notifyAddedToProject(project(), project(member(BOB)), OWNER);
    expect(pushed).to.deep.equal([]);
  });

  it('never throws: the members are already saved', async () => {
    insertNew.rejects(new Error('store down'));
    const warned = sinon.stub(Logger.prototype, 'warn');
    await notifyAddedToProject(project(), project(member(BOB)), OWNER);
    expect(pushed).to.deep.equal([]);
    expect(warned.args).to.deep.equal([['Telling people they were added to a project failed', { project_id: PROJECT, error_type: 'Error' }]]);
  });

  it('logs how many notices the store refused, never its error text', async () => {
    insertNew.resolves({ inserted: [], duplicates: 0, refused: ['E11000 dup key: { value: "Q4 Launch" }'] });
    const warned = sinon.stub(Logger.prototype, 'warn');
    await notifyAddedToProject(project(), project(member(BOB)), OWNER);
    expect(warned.args).to.deep.equal([['Some project notices were not stored', { project_id: PROJECT, refused_count: 1 }]]);
  });
});
