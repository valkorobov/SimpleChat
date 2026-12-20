class AppError(Exception):
    """Stable public code. Never include request content or underlying exceptions."""

    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
