import {
  IProject,
  IProjectMember,
} from '../../projects/types/project.interfaces';
import { ProjectFacts, ProjectMemberFact } from '../domain/types';

/** What the project rule reads: a stored project (driver ids) and a repository row (string ids) both have it. */
export interface ProjectAccessFields {
  orgId: { toString(): string };
  userId: { toString(): string };
  members: ReadonlyArray<
    Pick<IProjectMember, 'principalType' | 'role'> & {
      principalId: { toString(): string };
    }
  >;
  visibility: IProject['visibility'];
}

export function projectFactsOf(project: ProjectAccessFields): ProjectFacts {
  const members: ProjectMemberFact[] = project.members.map((m) => ({
    principalType: m.principalType,
    principalId: m.principalId.toString(),
    role: m.role,
  }));
  return {
    orgId: project.orgId.toString(),
    ownerId: project.userId.toString(),
    visibility: project.visibility,
    members,
  };
}
