"""Batch pad-loan recommendation and all-or-nothing confirmation.

A batch request names the hulls that need a borrowed pad. The recommendation
endpoint builds the bipartite hull/pad graph from *eligible* assessed
fittings, excluding every hull and pad with an active (non-returned) loan so
physical custody stays with its original order, and returns the leximin
maximum matching computed in :mod:`domain.batch_matching`.

Confirmation signs exactly the recommended pairs inside one transaction.
The generated batch code is the idempotency key: retrying with the same code
returns the stored batch instead of opening a second set of loans, and any
collision with a concurrent scattered loan violates the partial unique
indexes and rolls back the whole batch.
"""
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, field_validator

from core.errors import DomainError
from domain import batch_matching, eligibility, seat_inventory as inv

MAX_BATCH_HULLS = 100


class BatchCreate(BaseModel):
    hulls: list[inv.Code] = Field(min_length=1, max_length=MAX_BATCH_HULLS)

    @field_validator("hulls")
    @classmethod
    def no_duplicate_hulls(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("Each hull can appear only once in a batch")
        return value


class TicketItem(BaseModel):
    hull: inv.Code
    pad: inv.Code
    ticket: inv.Code


class BatchConfirm(BaseModel):
    tickets: list[TicketItem] = Field(min_length=1, max_length=MAX_BATCH_HULLS)

    @field_validator("tickets")
    @classmethod
    def no_duplicate_tickets(cls, value):
        tickets = [item.ticket for item in value]
        if len(tickets) != len(set(tickets)):
            raise ValueError("Loan tickets must be unique within the batch")
        pairs = [(item.hull, item.pad) for item in value]
        if len(pairs) != len(set(pairs)):
            raise ValueError("Each hull/pad pair can be signed only once")
        return value


def _new_batch_code(conn):
    for _ in range(5):
        code = "BATCH-" + uuid4().hex[:12].upper()
        if conn.execute("SELECT 1 FROM loan_batches WHERE code=%s", (code,)).fetchone() is None:
            return code
    raise DomainError(503, "Could not allocate a batch code, please retry")


def _active_loans(conn):
    return conn.execute(
        "SELECT hull, pad, fitting FROM pad_loans WHERE return_ticket IS NULL"
    ).fetchall()


def _candidate_rows(conn, hulls, busy_hulls, busy_pads):
    """Assessed fittings for requested hulls that are not already occupied."""
    rows = conn.execute(
        """
        SELECT f.code, f.hull, f.pad, f.phase,
               h.cavity_width_mm, p.width_mm AS pad_width_mm
        FROM seat_fittings f
        JOIN rental_hulls h ON h.code = f.hull
        JOIN seat_pads p ON p.code = f.pad
        WHERE f.hull = ANY(%s)
        ORDER BY f.hull, f.pad, f.code
        """,
        (hulls,),
    ).fetchall()
    candidates, exclusions = [], {}

    def exclude(hull, pad, fitting, reason):
        exclusions.setdefault(hull, []).append(
            {"pad": pad, "fitting": fitting, "reason": reason}
        )

    for row in rows:
        if row["hull"] in busy_hulls:
            exclude(row["hull"], row["pad"], row["code"], "hull_kept_for_active_loan")
            continue
        if row["pad"] in busy_pads:
            exclude(row["hull"], row["pad"], row["code"], "pad_kept_for_active_loan")
            continue
        if row["phase"] != "assessed":
            exclude(row["hull"], row["pad"], row["code"], f"phase_{row['phase']}_not_assessed")
            continue
        verdict = eligibility.evaluate(conn, row)
        if not verdict["eligible"]:
            for reason in verdict["reasons"]:
                exclude(row["hull"], row["pad"], row["code"], reason)
            continue
        candidates.append(
            batch_matching.Edge(
                hull=row["hull"],
                pad=row["pad"],
                pressure_margin=verdict["pressure_margin"],
                offset_headroom_mm=verdict["offset_headroom_mm"],
                width_headroom_mm=row["cavity_width_mm"] - row["pad_width_mm"],
                fitting=row["code"],
            )
        )
    return candidates, exclusions


def recommend(conn, data, actor):
    hulls = list(dict.fromkeys(data.hulls))

    # Locks on the inventory rows (the pad_loans FKs take FOR KEY SHARE, so a
    # concurrent scattered loan insert blocks here rather than silently
    # changing the plan underneath us) make recommendation and confirmation
    # race-aware. All inventory rows are locked in code order.
    conn.execute("SELECT code FROM rental_hulls ORDER BY code FOR UPDATE").fetchall()
    conn.execute("SELECT code FROM seat_pads ORDER BY code FOR UPDATE").fetchall()
    found = {
        row["code"]
        for row in conn.execute(
            "SELECT code FROM rental_hulls WHERE code = ANY(%s)", (hulls,)
        ).fetchall()
    }
    unknown = [hull for hull in hulls if hull not in found]
    if unknown:
        raise DomainError(404, f"Unknown hull(s): {', '.join(unknown)}")

    active = _active_loans(conn)
    busy_hulls = {row["hull"] for row in active}
    busy_pads = {row["pad"] for row in active}

    candidates, exclusions = _candidate_rows(conn, hulls, busy_hulls, busy_pads)
    picked, unmatched = batch_matching.recommend(candidates)

    # A pad consumed by the matching is no longer available to the hulls that
    # lost out; surface that explicitly so "which boat waits" is explainable.
    used_pads = {edge.pad for edge in picked}
    for hull in unmatched:
        offered = [edge for edge in candidates if edge.hull == hull]
        if offered and all(edge.pad in used_pads for edge in offered):
            for edge in offered:
                exclusions.setdefault(hull, []).append(
                    {"pad": edge.pad, "fitting": edge.fitting,
                     "reason": "pad_taken_by_higher_cardinality_match"}
                )

    # Reference thresholds for reporting which matched boat rides the line.
    thresholds = {}
    if picked:
        fit_rows = conn.execute(
            "SELECT fitting, load_state, relative_residual, maximum_residual "
            "FROM pressure_fits WHERE fitting = ANY(%s)",
            ([edge.fitting for edge in picked],),
        ).fetchall()
        for fit in fit_rows:
            thresholds.setdefault(fit["fitting"], []).append(fit)

    selections = []
    for edge in picked:
        near_line = any(
            (fit["maximum_residual"] - fit["relative_residual"])
            <= eligibility.NEAR_LINE_RATIO * fit["maximum_residual"]
            for fit in thresholds.get(edge.fitting, [])
        )
        selections.append({
            "hull": edge.hull,
            "pad": edge.pad,
            "fitting": edge.fitting,
            "pressure_margin": round(edge.pressure_margin, 6),
            "offset_headroom_mm": edge.offset_headroom_mm,
            "width_headroom_mm": edge.width_headroom_mm,
            "near_line": near_line,
        })

    matched_hulls = {edge.hull for edge in picked}
    waiting = []
    for hull in hulls:
        if hull in busy_hulls:
            reason = "hull_already_holds_active_loan"
        elif not any(edge.hull == hull for edge in candidates):
            reason = "no_eligible_assessed_fitting"
        else:
            reason = "waiting_for_pad_availability"
        if hull not in matched_hulls:
            waiting.append({"hull": hull, "reason": reason,
                            "rejected_options": exclusions.get(hull, [])})

    tightest = batch_matching.tightest(picked)
    tight_hull = next(
        (edge.hull for edge in picked
         if tightest is not None and round(edge.pressure_margin, 6) == round(tightest, 6)),
        None,
    )
    payload = {
        "selections": selections,
        "waiting": waiting,
        "tightest_hull": tight_hull,
        "tightest_pressure_margin": round(tightest, 6) if tightest is not None else None,
        "matched_count": len(selections),
        "requested_count": len(hulls),
    }
    code = _new_batch_code(conn)
    conn.execute(
        "INSERT INTO loan_batches(code,status,requested_hulls,selections,created_by) "
        "VALUES (%s,'proposed',%s,%s,%s)",
        (code, hulls, Jsonb(payload), actor),
    )
    return {"batch": code, **payload}


def _serialize_batch(row):
    selections = row["selections"]
    return {
        "batch": row["code"],
        "status": row["status"],
        "requested_hulls": row["requested_hulls"],
        "matched_count": selections["matched_count"],
        "requested_count": selections["requested_count"],
        "selections": selections["selections"],
        "waiting": selections["waiting"],
        "tightest_hull": selections["tightest_hull"],
        "tightest_pressure_margin": selections["tightest_pressure_margin"],
        "signed_at": row["signed_at"],
    }


def get_batch(conn, code):
    row = conn.execute("SELECT * FROM loan_batches WHERE code=%s", (code,)).fetchone()
    if row is None:
        raise DomainError(404, "Loan batch not found")
    return _serialize_batch(row)


def confirm(conn, code, data, actor):
    row = conn.execute("SELECT * FROM loan_batches WHERE code=%s FOR UPDATE", (code,)).fetchone()
    if row is None:
        raise DomainError(404, "Loan batch not found")
    if row["status"] == "signed":
        # Idempotent retry: never open a second set of loan records.
        return False, _serialize_batch(row)

    plan = {(item["hull"], item["pad"]): item for item in row["selections"]["selections"]}
    asked = {(item.hull, item.pad): item for item in data.tickets}
    if set(plan) != set(asked):
        raise DomainError(
            409,
            "Tickets must sign exactly the recommended hull/pad pairs of this batch",
        )

    fittings = [item["fitting"] for item in row["selections"]["selections"]]
    # Stable lock order keeps concurrent batch/scattered loans deadlock-free;
    # a concurrent loan that already moved a fitting out of "assessed"
    # surfaces here or via the partial unique indexes below.
    fit_rows = conn.execute(
        "SELECT * FROM seat_fittings WHERE code = ANY(%s) ORDER BY code FOR UPDATE",
        (fittings,),
    ).fetchall()
    by_code = {item["code"]: item for item in fit_rows}
    for fitting in fittings:
        current = by_code[fitting]
        if current["phase"] != "assessed":
            raise DomainError(409, f"Fitting {fitting} is no longer assessed and cannot be signed")
        verdict = eligibility.evaluate(conn, current)
        if not verdict["eligible"]:
            raise DomainError(409, f"Fitting {fitting} no longer passes the loan eligibility checks")

    active = _active_loans(conn)
    busy_hulls = {item["hull"] for item in active}
    busy_pads = {item["pad"] for item in active}
    for (hull, pad) in plan:
        if hull in busy_hulls or pad in busy_pads:
            raise DomainError(
                409,
                f"Hull {hull} or pad {pad} was taken by a concurrent loan; the whole batch is held back",
            )

    for (hull, pad) in sorted(plan):
        item = asked[(hull, pad)]
        fitting = plan[(hull, pad)]["fitting"]
        conn.execute(
            "INSERT INTO pad_loans(fitting,hull,pad,ticket,approved_by,batch) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (fitting, hull, pad, item.ticket, actor, code),
        )
        conn.execute("UPDATE seat_fittings SET phase='loaned' WHERE code=%s", (fitting,))

    conn.execute(
        "UPDATE loan_batches SET status='signed', signed_by=%s, signed_at=now() WHERE code=%s",
        (actor, code),
    )
    return True, _serialize_batch(
        conn.execute("SELECT * FROM loan_batches WHERE code=%s", (code,)).fetchone()
    )
