import { NextFunction, Response } from 'express';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { MemoryService } from '../application/memory-service';
import { SessionRunService } from '../application/session-run-service';
import { HarnessNotFoundError } from '../domain/errors';
import { transportError as publicError } from './errors';
import { viewerScope } from './stream-controller';

/**
 * `GET …/runs/:runId/memories` (ADR-MEM-03 D2): what the turn kept, so the chat says so under the answer whatever
 * wrote it. Only the person who started the run reads it: a memory is theirs, so anyone else gets 404.
 */
export class TurnMemoriesController {
  constructor(
    private readonly runs: Pick<SessionRunService, 'streamAccess'>,
    private readonly memories: Pick<MemoryService, 'savedInTurn'>,
    private readonly kind: 'agent' | 'chat',
  ) {}

  read = async (
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      const { run, access } = await this.runs.streamAccess(
        viewerScope(req, this.kind),
        req.params['runId'] as string,
      );
      if (access.audience !== 'owner') throw new HarnessNotFoundError();
      const counted = await this.memories.savedInTurn(run);
      res.setHeader('Cache-Control', 'no-store');
      res.status(HTTP_STATUS.OK).json(counted);
    } catch (error) {
      next(publicError(error));
    }
  };
}
