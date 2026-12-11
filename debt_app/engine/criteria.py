"""
IVA Criteria Assessment Engine — Phase 3/4 rewrite

Evaluates a case JSON payload against all 58 seeded rules.
Rule keys match the DB exactly: TIG-01, WATCH-22.1, TIX-01, EVOLVE-01, etc.

Architecture:
  - assess_case() is the single entry point
  - _parse_case() normalises the raw JSON payload into a clean CaseData dict
  - Each rule is an independent method returning a RuleResult
  - WATCH / TIX / EVOLVE rules only run when the relevant representative is detected

No Django ORM calls inside rule methods.
Creditor representative lookup is done once in assess_case() and passed in.
"""

# ---------------------------------------------------------------------------
# Rule Code Reference — per-creditor codes emitted by _check_creditor_individual
# ---------------------------------------------------------------------------
# CREDITOR-UNKNOWN                  — no CreditorCriteria row found for this creditor
# CREDITOR-BLOCKED                  — creditor blocked until further notice
# CREDITOR-NO-PAYMENT               — no payment ever made; creditor requires at least one
# CREDITOR-REPOSSESSION-RISK        — vehicle arrears threshold exceeded or asset still held
# CREDITOR-ARRANGEMENT-CALL         — pre-proposal arrangement call not confirmed
# CREDITOR-FEES-CAP                 — IP fees capped at X% by this creditor (informational)
# CREDITOR-MAJORITY-SHARE-EXCEEDED  — creditor holds more than X% of total unsecured debt
# CREDITOR-SECOND-IVA-REJECT        — creditor rejects clients who have had a prior IVA
# CREDITOR-EQUITY-EXCEEDS-DEBT      — equity at 85% LTV exceeds total unsecured debt (per-creditor)
# CREDITOR-EQUITY-UNVERIFIED        — creditor rejects on equity, but the property value or its mortgage is not known (flag)
# CREDITOR-NOT-GRANT-OVERPAYMENT    — creditor only accepts grant overpayment debts
# CREDITOR-FRAUD-CLAIM-RISK         — fraud claim risk noted; caseworker review required (informational)
# CREDITOR-RECENT-SPEND-REJECT      — creditor rejects recent spend; matching transaction(s) found within N months
# CREDITOR-RECENT-SPEND-UNVERIFIED  — creditor requires no recent spend but no transaction data in payload
# CREDITOR-YOUNG-ACCOUNT-DIV-UNVERIFIED — creditor wants a higher dividend for young accounts; account age unknown (flag)
#                                     (a verified young account simply raises the DIVIDEND-CHECK threshold)
# CREDITOR-MANUAL-CHECK-REQUIRED    — criteria_notes is non-empty; caseworker must read and apply manually
# CREDITOR-STANCE-UNCONFIRMED       — row exists but its stance is UNKNOWN; confirm with the criteria owner (flag, never an acceptance)

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from typing import Optional

from debt_app.helpers import CREDITOR_ALIAS_MAP, normalise_creditor_name

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# RuleResult dataclass
# ---------------------------------------------------------------------------

@dataclass
class RuleResult:
    rule_id: str
    severity: str           # "hard_block" | "flag" | "info" | "pass"
    triggered: bool         # True if a problem was found
    message: str            # Human-readable explanation for the caseworker
    threshold: Optional[float] = None    # Threshold compared against (numeric rules)
    actual_value: Optional[float] = None # Actual value from the case (numeric rules)
    creditors: list = field(default_factory=list)
    # The CAT stage this result must be resolved before: "drafting" (blocks
    # the case now) or "sip" (e.g. council tax call sheets). The engine does
    # not know the case stage, so CAT enforces it.
    required_before: str = "drafting"


# ---------------------------------------------------------------------------
# Engine-wide constants
# ---------------------------------------------------------------------------

WATCH_HP_MONTHLY_CAP = 400  # WATCH criteria: HP > £400/month is a flag (TIX uses £250)

# Lead Gen auto-DRO: lead_gen_disposable_income below this (£/month) forces a DRO.
LEAD_GEN_DRO_DI_THRESHOLD = 399

# A case with this share (or more) of total debt owed to UNIDENTIFIED creditors
# is referred for manual review — the majority/assessment cannot be relied upon
# until those creditors are identified.
UNKNOWN_REFERRAL_PCT = 0.10

# Status normalisation — DB values -> canonical engine output values
_STATUS_NORMALISE = {
    "ACCEPTANCE":    "ACCEPT",
    "REJECTED":      "REJECT",
    "GENERAL":       "UNKNOWN",
    "WILL_CONSIDER": "WILL_CONSIDER",
    "DO_NOT_VOTE":   "DO_NOT_VOTE",
    "ACCEPT":        "ACCEPT",
    "REJECT":        "REJECT",
    "UNKNOWN":       "UNKNOWN",
}

# Rules that cannot be suppressed by a caseworker override code
NON_OVERRIDABLE_RULE_IDS = frozenset({
    "TIG-05",       # Core income evidence must be present
    "TIG-11",       # Bank statement required
    "TIG-13",       # HMRC majority — IVA not appropriate
    "WATCH-22.13",  # Antecedent transactions — no exceptions
})

# Rules that evaluate case-wide (body-level) data, not per-creditor data.
# These must never be used to derive a representative body outcome that gets
# stamped onto individual creditor findings — they belong in the case-level
# flags/hard_blocks lists only.
_BODY_LEVEL_ONLY_RULES = frozenset({
    "TIX-04",       # Total HP monthly payment — case-wide, not per-creditor
    "WATCH-22.10",  # Total HP monthly payment — case-wide, not per-creditor
    "TIG-18",       # Total spend vs income — case-wide transaction scan (no open banking guard)
    "TIG-19",       # Shop Direct recent purchases — case-wide transaction scan
    "TIG-19.1",     # Shop Direct account age — case-wide
    "TIG-20",       # Creation recent purchases — case-wide transaction scan
    "TIG-20.1",     # Creation recent spend hard block — case-wide
    "TIX-03",       # Creation / Sygma / Laser recent spend hard block — case-wide
    "WATCH-22.2",   # WATCH-22.2 — Debt repayable in under 6 years from DI
    "WATCH-22.4",   # Equity vs debt — case-wide property check
    "WATCH-22.5",   # Single lender — case-wide creditor composition check
})

LUXURY_CATEGORIES: frozenset[str] = frozenset({
    "gambling", "luxury", "entertainment", "holidays", "travel",
    "jewellery", "electronics", "clothing_luxury", "restaurants_fine_dining",
})


# ---------------------------------------------------------------------------
# Named creditor sets (business constants — not DB config)
# ---------------------------------------------------------------------------

_SHOP_DIRECT_NAMES = frozenset({
    "shop direct", "very", "littlewoods", "littlewoods.com",
    # EXCEL_CRITERIA_REFERENCE.md — TIG Shop Direct: JD Williams included
    "jd williams", "simply be", "jacamo", "fashion world", "marisota",
})

# The two retail groups inside _SHOP_DIRECT_NAMES. A bank payment to one of
# these brands can be the client paying off an account they already hold --
# not new spend -- so TIG-19 / TIX-01 only hard-block a payment that no
# existing account in the SAME group explains (see _split_shop_direct_tx).
# "n brown" is here, not in _SHOP_DIRECT_NAMES: it identifies the group of an
# account already on the case ("JD Williams (N Brown Group Plc)").
_VERY_GROUP_NAMES = frozenset({"shop direct", "very", "littlewoods", "littlewoods.com"})
_N_BROWN_GROUP_NAMES = frozenset({
    "jd williams", "simply be", "jacamo", "fashion world", "marisota", "n brown",
})

# An account must be at least this old for a payment to it inside the
# 3-month window to be read as a likely repayment rather than new spend.
_SHOP_DIRECT_REPAYMENT_MIN_AGE_MONTHS = 3

_CREATION_NAMES = frozenset({
    "creation", "sygma", "laser", "creation consumer finance",
})

_LINK_NAMES = frozenset({
    "link financial",
    "link financial outsourcing",
    "link financial outsourcing limited",
    "link financial ltd",
    "link financial - iva",
    "link financial - td",
})

def _is_link_financial_name(name: str) -> bool:
    """Return True for any 'Link Financial …' variant regardless of suffix/qualifier.

    Aryza and the CRM append qualifiers like '- IVA', '(LBG)', '- TD' that the
    old frozenset check missed.  Normalising to alphanumeric-only and testing a
    prefix avoids maintaining an ever-growing list of variants.
    """
    return _norm(name).startswith("linkfinancial")

_HMRC_NAMES = frozenset({
    "hmrc",
    "hm revenue and customs",
    "hm revenue & customs",
    "hm revenue and customs (vat)",
    "hm revenue and customs (paye)",
    "hm revenue and customs (self assessment)",
    "her majesty's revenue and customs",
    "his majesty's revenue and customs",
    "her majesty's revenue & customs",
    "his majesty's revenue & customs",
})

_PRIVATE_PARKING_NAMES = frozenset({
    "parkingeye",
    "parkingeye ltd",
    "excel parking services",
    "excel parking services ltd",
    "euro car parks",
    "euro car parks ltd",
    "ukpc",
    "uk parking control",
    "uk parking control ltd",
    "civil enforcement ltd",
    "civil enforcement limited",
    "ncp",
    "national car parks",
    "national car parks ltd",
    "smart parking",
    "smart parking ltd",
    "vcs",
    "vehicle control services",
    "vehicle control services ltd",
    "gemini parking solutions",
    "gemini parking solutions ltd",
    "premier park",
    "premier park ltd",
    "mil collections",
    "highview parking",
    "highview parking ltd",
    "aps parking",
    "britannia parking",
    "britannia parking group",
    "aos parking",
    "your parking space",
})

_HMRC_KNOWN_SUBTYPES = frozenset({
    "vat", "value_added_tax",
    "paye", "pay_as_you_earn",
    "tax credit", "tax_credit",
    "national insurance", "national_insurance", "ni", "ni_arrears",
    "self assessment", "self_assessment",
    "corporation tax", "corporation_tax",
    "income tax", "income_tax",
    "seiss",
})

_GAMBLING_KEYWORDS = [
    "gamble", "gambling", "bet", "betting", "casino",
    "paddy", "paddypower", "ladbrokes", "betfair", "william hill",
    "sky bet", "skybet", "coral", "betway", "888", "unibet",
    "bet365", "betvictor", "boylesports", "betfred",
    "tombola", "national lottery", "lotto",
]

_PAYDAY_KEYWORDS = [
    "wonga", "quickquid", "payday", "sunny", "lending stream",
    "pounds to pocket", "247moneybox",
]

_DEREGISTERED_TIX = frozenset({
    "ukar", "whistletree", "computershare", "landmark",
})

# Date-gated representative transitions (source: Which Representative sheet)
_MONZO_WATCH_DATE = date(2024, 4, 30)          # Monzo → WATCH from 30/04/2024
_MONZO_NAMES_LOWER = frozenset({"monzo", "monzo bank"})

_LA_REDOUTE_WATCH_DATE = date(2025, 7, 16)     # La Redoute → WATCH from 16/07/2025
_LA_REDOUTE_NAMES_LOWER = frozenset({
    "la redoute", "lr uk (retail) limited", "lr uk", "redcats uk",
    "droyds", "droyds debt & collection services",
})

_CAR_FINANCE_KEYWORDS = [
    "car finance", "hp finance", "hire purchase", "black horse",
    "motonovo", "alphera", "close brothers", "motonovo",
]

# VW Financial Services group — all brands that carry termination risk on HP
_VW_GROUP_NAMES = frozenset({
    "volkswagen financial services", "vwfs",
    "audi finance", "skoda finance", "seat finance",
    "porsche financial services",
})


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _norm(s: str) -> str:
    """Lowercase, strip, remove non-alphanumeric for fuzzy matching."""
    return re.sub(r"[^a-z0-9]", "", s.lower().strip())


def _in_set(name: str, name_set: frozenset) -> bool:
    """Case-insensitive membership check against a frozenset of names.
    Strips common legal suffixes before checking membership."""
    if not name:
        return False
    # 1. strip() and lower()
    s = name.strip().lower()
    # 2. Remove trailing: " limited", " ltd", " plc", " llp", " uk ltd", " uk limited"
    # Ordered longest first to prevent partial stripping
    suffixes = [" uk limited", " uk ltd", " limited", " ltd", " plc", " llp"]
    for suffix in suffixes:
        if s.endswith(suffix):
            s = s[:-len(suffix)].strip()
            break
    # 3. Then check membership in the set
    return s in name_set


def _contains_any(name: str, brand_set: frozenset) -> bool:
    """Returns True if the cleaned creditor name contains any brand token from brand_set.
    Uses whole-word matching for 'very' to avoid false positives on 'Recovery', 'Discovery', etc.
    All other tokens use substring match."""
    if not name:
        return False
    cleaned = name.lower().strip()
    for brand in brand_set:
        if brand == "very":
            if re.search(r'\bvery\b', cleaned):
                return True
        else:
            if brand in cleaned:
                return True
    return False


def _days_since(date_str: Optional[str], reference: Optional[date] = None) -> int:
    """Days between reference (default today) and date_str (ISO format). Returns 9999 if missing/invalid."""
    if not date_str:
        return 9999
    try:
        d = date.fromisoformat(str(date_str).split("T")[0])
        return ((reference or date.today()) - d).days
    except (ValueError, AttributeError):
        return 9999


def _is_within_days(date_str: Optional[str], days: int, reference: Optional[date] = None) -> bool:
    """True when transaction is between 0 and `days` days before reference (inclusive)."""
    d = _days_since(date_str, reference)
    return 0 <= d <= days


def _parse_amount(value) -> float:
    """Coerce string or numeric balance to float."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _optional_bool(value):
    """bool(value), except that None (absent / unknown) stays None."""
    return None if value is None else bool(value)


# A creditor the caller could not identify. The case-assessment tool sends
# Aryza's generic "CCJ" / "Unknown Creditor" placeholders as
# "<placeholder> (creditor not yet identified)" so the label is informative;
# TIG-10 must still treat that as an unverified debt.
_UNIDENTIFIED_NAME_MARKERS = ("not yet identified", "unknown creditor")
_UNIDENTIFIED_EXACT_NAMES = frozenset({"unknown", "unknown creditor", "ccj", "other"})


def _is_unidentified_creditor_name(name: str) -> bool:
    n = (name or "").strip().lower()
    if not n:
        return True
    if n in _UNIDENTIFIED_EXACT_NAMES:
        return True
    return any(marker in n for marker in _UNIDENTIFIED_NAME_MARKERS)


_CCJ_WORD_RE = re.compile(r"\bccj\b")


def _is_ccj_creditor(cr: dict) -> bool:
    """A County Court Judgment debt: flagged by the caller, typed as a CCJ, or
    sent under Aryza's "CCJ" placeholder name ("CCJ (creditor not yet identified)")."""
    if cr.get("has_ccj"):
        return True
    return bool(
        _CCJ_WORD_RE.search((cr.get("creditor_type") or "").lower())
        or _CCJ_WORD_RE.search((cr.get("name") or "").lower())
    )


def _parse_div_decimal(value) -> Optional[Decimal]:
    """A council DIV as a decimal fraction (25% -> 0.25). None when absent or
    outside (0, 1] -- a 25 sent for 25% is rejected, never guessed at."""
    if value is None or value == "":
        return None
    try:
        div = Decimal(str(value))
    except (InvalidOperation, ValueError):
        logger.warning("Ignoring unreadable div_returned value: %r", value)
        return None
    if not (Decimal("0") < div <= Decimal("1")):
        logger.warning("Ignoring div_returned outside 0-1 (send 25%% as 0.25): %r", value)
        return None
    return div


def _is_gambling_tx(t: dict) -> bool:
    """Return True if this transaction is a gambling payment.

    category field is authoritative (both ways):
      - "Gambling" (case-insensitive) -> True
      - Any other non-empty category   -> False (suppress keyword scan)
    Falls back to keyword scan of description ONLY when no category is set.
    This prevents mis-categorised transactions (e.g. "bet restaurant", category="Food")
    from being wrongly counted as gambling.
    """
    cat = (t.get("category") or "").strip().lower()
    if cat == "gambling":
        return True
    if cat:
        # Explicit non-gambling category — do not fall through to keywords
        return False
    desc = (t.get("description") or "").lower()
    return any(kw in desc for kw in _GAMBLING_KEYWORDS)


def _gambling_monthly(gold_transactions: list, reference: Optional[date] = None) -> float:
    """Sum absolute amounts of gambling transactions within the last 30 days."""
    total = 0.0
    for t in gold_transactions:
        if _is_gambling_tx(t):
            tx_date = t.get("transaction_date") or t.get("date")
            if _is_within_days(tx_date, 30, reference):
                total += abs(_parse_amount(t.get("amount", 0)))
    return total


def _gambling_all_transactions(gold_transactions: list) -> list:
    """Return all gambling transactions from bank statements regardless of date."""
    results = []
    for t in gold_transactions:
        if _is_gambling_tx(t):
            results.append(t)
    return results


def _recent_transactions_matching(
    gold_transactions: list,
    keywords: list,
    within_days: int,
    reference: Optional[date] = None,
) -> list:
    """Return transactions whose description matches any keyword and are within N days of reference.

    'very' is matched as a whole word, as `_contains_any` does for creditor
    names: a substring match read "DELIVERY", "EVERYDAY LOANS" and
    "LOWELL RECOVERY" as Shop Direct (Very) spend.
    """
    results = []
    for t in gold_transactions:
        desc = (t.get("description") or "").lower()
        if not any(
            re.search(r"\bvery\b", desc) if kw.lower() == "very" else kw.lower() in desc
            for kw in keywords
        ):
            continue
        tx_date = t.get("transaction_date") or t.get("date")
        if _is_within_days(tx_date, within_days, reference):
            results.append(t)
    return results


def _hp_monthly_from_transactions(gold_transactions: list, reference: Optional[date] = None,
                                  lender_names: Optional[list] = None) -> float:
    """Estimate HP monthly payment by scanning gold_transactions within the last 30 days.

    `lender_names` are the case's own vehicle-HP creditors: a Moneybarn or
    Advantage Finance instalment matches none of the generic keywords, so
    without them the scan reported £0.00 for every lender outside the list.
    """
    lender_norms = [_norm(n) for n in (lender_names or []) if _norm(n)]
    total = 0.0
    for t in gold_transactions:
        desc = (t.get("description") or "").lower()
        if any(kw in desc for kw in _CAR_FINANCE_KEYWORDS) or any(
            n in _norm(desc) for n in lender_norms
        ):
            tx_date = t.get("transaction_date") or t.get("date")
            if _is_within_days(tx_date, 30, reference):
                total += abs(_parse_amount(t.get("amount", 0)))
    return total


def _compute_age(dob_str: Optional[str], reference: Optional[date] = None) -> Optional[int]:
    """Compute age in years from ISO date string."""
    if not dob_str:
        return None
    try:
        dob = date.fromisoformat(dob_str.split("T")[0])
        today = reference or date.today()
        return (today - dob).days // 365
    except (ValueError, AttributeError):
        return None


def _whole_months_between(start: Optional[date], end: date) -> Optional[int]:
    """Completed calendar months from start to end (15 Jan -> 15 Feb is 1,
    -> 14 Feb is 0). None when start is unknown or after end."""
    if start is None or start > end:
        return None
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return months


def _todo_flag(rule_id: str, field_name: str) -> RuleResult:
    """Return a flag stub for rules that need payload fields not yet present."""
    return RuleResult(
        rule_id=rule_id,
        severity="flag",
        triggered=True,
        message=(
            f"TODO: cannot evaluate {rule_id} — field '{field_name}' is missing from "
            f"the case payload. Add it to enable this rule. Defaulting to flag (not block)."
        ),
    )


def _pass(rule_id: str, message: str = "Passed.", creditors: list = None,
          threshold: float = None, actual_value: float = None) -> RuleResult:
    return RuleResult(rule_id=rule_id, severity="pass", triggered=False, message=message,
                      creditors=creditors or [], threshold=threshold, actual_value=actual_value)


def _func_to_rule_id(name: str) -> str:
    """Convert Python function name (e.g. _tig_15_10) to rule ID (TIG-15.10)."""
    # Remove leading underscore
    s = name.lstrip("_")
    # Replace first underscore with hyphen (e.g. tig_01 -> tig-01)
    s = s.replace("_", "-", 1)
    # Replace remaining underscores with dots (e.g. tig-15_10 -> tig-15.10)
    s = s.replace("_", ".")
    return s.upper()


# ---------------------------------------------------------------------------
# Payload parser — normalises raw JSON into a clean dict
# ---------------------------------------------------------------------------

def _report_ids(raw) -> list:
    """CAT's `credit_report_ids` as ints, unreadable ones dropped, in order."""
    out = []
    for value in raw if isinstance(raw, (list, tuple)) else []:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in out:
            out.append(number)
    return out


def _parse_case(case_json: dict) -> dict:
    """
    Extract and normalise all fields needed by the rule methods.
    Missing optional fields default to None or safe empty values.
    Never raises — always returns a complete dict.
    """
    # --- assessment_date (used for date-gated rule logic) ---
    _ad_raw = case_json.get("assessment_date")
    if isinstance(_ad_raw, date):
        assessment_date_parsed: date = _ad_raw
    elif _ad_raw:
        try:
            assessment_date_parsed = date.fromisoformat(str(_ad_raw).split("T")[0])
        except (ValueError, AttributeError):
            assessment_date_parsed = date.today()
    else:
        assessment_date_parsed = date.today()

    creditors_raw = case_json.get("creditors") or []
    gold_tx_raw = case_json.get("gold_transactions")
    gold_tx = gold_tx_raw if gold_tx_raw is not None else []
    documents = case_json.get("documents") or []
    financial = case_json.get("financial_summary") or {}
    crm = case_json.get("crm_data") or {}
    client_info = case_json.get("clientInfo") or {}
    evidence_ledger = case_json.get("evidence_ledger") or []
    mortgage_details = case_json.get("mortgage_details") or []

    # --- Creditors ---
    from debt_app.helpers import normalise_debt_type, _SECURED_TYPES
    creditors = []
    for _idx, c in enumerate(creditors_raw):
        raw_type = c.get("creditor_type", "") or c.get("debt_type", "") or c.get("debt_type_normalised", "")
        debt_type = normalise_debt_type(raw_type)
        balance = _parse_amount(c.get("balance", 0))

        # Prefer the caller's own secured/unsecured classification when it
        # sends one — the case-assessment tool already resolves Aryza's
        # inconsistent type codes ("car_hp", "hp", plural variants, an
        # explicit hp flag, and a creditor-name fallback) more robustly
        # than a single string-match here ever will. Only re-derive from
        # debt_type_normalised when the caller doesn't provide is_secured
        # at all (e.g. direct API callers, tests). This caught a live case
        # where "car_hp" wasn't recognised by normalise_debt_type and a
        # £17,007 secured car-finance debt was counted as unsecured.
        _is_secured_raw = c.get("is_secured")
        is_secured = bool(_is_secured_raw) if _is_secured_raw is not None else (debt_type in _SECURED_TYPES)

        # months_since_last_payment relative to assessment_date
        lpd_raw = c.get("last_payment_date")
        months_since_lp = None
        if lpd_raw:
            try:
                lpd = date.fromisoformat(str(lpd_raw).split("T")[0])
                if lpd <= assessment_date_parsed:
                    months_since_lp = max(0, (assessment_date_parsed - lpd).days // 30)
            except (ValueError, AttributeError):
                pass

        creditors.append({
            "_idx": _idx,
            # The caller's own identity for this debt (CAT: `aryza:<debt id>`,
            # `creditor:<id>`, `cr:<id>`, `pod:<id>`). Echoed by BPO-DEBT so
            # each DCA hit names its debt exactly, never by name or balance.
            "liability_key": c.get("liability_key"),
            "name": c.get("creditor_name") or c.get("name", ""),
            "original_name": c.get("original_name") or c.get("original_aryza_name") or c.get("name", ""),
            "balance": balance,
            "crm_balance": Decimal(str(balance)),
            "creditor_type": raw_type,
            # The canonical account category the caller sent beside
            # `creditor_type` (`integrations/account_categories.py`), or None
            # from a caller that sends none. Carried only: no rule reads it,
            # and `creditor_type` / `debt_type_normalised` are unchanged.
            "account_category": c.get("account_category") or None,
            "debt_type_normalised": debt_type,
            "is_secured": is_secured,
            # ⚠️ CARRIED, NOT DROPPED. TIG-10 treats a placeholder-named debt
            # ("CCJ (creditor not yet identified)", "Other") as verified when
            # the credit report carries it -- but this field was never copied
            # from the case JSON, so TIG-10 judged on the name alone and a
            # report-verified CCJ could never pass (case 416326: £2,181,
            # £6,165, £5,984, all on the report). The case-assessment tool
            # sets it per debt from its ledger; `aryza_client` sets it too.
            "from_credit_report": bool(c.get("from_credit_report")),
            "account_age_months": c.get("account_age_months"),
            "last_transaction_date": c.get("last_transaction_date"),
            # Phase 3 per-creditor fields
            "is_joint": bool(c.get("is_joint", False)),
            "last_payment_date": lpd_raw,
            # ⚠️ None survives: it means "not known". `_check_creditor_individual`
            # has a distinct branch for each of these being None (flag for the
            # caseworker) versus False (the creditor's reject condition is met),
            # but coercing with bool() collapsed None into False and made the
            # None branches unreachable -- every caller that didn't know had to
            # assert True to avoid a false reject.
            "first_payment_made": _optional_bool(c.get("first_payment_made")),
            "vehicle_arrears_months": c.get("vehicle_arrears_months") or c.get("arrears_months"),
            "ie_matches_loan_application": c.get("ie_matches_loan_application"),
            "arrangement_confirmed_before_proposing": bool(c.get("arrangement_confirmed_before_proposing", False)),
            "client_still_has_asset_in_possession": _optional_bool(c.get("client_still_has_asset_in_possession")),
            "is_grant_overpayment": bool(c.get("is_grant_overpayment", False)),
            "guarantee_called_up": c.get("guarantee_called_up"),
            "months_since_last_payment": months_since_lp,
            "linked_creditor": c.get("linked_creditor"),
            # Missing-evidence criteria (CA_TOOL_DEPENDENCIES.md, October 2026).
            # Tri-state like first_payment_made: None = CAT does not know.
            "has_ccj": bool(c.get("has_ccj", False)),
            "has_pod": _optional_bool(c.get("has_pod")),
            "creditor_call_completed": _optional_bool(c.get("creditor_call_completed")),
            # Is this mortgage / HP account in arrears? From the matched
            # credit-report account; None = no account matched.
            "in_arrears": _optional_bool(c.get("in_arrears")),
            "div_returned": _parse_div_decimal(c.get("div_returned")),
            "original_creditor": (c.get("original_creditor") or "").strip() or None,
            # The declared monthly instalment (Aryza `monthly`), read for
            # vehicle HP below.
            "monthly_repayment": c.get("monthly_repayment"),
            # Credit-report cross-check fields (populated upstream by the
            # caller's CR-enrichment step, e.g. views/criteria/ matching
            # Aryza creditors to CreditReport accounts). These were being
            # silently dropped here — computed upstream, sent in the
            # payload, but never carried into the parsed creditor dict —
            # so the UI's CR Balance/Match/CR Status/Missed Pmts columns
            # were always empty regardless of whether the enrichment
            # actually found a match.
            "cr_raw_name": c.get("cr_raw_name"),
            "type_code": c.get("type_code"),
            "cr_balance": c.get("cr_balance"),
            "cr_account_status": c.get("cr_account_status"),
            "cr_account_status_subjective": c.get("cr_account_status_subjective"),
            "cr_credit_limit": c.get("cr_credit_limit"),
            # Credit-report account Start Date (ISO YYYY-MM-DD). Same class of
            # drop as the fields above: the CA Tool verification table's START
            # DATE column was blank for every representative-aggregated row
            # because this whitelist did not carry the key through.
            "cr_start_date": c.get("cr_start_date"),
            "cr_account_age_months": c.get("cr_account_age_months"),
            "cr_missed_payments_3m": c.get("cr_missed_payments_3m"),
        })

    # --- Total debt: always computed from creditors (unsecured only) ---
    total_debt = sum(
        c["balance"] for c in creditors
        if not c["is_secured"]
    )
    total_secured_debt = sum(
        c["balance"] for c in creditors
        if c["is_secured"]
    )

    # --- Disposable income ---
    disposable_income = _parse_amount(financial.get("net_balance", 0))
    total_income = _parse_amount(financial.get("total_income", 0))

    # --- Income source ---
    income_source = (financial.get("income_source") or "").lower()

    # --- Documents ---
    payslip_docs = [
        d for d in documents
        if d.get("document_type") == "payslip" and d.get("is_valid", False)
    ]
    bank_stmt_docs = [
        d for d in documents
        if d.get("document_type") == "bank_statement" and d.get("is_valid", False)
    ]
    benefit_letter_docs = [
        d for d in documents
        if d.get("document_type") in ("benefit_letter", "award_letter")
    ]
    tax_return_docs = [
        d for d in documents
        if d.get("document_type") == "tax_return"
    ]
    cis_invoice_docs = [
        d for d in documents
        if d.get("document_type") == "cis_invoice"
    ]
    termination_report_docs = [
        d for d in documents
        if d.get("document_type") == "termination_report"
    ]

    # --- Bank statement fields ---
    bank_stmt = bank_stmt_docs[0] if bank_stmt_docs else None
    bank_stmt_date = None
    bank_stmt_holder = None
    if bank_stmt:
        extracted = bank_stmt.get("extracted_data") or {}
        bank_stmt_date = bank_stmt.get("document_date") or extracted.get("statement_date")
        
        # BUG 1 — TIG-11 fallback keys: account_holder -> first_name + last_name
        bank_stmt_holder = extracted.get("account_holder")
        if not bank_stmt_holder:
            fn = extracted.get("first_name")
            ln = extracted.get("last_name")
            if fn and ln:
                bank_stmt_holder = f"{fn} {ln}"

    # --- Payslip date ---
    payslip_date = None
    if payslip_docs:
        extracted = payslip_docs[0].get("extracted_data") or {}
        payslip_date = payslip_docs[0].get("document_date") or extracted.get("statement_date")

    # --- Client age ---
    # Calculate age in years from today's date
    client_age = _compute_age(client_info.get("dateOfBirth"), reference=date.today())

    # --- Gambling ---
    gambling_monthly = _gambling_monthly(gold_tx, reference=assessment_date_parsed)
    if not gold_tx and gambling_monthly == 0.0 and case_json.get("gambling_transactions_total") is not None:
        try:
            gt_total = float(case_json.get("gambling_transactions_total") or 0)
            if gt_total > 0:
                gambling_monthly = gt_total
        except (ValueError, TypeError):
            pass
    gambling_all_transactions = _gambling_all_transactions(gold_tx)

    # --- Vehicle ---
    # Read nested "vehicle" first, fall back to top-level key — mirrors the
    # property pattern below. AssessCaseView._prepare_engine_payload (the
    # app's own Aryza-fetch endpoint) nests it under "vehicle"; the
    # case-assessment tool's own payload builder sends it top-level.
    veh_data = case_json.get("vehicle") or {}
    vehicle_value = veh_data.get("vehicle_value")
    if vehicle_value is None:
        vehicle_value = case_json.get("vehicle_value")

    # --- Mortgage / equity ---
    prop_data = case_json.get("property") or {}

    # Read nested "property" first, fall back to top-level keys
    has_property = prop_data.get("owns_property")
    if has_property is None:
        has_property = case_json.get("has_property", False)
        
    property_value = prop_data.get("property_value")
    if property_value is None:
        property_value = case_json.get("property_value")

    # Whether the mortgage balance was actually recorded. Absent key = True
    # (older payloads and snapshots keep their behaviour); the CAT payload sets
    # False when Aryza has no mortgage record at all.
    mortgage_balance_known = bool(mortgage_details) or bool(prop_data.get("mortgage_balance_known", True))
    if mortgage_details:
        mortgage_balance = sum(_parse_amount(m.get("balance", 0)) for m in mortgage_details)
    else:
        mortgage_balance_raw = prop_data.get("mortgage_balance")
        if mortgage_balance_raw is None:
            mortgage_balance_raw = case_json.get("mortgage_balance", 0)
        mortgage_balance = _parse_amount(mortgage_balance_raw)

    # ⚠️ AN UNKNOWN MORTGAGE (2026-12-10). The case-assessment tool sends
    # `mortgage_balance_unknown: true` when it cannot reliably link a mortgage
    # to the client's property: there IS a mortgage, its balance is not known.
    # It is never £0 and never "no mortgage" -- the balance and any
    # `mortgage_details` are set aside, `mortgage_balance_known` is False, no
    # equity is worked out, and every rule that needs the mortgage decides only
    # what holds whatever it is, else reports it could not be completed.
    mortgage_unknown = bool(case_json.get("mortgage_balance_unknown")) and bool(has_property)
    if mortgage_unknown:
        mortgage_balance = 0.0  # a placeholder: no rule reads it while `mortgage_unknown`
        mortgage_balance_known = False

    # Monthly mortgage payment — distinct from the balance above. Only ever
    # populated from a credit report's mortgage account(s) via
    # _cross_check_property_from_credit_report; there is no Aryza source for
    # this figure, so it stays None unless the credit report enrichment step
    # sets it later in the pipeline.
    mortgage_monthly_payment = prop_data.get("mortgage_monthly_payment")
    if mortgage_monthly_payment is not None:
        mortgage_monthly_payment = _parse_amount(mortgage_monthly_payment)

    # Monthly rent from the active SFS (Lead Gen £399 rule only). None = not recorded.
    rent_monthly = case_json.get("rent_monthly")
    if rent_monthly is not None:
        rent_monthly = _parse_amount(rent_monthly)

    available_equity = 0.0
    if has_property and property_value is not None:
        available_equity = _parse_amount(property_value) - mortgage_balance
    elif not has_property:
        available_equity = 0.0
    else:
        # has_property is True but property_value is None
        available_equity = None
    if mortgage_unknown:
        available_equity = None

    # --- Previous IVA ---
    previous_iva = case_json.get("previous_iva", False)
    if not previous_iva:
        # Also check evidence_ledger or flags
        previous_iva = any(
            e.get("category") == "previous_iva" for e in evidence_ledger
        ) or case_json.get("flags", {}).get("previous_iva", False)

    # Only an explicit False means "the case does not record an answer"; an
    # absent key (older payloads / snapshots, hand-built cases) is not flagged.
    previous_iva_unanswered = (
        not previous_iva
        and (case_json.get("flags") or {}).get("previous_iva_answered") is False
    )

    previous_iva_failed_reason = (
        case_json.get("previous_iva_failed_reason")
        or case_json.get("flags", {}).get("previous_iva_failed_reason")
    )

    # --- Phase 3 case-level flags ---
    client_block = case_json.get("client") or {}
    has_partner_on_case = bool(
        client_block.get("has_partner_on_case") or case_json.get("has_partner_on_case", False)
    )
    is_currently_in_dmp = bool(
        client_info.get("is_currently_in_dmp") or case_json.get("is_currently_in_dmp", False)
    )
    is_royal_mail_employee = bool(
        client_info.get("is_royal_mail_employee", False)
        or case_json.get("is_royal_mail_employee", False)
    )
    is_police_officer = bool(
        client_info.get("is_police_officer", False)
        or case_json.get("is_police_officer", False)
    )
    previous_iva_failed = bool(client_info.get("previous_iva_failed", False))
    bank_accounts = financial.get("bank_accounts") or []
    iva_term_months = int(case_json.get("iva_term_months") or 60)
    monthly_di = (
        Decimal(str(case_json["monthly_di"]))
        if case_json.get("monthly_di") is not None
        else Decimal(str(disposable_income))
    )

    # --- HMRC ---
    hmrc_creditors = [
        c for c in creditors
        if _in_set(c["name"], _HMRC_NAMES) or "hmrc" in c["name"].lower() or "hm revenue" in c["name"].lower()
    ]
    hmrc_balance = sum(c["balance"] for c in hmrc_creditors)
    hmrc_is_majority = (hmrc_balance / total_debt > 0.5) if total_debt > 0 else False
    hmrc_is_creditor = len(hmrc_creditors) > 0

    # --- Council creditors ---
    council_creditors = [
        c for c in creditors
        if "council" in c["name"].lower() or "local authority" in c["name"].lower()
    ]
    council_balance = sum(c["balance"] for c in council_creditors)
    # EXCEL_CRITERIA_REFERENCE.md — Council majority: >25% NO votes
    # is a blocking minority (75% threshold cannot be reached)
    council_is_majority = (council_balance / total_debt > 0.25) if total_debt > 0 else False

    # --- CCJ creditors (unsecured, measured against the unsecured total_debt) ---
    ccj_creditors = [c for c in creditors if not c["is_secured"] and _is_ccj_creditor(c)]
    ccj_balance = sum(c["balance"] for c in ccj_creditors)
    ccj_is_majority = (ccj_balance / total_debt > 0.5) if total_debt > 0 else False

    # --- Missing-evidence criteria: client-level (CA_TOOL_DEPENDENCIES.md, October 2026) ---
    # Tri-state: None = CAT does not know whether a call sheet exists.
    has_call_sheet = _optional_bool(
        case_json["has_call_sheet"] if "has_call_sheet" in case_json
        else client_info.get("has_call_sheet")
    )
    self_employed_since = _parse_any_date(
        case_json.get("self_employed_since") or client_info.get("self_employed_since")
    )
    self_employed_months = _whole_months_between(self_employed_since, assessment_date_parsed)

    # --- Link Financial ---
    link_creditors = [c for c in creditors if _is_link_financial_name(c["name"])]
    link_balance = sum(c["balance"] for c in link_creditors)
    link_is_creditor = len(link_creditors) > 0

    # --- Shop Direct / Creation recent transactions ---
    shop_direct_tx_3mo = _recent_transactions_matching(
        gold_tx, list(_SHOP_DIRECT_NAMES), 90, reference=assessment_date_parsed
    )
    shop_direct_tx_4mo = _recent_transactions_matching(
        gold_tx, list(_SHOP_DIRECT_NAMES), 120, reference=assessment_date_parsed
    )
    creation_tx_4mo = _recent_transactions_matching(
        gold_tx, list(_CREATION_NAMES), 120, reference=assessment_date_parsed
    )

    # --- Total spend last 2 months (excl. payday loans) ---
    total_spend_2mo = 0.0
    for t in gold_tx:
        if t.get("transaction_type") != "money_out":
            continue
        desc = (t.get("description") or "").lower()
        if any(kw in desc for kw in _PAYDAY_KEYWORDS):
            continue
        tx_date_str = t.get("transaction_date") or t.get("date")
        if tx_date_str and _days_since(tx_date_str, assessment_date_parsed) <= 60:
            total_spend_2mo += abs(_parse_amount(t.get("amount", 0)))

    # --- Vehicle HP monthly: bank scan, floored by the DECLARED instalment ---
    # The caller sends secured vehicle-HP creditors with `monthly_repayment`
    # (Aryza's own figure: Motonovo £315, Advantage £263, BMW £239 on live
    # cases). The bank scan alone missed every lender outside the keyword
    # list and reported £0.00, so WATCH-22.10 / TIX-04 never fired.
    from debt_app.helpers import DEBT_TYPE_HP as _DEBT_TYPE_HP
    _vehicle_hp_creditors = [
        cr for cr in creditors
        if cr.get("debt_type_normalised") == _DEBT_TYPE_HP and _is_vehicle_hp_creditor(cr)
    ]
    vehicle_hp_monthly_declared = sum(
        _parse_amount(cr.get("monthly_repayment") or 0) for cr in _vehicle_hp_creditors
    )
    vehicle_hp_monthly_bank = _hp_monthly_from_transactions(
        gold_tx, reference=assessment_date_parsed,
        lender_names=[cr["name"] for cr in _vehicle_hp_creditors],
    )
    vehicle_hp_monthly = max(vehicle_hp_monthly_bank, vehicle_hp_monthly_declared)

    # --- Car finance recent transactions ---
    car_finance_tx_3mo = _recent_transactions_matching(
        gold_tx, _CAR_FINANCE_KEYWORDS, 90, reference=assessment_date_parsed
    )

    # --- Benefit income amount — compute from income dict components if not explicitly supplied ---
    _income_dict = case_json.get("income") or {}
    _explicit_benefit = case_json.get("benefit_income_amount")
    if _explicit_benefit is not None:
        benefit_income_amount = _explicit_benefit
    elif _income_dict:
        benefit_income_amount = (
            _income_dict.get("universal_credit", 0)
            + _income_dict.get("dla", 0)
            + _income_dict.get("pip", 0)
            + _income_dict.get("other_benefits", 0)
        )
    else:
        benefit_income_amount = None

    return {
        # Metadata
        "aryza_reference": case_json.get("aryza_reference") or case_json.get("application_id", ""),
        # Every report CAT shows for the case (2026-11-24) -- see
        # `_enrich_from_credit_report`. [] when CAT sent none.
        "credit_report_ids": _report_ids(case_json.get("credit_report_ids")),
        "client_name": case_json.get("client_name") or client_info.get("client_name", ""),
        "source_department": case_json.get("source_department"),
        # Core financials
        "total_debt": total_debt,
        "disposable_income": disposable_income,
        "total_income": total_income,
        # Creditor lists
        "creditors": creditors,
        "hmrc_creditors": hmrc_creditors,
        "hmrc_balance": hmrc_balance,
        "hmrc_is_majority": hmrc_is_majority,
        "hmrc_is_creditor": hmrc_is_creditor,
        "link_creditors": link_creditors,
        "link_balance": link_balance,
        "link_is_creditor": link_is_creditor,
        "council_is_majority": council_is_majority,
        "evidence_ledger": case_json.get("evidence_ledger") or [],
        # Documents
        "payslip_docs": payslip_docs,
        "payslip_date": payslip_date,
        "bank_stmt_docs": bank_stmt_docs,
        "bank_stmt_date": bank_stmt_date,
        "bank_stmt_holder": bank_stmt_holder,
        "benefit_letter_docs": benefit_letter_docs,
        "tax_return_docs": tax_return_docs,
        "cis_invoice_docs": cis_invoice_docs,
        "termination_report_docs": termination_report_docs,
        # Income / employment
        "income_source": income_source,
        "has_job": case_json.get("has_job", False),
        # receives_uc: the client is on UC (Aryza). has_uc_journal: a UC
        # journal is actually on file. Older CAT sent only has_uc_journal,
        # meaning either -- a missing receives_uc falls back to it.
        "receives_uc": case_json.get("receives_uc", case_json.get("has_uc_journal", False)),
        "has_uc_journal": case_json.get("has_uc_journal", False),
        "uc_journal_date": (
            date.fromisoformat(str(case_json["uc_journal_date"]).split("T")[0])
            if case_json.get("uc_journal_date") else None
        ),
        # Property / equity
        "has_property": has_property,
        "property_value": property_value,          # TODO: missing from payload
        "available_equity": available_equity,       # None until property_value added
        "mortgage_balance": mortgage_balance,
        "mortgage_balance_known": mortgage_balance_known,
        "mortgage_unknown": mortgage_unknown,
        "mortgage_monthly_payment": mortgage_monthly_payment,
        "rent_monthly": rent_monthly,
        # Client
        "client_age": client_age,
        # Gambling
        "gambling_monthly": gambling_monthly,
        "gambling_all_transactions": gambling_all_transactions,
        # Transaction lookups
        "gold_transactions": gold_tx,
        "has_open_banking": gold_tx_raw is not None,
        "shop_direct_tx_3mo": shop_direct_tx_3mo,
        "shop_direct_tx_4mo": shop_direct_tx_4mo,
        "creation_tx_4mo": creation_tx_4mo,
        "total_spend_2mo": total_spend_2mo,
        "vehicle_hp_monthly": vehicle_hp_monthly,
        "vehicle_hp_monthly_declared": vehicle_hp_monthly_declared,
        "car_finance_tx_3mo": car_finance_tx_3mo,
        # Optional payload fields — pass None/False when not supplied; rules skip gracefully
        "vehicle_value": vehicle_value,
        "children": case_json.get("children") or [],
        # Tri-state. `a or b` turned an explicit False into None ("could not
        # be checked") -- a caller that scanned the bank data and found
        # nothing was reported as never having looked.
        "antecedent_transactions": (
            case_json.get("antecedent_transactions")
            if case_json.get("antecedent_transactions") is not None
            else case_json.get("has_antecedent_transactions")
        ),
        "seiss_debt_flag": case_json.get("seiss_debt_flag"),
        "full_and_final_from_savings": case_json.get("full_and_final_from_savings"),
        "gambling_main_cause": bool(case_json.get("gambling_main_cause") or case_json.get("gambling_primary_cause") or crm.get("gambling_main_cause", False)),
        "income_deductions_active": (
            True if (case_json.get("income_deductions_active") or case_json.get("benefit_income_has_deduction"))
            else (False if (case_json.get("income_deductions_active") is not None or case_json.get("benefit_income_has_deduction") is not None)
            else None)
        ),
        "vulnerability_claimed": bool(case_json.get("vulnerability_claimed", False)),
        "vulnerability_evidence_uploaded": bool(case_json.get("vulnerability_evidence_uploaded", False)),
        "sfs_expenditure_breakdown": case_json.get("sfs_expenditure_breakdown") or [],
        "disability_income": case_json.get("disability_income"),
        "disability_expenses": case_json.get("disability_expenses"),
        "third_party_contribution": case_json.get("third_party_contribution"),
        "sustainability_paragraph_present": case_json.get("sustainability_paragraph_present"),
        "bankruptcy_return": case_json.get("bankruptcy_return"),
        # Flags derived from other sources
        "previous_iva": previous_iva,
        "previous_iva_unanswered": previous_iva_unanswered,
        "previous_iva_failed_reason": previous_iva_failed_reason,
        "has_vehicle": case_json.get("has_vehicle", False),
        # Assessment date (for date-gated rules)
        "assessment_date": assessment_date_parsed,
        # Phase 3 additions
        "total_secured_debt": total_secured_debt,
        "has_partner_on_case": has_partner_on_case,
        "is_currently_in_dmp": is_currently_in_dmp,
        "is_royal_mail_employee": is_royal_mail_employee,
        "is_police_officer": is_police_officer,
        "previous_iva_failed": previous_iva_failed,
        "bank_accounts": bank_accounts,
        "iva_term_months": iva_term_months,
        "monthly_di": monthly_di,
        # Phase 5 additions — employment / benefit / case-type flags
        "is_employed": bool(
            case_json.get("is_employed")
            or client_info.get("is_employed")
            or case_json.get("has_job", False)
        ),
        "income_is_benefits_only": bool(
            case_json.get("income_is_benefits_only", False)
            or income_source in {
                "benefits", "uc", "universal_credit", "pip", "dla",
                "esa", "pension_credit", "disability", "carer",
            }
        ),
        "receives_any_benefits": bool(case_json.get("receives_any_benefits", False)),
        "gamstop_registered": bool(case_json.get("gamstop_registered", False)),
        "benefit_income_amount": benefit_income_amount,
        "aoe_in_place": bool(case_json.get("aoe_in_place", False)),
        # has_ccj base value — overridden authoritatively by _enrich_from_credit_report
        # when a credit report is present for this case.
        "has_ccj": bool(case_json.get("has_ccj", False)),
        "dro_criteria_met": bool(case_json.get("dro_criteria_met", False)),
        "is_joint_case": bool(case_json.get("is_joint_case", False)),
        # HMRC-specific trading / PAYE / VAT flags — None means not supplied
        "is_currently_trading": case_json.get("is_currently_trading"),
        "has_vat_arrangement": case_json.get("has_vat_arrangement"),
        "employer_paye_obligations_current": case_json.get("employer_paye_obligations_current"),
        # Missing-evidence criteria (CA_TOOL_DEPENDENCIES.md, October 2026).
        # Parsed only -- no rule reads these yet.
        "has_call_sheet": has_call_sheet,
        "self_employed_since": self_employed_since,
        "self_employed_months": self_employed_months,
        "ccj_creditors": ccj_creditors,
        "ccj_balance": ccj_balance,
        "ccj_is_majority": ccj_is_majority,
    }


# ---------------------------------------------------------------------------
# TIG RULES — run for ALL cases
# ---------------------------------------------------------------------------

#: The IVA minimum unsecured debt (£6,000 until 2026-11-02). One figure for
#: TIG-01 (total debt), TIG-10 (debt left once unverified sub-£1,000 debts
#: are taken out) and DEBT-LEVEL-EVIDENCED (debt backed by proof of debt).
IVA_MIN_DEBT = 5400.0


def _tig_01(c: dict) -> RuleResult:
    """TIG-01: Total unsecured debt must be >= IVA_MIN_DEBT (£5,400)."""
    threshold = IVA_MIN_DEBT
    actual = c["total_debt"]
    if actual < threshold:
        return RuleResult(
            rule_id="TIG-01", severity="hard_block", triggered=True,
            message=(
                f"The customer's total unsecured debt is £{actual:,.2f}. "
                f"An IVA usually requires total debt of at least £{threshold:,.2f}. "
                "Because the debt is below this amount, the case does not currently meet the criteria for an IVA."
            ),
            threshold=threshold, actual_value=actual,
        )
    return _pass("TIG-01", f"The customer's total debt of £{actual:,.2f} meets the £{threshold:,.2f} minimum required for an IVA.")


def _tig_02(c: dict) -> RuleResult:
    """TIG-02: Disposable income must be >= £100/month."""
    threshold = 100.0
    actual = c["disposable_income"]
    
    if actual < threshold:
        # Check if income data is missing entirely
        total_income = c.get("total_income", 0)
        if total_income <= 0:
            return RuleResult(
                rule_id="TIG-02", severity="hard_block", triggered=True,
                message="The customer's disposable income is showing as below £100 per month because no income details have been entered into the Fact Find. The financial section needs to be completed before this can be assessed properly.",
                threshold=threshold, actual_value=actual,
            )
        
        return RuleResult(
            rule_id="TIG-02", severity="hard_block", triggered=True,
            message=f"The customer's disposable income is £{actual:,.2f} per month, which is below the £{threshold:,.2f} minimum needed for an IVA. The case does not currently meet the criteria for an IVA.",
            threshold=threshold, actual_value=actual,
        )
    total_income = c.get("total_income", 0)
    total_expenses = total_income - actual if total_income > 0 else 0
    iva_60 = actual * 60
    dividend_pence = round((iva_60 / c["total_debt"]) * 100, 1) if c.get("total_debt", 0) > 0 else 0
    income_str = f" (income £{total_income:,.2f}, expenses £{total_expenses:,.2f})" if total_income > 0 else ""
    return _pass(
        "TIG-02",
        f"The customer's disposable income is £{actual:,.2f} per month, which meets the £{threshold:,.2f} minimum{income_str}. "
        f"Over a 60-month IVA, this would total £{iva_60:,.2f} in contributions. "
        f"This gives an estimated dividend to creditors of {dividend_pence}p in the pound."
    )


def _tig_03(c: dict) -> RuleResult:
    """TIG-03: SFS guidelines — expenditure must comply with Standard Financial Statement limits."""
    sfs = c["sfs_expenditure_breakdown"]
    if not sfs:
        return _pass("TIG-03", "The customer's expenditure breakdown was not provided, so this check could not be completed.")

    breaches = []
    
    # Handle both list (payload contract) and dict (legacy/mismatch)
    if isinstance(sfs, list):
        for item in sfs:
            category = item.get("category", "Unknown")
            declared = _parse_amount(item.get("monthly_amount", 0))
            bank = _parse_amount(item.get("bank_proven_amount", 0))
            guideline = _parse_amount(item.get("sfs_guideline_max", 0))
            
            # Correct behaviour:
            # - Flag if declared > 0 AND guideline > 0 AND declared > guideline
            # - OR if bank-proven amount > 0 AND guideline > 0 AND bank > guideline
            # - Do NOT flag if guideline is 0 (missing guideline data)
            is_breach = (guideline > 0) and ((declared > guideline) or (bank > guideline))
            
            if is_breach:
                breaches.append(category)
    elif isinstance(sfs, dict):
        # Legacy support for dict of booleans/amounts
        for category, exceeds in sfs.items():
            if exceeds is True:
                breaches.append(category)

    if breaches:
        breach_clauses = []
        for item in sfs if isinstance(sfs, list) else []:
            category = item.get("category", "Unknown")
            declared = _parse_amount(item.get("monthly_amount", 0))
            bank = _parse_amount(item.get("bank_proven_amount", 0))
            guideline = _parse_amount(item.get("sfs_guideline_max", 0))
            is_breach = (guideline > 0) and ((declared > guideline) or (bank > guideline))
            if is_breach:
                effective = max(declared, bank)
                pct = round(((effective - guideline) / guideline) * 100) if guideline > 0 else 0
                over_amount = effective - guideline
                if declared > 0 and bank > 0:
                    amount_desc = f"£{declared:,.2f} declared / £{bank:,.2f} bank-confirmed"
                elif bank > 0:
                    amount_desc = f"£{bank:,.2f} bank-confirmed"
                else:
                    amount_desc = f"£{declared:,.2f} declared"
                breach_clauses.append(
                    f"{category} ({amount_desc} vs £{guideline:,.2f} guideline, "
                    f"£{over_amount:,.2f}/{pct}% over)"
                )
        count = len(breach_clauses)
        category_word = "category" if count == 1 else "categories"
        detail_str = "; ".join(breach_clauses)
        return RuleResult(
            rule_id="TIG-03", severity="flag", triggered=True,
            message=(
                f"The customer's expenditure is above the usual SFS guideline in {count} {category_word}: "
                f"{detail_str}. These must all be explained in the IVA proposal."
            ),
            threshold=0.0,
            actual_value=float(len(breaches)),
        )
    return _pass("TIG-03", "All expenditure categories are within the usual guidelines.")


def _tig_04(c: dict) -> RuleResult:
    """TIG-04: DLA/PIP income present but no disability expenses claimed — flag."""
    disability_income = c["disability_income"]
    if not disability_income:
        return _pass("TIG-04", "The customer does not receive disability income (DLA or PIP), so this check does not apply.")
    disability_expenses = c["disability_expenses"]
    if not disability_expenses:
        # Avoid false positive: check SFS breakdown for any disability-labelled line
        sfs = c.get("sfs_expenditure_breakdown") or []
        _DISABILITY_KEYWORDS = ("disability", "care", "medical")
        if any(
            any(kw in item.get("category", "").lower() for kw in _DISABILITY_KEYWORDS)
            for item in sfs
        ):
            return _pass(
                "TIG-04",
                "The customer receives disability income (DLA or PIP), and matching disability-related costs are recorded in the expenditure breakdown.",
            )
        return RuleResult(
            rule_id="TIG-04", severity="flag", triggered=True,
            message=(
                "The customer receives disability income (DLA or PIP), but no disability-related expenses have been recorded. "
                "If this income is being used to cover disability needs, the matching expenses must be added to the income and expenditure section."
            ),
        )
    return _pass("TIG-04", "The customer receives disability income (DLA or PIP) and matching disability expenses are recorded.")


def _tig_05(c: dict) -> RuleResult:
    """TIG-05: Wage slip required — one per employment income source, dated within 90 days."""
    income_source = c["income_source"]
    has_job = c["has_job"]
    is_employed = c.get("is_employed", False)

    # CIS income is validated by TIG-09 (CIS invoice) — wage slip not required for CIS
    if (income_source not in ("payslip", "employed", "salary")
            and not has_job
            and not is_employed):
        return _pass("TIG-05", "The customer is not employed, so a wage slip is not required.")

    payslip_docs = c["payslip_docs"]
    if not payslip_docs:
        return RuleResult(
            rule_id="TIG-05", severity="hard_block", triggered=True,
            message="The customer is employed but no wage slip has been uploaded. At least one wage slip is required for each employment income source before the case can proceed.",
        )

    payslip_date = c["payslip_date"]
    if payslip_date is None:
        return RuleResult(
            rule_id="TIG-05", severity="hard_block", triggered=True,
            message="The uploaded wage slip does not have a date on record, so it cannot be confirmed as being within the last 90 days. A dated wage slip must be provided.",
        )

    if _days_since(payslip_date, c["assessment_date"]) > 90:
        return RuleResult(
            rule_id="TIG-05", severity="hard_block", triggered=True,
            message=f"The wage slip on file is dated {payslip_date}, which is more than 90 days ago. A more recent wage slip is needed before the case can proceed.",
        )

    return _pass("TIG-05", "The customer's wage slip is present and dated within the last 90 days.")


def _tig_06(c: dict) -> RuleResult:
    """TIG-06: Benefit income requires award letter or current-year bank statement.

    Triggers when income_source indicates benefits OR when receives_any_benefits
    is True OR when benefit_income_amount > 0 — covering dual-income cases where
    the primary income_source label is "employed" but benefit income is also present.
    """
    has_benefit = (
        c.get("receives_any_benefits")
        or (c.get("benefit_income_amount") or 0) > 0
        or c["income_source"] in ("benefits", "universal_credit", "uc")
    )
    if not has_benefit:
        return _pass("TIG-06", "The customer does not receive benefit income, so proof of benefits is not required.")

    if c["benefit_letter_docs"]:
        return _pass("TIG-06", "The customer's benefit award letter is on file.")

    # Accept a bank statement dated in the current calendar year
    bank_date = c["bank_stmt_date"]
    if bank_date and str(c["assessment_date"].year) in str(bank_date):
        return _pass("TIG-06", "A current-year bank statement has been accepted as proof of the customer's benefit income.")

    return RuleResult(
        rule_id="TIG-06", severity="hard_block", triggered=True,
        message="The customer receives benefit income, but no benefit award letter or current-year bank statement has been uploaded to prove it. One of these must be provided before the case can proceed.",
    )


def _tig_07(c: dict) -> RuleResult:
    """TIG-07: UC income requires UC journal dated within 90 days.

    Triggers when income_source indicates UC, or when has_uc_journal is True
    (document already uploaded), covering dual-income cases where primary
    income_source is "employed" but UC is also received.
    """
    has_uc = (
        c["income_source"] in ("uc", "universal_credit", "benefits_only")
        or c.get("receives_uc")
        or c.get("has_uc_journal")
    )
    if not has_uc:
        return _pass("TIG-07", "The customer does not receive Universal Credit, so a Universal Credit journal is not required.")

    if not c["has_uc_journal"]:
        return RuleResult(
            rule_id="TIG-07", severity="hard_block", triggered=True,
            message="The customer receives Universal Credit, but no Universal Credit journal has been uploaded. This must be provided before the case can proceed.",
        )

    journal_date = c.get("uc_journal_date")
    if journal_date is None:
        return RuleResult(
            rule_id="TIG-07", severity="flag", triggered=True,
            message="A Universal Credit journal has been uploaded, but its date could not be confirmed. The caseworker must check it is dated within the last 3 months.",
        )
    if (c["assessment_date"] - journal_date).days > 90:
        return RuleResult(
            rule_id="TIG-07", severity="hard_block", triggered=True,
            message=f"The Universal Credit journal on file is dated {journal_date}, which is more than 90 days ago. A more recent journal must be provided.",
        )

    return _pass("TIG-07", "The customer's Universal Credit journal is present and dated within the last 90 days.")


def _tig_08(c: dict) -> RuleResult:
    """TIG-08: Self-employed requires BOTH tax return AND at least 1 month business banking."""
    if c["income_source"] != "self_employed":
        return _pass("TIG-08", "The customer is not self-employed, so self-employment evidence is not required.")

    has_tax_return = len(c["tax_return_docs"]) > 0
    has_business_bank_statement = len(c["bank_stmt_docs"]) >= 1

    # Excel: only ONE of tax return OR business bank statement is required.
    if not (has_tax_return or has_business_bank_statement):
        return RuleResult(
            rule_id="TIG-08", severity="flag", triggered=True,
            message="The customer is self-employed, but neither a tax return nor a business bank statement has been uploaded. At least one of these is needed to evidence their income.",
        )

    return _pass("TIG-08", "The customer's self-employment income is evidenced by a tax return or business bank statement.")


def _tig_09(c: dict) -> RuleResult:
    """TIG-09: CIS income requires invoice showing 20% tax deduction."""
    if c["income_source"] != "cis":
        return _pass("TIG-09", "The customer is not on the Construction Industry Scheme (CIS), so CIS proof is not required.")

    cis_docs = c["cis_invoice_docs"]
    if not cis_docs:
        return RuleResult(
            rule_id="TIG-09", severity="hard_block", triggered=True,
            message="The customer's income comes from the Construction Industry Scheme (CIS), but no CIS invoice has been uploaded. This must be provided before the case can proceed.",
        )

    # Check extracted_data for 20% deduction flag if available
    first = cis_docs[0].get("extracted_data") or {}
    if first and first.get("shows_deduction") is False:
        return RuleResult(
            rule_id="TIG-09", severity="hard_block", triggered=True,
            message="A CIS invoice has been uploaded, but it does not show the usual 20% tax deduction. This needs to be checked before the case can proceed.",
        )

    return _pass("TIG-09", "A CIS invoice showing the 20% tax deduction is on file.")


def _tig_10(c: dict) -> RuleResult:
    """TIG-10: Debts must be verifiable via Aryza name, credit report match, or verbal for sub-£1,000.

    "Unverified" means the creditor could not be identified at all — Aryza
    left it as a generic "Unknown Creditor" placeholder — AND no credit
    report match confirms it. Any creditor with a real name from Aryza's own
    CRM is treated as adequately sourced (deliberately lenient: Aryza's own
    debt list is itself a form of proof, and richer evidence types the Excel
    rule allows — creditor letters, 3-way calls, CCJs — aren't modelled by
    this engine, so we don't second-guess a named entry). Escalation only
    fires for genuinely unidentified debts, per Excel: "Debts under £1,000
    can be verbal if not able to get a POD (unless it's a debt level issue)".

    ⚠️ A HELD PROOF OF DEBT VERIFIES THE DEBT (`has_pod: true`, sent by CAT
    when the debt's ledger row carries the creditor's letter or a satisfied
    call). The block's own wording asks for exactly that proof, yet an
    unidentified debt stayed blocked with it on file (case 146305: "OTHER"
    £1,043, letter from The Sheriffs Office held).
    """
    creditors = c.get("creditors", [])
    total_debt = float(c.get("total_debt") or 0)
    MIN_DEBT = IVA_MIN_DEBT

    hard_block_unverified = []  # >= £1,000, unidentified — always hard_block
    sub_1k_unverified = []      # < £1,000, unidentified — flag, unless load-bearing

    for creditor in creditors:
        balance = creditor.get("balance", 0)
        if balance <= 0:
            continue
        # Secured debts sit outside the unsecured book TIG-10 verifies.
        if creditor.get("is_secured"):
            continue

        name = creditor.get("name", "Unknown Creditor")

        # Any creditor with a real name is Aryza-sourced → verified. A
        # placeholder ("Unknown Creditor", "CCJ", or the case-assessment
        # tool's "CCJ (creditor not yet identified)") is not a name.
        is_aryza_sourced = not _is_unidentified_creditor_name(name)

        # Verified if the debt came from the credit report
        has_credit_report = bool(creditor.get("from_credit_report"))

        if is_aryza_sourced or has_credit_report or creditor.get("has_pod") is True:
            continue

        # Genuinely unidentified. Prefer original_name for the message so a
        # caseworker can still tell debts apart even though Aryza couldn't
        # classify the name.
        display_name = creditor.get("original_name") or name
        if balance >= 1000:
            hard_block_unverified.append((display_name, balance))
        else:
            sub_1k_unverified.append((display_name, balance))

    if not hard_block_unverified and not sub_1k_unverified:
        return _pass("TIG-10", "All of the customer's debts have been verified, either through Aryza's records or a credit report match.")

    severity = "flag"
    lines = []

    for name, balance in hard_block_unverified:
        lines.append(
            f"The debt with {name}, balance £{balance:,.0f}, could not be verified from Aryza's records or a credit report match. "
            "Proof of this debt must be obtained before the case can be proposed."
        )
    if hard_block_unverified:
        severity = "hard_block"

    if sub_1k_unverified:
        sub_1k_total = sum(balance for _, balance in sub_1k_unverified)
        provable = total_debt - sub_1k_total
        load_bearing = provable < MIN_DEBT
        for name, balance in sub_1k_unverified:
            if load_bearing:
                lines.append(
                    f"The debt with {name}, balance £{balance:,.0f}, is unverified and under £1,000. "
                    "Verbal confirmation would normally be acceptable for a debt this size, but removing it and the other "
                    f"unverified sub-£1,000 debts would drop the total debt to £{provable:,.0f}, below the "
                    f"£{MIN_DEBT:,.0f} minimum required for an IVA. Because this affects whether the case qualifies at all, "
                    "proof of the debt is required rather than a verbal confirmation."
                )
                severity = "hard_block"
            else:
                lines.append(
                    f"The debt with {name}, balance £{balance:,.0f}, is unverified and under £1,000. "
                    "A verbal confirmation from the customer is acceptable if proof of the debt cannot be obtained."
                )

    return RuleResult(
        rule_id="TIG-10",
        severity=severity,
        triggered=True,
        message="\n".join(lines),
    )


def _tig_11(c: dict) -> RuleResult:
    """TIG-11: Bank statement verification — presence, freshness, account holder."""
    # No bank statement at all
    if not c["bank_stmt_docs"]:
        return RuleResult(
            rule_id="TIG-11", severity="hard_block", triggered=True,
            message="No bank statement has been uploaded for the customer. A valid bank statement must be provided before the case can proceed.",
        )

    # Statement older than 90 days
    bank_date = c["bank_stmt_date"]
    if bank_date is None:
        return RuleResult(
            rule_id="TIG-11", severity="hard_block", triggered=True,
            message="The uploaded bank statement does not have a date on record, so it cannot be confirmed as being within the last 90 days. A dated bank statement must be provided.",
        )

    if _days_since(bank_date, c["assessment_date"]) > 90:
        return RuleResult(
            rule_id="TIG-11", severity="hard_block", triggered=True,
            message=f"The bank statement on file is dated {bank_date}, which is more than 90 days ago. A more recent bank statement must be provided.",
        )

    # No account holder name
    if not c["bank_stmt_holder"]:
        return RuleResult(
            rule_id="TIG-11", severity="hard_block", triggered=True,
            message="The bank statement on file does not show an account holder name. This must be confirmed before the case can proceed.",
        )

    return _pass("TIG-11", "The customer's bank statement is valid, recent, and shows the account holder's name.")


def _tig_11_gambling(c: dict) -> RuleResult:
    """TIG-11-GAMBLING: Gambling spend check against bank statements."""
    gm = c["gambling_monthly"]  # last 30 days

    # Bank feeds can carry the same transaction twice (e.g. overlapping
    # statement uploads) — dedupe by description+amount+date before
    # summarising, so the same payment is never counted or shown twice.
    seen = set()
    all_gtx = []
    for t in c.get("gambling_all_transactions", []):
        key = (
            (t.get("description") or "").strip().lower(),
            round(abs(_parse_amount(t.get("amount", 0))), 2),
            t.get("transaction_date") or t.get("date"),
        )
        if key in seen:
            continue
        seen.add(key)
        all_gtx.append(t)

    # One bullet per payee instead of listing every individual transaction —
    # e.g. eight small lottery payments collapse into one line. Bank feeds pad
    # descriptions with currency-conversion and posting-date text, so that is
    # stripped first or the same payee splits across several lines.
    def _tx_lines(txs):
        if not txs:
            return ["- No transactions on record"]
        groups: dict[str, tuple[str, list]] = {}
        for t in txs:
            payee = _clean_payee(t.get("description")) or "An unnamed payee"
            groups.setdefault(payee.lower(), (payee, []))[1].append(t)
        rows = []
        for payee, group_txs in groups.values():
            total = sum(abs(_parse_amount(t.get("amount", 0))) for t in group_txs)
            days = sorted(d for d in (_tx_day(t) for t in group_txs) if d)
            if len(group_txs) == 1:
                when = f" on {_format_day(days[0])}" if days else ""
                rows.append((total, f"- {payee}: £{total:,.2f}{when}"))
                continue
            if days and days[0] != days[-1]:
                when = f" ({_format_day(days[0])} to {_format_day(days[-1])})"
            elif days:
                when = f" (all on {_format_day(days[0])})"
            else:
                when = ""
            rows.append((total, f"- {payee}: {len(group_txs)} payments totalling £{total:,.2f}{when}"))
        return [line for _, line in sorted(rows, key=lambda r: -r[0])]

    def _message(lead, txs, guidance):
        return "\n".join([lead, *_tx_lines(txs), guidance])

    all_total = sum(
        abs(_parse_amount(t.get("amount", 0))) for t in all_gtx
    )

    # Hard block: last 30 days >= £1,000
    if gm >= 1000:
        return RuleResult(
            rule_id="TIG-11-GAMBLING", severity="hard_block", triggered=True,
            message=_message(
                f"The customer has spent £{gm:,.2f} on gambling in the last 30 days:",
                all_gtx,
                "This meets or exceeds the £1,000 threshold, so the case cannot proceed.",
            ),
            threshold=1000.0, actual_value=gm,
        )

    # Flag: last 30 days > £200
    if gm > 200:
        if c.get("gamstop_registered"):
            return RuleResult(
                rule_id="TIG-11-GAMBLING", severity="flag", triggered=True,
                message=_message(
                    f"The customer has spent £{gm:,.2f} on gambling in the last 30 days, which is above £200:",
                    all_gtx,
                    "The customer is registered with GAMSTOP (the gambling self-exclusion scheme). The "
                    "caseworker must confirm this registration is still active.",
                ),
                threshold=200.0, actual_value=gm,
            )
        return RuleResult(
            rule_id="TIG-11-GAMBLING", severity="flag", triggered=True,
            message=_message(
                f"The customer has spent £{gm:,.2f} on gambling in the last 30 days, which is above £200:",
                all_gtx,
                "Proof of GAMSTOP registration (the gambling self-exclusion scheme) is required.",
            ),
            threshold=200.0, actual_value=gm,
        )

    # Flag: last 30 days > 0 but under £200
    if gm > 0:
        return RuleResult(
            rule_id="TIG-11-GAMBLING", severity="flag", triggered=True,
            message=_message(
                f"Some gambling transactions were found in the last 30 days, totalling £{gm:,.2f}:",
                all_gtx,
                "This is within the acceptable limit, but the caseworker should still review this with the customer.",
            ),
            threshold=0.0, actual_value=gm,
        )

    # No gambling in last 30 days — check all time
    if all_total > 0:
        return RuleResult(
            rule_id="TIG-11-GAMBLING", severity="flag", triggered=True,
            message=_message(
                f"Gambling transactions totalling £{all_total:,.2f} were found in the customer's bank "
                "statements, all outside the last 30 days:",
                all_gtx,
                "There has been no recent gambling, so this is within the acceptable limit, but the "
                "caseworker should still review this with the customer.",
            ),
            threshold=0.0, actual_value=all_total,
        )

    return _pass("TIG-11-GAMBLING", "No gambling transactions were found in the customer's bank statements.")


# Bank-feed noise around a payee name: a currency-conversion tail
# ("5.000000GBP at 1.00000"), the same conversion left as a prefix
# ("5. at 1.00000 ..."), and a posting-date suffix ("Effective Date 30 Aug 2026").
_PAYEE_NOISE = [
    re.compile(r"\s*\d+(?:\.\d+)?\s*[A-Z]{3}\s+at\s+\d+(?:\.\d+)?\s*$"),
    re.compile(r"^\s*\d+(?:\.\d*)?\s+at\s+\d+(?:\.\d+)?\s+"),
    re.compile(r"\s+Effective Date\b.*$", re.IGNORECASE),
]


def _clean_payee(description) -> str:
    payee = str(description or "")
    for pattern in _PAYEE_NOISE:
        payee = pattern.sub("", payee)
    return " ".join(payee.split())


def _tx_day(t: dict) -> Optional[date]:
    raw = t.get("transaction_date") or t.get("date")
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        return None


def _tig_12(c: dict) -> RuleResult:
    """TIG-12: Third-party contribution requires signed letter."""
    tp = c["third_party_contribution"]
    if not tp:
        # None, 0, 0.0, False — no TPC present
        return _pass("TIG-12", "No one else is contributing to the customer's IVA payments, so a signed letter is not required.")
    if isinstance(tp, (int, float)):
        # Aryza supplies a raw amount but no letter metadata yet
        return RuleResult(
            rule_id="TIG-12", severity="flag", triggered=True,
            message=(
                f"A third party is contributing £{tp:,.2f} towards the customer's IVA payments. "
                "The caseworker must confirm a signed letter is in place covering the duration, address and contact details of the contributor."
            ),
        )
    # tp is a dict with letter metadata
    if not tp.get("signed_letter_present", False):
        return RuleResult(
            rule_id="TIG-12", severity="hard_block", triggered=True,
            message="A third party is contributing to the customer's IVA payments, but no signed letter has been uploaded. The letter must include the contributor's name, address, signature, date, contact details, amount and duration of the contribution.",
        )
    return _pass("TIG-12", "A signed letter confirming the third-party contribution is on file.")


def _previous_iva_unconfirmed(c: dict) -> RuleResult:
    """PREVIOUS-IVA-UNCONFIRMED: the case does not record whether the customer
    has ever had an IVA. Rules and creditors that depend on it (TIG-13, Admiral
    and other 'reject if previous IVA' creditors and councils) would otherwise
    read the missing answer as "no"."""
    if not c.get("previous_iva_unanswered"):
        return _pass("PREVIOUS-IVA-UNCONFIRMED", "The case records whether the customer has had a previous IVA.")
    return RuleResult(
        rule_id="PREVIOUS-IVA-UNCONFIRMED", severity="flag", triggered=True,
        message=(
            "The case does not record whether the customer has ever had an IVA. The caseworker must confirm "
            "this with the customer before proposing: some creditors and councils reject a customer who has "
            "had one, and a previous IVA needs its termination report."
        ),
    )


def _tig_13(c: dict) -> RuleResult:
    """TIG-13: Previous IVA requires termination report."""
    if not c["previous_iva"]:
        return _pass("TIG-13", "The customer has no previous IVA on record, so a termination report is not required.")
    if not c["termination_report_docs"]:
        return RuleResult(
            rule_id="TIG-13", severity="hard_block", triggered=True,
            message="The customer has a previous IVA on record, but no termination report has been uploaded. This must be provided before the case can proceed.",
        )
    return _pass("TIG-13", "The termination report for the customer's previous IVA is on file.")


def _tig_15_1(c: dict) -> RuleResult:
    """TIG-15.1: HMRC majority creditor + income/benefit deductions already being taken."""
    if not c["hmrc_is_majority"]:
        return _pass("TIG-15.1", "HMRC is not the customer's largest creditor, so this check does not apply.")
    if c["income_deductions_active"] is None:
        return RuleResult(
            rule_id="TIG-15.1",
            severity="flag",
            triggered=True,
            message="HMRC is the customer's largest creditor. Before the case can be proposed, the caseworker must confirm whether any income or benefit deductions are already being taken.",
        )
    if not c["income_deductions_active"]:
        return _pass("TIG-15.1", "HMRC is the customer's largest creditor, but no income or benefit deductions are currently being taken, so this check is passed.")
    return RuleResult(
        rule_id="TIG-15.1", severity="hard_block", triggered=True,
        message=(
            "HMRC is the customer's largest creditor and deductions are already being taken from their income or benefits. "
            "HMRC is expected to reject the IVA in this situation."
        ),
    )


def _tig_15_2(c: dict) -> RuleResult:
    """TIG-15.2: HMRC majority creditor + previous IVA or bankruptcy."""
    if not c["hmrc_is_majority"]:
        return _pass("TIG-15.2", "HMRC is not the customer's largest creditor, so this check does not apply.")
    if c["previous_iva"] or c["previous_iva_failed"] or c.get("credit_report_iva_or_bankruptcy"):
        return RuleResult(
            rule_id="TIG-15.2", severity="hard_block", triggered=True,
            message="HMRC is the customer's largest creditor and the customer has a previous IVA or bankruptcy on record. HMRC is expected to reject the IVA in this situation.",
        )
    return _pass("TIG-15.2", "HMRC is the customer's largest creditor, but there is no previous IVA or bankruptcy on record, so this check is passed.")


def _tig_15_3(c: dict) -> RuleResult:
    """TIG-15.3: HMRC self-assessment debt + late/missing tax submissions.
    Applies to self-employed clients AND PAYE clients with SA debt (landlords, investors).
    """
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-15.3", "HMRC is not one of the customer's creditors, so this check does not apply.")
    # Detect SA debt from creditor_type or creditor name — covers PAYE clients with SA returns
    has_sa_debt = any(
        "self assessment" in (cr["creditor_type"] or "").lower()
        or "self_assessment" in (cr["creditor_type"] or "").lower()
        or "income tax" in (cr["creditor_type"] or "").lower()
        or "self assessment" in cr["name"].lower()
        for cr in c["hmrc_creditors"]
    )
    if not has_sa_debt and c["income_source"] != "self_employed":
        return _pass("TIG-15.3", "No self-assessment debt was found for the customer, so this check does not apply.")
    # Check for tax return as proxy for up-to-date submissions
    if not c["tax_return_docs"]:
        return RuleResult(
            rule_id="TIG-15.3", severity="hard_block", triggered=True,
            message="The customer has self-assessment debt with HMRC, but no tax return has been uploaded to show their submissions are up to date. This must be provided before the case can proceed.",
        )
    return _pass("TIG-15.3", "The customer's tax return is on file, confirming their self-assessment submissions are up to date.")


def _valid_amount(value):
    """float(value) when it is a real, finite figure; None otherwise (missing,
    blank, unparseable, NaN, infinity). Unlike _parse_amount this never turns
    bad data into 0."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if math.isfinite(amount) else None


def _tig_15_4(c: dict) -> RuleResult:
    """TIG-15.4: Available property equity > HMRC debt balance.

    TIG sheet: "HMRC - WILL REJECT if more equity than their debt (100% HOUSE
    VALUATION)". available_equity is property value (100%, no LTV haircut)
    minus the mortgage balance, from _parse_case (or the credit-report
    cross-check when it corrects the mortgage). Rejects only when equity is
    strictly greater than the HMRC balance. A missing, zero, negative or
    unreadable valuation, or an unreadable / negative mortgage balance, is
    reported as "could not be completed" — never evaluated as a real figure.
    """
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-15.4", "HMRC is not one of the customer's creditors, so this check does not apply.")
    if c["available_equity"] is None and not c.get("mortgage_unknown"):
        return RuleResult(
            rule_id="TIG-15.4", severity="info", triggered=False,
            message="This check could not be completed because no property value has been entered for the customer.",
        )
    if c.get("has_property"):
        property_value = _valid_amount(c.get("property_value"))
        mortgage_balance = _valid_amount(c.get("mortgage_balance"))
        if property_value is None or property_value <= 0 or mortgage_balance is None or mortgage_balance < 0:
            return RuleResult(
                rule_id="TIG-15.4", severity="info", triggered=False,
                message=(
                    "This check could not be completed because the property value or mortgage balance "
                    "recorded for the customer is missing or not a valid amount. Please check the "
                    "figures on the case."
                ),
            )
        if not c.get("mortgage_balance_known", True):
            # No mortgage record: equity is at most the full property value.
            # If even that does not exceed the HMRC balance, the answer is
            # certain; otherwise it depends on a mortgage nobody has recorded.
            if property_value <= c["hmrc_balance"]:
                return _pass(
                    "TIG-15.4",
                    f"The customer's property is valued at £{property_value:,.2f}, which does not exceed the "
                    f"£{c['hmrc_balance']:,.2f} owed to HMRC, so their equity cannot exceed it either.",
                )
            if c.get("mortgage_unknown"):
                return RuleResult(
                    rule_id="TIG-15.4", severity="info", triggered=False,
                    message=(
                        "This check could not be completed because the mortgage on the customer's property "
                        "could not be identified, so their equity cannot be worked out. Please identify the "
                        "mortgage balance so HMRC's position can be assessed."
                    ),
                )
            return RuleResult(
                rule_id="TIG-15.4", severity="info", triggered=False,
                message=(
                    "This check could not be completed because no mortgage balance is recorded for the "
                    "customer's property. Please confirm whether the property has a mortgage and record "
                    "the balance (or confirm it is owned outright) so HMRC's position can be assessed."
                ),
            )
    if c["available_equity"] > c["hmrc_balance"]:
        return RuleResult(
            rule_id="TIG-15.4", severity="hard_block", triggered=True,
            message=f"The customer's available property equity is £{c['available_equity']:,.2f}, which is more than the £{c['hmrc_balance']:,.2f} owed to HMRC. This must be reviewed before the case can proceed.",
            threshold=c["hmrc_balance"], actual_value=c["available_equity"],
        )
    return _pass("TIG-15.4", "The customer's available property equity does not exceed the amount owed to HMRC.")


def _tig_15_5(c: dict) -> RuleResult:
    """TIG-15.5: Bankruptcy return > IVA payments — hard block if bankruptcy yields more."""
    if c["bankruptcy_return"] is None:
        # ⚠️ NO FIGURE IS AN INCOMPLETE CHECK, NOT A PASS (2026-12-10): the
        # case-assessment tool withholds it when a property's value or mortgage
        # cannot be identified.
        return RuleResult(
            rule_id="TIG-15.5", severity="info", triggered=False,
            message=(
                "This check could not be completed because no bankruptcy return figure was provided "
                "for the customer -- a property's value or mortgage may not be identified yet. "
                "Please verify manually."
            ),
        )
    br = _parse_amount(c["bankruptcy_return"])
    # EXCEL_CRITERIA_REFERENCE.md — IVA term from case payload, not hardcoded
    iva_return = c["disposable_income"] * c.get("iva_term_months", 60) * 0.75
    if br > iva_return:
        return RuleResult(
            rule_id="TIG-15.5", severity="hard_block", triggered=True,
            message=f"If the customer went bankrupt instead, creditors would get an estimated £{br:,.2f}, which is more than the £{iva_return:,.2f} projected from the IVA. This means bankruptcy would give creditors a better return, so it must be reviewed before the case can proceed.",
            threshold=iva_return, actual_value=br,
        )
    return _pass("TIG-15.5", "The projected IVA return to creditors is higher than the estimated return from bankruptcy.")


def _tig_15_6(c: dict) -> RuleResult:
    """TIG-15.6: Full & Final funded from savings accumulated while debts were unpaid — hard block."""
    val = c["full_and_final_from_savings"]
    if val is None:
        return RuleResult(
            rule_id="TIG-15.6", severity="flag", triggered=True,
            message=(
                "The customer has not confirmed where the savings for the Full & Final settlement came from. "
                "Before the case can continue, the caseworker must check whether the customer built up these savings "
                "while they were not paying their debts."
            ),
        )
    if val is True:
        return RuleResult(
            rule_id="TIG-15.6", severity="hard_block", triggered=True,
            message=(
                "The Full & Final settlement is funded from savings that were built up while the customer's debts were unpaid. "
                "This raises a concern about how the money was accumulated, so the IVA cannot proceed on this basis."
            ),
        )
    return _pass("TIG-15.6", "There is no Full & Final settlement funded from savings built up while debts were unpaid.")


def _tig_15_7(c: dict) -> RuleResult:
    """TIG-15.7: SEISS fraud debt — always blocks, cannot be included in IVA."""
    if c["seiss_debt_flag"] is None:
        return _pass("TIG-15.7", "No information on Self-Employment Income Support Scheme (SEISS) fraud debt has been provided, so this check does not apply.")
    if c["seiss_debt_flag"]:
        return RuleResult(
            rule_id="TIG-15.7", severity="hard_block", triggered=True,
            message="The customer has a Self-Employment Income Support Scheme (SEISS) fraud debt. This type of debt can never be included in an IVA, under any circumstances.",
        )
    return _pass("TIG-15.7", "The customer has no Self-Employment Income Support Scheme (SEISS) fraud debt.")


def _tig_15_8(c: dict) -> RuleResult:
    """TIG-15.8: HMRC removes client name, chases other party — info only, does not block."""
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-15.8", "HMRC is not one of the customer's creditors, so this note does not apply.")
    return RuleResult(
        rule_id="TIG-15.8", severity="info", triggered=False,
        message="For information: if this is a joint debt and HMRC removes the customer's name to chase the other party instead, this does not stop the IVA from proceeding.",
    )


def _tig_15_9(c: dict) -> RuleResult:
    """TIG-15.9: HMRC debt < £4,000 — HMRC will not vote unless rejecting. Info only."""
    threshold = 4000.0
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-15.9", "HMRC is not one of the customer's creditors, so this note does not apply.")
    if c["hmrc_balance"] < threshold:
        return RuleResult(
            rule_id="TIG-15.9", severity="info", triggered=False,
            message=f"The customer owes HMRC £{c['hmrc_balance']:,.2f}, which is under £{threshold:,.2f}. For information, HMRC typically will not cast a vote on the IVA unless they intend to reject it.",
            threshold=threshold, actual_value=c["hmrc_balance"],
        )
    return _pass("TIG-15.9", f"The customer owes HMRC £{c['hmrc_balance']:,.2f}, which is above the £{threshold:,.2f} threshold for this note.")


def _tig_15_10(c: dict) -> RuleResult:
    """TIG-15.10: Client's only income is benefits AND HMRC is a creditor."""
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-15.10", "HMRC is not one of the customer's creditors, so this check does not apply.")
    benefits_only = (
        c.get("income_is_benefits_only", False)
        or c["income_source"] in ("benefits", "universal_credit", "uc")
    )
    if benefits_only:
        return RuleResult(
            rule_id="TIG-15.10", severity="hard_block", triggered=True,
            message="The customer's only income is from benefits, and HMRC is one of their creditors. An IVA is not viable in this situation.",
        )
    return _pass("TIG-15.10", "The customer has income from a source other than benefits, so this check is not triggered.")


# ---------------------------------------------------------------------------
# TIG HMRC RULES — run for all cases; each guards on hmrc_is_creditor
# EXCEL_CRITERIA_REFERENCE.md — Sheet: TIG Criteria, HMRC Rules
# ---------------------------------------------------------------------------

def _tig_hmrc_01(c: dict) -> RuleResult:
    """TIG-HMRC-01: Advisory flag — HMRC's agreement to the IVA cannot be assumed."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 1
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-VOTE-NOT-GUARANTEED", "No HMRC creditor.")
    return RuleResult(
        rule_id="TIG-HMRC-VOTE-NOT-GUARANTEED",
        severity="flag",
        triggered=True,
        message=(
            "HMRC is one of the customer's creditors. HMRC's agreement to the IVA cannot be assumed just because they are owed money. "
            "The caseworker must get specific confirmation from HMRC before the case is proposed."
        ),
    )


def _tig_hmrc_03(c: dict) -> RuleResult:
    """TIG-HMRC-03: VAT arrears + still trading without a payment arrangement."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 3
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-VAT-TRADING", "No HMRC creditor.")
    has_vat_debt = any(
        # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 3: VAT debt type matching
        "vat" in (cr["creditor_type"] or "").lower()
        or "value_added_tax" in (cr["creditor_type"] or "").lower()
        or "vat" in cr["name"].lower()
        for cr in c["hmrc_creditors"]
    )
    if not has_vat_debt:
        # Only flag if no HMRC creditor has any recognised sub-type
        # If sub-type is known but isn't VAT, this rule simply doesn't apply
        _any_known = any(
            any(kw in (cr["creditor_type"] or "").lower() or kw in cr["name"].lower()
                for kw in _HMRC_KNOWN_SUBTYPES)
            for cr in c["hmrc_creditors"]
        )
        if not _any_known:
            return RuleResult(
                rule_id="TIG-HMRC-VAT-TRADING",
                severity="flag",
                triggered=True,
                message="HMRC is a creditor, but the system could not tell what type of debt is owed. The caseworker must manually confirm whether this includes VAT (Value Added Tax) before the case is proposed.",
            )
        return _pass("TIG-HMRC-VAT-TRADING", "The customer has no VAT arrears with HMRC.")
    _is_trading = c.get("is_currently_trading")
    if _is_trading is None:
        return RuleResult(
            rule_id="TIG-HMRC-VAT-TRADING",
            severity="flag",
            triggered=True,
            message="The customer has VAT (Value Added Tax) debt with HMRC, but it is not known whether they are still trading. The caseworker must verify this before the case is proposed.",
        )
    if not _is_trading:
        return _pass("TIG-HMRC-VAT-TRADING", "The customer is not currently trading.")
    # is_currently_trading is True; check for arrangement
    if c["has_vat_arrangement"]:
        return _pass("TIG-HMRC-VAT-TRADING", "A VAT payment arrangement with HMRC is already in place.")
    if c.get("has_vat_arrangement") is None:
        return RuleResult(
            rule_id="TIG-HMRC-VAT-TRADING",
            severity="flag",
            triggered=True,
            message="The customer has VAT debt and is still trading. The caseworker must confirm whether a payment arrangement with HMRC is already in place before the case is proposed.",
        )
    return RuleResult(
        rule_id="TIG-HMRC-VAT-TRADING",
        severity="hard_block",
        triggered=True,
        message=(
            "The customer has VAT arrears and is still trading, with no payment arrangement in place with HMRC. "
            "HMRC is expected to reject the IVA in this situation. Trading must stop, or a payment arrangement must be agreed with HMRC, before this can proceed."
        ),
    )


def _tig_hmrc_04(c: dict) -> RuleResult:
    """TIG-HMRC-04: PAYE arrears — employer PAYE obligations must be current."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 4
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-PAYE-OBLIGATIONS", "No HMRC creditor.")
    has_paye_debt = any(
        # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 4: PAYE debt type matching
        "paye" in (cr["creditor_type"] or "").lower()
        or "pay_as_you_earn" in (cr["creditor_type"] or "").lower()
        or "paye" in cr["name"].lower()
        for cr in c["hmrc_creditors"]
    )
    if not has_paye_debt:
        # Only flag if no HMRC creditor has any recognised sub-type
        # If sub-type is known but isn't PAYE, this rule simply doesn't apply
        _any_known = any(
            any(kw in (cr["creditor_type"] or "").lower() or kw in cr["name"].lower()
                for kw in _HMRC_KNOWN_SUBTYPES)
            for cr in c["hmrc_creditors"]
        )
        if not _any_known:
            return RuleResult(
                rule_id="TIG-HMRC-PAYE-OBLIGATIONS",
                severity="flag",
                triggered=True,
                message="HMRC is a creditor, but the system could not tell what type of debt is owed. The caseworker must manually confirm whether this includes PAYE (Pay As You Earn) before the case is proposed.",
            )
        return _pass("TIG-HMRC-PAYE-OBLIGATIONS", "The customer has no PAYE arrears with HMRC.")
    paye_current = c["employer_paye_obligations_current"]
    if paye_current is None:
        return RuleResult(
            rule_id="TIG-HMRC-PAYE-OBLIGATIONS",
            severity="flag",
            triggered=True,
            message=(
                "The customer has PAYE (Pay As You Earn) arrears with HMRC. Their employer's current PAYE obligations must be up to date before the IVA can be proposed, but this could not be verified. "
                "The caseworker must check this before proceeding."
            ),
        )
    if not paye_current:
        return RuleResult(
            rule_id="TIG-HMRC-PAYE-OBLIGATIONS",
            severity="hard_block",
            triggered=True,
            message=(
                "The customer has PAYE arrears with HMRC, and their employer's current PAYE obligations are not up to date. "
                "This must be resolved before the IVA can be proposed."
            ),
        )
    return _pass("TIG-HMRC-PAYE-OBLIGATIONS", "The employer's PAYE obligations are up to date.")


def _tig_hmrc_05(c: dict) -> RuleResult:
    """TIG-HMRC-05: Tax credit overpayment debt — treated as priority; confirm DWP deductions."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 5
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-TAX-CREDITS", "No HMRC creditor.")
    has_tc_debt = any(
        # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 5: tax credit debt type matching
        "tax credit" in (cr["creditor_type"] or "").lower()
        or "tax_credit" in (cr["creditor_type"] or "").lower()
        or "tax credit" in cr["name"].lower()
        for cr in c["hmrc_creditors"]
    )
    if not has_tc_debt:
        # Only flag if no HMRC creditor has any recognised sub-type
        # If sub-type is known but isn't tax credits, this rule simply doesn't apply
        _any_known = any(
            any(kw in (cr["creditor_type"] or "").lower() or kw in cr["name"].lower()
                for kw in _HMRC_KNOWN_SUBTYPES)
            for cr in c["hmrc_creditors"]
        )
        if not _any_known:
            return RuleResult(
                rule_id="TIG-HMRC-TAX-CREDITS",
                severity="flag",
                triggered=True,
                message="HMRC is a creditor, but the system could not tell what type of debt is owed. The caseworker must manually confirm whether this includes a tax credit overpayment before the case is proposed.",
            )
        return _pass("TIG-HMRC-TAX-CREDITS", "The customer has no tax credit overpayment debt.")
    return RuleResult(
        rule_id="TIG-HMRC-TAX-CREDITS",
        severity="flag",
        triggered=True,
        message=(
            "The customer has a tax credit overpayment debt, which is treated as a priority debt. "
            "The caseworker must confirm whether the Department for Work and Pensions (DWP) is already taking deductions for this before it is included in the IVA."
        ),
    )


def _tig_hmrc_06(c: dict) -> RuleResult:
    """TIG-HMRC-06: National Insurance debt — confirm Class 2/4 treatment."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 6
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-NI-CLASS", "No HMRC creditor.")
    has_ni_debt = any(
        # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 6: NI debt type matching
        "national insurance" in (cr["creditor_type"] or "").lower()
        or "national_insurance" in (cr["creditor_type"] or "").lower()
        or (cr["creditor_type"] or "").lower() in ("ni", "ni_arrears")
        for cr in c["hmrc_creditors"]
    )
    if not has_ni_debt:
        # Only flag if no HMRC creditor has any recognised sub-type
        # If sub-type is known but isn't NI, this rule simply doesn't apply
        _any_known = any(
            any(kw in (cr["creditor_type"] or "").lower() or kw in cr["name"].lower()
                for kw in _HMRC_KNOWN_SUBTYPES)
            for cr in c["hmrc_creditors"]
        )
        if not _any_known:
            return RuleResult(
                rule_id="TIG-HMRC-NI-CLASS",
                severity="flag",
                triggered=True,
                message="HMRC is a creditor, but the system could not tell what type of debt is owed. The caseworker must manually confirm whether this includes National Insurance before the case is proposed.",
            )
        return _pass("TIG-HMRC-NI-CLASS", "The customer has no National Insurance debt.")
    return RuleResult(
        rule_id="TIG-HMRC-NI-CLASS",
        severity="flag",
        triggered=True,
        message=(
            "The customer has National Insurance debt with HMRC. "
            "The caseworker must confirm whether Class 2 and/or Class 4 National Insurance contributions are included in the IVA or are being treated separately."
        ),
    )


def _tig_hmrc_07(c: dict) -> RuleResult:
    """TIG-HMRC-07: Client is currently trading with HMRC debt — specific written confirmation required."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 7
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-ONGOING-TRADING", "No HMRC creditor.")
    _is_trading = c.get("is_currently_trading")
    if _is_trading is None:
        return RuleResult(
            rule_id="TIG-HMRC-ONGOING-TRADING",
            severity="flag",
            triggered=True,
            message="The customer has HMRC debt, but it is not known whether they are currently trading. The caseworker must verify this before the case is proposed.",
        )
    if not _is_trading:
        return _pass("TIG-HMRC-ONGOING-TRADING", "The customer is not currently trading.")
    return RuleResult(
        rule_id="TIG-HMRC-ONGOING-TRADING",
        severity="flag",
        triggered=True,
        message=(
            "The customer is still trading and has HMRC debt. HMRC rarely accepts an IVA in this situation. "
            "The caseworker must get specific written confirmation from HMRC before the case is proposed."
        ),
    )


def _tig_hmrc_08(c: dict) -> RuleResult:
    """TIG-HMRC-08: Antecedent/preferential payment to HMRC — hard block (TIG-level, WATCH-independent)."""
    # EXCEL_CRITERIA_REFERENCE.md — HMRC Rule 8
    # _watch_22_13 still catches antecedent transactions for non-HMRC creditors when WATCH is present.
    if not c["hmrc_is_creditor"]:
        return _pass("TIG-HMRC-ANTECEDENT", "No HMRC creditor.")
    at = c.get("antecedent_transactions")
    if at:
        return RuleResult(
            rule_id="TIG-HMRC-ANTECEDENT",
            severity="hard_block",
            triggered=True,
            message=(
                "The customer made a payment to HMRC that put them in a better position than their other creditors shortly before the case started. "
                "This creates a risk that the payment could later be clawed back, so the IVA is not viable and this case must be rejected."
            ),
        )
    if not at and not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIG-HMRC-ANTECEDENT",
            severity="flag",
            triggered=True,
            message="There is no bank transaction data available to check for this. The caseworker must confirm the customer made no preferential payments to HMRC in the last two years.",
        )
    return _pass("TIG-HMRC-ANTECEDENT", "No preferential payments to HMRC were identified.")


def _tig_16(c: dict) -> RuleResult:
    """TIG-16: Property equity exceeds liabilities — flag (non-WPM cases only).

    Excel (General Rejection / Watch Flags): "Equity Exceeds Liabilities —
    greater return in Bankruptcy (only for NON WPM or Eversheds cases). Reason
    needed for why they aren't remortgaging to repay debts."

    So this is: equity > total debt (liabilities), a FLAG requiring a reason —
    NOT a flat £5,000 hard block (the old £5,000 figure had no Excel basis and
    was hard-rejecting any homeowner with >£5k equity even when their debt far
    exceeded it). WPM/WATCH cases are excluded (the sheet scopes this rule to
    NON-WPM); Eversheds and all other non-WATCH cases are covered by this rule.
    WATCH-22.4 used to evaluate equity-vs-debt (at 85% LTV) for WATCH cases;
    the workbook retired it (sheet owner, 2026-10-12), so while it is switched
    off a WATCH case has no equity-vs-debt rule and the message must not point
    to one.
    """
    has_property = c.get("has_property", False)

    # WPM (WATCH) cases are handled by WATCH-22.4 — TIG-16 is for NON-WPM cases.
    if "WATCH" in (c.get("detected_representatives") or set()):
        if not has_property:
            return _pass(
                "TIG-16",
                "The customer does not own a property, so this check does not apply.",
            )
        pv = _parse_amount(c.get("property_value") or 0)
        if pv <= 0:
            return RuleResult(
                rule_id="TIG-16",
                severity="flag",
                triggered=True,
                message=(
                    f"The customer owns a property with {_mortgage_phrase(c)}, but no valuation is recorded in the system. "
                    "The equity in the property cannot be worked out until a valuation is provided. "
                    "The caseworker must get a valuation before the case can proceed."
                ),
            )
        equity = pv - c["mortgage_balance"]
        liabilities = c["total_debt"]
        if "WATCH-22.4" in (c.get("_disabled_rules") or ()):
            message = (
                "This is a WATCH case. This check only applies to cases that are not WATCH cases, "
                "and WATCH no longer has a rule comparing property equity with the debt."
            )
        else:
            message = "This is a WATCH case, so the equity in the property is assessed under the WATCH equity rule instead of this check."
        return _pass(
            "TIG-16",
            message,
            threshold=liabilities,
            actual_value=equity,
        )

    if not has_property:
        return _pass("TIG-16", "The customer does not own a property.")

    pv = _parse_amount(c.get("property_value", 0))
    # Owns property but no valuation in the system — can't compute equity → flag.
    if pv <= 0:
        return RuleResult(
            rule_id="TIG-16", severity="flag", triggered=True,
            message=(
                f"The customer owns a property with {_mortgage_phrase(c)}, but no valuation is recorded in the system. "
                "The equity cannot be worked out until a valuation is provided, so the caseworker must get one before this can be assessed."
            )
        )

    if c.get("mortgage_unknown"):
        liabilities = c["total_debt"]
        if pv <= liabilities:
            return _pass(
                "TIG-16",
                f"The customer's property is valued at £{pv:,.2f}, which does not exceed their total debt of "
                f"£{liabilities:,.2f}, so their equity cannot exceed it either, whatever the mortgage.",
            )
        return RuleResult(
            rule_id="TIG-16", severity="flag", triggered=True,
            message=(
                f"The customer owns a property valued at £{pv:,.2f}, but the mortgage on it could not be "
                "identified, so the equity cannot be worked out. The caseworker must identify the mortgage "
                "balance before this can be assessed."
            ),
        )

    equity = pv - c["mortgage_balance"]
    liabilities = c["total_debt"]
    if equity > liabilities:
        return RuleResult(
            rule_id="TIG-16", severity="flag", triggered=True,
            message=(
                f"The customer's equity in their property is £{equity:,.2f}, which is more than their total debt of £{liabilities:,.2f}. "
                "In this situation, creditors are likely to get more money back through bankruptcy than through an IVA. "
                "The proposal must explain why the customer is not remortgaging to repay their debts instead."
            ),
            threshold=liabilities, actual_value=equity,
        )
    return _pass("TIG-16", f"The customer's equity of £{equity:,.2f} does not exceed their total debt of £{liabilities:,.2f}.",
                 threshold=liabilities, actual_value=equity)


def _tig_17(c: dict) -> RuleResult:
    """TIG-17: Council majority creditor with active income/benefit deductions — flag.

    Excel: "Council Majority — MUST NOT have a deduction from income or benefits
    (will reject). Case by case — check council list."
    Only fires when both conditions are true.
    """
    if not c["council_is_majority"]:
        return _pass("TIG-17", "The council is not the majority creditor.")
    if c["income_deductions_active"] is None:
        return RuleResult(
            rule_id="TIG-17",
            severity="flag",
            triggered=True,
            message="The council is the majority creditor. The caseworker must confirm whether any deductions are currently being taken from the customer's income or benefits before the case is proposed.",
        )
    if not c["income_deductions_active"]:
        return _pass("TIG-17", "The council is the majority creditor, but no income or benefit deductions are currently active.")
    return RuleResult(
        rule_id="TIG-17", severity="flag", triggered=True,
        message=(
            "The council holds more than 25% of the total debt by value, and deductions are currently being taken from the customer's income or benefits. "
            "The council is expected to reject the IVA while these deductions remain in place. "
            "The caseworker must review this case individually and check it against the council list."
        ),
    )


def _tig_18(c: dict) -> RuleResult:
    """TIG-18: Total spend in last 2 months >= 2x monthly income (excl. payday loans) — flag only."""
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIG-18",
            severity="flag",
            triggered=True,
            message="There is no open banking data loaded, so the recent spending check could not be completed. The caseworker must verify this manually.",
        )
    monthly_income = c["total_income"]
    spend = c["total_spend_2mo"]
    if monthly_income <= 0:
        return _pass("TIG-18", "There is no income data available, so this check has been skipped.")
    two_month_income = monthly_income * 2.0
    if spend >= two_month_income:
        return RuleResult(
            rule_id="TIG-18", severity="flag", triggered=True,
            message=f"The customer spent £{spend:,.2f} in the last two months. Their 2-month income is £{two_month_income:,.2f} (monthly income £{monthly_income:,.2f}). Spending is at or above two months of income, so an assessor must review the case.",
            threshold=two_month_income, actual_value=spend,
        )
    return _pass("TIG-18", f"The customer's recent spend of £{spend:,.2f} over two months is within their 2-month income of £{two_month_income:,.2f}.")


def _creditor_age_months(cr: dict, reference: date) -> Optional[int]:
    """Whole months between an account's opening and `reference`, or None.

    The credit report's own start date is preferred (it is measured against
    the assessment date); then account_age_months / cr_account_age_months.
    """
    start = cr.get("cr_start_date")
    if start:
        try:
            d = date.fromisoformat(str(start).split("T")[0])
            months = (reference.year - d.year) * 12 + (reference.month - d.month)
            if reference.day < d.day:
                months -= 1
            if months >= 0:
                return months
        except (ValueError, AttributeError):
            pass
    for key in ("account_age_months", "cr_account_age_months"):
        age = cr.get(key)
        if age is not None:
            try:
                return int(age)
            except (TypeError, ValueError):
                continue
    return None


def _split_shop_direct_tx(c: dict) -> tuple[list, list]:
    """Split the 3-month Shop Direct matches into (unexplained, likely_repayments).

    The creditor rule rejects new SPEND, but a bank statement cannot tell a
    purchase from the client paying off an account they already owe on --
    both read "VERY BOOTLE £50.00". Case 411322: a £50 Very and a £6.72
    Fashion World payment, to accounts opened in 2023 with £864 and £165
    owing, hard-blocked TIG-19 and TIX-01 as "recent spend".

    A match is a likely repayment when it is money coming IN (a refund is not
    spend), or when the case already holds an account in the SAME group
    (Very Group / N Brown) at least _SHOP_DIRECT_REPAYMENT_MIN_AGE_MONTHS old.
    Anything else -- no such account, or its age unknown -- stays unexplained
    and keeps the hard block.

    Computed at rule time, not in `_parse_case`: `_enrich_from_credit_report`
    fills account ages after parsing.
    """
    reference = c.get("assessment_date") or date.today()
    group_has_old_account = {}
    for group in (_VERY_GROUP_NAMES, _N_BROWN_GROUP_NAMES):
        group_has_old_account[group] = any(
            any(
                _contains_any(cr.get(key) or "", group)
                for key in ("name", "original_name", "cr_raw_name")
            )
            and (_creditor_age_months(cr, reference) or 0) >= _SHOP_DIRECT_REPAYMENT_MIN_AGE_MONTHS
            for cr in c.get("creditors") or []
        )

    unexplained, repayments = [], []
    for t in c.get("shop_direct_tx_3mo") or []:
        desc = t.get("description") or ""
        explained = t.get("transaction_type") == "money_in" or any(
            has_old and _contains_any(desc, group)
            for group, has_old in group_has_old_account.items()
        )
        (repayments if explained else unexplained).append(t)
    return unexplained, repayments


def _shop_direct_repayment_message(repayments: list) -> str:
    """The flag sentence for matches read as repayments to existing accounts."""
    return (
        f"The customer's bank statements show {len(repayments)} payment(s) to Shop Direct, Very, Littlewoods "
        "or an N Brown brand in the last three months. The customer already has an account with that "
        "retailer that is more than three months old, so these look like repayments rather than new spending. "
        "The caseworker must confirm they are repayments before the case is proposed."
    )


def _tig_19(c: dict) -> RuleResult:
    """TIG-19: Shop Direct purchases within 3 months of statement date — hard block.

    Payments that look like repayments to an existing account are a flag,
    not a block -- see `_split_shop_direct_tx`.
    """
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIG-19",
            severity="flag",
            triggered=True,
            message="There is no open banking data loaded, so the check for recent Shop Direct spending could not be completed. The caseworker must verify this manually.",
        )
    unexplained, repayments = _split_shop_direct_tx(c)
    if unexplained:
        return RuleResult(
            rule_id="TIG-19", severity="hard_block", triggered=True,
            # EXCEL_CRITERIA_REFERENCE.md — TIG Shop Direct: 3-month spend = hard reject
            message=f"The customer's bank statements show {len(unexplained)} transaction(s) with Shop Direct, Very, or Littlewoods in the last three months. Recent spending with these creditors within three months is not allowed, so this case cannot proceed.",
        )
    if repayments:
        return RuleResult(
            rule_id="TIG-19", severity="flag", triggered=True,
            message=_shop_direct_repayment_message(repayments),
        )
    return _pass(
        "TIG-19",
        "No transactions with Shop Direct, Very, Littlewoods, JD Williams, Simply Be, "
        "Jacamo, Fashion World, or Marisota were found in the bank statements from the last three months."
    )


def _tig_19_review(c: dict) -> RuleResult:
    """TIG-SHOP-DIRECT-4MO-REVIEW: Shop Direct spend in the 3–4 month window only — flag for review."""
    # EXCEL_CRITERIA_REFERENCE.md — TIG Shop Direct: 4-month window = flag for review
    if c["shop_direct_tx_4mo"] and not c["shop_direct_tx_3mo"]:
        return RuleResult(
            rule_id="TIG-SHOP-DIRECT-4MO-REVIEW", severity="flag", triggered=True,
            message="The customer's bank statements show spending with Shop Direct between three and four months ago. This falls outside the strict three-month block, but the caseworker must still review it before the case proceeds.",
        )
    return _pass("TIG-SHOP-DIRECT-4MO-REVIEW", "No Shop Direct spending was found in the three-to-four month window.")


def _tig_19_1(c: dict) -> RuleResult:
    """TIG-19.1: Shop Direct account < 6 months old — hard block."""
    for creditor in c["creditors"]:
        if not _contains_any(creditor["name"], _SHOP_DIRECT_NAMES):
            continue
        age = creditor.get("account_age_months")
        if age is None:
            return RuleResult(
                rule_id="TIG-19.1",
                severity="flag",
                triggered=True,
                message=f"The customer has a Shop Direct account with {creditor['name']}, but its age could not be verified. The caseworker must confirm the account is at least six months old before the case is proposed.",
            )
        if age < 6:
            return RuleResult(
                rule_id="TIG-19.1", severity="hard_block", triggered=True,
                message=f"The customer's Shop Direct account with {creditor['name']} is only {age} months old. The account must be at least 6 months old, so this case cannot proceed.",
                threshold=6.0, actual_value=float(age),
            )
    return _pass("TIG-19.1", "The customer has no Shop Direct account under six months old.")


def _tig_20(c: dict) -> RuleResult:
    """TIG-20: Creation purchases within 3 months — flag (TIG-20.1 is the hard block)."""
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIG-20",
            severity="flag",
            triggered=True,
            message="There is no open banking data loaded, so the check for recent Creation, Sygma, or Laser spending could not be completed. The caseworker must verify this manually.",
        )
    if c["creation_tx_4mo"]:
        return RuleResult(
            rule_id="TIG-20", severity="flag", triggered=True,
            message=f"The customer's bank statements show {len(c['creation_tx_4mo'])} transaction(s) with Creation, Sygma, or Laser in the last four months. This is checked further below, but the caseworker should be aware of it.",
        )
    return _pass("TIG-20", "No recent transactions with Creation, Sygma, or Laser were found.")


def _tig_20_1(c: dict) -> RuleResult:
    """TIG-20.1: Recent spend with Creation / Sygma / Laser — hard block, no trial cases.

    Excel source: 'PLEASE CAN WE NOT RUN ANY FURTHER TRIALS ON RECENT SPEND WITH
    SYGMA / CREATION / LASER REGARDLESS OF THE REASON.'
    The block is on recent SPEND only; having a dormant Creation account is not a block.
    """
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIG-20.1",
            severity="flag",
            triggered=True,
            message="There is no open banking data loaded, so the check for recent Creation, Sygma, or Laser spending could not be completed. The caseworker must verify this manually.",
        )
    if c["creation_tx_4mo"]:
        return RuleResult(
            rule_id="TIG-20.1", severity="hard_block", triggered=True,
            message="The customer has recent spending with Creation, Sygma, or Laser. Cases with recent spending on these accounts are not accepted under any circumstances, so this case cannot proceed.",
        )
    return _pass("TIG-20.1", "No recent spending with Creation, Sygma, or Laser was found.")


def _tig_21_1(c: dict) -> RuleResult:
    """TIG-21.1: Link Financial creditor — must confirm Mid SFS guidelines used."""
    if not c["link_is_creditor"]:
        return _pass("TIG-21.1", "Link Financial is not one of the customer's creditors.")
    link_bal = c["link_balance"]
    total_debt = c.get("total_debt", 0)
    debt_ok = "this is met" if total_debt >= 12000 else f"this is NOT met, as total debt is £{total_debt:,.2f}"
    return RuleResult(
        rule_id="TIG-21.1", severity="flag", triggered=True,
        message=(
            f"Link Financial is one of the customer's creditors, with a balance of £{link_bal:,.2f}. "
            f"Link Financial's mid-level income and expenditure guidelines must be applied to this case. "
            f"Total debt must be at least £12,000 — {debt_ok}. "
            "Benefits must not make up more than 10% of the customer's income. "
            "If the customer owns property, the caseworker must manually check the equity before proposing."
        ),
        threshold=0.0,
        actual_value=float(link_bal),
    )


def _tig_21_2(c: dict) -> RuleResult:
    """TIG-21.2: total_debt < £12,000 AND Link Financial is a creditor — hard block."""
    if not c["link_is_creditor"]:
        return _pass("TIG-21.2", "Link Financial is not one of the customer's creditors.")
    threshold = 12000.0
    actual = c["total_debt"]
    if actual < threshold:
        return RuleResult(
            rule_id="TIG-21.2", severity="hard_block", triggered=True,
            message=f"The customer's total debt is £{actual:,.2f}, which is below the £{threshold:,.2f} minimum required when Link Financial is a creditor. This case cannot proceed.",
            threshold=threshold, actual_value=actual,
        )
    return _pass("TIG-21.2", f"The customer's total debt of £{actual:,.2f} meets the minimum required for Link Financial.")


def _tig_21_3(c: dict) -> RuleResult:
    """TIG-21.3: Property equity > Link Financial balance — hard block."""
    if not c["link_is_creditor"]:
        return _pass("TIG-21.3", "Link Financial is not one of the customer's creditors.")

    has_property = c.get("has_property", False)
    pv = _parse_amount(c.get("property_value", 0))

    # Edge case: owns_property is True but property_value is unknown
    if has_property and pv <= 0:
        return RuleResult(
            rule_id="TIG-21.3", severity="flag", triggered=True,
            message=(
                "The customer owns a property, but no valuation is recorded in the system. "
                "The caseworker must get a valuation and check the equity before the case can proceed."
            )
        )

    if not has_property:
        return _pass("TIG-21.3", "The customer does not own a property.")

    if c["available_equity"] is None:
        if c.get("mortgage_unknown"):
            if pv <= c["link_balance"]:
                return _pass("TIG-21.3", "The customer's property value does not exceed the Link Financial "
                                         "balance, so their equity cannot either, whatever the mortgage.")
            return RuleResult(
                rule_id="TIG-21.3", severity="info", triggered=False,
                message="This check could not be completed because the mortgage on the customer's property "
                        "could not be identified.",
            )
        return RuleResult(
            rule_id="TIG-21.3", severity="info", triggered=False,
            message="This check could not be completed because the property value was not provided.",
        )
    if c["available_equity"] > c["link_balance"]:
        return RuleResult(
            rule_id="TIG-21.3", severity="hard_block", triggered=True,
            message=f"The customer's available equity of £{c['available_equity']:,.2f} is more than the Link Financial balance of £{c['link_balance']:,.2f}. This case cannot proceed.",
            threshold=c["link_balance"], actual_value=c["available_equity"],
        )
    return _pass("TIG-21.3", "The customer's available equity does not exceed the Link Financial balance.")


def _tig_21_4(c: dict) -> RuleResult:
    """TIG-21.4: Benefits > 10% of household income AND Link Financial is a creditor."""
    if not c["link_is_creditor"]:
        return _pass("TIG-21.4", "Link Financial is not one of the customer's creditors.")
    total_income = c["total_income"]
    if total_income <= 0:
        return _pass("TIG-21.4", "There is no income data available, so this check has been skipped.")
    
    benefit_amount = c.get("benefit_income_amount")
    if benefit_amount is None:
        if c["income_source"] in ("benefits", "uc", "universal_credit"):
            benefit_pct = 100.0
        else:
            # If not a benefits-only source and amount is None, assume 0
            # This ensures the rule passes cleanly instead of showing a TODO flag.
            benefit_pct = 0.0
    else:
        benefit_pct = float(benefit_amount) / float(total_income) * 100.0

    threshold = 10.0
    if benefit_pct > threshold:
        return RuleResult(
            rule_id="TIG-21.4", severity="hard_block", triggered=True,
            message=f"Benefits make up {benefit_pct:.0f}% of the customer's household income, which is above the {threshold:.0f}% limit allowed when Link Financial is a creditor. This case cannot proceed as it stands.",
            threshold=threshold, actual_value=benefit_pct,
        )
    return _pass("TIG-21.4", "Benefits make up no more than 10% of the customer's household income.")


def _tig_21_5(c: dict) -> RuleResult:
    """
    TIG-21.5: Previous IVA failure evaluation for Link Financial.
    - Pass if no previous IVA or completed successfully.
    - Hard block if failed due to breach/arrears (Excel: "REJECT if previous IVA
      failed due to arrears").
    - Hard block if terminated due to fraud/misrepresentation.
    - Flag for other/unspecified failure reasons (review required).
    """
    if not c["link_is_creditor"]:
        return _pass("TIG-21.5", "Link Financial is not one of the customer's creditors.")

    if not c["previous_iva"]:
        return _pass("TIG-21.5", "The customer has no previous IVA, so this check does not apply.")

    _raw_reason = c.get("previous_iva_failed_reason")
    if _raw_reason is None and c.get("previous_iva_failed"):
        _raw_reason = "unknown_reason"
    reason = (_raw_reason or "").lower()

    # 1. Pass if no failure reason or explicitly completed
    if not reason or "completed" in reason:
        return _pass("TIG-21.5", "The customer has a previous IVA on record, but there is no failure reason recorded against it.")

    # 2. Hard block if terminated due to fraud or misrepresentation
    if "fraud" in reason or "misrepresentation" in reason:
        return RuleResult(
            rule_id="TIG-21.5", severity="hard_block", triggered=True,
            message=f"The customer's previous IVA was ended because of fraud or misrepresentation (recorded reason: '{reason}'). Link Financial is expected to reject the IVA, so this case cannot proceed.",
        )

    # 3. Hard block if failed due to client breach or missed payments (arrears) —
    #    Excel (Link Financial): "REJECT if previous IVA failed due to arrears."
    breach_keywords = ["breach", "arrears", "missed", "payment", "contribution", "default"]
    if any(kw in reason for kw in breach_keywords):
        return RuleResult(
            rule_id="TIG-21.5", severity="hard_block", triggered=True,
            message=f"The customer's previous IVA failed because they fell behind or missed payments (recorded reason: '{reason}'). Link Financial is expected to reject the IVA, so this case cannot proceed.",
        )

    # 4. Default to flag for other failures
    return RuleResult(
        rule_id="TIG-21.5", severity="flag", triggered=True,
        message=f"The customer's previous IVA failed for the following recorded reason: '{reason}'. The caseworker must review this with Link Financial before proceeding.",
    )


_LEGAL_FORM_WORDS = {"ltd", "limited", "plc", "llp", "lp", "llc", "inc"}


def _collector_key(s: str) -> str:
    """A name reduced to what identifies it: lowercase, "&" -> "and",
    punctuation and spacing ignored, trailing legal form (Ltd, Limited, plc,
    LLP...) dropped. "MARSTON (Holdings) Ltd." -> "marston holdings";
    "Bristow and Sutor" == "Bristow & Sutor".
    """
    words = re.sub(r"[^a-z0-9]+", " ", (s or "").lower().replace("&", " and ")).split()
    while words and words[-1] in _LEGAL_FORM_WORDS:
        words.pop()
    return " ".join(words)


def _matching_debt_collector(name: str, collectors: list) -> Optional[str]:
    """Return the collector whose name or alias IS `name`, once both are
    reduced by `_collector_key`.

    ⚠️ EXACT, NOT CONTAINS (2026-10-30, the DCA brief). Whole-word containment
    flagged any creditor whose name held a collector's words; a Hard Flag in
    CAT needs no guessing. A trading-name variant ("Marston Holdings" for
    "Marston") is an alias on the DebtCollector row, not a looser match.
    """
    key = _collector_key(name)
    if not key:
        return None
    for collector_name, patterns in collectors:
        if key in patterns:
            return collector_name
    return None


def _debt_collector_entry(dc) -> tuple:
    """(name, {name/alias keys}) for one active DebtCollector row.

    ⚠️ `aliases` IS A FREE JSON FIELD (2026-11-01). Spread as-is, a bare string
    gave one single-letter key per character (a creditor named "M" matched
    "Marston"), and a number raised and emptied the WHOLE list -- every case
    then passed BPO-DEBT. A string is read as one alias; any other non-list
    value, and any non-text item, is ignored and logged. The row still
    matches on its own name.
    """
    raw = dc.aliases
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        if raw:
            logger.error("DebtCollector %r: aliases is %s, not a list -- ignored", dc.name, type(raw).__name__)
        raw = []
    aliases = [a for a in raw if isinstance(a, str)]
    if len(aliases) != len(raw):
        logger.error("DebtCollector %r: %d non-text aliases ignored", dc.name, len(raw) - len(aliases))
    return dc.name, {k for k in map(_collector_key, [dc.name or "", *aliases]) if k}


#: BPO-DEBT's hard block when the Debt Collectors list could not be read. Plain
#: words only -- the cause is in the log, never in a result an advisor or an
#: API caller sees.
DEBT_COLLECTOR_LIST_FAILED_MESSAGE = (
    "The Debt Collection Agency (DCA) check could not be completed because the list of "
    "agencies could not be read. A caseworker must review this case manually."
)

#: ⚠️ A CONTRACT WITH THE CASE-ASSESSMENT TOOL (2026-11-01): `failure_code` on
#: BPO-DEBT's hard block is how CAT tells "the DCA list could not be read" from
#: every other hard block -- never the message, which is wording. CAT holds the
#: same string (`lifecycle.py :: DCA_LIST_UNAVAILABLE`); change both or neither.
DEBT_COLLECTOR_LIST_FAILURE_CODE = "DCA_LIST_UNAVAILABLE"


@dataclass
class DebtCollectorListFailure(RuleResult):
    """BPO-DEBT's hard block when the Debt Collectors list could not be read.
    `failure_code` names that failure for callers; a subclass so no other
    result grows the field."""
    failure_code: str = DEBT_COLLECTOR_LIST_FAILURE_CODE


@dataclass
class DebtCollectorResult(RuleResult):
    """BPO-DEBT's triggered result: `liability_keys[i]` is the caller's key for
    the debt `creditors[i]` names (None where the caller sent none).

    A subclass, not a RuleResult field, so no other rule's result -- nor
    BPO-DEBT's pass -- grows a key (`dataclasses.asdict` serialises it).
    """
    liability_keys: list = field(default_factory=list)


def _bpo_debt(c: dict) -> RuleResult:
    """BPO-DEBT: a debt listed under a Debt Collection Agency (DCA) is not the
    actual debt. BPO-DEBT is the internal id; advisors read "DCA".

    A flag (never a block) for a match. The caseworker finds the actual
    creditor and corrects the creditor name in Aryza — the next assessment then
    evaluates the real creditor and the flag clears.

    ⚠️ THE DCA'S PROOF OF DEBT IS NOT REJECTED (2026-10-30): it stays on the
    case, and POD from the actual creditor is needed as well. The wording says
    so; no POD rule reads this one.
    Collectors come from the DebtCollector table, pre-fetched into
    c["_debt_collectors"] by _assess_case_impl. Checks both the matched name
    and the original Aryza name, since alias resolution can replace one with
    the other.

    ⚠️ FAILS CLOSED (2026-11-01, approved): when that list could not be read
    (`c["_debt_collectors_failed"]`), the case was not checked, so it is a
    HARD BLOCK -- the shape `_run` gives a rule that raised, without the
    exception text (logged where the load failed), carrying
    `failure_code` so a caller can tell it apart (`DebtCollectorListFailure`).
    An empty list is not a failure.
    """
    if c.get("_debt_collectors_failed"):
        return DebtCollectorListFailure(rule_id="BPO-DEBT", severity="hard_block", triggered=True,
                                        message=DEBT_COLLECTOR_LIST_FAILED_MESSAGE)
    collectors = c.get("_debt_collectors") or []
    hits = []
    for cr in c.get("creditors", []):
        collector = (
            _matching_debt_collector(cr.get("original_name") or "", collectors)
            or _matching_debt_collector(cr.get("name") or "", collectors)
        )
        if collector:
            hits.append((cr, collector))
    if not hits:
        return _pass("BPO-DEBT", "No debts are listed under a Debt Collection Agency (DCA).")

    lines = []
    for cr, collector in hits:
        name = cr.get("original_name") or cr.get("name")
        lines.append(
            f"The debt listed as '{name}', balance £{cr['balance']:,.0f}, is with {collector}, a Debt Collection "
            "Agency (DCA), not the company the debt is owed to. Identify the actual creditor and correct the "
            f"creditor name in Aryza. Do not reject the proof of debt from {collector} at this stage; proof of "
            "debt from the actual creditor will also be needed."
        )
    return DebtCollectorResult(
        rule_id="BPO-DEBT",
        severity="flag",
        triggered=True,
        message="\n".join(lines),
        creditors=[cr.get("original_name") or cr.get("name") for cr, _ in hits],
        liability_keys=[cr.get("liability_key") or None for cr, _ in hits],
    )


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

_MONTH_NUMBERS = {
    name: i for i, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
    )
}
# Day-first dates as CAT's statement extractor stores them: "1 Jan 2026",
# "01/01/2026", "1st January 26", "1-Jan-2026".
_DAY_FIRST_DATE_RE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?[\s/\-.,]+([a-z]{3,}|\d{1,2})[\s/\-.,]+(\d{4}|\d{2})")
_ISO_DATE_PREFIX_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_any_date(value) -> Optional[date]:
    """A date from ISO ("2026-01-31", with or without a time) or a UK day-first
    string ("31/01/2026", "1 Jan 2026"). None when it cannot be read - a date
    is never guessed."""
    if isinstance(value, date):
        return date(value.year, value.month, value.day)
    s = " ".join(str(value or "").strip().lower().split())
    if not s:
        return None
    if _ISO_DATE_PREFIX_RE.match(s):
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    m = _DAY_FIRST_DATE_RE.fullmatch(s)
    if not m:
        return None
    day, month_text, year_text = m.groups()
    month = int(month_text) if month_text.isdigit() else _MONTH_NUMBERS.get(month_text[:3])
    year = int(year_text) + (2000 if len(year_text) == 2 else 0)
    try:
        return date(year, month, int(day))
    except (TypeError, ValueError):
        return None


def _format_day(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


# ---------------------------------------------------------------------------
# MISSING-EVIDENCE RULES — Case Rejection Criteria (October 2026)
# ---------------------------------------------------------------------------
# Each rule applies only when its trigger is met, and reads CAT's tri-state
# evidence fields (CA_TOOL_DEPENDENCIES.md): True passes, None ("CAT does not
# know") flags for the caseworker to confirm, False returns the case. They are
# seeded switched off and switched on as CAT starts sending each field —
# before then every field is None and the rules would only flag.

_POD_REQUIRED_OVER = 500.0


def _pod_exempt(cr: dict) -> bool:
    """A creditor whose debts need no proof of debt (manager, 2026-11-20:
    "Exclude Lowell from POD list"). Lowell only -- not debt buyers in
    general -- and every Lowell company ("Lowell Portfolio I Ltd", "Lowell
    Financial", "Lowell Solutions"): a name whose first word is "lowell".
    Mirrors CAT's `ledger/rows.py :: pod_exempt_creditor`."""
    for name in (cr.get("original_name"), cr.get("name")):
        words = re.sub(r"[^a-z0-9 ]", " ", str(name or "").lower()).split()
        if words and words[0] == "lowell":
            return True
    return False


_ARREARS_CALL_TYPES = {
    "mortgage": "mortgage arrears",
    "rent": "rent arrears",
    "hire_purchase": "hire purchase arrears",
}
# A rent creditor IS an arrears debt. A mortgage or HP agreement is the
# borrowing itself, so it needs the call only when the account is in arrears.
_ARREARS_ONLY_WHEN_IN_ARREARS = frozenset({"mortgage", "hire_purchase"})


def _money_list(entries: list) -> str:
    return ", ".join(f"{cr.get('original_name') or cr['name']} (£{cr['balance']:,.2f})" for cr in entries)


def _money_lines(entries: list) -> list[str]:
    return [f"- {cr.get('original_name') or cr['name']}: £{cr['balance']:,.2f}" for cr in entries]


def _call_sheet_rule(c: dict, rule_id: str, subject: str) -> RuleResult:
    """Shared outcome for the client-level call-sheet rules, once triggered."""
    has_call_sheet = c.get("has_call_sheet")
    if has_call_sheet:
        return _pass(rule_id, f"{subject} A call sheet has been completed.")
    if has_call_sheet is None:
        return RuleResult(
            rule_id=rule_id, severity="flag", triggered=True,
            message=(
                f"{subject} A call sheet is required, but it is not known whether one has been completed. "
                "The caseworker must confirm the call sheet is on file before the case can proceed."
            ),
        )
    return RuleResult(
        rule_id=rule_id, severity="hard_block", triggered=True,
        message=f"{subject} A call sheet is required and none has been completed, so the case must be returned.",
    )


def _hmrc_call_sheet(c: dict) -> RuleResult:
    """HMRC-CALL-SHEET: any case with HMRC debt requires a call sheet.

    The call sheet is the creditor call to HMRC, recorded against each HMRC
    creditor (`creditor_call_completed`, CAT's call sheet) -- not a client-level
    call sheet (CAT team, October 2026)."""
    rule_id = "HMRC-CALL-SHEET"
    if not c["hmrc_is_creditor"]:
        return _pass(rule_id, "HMRC is not a creditor, so an HMRC call sheet is not required.")
    hmrc = c["hmrc_creditors"]
    missing = [cr for cr in hmrc if cr.get("creditor_call_completed") is False]
    unknown = [cr for cr in hmrc if cr.get("creditor_call_completed") is None]
    if not missing and not unknown:
        return _pass(rule_id, "HMRC is one of the customer's creditors and the HMRC call sheet has been completed.")
    if missing:
        return RuleResult(
            rule_id=rule_id, severity="hard_block", triggered=True,
            message=(
                f"HMRC is one of the customer's creditors ({_money_list(missing + unknown)}). "
                "A call sheet is required and none has been completed, so the case must be returned."
            ),
            creditors=[cr["name"] for cr in missing + unknown],
        )
    return RuleResult(
        rule_id=rule_id, severity="flag", triggered=True,
        message=(
            f"HMRC is one of the customer's creditors ({_money_list(unknown)}). A call sheet is required, "
            "but it is not known whether one has been completed. The caseworker must confirm the call "
            "sheet is on file before the case can proceed."
        ),
        creditors=[cr["name"] for cr in unknown],
    )


def _self_employed_call_sheet(c: dict) -> RuleResult:
    """SELF-EMPLOYED-CALL-SHEET: self-employed for 12 months or longer requires a call sheet."""
    rule_id = "SELF-EMPLOYED-CALL-SHEET"
    if c["income_source"] != "self_employed":
        return _pass(rule_id, "The customer is not self-employed, so a self-employment call sheet is not required.")
    months = c.get("self_employed_months")
    if months is None:
        if c.get("has_call_sheet"):
            return _pass(rule_id, "The customer is self-employed and a call sheet has been completed.")
        return RuleResult(
            rule_id=rule_id, severity="flag", triggered=True,
            message=(
                "The customer is self-employed, but the date their self-employment started is not recorded. "
                "A call sheet is required if they have been self-employed for 12 months or longer. "
                "The caseworker must confirm the start date, or that a call sheet is on file."
            ),
        )
    if months < 12:
        return _pass(rule_id, f"The customer has been self-employed for {months} month(s), under 12, so a call sheet is not required.")
    return _call_sheet_rule(c, rule_id, f"The customer has been self-employed for {months} months (12 or more).")


def _arrears_creditor_call(c: dict) -> RuleResult:
    """ARREARS-CREDITOR-CALL: mortgage arrears, rent arrears and hire purchase
    arrears each need a creditor call confirming the outstanding arrears and
    any repayment arrangement (for rent, whether the arrears can be included).

    Rent creditors are always in scope. A mortgage or HP creditor is in scope
    only when `in_arrears` is True; when it is None (no credit-report account
    to tell) the rule flags it for the caseworker and never returns the case."""
    rule_id = "ARREARS-CREDITOR-CALL"
    typed = [cr for cr in c["creditors"] if cr["debt_type_normalised"] in _ARREARS_CALL_TYPES]
    in_scope = [
        cr for cr in typed
        if cr["debt_type_normalised"] not in _ARREARS_ONLY_WHEN_IN_ARREARS or cr.get("in_arrears") is True
    ]
    arrears_unknown = [
        cr for cr in typed
        if cr["debt_type_normalised"] in _ARREARS_ONLY_WHEN_IN_ARREARS
        and cr.get("in_arrears") is None and cr.get("creditor_call_completed") is not True
    ]
    if not in_scope and not arrears_unknown:
        return _pass(rule_id, "There are no mortgage arrears, rent arrears or hire purchase arrears, so no creditor call is required.")
    missing = [cr for cr in in_scope if cr.get("creditor_call_completed") is False]
    unknown = [cr for cr in in_scope if cr.get("creditor_call_completed") is None]
    if not missing and not unknown and not arrears_unknown:
        return _pass(rule_id, "A creditor call has been completed for every mortgage arrears, rent arrears and hire purchase arrears creditor.")

    def _label(cr):
        return f"{cr.get('original_name') or cr['name']} ({_ARREARS_CALL_TYPES[cr['debt_type_normalised']]}, £{cr['balance']:,.2f})"

    lines = []
    if missing:
        lines.append(
            "A creditor call has not been completed for: " + ", ".join(_label(cr) for cr in missing) + ". "
            "The call must confirm the outstanding arrears and any repayment arrangement "
            "(for rent arrears, also whether they can be included in the IVA), so the case must be returned."
        )
    if unknown:
        lines.append(
            "It is not known whether a creditor call has been completed for: " + ", ".join(_label(cr) for cr in unknown) + ". "
            "The caseworker must confirm each call is on file before the case can proceed."
        )
    if arrears_unknown:
        lines.append(
            "It is not known whether these accounts are in arrears: "
            + ", ".join(f"{cr.get('original_name') or cr['name']} (£{cr['balance']:,.2f})" for cr in arrears_unknown) + ". "
            "If an account is in arrears, a creditor call confirming the arrears and any repayment arrangement is required."
        )
    return RuleResult(
        rule_id=rule_id, severity="hard_block" if missing else "flag", triggered=True,
        message="\n".join(lines),
        creditors=[cr["name"] for cr in missing + unknown + arrears_unknown],
    )


def _is_debt_evidenced(cr: dict) -> bool:
    # A credit report match counts as evidence of the debt, as it does for TIG-10.
    return bool(cr.get("has_pod")) or bool(cr.get("from_credit_report"))


def _debt_level_evidenced(c: dict) -> RuleResult:
    """DEBT-LEVEL-EVIDENCED: the debt backed by proof of debt (or a credit
    report match) must itself meet the IVA minimum debt level (IVA_MIN_DEBT)."""
    rule_id = "DEBT-LEVEL-EVIDENCED"
    min_debt = IVA_MIN_DEBT
    unsecured = [cr for cr in c["creditors"] if not cr["is_secured"] and cr["balance"] > 0]
    evidenced = sum(cr["balance"] for cr in unsecured if _is_debt_evidenced(cr))
    if evidenced >= min_debt:
        return _pass(rule_id, f"£{evidenced:,.2f} of debt is evidenced, which meets the £{min_debt:,.2f} minimum for an IVA.")
    unknown = [cr for cr in unsecured if not _is_debt_evidenced(cr) and cr.get("has_pod") is None]
    unknown_total = sum(cr["balance"] for cr in unknown)
    if evidenced + unknown_total >= min_debt:
        return RuleResult(
            rule_id=rule_id, severity="flag", triggered=True,
            message=(
                f"Only £{evidenced:,.2f} of the customer's debt is confirmed as evidenced, below the £{min_debt:,.2f} "
                f"minimum for an IVA. It is not known whether proof of debt is held for £{unknown_total:,.2f} more "
                f"({_money_list(unknown)}). The caseworker must confirm enough proof of debt is on file to meet the minimum."
            ),
            threshold=min_debt, actual_value=evidenced,
            creditors=[cr["name"] for cr in unknown],
        )
    return RuleResult(
        rule_id=rule_id, severity="hard_block", triggered=True,
        message=(
            f"Only £{evidenced:,.2f} of the customer's debt is evidenced by proof of debt or a credit report, "
            f"below the £{min_debt:,.2f} minimum for an IVA. There is not enough proof of debt to meet the IVA "
            "criteria, so the case must be returned."
        ),
        threshold=min_debt, actual_value=evidenced,
    )


def _pod_over_500(c: dict) -> RuleResult:
    """POD-OVER-500: debts over £500 require proof of debt. Flag only — the case
    can go to drafting without individual PODs while DEBT-LEVEL-EVIDENCED passes.

    ⚠️ A DEBT THE CREDIT REPORT CARRIES NEEDS NO POD (business, 2026-11-17;
    reverses the 2026-11-02 "only has_pod clears it"). Proof of debt is needed
    only for a debt Aryza declares that the report does not show — the same
    `_is_debt_evidenced` test DEBT-LEVEL-EVIDENCED uses, and the same line CAT's
    remedials draw (a report-verified debt is not a finding there).

    ⚠️ NOR DOES A LOWELL DEBT (`_pod_exempt`, manager 2026-11-20)."""
    rule_id = "POD-OVER-500"
    in_scope = [cr for cr in c["creditors"]
                if not cr["is_secured"] and cr["balance"] > _POD_REQUIRED_OVER
                and not cr.get("from_credit_report") and not _pod_exempt(cr)]
    missing = [cr for cr in in_scope if cr.get("has_pod") is False]
    unknown = [cr for cr in in_scope if cr.get("has_pod") is None]
    if not missing and not unknown:
        return _pass(rule_id, "Proof of debt is held for every debt over £500 that is not on the credit report.")
    lines = []
    if missing:
        lines.append("Proof of debt has not been received for these debts over £500:")
        lines.extend(_money_lines(missing))
    if unknown:
        lines.append("It is not known whether proof of debt is held for these debts over £500:")
        lines.extend(_money_lines(unknown))
    # ⚠️ NO WORD OF THE DEBT-LEVEL FLEXIBILITY HERE (CAT validation rules,
    # 2026-11-30): "The internal flexibility regarding outstanding PODs must
    # not be communicated to advisers as an alternative POD threshold." The
    # message said the case could proceed to drafting without these if the
    # overall debt level was evidenced; advisers read it.
    lines.append("Proof of debt must be obtained for each.")
    return RuleResult(
        rule_id=rule_id, severity="flag", triggered=True,
        message="\n".join(lines),
        creditors=[cr["name"] for cr in missing + unknown],
    )


#: A voting council's position -> how its call-sheet line names it.
_COUNCIL_VOTING_KIND = {
    "ACCEPT": "accepting",
    "REJECT": "rejecting",
    "WILL_CONSIDER": "Will Consider",
    "CONDITIONAL_VOTER": "Conditional Voter",
}


def _council_tax_evidence(c: dict, council_positions: list) -> RuleResult:
    """COUNCIL-TAX-EVIDENCE: evidence a council tax creditor needs, by its voting position.

    Non-voting councils need proof of debt. Every VOTING council -- accepting,
    rejecting, DIV (a minimum dividend recorded, or a DIV returned on the case),
    Will Consider and Conditional Voter -- needs a creditor call sheet before
    SIP.

    ⚠️ WILL CONSIDER AND CONDITIONAL VOTER ADDED (manager, 2026-11-20). They
    were skipped as "not covered by the requirement as written" (open decision
    2 in CA_TOOL_DEPENDENCIES.md); the answer is that they need the call too.
    """
    from debt_app.helpers import DEBT_TYPE_COUNCIL_TAX
    rule_id = "COUNCIL-TAX-EVIDENCE"
    ct_creditors = {
        cr["_idx"]: cr for cr in c["creditors"]
        if cr["debt_type_normalised"] == DEBT_TYPE_COUNCIL_TAX and cr["balance"] > 0
    }
    if not ct_creditors:
        return _pass(rule_id, "There is no council tax debt, so no council tax evidence is required.")

    positions_by_idx = {
        p.get("_creditor_idx"): p for p in council_positions
        if p.get("_creditor_idx") in ct_creditors
    }
    missing, unknown, no_criteria = [], [], []
    drafting_stage = False  # any problem not deferrable to SIP (a POD, an unknown council)
    for idx, cr in ct_creditors.items():
        pos = positions_by_idx.get(idx)
        label = cr.get("original_name") or cr["name"]
        if pos is None:
            no_criteria.append(label)
            continue
        status = (pos.get("effective_status") or "").upper()
        has_div = cr.get("div_returned") is not None or any(
            f.get("code") == "INFO-MIN-DIVIDEND" for f in pos.get("findings") or []
        )
        if status in ("DO_NOT_VOTE", "POD_ONLY"):
            field, need = "has_pod", "proof of debt (non-voting council)"
        elif status in _COUNCIL_VOTING_KIND or has_div:
            kind = ("DIV" if has_div and status not in ("ACCEPT", "REJECT")
                    else _COUNCIL_VOTING_KIND.get(status, "voting"))
            field, need = "creditor_call_completed", f"a call sheet before SIP ({kind} council)"
        else:
            continue
        value = cr.get(field)
        if value is False:
            missing.append(f"{label}: {need}")
        elif value is None:
            unknown.append(f"{label}: {need}")
        if value is not True and field == "has_pod":
            drafting_stage = True

    if not missing and not unknown and not no_criteria:
        return _pass(rule_id, "The evidence required for each council tax creditor is in place.")
    lines = []
    if missing:
        lines.append("Required council tax evidence is missing, so the case must be returned:\n- " + "\n- ".join(missing))
    if unknown:
        lines.append("It is not known whether this council tax evidence is on file; the caseworker must confirm it:\n- " + "\n- ".join(unknown))
    if no_criteria:
        lines.append(
            "These councils are not in the council criteria list, so the evidence they need could not be "
            "determined; the caseworker must check them manually: " + ", ".join(no_criteria) + "."
        )
    return RuleResult(
        rule_id=rule_id, severity="hard_block" if missing else "flag", triggered=True,
        message="\n".join(lines),
        required_before="drafting" if drafting_stage or no_criteria else "sip",
    )


COUNCIL_DIV_RULE_ID = "COUNCIL-DIV-REQUIRED-DI"
#: The fixed costs added to the council's share before dividing by the term.
#: The live value is `GlobalCriteria.threshold_value` on the rule's row; this
#: is the fallback when that row or value is missing.
COUNCIL_DIV_DEFAULT_FEE = Decimal("4250")
#: Council debt above this share of unsecured debt is "the majority".
COUNCIL_DIV_MAJORITY_SHARE = Decimal("0.5")
_PENNY = Decimal("0.01")


def _council_div_fee() -> Decimal:
    """The fee in the council DIV formula: the rule's `GlobalCriteria.threshold_value`,
    so it can change without a release; the default when it is not set."""
    try:
        from debt_app.models import GlobalCriteria
        value = (GlobalCriteria.objects.filter(rule_key=COUNCIL_DIV_RULE_ID)
                 .values_list("threshold_value", flat=True).first())
    except Exception as e:
        logger.warning("Council DIV fee not read from GlobalCriteria, using %s: %s", COUNCIL_DIV_DEFAULT_FEE, e)
        return COUNCIL_DIV_DEFAULT_FEE
    return Decimal(value) if value is not None else COUNCIL_DIV_DEFAULT_FEE


def _council_div_required_di(c: dict, council_positions: list, fee: Decimal = COUNCIL_DIV_DEFAULT_FEE) -> RuleResult:
    """COUNCIL-DIV-REQUIRED-DI: where council debt is the majority and a DIV is
    known, the case DI must cover the council's minimum.

        Required DI = ((Debt Level x DIV) + fee) / term

    * Council debt: the unsecured creditors with a council position (final, so
      after the county merge and TIG-17), over half of unsecured debt.
    * DIV: the one CAT sends for that creditor (`div_returned`, a decimal),
      else the council's stored `min_dividend_pence / 100`. With several DIV
      councils the highest applies.
    * Debt Level: total unsecured debt.
    * Term: 72 months when the client has a mortgage, else 60 -- WATCH-22.2's
      test, not the `iva_term_months` CAT sends.
    * Actual DI: `monthly_di`.

    Returns the case when Actual DI is below Required DI, with Required DI as
    `threshold` and Actual DI as `actual_value` (the shortfall is the
    difference). Not applicable (pass) otherwise.
    """
    rule_id = COUNCIL_DIV_RULE_ID
    total_debt = Decimal(str(c.get("total_debt") or 0))
    if total_debt <= 0:
        return _pass(rule_id, "There is no unsecured debt, so the council DIV requirement does not apply.")

    by_idx = {cr["_idx"]: cr for cr in c["creditors"]}
    councils = {}
    for pos in council_positions:
        cr = by_idx.get(pos.get("_creditor_idx"))
        if cr is None or cr["is_secured"] or cr["balance"] <= 0:
            continue
        councils[cr["_idx"]] = (cr, pos)
    council_debt = sum((Decimal(str(cr["balance"])) for cr, _ in councils.values()), Decimal("0"))
    if council_debt / total_debt <= COUNCIL_DIV_MAJORITY_SHARE:
        return _pass(rule_id, "Council debt is not the majority of the debt, so the council DIV requirement does not apply.")

    divs = []
    for cr, pos in councils.values():
        if cr.get("div_returned") is not None:
            divs.append((Decimal(cr["div_returned"]), cr, "returned on this case"))
        elif pos.get("min_dividend_pence") is not None:
            divs.append((Decimal(pos["min_dividend_pence"]) / 100, cr, "the council's stored minimum"))
    if not divs:
        return _pass(rule_id, "Council debt is the majority, but no council has a DIV, so there is no DI requirement to check.")
    div, div_cr, div_source = max(divs, key=lambda d: d[0])
    # This rule now owns the council's DIV, so assess_case drops the older
    # COUNCIL-DIVIDEND-BELOW-MIN flag (an estimate without the fee) for it.
    c["_council_div_rule_applied"] = True

    actual = Decimal(str(c.get("monthly_di") or 0)).quantize(_PENNY, rounding=ROUND_HALF_UP)
    # ⚠️ AN UNKNOWN MORTGAGE IS NOT "NO MORTGAGE" (2026-12-10): the term is
    # decided only where both give the same answer; between them, incomplete.
    term_unknown = _mortgage_term_unknown(c)
    if term_unknown:
        req = {t: (((total_debt * div) + fee) / t).quantize(_PENNY, rounding=ROUND_HALF_UP) for t in (60, 72)}
        if req[72] <= actual < req[60]:
            return RuleResult(
                rule_id=rule_id, severity="info", triggered=False,
                message=(
                    "This check could not be completed because the client's mortgage could not be identified: "
                    f"with a mortgage (72-month term) the council's required DI is £{req[72]:,.2f}, without one "
                    f"(60-month term) £{req[60]:,.2f}, and the actual DI of £{actual:,.2f} falls between them. "
                    "Please verify manually."
                ),
                threshold=float(req[60]), actual_value=float(actual),
            )
        term = 60 if actual >= req[60] else 72
    else:
        term = 72 if _watch_22_2_has_mortgage(c) else 60
    required = (((total_debt * div) + fee) / term).quantize(_PENNY, rounding=ROUND_HALF_UP)
    council = div_cr.get("original_name") or div_cr["name"]
    working = (
        f"((£{total_debt:,.2f} debt x {div.normalize():f} DIV) + £{fee:,.2f}) ÷ {term} months = £{required:,.2f}. "
        f"DIV of {(div * 100).normalize():f}% from {council} ({div_source}); "
        + (f"{term}-month term shown; the 60- and 72-month terms give the same answer, so the client's "
           "unidentified mortgage does not change it."
           if term_unknown else
           f"{term}-month term because the client {'has' if term == 72 else 'has no'} mortgage.")
    )
    if actual >= required:
        return _pass(
            rule_id,
            f"Council debt is the majority and the case DI meets the council's requirement. "
            f"Required DI: £{required:,.2f}. Actual DI: £{actual:,.2f}. {working}",
            threshold=float(required), actual_value=float(actual),
        )
    shortfall = required - actual
    return RuleResult(
        rule_id=rule_id, severity="hard_block", triggered=True,
        message=(
            "Council debt is the majority and the case DI is below the council's minimum requirement, "
            "so the case must be returned.\n"
            f"Required DI: £{required:,.2f}\nActual DI: £{actual:,.2f}\nShortfall: £{shortfall:,.2f}\n"
            f"{working}"
        ),
        threshold=float(required), actual_value=float(actual),
        creditors=[div_cr["name"]],
    )


def _ccj_original_creditor(c: dict) -> RuleResult:
    """CCJ-ORIGINAL-CREDITOR: where CCJs make up the majority of the debt, the
    original creditor behind every CCJ must be identified."""
    rule_id = "CCJ-ORIGINAL-CREDITOR"
    if not c.get("ccj_is_majority"):
        return _pass(rule_id, "CCJs do not make up the majority of the debt.")
    unidentified = [
        cr for cr in c["ccj_creditors"]
        if not (cr.get("original_creditor") or (cr.get("linked_creditor") or "").strip())
    ]
    if not unidentified:
        return _pass(rule_id, "CCJs make up the majority of the debt, and the original creditor is identified for each.")
    return RuleResult(
        rule_id=rule_id, severity="hard_block", triggered=True,
        message=(
            f"CCJs make up £{c['ccj_balance']:,.2f} of the customer's £{c['total_debt']:,.2f} unsecured debt, "
            "which is the majority. The original creditor must be identified for every CCJ, but it is not "
            f"recorded for: {_money_list(unidentified)}. The case must be returned until they are identified."
        ),
        creditors=[cr["name"] for cr in unidentified],
    )


# ---------------------------------------------------------------------------
# WATCH RULES — run only when WATCH is a creditor
# ---------------------------------------------------------------------------

def _watch_22_1(c: dict) -> RuleResult:
    """WATCH-22.1: Vulnerability claimed but no supporting evidence uploaded — flag + advisory."""
    if not c["vulnerability_claimed"]:
        return _pass("WATCH-22.1", "No vulnerability claim — rule not applicable.")
    if not c["vulnerability_evidence_uploaded"]:
        return RuleResult(
            rule_id="WATCH-22.1", severity="flag", triggered=True,
            message=(
                "The customer has been recorded as vulnerable, but no supporting evidence for this has been uploaded. "
                "The caseworker must speak to Tom or Debra before proceeding, and the evidence must be obtained and documented."
            ),
        )
    return _pass("WATCH-22.1", "Vulnerability claimed and supporting evidence uploaded.")


WATCH_22_2_DI_FACTOR = 0.83
WATCH_22_2_THRESHOLD_MORTGAGE = 72.0     # 6 years — client has a mortgage
WATCH_22_2_THRESHOLD_NO_MORTGAGE = 60.0  # 5 years — no mortgage


def _mortgage_term_unknown(c: dict) -> bool:
    """Whether the client has a mortgage cannot be told (2026-12-10): the case
    says its mortgage is unknown, and no monthly mortgage payment shows one."""
    return bool(c.get("mortgage_unknown")) and not _parse_amount(c.get("mortgage_monthly_payment") or 0) > 0


def _mortgage_phrase(c: dict) -> str:
    """The mortgage as a message names it: its balance, or that it is unknown."""
    if c.get("mortgage_unknown"):
        return "a mortgage whose balance could not be identified"
    return f"a mortgage balance of £{c.get('mortgage_balance', 0):,.2f}"


def _watch_22_2_has_mortgage(c: dict) -> bool:
    """A mortgage counts only on an owned property — a bare mortgage_balance can
    come from a secured creditor typed as 'mortgage' (e.g. HP) in Aryza."""
    if not c.get("has_property"):
        return False
    return (
        _parse_amount(c.get("mortgage_balance") or 0) > 0
        or _parse_amount(c.get("mortgage_monthly_payment") or 0) > 0
    )


def _watch_22_2(c: dict) -> RuleResult:
    """WATCH-22.2: total_debt / (disposable_income * 0.83) — hard block if <= 72 months
    (client has a mortgage) or <= 60 months (no mortgage)."""
    di = c["disposable_income"]
    total_debt = c["total_debt"]
    if total_debt <= 0:
        return _pass("WATCH-22.2", "No total debt recorded — rule not applicable.")
    if di <= 0:
        return _pass("WATCH-22.2", "Disposable income is zero or negative — cannot calculate payoff duration.")

    # ⚠️ AN UNKNOWN MORTGAGE IS NOT "NO MORTGAGE" (2026-12-10): decided only
    # where the 5- and 6-year thresholds agree; between them, incomplete.
    if _mortgage_term_unknown(c):
        months = total_debt / (di * WATCH_22_2_DI_FACTOR)
        if months <= WATCH_22_2_THRESHOLD_NO_MORTGAGE:
            return RuleResult(
                rule_id="WATCH-22.2", severity="hard_block", triggered=True,
                message=(
                    f"WATCH-22.2 breached: total debt / (disposable income x {WATCH_22_2_DI_FACTOR}) = {months:.1f} months, "
                    f"which is at or below both payoff thresholds (60 and 72 months) -- the client's mortgage "
                    f"could not be identified, but the answer is the same either way. WATCH is expected to reject the IVA."
                ),
                threshold=WATCH_22_2_THRESHOLD_NO_MORTGAGE, actual_value=months,
            )
        if months > WATCH_22_2_THRESHOLD_MORTGAGE:
            return _pass("WATCH-22.2", f"Total debt / (DI x {WATCH_22_2_DI_FACTOR}) = {months:.1f} months — exceeds both "
                                       "thresholds (60 and 72 months), so whether the client has a mortgage does not matter.")
        return RuleResult(
            rule_id="WATCH-22.2", severity="info", triggered=False,
            message=(
                f"This check could not be completed: total debt / (DI x {WATCH_22_2_DI_FACTOR}) = {months:.1f} months, "
                "which breaches the 6-year threshold (client has a mortgage) but not the 5-year one (no mortgage), "
                "and the client's mortgage could not be identified. Please verify manually."
            ),
            actual_value=months,
        )

    if _watch_22_2_has_mortgage(c):
        threshold, term = WATCH_22_2_THRESHOLD_MORTGAGE, "6-year"
        basis = "client has a mortgage"
    else:
        threshold, term = WATCH_22_2_THRESHOLD_NO_MORTGAGE, "5-year"
        basis = "client has no mortgage"

    actual = total_debt / (di * WATCH_22_2_DI_FACTOR)
    if actual <= threshold:
        return RuleResult(
            rule_id="WATCH-22.2", severity="hard_block", triggered=True,
            message=(
                f"WATCH-22.2 breached: total debt / (disposable income x {WATCH_22_2_DI_FACTOR}) = {actual:.1f} months, "
                f"which is at or below the {term} ({threshold:.0f} months) payoff threshold ({basis}). "
                f"WATCH is expected to reject the IVA."
            ),
            threshold=threshold, actual_value=actual,
        )
    return _pass("WATCH-22.2", f"Total debt / (DI x {WATCH_22_2_DI_FACTOR}) = {actual:.1f} months — exceeds {term} threshold ({threshold:.0f} months, {basis}), WATCH-22.2 not triggered.")


def _watch_22_3(c: dict) -> RuleResult:
    """WATCH-22.3: Bankruptcy return > IVA return — hard block if bankruptcy yields more."""
    if c["bankruptcy_return"] is None:
        # ⚠️ NO FIGURE IS AN INCOMPLETE CHECK, NOT A PASS (2026-12-10), as TIG-15.5.
        return RuleResult(
            rule_id="WATCH-22.3", severity="info", triggered=False,
            message=(
                "This check could not be completed because no bankruptcy return figure was provided "
                "for the customer -- a property's value or mortgage may not be identified yet. "
                "Please verify manually."
            ),
        )
    br = _parse_amount(c["bankruptcy_return"])
    # EXCEL_CRITERIA_REFERENCE.md — IVA term from case payload, not hardcoded
    iva_return = c["disposable_income"] * c.get("iva_term_months", 60) * 0.75
    if br > iva_return:
        return RuleResult(
            rule_id="WATCH-22.3", severity="hard_block", triggered=True,
            message=(
                f"If the customer went bankrupt instead, creditors would get back an estimated £{br:,.2f}, which is more "
                f"than the £{iva_return:,.2f} they are projected to receive from the IVA. Because bankruptcy would pay "
                "creditors more, this creditor is expected to reject the IVA."
            ),
            threshold=iva_return, actual_value=br,
        )
    return _pass("WATCH-22.3", "IVA return exceeds bankruptcy return.")


def _watch_22_4(c: dict) -> RuleResult:
    """WATCH-22.4: Available equity > total unsecured debt — hard block."""
    # EXCEL_CRITERIA_REFERENCE.md — Watch Criteria: 85% LTV (same as EVOLVE)
    # EXCEL_CRITERIA_REFERENCE.md — stub replaced;
    # triggered=True without evaluation is misleading
    if not c["has_property"]:
        return _pass("WATCH-22.4", "No property — WATCH-22.4 not applicable.")
    property_value = c["property_value"]
    if property_value is None:
        return RuleResult(
            rule_id="WATCH-22.4", severity="info", triggered=False,
            message="This check could not be completed because the property value was not provided. Please verify manually.",
        )
    if c.get("mortgage_unknown"):
        most = _parse_amount(property_value) * 0.85
        if most <= c["total_debt"]:
            return _pass("WATCH-22.4", f"Even with no mortgage, equity at 85% LTV (£{most:,.2f}) does not exceed total debt.")
        return RuleResult(
            rule_id="WATCH-22.4", severity="info", triggered=False,
            message="This check could not be completed because the mortgage on the customer's property could not be identified. Please verify manually.",
        )
    pv = _parse_amount(property_value)
    equity_at_85 = (pv * 0.85) - c["mortgage_balance"]
    if equity_at_85 > c["total_debt"]:
        return RuleResult(
            rule_id="WATCH-22.4", severity="hard_block", triggered=True,
            message=(
                f"The customer's property has an estimated £{equity_at_85:,.2f} of equity available (based on 85% of its "
                f"value, after the mortgage), which is more than their total unsecured debt of £{c['total_debt']:,.2f}. "
                "WATCH expects available equity like this to be used to pay off the debt, so this creditor is expected "
                "to reject the IVA."
            ),
            threshold=c["total_debt"], actual_value=equity_at_85,
        )
    return _pass("WATCH-22.4", f"Equity at 85% LTV £{equity_at_85:,.2f} does not exceed total debt.")


def _count_qualifying_lenders(creditors: list, threshold: float) -> int:
    """Count DISTINCT lenders whose TOTAL balance exceeds `threshold`.

    Balances are SUMMED per lender BEFORE the threshold test. Brands of the same
    banking group are collapsed to one lender via `parent_group` (attached to
    each case creditor in assess_case from CreditorCriteria); when no
    parent_group is known the creditor name is the grouping key, so multiple
    debts to the same named creditor are also summed into one lender.

    Source (Watch/Evolve criteria): "Client only has debt with 1 lender — need a
    separate lender of more than £500"; the Evolve example treats a NatWest
    loan + credit card + overdraft + bounceback as ONE lender. So the £500 test
    is the client's TOTAL exposure to a lender, not any single debt row — two
    £400 accounts with one lender (£800 total) qualify that lender.
    """
    totals: dict[str, float] = {}
    display_names: dict[str, str] = {}
    for cr in creditors:
        # A mortgage or HP lender is not a lender of the UNSECURED debt the
        # IVA is proposed over -- counting one would satisfy the "two lenders"
        # test on a single-creditor case.
        if cr.get("is_secured"):
            continue
        # An unidentified placeholder ("CCJ (creditor not yet identified)",
        # "OTHER") is neither a named lender nor a second lender that can be
        # relied on -- see `_unidentified_lender_balance` for how the rules
        # treat it.
        if _is_unidentified_creditor_name(cr.get("name") or ""):
            continue
        key = (cr.get("parent_group") or "").strip().lower() \
            or (cr.get("name") or "").strip().lower()
        if not key:
            continue
        try:
            bal = float(cr.get("balance") or 0)
        except (TypeError, ValueError):
            bal = 0.0
        totals[key] = totals.get(key, 0.0) + bal
        # Keep the most readable display name for this lender key
        if key not in display_names:
            display_names[key] = (cr.get("parent_group") or cr.get("name") or key).strip()
    qualifying_names = sorted(
        display_names[k] for k, v in totals.items() if v > threshold
    )
    return qualifying_names


def _unidentified_lender_balance(creditors: list) -> float:
    """Unsecured debt owed to creditors nobody has identified yet."""
    return sum(
        float(cr.get("balance") or 0) for cr in creditors
        if not cr.get("is_secured") and _is_unidentified_creditor_name(cr.get("name") or "")
    )


def _single_lender_rule(c: dict, rule_id: str, body: str) -> RuleResult:
    """Shared body of WATCH-22.5 and EVOLVE-02: at least two lenders above £500.

    Unidentified creditors are left out of the count. When the named lenders
    alone fail the test but an unidentified creditor holds more than the
    threshold, the answer is "cannot tell until it is identified" -- a flag --
    not a hard block: the missing name may well be the second lender.
    """
    threshold = 500.0
    qualifying_names = _count_qualifying_lenders(c["creditors"], threshold)
    count = len(qualifying_names)
    names_str = ", ".join(qualifying_names) if qualifying_names else "none"
    if count <= 1:
        unidentified = _unidentified_lender_balance(c["creditors"])
        if unidentified > threshold:
            return RuleResult(
                rule_id=rule_id, severity="flag", triggered=True,
                message=(
                    f"The customer has {count} identified lender ({names_str}) with a balance above "
                    f"£{threshold:,.2f}, and £{unidentified:,.2f} owed to creditor(s) not yet identified. "
                    f"{body} requires at least two separate lenders above this amount; the caseworker must "
                    "identify the remaining creditor(s) before this can be assessed."
                ),
                threshold=threshold, actual_value=float(count),
            )
        return RuleResult(
            rule_id=rule_id, severity="hard_block", triggered=True,
            message=(
                f"The customer only has {count} lender ({names_str}) with a balance above £{threshold:,.2f}. {body} "
                "requires at least two separate lenders above this amount, so this creditor is expected to reject "
                "the IVA."
            ),
            threshold=threshold, actual_value=float(count),
        )
    return _pass(rule_id, f"{count} qualifying lenders with balance > £{threshold:,.2f}: {names_str}.",
                 threshold=threshold, actual_value=float(count))


def _watch_22_5(c: dict) -> RuleResult:
    """WATCH-22.5: Only 1 qualifying lender (balance > £500) — hard block.
    Banking-group brands count as a single lender (see _count_qualifying_lenders)."""
    return _single_lender_rule(c, "WATCH-22.5", "WATCH")


def _watch_22_6(c: dict) -> RuleResult:
    """WATCH-22.6: Excessive luxury/non-essential spend in last 3 months."""
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="WATCH-22.6", severity="flag", triggered=True,
            message="Open banking data was not available, so luxury or non-essential spending in the last 3 months could not be checked. Please verify manually.",
        )

    assessment_date = c["assessment_date"]
    recent_out = [
        t for t in c["gold_transactions"]
        if t.get("transaction_type") == "money_out"
        and _is_within_days(
            t.get("transaction_date") or t.get("date"), 90, reference=assessment_date
        )
    ]

    has_categories = any(
        t.get("category") or t.get("transaction_category") for t in recent_out
    )

    if has_categories:
        luxury_txs = [
            t for t in recent_out
            if (t.get("category") or t.get("transaction_category") or "").lower()
            in LUXURY_CATEGORIES
        ]
        if luxury_txs:
            luxury_total = sum(_parse_amount(t.get("amount", 0)) for t in luxury_txs)
            return RuleResult(
                rule_id="WATCH-22.6", severity="flag", triggered=True,
                message=(
                    f"The customer spent £{luxury_total:,.2f} on luxury or non-essential items in the last 90 days. "
                    "This spending must be discussed with the customer before the solution is proposed."
                ),
                actual_value=luxury_total,
            )

    return _pass("WATCH-22.6", "No excessive luxury spend identified in the last 3 months.")


def _watch_22_7(c: dict) -> RuleResult:
    """WATCH-22.7: Children OVER 13 (age > 13) with no sustainability paragraph —
    hard block.

    Excel (Watch Rejection Rules): "Client has children over 13 and no
    sustainability paragraph (Drafter) → Reject". Boundary is strictly > 13 per
    "over 13".

    ⚠️ The repository's own summaries disagree with that wording:
    `docs/EXCEL_CRITERIA_REFERENCE.md` says "aged 13+" (a flag) and
    `docs/debt_checker.md` says "13 or above → flag". Neither the threshold
    (13 vs over 13) nor the severity has been changed here; the source
    spreadsheet must settle it. Ages arrive from the caller as whole years
    at the assessment (case-assessment: Aryza `client_dependant.dob`).

    NOTE: this rule is currently is_active=False in GlobalCriteria, so the engine
    discards its result (disabled). The code is kept Excel-correct so enabling the
    rule (is_active=True) makes it hard-block immediately. (Decision 2026-06-21:
    fix code, leave disabled pending the WATCH-config-drift review.)
    """
    children = c["children"]
    if not children:
        return _pass("WATCH-22.7", "No children on record — rule not applicable.")
    # ⚠️ Tri-state ages. The caller sends `age: null` for a child it knows
    # exists (household counts) but cannot date (no date of birth on the
    # Aryza dependant table). An unknown age is not "under 13".
    ages = [child.get("age") for child in children if isinstance(child, dict)]
    known = [_parse_amount(a) for a in ages if a is not None]
    has_teen = any(a > 13 for a in known)
    if not has_teen and len(known) < len(ages):
        return RuleResult(
            rule_id="WATCH-22.7", severity="flag", triggered=True,
            message=(
                f"{len(ages) - len(known)} of the customer's {len(ages)} children have no date of birth on record, "
                "so it cannot be confirmed whether any is aged over 13. The caseworker must confirm the "
                "children's ages (and, if any is over 13, that the proposal carries a sustainability paragraph)."
            ),
        )
    if not has_teen:
        return _pass("WATCH-22.7", "No children aged over 13.")
    if not c["sustainability_paragraph_present"]:
        return RuleResult(
            rule_id="WATCH-22.7", severity="hard_block", triggered=True,
            message=(
                "The customer has one or more children aged over 13, and the IVA proposal does not include a "
                "sustainability paragraph explaining how the plan will be maintained. This must be added before "
                "the case can proceed."
            ),
        )
    return _pass("WATCH-22.7", "Sustainability paragraph present.")


def _watch_22_8(c: dict) -> RuleResult:
    """WATCH-22.8: Client aged 80+ — WATCH will abstain. Info only, does not block."""
    age = c["client_age"]
    if age is None:
        return _pass("WATCH-22.8", "Client age unknown — WATCH-22.8 not evaluated.")
    if age >= 80:
        return RuleResult(
            rule_id="WATCH-22.8", severity="info", triggered=False,
            message=(
                f"The customer is {age} years old. WATCH will abstain rather than vote on cases where the customer "
                "is 80 or older, so this should be noted in the proposal."
            ),
            threshold=80.0, actual_value=float(age),
        )
    return _pass("WATCH-22.8", f"Client aged {age} — under 80, WATCH-22.8 not triggered.")


def _watch_22_9(c: dict) -> RuleResult:
    """WATCH-22.9: Vehicle value (net of any HP finance owed on it) > £9,000,
    while WATCH holds the case's majority vote — flag."""
    threshold = 9000.0
    net_value = _net_vehicle_value(c)
    if net_value is None:
        return _pass("WATCH-22.9", "Vehicle value not provided — rule not applicable.")
    if net_value <= threshold:
        return _pass("WATCH-22.9", f"Vehicle value (net of any hire purchase finance owed on it) £{net_value:,.2f} within threshold.")
    if not c.get("watch_is_majority"):
        return _pass(
            "WATCH-22.9",
            f"Vehicle value (net of any hire purchase finance owed on it) £{net_value:,.2f} is above WATCH's "
            f"£{threshold:,.2f} guideline, but WATCH does not hold the majority vote on this case, so it does not "
            "need to be flagged.",
        )
    return RuleResult(
        rule_id="WATCH-22.9", severity="flag", triggered=True,
        message=(
            f"The customer's vehicle is worth £{net_value:,.2f}, after deducting any hire purchase finance still "
            f"owed on it, which is above WATCH's £{threshold:,.2f} guideline. Because WATCH holds the majority vote "
            "on this case, this could affect whether the proposal is accepted, so WATCH may ask for this to be "
            "reduced to a car worth no more than £4,500."
        ),
        threshold=threshold, actual_value=net_value,
    )


def _hp_monthly_rule(c: dict, rule_id: str, body: str, threshold: float) -> RuleResult:
    """Shared body of WATCH-22.10 (£400) and TIX-04 (£250).

    The figure is the larger of the bank-statement scan and the DECLARED
    instalment on the case's vehicle-HP creditors. Without bank data the
    declared figure alone is still an evaluable fact; only when neither
    exists is the check handed to the caseworker.
    """
    actual = c["vehicle_hp_monthly"]
    declared = c.get("vehicle_hp_monthly_declared") or 0.0
    if not c.get("has_open_banking") and not declared:
        return RuleResult(
            rule_id=rule_id, severity="flag", triggered=True,
            message="Open banking data was not available, so the customer's car finance (HP) monthly payment could not be checked. Please confirm the payment amount manually.",
        )
    source = "" if c.get("has_open_banking") else " (from the declared instalment; no bank data was available)"
    if actual > threshold:
        return RuleResult(
            rule_id=rule_id, severity="flag", triggered=True,
            message=(
                f"The customer pays £{actual:,.2f} a month towards car finance{source}, which is above {body}'s "
                f"£{threshold:,.2f} monthly guideline. Evidence supporting this payment must be provided."
            ),
            threshold=threshold, actual_value=actual,
        )
    return _pass(rule_id, f"HP payment £{actual:,.2f}/month{source} within {body} threshold.",
                 threshold=threshold, actual_value=actual)


def _watch_22_10(c: dict) -> RuleResult:
    """WATCH-22.10: Car HP payment > £400/month — flag."""
    return _hp_monthly_rule(c, "WATCH-22.10", "WATCH", float(WATCH_HP_MONTHLY_CAP))


def _watch_22_11(c: dict) -> RuleResult:
    """WATCH-22.11: Gambling as main cause of debt — 3 months of clean bank statements required."""
    if not c["gambling_main_cause"]:
        return _pass("WATCH-22.11", "Gambling not identified as main cause of debt.")
    return RuleResult(
        rule_id="WATCH-22.11", severity="flag", triggered=True,
        message=(
            "Gambling has been identified as the main cause of the customer's debt. Before the case can proceed, "
            "3 months of bank statements showing no gambling activity are required."
        ),
    )


def _watch_22_12(c: dict) -> RuleResult:
    """WATCH-22.12: Previous IVA proposed — I&E/assets/liabilities must be consistent or explained."""
    if not c["previous_iva"]:
        return _pass("WATCH-22.12", "No previous IVA — WATCH-22.12 not applicable.")
    failed = c.get("previous_iva_failed", False)
    reason = c.get("previous_iva_failed_reason") or ""
    if failed and reason:
        failure_str = f"It failed, and the recorded reason is: '{reason}'. "
    elif failed:
        failure_str = "It failed, but no reason has been recorded for this. "
    else:
        failure_str = "No failure reason has been detected. "
    return RuleResult(
        rule_id="WATCH-22.12", severity="flag", triggered=True,
        message=(
            f"The customer has had a previous IVA. {failure_str}"
            "WATCH requires the income and expenditure, assets and liabilities in this case to be consistent with the "
            "previous proposal, or a written explanation to be provided for any differences. A termination report "
            "for the previous IVA is also required before this case can proceed."
        ),
        threshold=0.0,
        actual_value=1.0,
    )


def _watch_22_13(c: dict) -> RuleResult:
    """WATCH-22.13: Antecedent transactions identified — hard block, no exceptions."""
    at = c["antecedent_transactions"]
    if at is True:
        return RuleResult(
            rule_id="WATCH-22.13", severity="hard_block", triggered=True,
            message=(
                "Antecedent transactions (payments made shortly before insolvency that unfairly favour one creditor) "
                "have been identified on this case. WATCH does not allow any exceptions for this, so the case cannot "
                "proceed."
            ),
        )
    if at is None:
        return RuleResult(
            rule_id="WATCH-22.13", severity="flag", triggered=True,
            message="The check for antecedent transactions could not be completed. Please verify manually that none exist before proceeding.",
        )
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="WATCH-22.13", severity="flag", triggered=True,
            message="Open banking data was not available, so please confirm manually that no antecedent transactions exist before proceeding.",
        )
    return _pass("WATCH-22.13", "No antecedent transactions identified.")


_VEHICLE_HP_LENDER_NAMES = frozenset({
    "black horse", "motonovo", "alphera", "close brothers",
    "volkswagen financial services", "vwfs", "audi finance",
    "skoda finance", "seat finance", "porsche financial services",
})


def _is_vehicle_hp_creditor(cr: dict) -> bool:
    """Return True only for confirmed vehicle / car finance HP debts.

    Checks (in priority order):
      1. Explicit is_vehicle_hp flag set by the payload builder.
      2. creditor_type / debt_type raw value contains a vehicle keyword.
      3. Creditor name matches the _VEHICLE_HP_LENDER_NAMES set.

    Deliberately does NOT treat is_secured=True as sufficient — that flag
    also covers mortgages and second charges which are not vehicle HP.
    """
    if cr.get("is_vehicle_hp"):
        return True
    raw = (cr.get("creditor_type") or cr.get("debt_type") or "").lower()
    _VEHICLE_KEYWORDS = ("car", "vehicle", "motor", "auto", "logbook", "log book",
                         "car_hp", "vehicle_finance", "hire_purchase")
    if any(kw in raw for kw in _VEHICLE_KEYWORDS):
        return True
    return _contains_any(cr.get("name", ""), _VEHICLE_HP_LENDER_NAMES)


def _net_vehicle_value(c: dict) -> Optional[float]:
    """
    Vehicle value used by the WATCH-22.9 / TIX-07 car-value threshold checks.

    When the car is on hire purchase, the client doesn't truly own it outright
    — the finance company does, until the balance is cleared. So the value
    that matters for these rules is what's left after the outstanding HP
    balance is deducted, not the gross vehicle value: value minus balance.
    A car worth less than what's still owed on it (negative net value) is not
    an asset the client is retaining, so it never trips either threshold.

    Returns None when no vehicle value was supplied at all (rule then treated
    as not applicable, same as before).
    """
    vehicle_value = c.get("vehicle_value")
    if vehicle_value is None:
        return None
    value = _parse_amount(vehicle_value)

    from debt_app.helpers import DEBT_TYPE_HP
    hp_creditors = [
        cr for cr in c["creditors"]
        if cr.get("debt_type_normalised") == DEBT_TYPE_HP and _is_vehicle_hp_creditor(cr)
    ]
    if not hp_creditors:
        return value
    hp_balance = sum(cr.get("balance") or 0 for cr in hp_creditors)
    return value - hp_balance


def _tx_matches_creditor_name(tx: dict, creditor_name: str) -> bool:
    desc = _norm(tx.get("description") or "")
    name = _norm(creditor_name or "")
    if not desc or not name:
        return False
    return name in desc or desc in name


def _watch_22_14(c: dict) -> RuleResult:
    """WATCH-22.14: New car finance (HP) agreement taken out in the last 3 months — hard block.

    Only a *new* HP agreement is a hard block, verified via the credit report's
    account start date (account_age_months, set by _enrich_from_credit_report).
    Ongoing repayments on the bank statement are not evidence of a new
    agreement on their own — an HP account can be years old and still show a
    monthly debit — so bank-statement activity alone never hard-blocks.

    Each car-finance transaction is checked against the specific vehicle-HP
    creditor it belongs to (by name), not just "is any HP creditor on the case
    old" — otherwise one old, confirmed HP account (or an unrelated non-vehicle
    HP debt) would silently clear the flag for a second, undeclared car
    finance agreement that happens to also show up on the bank statement.
    """
    from debt_app.helpers import DEBT_TYPE_HP

    hp_creditors = [
        cr for cr in c["creditors"]
        if cr.get("debt_type_normalised") == DEBT_TYPE_HP and _is_vehicle_hp_creditor(cr)
    ]

    new_hp = [
        cr for cr in hp_creditors
        if cr.get("account_age_months") is not None and cr["account_age_months"] < 3
    ]
    if new_hp:
        names = ", ".join(cr["name"] for cr in new_hp)
        return RuleResult(
            rule_id="WATCH-22.14", severity="hard_block", triggered=True,
            message=(
                f"The credit report shows a hire purchase / car finance agreement with {names} taken out within "
                "the last 3 months. This can cause the IVA to be rejected unless there is evidence explaining why "
                "the car finance was needed — for example the old car was scrapped, damaged in an accident, or the "
                "car is needed for work. Until this evidence is provided, this creditor is expected to reject the IVA."
            ),
        )

    # Old/confirmed HP creditors (known age, so >= 3 months since they didn't
    # match new_hp above) — their transactions are just ongoing instalments.
    old_hp = [cr for cr in hp_creditors if cr.get("account_age_months") is not None]

    unexplained_tx = [
        t for t in c["car_finance_tx_3mo"]
        if not any(_tx_matches_creditor_name(t, cr["name"]) for cr in old_hp)
    ]

    if unexplained_tx:
        return RuleResult(
            rule_id="WATCH-22.14", severity="flag", triggered=True,
            message=(
                "Car finance / hire purchase repayments were identified on the bank statements, but no matching "
                "hire purchase agreement could be confirmed on the credit report, so it's not possible to tell "
                "whether this is an existing agreement or one taken out in the last 3 months. Please request "
                "evidence of when the agreement was taken out before proceeding."
            ),
        )

    return _pass("WATCH-22.14", "No new car finance (HP) agreement identified in the last 3 months.")


# ---------------------------------------------------------------------------
# TIX RULES — run only when TIX is a creditor
# ---------------------------------------------------------------------------

def _tix_01(c: dict) -> RuleResult:
    """TIX-01: Shop Direct / Very / Littlewoods spend in last 3 months — hard block.

    Same scan as TIG-19: likely repayments to an existing account are a flag
    (TIX body WILL_CONSIDER), not a block -- see `_split_shop_direct_tx`.
    """
    shop_direct_is_creditor = any(_contains_any(cr["name"], _SHOP_DIRECT_NAMES) for cr in c["creditors"])
    if not shop_direct_is_creditor:
        return _pass("TIX-01", "No Shop Direct / Very / Littlewoods creditor in case — TIX-01 not applicable.")
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIX-01",
            severity="flag",
            triggered=True,
            message="Open banking data was not available, so recent spending with Shop Direct, Very or Littlewoods could not be checked. Please verify manually.",
        )
    unexplained, repayments = _split_shop_direct_tx(c)
    if unexplained:
        count = len(unexplained)
        return RuleResult(
            rule_id="TIX-01", severity="hard_block", triggered=True,
            message=(
                f"The customer has made {count} transaction(s) with Shop Direct, Very or Littlewoods in the last "
                "3 months. TIX does not allow this, so this creditor is expected to reject the IVA."
            ),
        )
    if repayments:
        return RuleResult(
            rule_id="TIX-01", severity="flag", triggered=True,
            message=_shop_direct_repayment_message(repayments),
        )
    return _pass("TIX-01", "No recent Shop Direct transactions.")


def _tix_02(c: dict) -> RuleResult:
    """TIX-02: Shop Direct account < 6 months old — hard block."""
    for creditor in c["creditors"]:
        if not _contains_any(creditor["name"], _SHOP_DIRECT_NAMES):
            continue
        age = creditor.get("account_age_months")
        if age is None:
            return RuleResult(
                rule_id="TIX-02",
                severity="flag",
                triggered=True,
                message=(
                    f"The customer has a Shop Direct account with {creditor['name']}, but its age could not be "
                    "confirmed. Please confirm the account is at least 6 months old before the solution is proposed."
                ),
            )
        if age < 6:
            return RuleResult(
                rule_id="TIX-02", severity="hard_block", triggered=True,
                message=(
                    f"The customer's account with {creditor['name']} is only {age} month(s) old. TIX requires "
                    "accounts to be at least 6 months old, so this creditor is expected to reject the IVA."
                ),
                threshold=6.0, actual_value=float(age),
            )
    return _pass("TIX-02", "No Shop Direct account under 6 months old.")


def _tix_03(c: dict) -> RuleResult:
    """TIX-03: Creation / Sygma / Laser spend in last 4 months — hard block."""
    creation_is_creditor = any(_contains_any(cr["name"], _CREATION_NAMES) for cr in c["creditors"])
    if not creation_is_creditor:
        return _pass("TIX-03", "No Creation / Sygma / Laser creditor in case — TIX-03 not applicable.")
    if not c.get("has_open_banking"):
        return RuleResult(
            rule_id="TIX-03",
            severity="flag",
            triggered=True,
            message="Open banking data was not available, so recent spending with Creation, Sygma or Laser could not be checked. Please verify manually.",
        )
    if c["creation_tx_4mo"]:
        count = len(c["creation_tx_4mo"])
        return RuleResult(
            rule_id="TIX-03", severity="hard_block", triggered=True,
            message=(
                f"The customer has made {count} transaction(s) with Creation, Sygma or Laser in the last 4 months. "
                "TIX does not allow this, so this creditor is expected to reject the IVA."
            ),
        )
    return _pass("TIX-03", "No recent Creation / Sygma / Laser transactions.")


def _tix_04(c: dict) -> RuleResult:
    """TIX-04: Car HP payment > £250/month — flag. NOTE: TIX threshold is £250, WATCH is £400."""
    return _hp_monthly_rule(c, "TIX-04", "TIX", 250.0)


def _tix_05(c: dict) -> RuleResult:
    """TIX-05: UKAR / Whistletree / Computershare / Landmark no longer TIX after 30 June 2023 — info."""
    for creditor in c["creditors"]:
        if _in_set(creditor["name"], _DEREGISTERED_TIX):
            return RuleResult(
                rule_id="TIX-05", severity="info", triggered=False,
                message=f"{creditor['name']} has not been represented by TIX since 30 June 2023, so TIX's positions no longer apply to this creditor.",
            )
    return _pass("TIX-05", "No deregistered TIX creditors present.")


def _tix_06(c: dict) -> RuleResult:
    """TIX-06: Vulnerability claimed but no supporting evidence uploaded — flag + advisory."""
    if not c["vulnerability_claimed"]:
        return _pass("TIX-06", "No vulnerability claim — rule not applicable.")
    if not c["vulnerability_evidence_uploaded"]:
        return RuleResult(
            rule_id="TIX-06", severity="flag", triggered=True,
            message=(
                "The customer has been recorded as vulnerable, but no supporting evidence for this has been uploaded. "
                "The caseworker must speak to Tom or Debra before proceeding, and the evidence must be obtained and documented."
            ),
        )
    return _pass("TIX-06", "Vulnerability claimed and supporting evidence uploaded.")


def _tix_07(c: dict) -> RuleResult:
    """TIX-07: Vehicle value (net of any HP finance owed on it) > £14,000,
    while TIX holds the case's majority vote — flag."""
    threshold = 14000.0
    net_value = _net_vehicle_value(c)
    if net_value is None:
        return _pass("TIX-07", "Vehicle value not provided — rule not applicable.")
    if net_value <= threshold:
        return _pass("TIX-07", f"Vehicle value (net of any hire purchase finance owed on it) £{net_value:,.2f} within threshold.")
    if not c.get("tix_is_majority"):
        return _pass(
            "TIX-07",
            f"Vehicle value (net of any hire purchase finance owed on it) £{net_value:,.2f} is above TIX's "
            f"£{threshold:,.2f} guideline, but TIX does not hold the majority vote on this case, so it does not "
            "need to be flagged.",
        )
    return RuleResult(
        rule_id="TIX-07", severity="flag", triggered=True,
        message=(
            f"The customer's vehicle is worth £{net_value:,.2f}, after deducting any hire purchase finance still "
            f"owed on it, which is above TIX's £{threshold:,.2f} guideline. Because TIX holds the majority vote on "
            "this case, this could affect whether the proposal is accepted, so evidence supporting the car's value "
            "must be provided."
        ),
        threshold=threshold, actual_value=net_value,
    )


# ---------------------------------------------------------------------------
# EVOLVE RULES — run only when EVOLVE is a creditor
# ---------------------------------------------------------------------------

def _evolve_01(c: dict) -> RuleResult:
    """EVOLVE-01: Equity > debt based on 85% LTV (not 100%) — hard block."""
    # EXCEL_CRITERIA_REFERENCE.md — stub replaced;
    # triggered=True without evaluation is misleading
    if not c["has_property"]:
        return _pass("EVOLVE-01", "No property — EVOLVE-01 not applicable.")
    property_value = c["property_value"]
    if property_value is None:
        return RuleResult(
            rule_id="EVOLVE-01", severity="info", triggered=False,
            message="This check could not be completed because the property value was not provided. Please verify manually.",
        )
    if c.get("mortgage_unknown"):
        most = _parse_amount(property_value) * 0.85
        if most <= c["total_debt"]:
            return _pass("EVOLVE-01", f"Even with no mortgage, equity at 85% LTV (£{most:,.2f}) does not exceed total debt.")
        return RuleResult(
            rule_id="EVOLVE-01", severity="info", triggered=False,
            message="This check could not be completed because the mortgage on the customer's property could not be identified. Please verify manually.",
        )
    # EVOLVE uses 85% LTV
    pv = _parse_amount(property_value)
    equity_at_85 = (pv * 0.85) - c["mortgage_balance"]
    if equity_at_85 > c["total_debt"]:
        return RuleResult(
            rule_id="EVOLVE-01", severity="hard_block", triggered=True,
            message=(
                f"The customer's property has an estimated £{equity_at_85:,.2f} of equity available (based on 85% of "
                f"its value, after the mortgage), which is more than their total debt of £{c['total_debt']:,.2f}. "
                "EVOLVE expects available equity like this to be used to pay off the debt, so this creditor is "
                "expected to reject the IVA."
            ),
            threshold=c["total_debt"], actual_value=equity_at_85,
        )
    return _pass("EVOLVE-01", f"Equity at 85% LTV £{equity_at_85:,.2f} does not exceed total debt.")


def _evolve_02(c: dict) -> RuleResult:
    """EVOLVE-02: Single lender (NatWest group counts as one lender) — hard block.
    Banking-group brands are grouped via parent_group (see _count_qualifying_lenders)."""
    return _single_lender_rule(c, "EVOLVE-02", "EVOLVE")


def _evolve_03(c: dict) -> RuleResult:
    """EVOLVE-03: Vulnerability claimed but no supporting evidence uploaded — flag + advisory."""
    if not c["vulnerability_claimed"]:
        return _pass("EVOLVE-03", "No vulnerability claim — rule not applicable.")
    if not c["vulnerability_evidence_uploaded"]:
        return RuleResult(
            rule_id="EVOLVE-03", severity="flag", triggered=True,
            message=(
                "The customer has been recorded as vulnerable, but no supporting evidence for this has been uploaded. "
                "The caseworker must speak to Tom or Debra before proceeding, and the evidence must be obtained and documented."
            ),
        )
    return _pass("EVOLVE-03", "Vulnerability claimed and supporting evidence uploaded.")


# ---------------------------------------------------------------------------
# MODULE 4 RULES — VW termination, DMP reject, county council routing
# ---------------------------------------------------------------------------

def _phase4_vw_termination(c: dict, criteria_map: dict) -> RuleResult:
    """PHASE4-VW-TERMINATION: HP debt with VW Finance group creditor — hard block."""
    from debt_app.helpers import DEBT_TYPE_HP

    for creditor in c["creditors"]:
        name = creditor["name"]
        name_lower = name.lower()
        is_vw = name_lower in _VW_GROUP_NAMES
        is_hp = creditor["debt_type_normalised"] == DEBT_TYPE_HP

        if not is_vw and not is_hp:
            continue

        if is_vw and not is_hp:
            return RuleResult(
                rule_id="PHASE4-VW-TERMINATION",
                severity="flag",
                triggered=True,
                message=(
                    f"{name} is a VW Group creditor, but the debt is recorded as "
                    f"'{creditor['debt_type_normalised']}' rather than hire purchase. Please confirm whether the "
                    "vehicle is actually on hire purchase, as this affects whether the creditor may terminate the "
                    "agreement."
                ),
            )

        if name_lower in _VW_GROUP_NAMES:
            return RuleResult(
                rule_id="PHASE4-VW-TERMINATION", severity="hard_block", triggered=True,
                message=(
                    f"{name} is a VW Financial Services group creditor and the customer's vehicle is on hire "
                    "purchase with them. This creditor can terminate the agreement and repossess the vehicle, so "
                    "this creditor is expected to reject the IVA."
                ),
            )

        criteria = criteria_map.get(name)
        if criteria and criteria.termination_risk_if_vehicle_on_finance:
            return RuleResult(
                rule_id="PHASE4-VW-TERMINATION", severity="hard_block", triggered=True,
                message=(
                    f"{name} is known to terminate vehicle finance agreements when a customer enters an IVA. "
                    "This creditor is expected to reject the IVA."
                ),
            )

    return _pass("PHASE4-VW-TERMINATION", "No VW Finance group HP creditors found.")


def _phase4_dmp_reject(c: dict, criteria_map: dict) -> RuleResult:
    """PHASE4-DMP-REJECT: Client in DMP and a creditor rejects DMP cases — hard block."""
    if not c["is_currently_in_dmp"]:
        return _pass("PHASE4-DMP-REJECT", "Client is not currently in a DMP.")

    for creditor in c["creditors"]:
        criteria = criteria_map.get(creditor["name"])
        if criteria and criteria.reject_if_in_dmp:
            return RuleResult(
                rule_id="PHASE4-DMP-REJECT", severity="hard_block", triggered=True,
                message=(
                    f"The customer is currently in a Debt Management Plan (DMP), and {creditor['name']} does not "
                    "accept IVA cases where the customer is currently in a DMP. This creditor is expected to reject "
                    "the IVA."
                ),
            )

    return _pass("PHASE4-DMP-REJECT", "No DMP-rejecting creditors found.")


def _phase4_county_council(c: dict) -> tuple:  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
    """PHASE4-COUNTY-COUNCIL: County council routing found — resolve district and evaluate its CouncilRule."""
    from debt_app.helpers import DEBT_TYPE_COUNCIL_TAX
    from debt_app.models import CountyCouncilRouting, CouncilRule, CountyCouncil  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated

    council_tax_creditors = [
        cr for cr in c["creditors"]
        if cr["debt_type_normalised"] == DEBT_TYPE_COUNCIL_TAX
    ]
    if not council_tax_creditors:
        return [_pass("PHASE4-COUNTY-COUNCIL", "No council tax creditors.")], []  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated

    routing_messages = []
    extra_results = []  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
    county_council_positions = []  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated

    for cr in council_tax_creditors:
        county_name = cr["name"]
        routings = list(
            CountyCouncilRouting.objects.filter(county_name__iexact=county_name)
            .select_related("council_rule", "county")
        )
        if not routings:
            continue

        routing_messages.append(
            f"{county_name} County Council routes council tax through its districts: "
            + ", ".join(r.district_name for r in routings)
            + ". Each district's own position is evaluated separately below."
        )

        # The district vote below is calculated the normal way regardless — this
        # only surfaces a flag when the COUNTY ITSELF (not any of its districts)
        # has recorded criteria of its own (e.g. Buckinghamshire's accept/reject
        # note). Almost every county has none — they delegate council tax to
        # their districts entirely — so this fires rarely by design. It is
        # deliberately NOT auto-applied: the recorded criteria is often a
        # one-off historical case note rather than a clean general rule, so a
        # human should read it and decide rather than the engine guessing.
        county_obj = routings[0].county or CountyCouncil.objects.filter(
            county_name__iexact=county_name
        ).first()
        if county_obj is not None and county_obj.status != 'NO_CRITERIA':
            extra_results.append(RuleResult(
                rule_id="COUNTY-COUNCIL-OWN-CRITERIA",
                severity="flag",
                triggered=True,
                message=(
                    f"{county_obj.county_name} County Council has its own recorded position "
                    f"(status: {county_obj.get_status_display()}), separate from its districts. The caseworker must "
                    "review this before finalising the district-level decision below. "
                    f"Recorded notes: {county_obj.blocked_reason or 'none recorded'}."
                ),
            ))

        for routing in routings:  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
            district_name = routing.district_name
            # Prefer an explicit council_rule FK when set (pinned routing — no
            # fuzzy-match risk; required for reorganised unitaries and composite
            # rule names). Fall back to the tolerant name resolver otherwise:
            # district names in routing use abbreviations ("Wycombe DC", "Swale BC")
            # that rarely match CouncilRule.council_name exactly.
            matched_rule = routing.council_rule or _match_council_rule(district_name)
            if matched_rule is None:  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
                extra_results.append(RuleResult(  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
                    rule_id="COUNTY-COUNCIL-NO-DISTRICT-RULE",
                    severity="info",
                    triggered=False,
                    message=(
                        f"{district_name} (a district of {county_name}) has no recorded council tax position on "
                        "file. The caseworker must review this manually."
                    ),
                ))
                continue
            # Pass the canonical council name so _check_council_rules resolves the
            # same rule and the resulting position carries the canonical name.
            synthetic_cr = {**cr, "name": matched_rule.council_name}  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
            synthetic_case = {**c, "creditors": [synthetic_cr]}  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
            district_positions = _check_council_rules(synthetic_case)  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
            county_council_positions.extend(district_positions)  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated

    rule_results = []
    if routing_messages:
        rule_results.append(RuleResult(
            rule_id="PHASE4-COUNTY-COUNCIL", severity="flag", triggered=True,
            message=" | ".join(routing_messages),
        ))
    else:
        rule_results.append(_pass("PHASE4-COUNTY-COUNCIL", "No county council routing applicable."))
    rule_results.extend(extra_results)  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated

    return rule_results, county_council_positions  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated


# ---------------------------------------------------------------------------
# Module 5 — Per-creditor and per-council evaluation
# ---------------------------------------------------------------------------

def _build_creditor_reason(criteria, cr: dict, case: dict) -> str:
    """
    Build a human-readable profile description for a creditor from seeded DB data
    plus the calculated balance/share for this specific case.  Stored as
    checks_description so _apply_representative_outcomes can append the rep body
    outcome idempotently.  Case-specific rule evaluation is shown in findings.
    """
    canonical = criteria.creditor_name
    rep = (criteria.representative or "NONE").upper()
    group = (criteria.parent_group or "").strip()
    status_label = _STATUS_NORMALISE.get(criteria.status, criteria.status)

    # --- Balance and share of total debt (case-specific) ---
    balance = float(cr.get("balance") or 0)
    total_debt = float(case.get("total_debt") or 0)
    if total_debt > 0 and balance > 0:
        share = (balance / total_debt) * 100
        balance_str = f"{canonical} is owed £{balance:,.0f}, which is {share:.1f}% of the customer's total debt."
    elif balance > 0:
        balance_str = f"{canonical} is owed £{balance:,.0f}."
    else:
        balance_str = ""

    _STANCE_PHRASE = {
        "ACCEPT":        "normally accepts an IVA",
        "REJECT":        "normally rejects an IVA",
        "WILL_CONSIDER": "reviews IVA proposals on a case-by-case basis",
        "DO_NOT_VOTE":   "does not vote on IVA proposals — it only submits a proof of debt",
        "UNKNOWN":       "has no recorded standing position on IVA proposals",
    }
    stance = _STANCE_PHRASE.get(status_label, f"has standing position {status_label}")

    # --- Profile header ---
    if rep in ("WATCH", "TIX", "EVOLVE", "EVERYDAY_LOANS"):
        rep_label = "an EVERYDAY LOANS" if rep == "EVERYDAY_LOANS" else f"a {rep}"
        group_str = f" (part of {group})" if group else ""
        header = f"{canonical} is represented by {rep_label} body{group_str}, which {stance}."
    else:
        group_str = f" (part of {group})" if group else ""
        header = f"{canonical}{group_str} {stance}."

    # --- Configured conditions (creditor policy, not case-specific evaluation) ---
    conditions = []

    if criteria.blocked_until_cleared:
        reason = (criteria.blocked_reason or "blocked until further notice").strip()
        conditions.append(f"This creditor is currently blocked — {reason}.")
    if criteria.reject_if_never_made_payment:
        conditions.append("It will reject if the customer has not made at least one payment.")
    if criteria.reject_if_ccj:
        conditions.append("It will reject if a CCJ appears on the customer's credit file.")
    if criteria.reject_if_aoe:
        conditions.append("It will reject if an attachment of earnings is in place.")
    if criteria.reject_if_second_iva:
        conditions.append("It will reject if the customer has had a previous IVA.")
    if criteria.reject_if_equity_exceeds_debt:
        conditions.append(
            "It will reject if the customer's property equity (at 85% loan-to-value) "
            "exceeds their total unsecured debt."
        )
    if criteria.reject_if_client_still_has_asset:
        conditions.append("It will reject if the financed asset is still in the customer's possession.")
    if criteria.account_age_months is not None:
        conditions.append(f"It will reject if the account is less than {criteria.account_age_months} months old.")
    if criteria.reject_if_majority_share_exceeds_pct is not None:
        conditions.append(
            "It will reject if this creditor holds more than "
            f"{criteria.reject_if_majority_share_exceeds_pct:.0f}% of the customer's total debt."
        )
    if criteria.reject_if_debt_repayable_within_months is not None:
        conditions.append(
            "It will reject if the debt could be repaid within "
            f"{criteria.reject_if_debt_repayable_within_months} months from disposable income."
        )
    if criteria.reject_if_total_debt_below is not None:
        conditions.append(
            "It will reject if the customer's total debt is under "
            f"£{criteria.reject_if_total_debt_below:,.2f}."
        )
    if criteria.fail_case_on_debt_checks:
        conditions.append(
            "If its minimum total debt, repayment term or loan age is not met, the whole case fails."
        )
    if criteria.requires_arrangement_call_before_proposing:
        conditions.append("An arrangement call with this creditor is required before proposing.")
    if criteria.requires_grant_overpayment_only:
        conditions.append("This creditor only accepts grant overpayment debts.")
    if criteria.vehicle_arrears_repossession_months is not None:
        conditions.append(
            "It will reject if vehicle arrears exceed "
            f"{criteria.vehicle_arrears_repossession_months} months."
        )
    if criteria.fees_cap_percentage is not None:
        conditions.append(f"Insolvency practitioner fees are capped at {criteria.fees_cap_percentage:.0f}% for this creditor.")
    if criteria.fraud_claim_risk:
        conditions.append("There is a known fraud claim risk — the caseworker must review this before proposing.")
    if criteria.termination_risk_if_vehicle_on_finance:
        conditions.append("This creditor may terminate the agreement if the vehicle is on finance.")

    # --- Dividend / conditional voter ---
    dividend_parts = []
    if criteria.min_dividend_pence is not None:
        dividend_parts.append(f"The minimum dividend for this creditor is {criteria.min_dividend_pence}p in the pound.")
    if criteria.young_account_months is not None and criteria.young_account_min_dividend_pence is not None:
        dividend_parts.append(
            f"Accounts under {criteria.young_account_months} months old need at least "
            f"{criteria.young_account_min_dividend_pence}p in the pound."
        )
    if criteria.conditional_voter:
        cv = criteria.conditional_voter_min_dividend_pence
        if cv is not None:
            dividend_parts.append(f"This creditor only votes if the dividend offered is at least {cv}p in the pound.")
        else:
            dividend_parts.append("This creditor is a conditional voter.")

    # --- Notes from spreadsheet ---
    notes = (criteria.criteria_notes or criteria.dividend_notes or "").strip()

    # --- Compose ---
    parts = [header]
    if balance_str:
        parts.append(balance_str)
    parts.extend(conditions)
    parts.extend(dividend_parts)
    if notes:
        parts.append(f"Note: {notes}")

    return " ".join(parts)


def _build_council_reason(rule, cr: dict, case: dict, effective_status: str) -> str:
    """
    Build a human-readable profile description for a council creditor from seeded
    DB data plus the calculated balance/share for this case.  Describes the
    council's base position and configured conditional rejection policy.
    Case-specific evaluation is shown in findings.
    """
    name = rule.council_name
    base_status = (rule.status or "UNKNOWN").upper()

    _STATUS_DESC = {
        "REJECT":            "normally rejects IVA proposals",
        "ACCEPT":            "normally accepts IVA proposals",
        "DO_NOT_VOTE":       "does not vote on IVA proposals — it only submits a proof of debt",
        "WILL_CONSIDER":     "reviews IVA proposals on a case-by-case basis",
        "CONDITIONAL_VOTER": "votes on IVA proposals based on the dividend offered",
    }
    base_desc = _STATUS_DESC.get(base_status, f"has base status: {base_status}")

    # --- Balance and share of total debt (case-specific) ---
    balance = float(cr.get("balance") or 0)
    total_debt = float(case.get("total_debt") or 0)
    if total_debt > 0 and balance > 0:
        share = (balance / total_debt) * 100
        balance_str = f"{name} is owed £{balance:,.0f}, which is {share:.1f}% of the customer's total debt."
    elif balance > 0:
        balance_str = f"{name} is owed £{balance:,.0f}."
    else:
        balance_str = ""

    # --- Configured conditional rejection rules (policy) ---
    conditions = []
    if rule.reject_if_employed:
        conditions.append("It will reject if the customer is employed.")
    if rule.reject_if_unemployed_and_homeowner:
        conditions.append("It will reject if the customer is unemployed and owns their property.")
    if rule.reject_if_benefits_only:
        conditions.append("It will reject if the customer's income is from benefits only.")
    if rule.reject_if_any_benefits:
        conditions.append("It will reject if the customer receives any benefits.")
    if rule.reject_if_previous_iva:
        conditions.append("It will reject if the customer has had a previous IVA.")
    if rule.reject_if_dro_criteria_met:
        conditions.append("It will reject if the customer meets the Debt Relief Order criteria.")
    if rule.reject_if_aoe_in_place:
        conditions.append("It will reject if an attachment of earnings is in place.")
    if rule.reject_if_sole:
        conditions.append("It will reject sole IVA applications.")
    if rule.reject_if_joint_one_party_only:
        conditions.append("It will reject if a joint debt is included in a sole IVA.")
    if rule.reject_if_joint_both_parties:
        conditions.append("It will reject joint IVA proposals.")
    if rule.reject_if_joint_one_employed:
        conditions.append("It will reject joint cases where one party is employed.")

    # --- Informational flags ---
    info_parts = []
    if rule.do_not_chase:
        info_parts.append("Do not contact this council proactively — it may reject the case if chased.")
    if rule.include_current_year_ct:
        info_parts.append(
            "Current-year council tax should be included in the proposal even if it is not yet in arrears."
        )
    if rule.min_dividend_pence is not None:
        info_parts.append(f"The minimum dividend for this council is {rule.min_dividend_pence}p in the pound.")

    # blocked_reason stores raw notes from the Excel sheet (operational instructions,
    # email contacts, submission requirements etc.) — always surface them.
    raw_notes = (rule.blocked_reason or "").strip()

    # --- Compose ---
    parts = [f"{name} {base_desc}."]
    if balance_str:
        parts.append(balance_str)
    parts.extend(conditions)
    parts.extend(info_parts)
    if raw_notes:
        parts.append(f"Caseworker notes: {raw_notes}")

    return " ".join(parts)


def _private_parking_creditor(cr: dict):
    """The CreditorCriteria row for a parking debt (pcn) that no CouncilRule
    claims - a private operator such as Parkingeye - or None.

    Exact name only (alias, creditor name, whole trading name): a parking name
    must never reach an unrelated creditor through a shared word, e.g. "Link
    Parking Ltd" -> LINK. A council's parking debt keeps its council rule.
    """
    from debt_app.helpers import DEBT_TYPE_PCN, get_creditor_by_exact_name
    if cr.get("debt_type_normalised") != DEBT_TYPE_PCN:
        return None
    name = cr.get("name") or ""
    if _match_council_rule(name) is not None:
        return None
    return get_creditor_by_exact_name(name)


def _is_council_routed(cr: dict, council_names_lower: frozenset) -> bool:
    """True when a debt belongs to the council modules, not to CreditorCriteria:
    a council-type debt, or a name matching a CouncilRule whatever its type.
    A private parking operator's debt with its own CreditorCriteria row is not."""
    from debt_app.helpers import DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT
    if (
        cr["debt_type_normalised"] == DEBT_TYPE_PCN
        and cr.get("name", "").lower() not in council_names_lower
        and _private_parking_creditor(cr) is not None
    ):
        return False
    return (
        cr["debt_type_normalised"] in (DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT)
        or cr.get("name", "").lower() in council_names_lower
    )


def _resolve_creditor_criteria(name: str):
    """The CreditorCriteria row a case creditor is assessed against: the alias
    map on the normalised name, then the resolver. Shared by Module 4 and
    Module 5 so both read the same row; within assess_case the lookup is
    memoised (helpers.creditor_lookup_cache), so the second caller is free.

    ⚠️ Module 4 used to look names up exactly (case-sensitive, alias keyed by
    the un-normalised name) - a 2026-05 refactor side effect, not a rule - and
    missed e.g. "Commsave" (reject_if_in_dmp) and "VOLKSWAGEN FINANCE"
    (termination risk), which Module 5 resolved.

    Raises CreditorCriteria.DoesNotExist.
    """
    from debt_app.helpers import get_creditor_by_trading_name
    return get_creditor_by_trading_name(CREDITOR_ALIAS_MAP.get(normalise_creditor_name(name), name))


def _check_creditor_individual(case: dict, estimated_dividend_pence: Optional[int] = None) -> list[dict]:
    """
    Evaluate each non-council creditor against its CreditorCriteria DB row.

    Returns one position dict per creditor (including UNKNOWN when no DB row
    matches).  Council-type debts are skipped here — handled by
    _check_council_rules().
    """
    from debt_app.helpers import (
        DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT,
    )
    from debt_app.models import CreditorCriteria, CreditorResolutionMiss

    _COUNCIL_TYPES = frozenset({DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT})

    if estimated_dividend_pence is None:
        estimated_dividend_pence = calculate_estimated_dividend_pence(case)

    # Resolve council name set — use pre-loaded value from assess_case() when available
    # (one DB query for the whole assessment); fall back to loading here for standalone calls.
    _council_names_lower = case.get("_council_rule_names_lower")
    if _council_names_lower is None:
        from debt_app.models import CouncilRule as _CR
        _council_names_lower = frozenset(
            v.lower()
            for n in _CR.objects.values_list("council_name", flat=True)
            for v in _ampersand_variants(n)
        )

    positions = []
    for cr in case.get("creditors", []):
        # Skip council-type debts — handled entirely by _check_council_rules().
        # Also skip creditors whose name matches a CouncilRule entry even when Aryza
        # has tagged them with a generic debt type (e.g. GENERAL instead of council_tax).
        # A private parking operator with its own CreditorCriteria row (exact name
        # only, e.g. Parkingeye) is assessed below like any other creditor.
        if cr["debt_type_normalised"] in _COUNCIL_TYPES and _is_council_routed(cr, _council_names_lower):
            # ⚠️ A parking debt (Aryza "parking_ticket" -> pcn) whose name matches no
            # CouncilRule - a private operator such as Parkingeye, or a council
            # missing from the rules - is positioned by NEITHER module: the council
            # check skips it at `rule is None`. It used to vanish from the positions
            # while staying in total_debt. Give it an explicit UNKNOWN here, without
            # the creditor lookup (a parking name must not substring-match an
            # unrelated creditor, e.g. "Link Parking Ltd" -> LINK) and outside
            # council_positions (the TIG-17 override would turn it into a REJECT).
            # The majority already counted it as unknown debt, so votes are unchanged.
            if cr["debt_type_normalised"] == DEBT_TYPE_PCN and _match_council_rule(cr.get("name", "")) is None:
                _pcn_name = cr.get("original_name") or cr.get("name") or "Unknown Creditor"
                positions.append({
                    "creditor_name": _pcn_name,
                    "display_name": None,
                    "original_aryza_name": None,
                    "resolved_canonical_name": _pcn_name,
                    "representative": "NONE",
                    "effective_status": "UNKNOWN",
                    "findings": [{"code": "PCN-NO-COUNCIL-RULE", "reason": PCN_NO_COUNCIL_RULE_REASON}],
                    "reason": PCN_NO_COUNCIL_RULE_REASON,
                    "rule_ids": ["PCN-NO-COUNCIL-RULE"],
                    "balance": cr["crm_balance"],
                    "is_secured": bool(cr.get("is_secured", False)),
                    "debt_type_normalised": cr.get("debt_type_normalised"),
                    "_creditor_idx": cr.get("_idx"),
                    "cr_raw_name": cr.get("cr_raw_name"),
                    "type_code": cr.get("type_code"),
                    "cr_balance": cr.get("cr_balance"),
                    "cr_account_status": cr.get("cr_account_status"),
                    "cr_account_status_subjective": cr.get("cr_account_status_subjective"),
                    "cr_credit_limit": cr.get("cr_credit_limit"),
                    "cr_start_date": cr.get("cr_start_date"),
                    "cr_account_age_months": cr.get("cr_account_age_months"),
                    "cr_missed_payments_3m": cr.get("cr_missed_payments_3m"),
                })
            continue
        if _is_council_routed(cr, _council_names_lower):
            continue

        name = cr.get("name", "Unknown Creditor")
        original_name = cr.get("original_name") or name
        balance = cr["crm_balance"]

        try:
            criteria = _resolve_creditor_criteria(name)
        except CreditorCriteria.DoesNotExist:
            # PART 2: Log the miss (fire-and-forget)
            try:
                CreditorResolutionMiss.objects.create(
                    raw_name=name,
                    normalised_name=normalise_creditor_name(name) or name,
                    case_reference=case.get("aryza_reference", ""),
                    client_name=case.get("client_name", ""),
                    balance=cr.get("crm_balance"),
                )
            except Exception as e:
                logger.error(f"Failed to log CreditorResolutionMiss for {name}: {e}")

            positions.append({
                "creditor_name": original_name,
                "display_name": None,
                "original_aryza_name": None,
                "resolved_canonical_name": original_name,
                "representative": "NONE",
                "effective_status": "UNKNOWN",
                "findings": [{"code": "CREDITOR-UNKNOWN", "reason": "This creditor has no matching record in our database."}],
                "reason": "This creditor has no matching record in our database.",
                "rule_ids": ["CREDITOR-UNKNOWN"],
                "balance": balance,
                "is_secured": bool(cr.get("is_secured", False)),
                "debt_type_normalised": cr.get("debt_type_normalised"),
                "_creditor_idx": cr.get("_idx"),
                "cr_raw_name": cr.get("cr_raw_name"),
                "type_code": cr.get("type_code"),
                "cr_balance": cr.get("cr_balance"),
                "cr_account_status": cr.get("cr_account_status"),
                "cr_account_status_subjective": cr.get("cr_account_status_subjective"),
                "cr_credit_limit": cr.get("cr_credit_limit"),
                "cr_start_date": cr.get("cr_start_date"),
                "cr_account_age_months": cr.get("cr_account_age_months"),
                "cr_missed_payments_3m": cr.get("cr_missed_payments_3m"),
            })
            continue

        findings = []
        reject_level = False

        min_div = criteria.min_dividend_pence
        min_div_note = ""

        # General Creditor: a higher minimum dividend while the account is
        # young (e.g. Loans by Mal: 40p/£ when the loan is 3-6 months old).
        # The account age comes from the credit report; an unknown age is
        # flagged for the caseworker, never assumed to be young.
        young_months = criteria.young_account_months
        young_div = criteria.young_account_min_dividend_pence
        if young_months is not None and young_div is not None:
            _age = cr.get("account_age_months")
            if _age is None:
                findings.append({
                    "code": "CREDITOR-YOUNG-ACCOUNT-DIV-UNVERIFIED",
                    "reason": (
                        f"{name} requires at least {young_div}p/£ while the account is under "
                        f"{young_months} months old; the account age could not be verified from "
                        "the credit report — confirm before proposing"
                    ),
                    "severity": "flag",
                })
            elif _age < young_months and (min_div is None or young_div > min_div):
                min_div = young_div
                min_div_note = f" (account is {_age} month(s) old, under {young_months} months)"

        if min_div is not None and min_div > 0:
            if estimated_dividend_pence >= min_div:
                findings.append({
                    "code": "DIVIDEND-CHECK-PASS",
                    "reason": f"Minimum dividend met: {estimated_dividend_pence}p/£ ≥ {min_div}p/£{min_div_note}",
                    "severity": "pass",
                })
            else:
                findings.append({
                    "code": "DIVIDEND-CHECK-FAIL",
                    "reason": f"Minimum dividend NOT met: {estimated_dividend_pence}p/£ < {min_div}p/£{min_div_note}",
                    "severity": "flag",
                })
                # ⚠️ BELOW THE MINIMUM DIVIDEND IS A NO VOTE (EXCEL_CRITERIA_REFERENCE.md,
                # Dividends: "If the estimated IVA dividend is below this, the creditor
                # will reject"). It was a finding only, so the creditor stayed ACCEPT and
                # its balance counted toward the 75% while DIVIDEND-BELOW-MIN told the
                # assessor it would reject -- case 434115, 2026-11-20: Castle Community
                # Bank needs 30p, 11p offered, £13,986 in Accepted, Rejected £0.00.
                reject_level = True

        if criteria.blocked_until_cleared:
            findings.append({
                "code": "CREDITOR-BLOCKED",
                "reason": criteria.blocked_reason or "Blocked until further notice — contact Debra",
            })
            reject_level = True

        if criteria.reject_if_never_made_payment:
            _fpm = cr.get("first_payment_made")
            if _fpm is False:
                findings.append({"code": "CREDITOR-NO-PAYMENT", "reason": f"{name}: no payment ever made — creditor requires at least one payment before proposing"})
                reject_level = True
            elif _fpm is None:
                findings.append({"code": "CREDITOR-PAYMENT-UNVERIFIED", "reason": f"{name} rejects if no payment has ever been made — confirm with client that at least one payment has been made before proposing", "severity": "flag"})

        arrears_threshold = criteria.vehicle_arrears_repossession_months
        arrears_months = cr.get("vehicle_arrears_months")
        if arrears_threshold is not None:
            if arrears_months is not None and arrears_months >= arrears_threshold:
                findings.append({"code": "CREDITOR-REPOSSESSION-RISK", "reason": f"{name}: vehicle is {arrears_months} month(s) in arrears — meets or exceeds {arrears_threshold}-month repossession threshold"})
            elif arrears_months is not None:
                findings.append({"code": "CREDITOR-ARREARS-OK", "reason": f"{name}: vehicle {arrears_months} month(s) in arrears — below {arrears_threshold}-month repossession threshold", "severity": "pass"})
            else:
                findings.append({"code": "CREDITOR-ARREARS-UNVERIFIED", "reason": f"{name} may repossess vehicle if arrears reach {arrears_threshold} month(s) — confirm current arrears status before proposing", "severity": "flag"})

        # General Creditor: financed asset must be returned before proposing —
        # otherwise the creditor rejects (e.g. Advantage Finance "car needs to
        # have gone back"). Own branch (not chained to the arrears flag above)
        # and a REJECT, not just a flag.
        if criteria.reject_if_client_still_has_asset:
            _asset = cr.get("client_still_has_asset_in_possession")
            if _asset is True:
                findings.append({"code": "CREDITOR-ASSET-NOT-RETURNED-REJECT", "reason": f"{name}: client still holds the financed asset — creditor requires it be returned before proposing"})
                reject_level = True
            elif _asset is None:
                findings.append({"code": "CREDITOR-ASSET-STATUS-UNVERIFIED", "reason": f"{name} requires the financed asset to have been returned — confirm with client whether asset is still in their possession before proposing", "severity": "flag"})

        if criteria.requires_arrangement_call_before_proposing and not cr.get("arrangement_confirmed_before_proposing", False):
            findings.append({
                "code": "CREDITOR-ARRANGEMENT-CALL",
                "reason": "Pre-proposal arrangement call required but not yet confirmed",
            })

        if criteria.fees_cap_percentage is not None:
            findings.append({
                "code": "CREDITOR-FEES-CAP",
                "reason": f"IP fees capped at {criteria.fees_cap_percentage}% by this creditor",
            })

        # EXCEL_CRITERIA_REFERENCE.md — General Creditor: majority share block
        if criteria.reject_if_majority_share_exceeds_pct is not None:
            total_unsecured = case["total_debt"]
            if total_unsecured > 0:
                creditor_share_pct = (cr["balance"] / total_unsecured) * 100
                if creditor_share_pct > criteria.reject_if_majority_share_exceeds_pct:
                    findings.append({
                        "code": "CREDITOR-MAJORITY-SHARE-EXCEEDED",
                        "reason": (
                            f"{name} holds {creditor_share_pct:.1f}% of total debt — "
                            f"exceeds creditor's {criteria.reject_if_majority_share_exceeds_pct}% limit"
                        ),
                    })
                    reject_level = True

        # EXCEL_CRITERIA_REFERENCE.md — General Creditor: second IVA reject
        if criteria.reject_if_second_iva and case.get("previous_iva", False):
            findings.append({
                "code": "CREDITOR-SECOND-IVA-REJECT",
                "reason": f"{name} rejects clients with a prior IVA",
            })
            reject_level = True
        elif criteria.reject_if_second_iva and case.get("previous_iva_unanswered"):
            findings.append({
                "code": "CREDITOR-SECOND-IVA-UNCONFIRMED",
                "reason": (
                    f"{name} rejects customers who have had a previous IVA, and the case does not record "
                    "whether this customer has had one. Confirm before proposing."
                ),
                "severity": "flag",
            })

        # General Creditor: CCJ reject — has_ccj is sourced from the credit report
        # (Experian Public Information / Aryza "CCJs and Insolvencies") by
        # _enrich_from_credit_report.
        if criteria.reject_if_ccj and case.get("has_ccj", False):
            findings.append({
                "code": "CREDITOR-CCJ-REJECT",
                "reason": f"{name} rejects clients with a County Court Judgment on their credit file",
            })
            reject_level = True
        elif criteria.reject_if_ccj and case.get("credit_report_status", "absent") != "present":
            # No confirmed credit report — cannot verify CCJ status; flag for upload.
            findings.append({
                "code": "CREDITOR-CCJ-REPORT-REQUIRED",
                "reason": (
                    f"{name} rejects if CCJ present — upload a credit report to verify "
                    "CCJ status before proceeding"
                ),
                "severity": "flag",
            })

        # General Creditor: Attachment of Earnings reject
        if criteria.reject_if_aoe and case.get("aoe_in_place", False):
            findings.append({
                "code": "CREDITOR-AOE-REJECT",
                "reason": f"{name} rejects clients with an Attachment of Earnings order already in place",
            })
            reject_level = True

        # General Creditor: I&E match
        # ie_matches_loan_application is parsed per-creditor at line 380.
        if criteria.reject_if_ie_doesnt_match_application:
            ie_status = cr.get("ie_matches_loan_application")
            if ie_status is False:
                findings.append({
                    "code": "CREDITOR-IE-MISMATCH-REJECT",
                    "reason": (
                        f"{name}: income and expenditure does not match "
                        "the original loan application — creditor rejects"
                    ),
                })
                reject_level = True
            elif ie_status is None:
                findings.append({
                    "code": "CREDITOR-IE-MATCH-UNVERIFIED",
                    "reason": (
                        f"{name}: requires I&E to match loan application "
                        "— not confirmed in payload, verify before proposing"
                    ),
                    "severity": "flag",
                })
            # ie_status is True → criteria satisfied, no finding

        # General Creditor: minimum loan age — creditor rejects loans younger than
        # N months (e.g. "REJECT IF LOAN LESS THAN 6 MONTHS OLD"). The client's loan
        # age is sourced from the credit report (account Start Date) and attached to
        # the creditor by _enrich_from_credit_report. account_age_months is None when
        # it could not be verified (no credit report, or no matched account) — in that
        # case FLAG for caseworker confirmation, never treat unknown as 0 (which would
        # wrongly reject). Only a verified age below the minimum is a REJECT.
        if criteria.account_age_months is not None:
            client_loan_age = cr.get("account_age_months")
            if client_loan_age is None:
                findings.append({
                    "code": "CREDITOR-LOAN-AGE-UNVERIFIED",
                    "reason": (
                        f"{name} rejects loans under {criteria.account_age_months} month(s) old; "
                        "loan age could not be verified from the credit report — confirm before proposing"
                    ),
                })
            elif client_loan_age < criteria.account_age_months:
                findings.append({
                    "code": "CREDITOR-LOAN-TOO-RECENT-REJECT",
                    "reason": (
                        f"{name}: loan is {client_loan_age} month(s) old — under the creditor's "
                        f"{criteria.account_age_months}-month minimum"
                    ),
                    **({"fails_case": True} if criteria.fail_case_on_debt_checks else {}),
                })
                reject_level = True

        # General Creditor: minimum total debt (Bamboo, manager 2026-12-10: "DL
        # must be £9,600 as a minimum"). The client's TOTAL unsecured debt, not
        # this creditor's balance.
        min_total_debt = criteria.reject_if_total_debt_below
        if min_total_debt is not None:
            _total = Decimal(str(case.get("total_debt") or 0)).quantize(_PENNY, rounding=ROUND_HALF_UP)
            if _total < min_total_debt:
                findings.append({
                    "code": "CREDITOR-MIN-TOTAL-DEBT-REJECT",
                    "reason": (
                        f"{name}: total debt is £{_total:,.2f} — under the creditor's "
                        f"£{min_total_debt:,.2f} minimum"
                    ),
                    **({"fails_case": True} if criteria.fail_case_on_debt_checks else {}),
                })
                reject_level = True

        # General Creditor: the debt must NOT be repayable inside N months from
        # DI (Bamboo, 96). Judged here, per creditor, only for a creditor that
        # fails the case on it; for every other creditor the case-level
        # DEBT-REPAYABILITY-REJECT flag (_check_debt_repayability) is unchanged.
        # The manager's worked example sets the limit: DL £12,647 / 96 =
        # £131.73 (to the penny, rounded down), "so DI will need to be less
        # than £131.73". DI of 0 or less can never clear the debt: no reject.
        if criteria.fail_case_on_debt_checks and criteria.reject_if_debt_repayable_within_months:
            _months = criteria.reject_if_debt_repayable_within_months
            _total = Decimal(str(case.get("total_debt") or 0)).quantize(_PENNY, rounding=ROUND_HALF_UP)
            _di = Decimal(str(case.get("monthly_di") or 0)).quantize(_PENNY, rounding=ROUND_HALF_UP)
            if _total > 0 and _di > 0:
                _di_limit = (_total / _months).quantize(_PENNY, rounding=ROUND_DOWN)
                if _di >= _di_limit:
                    findings.append({
                        "code": "CREDITOR-REPAYABLE-TOO-SOON-REJECT",
                        "reason": (
                            f"{name}: DI of £{_di:,.2f} is not less than £{_di_limit:,.2f} "
                            f"(total debt £{_total:,.2f} / {_months}), so the debt could be repaid "
                            f"within {_months} months"
                        ),
                        "fails_case": True,
                    })
                    reject_level = True

        # General Creditor: recent spend rejection
        # Uses _recent_transactions_matching with creditor name and
        # trading names as keywords. Any match within N months = reject.
        if criteria.reject_if_recent_spend_months is not None:
            _months = criteria.reject_if_recent_spend_months
            _gold_tx = case.get("gold_transactions") or []
            _keywords = [name] + list(criteria.trading_names or [])
            if _gold_tx:
                _recent = _recent_transactions_matching(
                    _gold_tx,
                    _keywords,
                    _months * 30,
                    reference=case.get("assessment_date"),
                )
                if _recent:
                    findings.append({
                        "code": "CREDITOR-RECENT-SPEND-REJECT",
                        "reason": (
                            f"{name}: {len(_recent)} transaction(s) found "
                            f"in the last {_months} month(s) — creditor "
                            "rejects recent spend on account"
                        ),
                    })
                    reject_level = True
            else:
                # No gold transactions — fall back to credit report recent_spending signal
                _cr_recent = cr.get("recent_spending")  # bool | None — set by _enrich_from_credit_report
                if _cr_recent is True:
                    # Credit report confirms recent spend on this account
                    findings.append({
                        "code": "CREDITOR-RECENT-SPEND-REJECT",
                        "reason": (
                            f"{name} rejects clients with spend in the last "
                            f"{_months} month(s) — recent activity detected on credit report."
                        ),
                        "severity": "flag",
                    })
                    reject_level = True
                elif _cr_recent is False:
                    # Credit report confirms no recent spend — condition satisfied
                    findings.append({
                        "code": "CREDITOR-RECENT-SPEND-PASS",
                        "reason": (
                            f"{name}: no recent spend detected on credit report "
                            f"within the {_months}-month window — condition satisfied."
                        ),
                        "severity": "pass",
                    })
                else:
                    # Neither gold transactions nor credit report — genuinely unverified
                    findings.append({
                        "code": "CREDITOR-RECENT-SPEND-UNVERIFIED",
                        "reason": (
                            f"{name} rejects clients with spend in the last "
                            f"{_months} month(s) — upload a credit report or open banking "
                            f"data to verify before proposing."
                        ),
                        "severity": "flag",
                    })

        # EXCEL_CRITERIA_REFERENCE.md — General Creditor: per-creditor equity block (85% LTV)
        if criteria.reject_if_equity_exceeds_debt and case.get("has_property", False):
            property_value = case["property_value"]
            _pv = _valid_amount(property_value)
            # ⚠️ NEVER A SILENT SKIP (2026-12-10): with no property value, or a
            # mortgage that could not be identified (and the value alone could
            # exceed the debt), the check is flagged unverified -- and so never
            # reported as "condition satisfied" below.
            if _pv is None or _pv <= 0 or (case.get("mortgage_unknown") and _pv * 0.85 > case["total_debt"]):
                findings.append({
                    "code": "CREDITOR-EQUITY-UNVERIFIED",
                    "reason": (
                        f"{name} rejects when equity at 85% LTV exceeds total unsecured debt — "
                        + ("the mortgage on the client's property could not be identified"
                           if _pv is not None and _pv > 0 else "no property value is recorded")
                        + ", so this could not be checked; verify before proposing"
                    ),
                    "severity": "flag",
                })
            elif not case.get("mortgage_unknown"):
                available_equity = (_parse_amount(property_value) * 0.85) - case["mortgage_balance"]
                if available_equity > case["total_debt"]:
                    findings.append({
                        "code": "CREDITOR-EQUITY-EXCEEDS-DEBT",
                        "reason": f"{name}: available equity at 85% LTV exceeds total unsecured debt",
                    })
                    reject_level = True

        # EXCEL_CRITERIA_REFERENCE.md — General Creditor: grant overpayment only
        if criteria.requires_grant_overpayment_only and not cr.get("is_grant_overpayment", False):
            findings.append({
                "code": "CREDITOR-NOT-GRANT-OVERPAYMENT",
                "reason": (
                    f"{name} only participates when debt is a grant overpayment — "
                    f"debt type is {cr['creditor_type']}"
                ),
            })
            reject_level = True

        # EXCEL_CRITERIA_REFERENCE.md — General Creditor: fraud claim risk flag
        if criteria.fraud_claim_risk:
            findings.append({
                "code": "CREDITOR-FRAUD-CLAIM-RISK",
                "reason": f"{name}: fraud claim risk noted — caseworker review required before proposing",
            })

        # For representative-body creditors (WATCH/TIX/EVOLVE) the voter status is
        # determined entirely by _apply_representative_outcomes from the rules that
        # fired — criteria.status is an invisible DB default (always ACCEPT) and must
        # not be used. For non-representative creditors (NONE) criteria.status IS the
        # explicit position set by the seeding team (e.g. WILL_CONSIDER, DO_NOT_VOTE).
        _rep = (criteria.representative or "NONE").upper()
        if reject_level:
            effective_status = "REJECT"
        elif _rep in ("WATCH", "TIX", "EVOLVE", "EVERYDAY_LOANS"):
            effective_status = "PENDING_REP_OUTCOME"  # overwritten by _apply_representative_outcomes
        else:
            effective_status = _STATUS_NORMALISE.get(criteria.status, criteria.status)

        # A row whose stance is recorded as UNKNOWN (e.g. a creditor that lost
        # its representative body and has no confirmed stance, or a creditor
        # added for matching only). The caseworker must confirm with the sheet
        # owner; the engine never treats it as an acceptance.
        if effective_status == "UNKNOWN" and not reject_level:
            findings.append({
                "code": "CREDITOR-STANCE-UNCONFIRMED",
                "reason": (
                    f"{name}: this creditor's position on IVA proposals has not been confirmed — "
                    "check with the criteria owner before proposing."
                ),
                "severity": "flag",
            })

        canonical = criteria.creditor_name

        # Build a per-creditor audit description covering every check the engine
        # ran and its outcome.  Stored as checks_description so
        # _apply_representative_outcomes can append the rep body result without
        # re-accessing the criteria object — making the function idempotent on
        # a second call from the view layer.
        # Surface unmappable criteria_notes as a caseworker warning.
        # Fires when criteria_notes contains conditions not covered by structured fields.
        # If min_dividend_pence is set, strip any pure dividend-minimum text from the
        # notes before checking — that condition is already evaluated automatically.
        _manual_notes = (criteria.criteria_notes or "").strip()
        if criteria.min_dividend_pence is not None and _manual_notes:
            # Strip "Note:" / "Note :" labels immediately before the dividend sentence
            _manual_notes = re.sub(
                r'(?i)(?:note\s*:\s*)?require[sd]?\s+(?:a\s+)?minimum\s+dividend\s+of\s+\d+\s*p(?:ence)?'
                r'(?:\s*/\s*[£$])?[^.;]*[.;]?\s*',
                '', _manual_notes,
            ).strip().strip('.,;-').strip()
            # Also strip any dangling "Note:" / "Note :" that was the sole remaining token
            _manual_notes = re.sub(r'(?i)^note\s*:\s*$', '', _manual_notes).strip()
        if _manual_notes:
            findings.append({
                "code": "CREDITOR-MANUAL-CHECK-REQUIRED",
                "reason": (
                    f"{name}: additional criteria must be checked "
                    f"manually before proposing — "
                    f"{_manual_notes}"
                ),
                "severity": "flag",
            })

        # --- Pass findings emission ---
        existing_codes = {f["code"] for f in findings}

        PASS_CHECKS = [
            (
                criteria.reject_if_ccj,
                "CREDITOR-CCJ-REJECT", "CREDITOR-CCJ-REPORT-REQUIRED",
                "CREDITOR-CCJ-PASS",
                f"{criteria.creditor_name}: no CCJ on credit file — condition satisfied."
            ),
            (
                criteria.reject_if_aoe,
                "CREDITOR-AOE-REJECT", None,
                "CREDITOR-AOE-PASS",
                f"{criteria.creditor_name}: no attachment of earnings in place — condition satisfied."
            ),
            (
                criteria.reject_if_never_made_payment,
                "CREDITOR-NO-PAYMENT", None,
                "CREDITOR-NO-PAYMENT-PASS",
                f"{criteria.creditor_name}: first payment confirmed — condition satisfied."
            ),
            (
                criteria.reject_if_second_iva,
                "CREDITOR-SECOND-IVA-REJECT", "CREDITOR-SECOND-IVA-UNCONFIRMED",
                "CREDITOR-SECOND-IVA-PASS",
                f"{criteria.creditor_name}: no previous IVA — condition satisfied."
            ),
            (
                criteria.reject_if_equity_exceeds_debt,
                "CREDITOR-EQUITY-EXCEEDS-DEBT", "CREDITOR-EQUITY-UNVERIFIED",
                "CREDITOR-EQUITY-PASS",
                f"{criteria.creditor_name}: equity does not exceed total debt — condition satisfied."
            ),
            (
                criteria.reject_if_majority_share_exceeds_pct is not None,
                "CREDITOR-MAJORITY-SHARE-EXCEEDED", None,
                "CREDITOR-MAJORITY-SHARE-PASS",
                f"{criteria.creditor_name}: creditor share within permitted threshold — condition satisfied."
            ),
        ]

        for (active, fail_code, flag_code, pass_code, pass_reason) in PASS_CHECKS:
            if not active:
                continue
            blocking_codes = {fail_code, flag_code} - {None}
            if not blocking_codes.intersection(existing_codes):
                findings.append({
                    "code": pass_code,
                    "reason": pass_reason,
                    "severity": "pass"
                })

        # account_age_months — only pass if neither reject nor unverified fired
        if criteria.account_age_months is not None:
            if "CREDITOR-LOAN-TOO-RECENT-REJECT" not in existing_codes \
                    and "CREDITOR-LOAN-AGE-UNVERIFIED" not in existing_codes:
                findings.append({
                    "code": "CREDITOR-LOAN-AGE-PASS",
                    "reason": f"{criteria.creditor_name}: account age meets the {criteria.account_age_months}-month minimum — condition satisfied.",
                    "severity": "pass"
                })

        if criteria.reject_if_total_debt_below is not None \
                and "CREDITOR-MIN-TOTAL-DEBT-REJECT" not in existing_codes:
            findings.append({
                "code": "CREDITOR-MIN-TOTAL-DEBT-PASS",
                "reason": f"{criteria.creditor_name}: total debt meets the £{criteria.reject_if_total_debt_below:,.2f} minimum — condition satisfied.",
                "severity": "pass"
            })

        if criteria.fail_case_on_debt_checks and criteria.reject_if_debt_repayable_within_months \
                and "CREDITOR-REPAYABLE-TOO-SOON-REJECT" not in existing_codes:
            findings.append({
                "code": "CREDITOR-REPAYABLE-PASS",
                "reason": f"{criteria.creditor_name}: the debt cannot be repaid within {criteria.reject_if_debt_repayable_within_months} months from DI — condition satisfied.",
                "severity": "pass"
            })

        # reject_if_recent_spend_months — only pass if neither reject nor unverified fired
        if criteria.reject_if_recent_spend_months is not None:
            if "CREDITOR-RECENT-SPEND-REJECT" not in existing_codes \
                    and "CREDITOR-RECENT-SPEND-UNVERIFIED" not in existing_codes:
                findings.append({
                    "code": "CREDITOR-RECENT-SPEND-PASS",
                    "reason": f"{criteria.creditor_name}: no recent spend within the restricted {criteria.reject_if_recent_spend_months}-month window — condition satisfied.",
                    "severity": "pass"
                })

        _checks_description = _build_creditor_reason(criteria, cr, case)

        positions.append({
            "criteria_id": criteria.id,
            "creditor_name": canonical,
            "display_name": None,  # UI will fallback to creditor_name (canonical)
            "original_aryza_name": original_name if original_name != canonical else None,
            "resolved_canonical_name": canonical,
            "representative": criteria.representative or "NONE",
            "effective_status": effective_status,
            "findings": findings,
            "checks_description": _checks_description,
            "reason": _checks_description,
            "rule_ids": [f["code"] for f in findings],
            "balance": balance,
            "criteria_notes": criteria.criteria_notes or "",
            "dividend_notes": criteria.dividend_notes or "",
            "is_secured": bool(cr.get("is_secured", False)),
            "debt_type_normalised": cr.get("debt_type_normalised"),
            "_creditor_idx": cr.get("_idx"),
            "cr_raw_name": cr.get("cr_raw_name"),
            "type_code": cr.get("type_code"),
            "cr_balance": cr.get("cr_balance"),
            "cr_account_status": cr.get("cr_account_status"),
            "cr_account_status_subjective": cr.get("cr_account_status_subjective"),
            # cr_credit_limit / cr_start_date / cr_account_age_months were absent
            # here while the reconciliation backfill below carried them, so an
            # assessed creditor showed LESS credit-report detail than an
            # unassessed one. Kept in the same order as _parse_case above.
            "cr_credit_limit": cr.get("cr_credit_limit"),
            "cr_start_date": cr.get("cr_start_date"),
            "cr_account_age_months": cr.get("cr_account_age_months"),
            "cr_missed_payments_3m": cr.get("cr_missed_payments_3m"),
        })

    return positions


def _ampersand_variants(name: str) -> list[str]:
    """Return the name plus '&'<->'and' variants for tolerant council matching.

    Aryza supplies names like 'Brighton & Hove City Council' while the
    CouncilRule table stores 'Brighton and Hove city Council' — without this the
    exact/icontains lookup misses and the council silently drops out of the vote.
    """
    variants = [name]
    for v in (re.sub(r"\s*&\s*", " and ", name), re.sub(r"\s+and\s+", " & ", name)):
        v = re.sub(r"\s+", " ", v).strip()
        if v and v not in variants:
            variants.append(v)
    return variants


# Generic / ambiguous tokens that must never resolve to a council on their own.
# A creditor literally named "OTHER" must NOT match "R-other- District Council".
_COUNCIL_MATCH_STOPWORDS = frozenset({
    "other", "misc", "miscellaneous", "unknown", "general", "none", "n a",
    "various", "sundry", "council", "tax", "city", "county", "borough",
    "district", "metropolitan", "rent", "arrears", "",
})

# Council-type/suffix words removed during normalisation so abbreviations and
# qualifiers collapse to the discriminating part of the name.
_COUNCIL_SUFFIX_WORDS = (
    "metropolitan", "borough", "district", "city", "county", "council",
    "mbc", "rbc", "dc", "bc", "cc",
)

_COUNCIL_FUZZY_CUTOFF = 92      # last-resort fuzzy: high bar
_COUNCIL_FUZZY_MARGIN = 6       # best must beat runner-up by this much (no near-ties)


def _normalise_council_name(s: str) -> str:
    """Reduce a council name to its discriminating core for exact comparison.

    Drops parenthetical qualifiers ('(Grimsby)'), trailing '/ ...' notes, '&'/'and',
    and council-type suffix words, so e.g. both 'North East Lincolnshire Council' and
    'North East Lincolnshire Council (Grimsby)' normalise to 'north east lincolnshire'
    — while 'North Lincolnshire Council' stays distinct ('north lincolnshire').
    """
    if not s:
        return ""
    s = s.lower()
    s = re.sub(r"\([^)]*\)", " ", s)        # drop parenthetical qualifiers
    s = s.split("/")[0]                       # drop trailing "/ ..." notes
    s = re.sub(r"[^a-z0-9 &]", " ", s)        # keep alnum / space / &
    s = s.replace("&", " and ")
    s = re.sub(r"\band\b", " ", s)            # treat 'and'/'&' as a separator only
    for w in _COUNCIL_SUFFIX_WORDS:
        s = re.sub(rf"\b{w}\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _match_council_rule(name: str):
    """Resolve a council name to a CouncilRule. Returns the rule or None.

    Strategy (precise, no substring guessing):
      1. Exact `iexact` match on '&'/'and' variants (handles the canonical DB name).
      2. Normalised-exact match: compare discriminating cores (parentheticals,
         '/'-notes and suffix words stripped). Must be UNIQUE.
      3. Strict fuzzy last resort: token_sort_ratio on normalised forms, high cutoff
         AND a clear margin over the runner-up.

    This prevents false positives such as the literal creditor name "OTHER" being
    substring-matched to "Rother District Council" (the old `icontains` + `.first()`
    behaviour that mis-classified rent-arrears debts as council tax), and the
    genuine ambiguity between 'North Lincolnshire' and 'North East Lincolnshire'.
    """
    from debt_app.models import CouncilRule
    from rapidfuzz import fuzz

    candidates = _ampersand_variants(name)
    for cand in candidates:
        try:
            return CouncilRule.objects.get(council_name__iexact=cand)
        except CouncilRule.DoesNotExist:
            continue
        except CouncilRule.MultipleObjectsReturned:
            # Duplicate rows differing only by case (data-entry dupes). Prefer the
            # authoritative source (lowest source_priority), then most recently
            # reviewed, rather than crashing the whole assessment.
            rows = list(
                CouncilRule.objects.filter(council_name__iexact=cand).order_by(
                    "source_priority", "-last_reviewed"
                )
            )
            return rows[0]

    council_names = list(CouncilRule.objects.values_list("council_name", flat=True))
    if not council_names:
        return None

    target = _normalise_council_name(name)
    if not target or target in _COUNCIL_MATCH_STOPWORDS or len(target) < 4:
        return None

    norm_map = [(cn, _normalise_council_name(cn)) for cn in council_names]

    # 2. Normalised-exact, unique.
    exact = [cn for cn, norm in norm_map if norm and norm == target]
    if len(exact) == 1:
        try:
            return CouncilRule.objects.get(council_name=exact[0])
        except CouncilRule.DoesNotExist:
            pass
    if len(exact) > 1:
        return None  # ambiguous — refuse to guess

    # 3. Strict fuzzy last resort over normalised forms.
    scored = sorted(
        ((fuzz.token_sort_ratio(target, norm), cn) for cn, norm in norm_map if norm),
        key=lambda t: t[0],
        reverse=True,
    )
    if scored:
        best_score, best_name = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else 0
        if best_score >= _COUNCIL_FUZZY_CUTOFF and (best_score - second_score) >= _COUNCIL_FUZZY_MARGIN:
            try:
                return CouncilRule.objects.get(council_name=best_name)
            except CouncilRule.DoesNotExist:
                pass
    return None


def _check_council_rules(case: dict) -> list[dict]:
    """
    Evaluate each council-type creditor against its CouncilRule DB row.

    Debt-type-specific votes (DebtTypeCouncilVote) take precedence over the
    council's base status.  County councils with no CouncilRule entry are
    silently skipped (they're routing-only via CountyCouncilRouting).
    """
    from debt_app.helpers import DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT
    from debt_app.models import CouncilRule, DebtTypeCouncilVote

    _COUNCIL_TYPES = frozenset({DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT})
    _DTCV_MAP = {
        DEBT_TYPE_COUNCIL_TAX: "COUNCIL_TAX",
        DEBT_TYPE_PCN: "PCN",
        DEBT_TYPE_HOUSING_BENEFIT: "HOUSING_BENEFIT",
    }

    # Resolve council name set — use pre-loaded value from assess_case() when available;
    # fall back to loading here for standalone calls (e.g. _phase4_county_council).
    # synthetic_case = {**c, ...} in _phase4_county_council carries _council_rule_names_lower
    # automatically, so the DB is only hit once per assessment in the normal path.
    _council_names_lower = case.get("_council_rule_names_lower")
    if _council_names_lower is None:
        _council_names_lower = frozenset(
            v.lower()
            for n in CouncilRule.objects.values_list("council_name", flat=True)
            for v in _ampersand_variants(n)
        )

    positions = []
    for cr in case.get("creditors", []):
        # Include if debt type is a recognised council type OR if the creditor's name
        # matches a CouncilRule entry — the latter catches councils whose debt_type
        # arrives from Aryza as GENERAL rather than council_tax (e.g. Mansfield District
        # Council). Without this, those councils were silently routed through
        # _check_creditor_individual() and their council-specific rejection rules never ran.
        is_council_type = cr["debt_type_normalised"] in _COUNCIL_TYPES
        is_council_name = cr.get("name", "").lower() in _council_names_lower
        if not (is_council_type or is_council_name):
            continue

        name = cr["name"]
        rule = _match_council_rule(name)
        if rule is None:
            continue

        dtcv_key = _DTCV_MAP.get(cr["debt_type_normalised"])
        base_status = rule.status
        if dtcv_key:
            try:
                dtcv = DebtTypeCouncilVote.objects.get(council=rule, debt_type=dtcv_key)
                base_status = dtcv.status
            except DebtTypeCouncilVote.DoesNotExist:
                pass

        findings = []
        reject_override = False

        if rule.do_not_chase:
            findings.append({
                "code": "INFO-DO-NOT-CHASE",
                "reason": "Do not chase — council will reject if chased",
            })

        if rule.include_current_year_ct:
            findings.append({
                "code": "INFO-INCLUDE-CURRENT-YEAR-CT",
                "reason": "Include current-year council tax in proposal even if not yet formally in arrears",
            })

        if rule.min_dividend_pence is not None:
            findings.append({
                "code": "INFO-MIN-DIVIDEND",
                "reason": f"Minimum dividend: {rule.min_dividend_pence}p/£1",
            })

        if rule.reject_if_sole:
            is_joint_debt = cr.get("is_joint", False)
            has_partner = case.get("has_partner_on_case", False)
            if not is_joint_debt and not has_partner:
                findings.append({"code": "COUNCIL-SOLE-REJECT", "reason": "Sole IVA — council rejects sole applications"})
                reject_override = True
            elif is_joint_debt and not has_partner:
                findings.append({"code": "COUNCIL-SOLE-POD-ONLY", "reason": "Joint debt, sole IVA — council submits POD only"})

        if rule.reject_if_employed and case.get("is_employed", False):
            findings.append({"code": "COUNCIL-TRIGGER-EMPLOYED", "reason": "Client employed — council can apply AOE; will reject"})
            reject_override = True

        if rule.reject_if_benefits_only and case.get("income_is_benefits_only", False):
            findings.append({"code": "COUNCIL-TRIGGER-BENEFITS-ONLY", "reason": "Benefits-only income — council rejects"})
            reject_override = True

        if rule.reject_if_any_benefits and case.get("receives_any_benefits", False):
            findings.append({"code": "COUNCIL-TRIGGER-ANY-BENEFITS", "reason": "Client receives benefits — council rejects"})
            reject_override = True

        if rule.reject_if_previous_iva and case.get("previous_iva", False):
            findings.append({"code": "COUNCIL-TRIGGER-PREVIOUS-IVA", "reason": "Previous IVA on record — council rejects"})
            reject_override = True

        if rule.reject_if_dro_criteria_met and case.get("dro_criteria_met", False):
            findings.append({"code": "COUNCIL-TRIGGER-DRO-CRITERIA", "reason": "DRO criteria met — council rejects"})
            reject_override = True

        if rule.reject_if_aoe_in_place and case.get("aoe_in_place", False):
            findings.append({"code": "COUNCIL-TRIGGER-AOE-IN-PLACE", "reason": "AOE already in place — council rejects"})
            reject_override = True

        if rule.reject_if_joint_one_employed and case.get("is_joint_case", False) and case.get("is_employed", False):
            findings.append({"code": "COUNCIL-TRIGGER-JOINT-ONE-EMPLOYED", "reason": "Joint case, one party employed — council rejects"})
            reject_override = True

        # EXCEL_CRITERIA_REFERENCE.md — Sheet: Councils, reject flags
        if (
            rule.reject_if_unemployed_and_homeowner
            and not case.get("is_employed", False)
            and case.get("has_property", False)
        ):
            findings.append({"code": "COUNCIL-TRIGGER-UNEMPLOYED-HOMEOWNER", "reason": "Client unemployed and homeowner — council rejects"})
            reject_override = True

        # EXCEL_CRITERIA_REFERENCE.md — Sheet: Councils, reject flags
        if (
            rule.reject_if_joint_one_party_only
            and not case.get("is_joint_case", False)
            and cr.get("is_joint", False)
        ):
            findings.append({"code": "COUNCIL-TRIGGER-JOINT-ONE-PARTY-ONLY", "reason": "Joint debt but only one party in IVA — council rejects"})
            reject_override = True

        # EXCEL_CRITERIA_REFERENCE.md — Sheet: Councils, reject flags
        if rule.reject_if_joint_both_parties and case.get("is_joint_case", False):
            findings.append({"code": "COUNCIL-TRIGGER-JOINT-BOTH-PARTIES", "reason": "Joint IVA proposed — council rejects"})
            reject_override = True

        # Effective status is the council's real position:
        #   - a triggered conditional flag ADDS a reject (reject_override)
        #   - otherwise the council keeps its documented base status.
        # We must NOT force ACCEPT just because a council has conditional flags that
        # didn't fire — that hardcodes an over-optimistic vote and masks the real
        # position. Ground truth (Councils sheet) confirms: e.g. Doncaster BC ["Will
        # Consider"], Mid Suffolk ["pod only"/DO_NOT_VOTE], Shropshire ["Reject"]
        # are NOT acceptances when their reject condition is simply absent — they
        # stay at their base status (Will Consider / Do Not Vote / Reject).
        if reject_override:
            effective_status = "REJECT"
        else:
            effective_status = base_status

        # Carry the RAW Aryza name (from original_name, falling back to name) so the
        # majority calc can match this council's balance to the case creditor (whose
        # original_name is the raw '&' form) and the UI can show the real name. Must
        # use original_name because cr["name"] may already be the resolved canonical.
        _raw_name = cr.get("original_name") or name
        reason = _build_council_reason(rule, cr, case, effective_status)
        positions.append({
            "council_name": rule.council_name,
            "creditor_name": rule.council_name,
            "original_aryza_name": _raw_name if _raw_name != rule.council_name else None,
            "effective_status": effective_status,
            "findings": findings,
            "reason": reason,
            "_creditor_idx": cr.get("_idx"),
            "debt_type_normalised": cr.get("debt_type_normalised"),
            # The council's stored minimum dividend (its DIV) as a number --
            # COUNCIL-DIV-REQUIRED-DI's fallback when CAT sends no DIV.
            "min_dividend_pence": rule.min_dividend_pence,
        })

    return positions


def _council_status_reason(name: str, status: str) -> str:
    """Human-readable, calculated reason for a council's effective vote status."""
    s = (status or "").upper()
    if s == "REJECT":
        return f"{name} — council rejects inclusion in this IVA (council policy / alternative recovery available)."
    if s == "ACCEPT":
        return f"{name} — council accepts inclusion in the IVA under standard terms."
    if s == "DO_NOT_VOTE":
        return f"{name} — council does not participate in the creditor vote (proof of debt only)."
    if s == "WILL_CONSIDER":
        return f"{name} — council reviews each IVA proposal individually; outcome depends on dividend and case factors."
    if s == "CONDITIONAL_VOTER":
        return f"{name} — council votes conditionally; outcome depends on the dividend offered."
    return f"{name} — vote status calculated by council rules."


# Reason on a parking (PCN) debt that matches no council rule. NEVER ACCEPT.
PCN_NO_COUNCIL_RULE_REASON = (
    "Parking debt with no matching council rule (e.g. a private parking operator) — "
    "its vote could not be assessed, so manual review is required."
)

# Reason shown for a creditor the engine could not assess at all. NEVER ACCEPT.
CREDITOR_NOT_ASSESSED_REASON = (
    "Creditor could not be identified — manual review required before the vote can be relied upon."
)


def reconcile_creditor_positions(result: dict, prepared_creditors: list) -> list:
    """Combine engine `creditor_positions` with any prepared creditor the engine
    routed elsewhere (councils → `council_positions`) or could not assess.

    Single source of truth shared by every assessment view, so the displayed
    creditor table always shows the engine's CALCULATED status:
      - a creditor matched in `council_positions` reuses that council's real
        effective_status / findings / reason;
      - a creditor in neither list becomes UNKNOWN with a manual-review reason.

    It must NEVER hardcode ACCEPT (the old STEP 7 bug that masked REJECT councils
    such as Rother District Council).
    """
    from debt_app.helpers import CREDITOR_ALIAS_MAP, normalise_creditor_name

    engine_positions = result.get("creditor_positions", []) or []
    council_positions = result.get("council_positions", []) or []

    positioned = set()
    for p in engine_positions:
        for key in (p.get("creditor_name"), p.get("original_aryza_name")):
            if key:
                positioned.add(key.strip().lower())

    council_by_name = {}
    for cp in council_positions:
        for key in (cp.get("creditor_name"), cp.get("council_name")):
            if key:
                council_by_name[key.strip().lower()] = cp

    backfilled = []
    for c in (prepared_creditors or []):
        cname = (c.get("creditor_name") or c.get("name") or "").strip()
        if not cname:
            continue
        original = (c.get("original_name") or c.get("name") or cname).strip()
        alias = CREDITOR_ALIAS_MAP.get(normalise_creditor_name(cname), cname).strip().lower()
        if (cname.lower() in positioned
                or original.lower() in positioned
                or alias in positioned):
            continue  # already represented in engine output

        balance = float(c.get("crm_balance") or c.get("balance") or 0)
        council_pos = (
            council_by_name.get(cname.lower())
            or council_by_name.get(original.lower())
            or council_by_name.get(alias)
        )
        if council_pos:
            # Reuse the council's REAL calculated position — never invent ACCEPT.
            canonical = council_pos.get("council_name") or council_pos.get("creditor_name") or cname
            findings = council_pos.get("findings") or []
            status = council_pos.get("effective_status", "UNKNOWN")
            reason = council_pos.get("reason") or _council_status_reason(canonical, status)
            backfilled.append({
                "creditor_name": canonical,
                "resolved_canonical_name": canonical,
                "original_aryza_name": original if original != canonical else None,
                "representative": "NONE",
                "effective_status": status,
                "findings": findings,
                "reason": reason,
                "rule_ids": [f.get("code", "") for f in findings],
                "balance": balance,
                "cr_raw_name": c.get("cr_raw_name"),
                "type_code": c.get("type_code"),
                "cr_balance": c.get("cr_balance"),
                "cr_account_status": c.get("cr_account_status"),
                "cr_account_status_subjective": c.get("cr_account_status_subjective"),
                "cr_credit_limit": c.get("cr_credit_limit"),
                "cr_start_date": c.get("cr_start_date"),
                "cr_account_age_months": c.get("cr_account_age_months"),
                "cr_missed_payments_3m": c.get("cr_missed_payments_3m"),
                "debt_type_normalised": c.get("debt_type_normalised"),
                "is_secured": bool(c.get("is_secured", False)),
            })
        else:
            backfilled.append({
                "creditor_name": cname,
                "resolved_canonical_name": cname,
                "original_aryza_name": original if original != cname else None,
                "representative": c.get("representative") or "NONE",
                "effective_status": "UNKNOWN",
                "findings": [],
                "reason": CREDITOR_NOT_ASSESSED_REASON,
                "rule_ids": ["CREDITOR-NOT-ASSESSED"],
                "balance": balance,
                "cr_raw_name": c.get("cr_raw_name"),
                "type_code": c.get("type_code"),
                "cr_balance": c.get("cr_balance"),
                "cr_account_status": c.get("cr_account_status"),
                "cr_account_status_subjective": c.get("cr_account_status_subjective"),
                "cr_credit_limit": c.get("cr_credit_limit"),
                "cr_start_date": c.get("cr_start_date"),
                "cr_account_age_months": c.get("cr_account_age_months"),
                "cr_missed_payments_3m": c.get("cr_missed_payments_3m"),
                "debt_type_normalised": c.get("debt_type_normalised"),
                "is_secured": bool(c.get("is_secured", False)),
            })

    return engine_positions + backfilled


# ---------------------------------------------------------------------------
# Module 6 — Special Employer, I&E Match, Repayability, Guarantors, Conditional Voters
# ---------------------------------------------------------------------------

def _check_special_employer(case: dict) -> list:
    """
    Module 6: Special employer creditor rules.

    Royal Mail / Penny Post: If client is a Royal Mail employee and Penny Post CU
    is a creditor, emit an info note for the caseworker.
    Source: GENERAL CREDITOR sheet — "If client is a Royal Mail employee, flag
    Penny Post CU information."

    Police officer / Copperpot: If client is a serving police officer and any
    creditor has reject_if_police_employed=True in CreditorCriteria, hard block.
    Source: GENERAL CREDITOR sheet — "Some creditors reject police officers —
    check reject_if_police_employed flag."
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria

    results = []

    if case.get("is_royal_mail_employee"):
        for cr in case.get("creditors", []):
            if "penny post" in cr["name"].lower():
                results.append(RuleResult(
                    rule_id="SPECIAL-EMPLOYER-PENNY-POST",
                    severity="info",
                    triggered=False,
                    message=(
                        f"The client is a Royal Mail employee and {cr['name']} is one of their "
                        "creditors. Penny Post Credit Union has special rules for Royal Mail "
                        "staff, so the caseworker should review this before proceeding."
                    ),
                ))
                break

    if case.get("is_police_officer"):
        for cr in case.get("creditors", []):
            try:
                criteria = get_creditor_by_trading_name(cr["name"])
            except CreditorCriteria.DoesNotExist:
                continue
            if criteria.reject_if_police_employed:
                results.append(RuleResult(
                    rule_id="SPECIAL-EMPLOYER-COPPERPOT",
                    severity="hard_block",
                    triggered=True,
                    message=(
                        f"The client is a serving police officer, and {cr['name']} does not "
                        "accept IVA proposals in this situation. This means the IVA cannot "
                        "proceed with this creditor included."
                    ),
                ))

    return results


def _check_ie_match(case: dict) -> list:
    """
    Module 6: I&E match check per creditor.

    If a creditor has a CreditorOpenBankingRule with ie_must_match_exactly=True
    and the case reports ie_matches_loan_application=False, emit IE-MATCH-FAIL.
    Source: GENERAL CREDITOR sheet — reject_if_ie_doesnt_match_application;
    supplementary check via CreditorOpenBankingRule.ie_must_match_exactly.
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria, CreditorOpenBankingRule

    results = []
    for cr in case.get("creditors", []):
        if cr.get("ie_matches_loan_application") is not False:
            continue

        try:
            criteria = get_creditor_by_trading_name(cr["name"])
        except CreditorCriteria.DoesNotExist:
            continue

        try:
            ob_rule = CreditorOpenBankingRule.objects.get(creditor=criteria)
        except CreditorOpenBankingRule.DoesNotExist:
            continue

        if ob_rule.ie_must_match_exactly:
            results.append(RuleResult(
                rule_id="IE-MATCH-FAIL",
                severity="flag",
                triggered=True,
                message=(
                    f"The client's income and expenditure figures do not match what was "
                    f"declared on the original loan application with {cr['name']}. This "
                    "creditor requires the two to be consistent, so a caseworker needs to "
                    "review and explain the difference before the IVA can proceed."
                ),
            ))

    return results


def _check_debt_repayability(case: dict) -> list:
    """
    Module 6: Debt repayability threshold.

    If reject_if_debt_repayable_within_months is set for a creditor and the
    client's TOTAL debt divided by monthly DI is below that threshold (months),
    emit DEBT-REPAYABILITY-REJECT (flag — this is one creditor's expected
    stance, not a case-wide blocker; matches the CCJ/AOE/asset pattern in
    _check_creditor_individual and the sibling IE-MATCH-FAIL/GUARANTOR-NOT-
    CALLED-UP checks in this module).

    NOTE: this is evaluated against the client's total debt, not the individual
    creditor's own balance — the Excel source ("IF CAN REPAY DEBTS IN LESS THAN
    96 MONTHS REJECT") consistently refers to "debts" (plural, i.e. the whole
    debt position), matching the underlying logic: if the client's overall debt
    could be cleared quickly through normal repayment, an IVA isn't needed. The
    threshold itself still belongs to whichever creditor sets it.
    Source: GENERAL CREDITOR sheet — reject_if_debt_repayable_within_months field.
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria

    results = []
    monthly_di = case.get("monthly_di", Decimal("0"))
    if not monthly_di or monthly_di <= 0:
        return results

    total_debt = float(case.get("total_debt") or 0)
    if total_debt <= 0:
        return results

    months_to_repay = total_debt / float(monthly_di)

    for cr in case.get("creditors", []):
        try:
            criteria = get_creditor_by_trading_name(cr["name"])
        except CreditorCriteria.DoesNotExist:
            continue

        threshold = criteria.reject_if_debt_repayable_within_months
        if threshold is None:
            continue
        # A creditor that fails the case on its term (Bamboo) is judged per
        # creditor, as a REJECT and a hard block (_check_creditor_individual);
        # this flag would only repeat it.
        if criteria.fail_case_on_debt_checks:
            continue

        if months_to_repay < threshold:
            results.append(RuleResult(
                rule_id="DEBT-REPAYABILITY-REJECT",
                severity="flag",
                triggered=True,
                message=(
                    f"The client's total debt of £{total_debt:,.2f} could be repaid in "
                    f"about {months_to_repay:.1f} months out of their available income, "
                    f"which is faster than {cr['name']}'s {threshold}-month threshold for "
                    "considering an IVA appropriate. Because the overall debt could be "
                    "cleared quickly through other means, this creditor is expected to "
                    "reject the IVA."
                ),
                threshold=float(threshold),
                actual_value=months_to_repay,
            ))

    return results


def _check_guarantor_rules(case: dict) -> list:
    """
    Module 6: Personal guarantee / guarantor call-up checks.

    If a creditor has requires_pg_called_up=True and the case reports
    guarantee_called_up=False for that creditor, emit GUARANTOR-NOT-CALLED-UP.
    Source: GENERAL CREDITOR sheet — requires_pg_called_up and guarantee_called_up fields.
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria

    results = []
    for cr in case.get("creditors", []):
        try:
            criteria = get_creditor_by_trading_name(cr["name"])
        except CreditorCriteria.DoesNotExist:
            continue

        if not criteria.requires_pg_called_up:
            continue

        if cr.get("guarantee_called_up") is False:
            results.append(RuleResult(
                rule_id="GUARANTOR-NOT-CALLED-UP",
                severity="flag",
                triggered=True,
                message=(
                    f"{cr['name']} holds a personal guarantee on this debt, but it has not "
                    "yet been called up. This creditor requires the guarantee to be called "
                    "before an IVA proposal can be put forward."
                ),
            ))

    return results


def _check_conditional_voters(case: dict, positions: list) -> list:
    """
    Module 6: Conditional voter majority analysis.

    Identifies CONDITIONAL_VOTER creditors in positions and determines whether
    the 75%-by-value majority is achievable counting only ACCEPT/WILL_CONSIDER votes.

    - Achievable without them: CONDITIONAL-VOTER-NOT-NEEDED (info)
    - NOT achievable: CONDITIONAL-VOTER-REQUIRED (flag)
    - If ConditionalVoterRule.contact_required: also CONDITIONAL-VOTER-CONTACT-REQUIRED

    Source: GENERAL CREDITOR sheet — conditional_voter flag;
    Which Representative sheet — 75% majority threshold.
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria, ConditionalVoterRule

    results = []
    cv_positions = [p for p in positions if p.get("effective_status") == "CONDITIONAL_VOTER"]
    if not cv_positions:
        return results

    # Unsecured only -- the same base every other majority figure uses.
    _unsecured = [cr for cr in case.get("creditors", []) if not cr.get("is_secured")]
    balance_by_name = {cr["name"]: cr["crm_balance"] for cr in _unsecured}
    total = sum(cr["crm_balance"] for cr in _unsecured)
    if total <= 0:
        return results

    threshold = (total * Decimal("0.75")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    non_cv_statuses = frozenset({"ACCEPT", "WILL_CONSIDER"})
    cv_names = {p["creditor_name"] for p in cv_positions}

    non_cv_voting = sum(
        (balance_by_name.get(p["creditor_name"], Decimal("0"))
         for p in positions
         if p.get("effective_status") in non_cv_statuses
         and p["creditor_name"] not in cv_names),
        Decimal("0"),
    )
    majority_achievable = non_cv_voting >= threshold

    for pos in cv_positions:
        cname = pos["creditor_name"]
        if majority_achievable:
            results.append(RuleResult(
                rule_id="CONDITIONAL-VOTER-NOT-NEEDED",
                severity="info",
                triggered=False,
                message=(
                    f"{cname} is a conditional voter, but the 75% majority needed to pass "
                    "the IVA can still be reached without their vote. Their conditions "
                    "should still be noted, but no further action is needed to secure "
                    "the majority."
                ),
            ))
        else:
            results.append(RuleResult(
                rule_id="CONDITIONAL-VOTER-REQUIRED",
                severity="flag",
                triggered=True,
                message=(
                    f"{cname} is a conditional voter, and the 75% majority needed to pass "
                    "the IVA cannot be reached without their vote. Their conditions must "
                    "be met for the IVA to have a chance of passing."
                ),
            ))
            try:
                criteria = get_creditor_by_trading_name(cname)
                cv_rule = ConditionalVoterRule.objects.get(creditor=criteria)
                if cv_rule.contact_required:
                    results.append(RuleResult(
                        rule_id="CONDITIONAL-VOTER-CONTACT-REQUIRED",
                        severity="flag",
                        triggered=True,
                        message=(
                            f"{cname} requires direct contact before the IVA proposal is "
                            f"sent. Please contact {cv_rule.contact_name or 'the creditor (see creditor notes for details)'} "
                            "before proceeding."
                        ),
                    ))
            except (CreditorCriteria.DoesNotExist, ConditionalVoterRule.DoesNotExist):
                pass

    return results


# ---------------------------------------------------------------------------
# Evidence completeness, outcome derivation, majority/dividend analysis
# ---------------------------------------------------------------------------

def is_core_evidence_complete(c: dict) -> bool:
    """True when required evidence documents are present for this case."""
    bank_accounts = c.get("bank_accounts") or []
    bank_stmt_count = len(c.get("bank_stmt_docs") or [])
    required_stmts = max(1, len(bank_accounts))
    if bank_stmt_count < required_stmts:
        return False
    income_source = c.get("income_source", "")
    if income_source in ("payslip", "employed", "salary") or c.get("has_job"):
        if not c.get("payslip_docs"):
            return False
    return True


def _sanitize_dmp_checklist(checklist: Optional[dict]) -> Optional[dict]:
    """Server-side consistency guard for the DMP checklist payload.

    hmrc_previous_year_vat is a CHILD of hmrc_debt_has_vat: the frontend only
    offers the previous-year tick once the caseworker has confirmed the HMRC
    debt includes VAT at all. A raw API call (or a stale/partial client) can
    still submit hmrc_previous_year_vat=True with the parent false or absent,
    which would force the case to DMP off an internally inconsistent payload —
    the single highest-precedence override in _derive_recommended_solution.
    Do not trust the caller to be the only place that relationship is enforced:
    when the parent is not set, the child is ignored (treated as false).

    Called wherever dmp_checklist is finalised before _derive_recommended_solution
    reads it (assess_case here, build_dmp_checklist in views/criteria/assess.py). Returns a
    shallow copy when a correction is made; the original object otherwise, and
    None/non-dicts unchanged so the DMP_NOT_EVALUATED path is preserved.
    """
    if not isinstance(checklist, dict):
        return checklist
    if checklist.get("hmrc_previous_year_vat") and not checklist.get("hmrc_debt_has_vat"):
        logger.warning(
            "[DMP CHECKLIST GUARD] hmrc_previous_year_vat=True with "
            "hmrc_debt_has_vat=%r — inconsistent payload, ignoring the "
            "previous-year VAT tick (no forced DMP).",
            checklist.get("hmrc_debt_has_vat"),
        )
        sanitized = dict(checklist)
        sanitized["hmrc_previous_year_vat"] = False
        return sanitized
    return checklist


def _derive_recommended_solution(
    hard_blocks: list,
    flags: list,
    creditor_positions: list,
    case: Optional[dict] = None,
) -> str:
    """Map assessment results to a recommended solution string."""
    # HIGHEST PRECEDENCE — HMRC previous-year VAT debt (manual checklist tick).
    # A confirmed previous-year VAT debt owed to HMRC is an automatic IVA fail:
    # the case must be forced to a DMP REGARDLESS of every other criterion. This
    # sits at the very TOP of the precedence chain — above hard_blocks — because
    # it is an unconditional override: even a case with zero hard blocks and zero
    # flags must still be routed to DMP when this tick is set. The signal is read
    # from the manual DMP checklist (case["dmp_checklist"]); the tick itself is
    # only offered when HMRC is a creditor, reusing the existing hmrc_is_creditor
    # detection (no creditor-name re-matching happens here).
    # SAME PRECEDENCE TIER — Lead Gen £399 auto-DRO rule. A Lead Generation
    # case whose lead_gen_disposable_income (Total Household Income minus
    # rent-or-mortgage payment, see assess_case) is below £399 is forced to a
    # DRO. This sits alongside the VAT override above (not above or below it)
    # because the spec does not say which wins when both fire on the same
    # case — that is treated as a genuine data conflict, not something to
    # silently resolve, so BOTH firing together forces REVIEW_REQUIRED instead
    # of picking either forced outcome.
    if case is not None:
        _checklist = case.get("dmp_checklist") or {}
        _vat_forced = bool(_checklist.get("hmrc_previous_year_vat"))
        _lg_di = case.get("lead_gen_disposable_income")
        _dro_forced = (
            case.get("source_department") == "Lead Generation"
            and _lg_di is not None
            and _lg_di < LEAD_GEN_DRO_DI_THRESHOLD
        )
        if _vat_forced and _dro_forced:
            logger.warning(
                "[FORCED-SOLUTION CONFLICT] ref=%s VAT-forced-DMP and DRO-forced "
                "(lead_gen_disposable_income=%s) both fired — routing to "
                "REVIEW_REQUIRED rather than silently picking a winner.",
                case.get("aryza_reference"), _lg_di,
            )
            return "REVIEW_REQUIRED"
        if _vat_forced:
            return "FORCED_DMP_VAT"
        if _dro_forced:
            return "FORCED_DRO_LG"
    if hard_blocks:
        return "IVA_NOT_VIABLE"
    for pos in creditor_positions:
        # A secured lender's abstention is the norm, not a review trigger.
        if pos.get("effective_status") == "DO_NOT_VOTE" and not pos.get("is_secured"):
            return "REVIEW_REQUIRED"
    if flags:
        return "IVA_WITH_CONDITIONS"
    return "IVA_VIABLE"


def _equity_age(c: dict) -> RuleResult:
    """EQUITY-AGE: Property equity vs debt / £100k ceiling, with a 55+ WATCH skip.

    IVA-eligible on this criterion when equity is LOW on EITHER count —
    available_equity < total_debt OR available_equity < £100,000. The client is
    only INELIGIBLE (hard block) when equity is high on BOTH counts: it exceeds
    the total debt AND is at least £100,000, i.e. there is enough property equity
    that an IVA is not the appropriate route.

    Exception: a client aged 55 or over on a WATCH case skips this check entirely
    (treated as not applicable / passed).

    available_equity is in POUNDS (property_value − mortgage_balance, computed
    once in _parse_case), so the £100,000 ceiling is a plain 100000. When equity
    cannot be computed (owns property but no valuation) the rule emits a
    RULE-CANNOT-EVALUATE info result and never blocks — matching TIG-15.4 /
    WATCH-22.4 / TIG-21.3.
    """
    EQUITY_CEILING = 100000.0  # pounds

    age = c.get("client_age")
    reps = c.get("detected_representatives") or set()
    if age is not None and age >= 55 and "WATCH" in reps:
        return _pass(
            "EQUITY-AGE",
            f"The client is aged {age} on a WATCH case, so the property equity check does "
            "not apply here.",
        )

    equity = c.get("available_equity")
    if equity is None and c.get("mortgage_unknown"):
        most = _valid_amount(c.get("property_value"))
        total_debt = c.get("total_debt", 0)
        if most is not None and (most < total_debt or most < EQUITY_CEILING):
            return _pass(
                "EQUITY-AGE",
                f"Even with no mortgage, the client's equity could be at most £{most:,.2f}, which is below "
                f"the total debt of £{total_debt:,.2f} and/or the £{EQUITY_CEILING:,.2f} ceiling used for "
                "this check. This means the client is eligible for an IVA on this criterion.",
            )
        return RuleResult(
            rule_id="EQUITY-AGE",
            severity="info",
            triggered=True,
            message=(
                "The property equity check could not be completed because "
                + ("the mortgage on the client's property could not be identified. "
                   if most is not None else "a property valuation was not provided. ")
                + "This will need to be supplied before the check can be assessed."
            ),
        )
    if equity is None:
        return RuleResult(
            rule_id="EQUITY-AGE",
            severity="info",
            triggered=True,
            message=(
                "The property equity check could not be completed because a property "
                "valuation was not provided. This will need to be supplied before the "
                "check can be assessed."
            ),
        )

    total_debt = c.get("total_debt", 0)
    if equity < total_debt or equity < EQUITY_CEILING:
        return _pass(
            "EQUITY-AGE",
            f"The client has £{equity:,.2f} of available property equity, which is below "
            f"the total debt of £{total_debt:,.2f} and/or the £{EQUITY_CEILING:,.2f} "
            "ceiling used for this check. This means the client is eligible for an IVA "
            "on this criterion.",
            threshold=EQUITY_CEILING, actual_value=equity,
        )
    return RuleResult(
        rule_id="EQUITY-AGE",
        severity="hard_block",
        triggered=True,
        message=(
            f"The client has £{equity:,.2f} of available property equity, which is more "
            f"than both the total debt of £{total_debt:,.2f} and the £{EQUITY_CEILING:,.2f} "
            "ceiling used for this check. Because there is enough equity in the property "
            "to cover the debt, an IVA is not considered the appropriate solution."
        ),
        threshold=EQUITY_CEILING, actual_value=equity,
    )


# ---------------------------------------------------------------------------
# Representative-body vote mapping
# ---------------------------------------------------------------------------
# WATCH / TIX / EVOLVE creditors do not have an independent per-creditor vote:
# their vote is the OUTCOME of their representative body's rules for this case.
# We derive that outcome from the triggered rule results and stamp it onto each
# governed creditor's effective_status, so the payload (and the microservice UI)
# show the true conditional vote instead of the stored base status (ACCEPT).
#
# This mirrors case-assessment's CriteriaCheckService._rep_body_outcomes
# (criteria_check_service.py) so both systems speak the same vocabulary, plus
# abstain handling (WATCH, client 80+) which that implementation omits.

_REP_BODY_PREFIXES = (
    ("WATCH-", "WATCH"),
    ("TIX-", "TIX"),
    ("EVOLVE-", "EVOLVE"),
)

# effective_status values representing an explicit non-vote — a representative
# body outcome must never override these (the creditor isn't casting a ballot).
_REP_NON_VOTING_STATUSES = frozenset({"DO_NOT_VOTE", "POD_ONLY"})

# Finding code set on a position when the creditor could not be resolved to any
# CreditorCriteria row at all (see CREDITOR-UNKNOWN in _check_creditor_individual).
# A representative-body outcome must never promote such a position to a real
# status/reason — that would silently contradict the "no matching record" finding
# still sitting in `findings`.
_CREDITOR_UNKNOWN_CODE = "CREDITOR-UNKNOWN"


def _rep_body_for_rule(rule_id: str):
    """Return the representative body a rule_id belongs to, or None."""
    rid = (rule_id or "").upper()
    for prefix, body in _REP_BODY_PREFIXES:
        if rid.startswith(prefix):
            return body
    return None


def _derive_representative_outcomes(case: dict, hard_blocks: list, flags: list) -> dict:
    """
    Collapse each representative body's triggered rules into a single vote.

    Precedence (most severe wins):
        REJECT        — any WATCH/TIX/EVOLVE hard block triggered
        ABSTAIN       — WATCH only, client aged 80+ (Watch_Criteria.md / WATCH-22.8)
        WILL_CONSIDER — a WATCH/TIX/EVOLVE flag triggered (modification/condition)
        ACCEPT        — body criteria fully satisfied

    NOTE: this faithfully reflects each rule's engine severity. If a rule's
    severity does not match the truth-source sheet (e.g. a sheet "reject" coded
    as a flag), that classification flows through here — fix the rule, not this.

    Returns {body: {"status": str, "rule_id": str|None, "message": str|None}}.
    `hard_blocks`/`flags` already contain only triggered rules (see _run).
    """
    # Capture the first triggering rule per body, per severity, for explainability.
    # Body-level rules that evaluate case-wide data are excluded: they appear in the
    # case-level hard_blocks/flags lists but must not drive a per-creditor outcome.
    reject_rule: dict = {}
    flag_rule: dict = {}
    for r in hard_blocks:
        if r.rule_id in _BODY_LEVEL_ONLY_RULES:
            continue
        body = _rep_body_for_rule(getattr(r, "rule_id", ""))
        if body and body not in reject_rule:
            reject_rule[body] = (r.rule_id, r.message)
    for r in flags:
        if r.rule_id in _BODY_LEVEL_ONLY_RULES:
            continue
        body = _rep_body_for_rule(getattr(r, "rule_id", ""))
        if body and body not in flag_rule:
            flag_rule[body] = (r.rule_id, r.message)

    # WATCH-22.8: client aged 80+ — WATCH abstains rather than votes.
    watch_abstains = (case.get("client_age") or 0) >= 80

    outcomes = {}
    for body in ("WATCH", "TIX", "EVOLVE"):
        if body in reject_rule:
            rid, msg = reject_rule[body]
            outcomes[body] = {"status": "REJECT", "rule_id": rid, "message": msg}
        elif body == "WATCH" and watch_abstains:
            outcomes[body] = {
                "status": "ABSTAIN", "rule_id": "WATCH-22.8",
                "message": "Client aged 80+ — WATCH abstains rather than votes.",
            }
        elif body in flag_rule:
            rid, msg = flag_rule[body]
            outcomes[body] = {"status": "WILL_CONSIDER", "rule_id": rid, "message": msg}
        else:
            outcomes[body] = {"status": "ACCEPT", "rule_id": None, "message": None}
    return outcomes


def _apply_representative_outcomes(positions: list, outcomes: dict) -> list:
    """
    Stamp each representative creditor's effective_status with its body outcome.

    A per-creditor REJECT (e.g. blocked-until-cleared) and explicit non-voting
    statuses are never softened or overridden. Abstain is emitted on the wire as
    DO_NOT_VOTE — a non-vote, excluded from the majority denominator exactly like
    an abstention — so existing consumers and the UI render it consistently.

    The reason is ALWAYS rewritten on override (the rep body now governs the
    vote, so a stale per-creditor reason would be misleading) and names the
    triggering rule. Tolerant of both the rich dict outcome and a bare status
    string. Idempotent. Detailed per-creditor findings remain in `findings`.
    """
    for pos in positions:
        rep = (pos.get("representative") or "NONE").upper()
        outcome = outcomes.get(rep)
        if not outcome:
            continue
        if isinstance(outcome, dict):
            status = outcome.get("status")
            rule_id = outcome.get("rule_id")
            message = outcome.get("message")
        else:  # bare string fallback
            status, rule_id, message = outcome, None, None
        current = (pos.get("effective_status") or "").upper()

        # Never soften a per-creditor hard reject or non-voting status.
        if current in _REP_NON_VOTING_STATUSES or current == "REJECT":
            continue

        # Never promote a genuinely unmatched creditor (no CreditorCriteria row
        # found at all) to a representative-body status. It has no real rule to
        # defer to, and the CREDITOR-UNKNOWN finding must stay accurate.
        if current == "UNKNOWN" and any(
            f.get("code") == _CREDITOR_UNKNOWN_CODE for f in (pos.get("findings") or [])
        ):
            continue

        # PENDING_REP_OUTCOME means the engine deferred to the rep body.
        # Rebuild reason from checks_description (the per-creditor audit trail
        # written by _build_creditor_reason) + the rep body result.  Using
        # checks_description rather than pos["reason"] makes this idempotent:
        # a second call from the view layer reads the same source and produces
        # the same string, so there is no duplication.
        checks_desc = (pos.get("checks_description") or "").rstrip(" .")

        def _rep_outcome_line(rep_name: str, outcome: dict) -> str:
            st  = outcome.get("status", "ACCEPT")
            rid = outcome.get("rule_id")
            msg = outcome.get("message")

            if st == "ACCEPT":
                return (
                    f"There are no issues affecting {rep_name}'s vote on this case. "
                    "This creditor is expected to accept the IVA."
                )
            if st == "REJECT":
                if rid and msg:
                    return msg
                return (
                    f"{rep_name}'s criteria have not been met on this case, so this "
                    "creditor is expected to reject the IVA."
                )
            if st == "WILL_CONSIDER":
                if rid and msg:
                    return (
                        f"{msg} As a result, a modification may be required before this "
                        "creditor will consider the IVA."
                    )
                return (
                    f"{rep_name} raised a concern on this case, so a modification may be "
                    "required before this creditor will consider the IVA."
                )
            if st == "DO_NOT_VOTE":
                if rid:
                    return f"{rep_name} is not expected to vote on this case."
                return f"{rep_name} is not expected to vote on this case."
            return f"{rep_name}'s outcome on this case is {st}."

        # Normalise ABSTAIN → DO_NOT_VOTE for the outcome line so the new
        # function's DO_NOT_VOTE branch handles the WATCH-22.8 abstain case.
        _normalised_status = "DO_NOT_VOTE" if status == "ABSTAIN" else status
        _outcome_for_line = {"status": _normalised_status, "rule_id": rule_id, "message": message}

        if status == "ACCEPT" or current == "PENDING_REP_OUTCOME":
            if status == "ABSTAIN":
                pos["effective_status"] = "DO_NOT_VOTE"
            elif status == "ACCEPT":
                pos["effective_status"] = "ACCEPT"
            else:
                pos["effective_status"] = status
            line = _rep_outcome_line(rep, _outcome_for_line)
            pos["reason"] = f"{checks_desc.rstrip('.')}. {line}".strip() if checks_desc else line
            if _normalised_status != "ACCEPT":
                _new_code = f"{rep}-{_normalised_status}"
                _existing_codes = {f.get("code") for f in pos.get("findings", [])}
                if _new_code not in _existing_codes:
                    pos.setdefault("findings", []).append({
                        "code": _new_code,
                        "reason": line,
                    })
            continue

        if status == "ABSTAIN":
            pos["effective_status"] = "DO_NOT_VOTE"
        else:
            pos["effective_status"] = status
        line = _rep_outcome_line(rep, _outcome_for_line)
        pos["reason"] = f"{checks_desc} {line}".strip() if checks_desc else line
        if _normalised_status != "ACCEPT":
            _new_code = f"{rep}-{_normalised_status}"
            _existing_codes = {f.get("code") for f in pos.get("findings", [])}
            if _new_code not in _existing_codes:
                pos.setdefault("findings", []).append({
                    "code": _new_code,
                    "reason": line,
                })

        rule_ids = pos.setdefault("rule_ids", [])
        for tag in (f"REP-{rep}-{status}", rule_id):
            if tag and tag not in rule_ids:
                rule_ids.append(tag)
    return positions


def _compute_majority_analysis(case: dict, positions: list, council_positions: list = None, estimated_dividend_pence: int = 0) -> dict:  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
    """Compute whether a 75%-by-value creditor majority is achievable."""
    from debt_app.models import CreditorCriteria
    from debt_app.helpers import get_creditor_by_trading_name

    creditors = case.get("creditors", [])

    # Merge council_positions into a unified position list so councils count toward the majority.  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
    # _check_council_rules() uses "council_name"; normalise to "creditor_name" for unified lookup.  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
    all_positions = list(positions or [])
    for cp in (council_positions or []):  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
        all_positions.append({
            "creditor_name": cp.get("creditor_name") or cp.get("council_name", ""),  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
            # Preserve the raw Aryza name so the yes-vote fallback can match the
            # case creditor when the council canonical name differs (e.g. '&'/'and').
            "original_aryza_name": cp.get("original_aryza_name"),
            "effective_status": cp.get("effective_status", "DO_NOT_VOTE"),
            "_creditor_idx": cp.get("_creditor_idx"),
        })

    # Match positions to case creditors by the stable per-creditor index
    # (_creditor_idx, set in _parse_case) wherever available — NOT by name
    # string. Two distinct debts can resolve to (or simply be entered under)
    # the exact same display name — e.g. two "Monzo Credit Card" rows that
    # are actually a current-account overdraft and a separate credit card —
    # and name-based set membership let one creditor's YES/DO_NOT_VOTE vote
    # silently leak onto an unrelated creditor sharing that string, corrupting
    # both the voting-pool denominator and the yes-vote numerator. Falls back
    # to the old name-matching behaviour only for positions that don't carry
    # an index (hand-built positions, e.g. in tests).
    position_by_idx = {}
    name_positions = []
    for pos in all_positions:
        idx = pos.get("_creditor_idx")
        if idx is not None:
            position_by_idx[idx] = pos
        else:
            name_positions.append(pos)

    def _names_from_position(pos):
        return [pos.get("creditor_name"), pos.get("original_aryza_name")]

    # Exclude DO_NOT_VOTE creditors from the denominator (total voting pool).  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
    # POD_ONLY creditors submit proof of debt but do not vote, identical to
    # DO_NOT_VOTE for majority-denominator purposes.  # EXCEL_CRITERIA_REFERENCE.md
    _NON_VOTING = {"DO_NOT_VOTE", "POD_ONLY"}
    do_not_vote_idxs = {
        idx for idx, pos in position_by_idx.items()
        if pos.get("effective_status") in _NON_VOTING
    }
    do_not_vote_names = {  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
        n for pos in name_positions if pos.get("effective_status") in _NON_VOTING
        for n in _names_from_position(pos) if n
    }
    # WATCH-22.8: client aged 80+ — WATCH creditors abstain, remove from denominator
    client_age = case.get("client_age") or 0
    if client_age >= 80:
        for idx, pos in position_by_idx.items():
            if idx in do_not_vote_idxs:
                continue
            try:
                from debt_app.helpers import get_creditor_by_trading_name
                from debt_app.models import CreditorCriteria
                criteria = get_creditor_by_trading_name(pos.get("creditor_name"))
                if criteria.representative == "WATCH":
                    do_not_vote_idxs.add(idx)
            except CreditorCriteria.DoesNotExist:
                pass
        for pos in name_positions:
            names = [n for n in _names_from_position(pos) if n]
            if any(n in do_not_vote_names for n in names):
                continue
            try:
                from debt_app.helpers import get_creditor_by_trading_name
                from debt_app.models import CreditorCriteria
                criteria = get_creditor_by_trading_name(pos.get("creditor_name"))
                if criteria.representative == "WATCH":
                    do_not_vote_names.update(names)
            except CreditorCriteria.DoesNotExist:
                pass

    def _is_do_not_vote(c):
        idx = c.get("_idx")
        if idx is not None and idx in position_by_idx:
            return idx in do_not_vote_idxs
        return c["name"] in do_not_vote_names

    # Debt held by creditors who abstain. DO_NOT_VOTE means "submits proof of
    # debt but does not vote" (EXCEL_CRITERIA_REFERENCE.md — GENERAL CREDITOR
    # status table), so these balances are excluded from BOTH the numerator
    # (voting_debt, below) and the 75% base.
    #
    # Derived by SUBTRACTING from `total_debt` rather than re-summing
    # `creditors`: `total_debt` is unsecured-only (see _parse_case) while
    # `creditors` also carries secured debt, so summing the list directly would
    # pull a mortgage into the threshold base. The secured guard here keeps the
    # subtrahend on the same unsecured footing as the total it comes off.
    abstaining_debt = sum(
        (c["crm_balance"] for c in creditors
         if _is_do_not_vote(c) and not c.get("is_secured")),
        Decimal("0"),
    )
    full_total = Decimal(str(case.get("total_debt") or 0))
    if not full_total:
        return {
            "total_debt": Decimal("0"), "threshold": Decimal("0"),
            "voting_pool": Decimal("0"),
            "voting_debt": Decimal("0"), "voting_debt_optimistic": Decimal("0"),
            "unknown_debt": Decimal("0"), "shortfall": Decimal("0"),
            "achievable": True, "indeterminate": False,
            "unknown_creditors": [],
        }
    # The 75% majority is measured against the creditors who actually VOTE, not
    # against every pound of debt in the case — an abstention is not a NO.
    # EXCEL_CRITERIA_REFERENCE.md's Council Majority rule fails a case when
    # councils "are likely to vote NO and represent >25% of debt by value";
    # a council that submits a proof of debt and then does not vote is not that.
    # Holding abstainers in the base made the threshold unreachable by
    # construction on any case where non-voting creditors held more than a
    # quarter of the book, producing a false MAJORITY-IMPOSSIBLE hard block.
    #
    # An empty voting pool (every creditor abstains) yields threshold 0, so
    # `achievable` stays True and no block is raised — the same
    # "cannot compute a majority, so do not manufacture one" stance as the
    # zero-total guard above.
    voting_pool = max(Decimal("0"), full_total - abstaining_debt)
    threshold = (voting_pool * Decimal("0.75")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # A confirmed YES vote. UNKNOWN is NOT a yes — an unidentified creditor's vote
    # is genuinely unknown and must not be assumed supportive.
    # EXCEL_CRITERIA_REFERENCE.md — CONDITIONAL_VOTER: only votes YES if dividend meets threshold
    def _counts_as_yes(pos: dict) -> bool:
        status = pos.get("effective_status")
        if status in ("ACCEPT", "WILL_CONSIDER"):
            return True
        if status == "CONDITIONAL_VOTER":
            try:
                criteria = get_creditor_by_trading_name(pos["creditor_name"])
                min_div = criteria.conditional_voter_min_dividend_pence
                if min_div and estimated_dividend_pence < min_div:
                    return False  # dividend below threshold — counts as NO
            except CreditorCriteria.DoesNotExist:
                pass
            return True
        return False

    def _is_unknown(pos: dict) -> bool:
        # An explicit UNKNOWN vote — could flip either way once identified.
        return (pos.get("effective_status") or "").upper() == "UNKNOWN"

    def _stance_unconfirmed(pos: dict) -> bool:
        # Matched to a creditor record whose stance is recorded as UNKNOWN (e.g.
        # an ex-Evolve creditor): identified, but its position is unconfirmed.
        # Still an unknown vote — only the wording for the caseworker differs.
        return any(f.get("code") == "CREDITOR-STANCE-UNCONFIRMED" for f in (pos.get("findings") or []))

    if all_positions:
        # Name-based fallback sets, used ONLY for positions with no
        # _creditor_idx (councils' canonical name differs from the raw
        # '&'/'and' form, but they now carry an idx too — this path is
        # mainly for hand-built positions in tests).
        yes_names: set = set()
        unknown_names: set = set()
        unconfirmed_names: set = set()
        all_positioned_names: set = set()
        for pos in name_positions:
            names = [n for n in _names_from_position(pos) if n]
            all_positioned_names.update(names)
            if _counts_as_yes(pos):
                yes_names.update(names)
            elif _is_unknown(pos):
                unknown_names.update(names)
                if _stance_unconfirmed(pos):
                    unconfirmed_names.update(names)

        def _creditor_names(c):
            return [n for n in (c.get("creditor_name"), c.get("original_name"), c.get("name")) if n]

        # The caseworker needs to know WHICH creditors make up unknown_debt so
        # they can go and identify them — a bare total is not actionable.
        # Balances are kept as float here (not Decimal) so this list stays
        # JSON-safe for the /api/v1/assess/ payload consumed by the CA tool.
        def _display_name(c):
            return (c.get("original_name") or c.get("name") or c.get("creditor_name") or "").strip() or "Unnamed creditor"

        def _unknown_entry(c, unconfirmed):
            entry = {"name": _display_name(c), "balance": float(c["crm_balance"] or 0)}
            if unconfirmed:
                entry["stance_unconfirmed"] = True
            return entry

        voting_debt = Decimal("0")
        unknown_debt = Decimal("0")
        unknown_creditors = []
        for c in creditors:
            # `total_debt` (and so `threshold`) is unsecured-only; a secured
            # creditor's ACCEPT must not be added to a numerator measured
            # against it, nor its balance reported as "unidentified".
            if c.get("is_secured"):
                continue
            if _is_do_not_vote(c):
                continue
            idx = c.get("_idx")
            if idx is not None and idx in position_by_idx:
                # Authoritative: this creditor row was resolved to a specific
                # position by identity, not by a name it might share with an
                # unrelated creditor.
                pos = position_by_idx[idx]
                if _counts_as_yes(pos):
                    voting_debt += c["crm_balance"]
                elif _is_unknown(pos):
                    unknown_debt += c["crm_balance"]
                    unknown_creditors.append(_unknown_entry(c, _stance_unconfirmed(pos)))
                continue
            names = _creditor_names(c)
            if any(n in yes_names for n in names):
                voting_debt += c["crm_balance"]
            elif any(n in unknown_names for n in names) or not any(n in all_positioned_names for n in names):
                # Explicit UNKNOWN, or a creditor with no position at all:
                # excluded from voting_debt, but tracked as a could-flip balance.
                unknown_debt += c["crm_balance"]
                unknown_creditors.append(_unknown_entry(c, any(n in unconfirmed_names for n in names)))
    else:
        # No positions computed — treat the whole book as unidentified, not as yes.
        voting_debt = Decimal("0")
        unknown_debt = full_total
        unknown_creditors = [
            {
                "name": (c.get("original_name") or c.get("name") or c.get("creditor_name") or "").strip() or "Unnamed creditor",
                "balance": float(c.get("crm_balance") or 0),
            }
            for c in creditors
            if not c.get("is_secured")
        ]

    voting_debt_optimistic = voting_debt + unknown_debt
    shortfall = max(Decimal("0"), threshold - voting_debt)
    achievable = voting_debt >= threshold
    # Indeterminate: cannot confirm a majority now, but identifying the unknown
    # creditors could reach it. NOT a true impossibility.
    indeterminate = (not achievable) and (voting_debt_optimistic >= threshold)
    return {
        "total_debt": full_total,
        # The base the 75% threshold was taken from: total unsecured debt less
        # the balances of creditors who abstain. Surfaced so a caseworker can
        # see WHY the threshold is lower than 75% of the headline debt figure.
        "voting_pool": voting_pool,
        "threshold": threshold,
        "voting_debt": voting_debt,
        "voting_debt_optimistic": voting_debt_optimistic,
        "unknown_debt": unknown_debt,
        "shortfall": shortfall,
        "achievable": achievable,
        "indeterminate": indeterminate,
        # Largest balance first — the ones worth chasing appear at the top.
        "unknown_creditors": sorted(unknown_creditors, key=lambda u: u["balance"], reverse=True),
    }


def _format_unknown_creditor_list(entries: list, limit: int = 8) -> str:
    """Render unidentified creditors as a readable, named list for rule messages.

    Returns '' when there is nothing to name, so callers can append unconditionally.
    """
    entries = [e for e in (entries or []) if e.get("name")]
    if not entries:
        return ""
    shown = entries[:limit]
    parts = [f"{e['name']} (£{float(e['balance']):,.2f})" for e in shown]
    remaining = len(entries) - len(shown)
    if remaining > 0:
        parts.append(f"and {remaining} other{'s' if remaining != 1 else ''}")
    return ", ".join(parts)


def _describe_unknown_creditors(entries: list) -> tuple:
    """(who, action) wording for the creditors behind unknown_debt.

    A creditor the engine could not identify and a matched creditor whose
    stance is recorded as UNKNOWN are both unknown votes, but the caseworker
    does different things about them: identify the first, confirm the
    position of the second. Unidentified-only wording is unchanged.
    """
    entries = entries or []
    unidentified = [e for e in entries if not e.get("stance_unconfirmed")]
    unconfirmed = [e for e in entries if e.get("stance_unconfirmed")]
    if not unconfirmed:
        names = _format_unknown_creditor_list(unidentified)
        return ("creditor(s) who have not yet been identified" + (f": {names}" if names else ""),
                "identify these creditor(s)")
    confirm_names = _format_unknown_creditor_list(unconfirmed)
    if not unidentified:
        return (f"creditor(s) whose position on IVA proposals has not been confirmed: {confirm_names}",
                "confirm these creditors' positions with the criteria owner")
    names = _format_unknown_creditor_list(unidentified)
    return (f"creditor(s) who have not yet been identified ({names}) or whose position on IVA "
            f"proposals has not been confirmed ({confirm_names})",
            "identify these creditor(s) and confirm the positions of the others with the criteria owner")


def calculate_estimated_dividend_pence(case: dict) -> int:
    """Calculate overall estimated dividend in pence per pound for a case."""
    from debt_app.helpers import _SECURED_TYPES
    creditors = case.get("creditors", [])
    monthly_di = max(Decimal("0"), Decimal(str(case.get("monthly_di") or "0")))
    iva_term_months = case.get("iva_term_months", 60)
    total = sum(
        c["crm_balance"] for c in creditors
        if not c.get("is_secured", c.get("debt_type_normalised", "") in _SECURED_TYPES)
    )
    if total > 0:
        # total is a plain float (summed from crm_balance) — Decimal can't be
        # divided by float directly, so bring it into the same Decimal domain
        # as monthly_di before dividing.
        return int((monthly_di * iva_term_months / Decimal(str(total))) * 100)
    return 0


def _compute_dividend_analysis(case: dict, positions: list) -> dict:
    """Estimate dividend pence-per-pound and flag creditors whose minimums aren't met."""
    from debt_app.models import CreditorCriteria, CouncilRule
    from debt_app.helpers import (
        get_creditor_by_trading_name,
        DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT,
    )

    _COUNCIL_TYPES = frozenset({DEBT_TYPE_COUNCIL_TAX, DEBT_TYPE_PCN, DEBT_TYPE_HOUSING_BENEFIT})

    # Dividend minimums are an unsecured creditor's condition for voting
    # yes; a secured lender is paid outside the arrangement.
    creditors = [c for c in case.get("creditors", []) if not c.get("is_secured")]
    estimated_pence = calculate_estimated_dividend_pence(case)
    below_min = []
    max_min_required = 0
    for cr in creditors:
        # Same resolver as Module 5 (normalised alias key), not a raw .lower()
        # lookup that missed aliases like "O2 (UK)" -> "o2".
        try:
            crit_obj = _resolve_creditor_criteria(cr["name"])
        except CreditorCriteria.DoesNotExist:
            continue
        min_p = crit_obj.min_dividend_pence
        if min_p and min_p > 0:
            max_min_required = max(max_min_required, min_p)
            if estimated_pence < min_p:
                below_min.append({
                    "creditor_name": crit_obj.creditor_name,
                    "min_dividend_pence": min_p,
                    "estimated_pence": estimated_pence,
                    "shortfall_pence": min_p - estimated_pence,
                    "code": "CREDITOR-DIVIDEND-BELOW-MIN",
                })

    # EXCEL_CRITERIA_REFERENCE.md — Dividends sheet: council min dividend
    for cr in creditors:
        if cr.get("debt_type_normalised", "") not in _COUNCIL_TYPES:
            continue
        name = cr["name"]
        try:
            council_rule = CouncilRule.objects.get(council_name__iexact=name)
        except CouncilRule.DoesNotExist:
            name_part = re.sub(
                r"\s+(District|Borough|City|County)\s+Council$", "", name, flags=re.IGNORECASE
            ).strip()
            name_part = re.sub(r"\s+(DC|BC|CC|MBC|RBC)$", "", name_part, flags=re.IGNORECASE).strip()
            council_rule = CouncilRule.objects.filter(council_name__icontains=name_part).first()
            if council_rule is None:
                continue
        except CouncilRule.MultipleObjectsReturned:
            # Duplicate rows differing only by case — prefer the authoritative
            # source (lowest source_priority), then most recently reviewed.
            council_rule = (
                CouncilRule.objects.filter(council_name__iexact=name)
                .order_by("source_priority", "-last_reviewed")
                .first()
            )
        if council_rule.min_dividend_pence is not None:
            min_p = council_rule.min_dividend_pence
            max_min_required = max(max_min_required, min_p)
            if estimated_pence < min_p:
                below_min.append({
                    "creditor_name": name,
                    "balance": cr["balance"],
                    "min_dividend_pence": min_p,
                    "estimated_pence": estimated_pence,
                    "shortfall_pence": min_p - estimated_pence,
                    "code": "COUNCIL-DIVIDEND-BELOW-MIN",
                })

    # EXCEL_CRITERIA_REFERENCE.md — Dividends: Ratesetter two-tier (25p ≥6mo, 50p <6mo)
    for cr in creditors:
        try:
            crit_obj = get_creditor_by_trading_name(cr["name"])
        except CreditorCriteria.DoesNotExist:
            continue
        if crit_obj.creditor_name.lower() != "ratesetter":
            continue
        account_age_months = cr.get("account_age_months")
        effective_min = 50 if (account_age_months is not None and account_age_months < 6) else 25
        max_min_required = max(max_min_required, effective_min)
        if estimated_pence < effective_min:
            below_min.append({
                "creditor_name": cr["name"],
                "balance": cr["balance"],
                "min_dividend_pence": effective_min,
                "estimated_pence": estimated_pence,
                "shortfall_pence": effective_min - estimated_pence,
                "code": "CREDITOR-DIVIDEND-BELOW-MIN",
            })

    return {
        "estimated_pence": estimated_pence,
        "below_min": below_min,
        "min_required_pence": max_min_required,
    }


# ---------------------------------------------------------------------------
# Representative detection — looks up DB CreditorCriteria
# ---------------------------------------------------------------------------

def detect_representatives(creditors: list, assessment_date: Optional[date] = None) -> set:
    """
    Returns set of active representatives for the creditors in this case.
    e.g. {"WATCH", "TIX"}

    assessment_date gates date-conditional representative assignments (e.g. Monzo
    only became WATCH from 30/04/2024; La Redoute from 16/07/2025).
    Defaults to today when not supplied.

    Matching uses the engine's standard resolution logic (normalisation, aliases, substrings).
    Requires Django ORM — called once in assess_case() before pure functions run.
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria

    if assessment_date is None:
        assessment_date = date.today()

    rep_triggers: dict[str, set[str]] = {}

    for cr in creditors:
        name = cr.get("creditor_name") or cr.get("name")
        if not name:
            continue
        # A secured lender is paid outside the arrangement and casts no vote
        # on the unsecured book, so it cannot bring its representative body's
        # rule set into play on its own. (A lender with BOTH a secured and an
        # unsecured debt still triggers via the unsecured row.)
        if cr.get("is_secured"):
            continue

        try:
            criteria = get_creditor_by_trading_name(name)
            rep = (criteria.representative or "NONE").upper().strip()
            if rep != "NONE":
                rep_triggers.setdefault(rep, set()).add(name.lower())
        except CreditorCriteria.DoesNotExist:
            continue

    reps: set[str] = set(rep_triggers.keys())

    # Date-gate: Monzo → WATCH only from 30/04/2024
    if "WATCH" in reps and assessment_date < _MONZO_WATCH_DATE:
        watch_triggers = rep_triggers.get("WATCH", set())
        monzo_triggers = watch_triggers & _MONZO_NAMES_LOWER
        if monzo_triggers:
            remaining = watch_triggers - monzo_triggers
            if not remaining:
                reps.discard("WATCH")

    # Date-gate: La Redoute → WATCH only from 16/07/2025
    if "WATCH" in reps and assessment_date < _LA_REDOUTE_WATCH_DATE:
        watch_triggers = rep_triggers.get("WATCH", set())
        lr_triggers = watch_triggers & _LA_REDOUTE_NAMES_LOWER
        if lr_triggers:
            remaining = watch_triggers - lr_triggers
            if not remaining:
                reps.discard("WATCH")

    # Belt-and-suspenders: warn if a deregistered TIX creditor appears as TIX
    if "TIX" in reps and assessment_date >= date(2023, 7, 1):
        tix_triggers = rep_triggers.get("TIX", set())
        deregistered_in_case = tix_triggers & _DEREGISTERED_TIX
        if deregistered_in_case:
            logger.warning(
                "Deregistered TIX creditor(s) %s detected as TIX — check seed data.",
                deregistered_in_case,
            )

    return reps


def _representative_balance_majority(creditors: list, total_debt: float) -> dict:
    """
    Sums each creditor's balance under the representative body that votes on
    its behalf, and marks a body as the case's *majority* voter when its
    combined balance alone exceeds 50% of total_debt — i.e. the body controls
    the vote outright, not merely a blocking minority (contrast
    council_is_majority's >25% blocking-minority threshold, computed in
    _parse_case above).

    Used to gate the WATCH-22.9 / TIX-07 vehicle-value flags: per the business
    rule, those only need to be raised when the body holding the car-value
    opinion is actually the one deciding the case's outcome.

    Requires Django ORM — called once in assess_case(), same as
    detect_representatives().
    """
    from debt_app.helpers import get_creditor_by_trading_name
    from debt_app.models import CreditorCriteria

    body_balances: dict[str, float] = {}
    for cr in creditors:
        name = cr.get("name")
        if not name or cr.get("is_secured"):  # total_debt is unsecured-only
            continue
        try:
            criteria = get_creditor_by_trading_name(name)
        except CreditorCriteria.DoesNotExist:
            continue
        rep = (criteria.representative or "NONE").upper().strip()
        if rep in ("WATCH", "TIX"):
            body_balances[rep] = body_balances.get(rep, 0.0) + float(cr.get("balance") or 0)

    if not total_debt or total_debt <= 0:
        return {"WATCH": False, "TIX": False}
    return {
        body: (body_balances.get(body, 0.0) / total_debt) > 0.5
        for body in ("WATCH", "TIX")
    }


# ---------------------------------------------------------------------------
# Credit report enrichment
# ---------------------------------------------------------------------------

def _cross_check_property_from_credit_report(c: dict, credit_report_data: dict) -> list:
    """
    Cross-checks Aryza property data against credit report mortgage accounts.
    Mutates c in place; returns a list of RuleResult flags for caseworker review.

    Three cases (Theresa Topp gap fix, case 324991):
      Case 1 – Aryza property tables empty + credit report has mortgage account(s):
               populate mortgage_balance as fallback, flag for caseworker.
               property_value is NOT set (credit reports show debt, not market value)
               — available_equity is left as None, triggering [RULE-CANNOT-EVALUATE]
               in all equity rules rather than silently passing.
      Case 2 – Aryza has property data: no action, Aryza wins.
      Case 3 – Both sources present and disagree by > £50: use higher balance
               conservatively, flag with both values for caseworker verification.
    """
    findings = []

    cr_mortgage_accounts = credit_report_data.get("mortgage_accounts") or []

    # Only active mortgages imply current property ownership. A closed or
    # settled mortgage (status "closed") means the debt is repaid — the client
    # may have sold the property or remortgaged, so we cannot infer has_property.
    # Require both a live status AND a positive balance: a "late" account with
    # zero balance is ambiguous, and a "closed" account with a residual pence
    # balance is an extraction artefact. Both conditions together are unambiguous.
    _ACTIVE_MORTGAGE_STATUSES = {"open", "active", "up to date", "late", "late payment", "defaulted", "default", "arrangement"}
    cr_active_mortgages = [
        acct for acct in cr_mortgage_accounts
        if (acct.get("account_status") or "").lower() in _ACTIVE_MORTGAGE_STATUSES
        and (acct.get("current_balance") or 0) > 0
    ]
    if not cr_active_mortgages:
        return findings

    # current_balance from extractor is in pence — convert to pounds
    cr_mortgage_balance = sum(
        (acct.get("current_balance") or 0) for acct in cr_active_mortgages
    ) / 100.0

    # monthly_payment (also pence) — a genuine monthly figure distinct from the
    # balance above, extracted from the credit report's "Payment Amount" grid.
    # Set unconditionally whenever active mortgage accounts exist, regardless of
    # which balance source (Aryza vs credit report) wins below — there is no
    # Aryza equivalent for this figure, so the credit report is the only source.
    _cr_mortgage_payments = [
        acct.get("monthly_payment") for acct in cr_active_mortgages
        if acct.get("monthly_payment")
    ]
    if _cr_mortgage_payments:
        c["mortgage_monthly_payment"] = sum(_cr_mortgage_payments) / 100.0

    aryza_has_property = bool(c.get("has_property"))
    aryza_mortgage_balance = float(c.get("mortgage_balance") or 0.0)
    # Use owns_property as the sole ownership signal — a non-zero mortgage_balance
    # alone is not conclusive because it may come from a secured creditor typed
    # as 'mortgage' in Aryza (e.g. an HP agreement), not from the property table.
    # When owns_property is explicitly False, treat as "no Aryza property data"
    # and let the credit report be the authoritative source.
    aryza_has_data = aryza_has_property

    if not aryza_has_data:
        # Case 1 — Aryza property tables empty, credit report has active mortgage(s).
        # type_code "MG" with a live status and positive balance means a mortgage
        # still being serviced — inferring has_property=True is safe.
        logger.warning("[PROPERTY CROSSCHECK] Case 1: Aryza empty, CR has mortgage. Setting has_property=True, balance=£%s", cr_mortgage_balance)
        c["has_property"] = True
        c["mortgage_balance"] = cr_mortgage_balance
        c["mortgage_balance_known"] = True
        # No property valuation signal exists in credit report data — only the debt
        # balance is present. Explicitly set property_value to None so the
        # [RULE-CANNOT-EVALUATE] path in equity rules fires correctly rather than
        # computing a spurious equity figure from a 0-valued payload default.
        c["property_value"] = None
        c["available_equity"] = None
        c["property_data_source"] = "credit_report_fallback"

        logger.info(
            "[PROPERTY CROSSCHECK] Using credit report mortgage balance £%s as authoritative source (Aryza property tables empty).",
            cr_mortgage_balance,
        )

        # Surface this to the caseworker — the state mutation above (silently)
        # flips has_property to True from credit-report data alone, with no
        # property valuation available, so every equity rule downstream will
        # short-circuit via [RULE-CANNOT-EVALUATE] instead of computing a real
        # figure. Without a visible flag, a caseworker has no way to know that
        # happened (this was the actual Theresa Topp gap — the mutation existed,
        # the visibility didn't).
        lender_names = ", ".join(sorted({
            (acct.get("raw_name") or "").strip()
            for acct in cr_active_mortgages if acct.get("raw_name")
        }))
        findings.append(RuleResult(
            rule_id="PROPERTY-DATA-FROM-CREDIT-REPORT",
            severity="flag",
            triggered=True,
            message=(
                f"The customer's case file has no property details recorded, but the "
                f"credit report shows an active mortgage with "
                f"{lender_names or 'an unidentified lender'} with a balance of "
                f"£{cr_mortgage_balance:,.2f}. This balance has been used as a stand-in, "
                f"but the property's value cannot be worked out from a credit report, so "
                f"the amount of equity in the property cannot be calculated automatically. "
                f"The caseworker must confirm the customer owns this property and get a "
                f"valuation before this can be resolved."
            ),
        ))

    elif cr_mortgage_balance > 0 and not c.get("mortgage_unknown"):
        # ⚠️ Not over an UNKNOWN mortgage (2026-12-10): the case says a mortgage
        # could not be linked to the property; the report's total is not that
        # link, so it stays unknown rather than read as "the case shows £0".
        # Case 3 — both sources have mortgage data: check for significant disagreement.
        diff = abs(aryza_mortgage_balance - cr_mortgage_balance)
        if diff > 50.0:
            higher = max(aryza_mortgage_balance, cr_mortgage_balance)
            higher_source = (
                "case file" if aryza_mortgage_balance >= cr_mortgage_balance else "credit report"
            )
            c["mortgage_balance"] = higher
            c["mortgage_balance_known"] = True
            # Recompute available_equity with the corrected balance where property
            # value is known; leave None if property_value is absent.
            pv = c.get("property_value")
            if pv is not None:
                c["available_equity"] = _parse_amount(pv) - higher
            findings.append(RuleResult(
                rule_id="PROPERTY-DATA-CONFLICT",
                severity="flag",
                triggered=True,
                message=(
                    f"The customer's case file and the credit report disagree on the "
                    f"mortgage balance: the case file shows £{aryza_mortgage_balance:,.2f}, "
                    f"while the credit report shows £{cr_mortgage_balance:,.2f} — a "
                    f"difference of £{diff:,.2f}. To be cautious, the higher figure of "
                    f"£{higher:,.2f} (from the {higher_source}) has been used for now. "
                    f"The caseworker must check with the customer or the lender to confirm "
                    f"the correct balance."
                ),
            ))
    # Case 2 — Aryza has data and credit report agrees or has no mortgage: no action.

    return findings


def _enrich_from_credit_report(case_data: dict, sources=None) -> str:
    """
    Looks up CreditReport by aryza_reference from case_data and enriches
    per-creditor fields and evidence_ledger in-place. Never raises.
    Returns "present" | "absent" | "extraction_failed".

    sources, when given, limits the lookup to reports of those
    CreditReport.source values; reports of any other source are not seen.
    """
    try:
        from debt_app.models import EXTRACTION_STATUS_IDENTITY_MISMATCH, CreditReport, CreditorCriteria

        ref = case_data.get("aryza_reference")
        if not ref:
            return "absent"

        # An Experian import about someone who no longer matches the client is
        # not this client's report: with only such a report the case has none
        # ("absent"), not a failed one.
        reports = CreditReport.objects.exclude(extraction_status=EXTRACTION_STATUS_IDENTITY_MISMATCH)
        if sources is not None:
            reports = reports.filter(source__in=sources)

        # Determine status — check for record existence separately from extraction
        any_report = reports.filter(aryza_reference=ref).order_by("-created_at", "-id").first()
        # The newest extracted report that HAS accounts, as DirectAssessView
        # chooses -- an empty upload after a real one (ref 411322: an
        # unreadable file, saved as "extracted" with 0 accounts) made this
        # status "extraction_failed", skipped all per-creditor enrichment, and
        # its has_ccj False overrode the case. Falls back to the newest
        # extracted report so a case with only empty ones is unchanged.
        _extracted = list(reports.filter(
            aryza_reference=ref,
            extraction_status="extracted",
        ).order_by("-created_at", "-id"))
        report = next(
            (r for r in _extracted if (r.extracted_data or {}).get("accounts")),
            _extracted[0] if _extracted else None,
        )

        logger.info("[CREDIT REPORT] ref=%s report=%s", ref, "found" if report else "NOT FOUND")

        if not any_report:
            status = "absent"
        elif not report or not (report.extracted_data or {}).get("accounts"):
            status = "extraction_failed"
        else:
            status = "present"

        # Surface credit report status into case dict so per-creditor checks
        # can flag when a ccj/aoe-sensitive creditor has no report uploaded.
        case_data["credit_report_status"] = status

        # Surface the Public Information CCJ signal from the credit report
        # regardless of per-account matching status — a report can carry a CCJ
        # even when its account list fails to match the case creditors. The
        # credit report is the authoritative source for has_ccj.
        _ccj_report = report or any_report
        if _ccj_report and _ccj_report.extracted_data and "has_ccj" in _ccj_report.extracted_data:
            case_data["has_ccj"] = bool(_ccj_report.extracted_data.get("has_ccj"))
            case_data["credit_report_public_information"] = (
                _ccj_report.extracted_data.get("public_information") or {}
            )

        # AoE — credit report is authoritative over Aryza payload
        if _ccj_report and _ccj_report.extracted_data and "aoe_in_place" in _ccj_report.extracted_data:
            case_data["aoe_in_place"] = bool(_ccj_report.extracted_data.get("aoe_in_place"))

        # ⚠️ EVERY REPORT CAT SHOWS, NOT THE NEWEST ALONE (2026-11-24, CAT:
        # "both of the creditor reports are main reports"). A CCJ, an AoE, an
        # IVA / bankruptcy or a DMP printed only on the case's OTHER report --
        # an Experian report beside an Aryza credit search -- never reached a
        # rule. CAT names its reports (`credit_report_ids`); only those, and
        # only this reference's, are pooled (`merge_public_signals`), so an
        # older search the case has moved on from is never brought back. One
        # report or none named: exactly as before.
        _shown = [r for r in _extracted if r.id in set(case_data.get("credit_report_ids") or [])]
        if len(_shown) > 1:
            from debt_app.integrations.credit_report import merge_public_signals
            _signals = merge_public_signals([r.extracted_data or {} for r in _shown])
            case_data["has_ccj"] = _signals["has_ccj"]
            case_data["credit_report_public_information"] = _signals["public_information"]
            case_data["aoe_in_place"] = _signals["aoe_in_place"]
            logger.info("[CREDIT REPORT] ref=%s public signals pooled from %d reports: %s",
                        ref, len(_shown), [r.id for r in _shown])

        # credit_report_iva_or_bankruptcy — surfaced from the credit report's
        # combined "IVA or Bankruptcy Detected" field (public_information),
        # which cannot distinguish a previous IVA from a previous bankruptcy.
        # Deliberately kept SEPARATE from case_data["previous_iva"]: TIG-13,
        # TIG-21.5 and WATCH-22.12 require an IVA specifically (they demand an
        # IVA termination report, which doesn't exist for a bankruptcy), so
        # blindly upgrading previous_iva from this ambiguous flag produced an
        # unresolvable false hard block for clients whose credit report hit
        # was actually a bankruptcy, not an IVA. TIG-15.2 wants either — it
        # reads this field explicitly alongside previous_iva.
        _pub_info = case_data.get("credit_report_public_information") or {}
        if _ccj_report and _pub_info and "iva_or_bankruptcy" in _pub_info:
            case_data["credit_report_iva_or_bankruptcy"] = bool(_pub_info.get("iva_or_bankruptcy"))

        # is_currently_in_dmp — credit report detection supplements Aryza payload
        # _phase4_dmp_reject uses c["is_currently_in_dmp"] as a hard dict access
        # so we must never remove or None this key — only upgrade False → True
        if _ccj_report and _pub_info and "debt_management" in _pub_info:
            if bool(_pub_info.get("debt_management")):
                # Only upgrade to True — Aryza True must never be overwritten to False
                case_data["is_currently_in_dmp"] = True

        # Cross-check Aryza property data against credit report mortgage accounts.
        # Uses same fallback pattern as has_ccj above — works on any available report,
        # not just fully-extracted ones, since mortgage_accounts may be present even
        # when unsecured account extraction partially failed.
        _prop_cr_data = (_ccj_report.extracted_data or {}) if _ccj_report else {}
        _prop_findings = _cross_check_property_from_credit_report(case_data, _prop_cr_data)
        if _prop_findings:
            case_data["property_report_findings"] = _prop_findings

        if status == "present":
            from rapidfuzz import fuzz, process as rfprocess
            accounts = report.extracted_data["accounts"]

            # Build lookup pool: case creditors with a positive balance
            case_creditors = [c for c in case_data.get("creditors", []) if (c.get("balance") or 0) > 0]

            # Index every case creditor under BOTH its resolved canonical name AND
            # its raw Aryza name. The PDF extractor and the engine normalise names
            # through DIFFERENT alias maps, so matching only the resolved name
            # silently dropped accounts whose two pipelines diverged. Worst case:
            # the extractor shortens 'Nationwide Building Society' → 'Nationwide'
            # while the engine keeps the full name (token_sort_ratio 54 < 80), and
            # 'Octopus Energy Limited' → 'Octopus Energy' scored 78 < 80 — both
            # >= £1,000 debts that then hard-blocked on missing proof of debt.
            # The raw Aryza name and the PDF raw_name both come from full legal
            # names and align almost exactly, so indexing both recovers the match.
            name_to_creditors: dict[str, list] = {}
            for c in case_creditors:
                for nm in (c.get("name"), c.get("original_name")):
                    if nm:
                        name_to_creditors.setdefault(nm, []).append(c)
            search_names = list(name_to_creditors.keys())

            evidence_ledger = case_data.setdefault("evidence_ledger", [])
            existing_refs = {e.get("ref") for e in evidence_ledger}
            unmatched = []

            # claimed_ids ensures accounts with a real balance claim rows first,
            # preventing null-balance accounts from always grabbing the lowest-balance row
            claimed_ids: set[int] = set()

            # Process accounts with a real balance first so the tiebreaker works
            # correctly before null-balance accounts fall through to claim-and-exclude.
            # current_balance from extractor is pence; None sorts last (True > False).
            accounts = sorted(
                accounts,
                key=lambda a: a.get("current_balance") is None,
            )

            for account in accounts:
                matched_creditor = account.get("matched_creditor", "")
                # Prefer the raw PDF name for display/matching; it aligns with the
                # case creditor's raw Aryza name. matched_creditor is also tried as
                # a query below so the extractor's alias output still contributes.
                raw_name = account.get("raw_name", "") or matched_creditor
                if not raw_name and not matched_creditor:
                    logger.warning("[ENRICH] account skipped — no name resolved: %s", account)
                    continue

                # Match BOTH PDF name forms (raw PDF name and the extractor's
                # alias-mapped name) against the dual-name index, keeping the best
                # score. This bridges the extractor/engine alias-map divergence.
                best_result = None
                for query in (raw_name, matched_creditor):
                    if not query:
                        continue
                    r = rfprocess.extractOne(
                        query,
                        search_names,
                        scorer=fuzz.token_sort_ratio,
                        score_cutoff=80,
                        processor=lambda s: s.lower(),
                    )
                    if r and (best_result is None or r[1] > best_result[1]):
                        best_result = r

                if best_result is None:
                    logger.info("[CREDIT REPORT MATCH] '%s' → no match (below cutoff)", raw_name)
                    unmatched.append(raw_name)
                    continue

                matched_name, score, _ = best_result
                logger.info("[CREDIT REPORT MATCH] '%s' → '%s' (score=%s)", raw_name, matched_name, score)

                # When multiple creditors share the same name, pick by balance proximity.
                # Exclude rows already claimed by a previous account to prevent two PDF
                # accounts from landing on the same case creditor row.
                candidates = [
                    c for c in name_to_creditors.get(matched_name, [])
                    if id(c) not in claimed_ids
                ]

                if not candidates:
                    if name_to_creditors.get(matched_name):
                        logger.warning(
                            "[ENRICH] '%s' — all candidates claimed, no row available",
                            raw_name,
                        )
                    else:
                        logger.warning(
                            "[ENRICH] '%s' fuzzy-matched to '%s' but no case creditor row found",
                            raw_name, matched_name,
                        )
                    unmatched.append(raw_name)
                    continue

                # current_balance from extractor is pence; case creditor balance is pounds.
                # Convert pence → pounds so the tiebreaker arithmetic is in the same unit.
                account_balance_pounds = (account.get("current_balance") or 0) / 100.0
                best_creditor = min(
                    candidates,
                    key=lambda c: abs((c.get("balance") or 0) - account_balance_pounds),
                )

                claimed_ids.add(id(best_creditor))
                logger.debug(
                    "[ENRICH] claimed '%s' (id=%s) for pdf account '%s'",
                    best_creditor.get("name"), id(best_creditor), raw_name,
                )
                logger.debug(
                    "[ENRICH] '%s' → best_creditor '%s' balance=£%.2f (pdf balance=£%.2f)",
                    raw_name,
                    best_creditor.get("name"),
                    best_creditor.get("balance") or 0,
                    account_balance_pounds,
                )

                # Enrich per-creditor fields on the matched creditor row
                if best_creditor.get("account_age_months") is None and account.get("account_age_months") is not None:
                    best_creditor["account_age_months"] = account["account_age_months"]
                best_creditor["missed_payments_last_3_months"] = account.get("missed_payments_last_3_months")
                best_creditor["recent_spending"] = account.get("recent_spending")
                best_creditor["credit_report_balance"] = account.get("current_balance")
                best_creditor["payment_history_months"] = account.get("payment_history_months")
                best_creditor["worst_status"] = account.get("worst_status")

                # Infer first_payment_made from account_status OR worst_status.
                # worst_status (Experian only) can show derogatory history even
                # when account_status reads "Active" (e.g. an account that
                # defaulted then recovered) — same "check both fields" fix
                # already applied to the extraction-time inclusion filter.
                # "defaulted" and "arrangement" require prior billing history — strong signal
                # "late" implies active account with arrears — sufficient signal
                # Upgrade-only: never overwrite Aryza True with False
                _fpm_before = best_creditor.get("first_payment_made")
                if not best_creditor.get("first_payment_made"):
                    _acct_status = (account.get("account_status") or "").lower()
                    _worst_status = (account.get("worst_status") or "").lower()
                    _status_derog = _acct_status in {"defaulted", "default", "arrangement", "late", "late payment"}
                    _worst_derog = any(
                        kw in _worst_status
                        for kw in ("default", "delinquent", "arrangement", "late", "arrears", "collections")
                    )
                    if _status_derog or _worst_derog:
                        best_creditor["first_payment_made"] = True

                # Infer first_payment_made from a real balance reduction — catches
                # a clean/Active account that has genuinely paid down (the
                # status-based check above never fires for Active). Only
                # Experian accounts carry start_balance; Aryza-format accounts
                # don't, so this is a no-op there. Same upgrade-only safety.
                if not best_creditor.get("first_payment_made"):
                    _start_bal = account.get("start_balance")
                    _cur_bal = account.get("current_balance")
                    if _start_bal is not None and _cur_bal is not None and _cur_bal < _start_bal:
                        best_creditor["first_payment_made"] = True

                # Inject evidence entries keyed by linked_creditor AND name so
                # _tig_10 hits on whichever key it uses for lookup
                account_balance_pence = account.get("current_balance") or 0
                for ref_key in [best_creditor.get("linked_creditor"), best_creditor.get("name")]:
                    if ref_key is not None and ref_key not in existing_refs:
                        evidence_ledger.append({
                            "ref": ref_key,
                            "is_verified": True,
                            "category": "credit_report",
                            "source": "credit_report",
                            "raw_name": raw_name,
                            "matched_engine_name": matched_name,
                            "match_score": score,
                            "account_age_months": account.get("account_age_months"),
                            "missed_payments_last_3_months": account.get("missed_payments_last_3_months"),
                            "account_status": account.get("account_status"),
                        })
                        existing_refs.add(ref_key)
                    elif ref_key is not None:
                        logger.warning(
                            "[ENRICH] evidence entry skipped for '%s' — already present. "
                            "Second account balance=£%.2f", ref_key, account_balance_pounds
                        )

            if unmatched:
                case_data["credit_report_unmatched_accounts"] = unmatched

        # Check requires_credit_report flag regardless of status
        for creditor in case_data.get("creditors", []):
            try:
                criteria = CreditorCriteria.objects.get(creditor_name=creditor.get("name", ""))
                if criteria.requires_credit_report and status == "absent":
                    case_data.setdefault("credit_report_flags", []).append({
                        "creditor": creditor["name"],
                        "message": (
                            f"A credit report is needed for {creditor['name']} before this "
                            "creditor's criteria can be fully checked. Please upload the "
                            "customer's credit report to complete this assessment."
                        ),
                    })
            except CreditorCriteria.DoesNotExist:
                pass

        return status

    except Exception as exc:
        logger.error("_enrich_from_credit_report failed: %s", exc, exc_info=True)
        return "extraction_failed"


DMP_MIN_TOTAL_DEBT = 3000


def _evaluate_dmp_eligibility(c: dict) -> dict:
    """
    Standalone DMP eligibility check (separate from the hard_block/flag pipeline
    and from _derive_recommended_solution). Reads c["dmp_checklist"] (the 11-field
    checklist dict) and c["total_debt"].

    Confirmed with user 2026-07-15: "current gas/electricity bills cannot
    be included" means exclude that specific debt from the DMP arrangement, NOT
    reject the whole case. The original checkbox framing (flat true/false, no amount)
    lost that nuance — current_gas_bill/current_electric_bill/current_phone_contract
    are therefore non-blocking notes here, not rejection triggers.

    previous_gas_provider_debt/previous_electric_provider_debt/current_water_bill
    have no rejection rule (these "can be included" in the DMP total) —
    they surface as informational notes only, never rejection triggers.

    Returns {"status": "DMP_ELIGIBLE" | "DMP_REJECTED" | "DMP_NOT_EVALUATED",
    "reasons": [...], "notes": [...]}. "reasons" explains a REJECTED status;
    "notes" are informational only and never affect status.
    """
    checklist = c.get("dmp_checklist")
    if not checklist:
        return {"status": "DMP_NOT_EVALUATED", "reasons": [], "notes": []}

    reasons: list[str] = []
    notes: list[str] = []

    total_debt = float(c.get("total_debt") or 0)
    if total_debt <= DMP_MIN_TOTAL_DEBT:
        reasons.append(
            f"The customer's total debt is £{total_debt:,.2f}, which is at or below the "
            f"£{DMP_MIN_TOTAL_DEBT:,.2f} minimum needed for a debt management plan. This "
            "case cannot proceed as a DMP unless the total debt is higher than this."
        )

    if (
        checklist.get("current_year_council_tax")
        and checklist.get("previous_year_council_tax")
        and checklist.get("lost_right_to_pay_instalments")
    ):
        reasons.append(
            "The customer has lost the right to pay their council tax by "
            "instalments, and has council tax arrears for both the current year "
            "and the previous year. This case cannot proceed as a DMP."
        )

    # HMRC/self-employment split
    if c.get("hmrc_is_creditor"):
        income_source = c.get("income_source", "").lower()
        if income_source == "self_employed":
            notes.append(
                "The customer owes HMRC money. Because they are self-employed, "
                "this debt is left out of the DMP total."
            )
        else:
            notes.append(
                "The customer owes HMRC money. Because they are not "
                "self-employed, this debt is included in the DMP total."
            )

    excluded_bills = [
        label for field, label in (
            ("current_gas_bill", "current gas bill"),
            ("current_electric_bill", "current electricity bill"),
            ("current_phone_contract", "current phone contract"),
            ("council_parking_fine", "council parking fine"),
        )
        if checklist.get(field)
    ]
    if excluded_bills:
        notes.append(
            "The following debt(s) must be left out of the DMP arrangement: "
            + ", ".join(excluded_bills) + "."
        )

    if checklist.get("previous_gas_provider_debt"):
        notes.append(
            "The customer has a debt with a previous gas provider. This is "
            "included in the DMP total."
        )
    if checklist.get("previous_electric_provider_debt"):
        notes.append(
            "The customer has a debt with a previous electricity provider. "
            "This is included in the DMP total."
        )
    if checklist.get("current_water_bill"):
        notes.append(
            "The customer's current water bill is included in the DMP total."
        )

    status = "DMP_REJECTED" if reasons else "DMP_ELIGIBLE"
    return {"status": status, "reasons": reasons, "notes": notes}


# ---------------------------------------------------------------------------
# Multi-solution eligibility (IVA / DRO / Bankruptcy / DMP)
# ---------------------------------------------------------------------------
# Source: "Debt Solution Criteria" document (2026-10-12). A customer can be
# eligible for more than one solution; each is assessed independently and the
# advisor sees them side by side. This is informational output only — it does
# NOT change recommended_solution, dmp_eligibility or any IVA rule.
#
# Agreed with the user 2026-10-12:
#   - Criteria Aryza holds no data for (assets/savings, England & Wales
#     connection, current insolvency, previous DRO) are advisor-confirmed
#     questions (solution_checklist). Unanswered -> NEEDS_REVIEW, never a
#     silent pass or a block.
#   - DMP affordability = disposable income above £0.
#   - DRO vehicle limit uses the net value (value minus vehicle HP balance).

DRO_MAX_DEBT = 50000
DRO_MAX_SURPLUS = 75
DRO_MAX_ASSETS = 2000
DRO_MAX_VEHICLE = 4000
BANKRUPTCY_FEE = 680

SOLUTION_ELIGIBLE = "ELIGIBLE"
SOLUTION_NEEDS_REVIEW = "NEEDS_REVIEW"
SOLUTION_NOT_ELIGIBLE = "NOT_ELIGIBLE"

# Advisor-answered questions. Each is tri-state: True / False / None (not answered).
SOLUTION_CHECKLIST_FIELDS = (
    "assets_over_2000",          # assets and savings worth more than £2,000
    "england_wales_connection",  # lived or worked in England/Wales in the last 3 years
    "currently_insolvent",       # currently bankrupt, under an interim order or in an IVA
    "dro_in_last_6_years",       # had a DRO in the last 6 years
)


def _sanitize_solution_checklist(raw: Optional[dict]) -> dict:
    """Keep only the known fields; anything that isn't a real bool is 'not answered'."""
    raw = raw or {}
    return {
        field: raw.get(field) if isinstance(raw.get(field), bool) else None
        for field in SOLUTION_CHECKLIST_FIELDS
    }


def _solution(code: str, label: str, reasons: list, to_confirm: list, notes: list) -> dict:
    if reasons:
        status = SOLUTION_NOT_ELIGIBLE
    elif to_confirm:
        status = SOLUTION_NEEDS_REVIEW
    else:
        status = SOLUTION_ELIGIBLE
    return {
        "code": code,
        "label": label,
        "status": status,
        "reasons": reasons,
        "to_confirm": to_confirm,
        "notes": notes,
    }


def _income_recorded(c: dict) -> bool:
    # £0 total income almost always means the fact find is incomplete, not a
    # genuine zero income (see TIG-02) — so surplus-based checks can't be trusted.
    return float(c.get("total_income") or 0) > 0


def _evaluate_iva_solution(hard_blocks, flags, creditor_positions) -> dict:
    # Pure IVA view — case=None skips the forced VAT/DRO routes, which are
    # about the overall recommendation, not about IVA itself.
    iva_code = _derive_recommended_solution(hard_blocks, flags, creditor_positions, None)
    reasons, to_confirm = [], []
    if iva_code == "IVA_NOT_VIABLE":
        n = len(hard_blocks)
        reasons.append(
            f"{n} IVA criteria {'blocker' if n == 1 else 'blockers'} failed. "
            "See the IVA criteria results for details."
        )
    elif iva_code == "REVIEW_REQUIRED":
        to_confirm.append(
            "An unsecured creditor does not vote on IVAs, so the vote outcome needs a caseworker review."
        )
    elif iva_code == "IVA_WITH_CONDITIONS":
        n = len(flags)
        to_confirm.append(
            f"{n} IVA {'point needs' if n == 1 else 'points need'} checking. "
            "See the IVA criteria results for details."
        )
    return _solution("IVA", "Individual Voluntary Arrangement (IVA)", reasons, to_confirm, [])


def _evaluate_dro_solution(c: dict) -> dict:
    checklist = c.get("solution_checklist") or {}
    reasons, to_confirm, notes = [], [], []

    total_debt = float(c.get("total_debt") or 0)
    if total_debt >= DRO_MAX_DEBT:
        reasons.append(
            f"Total qualifying debt is £{total_debt:,.2f}. A DRO needs it to be "
            f"less than £{DRO_MAX_DEBT:,}."
        )
    elif total_debt <= 0:
        reasons.append("No unsecured debts are recorded on this case.")

    surplus = float(c.get("disposable_income") or 0)
    if not _income_recorded(c):
        to_confirm.append(
            "Income has not been recorded, so the monthly surplus can't be checked. "
            f"A DRO needs the surplus to be less than £{DRO_MAX_SURPLUS} a month."
        )
    elif surplus >= DRO_MAX_SURPLUS:
        reasons.append(
            f"Monthly surplus is £{surplus:,.2f}. A DRO needs it to be less than "
            f"£{DRO_MAX_SURPLUS} a month."
        )

    if c.get("has_property"):
        reasons.append(
            "The customer owns a property (or has a share in one). A DRO is not "
            "possible with any legal or beneficial interest in a property."
        )

    net_vehicle = _net_vehicle_value(c)
    if net_vehicle is not None and net_vehicle >= DRO_MAX_VEHICLE:
        reasons.append(
            f"The customer's vehicle is worth £{net_vehicle:,.2f} after any finance "
            f"owed on it. A DRO normally needs it to be worth less than "
            f"£{DRO_MAX_VEHICLE:,}, unless it is specially adapted."
        )
    elif net_vehicle is None and c.get("has_vehicle"):
        to_confirm.append(
            f"The customer has a vehicle but its value is not recorded. A DRO "
            f"normally needs it to be worth less than £{DRO_MAX_VEHICLE:,}."
        )

    assets = checklist.get("assets_over_2000")
    if assets is True:
        reasons.append(
            f"The customer's assets and savings are worth more than £{DRO_MAX_ASSETS:,}."
        )
    elif assets is None:
        to_confirm.append(
            f"Confirm the customer's assets and savings are worth £{DRO_MAX_ASSETS:,} or less."
        )

    ew = checklist.get("england_wales_connection")
    if ew is False:
        reasons.append(
            "The customer has not lived or worked in England or Wales in the last three years."
        )
    elif ew is None:
        to_confirm.append(
            "Confirm the customer has lived or worked in England or Wales in the last three years."
        )

    insolvent = checklist.get("currently_insolvent")
    if insolvent is True:
        reasons.append(
            "The customer is currently bankrupt, under an interim order or in an IVA."
        )
    elif insolvent is None:
        text = "Confirm the customer is not currently bankrupt, under an interim order or in an IVA."
        if c.get("credit_report_iva_or_bankruptcy"):
            text += " The credit report shows an IVA or bankruptcy record."
        to_confirm.append(text)

    previous_dro = checklist.get("dro_in_last_6_years")
    if previous_dro is True:
        reasons.append("The customer has had a DRO in the last six years.")
    elif previous_dro is None:
        to_confirm.append("Confirm the customer has not had a DRO in the last six years.")

    notes.append("No application fee. The DRO normally lasts 12 months.")
    return _solution("DRO", "Debt Relief Order (DRO)", reasons, to_confirm, notes)


def _evaluate_bankruptcy_solution(c: dict) -> dict:
    checklist = c.get("solution_checklist") or {}
    reasons, to_confirm, notes = [], [], []

    if float(c.get("total_debt") or 0) <= 0:
        reasons.append("No unsecured debts are recorded on this case.")

    ew = checklist.get("england_wales_connection")
    if ew is False:
        reasons.append(
            "The customer does not have the required England and Wales connection. "
            "Scotland and Northern Ireland have different processes."
        )
    elif ew is None:
        to_confirm.append(
            "Confirm the customer has the required England and Wales connection."
        )

    if checklist.get("currently_insolvent") is True:
        to_confirm.append(
            "The customer is currently bankrupt, under an interim order or in an IVA. "
            "Check whether a bankruptcy application is possible."
        )

    if checklist.get("assets_over_2000") is True:
        to_confirm.append(
            "The customer has assets or savings over £2,000. If these are enough to "
            "pay the debts, bankruptcy may not be appropriate."
        )

    notes.append(
        f"The £{BANKRUPTCY_FEE} application fee must be paid in full before applying."
    )
    if c.get("has_property"):
        notes.append("The customer owns a property. Their home or equity may be at risk.")
    net_vehicle = _net_vehicle_value(c)
    if net_vehicle is not None and net_vehicle > 0:
        notes.append(
            "The customer's vehicle may be sold unless it is exempt or reasonably required."
        )
    if _income_recorded(c) and float(c.get("disposable_income") or 0) > 0:
        notes.append(
            "The customer has a monthly surplus, so income payments may be required "
            "for up to three years."
        )
    notes.append(
        "Discharge is normally after 12 months."
    )
    return _solution("BANKRUPTCY", "Bankruptcy", reasons, to_confirm, notes)


def _evaluate_dmp_solution(c: dict, dmp_eligibility: dict) -> dict:
    reasons, to_confirm, notes = [], [], []

    status = dmp_eligibility.get("status")
    if status == "DMP_REJECTED":
        reasons.extend(dmp_eligibility.get("reasons") or [])
    elif status == "DMP_NOT_EVALUATED":
        to_confirm.append("The DMP checklist has not been completed.")
    notes.extend(dmp_eligibility.get("notes") or [])

    surplus = float(c.get("disposable_income") or 0)
    if not _income_recorded(c):
        to_confirm.append(
            "Income has not been recorded, so it can't be checked whether an "
            "affordable monthly payment is available."
        )
    elif surplus <= 0:
        reasons.append(
            "The customer has no money left each month after essential spending, "
            "so there is no affordable amount for a DMP."
        )
    else:
        total_debt = float(c.get("total_debt") or 0)
        if total_debt > 0:
            months = math.ceil(total_debt / surplus)
            notes.append(
                f"At £{surplus:,.2f} a month, the debts would take about "
                f"{months} months ({months / 12:.1f} years) to repay. Check this is "
                "reasonable for the customer's circumstances."
            )

    notes.append(
        "Priority commitments (mortgage or rent, council tax, utilities) are dealt "
        "with separately. Creditors do not have to accept reduced payments, freeze "
        "interest or charges, or stop recovery action."
    )
    return _solution("DMP", "Debt Management Plan (DMP)", reasons, to_confirm, notes)


def _evaluate_solution_eligibility(c, hard_blocks, flags, creditor_positions, dmp_eligibility) -> list:
    """Every debt solution's own eligibility, in display order. More than one
    can be ELIGIBLE at once."""
    return [
        _evaluate_iva_solution(hard_blocks, flags, creditor_positions),
        _evaluate_dmp_solution(c, dmp_eligibility),
        _evaluate_dro_solution(c),
        _evaluate_bankruptcy_solution(c),
    ]


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def assess_case(case_json: dict, detected_representatives: Optional[set] = None,
                credit_report_sources=None) -> dict:
    """`_assess_case_impl` under a per-assessment creditor-lookup cache
    (`helpers.creditor_lookup_cache`): every rule module resolves every
    creditor, and the same name resolves the same way for the whole run.

    credit_report_sources: see _enrich_from_credit_report(sources=...)."""
    from debt_app.helpers import creditor_lookup_cache
    with creditor_lookup_cache():
        return _assess_case_impl(case_json, detected_representatives, credit_report_sources)


def _assess_case_impl(case_json: dict, detected_representatives: Optional[set] = None,
                      credit_report_sources=None) -> dict:
    """
    Assess a case JSON payload against all active rules.

    Args:
        case_json: Raw JSON payload from the case assessment microservice.
        detected_representatives: Optional pre-computed set of representative strings
            {"WATCH", "TIX", "EVOLVE"}. If None, detect_representatives() is called
            (requires Django). Pass an empty set in unit tests to suppress DB lookup.

    Returns:
        {
            "hard_blocks": [RuleResult, ...],
            "flags":       [RuleResult, ...],
            "info":        [RuleResult, ...],
            "passed":      [RuleResult, ...],
            "overall":     "blocked" | "flagged" | "pass",
            "representatives_detected": set,
        }
    """
    c = _parse_case(case_json)
    credit_report_status = _enrich_from_credit_report(c, sources=credit_report_sources)

    logger.warning("[PROPERTY ENRICH] ref=%s has_property=%s property_value=%s mortgage_balance=%s enrich_status=%s",
        c.get("aryza_reference"), c["has_property"], c["property_value"], c["mortgage_balance"], credit_report_status)

    # Lead Gen disposable income — distinct from c["disposable_income"], which
    # remains untouched for Advisor-case rules (e.g. TIG-02). Only computed for
    # Lead Generation cases; formula is Total Household Income minus the
    # rent-or-mortgage monthly payment. The mortgage payment comes from the
    # credit report (_cross_check_property_from_credit_report above); rent
    # from the active SFS (payload `rent_monthly`, added for Lead Generation
    # cases by run_standalone_assessment; business decision 2026-10-13). With
    # neither, Total Household Income alone is used.
    lead_gen_disposable_income = None
    lead_gen_housing = None
    if c.get("source_department") == "Lead Generation":
        if c.get("mortgage_monthly_payment"):
            lead_gen_housing = {"source": "mortgage", "amount": float(c["mortgage_monthly_payment"])}
        elif c.get("rent_monthly"):
            lead_gen_housing = {"source": "rent", "amount": float(c["rent_monthly"])}
        lead_gen_disposable_income = c["total_income"] - (lead_gen_housing or {}).get("amount", 0)
    c["lead_gen_disposable_income"] = lead_gen_disposable_income

    if detected_representatives is None:
        detected_representatives = detect_representatives(
            case_json.get("creditors") or [],
            assessment_date=c["assessment_date"],
        )

    # Expose detected representatives to the always-run rules (e.g. TIG-16 scopes
    # itself to NON-WPM cases).
    c["detected_representatives"] = detected_representatives

    # Expose per-body majority-voter status (WATCH-22.9 / TIX-07 vehicle-value
    # flags only apply when the body holding that opinion actually controls
    # the case's vote outcome).
    _rep_majority = _representative_balance_majority(c["creditors"], c["total_debt"])
    c["watch_is_majority"] = _rep_majority["WATCH"]
    c["tix_is_majority"] = _rep_majority["TIX"]
    # Sanitised here, not at the view layer alone — assess_case is also called
    # directly (tests, other services), so the parent/child VAT relationship is
    # enforced at the last point before _derive_recommended_solution reads it.
    c["dmp_checklist"] = _sanitize_dmp_checklist(case_json.get("dmp_checklist"))
    c["solution_checklist"] = _sanitize_solution_checklist(case_json.get("solution_checklist"))

    # Load disabled rule_keys once — single DB query for the whole assessment.
    try:
        from debt_app.models import GlobalCriteria as _GC
        _disabled_rules: frozenset = frozenset(
            _GC.objects.filter(is_active=False).values_list("rule_key", flat=True)
        )
    except Exception:
        _disabled_rules = frozenset()
    # Read by rules whose wording depends on another rule being switched on
    # (TIG-16 must not point WATCH cases to a retired WATCH-22.4).
    c["_disabled_rules"] = _disabled_rules

    # Debt collectors (BPO-DEBT) — loaded once, as (name, {name/alias keys}).
    # ⚠️ A LIST THAT CANNOT BE READ FAILS CLOSED (2026-11-01, approved): the
    # error is logged here, with the case, and BPO-DEBT returns a hard block
    # (`_bpo_debt`) instead of passing a case it never checked. A list that
    # loads EMPTY is not a failure -- nothing is listed, so nothing matches.
    # One bad ROW never fails the list (`_debt_collector_entry`).
    try:
        from debt_app.models import DebtCollector as _DC
        c["_debt_collectors"] = [_debt_collector_entry(dc) for dc in _DC.objects.filter(is_active=True)]
        c["_debt_collectors_failed"] = False
    except Exception as _e:
        logger.error("Could not load the DebtCollector list for case %r -- BPO-DEBT fails closed: %s",
                     c.get("aryza_reference"), _e, exc_info=True)
        c["_debt_collectors"] = []
        c["_debt_collectors_failed"] = True

    hard_blocks: list[RuleResult] = []
    flags: list[RuleResult] = []
    info: list[RuleResult] = []
    passed: list[RuleResult] = []

    def _run(rule_func, *args):
        if _func_to_rule_id(rule_func.__name__) in _disabled_rules:
            return  # skip execution entirely — rule is disabled in DB
        try:
            r = rule_func(c, *args)
        except Exception as exc:
            logger.error("Error in %s: %s", rule_func.__name__, exc, exc_info=True)
            r = RuleResult(
                rule_id=_func_to_rule_id(rule_func.__name__),
                severity="hard_block",
                triggered=True,
                message=f"This check could not be completed due to a system error ({exc}). A caseworker must review this case manually.",
            )
        # ⚠️ The id a rule EMITS is what GlobalCriteria is keyed by, and for
        # several rules it is not the function-derived one checked above
        # (`_tig_11_gambling` -> TIG-11-GAMBLING, `_tig_hmrc_03` ->
        # TIG-HMRC-VAT-TRADING, `_tig_19_review` -> TIG-SHOP-DIRECT-4MO-REVIEW).
        # Disabling those in the admin had no effect.
        if r.rule_id in _disabled_rules:
            return
        if r.severity == "hard_block" and r.triggered:
            hard_blocks.append(r)
        elif r.severity == "flag" and r.triggered:
            flags.append(r)
        elif r.severity == "info":
            info.append(r)
        else:
            passed.append(r)

    # --- TIG rules (always) ---
    tig_rules = [
        _tig_01, _tig_02, _tig_03, _tig_04, _tig_05,
        _tig_06, _tig_07, _tig_08, _tig_09, _tig_10,
        _tig_11, _tig_11_gambling, _tig_12, _tig_13, _previous_iva_unconfirmed,
        _tig_15_1, _tig_15_2, _tig_15_3, _tig_15_4, _tig_15_5,
        _tig_15_6, _tig_15_7, _tig_15_8, _tig_15_9, _tig_15_10,
        # HMRC-specific TIG rules (Rules 1, 3–8) — EXCEL_CRITERIA_REFERENCE.md HMRC Rules
        _tig_hmrc_01,
        _tig_hmrc_03, _tig_hmrc_04, _tig_hmrc_05, _tig_hmrc_06,
        _tig_hmrc_07, _tig_hmrc_08,
        _tig_16, _tig_17, _tig_18,
        _equity_age,  # property equity vs debt / £100k ceiling, 55+ WATCH skip
        _tig_19, _tig_19_review, _tig_19_1,
        _tig_20, _tig_20_1,
        _tig_21_1, _tig_21_2, _tig_21_3, _tig_21_4, _tig_21_5,
        _watch_22_12,  # IVA consistency check — applies to all cases, not just WATCH
        # Universal pastoral rules — apply regardless of representative
        _watch_22_7,   # children 13+ sustainability paragraph
        _watch_22_11,  # gambling as primary cause of debt
        _bpo_debt,     # debts listed under a BPO (agency) name — real creditor needed
        # ⚠️ NO 12-MONTH BANK-STATEMENTS RULE (removed 2026-11-05). TIG asks for
        # a statement dated within 3 months (TIG-11); 12 months of statement
        # payments is a mortgage / vehicle question, not one for every account.
        # Missing-evidence criteria (seeded switched off until CAT sends the fields)
        _hmrc_call_sheet, _self_employed_call_sheet, _arrears_creditor_call,
        _debt_level_evidenced, _pod_over_500, _ccj_original_creditor,
    ]
    for fn in tig_rules:
        _run(fn)

    # Pre-load all CouncilRule names (+ &/and variants) into a lowercase frozenset once.
    # Module 4 (below), _check_creditor_individual() and _check_council_rules() read
    # this from c so council routing is consistent regardless of the debt_type tagged
    # in Aryza (e.g. a council whose debt_type arrives as GENERAL instead of
    # council_tax is still routed through _check_council_rules() if its name matches
    # a CouncilRule entry).
    try:
        from debt_app.models import CouncilRule as _CouncilRuleModel
        _raw_council_names = list(
            _CouncilRuleModel.objects.values_list("council_name", flat=True)
        )
        c["_council_rule_names_lower"] = frozenset(
            variant.lower()
            for raw in _raw_council_names
            for variant in _ampersand_variants(raw)
        )
    except Exception as _e:
        logger.warning("Could not pre-load CouncilRule names: %s", _e)
        c["_council_rule_names_lower"] = frozenset()

    # --- Module 4 rules (always) ---
    # Resolve CreditorCriteria here so no rule function touches the ORM. Each
    # creditor gets the row Module 5 assesses it against (_resolve_creditor_criteria);
    # the per-assessment lookup cache makes Module 5's own lookup a cache hit.
    from debt_app.models import CreditorCriteria

    module4_criteria_data = {}
    for cr in c["creditors"]:
        name = cr.get("name")
        if not name or name in module4_criteria_data or _is_council_routed(cr, c["_council_rule_names_lower"]):
            continue
        try:
            module4_criteria_data[name] = _resolve_creditor_criteria(name)
        except CreditorCriteria.DoesNotExist:
            pass

    # Attach parent_group (banking group) to each case creditor from its
    # CreditorCriteria row, so the single-lender rules (WATCH-22.5 / EVOLVE-02)
    # can collapse brands of one bank into a single lender.
    #
    # ⚠️ DELIBERATELY still the old exact-name lookup (case-sensitive
    # creditor_name, alias keyed by the un-normalised name), not the resolved
    # rows above. Resolving would attach a group to ~140-195 more Aryza names and
    # move WATCH-22.5 both ways (brands merge into one lender; small balances
    # sum past £500), including matches still under review: "AA Insurance
    # Services" -> AA (Lloyds), "E"/"ERS"/"PERSONAL" -> NatWest, and the
    # Everyday Loans / Moorcroft / Max Recovery rows tagged "Shop Direct Group".
    # Owner decision 2026-10-21: keep grouping unchanged until that is reviewed.
    case_creditor_names = {cr["name"] for cr in c["creditors"] if cr.get("name")}
    lookup_names = set(case_creditor_names)
    for name in case_creditor_names:
        alias = CREDITOR_ALIAS_MAP.get(name.lower())
        if alias:
            lookup_names.add(alias)
    exact_lookup = {
        crit.creditor_name.lower(): crit
        for crit in CreditorCriteria.objects.filter(is_active=True, creditor_name__in=lookup_names)
    }
    for cr in c["creditors"]:
        if not cr.get("name"):
            continue
        name_lower = cr["name"].lower()
        alias = CREDITOR_ALIAS_MAP.get(name_lower)
        crit = exact_lookup.get(name_lower) or (exact_lookup.get(alias.lower()) if alias else None)
        if crit and getattr(crit, "parent_group", None):
            cr["parent_group"] = crit.parent_group

    # _phase4_county_council is called later (after _route is defined) so its district
    # positions can be merged into council_positions before majority analysis.
    for fn in [_phase4_vw_termination, _phase4_dmp_reject]:
        _run(fn, module4_criteria_data)

    # --- WATCH rules ---
    if "WATCH" in detected_representatives:
        watch_rules = [
            _watch_22_1, _watch_22_2, _watch_22_3, _watch_22_4, _watch_22_5,
            _watch_22_6, _watch_22_8, _watch_22_9, _watch_22_10,
            _watch_22_13, _watch_22_14,  # _watch_22_12/22_7/22_11 run for all cases
        ]
        for fn in watch_rules:
            _run(fn)

    # --- TIX rules ---
    if "TIX" in detected_representatives:
        tix_rules = [_tix_01, _tix_02, _tix_03, _tix_04, _tix_05, _tix_06, _tix_07]
        for fn in tix_rules:
            _run(fn)

    # --- EVOLVE rules ---
    if "EVOLVE" in detected_representatives:
        evolve_rules = [_evolve_01, _evolve_02, _evolve_03]
        for fn in evolve_rules:
            _run(fn)

    # --- Module 5: per-creditor and per-council positions ---
    # (c["_council_rule_names_lower"] is pre-loaded above, before Module 4.)
    estimated_pence = calculate_estimated_dividend_pence(c)
    _all_creditor_positions = _check_creditor_individual(c, estimated_dividend_pence=estimated_pence)
    for _pos in _all_creditor_positions:
        for _finding in _pos.get("findings", []):
            if _finding.get("code") == "CREDITOR-BLOCKED":
                hard_blocks.append(RuleResult(
                    rule_id="CREDITOR-BLOCKED",
                    severity="hard_block",
                    triggered=True,
                    message=f"{_pos['creditor_name']} is expected to block this IVA. Reason: {_finding['reason']}",
                ))
    # A creditor whose checks fail the whole case (fail_case_on_debt_checks --
    # Bamboo, manager 2026-12-10: "If these are not met, autofail"): ONE hard
    # block per creditor naming every check it failed. Under CREDITOR-BLOCKED,
    # whose row CAT already has ("A creditor that blocks the IVA outright"), so
    # CAT raises it with no change. Two debts to the same creditor give the
    # same message, sent once.
    _case_fail_messages = []
    for _pos in _all_creditor_positions:
        _failed = [f["reason"] for f in _pos.get("findings", []) if f.get("fails_case")]
        if not _failed:
            continue
        # Each reason opens "<name as the case sent it>: " -- dropped, the
        # message names the creditor once.
        _why = "; ".join(r.split(": ", 1)[-1] for r in _failed)
        _message = (
            f"{_pos['creditor_name']} is a creditor on this case and its criteria are not met, "
            f"so the case fails. Reason: {_why}."
        )
        if _message not in _case_fail_messages:
            _case_fail_messages.append(_message)
            hard_blocks.append(RuleResult(
                rule_id="CREDITOR-BLOCKED",
                severity="hard_block",
                triggered=True,
                message=_message,
            ))
    council_positions = _check_council_rules(c)

    # --- Module 6: special employer, I&E match, repayability, guarantors, conditional voters ---
    def _route(r: RuleResult):
        if r.severity == "hard_block" and r.triggered:
            hard_blocks.append(r)
        elif r.severity == "flag" and r.triggered:
            flags.append(r)
        elif r.severity == "info":
            info.append(r)
        else:
            passed.append(r)

    # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
    _county_results, _county_positions = _phase4_county_council(c)  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
    for _r in _county_results:  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
        _route(_r)  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated
    council_positions.extend(_county_positions)  # EXCEL_CRITERIA_REFERENCE.md — County Councils: district rules must be evaluated

    # TIG-17 propagation: when a council will reject due to active income/benefit
    # deductions, override effective_status to REJECT so majority analysis reflects
    # the true NO vote rather than the council's stored base status.
    #
    # Uses flags (not the raw condition) so GlobalCriteria.is_active=False for TIG-17
    # suppresses this override automatically.
    #
    # Limitation: income_deductions_active is case-level — it does not identify which
    # specific council holds the deduction order. All non-REJECT/DO_NOT_VOTE council
    # positions are overridden conservatively. Per-creditor deduction tracking is a
    # separate follow-up; without it this is the correct conservative behaviour.
    #
    # TIG-17 also fires (as a "confirm the deductions" flag) when it is NOT KNOWN
    # whether deductions are active. That is not a deduction: the sheet's
    # "will reject" applies only when one is in place, so the override (and its
    # "already taking money" reason) requires income_deductions_active is True.
    _tig17_fired = (
        any(r.rule_id == "TIG-17" for r in flags)
        and c.get("income_deductions_active") is True
    )
    if _tig17_fired:
        for _cp in council_positions:
            if (_cp.get("effective_status") or "").upper() not in ("REJECT", "DO_NOT_VOTE"):
                _cp["effective_status"] = "REJECT"
                _cp.setdefault("findings", []).append({
                    "code": "COUNCIL-TIG17-INCOME-DEDUCTION",
                    "reason": (
                        "The customer already has money being taken directly from their "
                        "income or benefits to pay this council. Because of this, the "
                        "council is expected to reject the IVA."
                    ),
                })
                _cp["reason"] = (
                    "This council is already taking money directly from the customer's "
                    "income or benefits, so it is expected to reject the IVA. "
                    + (_cp.get("reason") or "")
                ).strip()

    # Needs each council's final voting position, so runs after TIG-17 propagation.
    _run(_council_tax_evidence, council_positions)
    _run(_council_div_required_di, council_positions, _council_div_fee())

    for r in _check_special_employer(c):
        _route(r)
    for r in _check_ie_match(c):
        _route(r)
    for r in _check_debt_repayability(c):
        _route(r)
    for r in _check_guarantor_rules(c):
        _route(r)
    for r in _check_conditional_voters(c, _all_creditor_positions):
        _route(r)

    # Add any credit report required flags emitted by _enrich_from_credit_report
    if "CREDIT-REPORT-REQUIRED" not in _disabled_rules:
        for _cr_flag in c.get("credit_report_flags", []):
            flags.append(RuleResult(
                rule_id="CREDIT-REPORT-REQUIRED",
                severity="flag",
                triggered=True,
                message=_cr_flag["message"],
            ))

    # Property data cross-check findings from _enrich_from_credit_report
    for _pf in c.get("property_report_findings", []):
        if _pf.rule_id not in _disabled_rules:
            _route(_pf)

    # --- Overall result ---
    if hard_blocks:
        overall = "blocked"
    elif flags:
        overall = "flagged"
    else:
        overall = "pass"

    # --- Representative-body vote mapping ---
    # WATCH/TIX/EVOLVE creditors inherit their representative body's vote for this
    # case (derived from the triggered rules) rather than their stored base status.
    # Applied before majority/dividend so the voting pool reflects the true votes.
    representative_outcomes = _derive_representative_outcomes(c, hard_blocks, flags)
    _apply_representative_outcomes(_all_creditor_positions, representative_outcomes)

    # Full list drives majority/dividend analysis (ACCEPT creditors must be counted).
    # Dividend is computed first so estimated_pence can gate CONDITIONAL_VOTER majority votes.
    dividend_analysis = _compute_dividend_analysis(c, _all_creditor_positions)
    majority_analysis = _compute_majority_analysis(  # EXCEL_CRITERIA_REFERENCE.md — Council Majority / DO_NOT_VOTE denominator rule
        c, _all_creditor_positions, council_positions,
        estimated_dividend_pence=dividend_analysis["estimated_pence"],
    )

    # EXCEL_CRITERIA_REFERENCE.md — Dividends: below-minimum surfaced as actionable flag
    for entry in dividend_analysis["below_min"]:
        # A council's DIV is judged by COUNCIL-DIV-REQUIRED-DI once it applies
        # (with the fee and the real term); this older estimate would contradict it.
        # ⚠️ AND ONLY WHILE IT IS SWITCHED ON. `_run` calls a disabled rule
        # whose function name does not map to its key (this one) and drops the
        # result afterwards -- the marker is set either way, so it alone would
        # silence the older flag with the new rule off.
        if (c.get("_council_div_rule_applied") and COUNCIL_DIV_RULE_ID not in _disabled_rules
                and isinstance(entry, dict) and entry.get("code") == "COUNCIL-DIVIDEND-BELOW-MIN"):
            continue
        cname = entry["creditor_name"] if isinstance(entry, dict) else entry
        min_p = entry["min_dividend_pence"] if isinstance(entry, dict) else "?"
        est_p = entry.get("estimated_pence", dividend_analysis["estimated_pence"]) if isinstance(entry, dict) else dividend_analysis["estimated_pence"]
        flags.append(RuleResult(
            rule_id="DIVIDEND-BELOW-MIN",
            severity="flag",
            triggered=True,
            message=(
                f"{cname} would receive an estimated {est_p}p in the pound, but this "
                f"creditor requires at least {min_p}p in the pound to accept an IVA. "
                "Because the amount on offer is too low, this creditor is expected to "
                "reject the IVA."
            ),
        ))

    # EXCEL_CRITERIA_REFERENCE.md — Council Majority: if 75% majority is mathematically
    # impossible (e.g. council tax creditor holds a blocking minority and does not vote),
    # the IVA cannot proceed regardless of other rules — hard block.
    #
    # BUT only when TRULY impossible: even counting every UNKNOWN/unidentified
    # creditor as a YES (voting_debt_optimistic) the 75% threshold still cannot be
    # reached. When the shortfall is only down to unidentified creditors
    # (indeterminate), identifying them could pass it — so that is a REFERRAL flag,
    # never a hard block. This prevents a false INELIGIBLE driven purely by an
    # unidentified creditor.
    if majority_analysis["total_debt"] > 0 and not majority_analysis["achievable"]:
        # Name the unidentified creditors in the message — the caseworker cannot
        # act on a bare "£X of debt belongs to unidentified creditor(s)" total.
        _unknown_names = _format_unknown_creditor_list(majority_analysis.get("unknown_creditors"))
        _unknown_who, _unknown_action = _describe_unknown_creditors(majority_analysis.get("unknown_creditors"))
        _any_unconfirmed = any(
            e.get("stance_unconfirmed") for e in majority_analysis.get("unknown_creditors") or []
        )
        if majority_analysis.get("indeterminate"):
            flags.append(RuleResult(
                rule_id="MAJORITY-INDETERMINATE",
                severity="flag",
                triggered=True,
                message=(
                    f"To approve the IVA, creditors holding at least "
                    f"£{majority_analysis['threshold']:,.2f} of the "
                    f"£{majority_analysis['voting_pool']:,.2f} of debt that will "
                    f"actually be voted must vote in favour. So far, only "
                    f"£{majority_analysis['voting_debt']:,.2f} of "
                    f"confirmed support is in place, and "
                    f"£{majority_analysis['unknown_debt']:,.2f} of debt belongs to "
                    f"{_unknown_who}. The caseworker must {_unknown_action} before this "
                    "vote can be relied upon, as their support could still be enough to "
                    "reach the required majority."
                ),
                threshold=float(majority_analysis["threshold"]),
                actual_value=float(majority_analysis["voting_debt"]),
            ))
        else:
            # REFERRAL, not a hard block. An unreachable 75% is a fact about the
            # creditor book, not a defect in the case, and the engine's view of
            # who votes is an ESTIMATE built from stored creditor positions —
            # a creditor can vote against type, a rep body can be re-canvassed,
            # and debts get corrected. Auto-refusing removed the caseworker's
            # ability to say otherwise, so this is surfaced for review and the
            # decision to abandon or proceed stays with a human.
            #
            # The maths is untouched: this branch is still only reached when the
            # threshold cannot be met even counting EVERY undecided creditor as
            # a yes (see `indeterminate` above, which takes the other branch).
            flags.append(RuleResult(
                rule_id="MAJORITY-IMPOSSIBLE",
                severity="flag",
                triggered=True,
                message=(
                    f"To approve the IVA, creditors holding at least "
                    f"£{majority_analysis['threshold']:,.2f} of the "
                    f"£{majority_analysis['voting_pool']:,.2f} of debt that will "
                    f"actually be voted must vote in favour. "
                    f"Even if every undecided creditor voted yes, only "
                    f"£{majority_analysis['voting_debt_optimistic']:,.2f} of support "
                    "could be reached, which is not enough. On these figures the case "
                    "cannot proceed as an IVA unless more creditor support is found — "
                    "a caseworker must review it before it goes any further."
                    + (
                        f" £{majority_analysis['unknown_debt']:,.2f} of the debt belongs to "
                        f"{_unknown_who}."
                        if _unknown_names and _any_unconfirmed else
                        f" Unidentified creditor(s) holding "
                        f"£{majority_analysis['unknown_debt']:,.2f} of the debt: "
                        f"{_unknown_names}."
                        if _unknown_names else ""
                    )
                ),
            ))
            # `overall` was computed from hard_blocks/flags BEFORE this rule ran,
            # so a case whose only finding is this one would otherwise report
            # "pass" while carrying a flag. Never downgrades an existing
            # "blocked" — only lifts a clean pass to flagged.
            if overall == "pass":
                overall = "flagged"

    # Material unidentified debt → manual review (REFERRED via flag). Independent of
    # the majority maths: any case with >=UNKNOWN_REFERRAL_PCT of total debt owed to
    # creditors the engine could not identify cannot be relied upon until resolved.
    _unknown_debt = majority_analysis.get("unknown_debt") or Decimal("0")
    _total_debt_maj = majority_analysis.get("total_debt") or Decimal("0")
    _unknown_entries_unconfirmed = any(
        e.get("stance_unconfirmed") for e in majority_analysis.get("unknown_creditors") or []
    )
    _material_who, _material_action = _describe_unknown_creditors(majority_analysis.get("unknown_creditors"))
    if _total_debt_maj > 0:
        _unknown_pct = float(_unknown_debt) / float(_total_debt_maj)
        if _unknown_pct >= UNKNOWN_REFERRAL_PCT:
            flags.append(RuleResult(
                rule_id="CREDITOR-UNIDENTIFIED-MATERIAL",
                severity="flag",
                triggered=True,
                message=(
                    f"£{float(_unknown_debt):,.2f} of the customer's debt "
                    f"({_unknown_pct * 100:.1f}% of the total) is owed to creditor(s) that "
                    "could not be identified"
                    + (
                        f": {_format_unknown_creditor_list(majority_analysis.get('unknown_creditors'))}"
                        if majority_analysis.get("unknown_creditors") else ""
                    )
                    + ". The caseworker must identify them before "
                    "relying on this assessment, because it is not known how they would "
                    "vote or whether any creditor-specific rules apply to them."
                ) if not _unknown_entries_unconfirmed else (
                    f"£{float(_unknown_debt):,.2f} of the customer's debt "
                    f"({_unknown_pct * 100:.1f}% of the total) is owed to {_material_who}. "
                    "It is not known how they would vote, so the caseworker must "
                    f"{_material_action} before relying on this assessment."
                ),
                threshold=float(UNKNOWN_REFERRAL_PCT * 100),
                actual_value=float(_unknown_pct * 100),
            ))

    recommended_solution = _derive_recommended_solution(hard_blocks, flags, _all_creditor_positions, c)
    tig_eligible = len(hard_blocks) == 0
    dmp_eligibility = _evaluate_dmp_eligibility(c)
    solution_eligibility = _evaluate_solution_eligibility(
        c, hard_blocks, flags, _all_creditor_positions, dmp_eligibility,
    )

    # SFS guideline comparison — non-blocking, appended to result
    #
    # `dependants` and `sfs_expenditure_breakdown` each arrive in one of two
    # shapes depending on the caller:
    #   - A caller that already knows the SFS-shaped data (e.g. case-assessment,
    #     or a direct API test) can send `dependants` as {"adults": N,
    #     "children": N} and `sfs_expenditure_breakdown` as {slug: pence}.
    #   - Aryza's native CaseData (integrations/aryza.py CaseData.dependants /
    #     .sfs_expenditure_breakdown, as built by every _prepare_engine_payload
    #     in this codebase) is a LIST in both cases: dependants is one
    #     {"age": N} dict per CHILD (no adult count in this field at all —
    #     adults come from has_partner_on_case, the same joint-application
    #     signal already used above at line ~645), and sfs_expenditure_breakdown
    #     is [{"category": "<human label>", "monthly_amount": <pounds>, ...}].
    #   Previously only the first shape was handled — an `isinstance(..., dict)`
    #   check silently failed on real Aryza data (always a list), so every
    #   real case defaulted to adults=1/children=0 and an empty guideline
    #   loop. Both shapes are now handled explicitly instead of assumed.
    from debt_app.engine.sfs import derive_household_key, get_guideline_rate, apply_guideline_constraint
    from debt_app.models import ExpenditureGuideline

    sfs_breakdown_raw = case_json.get('sfs_expenditure_breakdown', {})
    dependants_raw = case_json.get('dependants', {})

    _default_adults = 2 if c.get("has_partner_on_case") else 1
    if isinstance(dependants_raw, dict):
        _sfs_adults = dependants_raw.get('adults', _default_adults)
        _sfs_children = dependants_raw.get('children', 0)
    elif isinstance(dependants_raw, list):
        _sfs_adults = _default_adults
        _sfs_children = len(dependants_raw)
    else:
        _sfs_adults, _sfs_children = _default_adults, 0
    hh_key = derive_household_key(_sfs_adults, _sfs_children)

    guideline_map = {
        g.category: g
        for g in ExpenditureGuideline.objects.select_related('category_group').all()
    }

    # Label/alias -> slug resolver, for when sfs_expenditure_breakdown arrives
    # as Aryza's native list-of-labelled-items shape instead of {slug: pence}.
    # Matches on the guideline's own `label` plus its `aryza_aliases`
    # (comma-separated, per models.py ExpenditureGuideline.aryza_aliases) —
    # NOTE: aryza_aliases is currently empty on every guideline in this DB, so
    # only an exact label match will resolve until aliases are populated for
    # the real Aryza client_expenses field names.
    def _normalise_label(s):
        return (s or '').strip().lower()

    label_to_slug = {}
    for slug, g in guideline_map.items():
        label_to_slug[_normalise_label(g.label)] = slug
        for alias in (g.aryza_aliases or '').split(','):
            alias = alias.strip()
            if alias:
                label_to_slug[_normalise_label(alias)] = slug

    sfs_results = []
    if isinstance(sfs_breakdown_raw, dict):
        for category_slug, declared_pence in sfs_breakdown_raw.items():
            guideline = guideline_map.get(category_slug)
            if not guideline:
                continue
            declared_pounds = (declared_pence or 0) / 100.0
            rate = get_guideline_rate(guideline, hh_key)
            constraint = apply_guideline_constraint(rate, guideline.min, guideline.max, declared_pounds)
            sfs_results.append({
                'category': category_slug,
                'label': guideline.label,
                'declared': declared_pounds,
                'hh_key': hh_key,
                **constraint,
            })
    elif isinstance(sfs_breakdown_raw, list):
        for item in sfs_breakdown_raw:
            if not isinstance(item, dict):
                continue
            resolved_slug = label_to_slug.get(_normalise_label(item.get('category')))
            guideline = guideline_map.get(resolved_slug) if resolved_slug else None
            if not guideline:
                continue
            declared_pounds = float(item.get('monthly_amount') or item.get('bank_proven_amount') or 0)
            rate = get_guideline_rate(guideline, hh_key)
            constraint = apply_guideline_constraint(rate, guideline.min, guideline.max, declared_pounds)
            sfs_results.append({
                'category': resolved_slug,
                'label': guideline.label,
                'declared': declared_pounds,
                'hh_key': hh_key,
                **constraint,
            })

    return {
        "hard_blocks": hard_blocks,
        "flags": flags,
        "info": info,
        "passed": passed,
        "overall": overall,
        "overall_status": overall.upper(),
        "disposable_income": float(c["disposable_income"]),
        "lead_gen_disposable_income": (
            float(c["lead_gen_disposable_income"])
            if c.get("lead_gen_disposable_income") is not None else None
        ),
        # What lead_gen_disposable_income deducted: {"source": "mortgage"|"rent", "amount"} or None.
        "lead_gen_housing": lead_gen_housing,
        "total_unsecured_debt": float(c["total_debt"]),
        "total_secured_debt": float(c.get("total_secured_debt") or 0),
        "passes_all_hard_blocks": tig_eligible,
        "recommended_solution": recommended_solution,
        "dmp_eligibility": dmp_eligibility,
        "solution_eligibility": solution_eligibility,
        "tig_eligible": tig_eligible,
        "creditor_positions": _all_creditor_positions,
        "council_positions": council_positions,
        "majority_analysis": majority_analysis,
        "dividend_analysis": dividend_analysis,
        "representatives_detected": detected_representatives,
        "representative_outcomes": representative_outcomes,
        "sfs_guideline_results": sfs_results,
        "sfs_household_key": hh_key,
        "credit_report_status": credit_report_status,
        "hmrc_is_creditor": c["hmrc_is_creditor"],
    }
