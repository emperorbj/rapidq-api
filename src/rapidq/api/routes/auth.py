from fastapi import APIRouter, status

from rapidq.api.deps import ClientIp, CurrentUser, DbSession
from rapidq.core.security import create_access_token
from rapidq.models import User
from rapidq.schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserResponse,
    VerifyEmailRequest,
)
from rapidq.schemas.common import ApiResponse, MessageResponse
from rapidq.services import auth as auth_service
from rapidq.services import auth_limits

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(
    body: RegisterRequest, db: DbSession, ip: ClientIp
) -> ApiResponse[UserResponse]:
    auth_limits.check_register(db, ip)
    user = auth_service.register_user(db, body.email, body.password)
    return ApiResponse(
        message="Account created. Check your email for a 6-digit verification code.",
        data=UserResponse.model_validate(user),
    )


@router.post("/login")
def login(
    body: LoginRequest, db: DbSession, ip: ClientIp
) -> ApiResponse[TokenResponse]:
    auth_limits.check_login(db, ip, auth_service.normalize_email(body.email))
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
    body: ResendVerificationRequest, db: DbSession, ip: ClientIp
) -> MessageResponse:
    auth_limits.check_email_request(db, ip, auth_service.normalize_email(body.email))
    auth_service.resend_verification_code(db, body.email)
    # Same reply whether or not the account exists, so emails can't be enumerated here
    return MessageResponse(
        message="If the account needs verification, a new code has been sent."
    )


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
def forgot_password(
    body: ForgotPasswordRequest, db: DbSession, ip: ClientIp
) -> MessageResponse:
    auth_limits.check_email_request(db, ip, auth_service.normalize_email(body.email))
    auth_service.request_password_reset(db, body.email)
    # Same reply whether or not the account exists
    return MessageResponse(
        message="If that email has an account, a password reset code has been sent."
    )


@router.post("/reset-password")
def reset_password(body: ResetPasswordRequest, db: DbSession) -> MessageResponse:
    auth_service.reset_password(db, body.token, body.new_password)
    return MessageResponse(message="Password changed. Log in with your new password.")
