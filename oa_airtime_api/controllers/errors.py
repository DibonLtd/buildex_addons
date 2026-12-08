class ApiError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class IdempotencyConflict(ApiError):
    def __init__(self):
        super().__init__(
            "idempotency_key_conflict",
            "This Idempotency-Key was already used with a different request body.",
            409,
        )


class IdempotencyInProgress(ApiError):
    def __init__(self):
        super().__init__(
            "idempotency_in_progress",
            "A request with this Idempotency-Key is already being processed.",
            409,
        )
