import logging

from fastapi import FastAPI, Request

from api.routes import router


logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
logger = logging.getLogger("uvicorn.error")
app = FastAPI(title="MR Guard")
app.include_router(router)


@app.middleware("http")
async def log_errors(request: Request, call_next):
    response = await call_next(request)
    if response.status_code >= 400:
        route = request.scope.get("route")
        path = route.path if route else "unknown"
        log = logger.error if response.status_code >= 500 else logger.warning
        log(f"{request.method} {path} {response.status_code}")
    return response
