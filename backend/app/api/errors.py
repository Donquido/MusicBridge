from starlette.exceptions import HTTPException


class ApiError(HTTPException):
    def __init__(
        self, status_code: int, code: str, *, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(status_code, detail=code, headers=headers)
        self.code = code
