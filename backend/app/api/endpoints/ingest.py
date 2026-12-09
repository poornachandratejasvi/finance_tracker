"""External transaction ingestion API (iOS Shortcuts, webhooks).

Authenticated with an API token (see /api/api-tokens). Callers POST arbitrary JSON; a
per-user field mapping normalises it into transactions, which then appear everywhere in
the app like any other transaction. A per-user "External" bank is auto-provisioned for
attribution when no bank is configured on the mapping.
"""
import json
import re
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, File, HTTPException, Request, Response, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.api_auth import get_user_from_api_key, generate_api_token
from app.api.endpoints.auth import get_current_active_user
from app.models.models import User, Bank, Category, Transaction, IngestMapping, ApiToken
from app.services.transaction_service import TransactionService
from app.services import shortcut_service
from app.services.pdf_parser import PDFParser
from app.services.transaction_hooks import (
    dedupe_against_confirmed,
    dedupe_incoming_pending,
    unique_bank_for_amount,
)

router = APIRouter()

# Transaction fields an incoming payload may target.
TARGET_FIELDS = [
    "transaction_date", "description", "amount", "transaction_type",
    "balance", "reference_number", "category", "from_account", "to_account", "notes",
]
REQUIRED_FIELDS = ["transaction_date", "description", "amount"]

_CREDIT_TOKENS = {"credit", "cr", "c", "deposit", "in", "income", "received", "+"}
_DEBIT_TOKENS = {"debit", "dr", "d", "withdrawal", "out", "expense", "spent", "paid", "-"}

# Friendly aliases so an iOS Shortcut can send natural keys without a configured mapping.
ALIASES = {
    "date": "transaction_date", "time": "transaction_date", "datetime": "transaction_date",
    "timestamp": "transaction_date", "when": "transaction_date",
    "desc": "description", "merchant": "description", "payee": "description",
    "title": "description", "name": "description", "for": "description",
    "amt": "amount", "value": "amount", "price": "amount", "total": "amount",
    "type": "transaction_type", "direction": "transaction_type", "kind": "transaction_type",
    "cat": "category",
    "ref": "reference_number", "reference": "reference_number",
    "memo": "notes", "comment": "notes", "note": "notes",
}
# Keys (any of these) naming the target account/bank for a record.
ACCOUNT_KEYS = ("account", "bank", "account_name", "bank_name", "card")
# Keys carrying labels (csv string or list).
LABEL_KEYS = ("labels", "label", "tags", "tag")


# ─────────────────────────── coercion helpers ───────────────────────────

def _coerce_date(value: Any, date_format: Optional[str] = None) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if not s:
            return None
        dt = None
        if date_format:
            try:
                dt = datetime.strptime(s, date_format)
            except ValueError:
                dt = None
        if dt is None:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                dt = None
        if dt is None:
            try:
                from dateutil import parser as _dp
                dt = _dp.parse(s)
            except Exception:
                return None
    # Normalise tz-aware -> naive UTC (DB columns are naive UTC).
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _coerce_amount(value: Any):
    """Return (abs_amount, was_negative) or (None, False)."""
    if value is None:
        return None, False
    if isinstance(value, (int, float)):
        return abs(float(value)), value < 0
    s = str(value).strip()
    was_neg = (s.startswith("(") and s.endswith(")")) or s.lstrip().startswith("-")
    s = re.sub(r"[^0-9.]", "", s)
    if s in ("", "."):
        return None, False
    try:
        return abs(float(s)), was_neg
    except ValueError:
        return None, False


def _coerce_type(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in _CREDIT_TOKENS:
        return "credit"
    if s in _DEBIT_TOKENS:
        return "debit"
    return None


def _get_external_bank(db: Session, user: User) -> Bank:
    """Return (creating if needed) the per-user 'External' bank used for ingested rows."""
    bank = db.query(Bank).filter(
        Bank.user_id == user.id, Bank.name == "External"
    ).first()
    if bank:
        return bank
    bank = Bank(user_id=user.id, name="External", code="EXT", bank_type="other", is_active=True)
    db.add(bank)
    db.commit()
    db.refresh(bank)
    return bank


def _active_mapping(db: Session, user: User) -> Optional[IngestMapping]:
    return db.query(IngestMapping).filter(
        IngestMapping.user_id == user.id, IngestMapping.is_active == True  # noqa: E712
    ).order_by(IngestMapping.id.desc()).first()


def _ingest_one(db: Session, user: User, record: dict, mapping: Optional[IngestMapping],
                default_bank_id: int, allow_duplicates: bool, source: str = "ingest") -> dict:
    if not isinstance(record, dict):
        return {"created": False, "error": "record must be a JSON object"}

    field_map = {}
    if mapping and mapping.field_map:
        try:
            field_map = json.loads(mapping.field_map) or {}
        except (ValueError, TypeError):
            field_map = {}

    # Build target->value. With a mapping, translate source keys; also accept keys that
    # already match target field names directly, or a friendly alias (case-insensitive),
    # so a minimal payload from an iOS Shortcut works with no configured mapping.
    target = {}
    extras = {}
    account_name = None
    label_names = []
    for src_key, raw_val in record.items():
        low = str(src_key).strip().lower()
        if low in ACCOUNT_KEYS:
            account_name = str(raw_val).strip() if raw_val is not None else None
            continue
        if low in LABEL_KEYS:
            if isinstance(raw_val, list):
                label_names += [str(x).strip() for x in raw_val if str(x).strip()]
            elif raw_val is not None:
                label_names += [p.strip() for p in str(raw_val).split(",") if p.strip()]
            continue
        tgt = field_map.get(src_key)
        if tgt is None and src_key in TARGET_FIELDS:
            tgt = src_key
        if tgt is None and low in TARGET_FIELDS:
            tgt = low
        if tgt is None and low in ALIASES:
            tgt = ALIASES[low]
        if tgt in TARGET_FIELDS:
            target.setdefault(tgt, raw_val)
        else:
            extras[src_key] = raw_val

    date_format = mapping.date_format if mapping else None
    txn_date = _coerce_date(target.get("transaction_date"), date_format)
    if txn_date is None:  # date is optional for shortcuts — default to now
        txn_date = datetime.utcnow()
    description = str(target.get("description")).strip() if target.get("description") is not None else None
    amount, was_neg = _coerce_amount(target.get("amount"))

    missing = []
    if not description:
        missing.append("description")
    if amount is None:
        missing.append("amount")
    if missing:
        return {"created": False, "error": f"missing/invalid fields: {', '.join(missing)}"}

    # Per-record account override: resolve a bank by name for this user. Shortcuts users
    # naturally type a short form ("HDFC") rather than the exact configured Bank.name
    # ("HDFC Bank - Updated"), so try, in order: exact name, name contains, exact code —
    # falling back to the default/External bank (and noting the miss) rather than
    # silently guessing wrong.
    unmatched_account_name = None
    if account_name:
        low_name = account_name.lower()
        b = (
            db.query(Bank).filter(Bank.user_id == user.id, func.lower(Bank.name) == low_name).first()
            or db.query(Bank).filter(Bank.user_id == user.id, func.lower(Bank.name).contains(low_name)).first()
            or db.query(Bank).filter(Bank.user_id == user.id, func.lower(Bank.code) == low_name).first()
        )
        if b:
            default_bank_id = b.id
        else:
            unmatched_account_name = account_name

    ttype = _coerce_type(target.get("transaction_type"))
    if ttype is None:
        ttype = (mapping.default_type if mapping and mapping.default_type else "debit")

    from app.services.categorization import resolve_category
    category = target.get("category") or resolve_category(db, user.id, description)

    notes = str(target["notes"]) if target.get("notes") is not None else None
    if unmatched_account_name:
        miss_note = f"Account '{unmatched_account_name}' didn't match any bank — filed under the default account for review."
        notes = f"{notes}\n{miss_note}" if notes else miss_note

    # Duplicate check (exact match), unless the caller opts to allow duplicates.
    if not allow_duplicates:
        existing = db.query(Transaction.id).filter(
            Transaction.user_id == user.id,
            Transaction.bank_id == default_bank_id,
            Transaction.transaction_date == txn_date,
            Transaction.amount == amount,
            Transaction.description == description,
        ).first()
        if existing:
            return {"created": False, "skipped_duplicate": True, "transaction_id": existing[0]}

        # Cross-source duplicate check: the same purchase often also triggers a
        # Gmail alert email (or, for the /ingest/sms endpoint, an SMS reported
        # via a different route) -- a fuzzy match (amount/type/date, description
        # ignored) against any other still-pending source, not just an exact one.
        # Gmail always wins; see transaction_hooks._SOURCE_PRIORITY. Absorbing
        # this into the existing row (or dropping the incoming one, if the
        # existing row already outranks it) instead of creating a second pending
        # row is what lets a later PDF statement reconcile a single row instead
        # of leaving a duplicate stuck pending forever.
        dedupe_payload = {
            "transaction_date": txn_date, "amount": amount, "transaction_type": ttype,
            "description": description, "notes": notes,
        }
        dup, deduped = dedupe_incoming_pending(db, user.id, default_bank_id, dedupe_payload, source=source)
        if deduped:
            db.commit()
            return {"created": False, "skipped_duplicate": True, "transaction_id": dup.id, "merged_source": dup.source}

        # Also check against already-CONFIRMED transactions -- e.g. a statement
        # already recorded this purchase before this SMS/Shortcut report arrived,
        # or a manual entry a higher-priority real-time source should take over
        # (see dedupe_against_confirmed).
        confirmed_match, confirmed_hit = dedupe_against_confirmed(db, user.id, default_bank_id, dedupe_payload, source=source)
        if confirmed_hit:
            db.commit()
            return {"created": False, "skipped_duplicate": True, "transaction_id": confirmed_match.id, "already_confirmed": True}

    txn = Transaction(
        user_id=user.id,
        bank_id=default_bank_id,
        transaction_date=txn_date,
        description=description,
        amount=amount,
        transaction_type=ttype,
        balance=_coerce_amount(target.get("balance"))[0] if target.get("balance") is not None else None,
        reference_number=str(target["reference_number"]) if target.get("reference_number") is not None else None,
        category=category,
        from_account=str(target["from_account"]) if target.get("from_account") is not None else None,
        to_account=str(target["to_account"]) if target.get("to_account") is not None else None,
        notes=notes,
        is_manual=True,
        source=source,
        # Ingested rows are best-effort (no statement to cross-check against yet) — they
        # start Pending like alert-email transactions do, and get auto-confirmed by the
        # same reconciliation path (create_or_reconcile_transaction) once the real
        # statement transaction shows up, or manually via the Pending bulk-confirm action.
        is_confirmed=False,
        custom_fields=json.dumps(extras) if extras else None,
    )
    db.add(txn)

    try:
        from app.services.balance_service import adjust_credit_balance_for_new_transaction
        ingest_bank = db.query(Bank).filter(Bank.id == default_bank_id).first()
        if ingest_bank:
            adjust_credit_balance_for_new_transaction(ingest_bank, txn)
    except Exception:
        pass

    try:
        from app.services.planned_item_service import try_automatch_for_transaction
        try_automatch_for_transaction(db, txn)
    except Exception:
        pass

    db.commit()
    db.refresh(txn)
    TransactionService.apply_auto_labels(db, txn.id, txn.description)

    # Apply Wallet-style AutoRules (category + labels) to ingested rows too.
    try:
        from app.services.autorules import get_active_rules, match_rule, apply_rule
        rule = match_rule(txn.description, ttype, get_active_rules(db, user.id))
        if rule:
            apply_rule(db, txn, rule)
            db.commit()
            if rule.notify_discord:
                from app.services import discord_service
                discord_service.send_rule_match_notification(db, user.id, txn, rule)
    except Exception:
        db.rollback()

    try:
        from app.services.notification_rules import check_match
        check_match(db, user.id, txn)
    except Exception:
        db.rollback()

    try:
        from app.services.transaction_hooks import check_transaction_watchers
        check_transaction_watchers(db, user.id, txn)
        db.commit()
    except Exception:
        db.rollback()

    # Attach any labels named in the payload (match existing labels case-insensitively).
    if label_names:
        try:
            from app.models.models import Label, TransactionLabel
            for lname in label_names:
                lab = db.query(Label).filter(
                    Label.user_id == user.id, func.lower(Label.name) == lname.lower()
                ).first()
                if lab and not db.query(TransactionLabel).filter(
                    TransactionLabel.transaction_id == txn.id, TransactionLabel.label_id == lab.id
                ).first():
                    db.add(TransactionLabel(transaction_id=txn.id, label_id=lab.id))
            db.commit()
        except Exception:
            db.rollback()

    return {"created": True, "transaction_id": txn.id}


# ─────────────────────────── ingestion endpoints (API key) ───────────────────────────

@router.get("/ping")
def ingest_ping(user: User = Depends(get_user_from_api_key)):
    """Verify an API token works (handy when setting up an iOS Shortcut)."""
    return {"ok": True, "user": user.username}


class ShortcutRequest(BaseModel):
    base_url: str                              # server URL reachable from the phone
    token: Optional[str] = None                # embed an existing token; else a fresh one is created
    token_name: Optional[str] = "iOS Shortcut"
    include_type: bool = True                   # ask Expense/Income
    include_category: bool = True               # ask Category (a real picker of your categories + Auto-detect)
    include_account: bool = True                # ask which account/bank it belongs to
    include_date: bool = False                  # ask the transaction date (defaults to now if skipped)
    include_notes: bool = False                 # ask free-text notes
    include_from_account: bool = False          # ask a free-text "from account" (for transfers)


@router.post("/shortcut")
def generate_ios_shortcut(
    payload: ShortcutRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Generate an importable iOS Shortcut (.shortcut plist) that posts to /api/ingest/transaction.

    The server URL and an API token are baked in so the shortcut works with no setup. When no
    token is supplied, a fresh API token is created and embedded (its plaintext lives only inside
    the returned file).
    """
    base = (payload.base_url or "").strip().rstrip("/")
    if not (base.startswith("http://") or base.startswith("https://")):
        raise HTTPException(status_code=422, detail="base_url must start with http:// or https://")

    token = (payload.token or "").strip()
    if not token:
        full_token, prefix, token_hash = generate_api_token()
        db.add(ApiToken(
            user_id=current_user.id,
            name=(payload.token_name or "iOS Shortcut")[:100],
            token_prefix=prefix,
            token_hash=token_hash,
            is_active=True,
        ))
        db.commit()
        token = full_token

    account_names = [b.name for b in db.query(Bank).filter(Bank.user_id == current_user.id).all()]
    category_names = [c.name for c in db.query(Category).filter(Category.user_id == current_user.id).all()]
    data = shortcut_service.build_add_transaction_shortcut(
        base_url=base,
        token=token,
        include_type=payload.include_type,
        include_category=payload.include_category,
        include_account=payload.include_account,
        include_date=payload.include_date,
        include_notes=payload.include_notes,
        include_from_account=payload.include_from_account,
        account_names=account_names,
        category_names=category_names,
    )
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="Add Transaction.shortcut"'},
    )


class SmsShortcutRequest(BaseModel):
    base_url: str
    token: Optional[str] = None
    token_name: Optional[str] = "iOS SMS Auto-Detect"


@router.post("/sms-shortcut")
def generate_sms_shortcut(
    payload: SmsShortcutRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Generate a Shortcut that forwards a message's raw text to /api/ingest/sms --
    meant to be attached to a Settings -> Shortcuts -> Automation with trigger
    "When I receive a message" (enable "Run Immediately" so it fires with no
    confirmation prompt). Apple gives no way to read the SMS inbox directly (unlike
    Android's SmsReceiver.kt), so this Automation-triggered-Shortcut is the closest
    iOS equivalent; the actual amount/debit-credit parsing happens server-side in
    /api/ingest/sms, not in the Shortcut itself.
    """
    base = (payload.base_url or "").strip().rstrip("/")
    if not (base.startswith("http://") or base.startswith("https://")):
        raise HTTPException(status_code=422, detail="base_url must start with http:// or https://")

    token = (payload.token or "").strip()
    if not token:
        full_token, prefix, token_hash = generate_api_token()
        db.add(ApiToken(
            user_id=current_user.id,
            name=(payload.token_name or "iOS SMS Auto-Detect")[:100],
            token_prefix=prefix,
            token_hash=token_hash,
            is_active=True,
        ))
        db.commit()
        token = full_token

    data = shortcut_service.build_sms_forward_shortcut(base_url=base, token=token)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="SMS Auto-Detect.shortcut"'},
    )


@router.post("/transaction", status_code=status.HTTP_201_CREATED)
def ingest_transaction(
    payload: dict = Body(...),
    allow_duplicates: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_user_from_api_key),
):
    """Ingest a single transaction from an external source (iOS Shortcut / webhook)."""
    mapping = _active_mapping(db, user)
    bank_id = mapping.default_bank_id if (mapping and mapping.default_bank_id) else _get_external_bank(db, user).id
    # Ensure the mapping's bank still belongs to the user; otherwise fall back to External.
    if not db.query(Bank.id).filter(Bank.id == bank_id, Bank.user_id == user.id).first():
        bank_id = _get_external_bank(db, user).id

    result = _ingest_one(db, user, payload, mapping, bank_id, allow_duplicates)
    if result.get("error"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=result["error"])
    return result


# Same generic amount/direction detection Android's SmsReceiver.kt does natively in
# Kotlin before POSTing to /transaction above -- iOS has no equivalent (Apple doesn't
# allow apps to read the SMS inbox), so a Shortcuts Automation on "message received"
# instead forwards the raw, unparsed message text here. Reading the amount and
# the debit/credit direction happens in sms_sample_service: saved samples first,
# then a structural read, then AI, which stores the new shape for next time.


def _sms_bank_records(db: Session, user: User):
    banks = db.query(Bank).filter(Bank.user_id == user.id, Bank.is_active == True).all()  # noqa: E712
    records = []
    for bank in banks:
        digits = re.sub(r"\D", "", bank.account_number or "")
        records.append({
            "id": bank.id,
            "name": bank.name,
            "code": bank.code,
            "bank_type": bank.bank_type,
            "sms_sender_pattern": bank.sms_sender_pattern,
            "account_last4": digits[-4:] if len(digits) >= 4 else None,
        })
    return records


def _match_bank_from_sms(db: Session, user: User, sender: Optional[str], body: str) -> Optional[int]:
    """Which of the caller's own banks this SMS is from, or None.

    The rules live in sms_patterns.match_bank. A miss stays None so the caller
    can still attach the SMS to the one existing transaction of the same
    amount before falling back to the default account.
    """
    from app.services.sms_patterns import match_bank

    return match_bank(sender, body, _sms_bank_records(db, user))


def _rehome_sibling_pending(db, user, target_bank_id, sibling_ids, transaction_type, amount, txn_date):
    """Move a pending row that is the same purchase on another account of this bank.

    IndusInd card SMS says "Card" and "Avl Lmt", but the alert email is often
    filed on the savings account that owns transactionalert@indusind.com.
    Duplicate matching is per account, so the row has to move onto the card
    before that match can see it.
    """
    from datetime import timedelta
    from app.models.models import Transaction, TransactionType
    from app.services.transaction_hooks import _RECONCILE_WINDOW_DAYS, _AMOUNT_TOLERANCE

    others = [bank_id for bank_id in sibling_ids if bank_id != target_bank_id]
    if not others or amount is None or txn_date is None:
        return
    ttype = transaction_type.value if hasattr(transaction_type, "value") else transaction_type
    if ttype not in ("debit", "credit"):
        return
    rows = db.query(Transaction).filter(
        Transaction.user_id == user.id,
        Transaction.bank_id.in_(others),
        Transaction.is_confirmed.is_(False),
        Transaction.transaction_type == TransactionType(ttype),
        Transaction.amount >= amount - _AMOUNT_TOLERANCE,
        Transaction.amount <= amount + _AMOUNT_TOLERANCE,
        Transaction.transaction_date >= txn_date - timedelta(days=_RECONCILE_WINDOW_DAYS),
        Transaction.transaction_date <= txn_date + timedelta(days=_RECONCILE_WINDOW_DAYS),
    ).all()
    if len(rows) != 1:
        return
    row = rows[0]
    previous = db.query(Bank).filter(Bank.id == row.bank_id).first()
    # Already counted against a card balance. Moving it would count the spend twice.
    if previous and (previous.bank_type or "").lower() == "credit":
        return
    target = db.query(Bank).filter(Bank.id == target_bank_id).first()
    if target is None:
        return
    row.bank_id = target_bank_id
    try:
        from app.services.balance_service import adjust_credit_balance_for_new_transaction
        adjust_credit_balance_for_new_transaction(target, row)
    except Exception:
        pass


class SmsIngestRequest(BaseModel):
    text: str
    sender: Optional[str] = None
    bank_id: Optional[int] = None  # optional override; falls back to auto-match, then the mapping's default/External bank
    # Distinguishes a real SMS from other callers reusing this same endpoint's
    # regex+AI text extraction (e.g. the WhatsApp bridge's text messages) --
    # purely a label for the Transactions list/source badge, doesn't change
    # any extraction behavior.
    source: str = "sms"


@router.post("/sms", status_code=status.HTTP_201_CREATED)
def ingest_sms(
    payload: SmsIngestRequest,
    allow_duplicates: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_user_from_api_key),
):
    """Ingest a raw bank transaction SMS. Created unconfirmed (is_confirmed=False,
    source='sms', distinct from the generic 'ingest' source so it's filterable
    in the Transactions list) -- same semantics as every other real-time-alert path, later
    superseded by the matching statement PDF row via create_or_reconcile_transaction
    once the real statement arrives."""
    description = payload.text.strip()[:140]

    from app.services.sms_sample_service import interpret
    decision = interpret(db, user, payload.text, payload.sender, use_ai=True, remember_result=True)
    if decision.get("action") == "ignore":
        return {"ignored": True, "reason": "This SMS matches a sample marked as not a transaction."}
    if decision.get("action") != "transaction":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Couldn't read this SMS. It is saved under Settings → SMS samples for you to label.",
        )
    amount = decision.get("amount")
    transaction_type = decision.get("transaction_type")
    if decision.get("description"):
        description = decision["description"]

    if amount is None or amount <= 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Couldn't find an amount in this text.")

    from app.services.sms_patterns import card_account_id, extract_sms_date, mentioned_bank_ids
    txn_date = decision.get("transaction_date") or extract_sms_date(payload.text) or datetime.utcnow()

    mapping = _active_mapping(db, user)
    bank_records = _sms_bank_records(db, user)
    from app.services.sms_patterns import match_bank
    matched_bank_id = payload.bank_id or decision.get("bank_id") or match_bank(payload.sender, payload.text, bank_records)
    mentioned = mentioned_bank_ids(payload.text, bank_records)
    # "spent on IndusInd Card ... Avl Lmt" is the card, even though a savings
    # account of the same bank also matches the name in the text.
    if matched_bank_id is None:
        matched_bank_id = card_account_id(payload.text, bank_records, set(mentioned))
    if matched_bank_id is not None:
        _rehome_sibling_pending(db, user, matched_bank_id, mentioned, transaction_type, amount, txn_date)
    elif mentioned:
        matched_bank_id = unique_bank_for_amount(
            db, user.id, transaction_type, amount, txn_date, bank_ids=mentioned,
        )
    # Last resort: exactly one existing row of this amount, on any account.
    if matched_bank_id is None:
        matched_bank_id = unique_bank_for_amount(db, user.id, transaction_type, amount, txn_date)
    bank_id = matched_bank_id or (
        mapping.default_bank_id if (mapping and mapping.default_bank_id) else _get_external_bank(db, user).id
    )
    if not db.query(Bank.id).filter(Bank.id == bank_id, Bank.user_id == user.id).first():
        bank_id = _get_external_bank(db, user).id

    # The note is the message itself. "Auto-detected from SMS (ai)" hid the
    # text the shortcut had just forwarded.
    record = {
        "amount": amount,
        "description": description,
        "transaction_type": transaction_type,
        "transaction_date": txn_date,
        "notes": payload.text.strip()[:4000],
    }
    if decision.get("balance") is not None:
        record["balance"] = decision["balance"]
    result = _ingest_one(db, user, record, None, bank_id, allow_duplicates, source=payload.source)
    if result.get("error"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=result["error"])
    return result


# ─────────────────────────── receipt ingestion (photo/PDF, no in-app confirm step) ───────────────────────────

_RECEIPT_IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png"}
_RECEIPT_MAX_BYTES = 12 * 1024 * 1024


def _extract_text_from_receipt_bytes(raw: bytes, content_type: str) -> str:
    """Shared by every receipt-ingest entry point (WhatsApp photo, emailed
    attachment): PDF -> PDFParser.extract_text (already used for bank
    statements), image -> OCR. Never raises for an unsupported type -- callers
    treat empty text the same as "couldn't read it" either way."""
    from app.services.receipt_ocr import extract_receipt_text, OCR_AVAILABLE

    content_type = (content_type or "").lower()
    if content_type == "application/pdf":
        import os
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(raw)
            tmp_path = tmp.name
        try:
            return PDFParser.extract_text(tmp_path) or ""
        finally:
            os.unlink(tmp_path)
    if content_type in _RECEIPT_IMAGE_TYPES:
        if not OCR_AVAILABLE:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OCR is not available on the server.")
        return extract_receipt_text(raw) or ""
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsupported attachment type -- expected a JPEG/PNG photo or a PDF.")


def _ingest_receipt_text(db: Session, user: User, text: str, source: str) -> dict:
    """Shared tail end: OCR/extracted text -> AI structured extraction ->
    unconfirmed Transaction, same as every other best-effort ingest path."""
    from app.services.ai_receipt_extraction import extract_receipt_transaction

    if not text or not text.strip():
        return {"created": False, "reason": "no_text"}

    extracted = extract_receipt_transaction(db, user.id, text)
    if not extracted:
        return {"created": False, "reason": "no_amount_found"}

    # A photo/emailed receipt has no sender/account-number context to match
    # against (unlike SMS's _match_bank_from_sms) -- which of the user's own
    # banks paid for this is genuinely unknowable from the image alone, so
    # this always files under the per-user External bank for later review,
    # same as any other ingest path with nothing better to go on.
    bank_id = _get_external_bank(db, user).id
    record = {
        "amount": extracted["amount"],
        "description": extracted["description"],
        "transaction_type": "debit",
        "category": extracted.get("category"),
        "notes": f"Auto-detected from a {source} receipt",
    }
    if extracted.get("transaction_date"):
        record["transaction_date"] = extracted["transaction_date"]

    result = _ingest_one(db, user, record, None, bank_id, False, source=source)
    if result.get("error"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, result["error"])
    return {**result, "amount": extracted["amount"], "description": extracted["description"], "category": extracted.get("category")}


@router.post("/receipt", status_code=status.HTTP_201_CREATED)
async def ingest_receipt(
    file: UploadFile = File(...),
    source: str = "receipt",
    db: Session = Depends(get_db),
    user: User = Depends(get_user_from_api_key),
):
    """Ingest a receipt photo or PDF from a channel with no in-app confirm step
    (WhatsApp bridge) -- unlike POST /api/receipts/scan (JWT-only, preview-
    then-confirm-in-app), this creates the transaction directly, unconfirmed
    (is_confirmed=False, same semantics as /ingest/sms), for review later in
    the Transactions list. Reuses the exact same OCR/AI extraction
    receipts.py's /scan already uses -- only the "auto-create instead of
    preview" and the API-token auth differ.
    """
    raw = await file.read()
    if len(raw) > _RECEIPT_MAX_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "File is too large.")
    text = _extract_text_from_receipt_bytes(raw, file.content_type or "")
    return _ingest_receipt_text(db, user, text, source)


@router.post("/receipt-email", status_code=status.HTTP_201_CREATED)
async def ingest_receipt_email(
    request: Request,
    source: str = "email",
    db: Session = Depends(get_db),
    user: User = Depends(get_user_from_api_key),
):
    """Ingest a receipt emailed to a dedicated address (e.g. receipts@yourdomain),
    forwarded here as a raw RFC822 message by a Cloudflare Email Worker -- see
    cloudflare/email-receipt-worker.js. Parses the email with the stdlib `email`
    module (far more robust than hand-rolling MIME parsing in a Worker with no
    external dependencies available) and extracts the first image/PDF
    attachment, then reuses the exact same OCR/AI pipeline as /ingest/receipt.
    """
    import email as email_lib
    from email.message import Message

    raw_bytes = await request.body()
    if len(raw_bytes) > _RECEIPT_MAX_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Email is too large.")
    if not raw_bytes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Empty request body -- expected a raw RFC822 email.")

    parsed = email_lib.message_from_bytes(raw_bytes)

    attachment: Optional[Message] = None
    for part in parsed.walk():
        content_type = (part.get_content_type() or "").lower()
        if content_type == "application/pdf" or content_type in _RECEIPT_IMAGE_TYPES:
            attachment = part
            break
    if attachment is None:
        return {"created": False, "reason": "no_attachment"}

    payload = attachment.get_payload(decode=True) or b""
    text = _extract_text_from_receipt_bytes(payload, attachment.get_content_type())
    return _ingest_receipt_text(db, user, text, source)


@router.post("/transactions")
def ingest_transactions(
    payload: Any = Body(...),
    allow_duplicates: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_user_from_api_key),
):
    """Bulk ingest. Body may be a JSON array or {"transactions": [...]}."""
    if isinstance(payload, dict) and "transactions" in payload:
        records = payload["transactions"]
    elif isinstance(payload, list):
        records = payload
    else:
        raise HTTPException(status_code=422, detail="Body must be a JSON array or {transactions: [...]}")

    if not isinstance(records, list):
        raise HTTPException(status_code=422, detail="'transactions' must be a list")

    mapping = _active_mapping(db, user)
    bank_id = mapping.default_bank_id if (mapping and mapping.default_bank_id) else _get_external_bank(db, user).id
    if not db.query(Bank.id).filter(Bank.id == bank_id, Bank.user_id == user.id).first():
        bank_id = _get_external_bank(db, user).id

    results = [_ingest_one(db, user, rec, mapping, bank_id, allow_duplicates) for rec in records]
    created = sum(1 for r in results if r.get("created"))
    skipped = sum(1 for r in results if r.get("skipped_duplicate"))
    errors = sum(1 for r in results if r.get("error"))
    return {"total": len(records), "created": created, "skipped_duplicates": skipped, "errors": errors, "results": results}


# ─────────────────────────── mapping CRUD (JWT session) ───────────────────────────

class IngestMappingPayload(BaseModel):
    name: Optional[str] = "default"
    field_map: dict = {}
    default_bank_id: Optional[int] = None
    date_format: Optional[str] = None
    default_type: Optional[str] = "debit"


@router.get("/target-fields")
def get_target_fields(current_user: User = Depends(get_current_active_user)):
    """List the Transaction fields an ingest payload can map to."""
    return {"target_fields": TARGET_FIELDS, "required": REQUIRED_FIELDS}


@router.get("/mapping")
def get_mapping(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Return the current user's active ingest mapping (or null if none)."""
    mapping = _active_mapping(db, current_user)
    if not mapping:
        return None
    try:
        fm = json.loads(mapping.field_map) if mapping.field_map else {}
    except (ValueError, TypeError):
        fm = {}
    return {
        "id": mapping.id,
        "name": mapping.name,
        "field_map": fm,
        "default_bank_id": mapping.default_bank_id,
        "date_format": mapping.date_format,
        "default_type": mapping.default_type,
        "is_active": mapping.is_active,
    }


@router.post("/mapping")
def upsert_mapping(
    payload: IngestMappingPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Create or update the current user's ingest mapping."""
    # Validate targets
    invalid = [v for v in payload.field_map.values() if v not in TARGET_FIELDS]
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid target field(s): {invalid}. Allowed: {TARGET_FIELDS}",
        )
    # Validate default bank ownership if provided.
    if payload.default_bank_id is not None:
        owns = db.query(Bank.id).filter(
            Bank.id == payload.default_bank_id, Bank.user_id == current_user.id
        ).first()
        if not owns:
            raise HTTPException(status_code=404, detail="default_bank_id not found")

    mapping = _active_mapping(db, current_user)
    if not mapping:
        mapping = IngestMapping(user_id=current_user.id)
        db.add(mapping)
    mapping.name = payload.name or "default"
    mapping.field_map = json.dumps(payload.field_map or {})
    mapping.default_bank_id = payload.default_bank_id
    mapping.date_format = payload.date_format
    mapping.default_type = (payload.default_type or "debit")
    mapping.is_active = True
    db.commit()
    db.refresh(mapping)
    return {"success": True, "id": mapping.id}
