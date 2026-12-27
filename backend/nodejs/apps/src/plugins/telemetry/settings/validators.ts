import { z } from 'zod';
import { urlCheck } from '../../../libs/utils/zod-formats';

/** PUT /metricsCollection/toggle and its service-token twin: stored as the string "true" or "false". */
export const metricsCollectionToggleSchema = z.object({
  body: z
    .object({
      enableMetricCollection: z.boolean(),
    })
    .transform((data) => {
      return {
        enableMetricCollection: data.enableMetricCollection.toString(),
      };
    }),
});

/** PATCH /metricsCollection/pushInterval: stored as a string. */
export const metricsCollectionPushIntervalSchema = z.object({
  body: z
    .object({
      pushIntervalMs: z.number(),
    })
    .transform((data) => {
      return {
        pushIntervalMs: data.pushIntervalMs.toString(),
      };
    }),
});

/** PATCH /metricsCollection/serverUrl. */
export const metricsCollectionRemoteServerSchema = z.object({
  body: z.object({
    serverUrl: z.string().check(urlCheck()),
  }),
});
