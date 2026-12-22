from fastapi import APIRouter, status

from rapidq.api.deps import CurrentUser, DbSession
from rapidq.core.security import create_access_token
from rapidq.models import User
from rapidq.schemas.auth import (
    LoginRequest,
    RegisterRequest,
    ResendVerificationRequest,
    TokenResponse,
    UserResponse,
    VerifyEmailRequest,
)
from rapidq.schemas.common import ApiResponse, MessageResponse
from rapidq.services import auth as auth_service

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(body: RegisterRequest, db: DbSession) -> ApiResponse[UserResponse]:
    user = auth_service.register_user(db, body.email, body.password)
    return ApiResponse(
        message="Account created. Check your email for a 6-digit verification code.",
        data=UserResponse.model_validate(user),
    )


@router.post("/login")
def login(body: LoginRequest, db: DbSession) -> ApiResponse[TokenResponse]:
    user = auth_service.authenticate_user(db, body.email, body.password)
    token, expires_in = create_access_token(user.id)
    return ApiResponse(
        message="Logged in successfully.",
        data=TokenResponse(access_token=token, expires_in=expires_in),
    )


@router.get("/me", response_model=UserResponse)
def me(user: CurrentUser) -> User:
    return user


@router.post("/verify-email")
def verify_email(body: VerifyEmailRequest, db: DbSession) -> ApiResponse[UserResponse]:
    user = auth_service.verify_email(db, body.email, body.code)
    return ApiResponse(
        message="Email verified. You can now create projects and API keys.",
        data=UserResponse.model_validate(user),
    )


@router.post("/resend-verification", status_code=status.HTTP_202_ACCEPTED)
def resend_verification(
    body: ResendVerificationRequest, db: DbSession
) -> MessageResponse:
    auth_service.resend_verification_code(db, body.email)
    # Same reply whether or not the account exists, so emails can't be enumerated here
    return MessageResponse(
        message="If the account needs verification, a new code has been sent."
    )
