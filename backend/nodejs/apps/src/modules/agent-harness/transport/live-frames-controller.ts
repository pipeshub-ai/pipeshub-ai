import { NextFunction, Response } from 'express';
import { z, ZodError } from 'zod';
import { BadRequestError } from '../../../libs/errors/http.errors';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { decodeChannelFields } from '../adapters/redis/redis-live-bus';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from '../application/harness-log';
import { LiveFrameIngest } from '../application/live-frame-ingest';
import { HarnessUnauthorizedError } from '../domain/errors';
import { LiveChannel, LiveFrame } from '../ports/live-bus';
import { ACTIVITY_LIVE_CHANNEL } from '../projection/activity';
import { CHAT_LIVE_CHANNEL } from '../projection/frames';
import { HarnessAttemptRequest, logAuthorityRefusal } from './internal-auth';
import { attemptClaims, transportError } from './internal-controller';

/** `NODE_BATCH_FRAMES` in app/harness/livebus_node.py stays under it. */
export const MAX_LIVE_FRAMES_PER_POST = 200;
/** One frame's `d`; the route's JSON limit bounds the whole post. */
export const MAX_LIVE_FRAME_CHARS = 512 * 1024;

const boundedId = z.string().min(1).max(256);
const count = z.string().regex(/^\d{1,15}$/);

/** The LiveBus wire fields (`contracts/harness/vectors/livebus-frames.json`), as the Redis stream carries them. */
const wireFrameSchema = z
  .object({
    v: z.string().max(8),
    f: count,
    a: count,
    n: count,
    k: z.string().max(64),
    d: z.string().max(MAX_LIVE_FRAME_CHARS),
  })
  .strict();

export const postLiveFramesSchema = z
  .object({
    attemptId: boundedId,
    fence: z.number().int().nonnegative(),
    channel: z.enum(['live', 'activity']),
    frames: z.array(wireFrameSchema).min(1).max(MAX_LIVE_FRAMES_PER_POST),
  })
  .strict();

type WireFrame = z.infer<typeof wireFrameSchema>;

/**
 * `POST …/internal/runs/:runId/live`: a worker's coalesced live frames, on an
 * install without a Redis server. Run and organization are the attempt
 * token's; a post is taken whole or not at all.
 */
export class AgentHarnessLiveFramesController {
  constructor(
    private readonly ingest: LiveFrameIngest,
    private readonly logger: HarnessLogger = silentHarnessLogger,
  ) {}

  publish = (
    req: HarnessAttemptRequest,
    res: Response,
    next: NextFunction,
  ): void => {
    try {
      const claims = attemptClaims(req);
      const body = postLiveFramesSchema.parse(req.body);
      if (
        body.attemptId !== claims.attemptId ||
        body.fence !== claims.fence ||
        body.frames.some((frame) => Number(frame.f) !== claims.fence)
      ) {
        throw new HarnessUnauthorizedError(
          'claims',
          'Attempt token is for another attempt',
        );
      }
      const accepted = this.ingest.publish(
        claims,
        body.channel === 'live'
          ? {
              channel: 'live',
              frames: decoded(CHAT_LIVE_CHANNEL, claims.runId, body.frames),
            }
          : {
              channel: 'activity',
              frames: decoded(ACTIVITY_LIVE_CHANNEL, claims.runId, body.frames),
            },
      );
      res.status(HTTP_STATUS.OK).json({ accepted });
    } catch (error) {
      next(this.refused(req, error));
    }
  };

  private refused(req: HarnessAttemptRequest, error: unknown): unknown {
    if (error instanceof HarnessUnauthorizedError) {
      logAuthorityRefusal(this.logger, req, error);
    }
    if (error instanceof ZodError || error instanceof BadRequestError) {
      this.logger.warn(
        'live.frames_refused',
        harnessLogMeta('live.frames_refused', {
          orgId: req.harnessAttempt?.orgId,
          runId: req.harnessAttempt?.runId,
          reason: 'invalid_request',
        }),
      );
      return new BadRequestError('Invalid live frames');
    }
    return transportError(error);
  }
}

function decoded<F extends LiveFrame>(
  channel: LiveChannel<F>,
  runId: string,
  frames: readonly WireFrame[],
): F[] {
  return frames.map((fields) => {
    const frame = decodeChannelFields(channel, runId, { ...fields });
    if (frame === null) throw new BadRequestError('Invalid live frames');
    return frame;
  });
}
