"""Transfers between the user's own accounts.

`recalculate_transfers` decides from all transactions of a user, in this order:

1. The user decided: always wins.
2. The IBAN of the other side belongs to an own account: transfer.
3. The payee is confirmed as an own name: transfer.
4. Same amount, opposite sign, two own accounts, at most 3 days apart: only a
   suggestion.
5. Anything else is a normal transaction.

It always starts from scratch, so it can be repeated after every change and does
not depend on the order in which statements arrive. Everything here must run
inside a transaction that holds `lock_user`.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from .categories import normalize_name
from .models import Account, BankStatement, OwnName, Transaction

MAX_DISTANCE = timedelta(days=3)
NEVER_SUGGESTED = {'CARD_PAYMENT', 'ATM_WITHDRAWAL', 'FEE_CHARGE'}

USER, ACCOUNT_NUMBER, CONFIRMED_NAME = 'user', 'account_number', 'confirmed_name'


class AlreadyMatched(Exception):
    """The user has already connected the transaction with a different one."""


@dataclass(eq=False)
class Row:
    id: int
    statement_id: int
    account_id: int | None
    date: date
    amount: Decimal
    transaction_type: str
    stored: tuple  # The same values as `result`, as they are in the database.
    # The own account named by the printed IBAN of the other side.
    target: int | None
    foreign: bool  # The printed IBAN belongs to nobody the user is known to be.
    own: bool = False
    source: str | None = None
    match: int | None = None
    confirmed: bool = False

    @property
    def rejected(self):
        return self.source == USER and not self.own

    @property
    def result(self):
        return self.own, self.source, self.match, self.confirmed


def recalculate_transfers(user_id):
    rows = _load_rows(user_id)
    pairs = [pair for pair in _opposite_pairs(rows.values()) if _may_belong_together(*pair)]
    _connect_certain_pairs(pairs)
    _connect_named_accounts(pairs)
    suggestions = {
        (first.id, second.id)
        for first, second in pairs
        if first.match is None
        and second.match is None
        and not {first.transaction_type, second.transaction_type} & NEVER_SUGGESTED
    }
    changed = _save_rows(rows) | _save_suggestions(user_id, suggestions)
    if changed:
        BankStatement.objects.filter(transactions__in=changed).update()


def _load_rows(user_id):
    accounts = dict(
        Account.objects.filter(user=user_id, number_hash__isnull=False).values_list('number_hash', 'id')
    )
    own_names = set(OwnName.objects.filter(user=user_id).values_list('name_key', flat=True))
    rows = {}
    for item in Transaction.objects.filter(statement__user=user_id).order_by('date', 'id').values(
        'id', 'statement_id', 'statement__account_id', 'date', 'amount', 'transaction_type', 'payee_payer',
        'counterparty_hash', 'own_transfer', 'own_transfer_source', 'matched_transaction_id',
        'match_confirmed',
    ):
        number = item['counterparty_hash']
        target = accounts.get(number)
        if target is not None and target == item['statement__account_id']:
            target = None  # The AI took the number of the statement itself.
        row = Row(
            id=item['id'],
            statement_id=item['statement_id'],
            account_id=item['statement__account_id'],
            date=item['date'],
            amount=item['amount'],
            transaction_type=item['transaction_type'],
            stored=(
                item['own_transfer'], item['own_transfer_source'], item['matched_transaction_id'],
                item['match_confirmed'],
            ),
            target=target,
            foreign=number is not None and number not in accounts,
        )
        if item['own_transfer_source'] == USER:
            row.own, row.source = item['own_transfer'], USER
        elif target is not None:
            row.own, row.source = True, ACCOUNT_NUMBER
        elif normalize_name(item['payee_payer']) in own_names:
            row.own, row.source = True, CONFIRMED_NAME
        rows[row.id] = row

    for row in rows.values():
        partner = rows.get(row.stored[2])
        if partner is not None and row.stored[3] and partner.stored[3]:
            row.match, row.confirmed = partner.id, True
    return rows


def _opposite_pairs(rows):
    """Pairs with the same amount, opposite sign and close dates."""
    by_amount = defaultdict(lambda: ([], []))
    for row in rows:  # Ordered by date.
        if row.amount:
            by_amount[abs(row.amount)][row.amount > 0].append(row)
    for outgoing, incoming in by_amount.values():
        # Day numbers, because a date cannot go beyond the years 1 and 9999.
        days = [row.date.toordinal() for row in incoming]
        for row in outgoing:
            start = bisect_left(days, row.date.toordinal() - MAX_DISTANCE.days)
            end = bisect_right(days, row.date.toordinal() + MAX_DISTANCE.days)
            for other in incoming[start:end]:
                yield row, other


def _may_belong_together(first, second):
    return (
        first.match is None
        and second.match is None
        and not first.rejected
        and not second.rejected
        and first.account_id is not None
        and second.account_id is not None
        and first.account_id != second.account_id
        and first.target in (None, second.account_id)
        and second.target in (None, first.account_id)
    )


def _connect(first, second):
    first.match, second.match = second.id, first.id
    for row in (first, second):
        if not row.own:
            row.own, row.source = True, ACCOUNT_NUMBER


def _distance(pair):
    first, second = pair
    return abs(first.date - second.date), first.id, second.id


def _connect_certain_pairs(pairs):
    """Both sides are already known to be transfers. Printed numbers first."""
    certain = [pair for pair in pairs if pair[0].own and pair[1].own]
    certain.sort(key=lambda pair: (pair[0].target is None and pair[1].target is None, *_distance(pair)))
    for first, second in certain:
        if first.match is None and second.match is None:
            _connect(first, second)


def _connect_named_accounts(pairs):
    """One side names the account of the other, which shows no number itself.

    With more candidates than transfers to that account, some of them must be
    something else. Then nothing is connected and they stay suggestions.
    """
    candidates, sources = defaultdict(list), defaultdict(dict)
    for pair in pairs:
        for source, other in (pair, pair[::-1]):
            if source.match is not None or other.match is not None or source.target is None:
                continue
            if other.own or other.foreign or other.transaction_type in NEVER_SUGGESTED:
                continue
            candidates[source.id].append((source, other))
            sources[source.account_id, source.target, source.amount][source.id] = source

    for group in sources.values():
        for source in group.values():
            open_pairs = [pair for pair in candidates[source.id] if pair[1].match is None]
            rivals = [
                row
                for row in group.values()
                if row.match is None and abs(row.date - source.date) <= MAX_DISTANCE
            ]
            if open_pairs and len(open_pairs) <= len(rivals):
                _connect(*min(open_pairs, key=_distance))


def _save_rows(rows):
    changed = [row for row in rows.values() if row.result != row.stored]
    ids = {row.id for row in changed}
    # First free every partner, or a swap would violate the unique constraint.
    Transaction.objects.filter(pk__in=ids, matched_transaction__isnull=False).update(matched_transaction=None)
    Transaction.objects.bulk_update(
        [
            Transaction(
                id=row.id, own_transfer=row.own, own_transfer_source=row.source,
                matched_transaction_id=row.match, match_confirmed=row.confirmed,
            )
            for row in changed
        ],
        ['own_transfer', 'own_transfer_source', 'matched_transaction', 'match_confirmed'],
        batch_size=500,
    )
    return ids


def _save_suggestions(user_id, pairs):
    link = Transaction.suggested_matches.through
    wanted = pairs | {(second, first) for first, second in pairs}
    stored = {
        (first, second): pk
        for pk, first, second in link.objects.filter(from_transaction__statement__user=user_id).values_list(
            'pk', 'from_transaction_id', 'to_transaction_id'
        )
    }
    obsolete = stored.keys() - wanted
    missing = wanted - stored.keys()
    link.objects.filter(pk__in=[stored[pair] for pair in obsolete]).delete()
    link.objects.bulk_create(
        [link(from_transaction_id=first, to_transaction_id=second) for first, second in missing],
        batch_size=500,
    )
    return {first for first, _ in obsolete | missing}


def _is_confirmed(transaction):
    return transaction.matched_transaction_id is not None and transaction.match_confirmed


def _save_decision(transaction, own_transfer, match=None):
    """`own_transfer=None` returns the transaction to the automatic rules."""
    transaction.own_transfer = bool(own_transfer)
    transaction.own_transfer_source = None if own_transfer is None else USER
    transaction.matched_transaction = match
    transaction.match_confirmed = match is not None
    transaction.save(
        update_fields=['own_transfer', 'own_transfer_source', 'matched_transaction', 'match_confirmed']
    )


def _release(transaction):
    """Undo a pair. A partner that was only confirmed as part of it follows the
    automatic rules again."""
    partner = transaction.matched_transaction
    if partner is None:
        return
    if _is_confirmed(transaction):
        _save_decision(partner, None)
    else:
        partner.matched_transaction = None
        partner.save(update_fields=['matched_transaction'])
    BankStatement.objects.filter(pk=partner.statement_id).update()
    transaction.matched_transaction = None
    transaction.save(update_fields=['matched_transaction'])


def connect(transaction, partner):
    """The user says that these two are both sides of one transfer."""
    if transaction.matched_transaction_id != partner.pk:
        if _is_confirmed(partner):
            raise AlreadyMatched
        _release(transaction)
        _release(partner)
    _save_decision(transaction, True)
    _save_decision(partner, True, match=transaction)
    _save_decision(transaction, True, match=partner)


def decide(transaction, own_transfer, keep_match=False):
    """The user says whether this is a transfer, or None for the automatic."""
    if own_transfer and keep_match and _is_confirmed(transaction):
        return
    _release(transaction)
    _save_decision(transaction, own_transfer)


def statements_connected_to(statements):
    """Other statements whose transactions are matched with or suggested for
    these. They change when these are deleted or read again."""
    others = BankStatement.objects.exclude(pk__in=statements.values('pk'))
    ids = set()
    for relation in ('matched_transaction', 'suggested_matches'):
        ids.update(
            others.filter(**{f'transactions__{relation}__statement__in': statements.values('pk')})
            .values_list('pk', flat=True)
        )
    return ids


def delete_statements(user_id, statements):
    """Delete statements of one user. Returns how many."""
    connected = statements_connected_to(statements)
    _, per_model = statements.delete()
    BankStatement.objects.filter(pk__in=connected).update()
    recalculate_transfers(user_id)
    return per_model.get(BankStatement._meta.label, 0)
