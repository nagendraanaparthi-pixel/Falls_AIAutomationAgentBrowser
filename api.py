"""
FastAPI: run the FallsAI click-flow health check.

  POST /api/v1/health-check
  Authorization: Basic base64(FALLSAI_USERNAME:FALLSAI_PASSWORD)   (same values as .env)
  Body (optional): {"headless": true, "url": "<login url>", "app_url": "<app url>"}

The Microsoft login and the URLs (FALLSAI_URL1 / FALLSAI_URL2) are read from .env, so they never
travel in the request.

Returns JSON: step-by-step results, with failed API requests (method, url, status, response).

Start:
  python -m uvicorn api:api --host 0.0.0.0 --port 8000
"""

import secrets
from typing import Any, Dict, List, Optional

from fastapi import Body, Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field, field_validator

from fallsai_check import config, run_check

api = FastAPI(
    title="FallsAI Health Check",
    description=(
        "Runs browser login -> app page -> sidebar click flow. After every click the page's "
        "Fetch/XHR calls are captured; any non-2xx, network error or hung request is returned "
        "with its response body and payload. Protected with HTTP Basic Auth (the Microsoft email / "
        "password from .env). Set headless=true for no browser UI, headless=false for visible UI."
    ),
    version="1.0.0",
)

security = HTTPBasic()


class HealthCheckRequest(BaseModel):
    headless: bool = Field(
        False,
        description="true = run browser headless (no UI); false = run with visible UI",
    )
    url: Optional[str] = Field(
        None,
        description="Login page URL (link 1). Optional: defaults to FALLSAI_URL1 from .env.",
    )
    app_url: Optional[str] = Field(
        None,
        description="App page URL (link 2). Optional: defaults to FALLSAI_URL2 from .env.",
    )

    @field_validator("url", "app_url", mode="before")
    @classmethod
    def _clean_url(cls, v):
        """Blank / Swagger placeholder -> None (use .env). Anything else must be a real URL."""
        if v is None:
            return None
        v = str(v).strip()
        if v == "" or v.lower() in ("string", "null", "none"):
            return None
        if not v.lower().startswith(("http://", "https://")):
            raise ValueError("must be a full URL starting with http:// or https://")
        return v

    model_config = {"json_schema_extra": {"example": {"headless": False}}}


class FailedRequest(BaseModel):
    method: str
    url: str
    status_code: Optional[int] = Field(None, description="HTTP status code (0 = no response)")
    error: Optional[str] = Field(None, description="Error / response body / request payload")


class Step(BaseModel):
    name: str
    status: str = Field(..., description="PASS | FAIL | SKIPPED")
    detail: str = ""
    seconds: float = 0
    output: str = Field("", description="API calls captured for this step")
    failed_requests: List[FailedRequest] = Field(default_factory=list)


class HealthCheckResponse(BaseModel):
    run_id: str
    status: str = Field(..., description="PASS | FAIL | ERROR")
    message: str
    headless: bool = Field(False, description="Whether this run used headless browser")
    url: Optional[str] = Field(None, description="Login URL used for this run")
    login_check: Optional[str] = Field(
        None,
        description="PASS | PASS (session had expired, re-login) | FAIL | SKIPPED | N/A",
    )
    total_steps: int
    passed_count: int
    failed_count: int
    steps: List[Step] = Field(default_factory=list)
    duration_seconds: float

    model_config = {
        "json_schema_extra": {
            "example": {
                "run_id": "string",
                "status": "string",
                "message": "string",
                "headless": False,
                "url": "string",
                "login_check": "string",
                "total_steps": 0,
                "passed_count": 0,
                "failed_count": 0,
                "steps": [
                    {
                        "name": "string",
                        "status": "string",
                        "detail": "string",
                        "seconds": 0,
                        "output": "string",
                        "failed_requests": [
                            {"method": "string", "url": "string", "status_code": 0, "error": "string"}
                        ],
                    }
                ],
                "duration_seconds": 0,
            }
        }
    }


def verify_api_user(credentials: HTTPBasicCredentials = Depends(security)) -> HTTPBasicCredentials:
    """Basic Auth = the same Microsoft email and password that are in .env
    (FALLSAI_USERNAME / FALLSAI_PASSWORD), so no extra settings are needed."""
    if not config.APP_USERNAME or not config.APP_PASSWORD:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="FALLSAI_USERNAME / FALLSAI_PASSWORD are not set in .env",
        )
    ok = secrets.compare_digest(credentials.username.encode(), config.APP_USERNAME.encode()) and \
        secrets.compare_digest(credentials.password.encode(), config.APP_PASSWORD.encode())
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials


@api.get("/health")
def liveness() -> Dict[str, str]:
    return {"status": "ok"}


@api.post(
    "/api/v1/health-check",
    response_model=HealthCheckResponse,
    summary="Run login -> app sidebar click-flow health check",
)
def api_health_check(
    _: HTTPBasicCredentials = Depends(verify_api_user),
    body: HealthCheckRequest = Body(default_factory=HealthCheckRequest),
) -> Any:
    """
    Basic Auth = the Microsoft email / password from .env.

    Request body (all optional):
      {"headless": true, "url": "<login url>", "app_url": "<app url>"}
    """
    return run_check(headless=body.headless, url=body.url, app_url=body.app_url)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api:api", host="0.0.0.0", port=8000, reload=False)