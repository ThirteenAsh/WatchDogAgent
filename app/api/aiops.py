"""AIOps diagnostics and recovery over SSE."""

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sse_starlette.sse import EventSourceResponse

from app.models.aiops import AIOpsRequest
from app.services.aiops_service import aiops_service

router = APIRouter()


async def _sse(events: AsyncGenerator[dict]) -> AsyncGenerator[dict]:
    async with aclosing(events):
        async for event in events:
            yield {"event": "message", "data": json.dumps(event, ensure_ascii=False)}


@router.post("/aiops")
async def diagnose_stream(request: AIOpsRequest):
    """Start a diagnosis. The first SSE event contains its run_id."""
    return EventSourceResponse(_sse(aiops_service.diagnose(request.session_id or "default")))


@router.post("/aiops/{run_id}/resume")
async def resume_diagnosis_stream(run_id: UUID):
    """Resume by run_id, or return the saved report if the diagnosis finished."""
    return EventSourceResponse(_sse(aiops_service.resume(run_id)))


@router.get("/aiops/session/{session_id}")
async def get_completed_diagnosis(session_id: str):
    """Retrieve the completed report and steps stored for this session."""
    diagnosis = await aiops_service.get_completed_diagnosis(session_id)
    if diagnosis is None:
        raise HTTPException(status_code=404, detail="未找到已完成的诊断")
    return diagnosis
