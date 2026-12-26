"""Export one claim's review: findings as CSV, and a printable PDF report.

The adjudicator still records the decision in the client's claims system; these files carry the findings, the
evidence pointers, the suggested deductions and the draft query letter across without retyping.
Every export is written to the audit log.
"""

import csv
import io
import uuid
from decimal import Decimal
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api.routes.findings import findings as findings_view
from app.api.routes.review import _claim, can_view
from app.api.routes.review import summary as review_summary
from app.db.session import get_db
from app.models.claim import ClaimDocument, DocumentPage
from app.models.rules import Finding
from app.models.user import User
from app.review import letters
from app.services.audit import log_event

router = APIRouter(tags=["export"])

CSV_COLUMNS = ["claim_number", "severity", "status", "rule_id", "rule_name", "layer", "title", "explanation",
               "evidence", "amount_at_stake", "suggested_deduction", "confidence", "needs_medical_review",
               "last_review_action", "last_review_reason", "last_reviewer"]


def _safe_cell(value) -> str:
    """Text for a CSV cell. A leading = + - @ would run as a formula in Excel, so it is prefixed with '."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _page_labels(db: Session, claim_id: uuid.UUID) -> dict[str, str]:
    """page_id -> 'Final bill p.2', so evidence can be found in the claim file."""
    rows = db.execute(select(DocumentPage.id, DocumentPage.page_number, DocumentPage.doc_type)
                      .join(ClaimDocument, DocumentPage.document_id == ClaimDocument.id)
                      .where(ClaimDocument.claim_id == claim_id)).all()
    out = {}
    for page_id, number, doc_type in rows:
        kind = str(getattr(doc_type, "value", doc_type) or "document").replace("_", " ").capitalize()
        out[str(page_id)] = f"{kind} p.{number}"
    return out


def _evidence_text(evidence, pages: dict[str, str]) -> str:
    parts = []
    for e in evidence:
        where = pages.get(e.page_id or "", e.document or "")
        quote = (e.quote or "").strip()
        parts.append(f"{where}: {quote}" if where and quote else where or quote)
    return " | ".join(p for p in parts if p)


def _money(v: Decimal | None) -> str:
    return "" if v is None else f"Rs. {v:,.2f}"


def _log(db: Session, request: Request, user: User, claim_id: uuid.UUID, kind: str) -> None:
    log_event(db, "claim.exported", entity_type="claim", entity_id=claim_id, user_id=user.id, request=request,
              details={"format": kind})
    db.commit()


@router.get("/claims/{claim_id}/export/findings.csv")
def findings_csv(claim_id: uuid.UUID, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(can_view)) -> Response:
    claim = _claim(db, claim_id)
    data = findings_view(claim_id, db, user)
    pages = _page_labels(db, claim_id)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_COLUMNS)
    for f in data.findings:
        if not f.is_current:
            continue
        last = f.reviews[-1] if f.reviews else None
        writer.writerow([_safe_cell(v) for v in [
            claim.claim_number, f.severity, f.status, f.rule_id, f.rule_name, f.layer, f.title, f.explanation,
            _evidence_text(f.evidence, pages), f.amount_at_stake, f.suggested_deduction,
            f"{f.confidence:.2f}" if f.confidence is not None else "", "yes" if f.needs_medical_review else "no",
            last.action if last else "", last.reason if last else "", last.reviewer if last else ""]])
    _log(db, request, user, claim_id, "csv")
    # UTF-8 with BOM so Excel shows names and the rupee sign correctly.
    body = "\ufeff" + buf.getvalue()
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{claim.claim_number}-findings.csv"',
                             "Cache-Control": "no-store"})


def _p(text, style, bold: bool = False):
    """A table or body paragraph. Text is escaped: claim data never becomes markup."""
    from reportlab.platypus import Paragraph
    # reportlab's built-in fonts have no rupee sign.
    clean = escape(str(text or "")).replace("\u20b9", "Rs. ").replace("\n", "<br/>")
    return Paragraph(f"<b>{clean}</b>" if bold else clean, style)


def build_report_pdf(summary, findings, pages: dict[str, str], letter) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    body, small, h1, h2 = styles["BodyText"], styles["BodyText"].clone("small"), styles["Title"], styles["Heading2"]
    small.fontSize, small.leading = 8, 10
    band_colour = {"red": colors.HexColor("#c62828"), "amber": colors.HexColor("#b26a00"),
                   "green": colors.HexColor("#2e7d32")}
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm,
                            bottomMargin=15 * mm, title=f"ClaimGuard review {summary.claim_number}")
    story = [_p(f"ClaimGuard review: {summary.claim_number}", h1)]

    band = (summary.band or "not checked").upper()
    score = f"score {summary.score}" if summary.score is not None else "checks not run"
    head = Table([[_p(f"{band} ({score})", body, bold=True), _p(summary.band_reason or "", body)]],
                 colWidths=[45 * mm, None])
    head.setStyle(TableStyle([("TEXTCOLOR", (0, 0), (0, 0), band_colour.get(summary.band or "", colors.black)),
                              ("BOX", (0, 0), (-1, -1), 0.5, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [head, Spacer(1, 4 * mm)]

    info = [
        ("Patient", ", ".join(x for x in [summary.patient_name, f"{summary.age} y" if summary.age else None,
                                          summary.gender] if x)),
        ("Policy", summary.policy_number), ("Hospital", summary.hospital_name),
        ("Diagnosis", f"{summary.diagnosis or ''} {f'({summary.icd_code})' if summary.icd_code else ''}"),
        ("Procedures", "; ".join(summary.procedures)),
        ("Stay", f"{summary.admission_at:%d %b %Y} to {summary.discharge_at:%d %b %Y} ({summary.stay_nights} nights)"
         if summary.admission_at and summary.discharge_at else ""),
        ("Claimed", _money(summary.claimed_amount)), ("Suggested deduction", _money(summary.suggested_deduction)),
        ("Suggested payable", _money(summary.suggested_payable)), ("Suggested action", summary.suggested_action),
    ]
    t = Table([[_p(k, small, bold=True), _p(v or "—", small)] for k, v in info], colWidths=[40 * mm, None])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [t, Spacer(1, 5 * mm), _p("Findings", h2)]

    current = [f for f in findings if f.is_current]
    if not current:
        story.append(_p("No findings.", body))
    else:
        rows = [[_p(h, small, bold=True) for h in ("Severity", "Finding", "Evidence", "At stake", "Status")]]
        for f in current:
            rows.append([
                _p(f.severity.upper(), small),
                _p(f"{f.rule_id}: {f.title}\n{f.explanation}", small),
                _p(_evidence_text(f.evidence, pages), small),
                _p(_money(f.amount_at_stake) or "—", small),
                _p(f.status + (f"\n{f.reviews[-1].reason}" if f.reviews and f.reviews[-1].reason else ""), small),
            ])
        ft = Table(rows, colWidths=[20 * mm, 68 * mm, 48 * mm, 22 * mm, 22 * mm], repeatRows=1)
        style = [("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f0f0"))]
        for i, f in enumerate(current, start=1):
            if f.severity in band_colour:
                style.append(("TEXTCOLOR", (0, i), (0, i), band_colour[f.severity]))
        ft.setStyle(TableStyle(style))
        story.append(ft)

    if summary.decisions:
        story += [Spacer(1, 5 * mm), _p("Decisions", h2)]
        for d in summary.decisions:
            line = f"{d.created_at:%d %b %Y %H:%M} · {d.recommendation.replace('_', ' ')}"
            line += f" · {d.decided_by}" if d.decided_by else ""
            line += f" · approved {_money(d.approved_amount)}" if d.approved_amount is not None else ""
            story.append(_p(line + (f"\n{d.reason}" if d.reason else ""), small))

    if letter.documents or letter.clarifications:
        story += [Spacer(1, 5 * mm), _p("Draft query letter", h2), _p(f"Subject: {letter.subject}", small),
                  Spacer(1, 2 * mm), _p(letter.body, small)]

    story += [Spacer(1, 6 * mm),
              _p("ClaimGuard flags; a human decides. Findings are recommendations for the adjudicator, not a "
                 "decision on the claim.", small)]
    doc.build(story)
    return out.getvalue()


@router.get("/claims/{claim_id}/export/report.pdf")
def report_pdf(claim_id: uuid.UUID, request: Request, db: Session = Depends(get_db),
               user: User = Depends(can_view)) -> Response:
    claim = _claim(db, claim_id)
    summary = review_summary(claim_id, db, user)
    data = findings_view(claim_id, db, user)
    rows = db.scalars(select(Finding).where(Finding.claim_id == claim.id)
                      .options(selectinload(Finding.reviews))).all()
    letter = letters.draft(claim, list(rows))
    pdf = build_report_pdf(summary, data.findings, _page_labels(db, claim_id), letter)
    _log(db, request, user, claim_id, "pdf")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{claim.claim_number}-review.pdf"',
                             "Cache-Control": "no-store"})
