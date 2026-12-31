import sentry_sdk
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from sentry_sdk.integrations.aws_lambda import AwsLambdaIntegration

from rapidq.api.routes import (
    auth,
    files,
    jobs,
    metrics,
    project_jobs,
    projects,
    workers,
)
from rapidq.core.config import get_settings, require_jwt_secret
from rapidq.core.errors import AppError


def init_sentry() -> None:
    settings = get_settings()
    dsn = settings.sentry_dsn.get_secret_value() if settings.sentry_dsn else ""
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.environment,
        # Sends pending errors before Lambda freezes the function; does nothing locally
        integrations=[AwsLambdaIntegration()],
        # Never send request bodies, user identity, local variables or SQL values
        data_collection={
            "user_info": False,
            "http_bodies": [],
            "stack_frame_variables": False,
            "database_query_data": False,
        },
    )


init_sentry()

# Fail at startup, not on the first login, if the API is missing its signing secret
require_jwt_secret()

app = FastAPI(title=get_settings().app_name)
# Lets the browser dashboard on another origin call the API; tokens go in headers, not cookies
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origins,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)
app.include_router(auth.router)
app.include_router(projects.router)
app.include_router(project_jobs.router)
app.include_router(jobs.router)
app.include_router(workers.router)
app.include_router(metrics.router)
app.include_router(files.router)


@app.exception_handler(AppError)
async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers
    )


@app.get("/health", include_in_schema=False)
def health() -> dict[str, str]:
    return {"status": "ok"}


# Proves to Panga that we own this host; the code is public by design, not a secret
@app.get(
    "/.well-known/panga-verification.txt",
    include_in_schema=False,
    response_class=PlainTextResponse,
)
def panga_verification() -> str:
    return "panga-RwFe3tm8KdCm8OHHRlJCmGG-s0drPJsQ1gqlXRn4wCk"
