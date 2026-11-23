"""Report numbers for the Reports page.

Completed months are computed ONCE and stored in Firestore (`reports_monthly/{YYYY-MM}`), together
with a fingerprint (count + sums of the money fields of that month's buys/sells/charges). On the next
visit the fingerprint is re-checked with cheap Firestore aggregation queries; if nothing changed, the
stored month is reused, otherwise it is recomputed. The current (open) month and partial months at the
edges of a custom range are always computed from the raw records.

    5 Jan -> 10 Apr  =  5-31 Jan (raw)  +  Feb, Mar (stored)  +  1-10 Apr (raw)

Finished financial years (Apr-Mar, India) are stored the same way in `reports_fy/{FY2026-27}`: a whole
FY needs only 3 aggregation queries to validate, instead of 3 per month.

Pure functions (aggregate_period, merge_aggregates, xirr, plan_range) have no Firestore dependency.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta

from data_manager import db

COLL = "reports_monthly"
COLL_FY = "reports_fy"
_BUY_SUMS = ["price", "quantity", "tax", "brokerageCharges"]
_SELL_SUMS = ["sellPrice", "quantity", "tax", "brokerageCharges", "averagePurchasePrice"]
_CHG_SUMS = ["amount"]
_FIELDS = {"buys": ("buyDate", _BUY_SUMS), "sells": ("sellDate", _SELL_SUMS), "charges": ("chargeDate", _CHG_SUMS)}


# ───────────────────────── pure helpers ─────────────────────────

def _f(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def charge_category(charge_type: str) -> str:
    t = str(charge_type or "").upper()
    if "DP" in t and "DDPI" not in t:
        return "DP charges"
    if "DDPI" in t:
        return "DDPI activation"
    if "AMC" in t:
        return "Demat AMC"
    return "Other charges"


def aggregate_period(buys: list[dict], sells: list[dict], charges: list[dict]) -> dict:
    etf: dict[str, dict] = {}

    def row(name, typ):
        return etf.setdefault(name, dict(
            name=name, type=typ, buyCount=0, buyQty=0, buyValue=0.0, buyCharges=0.0,
            sellCount=0, sellQty=0, sellValue=0.0, sellCharges=0.0, realizedPL=0.0,
            holdWeighted=0.0, holdWeight=0.0))

    t = dict(buyBrokerage=0.0, buyStatutory=0.0, sellBrokerage=0.0, sellStatutory=0.0, sellDividend=0.0)
    for b in buys:
        r = row(b.get("etfName", "?"), b.get("etfType", ""))
        q, p = _f(b.get("quantity")), _f(b.get("price"))
        br, tx = _f(b.get("brokerageCharges")), _f(b.get("tax"))
        r["buyCount"] += 1; r["buyQty"] += int(q); r["buyValue"] += q * p; r["buyCharges"] += br + tx
        t["buyBrokerage"] += br; t["buyStatutory"] += tx
    for s in sells:
        r = row(s.get("etfName", "?"), s.get("etfType", ""))
        q, p, avg = _f(s.get("quantity")), _f(s.get("sellPrice")), _f(s.get("averagePurchasePrice"))
        br, tx, dv = _f(s.get("brokerageCharges")), _f(s.get("tax")), _f(s.get("dividendPaidToSelf"))
        gross = q * p
        r["sellCount"] += 1; r["sellQty"] += int(q); r["sellValue"] += gross
        r["sellCharges"] += br + tx
        r["realizedPL"] += gross - q * avg - br - tx - dv
        hd = s.get("holdingDays")
        if hd is not None and hd == hd:
            r["holdWeighted"] += gross * _f(hd); r["holdWeight"] += gross
        t["sellBrokerage"] += br; t["sellStatutory"] += tx; t["sellDividend"] += dv
    cats: dict[str, float] = {}
    for c in charges:
        k = charge_category(c.get("chargeType"))
        cats[k] = cats.get(k, 0.0) + _f(c.get("amount"))
    return dict(
        perEtf=sorted(etf.values(), key=lambda r: r["name"]),
        totals=t, charges=cats,
        counts=dict(buys=len(buys), sells=len(sells), charges=len(charges)),
    )


def merge_aggregates(aggs: list[dict]) -> dict:
    etf: dict[str, dict] = {}
    t: dict[str, float] = {}
    cats: dict[str, float] = {}
    counts = dict(buys=0, sells=0, charges=0)
    for a in aggs:
        for r in a["perEtf"]:
            m = etf.setdefault(r["name"], {**{k: (0 if isinstance(v, int) else 0.0) for k, v in r.items()
                                                if k not in ("name", "type")}, "name": r["name"], "type": r["type"]})
            for k, v in r.items():
                if k not in ("name", "type"):
                    m[k] += v
        for k, v in a["totals"].items():
            t[k] = t.get(k, 0.0) + v
        for k, v in a["charges"].items():
            cats[k] = cats.get(k, 0.0) + v
        for k in counts:
            counts[k] += a["counts"].get(k, 0)
    return dict(perEtf=sorted(etf.values(), key=lambda r: r["name"]), totals=t, charges=cats, counts=counts)


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def fy_bounds(d: date) -> tuple[date, date]:
    y = d.year if d.month >= 4 else d.year - 1
    return date(y, 4, 1), date(y + 1, 3, 31)


def fy_key(start: date) -> str:
    return f"FY{start.year}-{(start.year + 1) % 100:02d}"


def plan_range(d_from: date, d_to: date, today: date) -> list[dict]:
    """Split [d_from, d_to] into pieces:
      kind 'fy'    - a whole financial year that is finished  (stored)
      kind 'month' - a month piece; `stored` when it is a whole, finished month, else computed live."""
    pieces, cur = [], d_from
    while cur <= d_to:
        fs, fe = fy_bounds(cur)
        if cur == fs and fe <= d_to and fe < today:
            pieces.append(dict(kind="fy", key=fy_key(fs), start=fs, end=fe, stored=True))
            cur = fe + timedelta(days=1)
            continue
        first = date(cur.year, cur.month, 1)
        last = date(cur.year, cur.month, calendar.monthrange(cur.year, cur.month)[1])
        s_, e_ = cur, min(last, d_to)
        whole = (s_ == first and e_ == last)
        pieces.append(dict(kind="month", key=month_key(first), start=s_, end=e_, stored=whole and last < today))
        cur = last + timedelta(days=1)
    return pieces


def xirr(flows: list[tuple[date, float]]) -> float | None:
    """Annualised return for dated cash flows (money in negative, money out/final value positive)."""
    flows = [(d, a) for d, a in flows if abs(a) > 1e-9]
    if len(flows) < 2 or not (any(a < 0 for _, a in flows) and any(a > 0 for _, a in flows)):
        return None
    d0 = min(d for d, _ in flows)

    def npv(r):
        return sum(a / (1 + r) ** (((d - d0).days) / 365.0) for d, a in flows)

    lo, hi = -0.99, 1000.0
    flo, fhi = npv(lo), npv(hi)
    if flo * fhi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = npv(mid)
        if flo * fm <= 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


# ───────────────────────── Firestore access ─────────────────────────

def _query(col: str, start: date, end: date):
    field = _FIELDS[col][0]
    return (db.collection(col).where(field, ">=", start.isoformat())
            .where(field, "<=", end.isoformat() + "T23:59:59"))


def fetch_docs(col: str, start: date, end: date) -> list[dict]:
    return [d.to_dict() for d in _query(col, start, end).stream()]


def _fp_from_docs(col: str, docs: list[dict]) -> dict:
    fp = {"n": len(docs)}
    for f in _FIELDS[col][1]:
        fp[f] = sum(_f(d.get(f)) for d in docs)
    return fp


def _fp_from_aggregation(col: str, start: date, end: date) -> dict | None:
    """Cheap fingerprint: record count in the range via Firestore count() aggregation
    (≈1 read per 1000 records, needs no extra index). Adding/removing/reversing a record changes it;
    editing a price in place does not, so those paths call invalidate_all() (see data_manager.rebuild_stats)."""
    try:
        res = _query(col, start, end).count(alias="n").get()
        rows = res[0] if res and isinstance(res[0], list) else res
        return {"n": int(rows[0].value)}
    except Exception:
        return None


def _fp_equal(a: dict | None, b: dict | None) -> bool:
    return bool(a) and bool(b) and int(a.get("n", -1)) == int(b.get("n", -2))


def invalidate_all() -> int:
    """Delete every stored month / FY snapshot; they are rebuilt on the next Reports visit."""
    n = 0
    for coll in (COLL, COLL_FY):
        for d in db.collection(coll).stream():
            d.reference.delete(); n += 1
    return n


def _month_fingerprint_now(start: date, end: date) -> dict | None:
    out = {}
    for col in _FIELDS:
        fp = _fp_from_aggregation(col, start, end)
        if fp is None:
            return None
        out[col] = fp
    return out


def _compute_raw(start: date, end: date) -> tuple[dict, dict]:
    docs = {col: fetch_docs(col, start, end) for col in _FIELDS}
    agg = aggregate_period(docs["buys"], docs["sells"], docs["charges"])
    fp = {col: _fp_from_docs(col, docs[col]) for col in _FIELDS}
    return agg, fp


def month_aggregate(key: str, start: date, end: date, status: dict) -> dict:
    """Stored aggregate for a finished whole month; computed and saved on first use or when the data changed."""
    ref = db.collection(COLL).document(key)
    snap = ref.get()
    if snap.exists:
        data = snap.to_dict() or {}
        now_fp = _month_fingerprint_now(start, end)
        stored = data.get("fingerprint")
        if now_fp is not None and stored and all(_fp_equal(stored.get(c), now_fp.get(c)) for c in _FIELDS):
            status["reused"].append(key)
            return data["agg"]
        status["recomputed"].append(key)
    else:
        status["created"].append(key)
    agg, fp = _compute_raw(start, end)
    ref.set({"month": key, "agg": agg, "fingerprint": fp, "computedAt": datetime.utcnow().isoformat()})
    return agg


def earliest_date() -> date | None:
    best = None
    for col, (field, _) in _FIELDS.items():
        for d in db.collection(col).order_by(field).limit(1).stream():
            v = str(d.to_dict().get(field, ""))[:10]
            try:
                dt = date.fromisoformat(v)
            except ValueError:
                continue
            best = dt if best is None or dt < best else best
    return best


def fy_aggregate(key: str, start: date, end: date, status: dict) -> tuple[dict, list[dict]]:
    """Stored aggregate (+ its 12 month rows) for a finished financial year."""
    ref = db.collection(COLL_FY).document(key)
    snap = ref.get()
    if snap.exists:
        data = snap.to_dict() or {}
        now_fp = _month_fingerprint_now(start, end)          # 3 aggregation queries for the whole year
        stored = data.get("fingerprint")
        if now_fp is not None and stored and all(_fp_equal(stored.get(c), now_fp.get(c)) for c in _FIELDS):
            status["reused"].append(key)
            return data["agg"], data["months"]
        status["recomputed"].append(key)
    else:
        status["created"].append(key)
    months, cur = [], start
    while cur <= end:                                         # the 12 whole months of this finished year
        last = date(cur.year, cur.month, calendar.monthrange(cur.year, cur.month)[1])
        months.append(dict(key=month_key(cur), agg=month_aggregate(month_key(cur), cur, last, status)))
        cur = last + timedelta(days=1)
    total = merge_aggregates([m["agg"] for m in months])
    fp = {col: _fp_from_docs(col, fetch_docs(col, start, end)) for col in _FIELDS}
    ref.set({"fy": key, "agg": total, "months": months, "fingerprint": fp,
             "computedAt": datetime.utcnow().isoformat()})
    return total, months


def build_report(d_from: date, d_to: date, today: date | None = None) -> dict:
    """Aggregate for [d_from, d_to] using stored financial years / months where possible.
    Returns dict(total=<aggregate>, months=[{key, agg, source}], pieces=[...], status={reused, created, recomputed})."""
    today = today or date.today()
    status = {"reused": [], "created": [], "recomputed": []}
    months, pieces_out = [], []
    for p in plan_range(d_from, d_to, today):
        if p["kind"] == "fy":
            _, fy_months = fy_aggregate(p["key"], p["start"], p["end"], status)
            months += [dict(key=m["key"], agg=m["agg"], source="stored (FY)") for m in fy_months]
            pieces_out.append(f"{p['key']} (stored year)")
        elif p["stored"]:
            months.append(dict(key=p["key"], agg=month_aggregate(p["key"], p["start"], p["end"], status), source="stored"))
            pieces_out.append(f"{p['key']} (stored month)")
        else:
            months.append(dict(key=p["key"], agg=_compute_raw(p["start"], p["end"])[0], source="live"))
            pieces_out.append(f"{p['key']} {p['start'].day}-{p['end'].day} (live)")
    return dict(total=merge_aggregates([m["agg"] for m in months]), months=months,
                pieces=pieces_out, status=status)
