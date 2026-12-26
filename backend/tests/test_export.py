"""Export of one claim's review: findings CSV and the PDF report."""

import csv
import io

from sqlalchemy import select

from app.api.routes.export import _safe_cell
from app.models.user import AuditLog
from tests.test_rules_engine import defaults, headers, process, synthetic  # noqa: F401  (fixtures)


def test_csv_cells_that_look_like_formulas_are_neutralised():
    assert _safe_cell("=SUM(A1:A9)") == "'=SUM(A1:A9)"
    assert _safe_cell("+91 98290") == "'+91 98290"
    assert _safe_cell("@cmd") == "'@cmd"
    assert _safe_cell("Final bill p.2") == "Final bill p.2"
    assert _safe_cell(None) == ""


def test_findings_csv_lists_the_findings_and_is_audited(client, db, defaults):  # noqa: F811
    hdrs = headers(db)
    pdf, case = synthetic(["B-10"], seed=61)
    claim_id = process(client, db, hdrs, pdf, case.stage)
    res = client.get(f"/api/claims/{claim_id}/export/findings.csv", headers=hdrs)
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    assert "attachment" in res.headers["content-disposition"] and res.headers["cache-control"] == "no-store"
    rows = list(csv.DictReader(io.StringIO(res.text.lstrip("\ufeff"))))
    b10 = [r for r in rows if r["rule_id"] == "B-10"]
    assert b10 and b10[0]["severity"] == "red" and b10[0]["status"] == "open"
    assert b10[0]["evidence"]                                   # points at a page and quote
    assert db.scalar(select(AuditLog).where(AuditLog.action == "claim.exported")) is not None


def test_pdf_report_downloads(client, db, defaults):  # noqa: F811
    hdrs = headers(db)
    pdf, case = synthetic(["B-10"], seed=62)
    claim_id = process(client, db, hdrs, pdf, case.stage)
    res = client.get(f"/api/claims/{claim_id}/export/report.pdf", headers=hdrs)
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/pdf" and res.content.startswith(b"%PDF")
    assert len(res.content) > 1500


def test_export_needs_a_login(client, db, defaults):  # noqa: F811
    hdrs = headers(db)
    pdf, case = synthetic([], seed=63)
    claim_id = process(client, db, hdrs, pdf, case.stage)
    assert client.get(f"/api/claims/{claim_id}/export/findings.csv").status_code == 401
    assert client.get(f"/api/claims/{claim_id}/export/report.pdf").status_code == 401
