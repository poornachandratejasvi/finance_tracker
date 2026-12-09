"""Turn bank SMS into a transaction without a per-bank Shortcut rule.

A saved sample remembers the sentence shape (the amount, the balance, dates,
account numbers and SHOUTING merchant names become slots). The next SMS with
that shape reuses the sample's debit/credit answer. When no sample fits, a
structural read handles the common "your account was debited, available
balance is ..." sentence. Anything still unclear is left for the AI fallback
in sms_sample_service, which then saves what it found so the same shape
does not need the model again.
"""

from __future__ import annotations

import re
from datetime import datetime

_MONEY = re.compile(
    r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
_DATE = re.compile(
    r"\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b|\b\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4}\b",
)
_ACCT = re.compile(r"\b[xX*]{2,}\d{2,}\b|\b\d{6,}\b")
_NAME = re.compile(r"\b[A-Z][A-Z0-9]{3,}\b")
_DEBIT = re.compile(r"\b(debited|debit|withdrawn|withdrew|spent|paid|deducted|purchase|purchased)\b", re.IGNORECASE)
_CREDIT = re.compile(
    r"\b(credited|credit(?!\s*card)|received|deposited|refund|refunded|salary|reversal|reversed|cashback)\b",
    re.IGNORECASE,
)
_BALANCE_NEAR = re.compile(
    r"(avl\.?\s*bal|avl\.?\s*lmt|available\s+balance|available\s+limit|a/c\s+bal|account\s+balance|wallet\s+balance|balance\s+is|updated\s+balance)\b",
    re.IGNORECASE,
)
# "made a payment of Rs 995" is how Pluxee (and the same sentence in its email)
# states a purchase. Bare "payment" is not enough: "payment due" and
# "minimum payment" are reminders, and "payment received" is money coming in.
_PAYMENT_OUT = re.compile(r"\b(?:made\s+a\s+payment|payment\s+of)\b", re.IGNORECASE)
_PAYMENT_IN = re.compile(r"\b(?:payment\s+received|received\s+(?:a\s+)?payment)\b", re.IGNORECASE)
_NOT_A_SPEND = re.compile(r"\b(?:minimum\s+payment|payment\s+due)\b", re.IGNORECASE)
_MERCHANT = re.compile(
    r"\bat\s+(.+?)\s*\.\s*(?:avl\.?\s*(?:bal|lmt)|available\s+balance|available\s+limit|updated\s+(?:account\s+)?balance|please\s+call|not\s+you\b)",
    re.IGNORECASE,
)
_CARD_LAST4 = re.compile(
    r"(?:card(?:\s*no\.?)?|a/c(?:count)?(?:\s*no\.?)?|ending)\s*[:.]?\s*(?:xx|x+|\*+)?\s*(\d{4})\b",
    re.IGNORECASE,
)
_SMS_DATE = re.compile(
    r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{1,2}))?\s*([ap]m)?)?",
    re.IGNORECASE,
)
_BILL_REMINDER = re.compile(
    r"\b(?:is\s+due|min(?:imum)?\s+due|total\s+due|payment\s+due)\b",
    re.IGNORECASE,
)


def _bare_amounts(text):
    """Numbers with no Rs/INR marker. Dates are not amounts."""
    spans = []
    dates = list(_DATE.finditer(text or ""))
    for match in re.finditer(r"(?<![\d.])(\d{1,7}(?:,\d{3})*(?:\.\d{1,2})?)(?![\d.])", text or ""):
        if any(date.start() <= match.start() and match.end() <= date.end() for date in dates):
            continue
        try:
            value = float(match.group(1).replace(",", ""))
        except ValueError:
            continue
        if value <= 0:
            continue
        spans.append({"start": match.start(), "end": match.end(), "value": value})
    return spans


def find_amounts(text):
    found = []
    for match in _MONEY.finditer(text or ""):
        try:
            value = float(match.group(1).replace(",", ""))
        except ValueError:
            continue
        if value <= 0:
            continue
        found.append({"start": match.start(), "end": match.end(), "value": value})
    return found


def slot_amounts(text):
    """Currency amounts when the SMS has them, otherwise the remaining numbers."""
    money = find_amounts(text)
    return money if money else _bare_amounts(text)


def _near_balance(text, span):
    window = text[max(0, span["start"] - 40): span["end"] + 24]
    return bool(_BALANCE_NEAR.search(window))


def _post_mask(text):
    text = _DATE.sub("{date}", text)
    text = _ACCT.sub("{acct}", text)
    text = _NAME.sub("{name}", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _replace_spans(text, replacements):
    for start, end, token in sorted(replacements, key=lambda item: item[0], reverse=True):
        text = text[:start] + token + text[end:]
    return text


def generic_skeleton(text):
    replaced = _replace_spans(
        text or "",
        [(span["start"], span["end"], "{money}") for span in find_amounts(text or "")],
    )
    return _post_mask(replaced)


def skeleton_for_sample(text, amount=None, balance=None, is_transaction=True):
    """None when a transaction sample's amount is not actually in the SMS."""
    if not is_transaction:
        return generic_skeleton(text)
    if amount is None:
        return None
    spans = slot_amounts(text or "")
    amount_span = next((span for span in spans if abs(span["value"] - float(amount)) < 0.001), None)
    if amount_span is None:
        return None
    replacements = [(amount_span["start"], amount_span["end"], "{amount}")]
    if balance is not None:
        balance_span = next(
            (
                span for span in spans
                if span is not amount_span and abs(span["value"] - float(balance)) < 0.001
            ),
            None,
        )
        if balance_span is not None:
            replacements.append((balance_span["start"], balance_span["end"], "{balance}"))
    return _post_mask(_replace_spans(text, replacements))


def _snippet(text):
    return re.sub(r"\s+", " ", text or "").strip()[:140]


def extract_sms_date(text):
    """First dd-mm-yyyy (optional time) in the SMS. Indian alerts use that order."""
    match = _SMS_DATE.search(text or "")
    if not match:
        return None
    day, month, year, hour, minute, second, ampm = match.groups()
    year = int(year)
    if year < 100:
        year += 2000
    hour = int(hour or 0)
    if ampm:
        hour = hour % 12
        if ampm.lower() == "pm":
            hour += 12
    try:
        return datetime(year, int(month), int(day), hour, int(minute or 0), int(second or 0))
    except ValueError:
        return None


def extract_card_last4(text):
    """Last 4 from 'card no.xx1234', 'a/c XX5963', or 'ending 1234'. None otherwise."""
    match = _CARD_LAST4.search(text or "")
    return match.group(1) if match else None


def _merchant(text):
    match = _MERCHANT.search(text or "")
    if not match:
        return None
    name = re.sub(r"\s+", " ", match.group(1)).strip(" .,-")
    return name[:80] if len(name) >= 2 else None


def structural_parse(text):
    """A debit/credit read that refuses to guess when the sentence is ambiguous."""
    if not text or _BILL_REMINDER.search(text):
        return None
    spans = find_amounts(text)
    if not spans:
        return None
    transaction_spans = [span for span in spans if not _near_balance(text, span)]
    balance_spans = [span for span in spans if _near_balance(text, span)]
    if len(transaction_spans) != 1:
        return None
    span = transaction_spans[0]
    # "your a/c is debited ... and credited to a/c XX5678" describes the other
    # party. "Rs 1,500 credited to your account" is the user's own credit, so
    # the cut only applies when a debit was already stated before it.
    region = text
    credited_to = re.search(r"credited to", text, re.IGNORECASE)
    if credited_to and _DEBIT.search(text[:credited_to.start()]):
        region = text[:credited_to.start()]
    # "your a/c is credited for Rs X and debited from a/c YY" is money arriving.
    # "debited from" names the other account, the same way "credited to" does.
    debited_from = re.search(r"debited from", text, re.IGNORECASE)
    if debited_from and _CREDIT.search(text[:debited_from.start()]) and not _DEBIT.search(text[:debited_from.start()]):
        region = text[:debited_from.start()]
    debit = bool(_DEBIT.search(region))
    credit = bool(_CREDIT.search(region))
    payment_out = bool(_PAYMENT_OUT.search(region)) and not _NOT_A_SPEND.search(text or "")
    payment_in = bool(_PAYMENT_IN.search(region))
    if debit and credit:
        return None
    if payment_in and (debit or payment_out):
        return None
    if debit or payment_out:
        direction = "debit"
    elif credit or payment_in:
        direction = "credit"
    else:
        return None
    return {
        "amount": span["value"],
        "transaction_type": direction,
        "description": _merchant(text) or _snippet(text),
        "balance": balance_spans[0]["value"] if len(balance_spans) == 1 else None,
        "transaction_date": extract_sms_date(text),
    }


def _match_transaction_sample(text, sample):
    skeleton = sample.get("skeleton") or ""
    if "{amount}" not in skeleton:
        return None
    spans = slot_amounts(text)
    wants_balance = "{balance}" in skeleton
    for index, span in enumerate(spans):
        balance_choices = [None]
        if wants_balance:
            balance_choices = [other for other_index, other in enumerate(spans) if other_index != index]
        for balance_span in balance_choices:
            built = skeleton_for_sample(
                text,
                amount=span["value"],
                balance=balance_span["value"] if balance_span else None,
                is_transaction=True,
            )
            if built == skeleton:
                return {
                    "amount": span["value"],
                    "transaction_type": sample.get("transaction_type"),
                    "description": sample.get("description") or _snippet(text),
                    "bank_id": sample.get("bank_id"),
                    "balance": balance_span["value"] if balance_span else None,
                }
    return None


def match_bank(sender, body, banks):
    """Pick the user's bank for this SMS, or None when nothing is unambiguous.

    Sender patterns and an explicit card/account last-4 win. The bank's own
    name inside the message is next, because the iOS shortcut often forwards
    the text without the sender id (Pluxee's SMS says "Pluxee" itself). A
    last-4 only counts when it stands alone: the helpline in a Pluxee SMS is
    a long digit run and must not collide with some other card's last four.
    """
    sender_upper = (sender or "").upper()
    body = body or ""
    body_lower = body.lower()

    pattern_hits = [
        bank["id"] for bank in banks
        if (pattern := (bank.get("sms_sender_pattern") or "").upper()) and pattern in sender_upper
    ]
    if len(pattern_hits) == 1:
        return pattern_hits[0]

    card_last4 = extract_card_last4(body)
    if card_last4:
        card_hits = [bank["id"] for bank in banks if bank.get("account_last4") == card_last4]
        if len(card_hits) == 1:
            return card_hits[0]

    code_hits = [
        bank["id"] for bank in banks
        if (code := (bank.get("code") or "").upper()) and len(code) >= 3 and code in sender_upper
    ]
    if len(code_hits) == 1:
        return code_hits[0]

    name_hits = []
    for bank in banks:
        code = (bank.get("code") or "").lower()
        if len(code) >= 4 and code in body_lower:
            name_hits.append(bank["id"])
            continue
        tokens = [token for token in re.split(r"[^a-z0-9]+", (bank.get("name") or "").lower()) if len(token) >= 5]
        if any(token in body_lower for token in tokens):
            name_hits.append(bank["id"])
    if len(set(name_hits)) == 1:
        return name_hits[0]

    loose_hits = []
    for bank in banks:
        last4 = bank.get("account_last4") or ""
        if len(last4) == 4 and re.search(rf"(?<!\d){re.escape(last4)}(?!\d)", body):
            loose_hits.append(bank["id"])
    if len(loose_hits) == 1:
        return loose_hits[0]
    return None


def mentioned_bank_ids(body, banks):
    """Every account whose name or code is written in the SMS."""
    body_lower = (body or "").lower()
    hits = []
    for bank in banks:
        code = (bank.get("code") or "").lower()
        if len(code) >= 4 and code in body_lower:
            hits.append(bank["id"])
            continue
        tokens = [token for token in re.split(r"[^a-z0-9]+", (bank.get("name") or "").lower()) if len(token) >= 5]
        if any(token in body_lower for token in tokens):
            hits.append(bank["id"])
    return list(dict.fromkeys(hits))


def card_account_id(body, banks, bank_ids):
    """The credit-card account when the SMS is a card spend and only one candidate is a card.

    "spent on IndusInd Card ... Avl Lmt" is the card, even when a savings
    account of the same bank is also configured and the alert email landed there.
    """
    if not bank_ids or not re.search(r"\bcard\b", body or "", re.IGNORECASE):
        return None
    if not re.search(r"avl\.?\s*lmt|available\s+limit|avl\.?\s*bal", body or "", re.IGNORECASE):
        return None
    credit = [
        bank["id"] for bank in banks
        if bank["id"] in bank_ids and (bank.get("bank_type") or "").lower() == "credit"
    ]
    if len(credit) == 1:
        return credit[0]
    return None


def decide(text, samples):
    """ignore, a transaction, or need_ai.

    A hand-labeled sample wins, then the structural read, then a shape the AI
    learned earlier. Learned shapes stay behind the structural read so a bad
    lesson cannot keep misreading a template the structural parser now handles.
    """
    if _BILL_REMINDER.search(text or ""):
        return {"action": "ignore", "via": "structure", "learn": False}

    incoming_generic = generic_skeleton(text)
    for sample in samples or []:
        if sample.get("is_transaction") is False and sample.get("skeleton") == incoming_generic:
            return {"action": "ignore", "via": "sample"}

    manual = [sample for sample in samples or [] if sample.get("is_transaction") and sample.get("source") == "manual"]
    learned = [sample for sample in samples or [] if sample.get("is_transaction") and sample.get("source") != "manual"]
    # A hand-labeled sample wins. An AI-learned shape does not: a wrong lesson
    # (Pluxee's balance taken as the amount) would otherwise hide the structural
    # read forever.
    for sample in manual:
        hit = _match_transaction_sample(text, sample)
        if hit and hit.get("transaction_type") in ("credit", "debit"):
            return {"action": "transaction", "via": "sample", "learn": False, **hit}

    parsed = structural_parse(text)
    if parsed:
        return {"action": "transaction", "via": "structure", "learn": False, "bank_id": None, **parsed}

    for sample in learned:
        hit = _match_transaction_sample(text, sample)
        if hit and hit.get("transaction_type") in ("credit", "debit"):
            return {"action": "transaction", "via": "sample", "learn": False, **hit}
    return {"action": "need_ai"}


def apply_ai(decision, ai_result):
    if decision.get("action") != "need_ai":
        return decision
    amount = (ai_result or {}).get("amount")
    direction = (ai_result or {}).get("transaction_type")
    if not isinstance(amount, (int, float)) or amount <= 0 or direction not in ("credit", "debit"):
        return {"action": "unmatched", "learn": False}
    description = (ai_result or {}).get("description")
    return {
        "action": "transaction",
        "via": "ai",
        "learn": True,
        "amount": float(amount),
        "transaction_type": direction,
        "description": description.strip()[:140] if isinstance(description, str) and description.strip() else None,
        "bank_id": None,
        "balance": None,
    }
