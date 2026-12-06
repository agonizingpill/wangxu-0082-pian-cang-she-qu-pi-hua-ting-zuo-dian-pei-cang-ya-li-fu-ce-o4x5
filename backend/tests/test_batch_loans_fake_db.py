"""In-memory integration tests for batch recommendation and confirmation.

No PostgreSQL is available in this environment, so a small fake connection
implements the exact SQL shapes the domain layer uses. The matching kernel
itself is covered separately with real algorithm tests.
"""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from core.errors import DomainError  # noqa: E402
from domain import batch_loans  # noqa: E402
from domain import eligibility  # noqa: E402


class Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, state):
        self.state = state
        self.rollback_called = 0

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        p = params or ()

        if s.startswith("SELECT code FROM rental_hulls ORDER BY code FOR UPDATE"):
            return Result([{"code": h["code"]} for h in self.state["hulls"]])
        if s.startswith("SELECT code FROM seat_pads ORDER BY code FOR UPDATE"):
            return Result([{"code": p_["code"]} for p_ in self.state["pads"]])
        if s.startswith("SELECT code FROM rental_hulls WHERE code = ANY"):
            wanted = set(p[0])
            return Result([{"code": h["code"]} for h in self.state["hulls"] if h["code"] in wanted])
        if s.startswith("SELECT 1 FROM loan_batches WHERE code"):
            return Result([1] if any(b["code"] == p[0] for b in self.state["batches"]) else [])
        if s.startswith("SELECT hull, pad, fitting FROM pad_loans WHERE return_ticket IS NULL"):
            return Result([dict(r) for r in self.state["loans"] if r["return_ticket"] is None])
        if s.startswith("SELECT f.code, f.hull, f.pad, f.phase"):
            wanted = set(p[0])
            rows = [dict(r) for r in self.state["fittings"] if r["hull"] in wanted]
            for r in rows:
                hull = next(h for h in self.state["hulls"] if h["code"] == r["hull"])
                pad = next(x for x in self.state["pads"] if x["code"] == r["pad"])
                r["cavity_width_mm"] = hull["cavity_width_mm"]
                r["pad_width_mm"] = pad["width_mm"]
            return Result(rows)
        if s.startswith("SELECT fitting, load_state, relative_residual, maximum_residual"):
            wanted = set(p[0])
            return Result([dict(r) for r in self.state["fits"] if r["fitting"] in wanted])
        if s.startswith("INSERT INTO loan_batches"):
            code, hulls, payload, actor = p
            self.state["batches"].append({
                "code": code, "status": "proposed", "requested_hulls": hulls,
                "selections": payload.obj if hasattr(payload, "obj") else payload,
                "created_by": actor, "signed_by": None,
                "signed_at": None,
            })
            return Result([])
        if s.startswith("SELECT * FROM loan_batches WHERE code"):
            row = next((b for b in self.state["batches"] if b["code"] == p[0]), None)
            return Result([dict(row)] if row else [])
        if s.startswith("SELECT * FROM seat_fittings WHERE code = ANY"):
            wanted = set(p[0])
            return Result([dict(r) for r in self.state["fittings"] if r["code"] in wanted])
        if s.startswith("INSERT INTO pad_loans"):
            fitting, hull, pad, ticket, actor, batch = p
            for loan in self.state["loans"]:
                if loan["return_ticket"] is None and (loan["hull"] == hull or loan["pad"] == pad):
                    from psycopg.errors import UniqueViolation
                    raise UniqueViolation("active hull/pad already loaned")
            if any(l["ticket"] == ticket for l in self.state["loans"]):
                from psycopg.errors import UniqueViolation
                raise UniqueViolation("duplicate ticket")
            self.state["loans"].append({
                "fitting": fitting, "hull": hull, "pad": pad, "ticket": ticket,
                "approved_by": actor, "batch": batch, "return_ticket": None,
            })
            for r in self.state["fittings"]:
                if r["code"] == fitting:
                    r["phase"] = "loaned"
            return Result([])
        if s.startswith("UPDATE seat_fittings SET phase"):
            return Result([])
        if s.startswith("UPDATE loan_batches SET status='signed'"):
            actor, code = p
            for b in self.state["batches"]:
                if b["code"] == code:
                    b["status"] = "signed"
                    b["signed_by"] = actor
                    b["signed_at"] = "NOW"
            return Result([])
        raise AssertionError(f"unexpected SQL: {s}")


def make_state():
    hulls = [
        {"code": "HUL-H1", "profile": "P", "cavity_width_mm": 380, "bracket_pitch_mm": 154},
        {"code": "HUL-H2", "profile": "P", "cavity_width_mm": 382, "bracket_pitch_mm": 155},
        {"code": "HUL-H3", "profile": "P", "cavity_width_mm": 380, "bracket_pitch_mm": 154},
        {"code": "HUL-H4", "profile": "P", "cavity_width_mm": 380, "bracket_pitch_mm": 154},
    ]
    pads = [
        {"code": "PAD-PA", "width_mm": 365, "bracket_pitch_mm": 154},
        {"code": "PAD-PB", "width_mm": 371, "bracket_pitch_mm": 156},
        {"code": "PAD-BUSY", "width_mm": 360, "bracket_pitch_mm": 154},
    ]

    def fit(code, hull, pad, phase="assessed"):
        return {"code": code, "hull": hull, "pad": pad, "phase": phase}

    fittings = [
        fit("FIT-H1-PA", "HUL-H1", "PAD-PA"),
        fit("FIT-H1-PB", "HUL-H1", "PAD-PB"),
        fit("FIT-H2-PA", "HUL-H2", "PAD-PA"),
        fit("FIT-H2-PB", "HUL-H2", "PAD-PB"),
        fit("FIT-H3-PA", "HUL-H3", "PAD-PA"),
        fit("FIT-H4-BUSY", "HUL-H4", "PAD-BUSY"),
        fit("FIT-H1-SETUP", "HUL-H1", "PAD-PA", phase="setup"),
    ]

    def trials(code, delta, latched):
        return [
            {"fitting": code, "load_state": "empty", "brackets_latched": latched,
             "level_delta_mm": delta},
            {"fitting": code, "load_state": "loaded", "brackets_latched": latched,
             "level_delta_mm": delta},
        ]

    trial_rows = []
    for code in (f["code"] for f in fittings):
        trial_rows += trials(code, 1, True)
    # H3 fails the offset rule on its loaded state.
    trial_rows = [r for r in trial_rows if not (r["fitting"] == "FIT-H3-PA")]
    trial_rows += trials("FIT-H3-PA", 1, True)
    for r in trial_rows:
        if r["fitting"] == "FIT-H3-PA" and r["load_state"] == "loaded":
            r["level_delta_mm"] = 4

    def fits(code, rel, maximum):
        return [
            {"fitting": code, "load_state": "empty", "relative_residual": rel,
             "maximum_residual": maximum},
            {"fitting": code, "load_state": "loaded", "relative_residual": rel,
             "maximum_residual": maximum},
        ]

    fit_rows = []
    for code in (f["code"] for f in fittings):
        fit_rows += fits(code, 1.0, 2.0)
    # H2-PB rides close to the scoring line; H2-PA fails scoring outright, so
    # H2 can only be matched on the near-line PB and H1 must take PA.
    fit_rows = [r for r in fit_rows if r["fitting"] != "FIT-H2-PB"]
    fit_rows += fits("FIT-H2-PB", 1.95, 2.0)
    for r in fit_rows:
        if r["fitting"] == "FIT-H2-PA":
            r["relative_residual"] = 2.5

    return {
        "hulls": hulls, "pads": pads, "fittings": fittings,
        "trials": trial_rows, "fits": fit_rows,
        "loans": [
            {"fitting": "FIT-H4-BUSY", "hull": "HUL-H4", "pad": "PAD-BUSY",
             "ticket": "OLD-TICKET", "approved_by": "admin", "batch": None,
             "return_ticket": None},
        ],
        "batches": [],
    }


def patch_evidence(monkeypatch_state):
    from domain import static_maps, pressure_review as pr

    def fake_tests(conn, code):
        return [dict(r) for r in conn.state["trials"] if r["fitting"] == code]

    def fake_scores(conn, code):
        return [dict(r) for r in conn.state["fits"] if r["fitting"] == code]

    static_maps.tests = fake_tests
    pr.scores = fake_scores


def build_conn():
    state = make_state()
    patch_evidence(state)
    return FakeConn(state)


def confirm_input(selection, ticket_prefix):
    return batch_loans.BatchConfirm(tickets=[
        batch_loans.TicketItem(hull=s["hull"], pad=s["pad"],
                               ticket=f"{ticket_prefix}-{s['hull']}")
        for s in selection
    ])


def test_recommend_filters_and_matches_with_leximin_margin():
    conn = build_conn()
    data = batch_loans.BatchCreate(hulls=["HUL-H1", "HUL-H2", "HUL-H3", "HUL-H4"])
    out = batch_loans.recommend(conn, data, "admin")

    # H4 is kept for its original active loan; H3 fails the 3 mm offset rule.
    waiting = {w["hull"]: w for w in out["waiting"]}
    assert set(waiting) == {"HUL-H3", "HUL-H4"}
    assert waiting["HUL-H4"]["reason"] == "hull_already_holds_active_loan"
    assert waiting["HUL-H3"]["reason"] == "no_eligible_assessed_fitting"
    assert any(o["reason"] == "static_offset_exceeds_3mm"
               for o in waiting["HUL-H3"]["rejected_options"])

    plan = {s["hull"]: s["pad"] for s in out["selections"]}
    # H2 only has a near-line edge on PB; cardinality forces H1 onto PA.
    assert plan == {"HUL-H1": "PAD-PA", "HUL-H2": "PAD-PB"}
    h2 = next(s for s in out["selections"] if s["hull"] == "HUL-H2")
    assert h2["near_line"] is True
    assert out["tightest_hull"] == "HUL-H2"
    assert out["matched_count"] == 2 and out["requested_count"] == 4
    assert out["batch"].startswith("BATCH-")


def test_confirm_signs_whole_plan_and_is_idempotent_on_retry():
    conn = build_conn()
    rec = batch_loans.recommend(conn, batch_loans.BatchCreate(hulls=["HUL-H1", "HUL-H2"]), "admin")
    before = len(conn.state["loans"])
    created, result = batch_loans.confirm(conn, rec["batch"], confirm_input(rec["selections"], "T"), "admin")
    assert created is True
    assert result["status"] == "signed"
    assert len(conn.state["loans"]) == before + 2
    assert {r["batch"] for r in conn.state["loans"] if r["ticket"].startswith("T-")} == {rec["batch"]}
    phases = {f["code"]: f["phase"] for f in conn.state["fittings"]}
    assert phases["FIT-H1-PA"] == "loaned" and phases["FIT-H2-PB"] == "loaned"

    # Retrying with the same batch code must not open any new loan records.
    replayed, again = batch_loans.confirm(conn, rec["batch"], confirm_input(rec["selections"], "T"), "admin")
    assert replayed is False
    assert again["status"] == "signed"
    assert len(conn.state["loans"]) == before + 2


def test_confirm_rejects_plan_that_does_not_match_recommendation():
    conn = build_conn()
    rec = batch_loans.recommend(conn, batch_loans.BatchCreate(hulls=["HUL-H1", "HUL-H2"]), "admin")
    bad = batch_loans.BatchConfirm(tickets=[
        batch_loans.TicketItem(hull="HUL-H1", pad="PAD-PB", ticket="T-X1"),
        batch_loans.TicketItem(hull="HUL-H2", pad="PAD-PA", ticket="T-X2"),
    ])
    try:
        batch_loans.confirm(conn, rec["batch"], bad, "admin")
    except DomainError as exc:
        assert exc.status == 409
    else:
        raise AssertionError("expected DomainError")
    assert all(l["batch"] is None for l in conn.state["loans"])


def test_concurrent_scattered_loan_holds_back_the_whole_batch():
    conn = build_conn()
    rec = batch_loans.recommend(conn, batch_loans.BatchCreate(hulls=["HUL-H1", "HUL-H2"]), "admin")
    # A scattered loan steals pad PA between recommendation and confirmation.
    conn.state["loans"].append({
        "fitting": "FIT-OTHER", "hull": "HUL-HX", "pad": "PAD-PA", "ticket": "T-RACE",
        "approved_by": "admin", "batch": None, "return_ticket": None,
    })
    try:
        batch_loans.confirm(conn, rec["batch"], confirm_input(rec["selections"], "T"), "admin")
    except DomainError as exc:
        assert exc.status == 409
        assert "whole batch is held back" in exc.detail
    else:
        raise AssertionError("expected whole-batch conflict")
    # No partial inserts: only the pre-existing loans remain.
    assert {l["ticket"] for l in conn.state["loans"]} == {"OLD-TICKET", "T-RACE"}


def test_unknown_hull_is_rejected():
    conn = build_conn()
    try:
        batch_loans.recommend(conn, batch_loans.BatchCreate(hulls=["HUL-H1", "HUL-GHOST"]), "admin")
    except DomainError as exc:
        assert exc.status == 404 and "HUL-GHOST" in exc.detail
    else:
        raise AssertionError("expected 404 for unknown hull")


def test_eligibility_flags_each_failure_dimension():
    conn = build_conn()
    # H3: offset fails; its fit rows still pass.
    row = next(f for f in conn.state["fittings"] if f["code"] == "FIT-H3-PA")
    verdict = eligibility.evaluate(conn, row)
    assert verdict["eligible"] is False
    assert "static_offset_exceeds_3mm" in verdict["reasons"]

    # Corrupt the latching witness on H1.
    for r in conn.state["trials"]:
        if r["fitting"] == "FIT-H1-PA":
            r["brackets_latched"] = False
    row = next(f for f in conn.state["fittings"] if f["code"] == "FIT-H1-PA")
    verdict = eligibility.evaluate(conn, row)
    assert "brackets_not_latched" in verdict["reasons"]

    # Push a score beyond its reference threshold.
    for r in conn.state["fits"]:
        if r["fitting"] == "FIT-H2-PA":
            r["relative_residual"] = 9.9
    row = next(f for f in conn.state["fittings"] if f["code"] == "FIT-H2-PA")
    verdict = eligibility.evaluate(conn, row)
    assert "pressure_score_above_reference" in verdict["reasons"]
