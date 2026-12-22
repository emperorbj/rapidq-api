from pydantic import BaseModel


class MessageResponse(BaseModel):
    message: str


class ApiResponse[T](MessageResponse):
    data: T
