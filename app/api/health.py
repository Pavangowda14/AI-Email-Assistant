from fastapi import APIRouter

from app.db import check_db

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict:
    return {"status": "ok", "database": "ok" if check_db() else "unavailable"}
