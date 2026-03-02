"""
Itaú Uruguay VISA statement parser.
Extracts structured data from Itaú Uruguay VISA PDF statements.
"""

import argparse
import csv
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import pdfplumber


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class StatementHeader:
    account_number: str
    account_holder: str
    issue_date: Optional[str]
    due_date: Optional[str]
    next_due_date: Optional[str]
    credit_limit_uyu: Optional[float]
    available_credit_uyu: Optional[float]
    balance_uyu: Optional[float]
    balance_usd: Optional[float]
    iva_reduction_total_uyu: Optional[float]


@dataclass
class Transaction:
    date: str                           # ISO YYYY-MM-DD
    card_last4: str                     # "2010", "2028", or "" for payments
    description: str
    installment_current: Optional[int]
    installment_total: Optional[int]
    amount_origin: Optional[float]      # amount in original foreign currency (e.g. ARS)
    origin_currency: Optional[str]      # "ARS", "USD", etc.
    amount_uyu: Optional[float]         # Importe $ column
    amount_usd: Optional[float]         # Importe U$S column
    tx_type: str                        # purchase | payment | iva_reduction |
                                        # interest_compensatory | interest_late |
                                        # insurance | reversal


@dataclass
class Statement:
    header: StatementHeader
    transactions: list[Transaction] = field(default_factory=list)


@dataclass
class ColumnLayout:
    fecha_hi: float       # right edge of fecha band (boundary with tarjeta)
    tarjeta_hi: float     # right edge of tarjeta band (boundary with description)
    desc_hi: float        # right edge of description band / left edge of amounts
    origen_x1_max: float  # Importe Origen: word x1 ≤ this
    uyu_x1_max: float     # Importe $:     origen_x1_max < word x1 ≤ this; U$S is > this
    table_y: float        # rows above this y are page-header noise, not transactions


_DEFAULT_LAYOUT = ColumnLayout(
    fecha_hi=106, tarjeta_hi=140, desc_hi=375,
    origen_x1_max=420, uyu_x1_max=480, table_y=235,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_amount(raw: str) -> Optional[float]:
    """Parse Uruguayan number format: 1.234,56 → 1234.56"""
    if not raw:
        return None
    cleaned = raw.strip().replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_date(dd: str, mm: str, yy: str) -> Optional[str]:
    """Convert DD MM YY strings to ISO YYYY-MM-DD."""
    try:
        return datetime.strptime(f"{dd} {mm} {yy}", "%d %m %y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def detect_tx_type_dated(description: str, amount_uyu: Optional[float], amount_usd: Optional[float]) -> str:
    """Type detection for dated rows. Only structural patterns — never content-based."""
    desc = description.upper()
    if "REDUC. IVA" in desc or "REDUC IVA" in desc:
        return "iva_reduction"
    total = amount_uyu or amount_usd or 0.0
    if total < 0:
        return "reversal"
    return "purchase"


def detect_tx_type_summary(description: str, amount_uyu: Optional[float], amount_usd: Optional[float]) -> str:
    """Type detection for undated bank-generated summary rows.
    Content-based matching is safe here since these rows are always produced
    by the bank, not by merchant names. Any unrecognized concept defaults
    to 'charge' so future additions are captured without code changes."""
    desc = description.upper()
    if "INTERES" in desc:
        return "interest_compensatory" if "COMPENSATORI" in desc else "interest_late"
    if "SEGURO" in desc:
        return "insurance"
    total = amount_uyu or amount_usd or 0.0
    if total < 0:
        return "reversal"
    return "charge"  # unknown bank charge — description says what it is


def extract_installment(description: str):
    """Extract X/Y installment info, e.g. 'SAMSONITE 4/ 6' → (4, 6).
    Only valid when X ≤ Y (avoids misinterpreting date-like '22/11')."""
    match = re.search(r'\b(\d+)\s*/\s*(\d+)\b', description)
    if match:
        cur, total = int(match.group(1)), int(match.group(2))
        if cur <= total:
            return cur, total
    return None, None


def guess_origin_currency(amount_origin: float, amount_usd: Optional[float]) -> str:
    """If origin >> USD equivalent, it's likely ARS; otherwise USD."""
    if amount_usd and amount_usd != 0:
        ratio = abs(amount_origin) / abs(amount_usd)
        if ratio > 50:
            return "ARS"
        return "USD"
    return "USD"


# ---------------------------------------------------------------------------
# Header extraction  (from concatenated text of all pages)
# ---------------------------------------------------------------------------

DATE_RE = re.compile(r'(\d{2}/\d{2}/\d{2,4})')
CREDIT_LIMIT_RE = re.compile(r'\$\s*([\d\.]+,\d{2})\s*\$\s*([\d\.]+,\d{2})')
BALANCE_RE = re.compile(r'SALDO CONTADO\s+([\d\.]+,\d{2})\s+([\d\.]+,\d{2})')
IVA_TOTAL_RE = re.compile(r'Reducci[oó]n de IVA.*?es de \$\s*(-?[\d\.]+,\d{2})', re.IGNORECASE)
ACCOUNT_RE = re.compile(r'(\d{6}-\d)')


def parse_date_slash(s: str) -> Optional[str]:
    for fmt in ("%d/%m/%y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def extract_header(full_text: str) -> StatementHeader:
    account = ""
    m = ACCOUNT_RE.search(full_text)
    if m:
        account = m.group(1)

    # Name appears on a line between page number and the next date line
    holder = ""
    m = re.search(r'\n([A-Z][A-Z ]{4,40})\n\d{2}/\d{2}/\d{2}', full_text)
    if m:
        holder = m.group(1).strip()

    # Issue date: the date immediately preceding the account holder name line
    issue_date = None
    m = re.search(r'(\d{2}/\d{2}/\d{2})\n[A-Z][A-Z ]+\n', full_text)
    if m:
        issue_date = parse_date_slash(m.group(1))

    # Due dates: two dates appear side-by-side, followed by the bank address ("Av …")
    due_date = next_due = None
    m = re.search(r'(\d{2}/\d{2}/\d{2})\s+(\d{2}/\d{2}/\d{2})\s+Av\s', full_text)
    if m:
        due_date = parse_date_slash(m.group(1))
        next_due = parse_date_slash(m.group(2))

    credit_limit = available = None
    m = CREDIT_LIMIT_RE.search(full_text)
    if m:
        credit_limit = parse_amount(m.group(1))
        available    = parse_amount(m.group(2))

    balance_uyu = balance_usd = None
    m = BALANCE_RE.search(full_text)
    if m:
        balance_uyu = parse_amount(m.group(1))
        balance_usd = parse_amount(m.group(2))

    iva_total = None
    m = IVA_TOTAL_RE.search(full_text)
    if m:
        iva_total = parse_amount(m.group(1))

    return StatementHeader(
        account_number=account,
        account_holder=holder,
        issue_date=issue_date,
        due_date=due_date,
        next_due_date=next_due,
        credit_limit_uyu=credit_limit,
        available_credit_uyu=available,
        balance_uyu=balance_uyu,
        balance_usd=balance_usd,
        iva_reduction_total_uyu=iva_total,
    )


# ---------------------------------------------------------------------------
# Transaction extraction  (per page, using word coordinates)
#
# Actual column x-ranges observed via diagnostic:
#   Fecha tokens (DD MM YY):  x0 ≈ 66–100  → center band (60, 106)
#   Tarjeta (card / PAGOS):   x0 ≈ 109–134 → center band (106, 140)
#   Detalle (description):    x0 ≈ 142–375 → center band (140, 380)
#   Amount columns (right-edge classification):
#       Importe Origen  → x1 ≤ 420
#       Importe $       → 420 < x1 ≤ 480
#       Importe U$S     → x1 > 480
# ---------------------------------------------------------------------------

DIGIT2 = re.compile(r'^\d{2}$')
CARD_RE = re.compile(r'^\d{4}$')  # any 4-digit card; PAGOS handled separately


def band_center(w: dict, lo: float, hi: float) -> bool:
    return lo <= (w["x0"] + w["x1"]) / 2 <= hi


def _median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    return (s[n // 2] + s[(n - 1) // 2]) / 2


def _calibrate_from_words(words: list[dict]) -> ColumnLayout:
    """Derive column layout from actual dated transaction rows on the page.

    Bootstrap heuristic: a dated row has 3 consecutive 2-digit tokens at x0 < 120
    (the DD MM YY date).  From those rows we measure real column x-positions and
    return a ColumnLayout.  Falls back to _DEFAULT_LAYOUT when < 3 rows found.
    """
    lines: dict[int, list[dict]] = {}
    for w in words:
        key = round(w["top"] / 3) * 3
        lines.setdefault(key, []).append(w)

    date_x1s: list[float] = []
    card_x1s: list[float] = []
    dated_ys: list[float] = []

    for y_key in sorted(lines):
        row = sorted(lines[y_key], key=lambda w: w["x0"])

        # Find 3 consecutive 2-digit tokens with x0 < 120 (DD MM YY date)
        date_idx = [i for i, w in enumerate(row)
                    if DIGIT2.match(w["text"]) and w["x0"] < 120]
        if len(date_idx) < 3:
            continue
        if date_idx[1] - date_idx[0] != 1 or date_idx[2] - date_idx[1] != 1:
            continue

        i0, i1, i2 = date_idx[0], date_idx[1], date_idx[2]
        date_x1s.append(row[i2]["x1"])
        dated_ys.append(float(y_key))

        # Token immediately after date → card number or PAGOS
        if i2 + 1 < len(row):
            card_x1s.append(row[i2 + 1]["x1"])


    if len(dated_ys) < 3:
        return _DEFAULT_LAYOUT

    fecha_hi   = _median(date_x1s)      if date_x1s else _DEFAULT_LAYOUT.fecha_hi
    tarjeta_hi = (_median(card_x1s) + 5) if card_x1s else _DEFAULT_LAYOUT.tarjeta_hi
    # desc_hi is not derived from data: min(amount_x0s) is unreliable when pages
    # contain only USD-only rows (no Origen amounts), making the boundary too high
    # and filtering out all UYU amounts.  The default 375 is stable across PDFs.
    desc_hi    = _DEFAULT_LAYOUT.desc_hi
    table_y    = (min(dated_ys) - 15) if dated_ys else _DEFAULT_LAYOUT.table_y

    # Amount column thresholds are NOT calibrated from data.
    # Gap analysis is unreliable on pages with only 2 clusters (UYU + USD, no Origen):
    # the 2nd largest gap falls within a cluster and produces wrong thresholds.
    # The default values (420, 480) work universally for this bank's fixed PDF layout.
    origen_x1_max = _DEFAULT_LAYOUT.origen_x1_max
    uyu_x1_max    = _DEFAULT_LAYOUT.uyu_x1_max

    return ColumnLayout(
        fecha_hi=fecha_hi,
        tarjeta_hi=tarjeta_hi,
        desc_hi=desc_hi,
        origen_x1_max=origen_x1_max,
        uyu_x1_max=uyu_x1_max,
        table_y=table_y,
    )


def extract_amounts(row_words: list[dict], layout: ColumnLayout):
    """Return (amount_origin, amount_uyu, amount_usd) from right-edge classification."""
    amount_origin = amount_uyu = amount_usd = None
    for w in row_words:
        if w["x0"] < layout.desc_hi:
            continue
        val = parse_amount(w["text"])
        if val is None:
            continue
        if w["x1"] <= layout.origen_x1_max:
            amount_origin = val
        elif w["x1"] <= layout.uyu_x1_max:
            amount_uyu = val
        else:
            amount_usd = val
    return amount_origin, amount_uyu, amount_usd


def parse_transactions_from_page(page) -> list[Transaction]:
    transactions = []
    words = page.extract_words(x_tolerance=3, y_tolerance=3)
    layout = _calibrate_from_words(words)

    # inst_boundary splits the description band into:
    #   desc zone (x0 ≤ inst_boundary): merchant name, embedded dates like "02/11"
    #   inst zone (x0 > inst_boundary): installment notation "4/ 6" (always at x0 ≈ 293)
    # Prevents toll dates like "02/11" (x0≈184) from being misread as cuota 2/11.
    inst_boundary = (layout.tarjeta_hi + layout.desc_hi) / 2

    # Group words into lines by top-y (rounded to nearest 3px for alignment)
    lines: dict[int, list[dict]] = {}
    for w in words:
        key = round(w["top"] / 3) * 3
        lines.setdefault(key, []).append(w)

    for y_key in sorted(lines):
        row = sorted(lines[y_key], key=lambda w: w["x0"])

        fecha_words   = [w for w in row if band_center(w, 60, layout.fecha_hi)]
        tarjeta_words = [w for w in row if band_center(w, layout.fecha_hi, layout.tarjeta_hi)]
        desc_words    = [w for w in row if band_center(w, layout.tarjeta_hi, layout.desc_hi) and w["x0"] <= inst_boundary]
        inst_words    = [w for w in row if band_center(w, layout.tarjeta_hi, layout.desc_hi) and w["x0"] > inst_boundary]

        fecha_texts = [w["text"] for w in fecha_words]
        tarjeta_txt = " ".join(w["text"] for w in tarjeta_words).strip()
        desc_txt    = " ".join(w["text"] for w in desc_words).strip()
        inst_txt    = " ".join(w["text"] for w in inst_words).strip()
        detalle_txt = (desc_txt + " " + inst_txt).strip()  # full band for summary rows

        is_dated = len(fecha_texts) == 3 and all(DIGIT2.match(t) for t in fecha_texts)

        # ── Dated transaction rows ───────────────────────────────────────────
        if is_dated and (CARD_RE.match(tarjeta_txt) or tarjeta_txt == "PAGOS"):
            dd, mm, yy = fecha_texts
            iso_date = parse_date(dd, mm, yy)
            amount_origin, amount_uyu, amount_usd = extract_amounts(row, layout)

            if tarjeta_txt == "PAGOS":
                card, description, tx_type = "", "PAGOS", "payment"
                inst_cur = inst_tot = None
            else:
                card = tarjeta_txt
                inst_cur, inst_tot = extract_installment(inst_txt)   # inst zone only
                description = desc_txt                                # description zone only
                tx_type = detect_tx_type_dated(description, amount_uyu, amount_usd)

            origin_currency = None
            if amount_origin is not None:
                origin_currency = guess_origin_currency(amount_origin, amount_usd)

            transactions.append(Transaction(
                date=iso_date,
                card_last4=card,
                description=description,
                installment_current=inst_cur,
                installment_total=inst_tot,
                amount_origin=amount_origin,
                origin_currency=origin_currency,
                amount_uyu=amount_uyu,
                amount_usd=amount_usd,
                tx_type=tx_type,
            ))

        # ── Undated summary rows (bank charges) — detected purely by position ─
        # Rows above layout.table_y are page-header noise (rates, account info, dates).
        # Description must start uppercase with 2+ words to skip structural rows
        # like "CONTADO" (split from SALDO CONTADO) and rate-percentage lines.
        # "SALDO ..." rows are statement totals/balances, not charges.
        elif not is_dated and y_key > layout.table_y:
            if not detalle_txt:
                continue
            if len(detalle_txt.split()) < 2:
                continue
            if not re.match(r'^[A-Z]', detalle_txt):
                continue
            if detalle_txt.startswith("SALDO"):
                continue

            amount_origin, amount_uyu, amount_usd = extract_amounts(row, layout)
            if amount_uyu is None and amount_usd is None:
                continue

            tx_type = detect_tx_type_summary(detalle_txt, amount_uyu, amount_usd)
            transactions.append(Transaction(
                date="",          # filled in later by parse_pdf
                card_last4="",
                description=detalle_txt,
                installment_current=None,
                installment_total=None,
                amount_origin=None,
                origin_currency=None,
                amount_uyu=amount_uyu,
                amount_usd=amount_usd,
                tx_type=tx_type,
            ))

    return transactions


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate(statement: Statement) -> list[str]:
    errors = []
    h = statement.header

    if not h.account_number:
        errors.append("HEADER: account_number missing")
    if not h.account_holder:
        errors.append("HEADER: account_holder missing")
    if not h.balance_uyu:
        errors.append("HEADER: balance_uyu missing")

    total = len(statement.transactions)
    if total == 0:
        errors.append("TRANSACTIONS: no transactions extracted")

    for t in statement.transactions:
        if t.date and not re.match(r'\d{4}-\d{2}-\d{2}', t.date):
            errors.append(f"TX: bad date '{t.date}' — {t.description}")
        if t.amount_uyu is None and t.amount_usd is None:
            errors.append(f"TX: no amount — {t.description} ({t.date})")

    non_payments = [t for t in statement.transactions if t.tx_type != "payment"]

    purchases_uyu = sum(t.amount_uyu for t in non_payments if t.amount_uyu is not None)
    purchases_usd = sum(t.amount_usd for t in non_payments if t.amount_usd is not None)
    payments_uyu  = sum(t.amount_uyu for t in statement.transactions
                        if t.amount_uyu is not None and t.tx_type == "payment")

    TOLERANCE = 0.02
    if h.balance_uyu is not None and abs(purchases_uyu - h.balance_uyu) > TOLERANCE:
        errors.append(
            f"UYU balance mismatch: extracted {purchases_uyu:,.2f} vs reported {h.balance_uyu:,.2f}"
        )
    if h.balance_usd is not None and abs(purchases_usd - h.balance_usd) > TOLERANCE:
        errors.append(
            f"USD balance mismatch: extracted {purchases_usd:,.2f} vs reported {h.balance_usd:,.2f}"
        )

    by_type: dict[str, int] = {}
    for t in statement.transactions:
        by_type[t.tx_type] = by_type.get(t.tx_type, 0) + 1

    print("\n--- Validation Summary ---")
    print(f"  Transactions extracted : {total}")
    print(f"  By type                : {by_type}")
    print(f"  Balance UYU  extracted : {purchases_uyu:>12,.2f}  reported: {h.balance_uyu}")
    print(f"  Balance USD  extracted : {purchases_usd:>12,.2f}  reported: {h.balance_usd}")
    print(f"  Payments UYU           : {payments_uyu:>12,.2f}")
    print(f"  Errors found           : {len(errors)}")
    for e in errors:
        print(f"  [!] {e}")

    return errors


# ---------------------------------------------------------------------------
# Output: CSV
# ---------------------------------------------------------------------------

CSV_FIELDS = [
    "date", "card_last4", "description",
    "installment_current", "installment_total",
    "amount_origin", "origin_currency",
    "amount_uyu", "amount_usd",
    "tx_type",
]


def format_number(value) -> str:
    """Format a float using comma as decimal separator (European style)."""
    if value is None:
        return ""
    return f"{value:.2f}".replace(".", ",")


NUMERIC_FIELDS = {"amount_origin", "amount_uyu", "amount_usd"}


def write_csv(transactions: list[Transaction], out_path: Path, delimiter: str = ";") -> None:
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, delimiter=delimiter)
        writer.writeheader()
        for t in transactions:
            row = asdict(t)
            for field in NUMERIC_FIELDS:
                row[field] = format_number(row[field])
            writer.writerow(row)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_pdf(pdf_path: str) -> Statement:
    path = Path(pdf_path)
    if not path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    full_text_parts = []
    all_transactions: list[Transaction] = []

    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            full_text_parts.append(page.extract_text() or "")
            all_transactions.extend(parse_transactions_from_page(page))

    full_text = "\n".join(full_text_parts)
    header = extract_header(full_text)

    # Summary rows have no date in the PDF — assign the statement issue date
    for t in all_transactions:
        if not t.date:
            t.date = header.issue_date or ""

    return Statement(header=header, transactions=all_transactions)


def build_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse Itaú Uruguay VISA PDF statements to CSV.",
    )
    parser.add_argument(
        "pdf",
        nargs="?",
        default="/Users/danielcastillo/Downloads/V_202601.pdf",
        help="Path to the PDF statement",
    )
    parser.add_argument(
        "--card",
        metavar="LAST4",
        help="Filter by card last 4 digits (e.g. 2010 or 2028). "
             "Rows without a card (payments, interests) are always included.",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        help="Output CSV path (default: same name as PDF with .csv extension)",
    )
    parser.add_argument(
        "--delimiter",
        metavar="CHAR",
        default=";",
        help="CSV column delimiter (default: ;)",
    )
    return parser.parse_args()


def main() -> None:
    args = build_args()

    print(f"Parsing : {args.pdf}")
    if args.card:
        print(f"Card    : {args.card}")

    statement = parse_pdf(args.pdf)
    errors = validate(statement)

    # Filter by card when requested; always keep rows without a card number
    txs = statement.transactions
    if args.card:
        txs = [t for t in txs if t.card_last4 in ("", args.card)]

    out_path = Path(args.out) if args.out else Path(args.pdf).with_suffix(".csv")
    write_csv(txs, out_path, delimiter=args.delimiter)

    print(f"\n  Rows written : {len(txs)}")
    print(f"  Output       : {out_path}")
    print(f"  Status       : {'PASSED' if not errors else 'FAILED'}")

    print("\n--- Preview (first 10 rows) ---")
    for t in txs[:10]:
        uyu  = f"${t.amount_uyu:>10,.2f}" if t.amount_uyu is not None else " " * 14
        usd  = f"U$S {t.amount_usd:>8,.2f}" if t.amount_usd is not None else ""
        orig = f"[{t.origin_currency} {t.amount_origin:,.0f}]" if t.amount_origin else ""
        inst = f" ({t.installment_current}/{t.installment_total})" if t.installment_current else ""
        print(f"  {t.date} {t.card_last4:4} {t.description[:30]:<30}{inst:<8} {uyu}  {usd}  {orig}")


if __name__ == "__main__":
    main()
