"""Manage separate physical trial evidence and a uniquely occupied loan."""
from pydantic import BaseModel
from domain import eligibility, seat_inventory as inv


class LoanInput(BaseModel):
    ticket: inv.Code


class ReturnInput(BaseModel):
    return_ticket: inv.Code


def signature(conn, row, data, actor):
    eligibility.require_assessed_eligible(conn, row)
    grant = conn.execute(
        "INSERT INTO pad_loans(fitting,hull,pad,ticket,approved_by) VALUES (%s,%s,%s,%s,%s) RETURNING *",
        (row["code"], row["hull"], row["pad"], data.ticket, actor),
    ).fetchone()
    conn.execute("UPDATE seat_fittings SET phase='loaned' WHERE code=%s", (row["code"],))
    return grant


def reclaim(conn, row, data, actor):
    item = conn.execute("UPDATE pad_loans SET return_ticket=%s,received_by=%s WHERE fitting=%s RETURNING *",
                        (data.return_ticket, actor, row["code"])).fetchone()
    conn.execute("UPDATE seat_fittings SET phase='returned' WHERE code=%s", (row["code"],))
    return item
