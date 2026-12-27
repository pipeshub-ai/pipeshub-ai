import { z } from 'zod';
import { CrawlingScheduleType } from '../schema/enums';
import { integerCheck } from '../../../libs/utils/zod-formats';

// Caps on schedule inputs, so a body at the JSON size limit cannot make the validator walk millions of entries or carry megabyte strings into the job store.
const DAYS_IN_WEEK = 7;
const MAX_TIMEZONE_LENGTH = 128;
const MAX_DESCRIPTION_LENGTH = 500;

const TimezoneSchema = z.string().max(MAX_TIMEZONE_LENGTH);

// Base Schedule Configuration Schemas
const BaseScheduleConfigSchema = z.object({
  scheduleType: z.enum(CrawlingScheduleType),
  isEnabled: z.boolean().default(true),
  timezone: TimezoneSchema.default('UTC'),
});

const HourlyScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.HOURLY),
  minute: z.number().min(0).max(59),
  interval: z.number().min(1).max(24).default(1),
});

const DailyScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.DAILY),
  hour: z.number().min(0).max(23),
  minute: z.number().min(0).max(59),
});

const WeeklyScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.WEEKLY),
  // At most one entry per day: zod reads the array before any element check, so the length cap is what bounds the work.
  daysOfWeek: z
    .array(z.number().min(0).max(6))
    .min(1)
    .max(DAYS_IN_WEEK)
    .refine((days) => new Set(days).size === days.length, {
      message: 'daysOfWeek must not repeat a day',
    }),
  hour: z.number().min(0).max(23),
  minute: z.number().min(0).max(59),
});

const MonthlyScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.MONTHLY),
  dayOfMonth: z.number().min(1).max(31),
  hour: z.number().min(0).max(23),
  minute: z.number().min(0).max(59),
});

const CustomScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.CUSTOM),
  // Capped like the harness schedules: bullmq 5's cron-parser expands a long field until the process runs out of memory (GHSA-r9w7-75q6-r884).
  cronExpression: z
    .string()
    .max(120)
    .regex(/^(\S+\s+){4}\S+$/, 'Invalid cron expression format'),
  description: z.string().max(MAX_DESCRIPTION_LENGTH).optional(),
});

const OnceScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.ONCE),
  scheduledTime: z.iso.datetime(),
});

const IntervalScheduleConfigSchema = BaseScheduleConfigSchema.extend({
  scheduleType: z.literal(CrawlingScheduleType.INTERVAL),
  scheduleConfig: z.object({
    intervalMinutes: z.number().check(integerCheck()).min(1).max(60 * 24 * 365),
    timezone: TimezoneSchema.optional(),
  }),
});

// Discriminated Union for Schedule Config
const ScheduleConfigSchema = z.discriminatedUnion('scheduleType', [
  HourlyScheduleConfigSchema,
  DailyScheduleConfigSchema,
  WeeklyScheduleConfigSchema,
  MonthlyScheduleConfigSchema,
  CustomScheduleConfigSchema,
  OnceScheduleConfigSchema,
  IntervalScheduleConfigSchema,
]);

// connector type schema
export const ConnectorTypeSchema = z.object({
  params: z.object({
    connector: z.string(),
    connectorId: z.string(),
  }),
});

// Main API Request Schema
export const CrawlingScheduleRequestSchema = z.object({
  params: z.object({
    connector: z.string(),
    connectorId: z.string(),
  }),
  body: z.object({
    scheduleConfig: ScheduleConfigSchema,
    priority: z.number().min(1).max(10).default(5),
    maxRetries: z.number().min(0).max(10).default(3),
    timeout: z.number().min(1000).max(600000).default(300000), // 5 minutes default
  }),
  headers: z.object({
    authorization: z.string(),
  }),
});

// Job Status Request Schema
export const JobStatusRequestSchema = z.object({
  params: z.object({
    connector: z.string(),
    connectorId: z.string(),
  }),
  headers: z.object({
    authorization: z.string(),
  }),
});
