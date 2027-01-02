"""C3 publish routes (spec 2026-11-03-console-operability §1.2)."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from pipeline.ui import preview, publish, runs

router = APIRouter()


class PublishBody(BaseModel):
    fields: dict[str, Any]


class SaveBody(PublishBody):
    version: Optional[str] = None  # missing: refused with a clear 400 by publish.save/confirm, not pydantic's 422
    image: Any = None  # {"frame", "rect"} or {"automatic": true}; checked by publish.save, for the same reason


class ConfirmBody(SaveBody):
    acknowledge_warnings: bool = False
    acknowledged: list[str] = []  # an activity run: the warnings the form showed, as they were shown


@router.get("/api/runs/{run_id}/publish")
def get_publish(request: Request, run_id: str) -> dict:
    rd = runs.run_dir(request.app.state.settings.processed_root, run_id)
    if rd is None:
        raise HTTPException(404, "unknown run")
    return publish.overview(request.app.state.settings, rd)


@router.post("/api/runs/{run_id}/publish/{target}", status_code=202)
def post_publish(request: Request, run_id: str, target: str, body: ConfirmBody):
    if body.image is not None:  # publishing without it would put another picture online than the one on screen
        return JSONResponse({"detail": "image: save the picture before publishing"}, status_code=400)
    try:
        return publish.confirm(request.app.state.settings, run_id, target, body.fields, body.version,
                               body.acknowledge_warnings, body.acknowledged)
    except publish.PublishError as e:
        return JSONResponse(e.body, status_code=e.status)


@router.put("/api/runs/{run_id}/publish/{target}")
def put_publish(request: Request, run_id: str, target: str, body: SaveBody):
    try:
        return publish.save(request.app.state.settings, run_id, target, body.fields, body.version, image=body.image)
    except publish.PublishError as e:
        return JSONResponse(e.body, status_code=e.status)


@router.get("/api/runs/{run_id}/publish/blog/frames")
def get_frames(request: Request, run_id: str):
    try:
        return publish.frames(request.app.state.settings, run_id)
    except publish.PublishError as e:
        return JSONResponse(e.body, status_code=e.status)


@router.get("/api/runs/{run_id}/publish/blog/frames/{file}")
def get_frame(request: Request, run_id: str, file: str) -> FileResponse:
    path = publish.frame_file(request.app.state.settings, run_id, file)
    if path is None:
        raise HTTPException(404, "unknown frame")
    return FileResponse(path, media_type="image/jpeg")


class UnpublishBody(BaseModel):
    slug: str


@router.post("/api/runs/{run_id}/publish/{target}/unpublish", status_code=202)
def post_unpublish(request: Request, run_id: str, target: str, body: UnpublishBody):
    try:
        return publish.unpublish(request.app.state.settings, run_id, target, body.slug)
    except publish.PublishError as e:
        return JSONResponse(e.body, status_code=e.status)


@router.post("/api/runs/{run_id}/publish/{target}/prepare", status_code=201)
def post_prepare(request: Request, run_id: str, target: str):
    try:
        return publish.prepare(request.app.state.settings, run_id, target)
    except publish.PublishError as e:
        return JSONResponse(e.body, status_code=e.status)


def _video(request: Request, run_id: str, target: str, role: str) -> tuple[Path, Path]:
    """(run dir, source file) of a video the package lists; nothing else is ever converted."""
    settings = request.app.state.settings
    source = publish.asset_path(settings, run_id, target, role) if role == "video" else None
    if source is None:
        raise HTTPException(404, "unknown asset")
    return runs.run_dir(settings.processed_root, run_id), source


@router.get("/api/runs/{run_id}/publish/{target}/asset/{role}/preview")
def get_preview(request: Request, run_id: str, target: str, role: str) -> dict:
    rd, _ = _video(request, run_id, target, role)
    return preview.state(rd, target, role)


@router.post("/api/runs/{run_id}/publish/{target}/asset/{role}/preview", status_code=202)
def post_preview(request: Request, run_id: str, target: str, role: str) -> dict:
    rd, source = _video(request, run_id, target, role)
    return preview.start(request.app.state.settings, rd, target, role, source)


@router.get("/api/runs/{run_id}/publish/{target}/asset/{role}/preview/file")
def get_preview_file(request: Request, run_id: str, target: str, role: str) -> FileResponse:
    rd, _ = _video(request, run_id, target, role)
    copy = preview.ready_copy(rd, target, role)
    if copy is None:
        raise HTTPException(404, "no preview yet")
    return FileResponse(copy, media_type="video/mp4")


@router.get("/api/runs/{run_id}/publish/{target}/asset/{role}")
def get_asset(request: Request, run_id: str, target: str, role: str) -> FileResponse:
    path = publish.asset_path(request.app.state.settings, run_id, target, role)
    if path is None:
        raise HTTPException(404, "unknown asset")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")
