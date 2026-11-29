import secrets
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from investments.models import Investment
from wallet.models import PlatformConfiguration, Wallet

from .models import Transaction


@transaction.atomic
def create_manual_locked_deposit(*, user, amount, admin_user, description=""):
    """Record an admin-verified deposit and make it available for copy signals."""
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    config = PlatformConfiguration.current()
    if amount < config.minimum_deposit:
        raise ValueError(f"Manual deposits must be at least ${config.minimum_deposit:.2f}.")

    wallet = Wallet.objects.select_for_update().get(user=user)
    before = wallet.locked_balance
    wallet.locked_balance += amount
    wallet.total_deposited += amount
    wallet.save(update_fields=["locked_balance", "total_deposited", "updated_at"])

    now = timezone.now()
    from referrals.services import referral_lock_days
    lock_days = referral_lock_days(user=user, base_days=config.principal_lock_days)
    investment = Investment.objects.create(
        user=user,
        principal=amount,
        current_value=amount,
        daily_rate=Decimal("0.0100"),
        duration_days=lock_days,
        end_date=now + timedelta(days=lock_days),
        status=Investment.Status.ACTIVE,
    )
    reference = f"ADMIN-DEPOSIT-{secrets.token_urlsafe(10).upper()}"
    ledger_entry = Transaction.objects.create(
        user=user,
        transaction_type=Transaction.TransactionType.DEPOSIT,
        amount=amount,
        balance_before=before,
        balance_after=wallet.locked_balance,
        reference=reference,
        description=description or f"Manual deposit verified by {admin_user.get_username()}; principal locked for copy signals.",
        status=Transaction.Status.COMPLETED,
        completed_at=now,
    )
    from referrals.services import grant_activation_rewards
    grant_activation_rewards(
        user=user,
        amount=amount,
        reference_prefix=reference,
        description=f"Referral gift for activated ${amount:.2f} trade balance.",
        investment=investment,
    )
    from accounts.notifications import send_deposit_success_email
    # Admin deposits do not create CryptoDeposit records; use a small compatible payload.
    class DepositNotification:
        pass
    deposit = DepositNotification()
    deposit.user, deposit.amount, deposit.asset, deposit.network = user, amount, config.deposit_asset, config.deposit_network
    deposit.transaction_hash, deposit.approved_at, deposit.credited_at, deposit.confirmed_at = None, now, None, None
    transaction.on_commit(lambda: send_deposit_success_email(deposit, reference=reference))
    return ledger_entry


@transaction.atomic
def create_admin_transaction(*, user, amount, transaction_type, admin_user, description=""):
    """Create an admin-posted transaction and apply its wallet effect atomically."""
    try:
        amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    except Exception as error:
        raise ValueError("Enter a valid transaction amount.") from error
    if amount <= 0:
        raise ValueError("Transaction amount must be greater than zero.")
    if transaction_type not in Transaction.TransactionType.values:
        raise ValueError("Choose a valid transaction type.")
    if transaction_type == Transaction.TransactionType.DEPOSIT:
        return create_manual_locked_deposit(user=user, amount=amount, admin_user=admin_user, description=description)
    if transaction_type == Transaction.TransactionType.TRANSFER:
        raise ValueError("Transfers require a recipient and cannot be created from this form.")

    if transaction_type == Transaction.TransactionType.INVESTMENT and amount < Decimal("500.00"):
        raise ValueError("Investments must be at least $500.00.")

    wallet = Wallet.objects.select_for_update().get(user=user)
    before = wallet.available_balance
    debit_types = {Transaction.TransactionType.WITHDRAWAL, Transaction.TransactionType.LOSS, Transaction.TransactionType.INVESTMENT}
    if transaction_type in debit_types and amount > wallet.available_balance:
        raise ValueError("The user's withdrawable balance is too low for this transaction.")

    now = timezone.now()
    if transaction_type in debit_types:
        wallet.available_balance -= amount
    else:
        wallet.available_balance += amount
    update_fields = ["available_balance", "updated_at"]
    if transaction_type == Transaction.TransactionType.INVESTMENT:
        wallet.locked_balance += amount
        update_fields.append("locked_balance")
        from referrals.services import referral_lock_days
        lock_days = referral_lock_days(user=user, base_days=35)
        Investment.objects.create(
            user=user, principal=amount, current_value=amount,
            daily_rate=Decimal("0.0100"), duration_days=lock_days,
            end_date=now + timedelta(days=lock_days), status=Investment.Status.ACTIVE,
        )
    elif transaction_type == Transaction.TransactionType.WITHDRAWAL:
        wallet.total_withdrawn += amount
        update_fields.append("total_withdrawn")
    elif transaction_type == Transaction.TransactionType.PROFIT:
        wallet.total_profit += amount
        update_fields.append("total_profit")
    wallet.save(update_fields=update_fields)

    return Transaction.objects.create(
        user=user,
        transaction_type=transaction_type,
        amount=amount,
        balance_before=before,
        balance_after=wallet.available_balance,
        reference=f"ADMIN-{transaction_type}-{secrets.token_urlsafe(10).upper()}",
        description=description or f"{Transaction.TransactionType(transaction_type).label} recorded by {admin_user.get_username()}.",
        status=Transaction.Status.COMPLETED,
        completed_at=now,
    )
