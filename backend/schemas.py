from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, StringConstraints, model_validator

from db_models import ReadingStatus


class GoogleLogin(BaseModel):
    credential: Annotated[str, StringConstraints(min_length=1, max_length=8192)]


class Login(BaseModel):
    email: EmailStr
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Register(Login):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=40)]
    password: Annotated[str, StringConstraints(min_length=12, max_length=128)]


class VerificationRequest(BaseModel):
    challenge_id: Annotated[str, StringConstraints(min_length=32, max_length=64)]


class VerifyEmail(VerificationRequest):
    code: Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]


class Account(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    email: EmailStr
    created_at: datetime


class StatusUpdate(BaseModel):
    reading_status: ReadingStatus


class ReadingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reading_status: ReadingStatus | None = None
    note: Annotated[str, StringConstraints(max_length=2000)] | None = None

    @model_validator(mode="after")
    def require_update(self):
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Provide a reading status or note; use an empty string to clear a note.")
        return self


class SaveBook(StatusUpdate):
    isbn: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    reading_status: ReadingStatus = ReadingStatus.want_to_read


class Book(BaseModel):
    isbn: str
    title: str
    author: str
    image: str


class ReadingItem(StatusUpdate):
    note: str = ""
    id: int
    isbn: str
    created_at: datetime
    updated_at: datetime
    book: Book
