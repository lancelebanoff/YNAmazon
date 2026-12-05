import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Callable

from rich.console import Console

from ynamazon.amazon_transactions import AmazonTransactionWithOrderInfo, DEFAULT_DATE_MATCH_TOLERANCE_DAYS
from ynamazon.settings import settings
from ynamazon.ynab_transactions import build_transaction_memo, create_ynab_transaction, get_account_by_name, get_transactions_by_account

if TYPE_CHECKING:
    from ynab.configuration import Configuration


_ORDER_NUMBER_RE = re.compile(r"\d{3}-\d{7}-\d{7}")


def _extract_order_number(memo: str) -> str:
    """Extract an Amazon order number from a memo string, or return empty string."""
    m = _ORDER_NUMBER_RE.search(memo)
    return m.group(0) if m else ""


@dataclass
class _GCTran:
    """Tracks a gift card transaction by date and amount (milliunits) for duplicate detection."""
    var_date: date
    amount: int  # milliunits
    order_number: str = ""


@dataclass
class GiftCardState:
    """Gift card account state for the duration of a processing run."""

    account_id: str
    cutoff_date: date
    transactions: list[_GCTran] = field(default_factory=list)


def setup_gift_card_state(
    console: Console,
    ynab_config: "Configuration",
    budget_id: str,
) -> GiftCardState | None:
    """Load the gift card account and its existing transactions from YNAB.

    Returns None (with a warning) if the account doesn't exist or has no transactions.
    """
    account = get_account_by_name(
        settings.ynab_gift_card_account_name, configuration=ynab_config, budget_id=budget_id
    )
    if account is None:
        console.print(
            f"[yellow]**** Could not find YNAB account '{settings.ynab_gift_card_account_name}'. "
            "Gift card transactions will not be processed.[/]"
        )
        return None

    raw_transactions = get_transactions_by_account(
        account.id, configuration=ynab_config, budget_id=budget_id
    )
    if not raw_transactions:
        console.print(
            f"[yellow]**** No existing transactions found in '{settings.ynab_gift_card_account_name}'. "
            "YNAmazon cannot process gift card transactions unless YNAB already has at least one "
            "gift card transaction.[/]"
        )
        return None

    transactions = [_GCTran(var_date=t.var_date, amount=t.amount, order_number=_extract_order_number(t.memo or "")) for t in raw_transactions]
    cutoff_date = max(t.var_date for t in transactions)
    most_recent = max(transactions, key=lambda t: t.var_date)
    console.print(
        f"[cyan]Most recent YNAB gift card transaction: {most_recent.var_date} "
        f"${most_recent.amount / -1000:.2f} order {most_recent.order_number or '(no memo)'}[/]"
    )
    console.print(f"[cyan]Cutoff: skipping Amazon GC transactions before {cutoff_date}[/]")
    return GiftCardState(account_id=account.id, cutoff_date=cutoff_date, transactions=transactions)


def is_gift_card_payment(payment_method: str | None) -> bool:
    return "gift card" in (payment_method or "").lower()


def is_split_payment(amazon_tran: AmazonTransactionWithOrderInfo) -> bool:
    """True if the gift card didn't cover the full order (i.e. another payment method contributed)."""
    return (
        is_gift_card_payment(amazon_tran.payment_method)
        and bool(amazon_tran.order_total)
        and amazon_tran.transaction_total != amazon_tran.order_total
    )


def maybe_create_gift_card_transaction(
    amazon_tran: AmazonTransactionWithOrderInfo,
    gc_state: GiftCardState,
    create_transaction: Callable[[Decimal, date, str, str], None],
    console: Console,
) -> None:
    """Create a YNAB gift card transaction for this Amazon transaction if one doesn't already exist."""
    if not is_gift_card_payment(amazon_tran.payment_method):
        return

    if amazon_tran.completed_date < gc_state.cutoff_date:
        console.print(
            f"[yellow]Skipping {amazon_tran.order_number} "
            f"(date {amazon_tran.completed_date} <= legacy cutoff {gc_state.cutoff_date}).[/]"
        )
        return

    if is_split_payment(amazon_tran):
        gc_amount = amazon_tran.transaction_total
    else:
        gc_amount = amazon_tran.order_total or amazon_tran.transaction_total
    gc_amount_milliunits = int(gc_amount * -1000)

    console.print(
        f"[cyan]Amazon GC transaction: {amazon_tran.completed_date} order {amazon_tran.order_number} "
        f"transaction_total=${amazon_tran.transaction_total:.2f} order_total=${amazon_tran.order_total:.2f} "
        f"gc_amount=${gc_amount:.2f} split={is_split_payment(amazon_tran)}[/]"
    )

    # Dedup by order number if memo was written by us, else fall back to (date±tolerance, amount)
    already_exists = any(
        t.order_number == amazon_tran.order_number for t in gc_state.transactions if t.order_number
    ) or any(
        abs((t.var_date - amazon_tran.completed_date).days) <= DEFAULT_DATE_MATCH_TOLERANCE_DAYS
        and t.amount == gc_amount_milliunits
        for t in gc_state.transactions
    )
    if already_exists:
        console.print(f"[cyan]Skipping {amazon_tran.order_number} — gift card transaction already exists in YNAB.[/]")
        return

    console.print("[green]Creating gift card transaction in YNAB...[/]")
    memo = build_transaction_memo(amazon_tran)
    create_transaction(gc_amount, amazon_tran.completed_date, amazon_tran.order_number, memo)
    gc_state.transactions.append(_GCTran(var_date=amazon_tran.completed_date, amount=gc_amount_milliunits, order_number=amazon_tran.order_number))
    console.print(f"[bold green]Gift card transaction created: {amazon_tran.completed_date} ${gc_amount:.2f} order {amazon_tran.order_number}[/]\n")
