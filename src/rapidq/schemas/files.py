from pydantic import BaseModel, Field


class FileUploadCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=255, examples=["sales.csv"])
    content_type: str = Field(
        default="application/octet-stream",
        max_length=127,
        pattern=r"^[\w.+-]+/[\w.+-]+$",
        examples=["text/csv"],
    )


class FileUploadResponse(BaseModel):
    key: str
    upload_url: str
    # Send these as multipart form fields, with the file last, in a field named "file"
    upload_fields: dict[str, str]
    max_size_bytes: int
    expires_in_seconds: int


class FileDownloadResponse(BaseModel):
    key: str
    url: str
    expires_in_seconds: int
