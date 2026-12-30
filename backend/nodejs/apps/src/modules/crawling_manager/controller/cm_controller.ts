import { NextFunction, Response } from 'express';
import {
  CUSTOM_SOURCE_TYPE,
  NOT_SYNCED_MESSAGE,
} from '../../custom_source/source-type';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { CrawlingSchedulerService } from '../services/crawling_service';
import { bindLogContext } from '../../../libs/context/request-context';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import {
  BadRequestError,
  ForbiddenError,
} from '../../../libs/errors/http.errors';
import {
  buildProxyHeaders,
  isUserAdmin,
} from '../../tokens_manager/controllers/connector.controllers';
import {
  ConnectorInstanceSummary,
  fetchConnectorInstanceSummary,
} from '../../tokens_manager/utils/connector.utils';
import { AppConfig } from '../../tokens_manager/config/config';
import { connectionLimitOf } from '../../../libs/utils/connection-limit';

const validateConnectorAccess = async (
  req: AuthenticatedUserRequest,
  connectorId: string,
  appConfig: AppConfig,
): Promise<ConnectorInstanceSummary> => {
  const { userId } = req.user as { userId: string };
  const isAdmin = await isUserAdmin(req);
  const connector = await fetchConnectorInstanceSummary(
    connectorId,
    appConfig,
    buildProxyHeaders(req),
  );

  if (connector.scope === 'team' && !isAdmin) {
    throw new ForbiddenError('You are not authorized to schedule this connector');
  }

  if (connector.scope === 'personal' && connector.createdBy !== userId) {
    throw new ForbiddenError('You are not authorized to schedule this connector');
  }
  // Bound once access is decided: every later line of the request, the access line included, names the connector.
  bindLogContext({ connector_id: connectorId, connector_type: connector.type });
  return connector;
};

// The type a connector's schedule is kept under: its own, whatever the address says. With the address's, a wrong one
// answered "removed" and left the schedule running.
const ownType = (
  instance: ConnectorInstanceSummary,
  inAddress: string,
): string => instance.type || inAddress;

export const scheduleCrawlingJob =
  (crawlingService: CrawlingSchedulerService, appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { scheduleConfig, priority, maxRetries } = req.body;
    const { connectorId } = req.params as { connectorId: string };
    const { userId, orgId } = req.user as { userId: string; orgId: string };

    try {
      if (!connectorId) {
        throw new BadRequestError('Connector ID is required');
      }

      const instance = await validateConnectorAccess(req, connectorId, appConfig);
      // The connector service reads the sync action out of the event type built
      // from this name, so it must be the instance's own type, never the path segment.
      const connectorType: string | undefined = instance.type;
      if (!connectorType) {
        throw new BadRequestError('Connector type is missing for this connector');
      }

      if (connectorType === CUSTOM_SOURCE_TYPE) {
        throw new BadRequestError(NOT_SYNCED_MESSAGE);
      }

      const job = await crawlingService.scheduleJob(
        connectorType,
        connectorId,
        scheduleConfig,
        orgId,
        userId,
        {
          priority,
          maxRetries,
        },
      );

      if (job === null) {
        res
          .status(HTTP_STATUS.OK)
          .json({ success: true, message: 'Schedule turned off', data: null });
        return;
      }
      res.status(HTTP_STATUS.CREATED).json({
        success: true,
        message: 'Crawling job scheduled successfully',
        data: {
          jobId: job.id,
          connector: connectorType,
          scheduleConfig,
          scheduledAt: new Date(),
          connectorId,
        },
      });
    } catch (error) {
      next(error);
    }
  };

export const getCrawlingJobStatus =
  (crawlingService: CrawlingSchedulerService, appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { connector, connectorId } = req.params as { connector: string; connectorId: string };
    const { orgId } = req.user as { orgId: string };

    try {
      const instance = await validateConnectorAccess(
        req,
        connectorId,
        appConfig,
      );
      const jobStatus = await crawlingService.getJobStatus(
        ownType(instance, connector),
        connectorId,
        orgId,
      );

      if (!jobStatus) {
        res.status(HTTP_STATUS.NOT_FOUND).json({
          success: false,
          message: 'No scheduled job found for this connector',
          data: null,
        });
        return;
      }

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'Job status retrieved successfully',
        data: jobStatus,
      });
    } catch (error) {
      next(error);
    }
  };

export const removeCrawlingJob =
  (crawlingService: CrawlingSchedulerService, appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { connector, connectorId } = req.params as { connector: string; connectorId: string };
    const { orgId } = req.user as { orgId: string };

    try {
      const instance = await validateConnectorAccess(
        req,
        connectorId,
        appConfig,
      );
      await crawlingService.removeJob(
        ownType(instance, connector),
        connectorId,
        orgId,
      );

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'Crawling job removed successfully',
      });
    } catch (error) {
      next(error);
    }
  };

export const getAllCrawlingJobStatus =
  (crawlingService: CrawlingSchedulerService) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { orgId } = req.user as { orgId: string };

    try {
      // A token with a knowledge limit lists only the connectors it names.
      const jobStatuses = await crawlingService.getAllJobs(
        orgId,
        connectionLimitOf(req.user)?.apps,
      );

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'All job statuses retrieved successfully',
        data: jobStatuses,
      });
    } catch (error) {
      next(error);
    }
  };

export const removeAllCrawlingJob =
  (crawlingService: CrawlingSchedulerService) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { orgId } = req.user as { orgId: string };

    try {
      await crawlingService.removeAllJobs(orgId);

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'All crawling jobs removed successfully',
      });
    } catch (error) {
      next(error);
    }
  };

export const pauseCrawlingJob =
  (crawlingService: CrawlingSchedulerService, appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { connector, connectorId } = req.params as { connector: string; connectorId: string };
    const { orgId } = req.user as { orgId: string };

    try {
      const instance = await validateConnectorAccess(
        req,
        connectorId,
        appConfig,
      );
      const type = ownType(instance, connector);
      await crawlingService.pauseJob(type, connectorId, orgId);

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'Crawling job paused successfully',
        data: {
          connector: type,
          orgId,
          pausedAt: new Date(),
        },
      });
    } catch (error) {
      next(error);
    }
  };

export const resumeCrawlingJob =
  (crawlingService: CrawlingSchedulerService, appConfig: AppConfig) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { connector, connectorId } = req.params as { connector: string; connectorId: string };
    const { orgId } = req.user as { orgId: string };

    try {
      const instance = await validateConnectorAccess(
        req,
        connectorId,
        appConfig,
      );
      const type = ownType(instance, connector);
      await crawlingService.resumeJob(type, connectorId, orgId);

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'Crawling job resumed successfully',
        data: {
          connector: type,
          orgId,
          resumedAt: new Date(),
        },
      });
    } catch (error) {
      next(error);
    }
  };

export const getQueueStats =
  (crawlingService: CrawlingSchedulerService) =>
  async (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
    const { orgId } = req.user as { orgId: string };
    try {
      // A token with a knowledge limit counts only the connectors it names.
      const stats = await crawlingService.getQueueStats(
        orgId,
        connectionLimitOf(req.user)?.apps,
      );

      res.status(HTTP_STATUS.OK).json({
        success: true,
        message: 'Queue statistics retrieved successfully',
        data: stats,
      });
    } catch (error) {
      next(error);
    }
  };
