from pydantic import BaseModel, EmailStr, Field


class ForgotRequest(BaseModel):
    email: EmailStr


class Accepted(BaseModel):
    """The same answer whoever asked for what: nothing says whether the
    account exists."""

    accepted: bool = True


class ResetRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    # the length rules are checked in the service, which answers with a code
    password: str = Field(min_length=1, max_length=1024)


class ChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    new_password: str = Field(min_length=1, max_length=1024)


class Done(BaseModel):
    ok: bool = True
    # sessions of the account that were ended
    revoked: int = 0


class LinkSent(BaseModel):
    sent: bool = True
