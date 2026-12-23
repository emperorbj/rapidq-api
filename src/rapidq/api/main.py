from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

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
