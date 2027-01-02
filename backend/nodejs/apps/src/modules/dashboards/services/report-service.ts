import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import type { AppConfig } from '../../tokens_manager/config/config';
import { askQueryService, type Json, type Requester } from './tile-service';

/** A report counts every tile once more, looks up what it was made from and is written to storage. */
export const MAKE_WAIT_MS = 60_000;
/** Reading one looks up the names of the people in it, for 5 s at the most. */
export const SHOW_WAIT_MS = 30_000;

/**
 * The query service's routes for reports of dashboards. It makes one as the person whose token is passed on, and shows one with
 * the names this person may see. Nothing is kept here, and nothing is sent twice: a second try could make a second report.
 */
export class ReportService {
  constructor(private readonly config: Pick<AppConfig, 'aiBackend'>) {}

  make(from: Requester, ask: Json): Promise<Json> {
    return askQueryService(from, 'make a report', {
      uri: `${this.config.aiBackend}/api/v1/dashboard-reports`,
      method: HttpMethod.POST,
      body: ask,
      timeoutMs: MAKE_WAIT_MS,
      expected: 201,
    });
  }

  show(from: Requester, reportId: string): Promise<Json> {
    return askQueryService(from, 'open a report', {
      uri: `${this.config.aiBackend}/api/v1/dashboard-reports/${encodeURIComponent(reportId)}`,
      method: HttpMethod.GET,
      timeoutMs: SHOW_WAIT_MS,
      expected: 200,
    });
  }
}
