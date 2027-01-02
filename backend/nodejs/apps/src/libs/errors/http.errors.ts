import { HTTP_STATUS } from '../enums/http-status.enum';
import { BaseError, ErrorMetadata } from './base.error';

export class HttpError extends BaseError {
  constructor(
    code: string,
    message: string,
    statusCode = 500,
    metadata?: ErrorMetadata,
  ) {
    super(`HTTP_${code}`, message, statusCode, metadata);
  }
}

/**
 * A 4xx that normal operation produces, such as the loser of a claim race. The
 * domain has already logged the decision with its reason, or there is none to
 * log (a route this build does not offer), so the error middleware records it
 * at info instead of as an error with a stack.
 */
export class ExpectedRefusalError extends HttpError {}

export class BadRequestError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('BAD_REQUEST', message, HTTP_STATUS.BAD_REQUEST, metadata);
  }
}

export class UnauthorizedError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('UNAUTHORIZED', message, HTTP_STATUS.UNAUTHORIZED, metadata);
  }
}
/**
 * A 401 for a credential the request submitted (a sign-in code, a password, a
 * CAPTCHA, an identity-provider token) that is wrong, expired or already used.
 * Answered like any 401; logged as bad_request, since no session expired. On a
 * route the caller is already signed in to, refuse the field with a
 * BadRequestError instead: a 401 there reads as the session ending.
 */
export class WrongCredentialError extends UnauthorizedError {}
export class GoneError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('GONE', message, HTTP_STATUS.GONE, metadata);
  }
}
export class LargePayloadError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super(
      'PAYLOAD_TOO_LARGE',
      message,
      HTTP_STATUS.PAYLOAD_TOO_LARGE,
      metadata,
    );
  }
}

/** The request stopped arriving: the client sent nothing for longer than the server waits. */
export class RequestTimeoutError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('REQUEST_TIMEOUT', message, HTTP_STATUS.REQUEST_TIMEOUT, metadata);
  }
}

export class PaymentRequiredError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('PAYMENT_REQUIRED', message, HTTP_STATUS.PAYMENT_REQUIRED, metadata);
  }
}

export class ForbiddenError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('FORBIDDEN', message, HTTP_STATUS.FORBIDDEN, metadata);
  }
}

export class NotFoundError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('NOT_FOUND', message, HTTP_STATUS.NOT_FOUND, metadata);
  }
}

/** A buffer write to a document that a newer stored write has replaced (404, so callers that treat a missing document upload a replacement). */
export class DocumentRetiredError extends BaseError {
  constructor(
    message = 'Document has been replaced and takes no in-place writes',
  ) {
    super('DOCUMENT_RETIRED', message, HTTP_STATUS.NOT_FOUND, {
      logLevel: 'warn',
    });
  }
}

export class ConflictError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('CONFLICT', message, HTTP_STATUS.CONFLICT, metadata);
  }
}

/**
 * A save that lost every compare-and-set attempt to another save. The caller's change was not applied and saving
 * again applies it, so the answer is a 409; but real contention rarely wins every attempt, while a stuck store does,
 * so the error middleware logs it at error to keep it alerting. `setting` (a config section such as `slack_bot`) and
 * `attempts` go in the metadata, never a value.
 */
export class CompareAndSetExhaustedError extends ConflictError {
  constructor(message: string, setting: string, attempts: number) {
    super(message, { setting, attempts });
  }
}

export class PreconditionFailedError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('PRECONDITION_FAILED', message, 412, metadata);
  }
}

export class TooManyRequestsError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super(
      'TOO_MANY_REQUESTS',
      message,
      HTTP_STATUS.TOO_MANY_REQUESTS,
      metadata,
    );
  }
}

export class InternalServerError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super(
      'INTERNAL_SERVER_ERROR',
      message,
      HTTP_STATUS.INTERNAL_SERVER,
      metadata,
    );
  }
}

export class ServiceUnavailableError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super(
      'SERVICE_UNAVAILABLE',
      message,
      HTTP_STATUS.SERVICE_UNAVAILABLE,
      metadata,
    );
  }
}

export class BadGatewayError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('BAD_GATEWAY', message, HTTP_STATUS.BAD_GATEWAY, metadata);
  }
}

export class GatewayTimeoutError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('GATEWAY_TIMEOUT', message, HTTP_STATUS.GATEWAY_TIMEOUT, metadata);
  }
}

export class UnprocessableEntityError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super(
      'UNPROCESSABLE_ENTITY',
      message,
      HTTP_STATUS.UNPROCESSABLE_ENTITY,
      metadata,
    );
  }
}

export class UnsupportedMediaTypeError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super(
      'UNSUPPORTED_MEDIA_TYPE',
      message,
      HTTP_STATUS.UNSUPPORTED_MEDIA_TYPE,
      metadata,
    );
  }
}

export class NotImplementedError extends HttpError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('NOT_IMPLEMENTED', message, HTTP_STATUS.NOT_IMPLEMENTED, metadata);
  }
}
