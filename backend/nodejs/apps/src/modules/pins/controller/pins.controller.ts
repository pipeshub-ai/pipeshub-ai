import type { NextFunction, Response } from 'express';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { personOf } from '../../dashboards/middlewares/require-person.middleware';
import type { PinsService } from '../services/pins.service';

type Handler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

const handle =
  (
    run: (req: AuthenticatedUserRequest, res: Response) => Promise<void>,
  ): Handler =>
  async (req, res, next) => {
    try {
      await run(req, res);
    } catch (error) {
      next(error);
    }
  };

const named = (req: AuthenticatedUserRequest): { kind: string; id: string } =>
  req.params as { kind: string; id: string };

export function createPinsController(
  pins: PinsService,
): Record<'list' | 'pin' | 'unpin', Handler> {
  return {
    list: handle(async (req, res) => {
      res.json(await pins.list(req, personOf(req)));
    }),

    pin: handle(async (req, res) => {
      const { kind, id } = named(req);
      res.json(await pins.pin(req, personOf(req), kind, id));
    }),

    unpin: handle(async (req, res) => {
      const { kind, id } = named(req);
      await pins.unpin(personOf(req), kind, id);
      res.status(204).end();
    }),
  };
}
