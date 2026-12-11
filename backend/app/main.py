from fastapi import FastAPI, Response, status
from sqlalchemy.exc import SQLAlchemyError

from .admin import router as admin_router
from .analytics_api import router as analytics_router
from .auth import router as auth_router
from .database import database_ready
from .llm_api import router as llm_router
from .predictions_api import router as predictions_router
from .requirements_api import router as requirements_router
from .students import router as students_router
from .uploads import router as uploads_router
from .validation import router as validation_router
from .workflow_api import router as workflows_router

app = FastAPI(title="Campus Placement API")
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(analytics_router)
app.include_router(students_router)
app.include_router(uploads_router)
app.include_router(validation_router)
app.include_router(llm_router)
app.include_router(predictions_router)
app.include_router(requirements_router)
app.include_router(workflows_router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/ready", responses={503: {"description": "Database unavailable"}})
def readiness(response: Response):
    try:
        if database_ready():
            return {"status": "ready", "database": "connected"}
    except (SQLAlchemyError, KeyError, ValueError):
        # The health response should not expose credentials or connection details.
        pass

    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "unavailable", "database": "unavailable"}
