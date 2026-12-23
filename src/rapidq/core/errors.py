class AppError(Exception):
    status_code = 400
    headers: dict[str, str] | None = None

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class NotFoundError(AppError):
    status_code = 404


class ConflictError(AppError):
    status_code = 409


class AuthenticationError(AppError):
    status_code = 401

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.headers = {"WWW-Authenticate": "Bearer"}


class ForbiddenError(AppError):
    status_code = 403


class EmailDeliveryError(AppError):
    status_code = 503


class EmailRejectedError(EmailDeliveryError):
    """The provider refused this message, so sending it again won't help."""


class EmailOutcomeUnknownError(EmailDeliveryError):
    """The request reached the provider but no answer came back; it may have been sent."""


class InvalidRequestError(AppError):
    status_code = 422


class RateLimitError(AppError):
    status_code = 429

    def __init__(self, detail: str, retry_after_seconds: int) -> None:
        super().__init__(detail)
        self.headers = {"Retry-After": str(retry_after_seconds)}
