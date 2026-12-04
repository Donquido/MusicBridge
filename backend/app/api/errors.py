from starlette.exceptions import HTTPException


class ApiError(HTTPException):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(status_code, detail=code)
        self.code = code
