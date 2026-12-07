import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    format_actor_id,
    get_current_user,
    get_db,
    require_matter_access,
    require_roles,
)
from app.models.user import User
from app.schemas.integrations import BatchRedlineExportRequest
from app.services.audit import record_audit_log
from app.services.eval_feedback import export_approved_feedback_dataset
from app.services.exports import (
    export_chronology,
    export_privilege_log,
    export_review_table,
    export_risk_matrix,
)
from app.services.redline_export import (
    FindingsPendingApprovalError,
    export_redline_bundle_zip,
    export_redline_docx,
)

router = APIRouter(tags=["exports"])


@router.get("/matters/{matter_id}/exports/review-table")
async def download_review_table(
    matter_id: uuid.UUID,
    fmt: Literal["csv", "json", "markdown"] = Query(default="csv", alias="format"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export extracted findings and citations as CSV, JSON, or Markdown."""
    await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)
    try:
        content, media_type, filename = await export_review_table(
            session, matter_id=matter_id, fmt=fmt
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/matters/{matter_id}/exports/chronology")
async def download_chronology(
    matter_id: uuid.UUID,
    fmt: Literal["csv", "json", "markdown"] = Query(default="csv", alias="format"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export discovery chronology events with source provenance as CSV, JSON, or Markdown."""
    await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)
    try:
        content, media_type, filename = await export_chronology(
            session, matter_id=matter_id, fmt=fmt
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/matters/{matter_id}/exports/redline.docx")
async def download_redline_docx(
    matter_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export contract risk findings as a Word (.docx) redline memorandum with Track Changes."""
    await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)
    try:
        content_bytes, media_type, filename = await export_redline_docx(
            session, matter_id=matter_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return Response(
        content=content_bytes,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/matters/{matter_id}/exports/privilege-log")
async def download_privilege_log(
    matter_id: uuid.UUID,
    fmt: Literal["csv", "json", "markdown", "docx"] = Query(default="csv", alias="format"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export matter privilege log as CSV, JSON, Markdown, or Word (.docx)."""
    await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)
    try:
        content, media_type, filename = await export_privilege_log(
            session, matter_id=matter_id, fmt=fmt
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/matters/{matter_id}/exports/risk-matrix")
async def download_risk_matrix(
    matter_id: uuid.UUID,
    fmt: Literal["csv", "json"] = Query(default="csv", alias="format"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export Portfolio Contract Risk Matrix as CSV or JSON."""
    await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)
    try:
        content, media_type, filename = await export_risk_matrix(
            session, matter_id=matter_id, fmt=fmt
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/matters/{matter_id}/exports/eval-dataset")
async def download_feedback_eval_dataset(
    matter_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export attorney-approved findings & edits into regression evaluation test cases."""
    await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)
    try:
        content, media_type, filename = await export_approved_feedback_dataset(
            session, matter_id=matter_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/exports/redline-bundle.zip")
async def download_redline_bundle_zip(
    payload: BatchRedlineExportRequest,
    current_user: User = Depends(require_roles("partner", "associate", "admin")),
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Export batch Track Changes .docx redlines in a ZIP archive behind attorney sign-off."""
    for matter_id in payload.matter_ids:
        await require_matter_access(session, matter_id=matter_id, user=current_user, write=False)

    if not payload.attorney_signoff:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Explicit attorney sign-off is required before batch redline bundle export.",
        )

    try:
        content, media_type, filename = await export_redline_bundle_zip(
            session,
            matter_ids=payload.matter_ids,
            attorney_email=current_user.email,
            signoff_note=payload.signoff_note,
            require_approved_findings=payload.require_approved_findings,
        )
    except FindingsPendingApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    await record_audit_log(
        session,
        matter_id=payload.matter_ids[0],
        actor_type="user",
        actor_id=format_actor_id(current_user),
        action="batch_redline_zip_exported",
        response_metadata={
            "matter_ids": [str(m) for m in payload.matter_ids],
            "matter_count": len(payload.matter_ids),
            "require_approved_findings": payload.require_approved_findings,
        },
        notes=payload.signoff_note.strip() or "Attorney batch redline bundle export",
    )
    await session.commit()

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
