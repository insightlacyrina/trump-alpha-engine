from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from .broker import BrokerUnavailable
from .types import ACTIVE_STATUSES, ZERO


class PaperAccountBinding:
    """Associate exactly one entry book with an observed Alpaca Paper account."""

    def __init__(self, broker, ledger, journal, account_ids: set[str], entry_book: str, *, allow_entries: bool):
        self.broker = broker
        self.ledger = ledger
        self.journal = journal
        self.account_ids = account_ids
        self.entry_book = entry_book
        self.allow_entries = allow_entries
        self.verified = False
        self._drain_check = None

    def accounts(self):
        return [account for account in self.ledger.accounts() if account.account_id in self.account_ids]

    def inventory(self):
        values = defaultdict(lambda: ZERO)
        for account in self.accounts():
            for position in self.ledger.positions(account.account_id):
                values[position.symbol] += position.quantity
        return {symbol: quantity for symbol, quantity in values.items() if quantity}

    def working(self):
        return [order for account in self.accounts()
                for order in self.ledger.orders(account.account_id, ACTIVE_STATUSES)
                if order.broker_order_id or order.broker_intent]

    def legacy_exposure(self) -> bool:
        return any(self.ledger.positions(account.account_id) or self.ledger.orders(account.account_id, ACTIVE_STATUSES)
                   for account in self.accounts() if account.account_id != self.entry_book)

    async def ensure(self) -> None:
        if self.verified:
            return
        observed = await self.broker.account_identity()
        stored = self.journal.get("paper_broker_binding")
        if stored is not None:
            if stored != {"fingerprint": observed, "book": self.entry_book}:
                raise BrokerUnavailable("alpaca_paper_account_binding_mismatch")
        else:
            remote, active_clients = await self.broker.snapshot_inventory()
            sent = [order for account in self.accounts() for order in self.ledger.orders(account.account_id)
                    if order.broker_order_id or order.broker_intent]
            known_clients = {order.external_client_id for order in sent}
            if active_clients - known_clients:
                raise BrokerUnavailable("alpaca_paper_untracked_open_orders")
            if sent:
                proven = False
                for order in reversed(sent):
                    if await self.broker.reconcile(order) is not None:
                        proven = True
                        break
                if not proven:
                    raise BrokerUnavailable("alpaca_paper_legacy_order_identity_unverified")
            if (not sent and (remote or self.inventory())) or (not sent and active_clients):
                raise BrokerUnavailable("alpaca_paper_unbound_inventory")
            self.journal.set(paper_broker_binding={"fingerprint": observed, "book": self.entry_book})
        self.verified = True

    def entry_block(self, account_id: str) -> str | None:
        if not self.allow_entries:
            return "alpaca_paper_draining"
        if account_id != self.entry_book:
            return "alpaca_legacy_book_exit_only"
        if self.legacy_exposure():
            return "alpaca_legacy_books_not_flat"
        return None

    async def verify_submission(self, order) -> None:
        inventory = self.inventory()
        held = inventory.get(order.symbol, ZERO)
        if any(pending.symbol == order.symbol and pending.order_id != order.order_id for pending in self.working()):
            raise BrokerUnavailable("alpaca_paper_symbol_reconciliation_pending")
        if order.reduce_only:
            if held * order.remaining >= ZERO or abs(order.remaining) > abs(held):
                raise BrokerUnavailable("alpaca_paper_aggregate_reduce_conflict")
            await self.broker.verify_position(order.symbol, held)
            return
        positions, remote_clients = await self.broker.snapshot_inventory()
        if positions != inventory or remote_clients - {row.external_client_id for row in self.working()}:
            raise BrokerUnavailable("alpaca_paper_inventory_not_reconciled")

    async def drain_status(self, now) -> str:
        if self.working():
            self._drain_check = None
            return "alpaca_paper_draining"
        if self._drain_check is not None and now - self._drain_check[0] < timedelta(seconds=30):
            return self._drain_check[1]
        positions, open_clients = await self.broker.snapshot_inventory()
        if positions != self.inventory() or open_clients:
            raise BrokerUnavailable("alpaca_paper_inventory_not_reconciled")
        status = "alpaca_paper_exit_only" if positions else "alpaca_paper_drained"
        self._drain_check = now, status
        return status
