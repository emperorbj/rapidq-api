from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rapidq.api.routes import auth, jobs, projects
from rapidq.core.config import get_settings, require_jwt_secret
from rapidq.core.errors import AppError, AuthenticationError

# Fail at startup, not on the first login, if the API is missing its signing secret
require_jwt_secret()

app = FastAPI(title=get_settings().app_name)
app.include_router(auth.router)
app.include_router(projects.router)
app.include_router(jobs.router)


@app.exception_handler(AppError)
async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
    headers = (
        {"WWW-Authenticate": "Bearer"} if isinstance(exc, AuthenticationError) else None
    )
    return JSONResponse(
        status_code=exc.status_code, content={"detail": exc.detail}, headers=headers
    )


@app.get("/health", include_in_schema=False)
def health() -> dict[str, str]:
    return {"status": "ok"}
