"""Shared hooks for every place a new Transaction row is created from a parsed
PDF/bank-statement: (1) reconcile-or-create — match against an existing
unconfirmed "alert" transaction before inserting a fresh row, so a real-time
spend alert and its later statement line don't end up double-counted, and (2)
apply a matching AutoRule (category + labels + its own Discord toggle) and fire
any matching NotificationRule (Discord/email/Google Task).

(2) was previously hand-duplicated inline in transactions.py (manual create)
and ingest.py (API/iOS-Shortcut ingest) only — the PDF/bank-statement parsing
paths (banks.py, pdfs.py, sync.py), which is how most real transactions
actually enter the app, never got it, so AutoRule labels/categories and
NotificationRule alerts silently never applied to synced/imported transactions.

Unlike those two call sites, these helpers are meant to run INSIDE a loop over
many newly-created rows in one larger transaction — so they must never call
db.rollback() (that would discard every other pending row in the same
transaction) or db.commit() (the caller decides when to commit the batch). They
only log and continue on failure.
"""
import logging
from datetime import timedelta

logger = logging.getLogger(__name__)

# How far apart a real-time alert and its later statement line can be dated and
# still be considered the same real-world transaction. Generous because a spend
# near a statement-period boundary can land a day or two off, and IST/UTC/bank
# timezone handling is inconsistent across parsers.
_RECONCILE_WINDOW_DAYS = 3
_AMOUNT_TOLERANCE = 0.01

# Same real purchase often triggers more than one real-time source at once (most
# Indian banks send both an SMS and an email for one transaction) -- Gmail's own
# transactional alert email is the most trustworthy of the three (vs. a phone's
# local SMS text parsing, or free-text a user typed into an iOS Shortcut), so it
# always wins; between the other two, SMS auto-detect outranks a manual Shortcut
# entry. Used by dedupe_incoming_pending() below.
_SOURCE_PRIORITY = {"alert": 3, "sms": 2, "ingest": 1}


def find_pending_match(db, user_id: int, bank_id: int, transaction_type, amount, txn_date, exclude_source=None):
    """Fuzzy-match an existing pending (unconfirmed) transaction for this bank --
    the same tolerance window create_or_reconcile_transaction uses against a later
    PDF statement, but usable pre-insert to catch a duplicate BETWEEN two
    real-time sources before it ever becomes two separate pending rows."""
    from app.models.models import Transaction, TransactionType

    ttype = transaction_type.value if hasattr(transaction_type, "value") else transaction_type
    if amount is None or txn_date is None or ttype not in ("debit", "credit"):
        return None
    query = db.query(Transaction).filter(
        Transaction.user_id == user_id,
        Transaction.bank_id == bank_id,
        Transaction.is_confirmed.is_(False),
        Transaction.transaction_type == TransactionType(ttype),
        Transaction.amount >= amount - _AMOUNT_TOLERANCE,
        Transaction.amount <= amount + _AMOUNT_TOLERANCE,
        Transaction.transaction_date >= txn_date - timedelta(days=_RECONCILE_WINDOW_DAYS),
        Transaction.transaction_date <= txn_date + timedelta(days=_RECONCILE_WINDOW_DAYS),
    )
    if exclude_source:
        query = query.filter(Transaction.source != exclude_source)
    return query.order_by(Transaction.id.asc()).first()


def unique_bank_for_amount(db, user_id: int, transaction_type, amount, txn_date, bank_ids=None):
    """The one bank that already has this amount and direction inside the
    reconcile window, or None when there isn't exactly one.

    An SMS whose sender and card number didn't identify an account still
    shouldn't open a second row on External when the same purchase is already
    on the real bank (the email alert usually lands first). Two banks both
    having that amount is left alone — guessing would file it on the wrong one.
    """
    from app.models.models import Transaction, TransactionType

    ttype = transaction_type.value if hasattr(transaction_type, "value") else transaction_type
    if amount is None or txn_date is None or ttype not in ("debit", "credit"):
        return None
    query = db.query(Transaction.bank_id).filter(
        Transaction.user_id == user_id,
        Transaction.transaction_type == TransactionType(ttype),
        Transaction.amount >= amount - _AMOUNT_TOLERANCE,
        Transaction.amount <= amount + _AMOUNT_TOLERANCE,
        Transaction.transaction_date >= txn_date - timedelta(days=_RECONCILE_WINDOW_DAYS),
        Transaction.transaction_date <= txn_date + timedelta(days=_RECONCILE_WINDOW_DAYS),
    )
    if bank_ids:
        query = query.filter(Transaction.bank_id.in_(list(bank_ids)))
    rows = query.distinct().all()
    bank_ids = {row[0] for row in rows}
    if len(bank_ids) == 1:
        return next(iter(bank_ids))
    return None


def find_confirmed_match(db, user_id: int, bank_id: int, transaction_type, amount, txn_date):
    """Fuzzy-match an existing CONFIRMED transaction -- stops a real-time source
    from creating a new pending duplicate when the real purchase was already
    recorded (e.g. a PDF statement processed before this alert/SMS/Shortcut
    report got around to arriving). Same tolerance window as find_pending_match."""
    from app.models.models import Transaction, TransactionType

    ttype = transaction_type.value if hasattr(transaction_type, "value") else transaction_type
    if amount is None or txn_date is None or ttype not in ("debit", "credit"):
        return None
    return db.query(Transaction).filter(
        Transaction.user_id == user_id,
        Transaction.bank_id == bank_id,
        Transaction.is_confirmed.is_(True),
        Transaction.transaction_type == TransactionType(ttype),
        Transaction.amount >= amount - _AMOUNT_TOLERANCE,
        Transaction.amount <= amount + _AMOUNT_TOLERANCE,
        Transaction.transaction_date >= txn_date - timedelta(days=_RECONCILE_WINDOW_DAYS),
        Transaction.transaction_date <= txn_date + timedelta(days=_RECONCILE_WINDOW_DAYS),
    ).first()


def _merge_notes(match, incoming_notes) -> None:
    """Union-merge, never overwrite -- an absorbed duplicate's notes (e.g. a
    manual "split with roommate" typed alongside a re-entry of something a
    Gmail alert already caught) would otherwise be silently discarded: the
    real-time guards below only ever return the EXISTING row, so a caller
    that skips creating a new row never gets a place to keep what the user
    just typed unless this runs first."""
    if not incoming_notes:
        return
    if not match.notes:
        match.notes = incoming_notes
    elif incoming_notes not in match.notes:
        match.notes = f"{match.notes}\n{incoming_notes}"


def dedupe_incoming_pending(db, user_id: int, bank_id: int, trans_data: dict, source: str):
    """Cross-source duplicate guard for the real-time pending sources (Gmail
    alert / SMS auto-detect / iOS-Shortcut ingest). Without this, the same
    purchase reported by two of these lands as two separate pending rows --
    and create_or_reconcile_transaction only ever matches the FIRST one when
    the real statement arrives (`.first()`, no source filter), leaving the
    other stuck pending forever.

    Returns (transaction, True) if the caller should NOT create a new row --
    either an equal-or-better-provenance pending row already covers this
    purchase, or a lower-priority one was just updated (merged) in place with
    the incoming (higher-priority) data and source. Returns (None, False) if
    there's no match and the caller should create a new row as usual.

    The merge on upgrade adopts the higher-priority source's identifying
    fields (date/amount/type/description -- e.g. Gmail's own transactional
    text is more trustworthy than a Shortcut's free-typed description) while
    leaving the existing row's category/labels alone, so whatever a matching
    AutoRule already attached to the lower-priority row survives the merge
    instead of being wiped by re-running rules on the new source. `notes` is
    union-merged (see _merge_notes) in EITHER direction, since it's user-
    authored free text, not an identifying field either source "wins" on.
    """
    match = find_pending_match(
        db, user_id, bank_id,
        trans_data.get("transaction_type"), trans_data.get("amount"), trans_data.get("transaction_date"),
        exclude_source=source,
    )
    if not match:
        return None, False
    if _SOURCE_PRIORITY.get(match.source, 0) >= _SOURCE_PRIORITY.get(source, 0):
        _merge_notes(match, trans_data.get("notes"))
        return match, True
    for key in ("transaction_date", "amount", "transaction_type", "description"):
        if trans_data.get(key) is not None:
            setattr(match, key, trans_data[key])
    _merge_notes(match, trans_data.get("notes"))
    match.source = source
    return match, True


def dedupe_against_confirmed(db, user_id: int, bank_id: int, trans_data: dict, source: str):
    """Same idea as dedupe_incoming_pending, but for a CONFIRMED row already
    covering this purchase (e.g. a PDF statement processed before this
    alert/SMS/Shortcut/manual report arrived).

    A row confirmed because it was genuinely reconciled (source="pdf", or an
    alert/sms/ingest row a real statement already matched) is left untouched
    -- that data is as trustworthy as it gets. But a row confirmed only
    because it's a manually-typed entry (born-confirmed, never actually
    cross-checked against anything -- see duplicate_resolution_service's
    _keeper_rank for the same distinction) shouldn't get to silently block a
    higher-priority real-time source forever: a manual "UPI_TAAZA VEGETABLES"
    entered before the Gmail alert for the same purchase arrives would
    otherwise permanently keep the rough manual description, and the later
    real PDF statement would never reconcile into it either (it's not
    Pending anymore) -- creating a THIRD row the next day's sweep has to
    clean up. Instead, the incoming source takes over in place: adopts its
    own identifying fields, reverts to Pending (source=<incoming>,
    is_confirmed=False) so the real statement can still reconcile into it
    later, same as any other pending row. A manual source can never trigger
    this upgrade itself (_SOURCE_PRIORITY has no entry for it) -- it only
    ever absorbs quietly, same as before.

    Returns (transaction, True) if the caller should NOT create a new row
    (whether or not an upgrade happened), or (None, False) if there's no
    confirmed match at all.
    """
    match = find_confirmed_match(
        db, user_id, bank_id,
        trans_data.get("transaction_type"), trans_data.get("amount"), trans_data.get("transaction_date"),
    )
    if not match:
        return None, False
    if match.source == "manual" and _SOURCE_PRIORITY.get(source, 0) > 0:
        for key in ("transaction_date", "amount", "transaction_type", "description"):
            if trans_data.get(key) is not None:
                setattr(match, key, trans_data[key])
        _merge_notes(match, trans_data.get("notes"))
        match.source = source
        match.is_confirmed = False
        match.confirmed_at = None
        return match, True
    _merge_notes(match, trans_data.get("notes"))
    return match, True


def create_or_reconcile_transaction(db, user_id: int, bank_id: int, trans_data: dict, pdf_statement_id=None, source=None):
    """Either updates an existing unconfirmed ('alert') transaction that matches
    this statement row (same bank/user/amount/type, date within a few days) and
    marks it confirmed, or creates a brand-new Transaction. Returns
    (transaction, was_reconciled). The caller still owns db.add() for the
    brand-new case — nothing here commits or flushes on its own."""
    from app.models.models import Transaction
    from app.core.time_utils import utcnow

    pending = find_pending_match(
        db, user_id, bank_id,
        trans_data.get("transaction_type"), trans_data.get("amount"), trans_data.get("transaction_date"),
    )

    if pending:
        for key, value in trans_data.items():
            setattr(pending, key, value)
        pending.is_confirmed = True
        pending.confirmed_at = utcnow()
        pending.source = "pdf"
        if pdf_statement_id:
            pending.pdf_statement_id = pdf_statement_id
        return pending, True

    transaction = Transaction(
        user_id=user_id, bank_id=bank_id, pdf_statement_id=pdf_statement_id,
        **({"source": source} if source else {}), **trans_data,
    )
    db.add(transaction)

    try:
        from app.models.models import Bank
        from app.services.balance_service import adjust_credit_balance_for_new_transaction
        bank = db.query(Bank).filter(Bank.id == bank_id).first()
        if bank:
            adjust_credit_balance_for_new_transaction(bank, transaction)
    except Exception:
        logger.warning("Post-statement balance adjustment failed for bank %s", bank_id, exc_info=True)

    try:
        from app.services.planned_item_service import try_automatch_for_transaction
        try_automatch_for_transaction(db, transaction)
    except Exception:
        logger.warning("Planned-item auto-match failed for a new transaction", exc_info=True)

    return transaction, False


def apply_auto_rules_and_notify(db, user_id: int, transaction) -> None:
    # apply_rule() creates TransactionLabel rows keyed on transaction.id — which is
    # still None until the INSERT is actually flushed (callers just did db.add()).
    # Flushing here (not committing) assigns the id within the current transaction
    # without ending it, so the caller's batch commit/rollback semantics are
    # unaffected.
    if transaction.id is None:
        db.flush()

    # The older, simpler keyword->single-label rules (Settings -> Auto Labels,
    # AutoLabelRule/TransactionService.apply_auto_labels) were only ever wired
    # into the manual-create and API-key-ingest paths (transactions.py,
    # ingest.py), each of which duplicates this function's AutoRule logic
    # inline instead of calling it -- so a Gmail alert, PDF statement, bank
    # sync, or CSV import (every caller of this shared hook) never applied
    # them at all, even though a matching AutoRule (below) can beat an
    # AutoLabelRule to a transaction and prevent it from ever being
    # reconsidered otherwise. Idempotent (apply_auto_labels only adds a label
    # if it isn't already there), so this is safe even for a caller that also
    # applies it separately.
    try:
        from app.services.transaction_service import TransactionService
        TransactionService.apply_auto_labels(db, transaction.id, transaction.description)
    except Exception:
        logger.warning("AutoLabelRule apply failed for a transaction", exc_info=True)

    ttype = (
        transaction.transaction_type.value
        if hasattr(transaction.transaction_type, "value")
        else str(transaction.transaction_type)
    )

    try:
        from app.services.autorules import get_active_rules, match_rule, apply_rule
        rule = match_rule(transaction.description, ttype, get_active_rules(db, user_id))
        if rule:
            if apply_rule(db, transaction, rule):
                db.flush()
            if rule.notify_discord:
                from app.services import discord_service
                discord_service.send_rule_match_notification(db, user_id, transaction, rule)
    except Exception:
        logger.warning("AutoRule apply failed for a transaction", exc_info=True)

    try:
        from app.services.notification_rules import check_match
        check_match(db, user_id, transaction)
    except Exception:
        logger.warning("Notification rule check failed for a transaction", exc_info=True)

    check_transaction_watchers(db, user_id, transaction)


def check_transaction_watchers(db, user_id: int, transaction) -> None:
    """If an active TransactionWatcher's keywords (and amount, when set) match
    this transaction, complete its currently-open Google Task — pending or
    confirmed both count, since this is a "did the expected transaction show up at
    all" reminder, not a reconciliation. ANY one of a watcher's keywords matching
    is enough (same semantics as NotificationRule.keywords), since a real
    recurring transfer's description often varies slightly run to run. match_amount
    exists because some recurring transfers carry no identifying name at all (e.g.
    a generic "MonthlyTrans CHARGES FOR..." IMPS description) — keyword alone would
    be too loose or, for a truly generic keyword, would never have been distinctive
    in the first place. Uses db.flush(), not db.commit(), for the same
    batch-transaction reason as the rest of this module; each matching watcher does
    one Google Tasks API call, so this is skipped entirely (a single cheap query)
    for the common case of no active watchers."""
    from app.models.models import TransactionWatcher
    from app.core.time_utils import utcnow
    from app.services.autorules import parse_list

    desc = (transaction.description or "").lower()
    if not desc:
        return
    watchers = db.query(TransactionWatcher).filter(
        TransactionWatcher.user_id == user_id,
        TransactionWatcher.is_active.is_(True),
        TransactionWatcher.current_task_id.isnot(None),
    ).all()
    for w in watchers:
        keywords = [k for k in parse_list(w.match_keywords) if k]
        if not any(kw.lower() in desc for kw in keywords):
            continue
        if w.match_amount is not None:
            if transaction.amount is None or abs(transaction.amount - w.match_amount) > 0.01:
                continue
        try:
            from app.services.backup_service import get_drive_creds
            from app.services import google_tasks_service
            creds = get_drive_creds(db, user_id)
            if not creds:
                continue
            google_tasks_service.complete_task(creds, w.current_task_id)
            w.current_task_id = None
            w.cleared_at = utcnow()
            db.flush()
        except Exception:
            logger.warning("Failed to complete Google Task for watcher %s", w.id, exc_info=True)
