export interface ErrorMetadata {
  [key: string]: any;
}

export abstract class BaseError extends Error {
  public readonly code: string;
  public readonly statusCode: number;
  public readonly metadata?: ErrorMetadata;
  public readonly timestamp: Date;

  constructor(
    code: string,
    message: string,
    statusCode: number,
    metadata?: ErrorMetadata,
  ) {
    super(message);
    this.name = this.constructor.name;
    this.code = code;
    this.statusCode = statusCode;
    this.metadata = metadata;
    this.timestamp = new Date();

    Error.captureStackTrace(this, this.constructor);
  }

  public toJSON(includeStack: boolean = false): Record<string, any> {
    const json: Record<string, any> = {
      name: this.name,
      code: this.code,
      statusCode: this.statusCode,
      message: this.message,
      metadata: this.metadata,
      timestamp: this.timestamp,
    };
    
    // Only include stack trace if explicitly requested (for server-side logging only)
    // Never expose stack traces to clients - security best practice
    if (includeStack) {
      json.stack = this.stack;
    }
    
    return json;
  }
}

/**
 * Attach the error that caused `error`, the way a native `{ cause }` does
 * (not enumerable, so a response body or a spread never carries it). The log
 * line then says why without the catcher logging it itself. An existing cause
 * is kept. Returns `error`.
 */
export function withCause<E extends Error>(error: E, cause: unknown): E {
  if ((error as { cause?: unknown }).cause === undefined) {
    Object.defineProperty(error, 'cause', {
      value: cause,
      writable: true,
      configurable: true,
      enumerable: false,
    });
  }
  return error;
}

const LOG_MESSAGE = Symbol('logMessage');

/**
 * Give `error` the sentence its log lines carry in place of its message, for a message written for the reader that
 * names people or things (a refusal that names who was refused). The client is still answered with the message.
 * Fixed text only: ids and enums go in fields. Not enumerable, like `withCause`, so a response body or a spread never
 * carries it. Returns `error`.
 */
export function withLogMessage<E extends Error>(
  error: E,
  logMessage: string,
): E {
  Object.defineProperty(error, LOG_MESSAGE, {
    value: logMessage,
    writable: true,
    configurable: true,
    enumerable: false,
  });
  return error;
}

/** The sentence `withLogMessage` gave `error`, if any. */
export function logMessageOf(error: Error): string | undefined {
  const value: unknown = (error as unknown as Record<symbol, unknown>)[
    LOG_MESSAGE
  ];
  return typeof value === 'string' ? value : undefined;
}
