import { HttpMethod } from '../../enums/http-methods.enum';
import { BaseCommand } from '../command.interface';
import { upstreamFetch } from '../../http/upstream-call';

export interface ConnectorServiceCommandOptions {
  uri: string;
  method: HttpMethod;
  headers?: Record<string, string>;
  queryParams?: Record<string, string | number | boolean>;
  body?: any;
  /** Abort an attempt after this long. A timed-out request is not retried: the service
   * may still be doing the work. */
  timeoutMs?: number;
  /** Attempts in all, the first included. Defaults to 3; pass 1 for a request that must not
   * be sent twice. */
  retries?: number;
}

export interface ConnectorServiceResponse<T> {
  statusCode: number;
  data?: T;
  msg?: string;
  headers?: Record<string, string>;
}

const isTimeout = (error: unknown): boolean =>
  (error as { name?: unknown } | null)?.name === 'TimeoutError';

export class ConnectorServiceCommand<T> extends BaseCommand<ConnectorServiceResponse<T>> {
  protected readonly method: HttpMethod;
  private body?: any;
  private timeoutMs?: number;
  private retries: number;

  constructor(options: ConnectorServiceCommandOptions) {
    super(options.uri, options.queryParams, options.headers);
    this.method = options.method;
    this.body = this.sanitizeBody(options.body);
    this.headers = this.sanitizeHeaders(options.headers || {});
    this.timeoutMs = options.timeoutMs;
    this.retries = options.retries ?? 3;
  }

  private attempt(
    url: string,
    requestOptions: RequestInit,
    attempt: number,
  ): Promise<Response> {
    return upstreamFetch(
      url,
      this.timeoutMs
        ? { ...requestOptions, signal: AbortSignal.timeout(this.timeoutMs) }
        : requestOptions,
      attempt,
    );
  }
  
  // Execute the HTTP request based on the provided options.
  public async execute(): Promise<ConnectorServiceResponse<T>> {
    const url = this.buildUrl();
    const requestOptions: RequestInit = {
      method: this.method,
      headers: this.headers,
      body: this.body,
    };

    const response = await this.fetchWithRetry(
      (n) => this.attempt(url, requestOptions, n),
      this.retries,
      300,
      (error) => !isTimeout(error),
    );

    const data = await this.readBody<T>(response);

    // Convert Headers object to plain object
    const responseHeaders: Record<string, string> = {};
    response.headers.forEach((value, key) => {
      responseHeaders[key] = value;
    });
    
    return {
      statusCode: response.status,
      data: data,
      msg: response.statusText,
      headers: responseHeaders,
    };
  }
}
