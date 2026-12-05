from typing import TYPE_CHECKING

from loguru import logger
from rich.console import Console
from rich.prompt import Confirm

from ynamazon.amazon_transactions import (
    DEFAULT_DATE_MATCH_TOLERANCE_DAYS,
    AmazonConfig,
    AmazonTransactionRetriever,
    locate_amazon_transaction_by_amount,
)
from ynamazon.exceptions import YnabSetupError
from ynamazon.gift_card import maybe_create_gift_card_transaction, setup_gift_card_state
from ynamazon.settings import settings
from ynamazon.ynab_memo import process_memo
from ynamazon.ynab_transactions import default_configuration as ynab_configuration
from ynamazon.ynab_transactions import (
    TempYnabTransactions,
    build_transaction_memo,
    create_ynab_transaction,
    get_processed_payee,
    get_ynab_transactions,
    update_ynab_transaction,
)

try:
    from ynamazon.ynab_memo import process_memo
except ImportError:
    pass

if TYPE_CHECKING:
    from ynab.configuration import Configuration


# TODO: reduce complexity of this function
def process_transactions(  # noqa: C901
    amazon_config: AmazonConfig | None = None,
    ynab_config: "Configuration | None" = None,
    budget_id: str | None = None,
    force_refresh_amazon: bool = False,
) -> None:
    """Match YNAB transactions to Amazon Transactions and optionally update YNAB Memos."""
    amazon_config = amazon_config or AmazonConfig()
    ynab_config = ynab_config or ynab_configuration
    budget_id = budget_id or settings.ynab_budget_id.get_secret_value()

    console = Console()

    ynab_trans: TempYnabTransactions | None = None
    try:
        ynab_trans, amazon_with_memo_payee = get_ynab_transactions(
            configuration=ynab_config, budget_id=budget_id
        )
    except YnabSetupError as e:
        console.print(f"[yellow]**** YNAB setup issue: {e}. Skipping YNAB matching.[/]")
        amazon_with_memo_payee = get_processed_payee(
            configuration=ynab_config, budget_id=budget_id
        )

    console.print("[cyan]Starting search for Amazon transactions...[/]")
    amazon_trans_all = AmazonTransactionRetriever(
        amazon_config=amazon_config, force_refresh_amazon=force_refresh_amazon
    ).get_amazon_transactions()
    amazon_trans = list(amazon_trans_all)

    console.print(f"[green]{len(amazon_trans)} Amazon transactions retrieved successfully.[/]")

    gc_state = setup_gift_card_state(console, ynab_config, budget_id)

    if ynab_trans is not None and amazon_with_memo_payee is not None:
        console.print("[cyan]Starting to look for matching transactions...[/]")
    for ynab_tran in (ynab_trans or []):
        console.print(
            f"[cyan]Looking for an Amazon Transaction that matches this YNAB transaction:[/] {ynab_tran.var_date} ${ynab_tran.amount / -1000:.2f}"
        )
        # because YNAB uses "milliunits" for amounts, we need to convert to dollars
        logger.debug(f"YNAB transaction amount [dollars]: {ynab_tran.amount_decimal}")
        amazon_tran_index = locate_amazon_transaction_by_amount(
            amazon_trans=amazon_trans,
            amount=ynab_tran.amount_decimal,
            transaction_date=ynab_tran.var_date,
        )
        if amazon_tran_index is None:
            console.print("[bold yellow]**** Could not find a matching Amazon Transaction![/]")
            continue

        amazon_tran = amazon_trans[amazon_tran_index]
        console.print(
            f"[green]Matching Amazon Transaction:[/] {amazon_tran.completed_date} ${amazon_tran.transaction_total:.2f}"
        )

        memo = build_transaction_memo(amazon_tran)

        console.print("[bold u green]Memo:[/]")
        console.print(str(memo))

        # Only use the AI processing if OpenAI is installed
        if "process_memo" in globals():
            memo = process_memo(str(memo))

        console.print("[bold u green]Processed Memo:[/]")
        console.print(memo)

        date_diff_days = abs((amazon_tran.completed_date - ynab_tran.var_date).days)
        if date_diff_days > DEFAULT_DATE_MATCH_TOLERANCE_DAYS:
            console.print(
                f"[yellow]**** The dates don't match! YNAB: {ynab_tran.var_date} Amazon: {amazon_tran.completed_date} "
                f"(off by {date_diff_days} days)[/]"
            )
            continue_match = Confirm.ask(
                "[bold red]Continue matching this transaction anyway?[/]",
                console=console,
            )
            if not continue_match:
                console.print("[yellow]Skipping this transaction...[/]")
                continue
        elif date_diff_days:
            console.print(
                f"[cyan]Dates differ by {date_diff_days} day(s) "
                f"(YNAB: {ynab_tran.var_date}, Amazon: {amazon_tran.completed_date}); treating as a match.[/]"
            )

        _ = amazon_trans.pop(amazon_tran_index)

        console.print("[green]Updating YNAB transaction memo...[/]")
        update_ynab_transaction(
            transaction=ynab_tran,
            memo=memo,
            payee_id=amazon_with_memo_payee.id,
        )
        console.print("[bold green]YNAB transaction updated.[/]\n\n")

    if gc_state is not None and amazon_with_memo_payee is not None:
        console.print("[cyan]Scanning Amazon transactions for gift card payments...[/]")
        for i, amazon_tran in enumerate(amazon_trans_all):
            maybe_create_gift_card_transaction(
                amazon_tran=amazon_tran,
                gc_state=gc_state,
                create_transaction=lambda amount, var_date, order_number, memo, _pid=amazon_with_memo_payee.id: create_ynab_transaction(
                    account_id=gc_state.account_id,
                    amount_decimal=amount,
                    var_date=var_date,
                    payee_id=_pid,
                    memo=memo,
                    configuration=ynab_config,
                    budget_id=budget_id,
                ),
                console=console,
            )


if __name__ == "__main__":
    process_transactions()
