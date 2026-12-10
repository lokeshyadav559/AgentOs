"""Shared service error: an HTTP status + message the API returns as {"error": message}."""


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
