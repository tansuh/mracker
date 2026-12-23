from uuid import uuid4

import pytest
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.orm import sessionmaker

from app.models import Account, IdempotencyKey, LedgerEntry, Transaction, WebhookEvent
from app.schemas import EntryInput
from app.services import idempotency
from app.services.idempotency import create_transaction_idempotent
from app.services.ledger import post_transaction


@pytest.fixture
def session(engine):
    # These tests need real commits and rollbacks, so they can't use the
    # rollback-per-test `db` fixture. Clean up explicitly, children first.
    s = sessionmaker(bind=engine, future=True)()
    yield s
    s.rollback()
    for model in (WebhookEvent, LedgerEntry, IdempotencyKey, Transaction, Account):
        s.query(model).delete()
    s.commit()
    s.close()


@pytest.fixture
def account_ids(session):
    customer = Account(name="Customer", type="customer_balance", currency="GBP")
    cash = Account(name="Cash", type="platform_cash", currency="GBP")
    session.add_all([customer, cash])
    session.commit()
    return customer.id, cash.id


def _entries(account_ids, amount):
    customer_id, cash_id = account_ids
    return [
        EntryInput(account_id=customer_id, amount=-amount, currency="GBP"),
        EntryInput(account_id=cash_id, amount=amount, currency="GBP"),
    ]


def test_database_error_releases_the_key_so_a_retry_succeeds(session, account_ids):
    key = str(uuid4())

    # Balanced, so it passes validation, but too large for BIGINT.
    with pytest.raises(DataError):
        create_transaction_idempotent(session, key, _entries(account_ids, 2**63 + 1), "payment")

    assert session.get(IdempotencyKey, key) is None

    txn = create_transaction_idempotent(session, key, _entries(account_ids, 500), "payment")
    assert session.get(IdempotencyKey, key).transaction_id == txn.id


def test_lost_connection_keeps_the_key_because_the_payment_may_have_committed(
    session, account_ids, monkeypatch
):
    key = str(uuid4())

    def commit_then_disconnect(*args, **kwargs):
        post_transaction(*args, **kwargs)
        raise OperationalError(
            "COMMIT", {}, Exception("connection lost"), connection_invalidated=True
        )

    monkeypatch.setattr(idempotency, "post_transaction", commit_then_disconnect)

    with pytest.raises(OperationalError):
        create_transaction_idempotent(session, key, _entries(account_ids, 500), "payment")

    assert session.get(IdempotencyKey, key).status == "processing"
    assert session.query(Transaction).count() == 1
