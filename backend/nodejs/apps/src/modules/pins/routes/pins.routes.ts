import {
  Router,
  type NextFunction,
  type Request,
  type Response,
} from 'express';
import type { Container } from 'inversify';
import { servesNoRoute } from '../../../libs/http/serving-router';
import type { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireAppSession } from '../../../libs/middlewares/require-app-session.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { requirePerson } from '../../dashboards/middlewares/require-person.middleware';
import type { AppConfig } from '../../tokens_manager/config/config';
import { createPinsController } from '../controller/pins.controller';
import { PinsService } from '../services/pins.service';
import { ArtifactsSource } from '../sources/artifacts.source';
import { dashboardsSource } from '../sources/dashboards.source';
import { pinItemSchema } from '../validators/pins.validators';

export const PINS_API_PREFIX = '/api/v1/pins';

/** What a person has pinned is theirs alone, and an item can close at any moment: no browser and no proxy keeps an answer. */
const noStore = servesNoRoute(function noStore(
  _req: Request,
  res: Response,
  next: NextFunction,
): void {
  res.setHeader('Cache-Control', 'no-store');
  next();
}, 'sets Cache-Control: no-store and passes on');

/** A person's own pins. No program and no run reads or changes them, so every route admits only the app's own session. */
export function createPinsRouter(
  container: Container,
  answerAfterMs?: number,
): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const authenticate = authMiddleware.authenticate.bind(authMiddleware);
  const pins = createPinsController(
    new PinsService(
      [
        dashboardsSource,
        new ArtifactsSource(() => container.get<AppConfig>('AppConfig')),
      ],
      answerAfterMs,
    ),
  );

  router.use(noStore);
  router.get('/', authenticate, requireAppSession, requirePerson, pins.list);
  router.put(
    '/:kind/:id',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(pinItemSchema),
    pins.pin,
  );
  router.delete(
    '/:kind/:id',
    authenticate,
    requireAppSession,
    requirePerson,
    pins.unpin,
  );
  return router;
}
