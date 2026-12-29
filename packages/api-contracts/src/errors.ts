export const ERROR_CODES = [
  "AUTH_UNAUTHENTICATED",
  "AUTH_INVALID_CREDENTIALS",
  "AUTH_SESSION_EXPIRED",
  "AUTH_SESSION_REVOKED",
  "AUTH_FORBIDDEN",
  "VALIDATION_INVALID_ARGUMENT",
  "VALIDATION_MISSING_FIELD",
  "RESOURCE_NOT_FOUND",
  "BUSINESS_CONFLICT",
  "RATE_LIMITED",
  "SYSTEM_UNAVAILABLE",
  "SYSTEM_INTERNAL_ERROR"
] as const;

export type ErrorCode = (typeof ERROR_CODES)[number];

export interface ErrorCatalogEntry {
  readonly code: ErrorCode;
  readonly httpStatus: number;
  readonly retryable: boolean;
  readonly defaultMessage: string;
}

export const ERROR_CATALOG: Record<ErrorCode, ErrorCatalogEntry> = {
  AUTH_UNAUTHENTICATED: {
    code: "AUTH_UNAUTHENTICATED",
    httpStatus: 401,
    retryable: false,
    defaultMessage: "Authentication is required."
  },
  AUTH_INVALID_CREDENTIALS: {
    code: "AUTH_INVALID_CREDENTIALS",
    httpStatus: 401,
    retryable: false,
    defaultMessage: "Email or password is incorrect."
  },
  AUTH_SESSION_EXPIRED: {
    code: "AUTH_SESSION_EXPIRED",
    httpStatus: 401,
    retryable: false,
    defaultMessage: "Session has expired. Please sign in again."
  },
  AUTH_SESSION_REVOKED: {
    code: "AUTH_SESSION_REVOKED",
    httpStatus: 401,
    retryable: false,
    defaultMessage: "Session has been revoked."
  },
  AUTH_FORBIDDEN: {
    code: "AUTH_FORBIDDEN",
    httpStatus: 403,
    retryable: false,
    defaultMessage: "Access to this resource is forbidden."
  },
  VALIDATION_INVALID_ARGUMENT: {
    code: "VALIDATION_INVALID_ARGUMENT",
    httpStatus: 400,
    retryable: false,
    defaultMessage: "Request argument is invalid."
  },
  VALIDATION_MISSING_FIELD: {
    code: "VALIDATION_MISSING_FIELD",
    httpStatus: 422,
    retryable: false,
    defaultMessage: "Required request field is missing."
  },
  RESOURCE_NOT_FOUND: {
    code: "RESOURCE_NOT_FOUND",
    httpStatus: 404,
    retryable: false,
    defaultMessage: "Requested resource was not found."
  },
  BUSINESS_CONFLICT: {
    code: "BUSINESS_CONFLICT",
    httpStatus: 409,
    retryable: false,
    defaultMessage: "Request conflicts with current resource state."
  },
  RATE_LIMITED: {
    code: "RATE_LIMITED",
    httpStatus: 429,
    retryable: true,
    defaultMessage: "Too many requests. Please try again later."
  },
  SYSTEM_UNAVAILABLE: {
    code: "SYSTEM_UNAVAILABLE",
    httpStatus: 503,
    retryable: true,
    defaultMessage: "Dependent service is temporarily unavailable."
  },
  SYSTEM_INTERNAL_ERROR: {
    code: "SYSTEM_INTERNAL_ERROR",
    httpStatus: 500,
    retryable: true,
    defaultMessage: "An internal server error occurred."
  }
};
