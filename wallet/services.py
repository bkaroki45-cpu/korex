import os
import secrets
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from accounts.notifications import send_deposit_success_email, send_withdrawal_success_email
from transactions.models import Transaction
from .models import CryptoDeposit, DepositAddress, MpesaDeposit, OnRampOrder, PlatformConfiguration, Wallet, WithdrawalRequest

CRYPTO_PROVIDER_MODE = os.getenv("CRYPTO_PROVIDER_MODE", "mock").lower()
CRYPTO_PROVIDER_NAME = os.getenv("CRYPTO_PROVIDER_NAME", "unconfigured")
MINIMUM_USDT_DEPOSIT = Decimal(os.getenv("MINIMUM_USDT_DEPOSIT", "10"))


class MockCustodyProvider:
    """Development-only provider. It deliberately never verifies or credits real funds."""
    name = "mock"

    def create_address(self, user, asset, network):
        return f"MOCK-{network}-{user.pk}-{secrets.token_urlsafe(12).upper()}"

    def verify_transaction(self, deposit):
        return {"status": CryptoDeposit.Status.PENDING, "note": "Mock mode cannot verify or credit a blockchain transaction."}


def custody_provider():
    # Replace this branch with a signed-webhook/custody SDK adapter when selected.
    return MockCustodyProvider()


@transaction.atomic
def get_deposit_address(user, asset="USDT", network="TRC20"):
    address = DepositAddress.objects.select_for_update().filter(user=user, asset=asset, network=network, is_active=True).first()
    if address:
        return address
    provider = custody_provider()
    return DepositAddress.objects.create(user=user, asset=asset, network=network, address=provider.create_address(user, asset, network), provider=provider.name)


@transaction.atomic
def submit_transaction_hash(*, user, transaction_hash):
    address = get_deposit_address(user)
    if CryptoDeposit.objects.filter(transaction_hash=transaction_hash).exists():
        raise ValueError("This transaction hash has already been submitted.")
    deposit = CryptoDeposit.objects.create(user=user, deposit_address=address, transaction_hash=transaction_hash)
    result = custody_provider().verify_transaction(deposit)
    deposit.status, deposit.verification_note = result["status"], result["note"]
    deposit.save(update_fields=["status", "verification_note", "updated_at"])
    return deposit


@transaction.atomic
def submit_manual_deposit(*, user, amount, transaction_hash, proof=None):
    config = PlatformConfiguration.current()
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amount < config.minimum_deposit:
        raise ValueError(f"Minimum deposit is ${config.minimum_deposit:.0f}.")
    if len(transaction_hash.strip()) < 20:
        raise ValueError("Enter a valid transaction ID.")
    if CryptoDeposit.objects.filter(transaction_hash=transaction_hash.strip()).exists():
        raise ValueError("This transaction ID has already been submitted.")
    # Retain the existing address record for compatibility; the configured receiving address is immutable on the deposit.
    address = get_deposit_address(user, config.deposit_asset, config.deposit_network)
    return CryptoDeposit.objects.create(user=user, deposit_address=address, asset=config.deposit_asset,
        network=config.deposit_network, amount=amount, transaction_hash=transaction_hash.strip(), proof=proof,
        receiving_address=config.deposit_address, status=CryptoDeposit.Status.PENDING)


@transaction.atomic
def approve_manual_deposit(*, deposit_id, admin_user):
    """The sole credit/activation path for a manually verified deposit."""
    deposit = CryptoDeposit.objects.select_for_update().select_related("user").get(pk=deposit_id)
    config = PlatformConfiguration.current()
    if deposit.status != CryptoDeposit.Status.PENDING:
        raise ValueError("This deposit was already processed.")
    if not deposit.amount or deposit.amount < config.minimum_deposit:
        raise ValueError("This deposit does not meet the qualifying minimum.")
    from investments.models import Investment
    from referrals.services import grant_deposit_rewards, referral_lock_days, refresh_referrer_status
    wallet = Wallet.objects.select_for_update().get(user=deposit.user)
    now = timezone.now()
    deposit.status, deposit.approved_by, deposit.approved_at, deposit.confirmed_at = CryptoDeposit.Status.COMPLETED, admin_user, now, now
    deposit.save(update_fields=["status", "approved_by", "approved_at", "confirmed_at", "updated_at"])
    wallet.locked_balance += deposit.amount
    wallet.total_deposited += deposit.amount
    wallet.save(update_fields=["locked_balance", "total_deposited", "updated_at"])
    lock_days = referral_lock_days(user=deposit.user, base_days=config.principal_lock_days)
    investment = Investment.objects.create(user=deposit.user, deposit=deposit, principal=deposit.amount, current_value=deposit.amount,
        daily_rate=Decimal("0.0100"), duration_days=lock_days, end_date=now + timedelta(days=lock_days), status=Investment.Status.ACTIVE)
    Transaction.objects.create(user=deposit.user, transaction_type=Transaction.TransactionType.DEPOSIT, amount=deposit.amount,
        balance_before=wallet.available_balance, balance_after=wallet.available_balance, reference=f"MANUAL-DEPOSIT-{deposit.id}",
        description=f"Approved {deposit.asset} {deposit.network} deposit; principal locked", status=Transaction.Status.COMPLETED, completed_at=now)
    grant_deposit_rewards(deposit=deposit, investment=investment)
    try:
        refresh_referrer_status(deposit.user.received_referral.referrer)
    except Exception:
        pass
    transaction.on_commit(lambda: send_deposit_success_email(deposit, reference=f"MANUAL-DEPOSIT-{deposit.id}"))
    return investment


@transaction.atomic
def complete_withdrawal(*, withdrawal_id, admin_user):
    withdrawal = WithdrawalRequest.objects.select_for_update().select_related("user").get(pk=withdrawal_id)
    now = timezone.now()
    ledger_entries = Transaction.objects.select_for_update().filter(
        user=withdrawal.user,
        transaction_type=Transaction.TransactionType.WITHDRAWAL,
        reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}",
    )
    if withdrawal.status == WithdrawalRequest.Status.REJECTED:
        raise ValueError("A rejected withdrawal cannot be completed.")

    # Retrying a completed request repairs a stale pending ledger entry without
    # counting the same withdrawal in the wallet total a second time.
    completed_now = withdrawal.status == WithdrawalRequest.Status.PENDING
    if completed_now:
        wallet = Wallet.objects.select_for_update().get(user=withdrawal.user)
        wallet.total_withdrawn += withdrawal.amount
        wallet.save(update_fields=["total_withdrawn", "updated_at"])
        withdrawal.status, withdrawal.completed_by, withdrawal.completed_at = WithdrawalRequest.Status.COMPLETED, admin_user, now
        withdrawal.save(update_fields=["status", "completed_by", "completed_at"])

    ledger_entries.update(
        status=Transaction.Status.COMPLETED,
        completed_at=now,
        description="Manually completed withdrawal",
    )
    if completed_now:
        transaction.on_commit(lambda: send_withdrawal_success_email(withdrawal))
    return withdrawal


@transaction.atomic
def reject_withdrawal(*, withdrawal_id):
    """Reject a pending request and return its full reserved amount once only."""
    withdrawal = WithdrawalRequest.objects.select_for_update().select_related("user").get(pk=withdrawal_id)
    if withdrawal.status == WithdrawalRequest.Status.COMPLETED:
        raise ValueError("A completed withdrawal cannot be rejected.")
    if withdrawal.status == WithdrawalRequest.Status.REJECTED:
        return withdrawal

    wallet = Wallet.objects.select_for_update().get(user=withdrawal.user)
    # `amount` is the gross amount reserved from the wallet. The transaction
    # fee is never charged when the administrator rejects the request.
    wallet.available_balance += withdrawal.amount
    wallet.save(update_fields=["available_balance", "updated_at"])
    withdrawal.status = WithdrawalRequest.Status.REJECTED
    withdrawal.save(update_fields=["status"])
    Transaction.objects.filter(reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}").update(
        status=Transaction.Status.REJECTED,
        description="Withdrawal request rejected; full reserved amount restored to wallet",
    )
    return withdrawal


@transaction.atomic
def credit_confirmed_deposit(deposit):
    """Provider webhook adapters call this only after network/token/address confirmation."""
    deposit = CryptoDeposit.objects.select_for_update().select_related("user").get(pk=deposit.pk)
    config = PlatformConfiguration.current()
    if deposit.status != CryptoDeposit.Status.CONFIRMED or deposit.credited_at or not deposit.amount or deposit.amount < config.minimum_deposit:
        return False
    wallet = Wallet.objects.select_for_update().get(user=deposit.user)
    amount = deposit.amount.quantize(Decimal("0.01"))
    before = wallet.locked_balance
    wallet.locked_balance += amount
    wallet.total_deposited += amount
    wallet.save(update_fields=["locked_balance", "total_deposited", "updated_at"])
    now = timezone.now()
    from investments.models import Investment
    from referrals.services import grant_deposit_rewards, referral_lock_days
    lock_days = referral_lock_days(user=deposit.user, base_days=config.principal_lock_days)
    investment = Investment.objects.create(user=deposit.user, deposit=deposit, principal=amount, current_value=amount,
        daily_rate=Decimal("0.0100"), duration_days=lock_days,
        end_date=now + timedelta(days=lock_days), status=Investment.Status.ACTIVE)
    Transaction.objects.create(user=deposit.user, transaction_type=Transaction.TransactionType.DEPOSIT, amount=amount, balance_before=before, balance_after=wallet.locked_balance, reference=f"CRYPTO-DEPOSIT-{deposit.id}", description=f"Confirmed {deposit.asset} {deposit.network} deposit; principal locked", status=Transaction.Status.COMPLETED, completed_at=now)
    grant_deposit_rewards(deposit=deposit, investment=investment)
    deposit.credited_at = timezone.now()
    deposit.save(update_fields=["credited_at", "updated_at"])
    transaction.on_commit(lambda: send_deposit_success_email(deposit, reference=f"CRYPTO-DEPOSIT-{deposit.id}"))
    return True


def create_onramp_order(user, amount_kes):
    return OnRampOrder.objects.create(user=user, provider=CRYPTO_PROVIDER_NAME if CRYPTO_PROVIDER_MODE != "mock" else "mock", amount_kes=amount_kes, provider_reference=f"ONRAMP-{secrets.token_urlsafe(12)}", status=OnRampOrder.Status.INITIATED)


@transaction.atomic
def record_provider_deposit(*, recipient_address, transaction_hash, amount, asset, network, status, provider_reference=None):
    """Entry point for a real provider webhook after its signature is verified.

    A future provider adapter must supply values obtained from the provider/blockchain,
    never values received directly from a browser form.
    """
    try:
        amount = Decimal(str(amount))
    except Exception as error:
        raise ValueError("Provider amount is invalid.") from error
    if status not in CryptoDeposit.Status.values:
        raise ValueError("Provider status is invalid.")
    address = DepositAddress.objects.select_for_update().select_related("user").filter(address=recipient_address, asset=asset, network=network, is_active=True).first()
    if not address:
        raise ValueError("Recipient address is not an active CLOUDD 1 deposit address.")
    deposit, created = CryptoDeposit.objects.select_for_update().get_or_create(
        transaction_hash=transaction_hash,
        defaults={"user": address.user, "deposit_address": address, "asset": asset, "network": network,
                  "amount": amount, "provider_reference": provider_reference, "status": status},
    )
    if not created:
        return deposit, False
    if amount < PlatformConfiguration.current().minimum_deposit:
        deposit.status, deposit.verification_note = CryptoDeposit.Status.REJECTED, "Deposit is below the minimum amount."
    elif status == CryptoDeposit.Status.CONFIRMED:
        deposit.confirmed_at = timezone.now()
    deposit.save()
    if deposit.status == CryptoDeposit.Status.CONFIRMED:
        credit_confirmed_deposit(deposit)
    return deposit, True

@transaction.atomic
def credit_confirmed_mpesa_deposit(deposit_id):
    """Credit a paid, amount-matched M-Pesa order once only."""
    deposit = MpesaDeposit.objects.select_for_update().select_related("user").get(pk=deposit_id)
    if deposit.status != MpesaDeposit.Status.PAID or deposit.credited_at or not deposit.amount_usdt:
        return False
    wallet = Wallet.objects.select_for_update().get(user=deposit.user)
    amount = deposit.amount_usdt.quantize(Decimal("0.01"))
    before = wallet.locked_balance
    wallet.locked_balance += amount
    wallet.total_deposited += amount
    wallet.save(update_fields=["locked_balance", "total_deposited", "updated_at"])
    now = timezone.now()
    from datetime import timedelta
    from investments.models import Investment
    config = PlatformConfiguration.current()
    from referrals.services import grant_deposit_rewards, referral_lock_days
    lock_days = referral_lock_days(user=deposit.user, base_days=config.principal_lock_days)
    investment = Investment.objects.create(user=deposit.user, principal=amount, current_value=amount,
        daily_rate=Decimal("0.0100"), duration_days=lock_days,
        end_date=now + timedelta(days=lock_days), status=Investment.Status.ACTIVE)
    Transaction.objects.create(
        user=deposit.user, transaction_type=Transaction.TransactionType.DEPOSIT,
        amount=amount, balance_before=before, balance_after=wallet.locked_balance,
        reference=f"MPESA-DEPOSIT-{deposit.id}",
        description=f"M-Pesa payment received at locked rate {deposit.rate_kes_per_usdt} KES/USDT; principal locked",
        status=Transaction.Status.COMPLETED, completed_at=now,
    )
    grant_deposit_rewards(deposit=deposit, investment=investment)
    deposit.credited_at = now
    deposit.save(update_fields=["credited_at", "updated_at"])
    return True


@transaction.atomic
def lock_legacy_deposit(*, deposit_kind, deposit_id):
    """Move an older credited crypto/M-Pesa deposit from available to locked once."""
    if deposit_kind == "crypto":
        deposit = CryptoDeposit.objects.select_for_update().select_related("user").filter(
            pk=deposit_id,
            status__in=[CryptoDeposit.Status.COMPLETED, CryptoDeposit.Status.CONFIRMED],
            credited_at__isnull=False,
        ).first()
        prefix = "CRYPTO-DEPOSIT-"
        marker = f"LEGACY-LOCK-CRYPTO-{deposit_id}"
        amount_value = deposit.amount if deposit else None
    elif deposit_kind == "mpesa":
        deposit = MpesaDeposit.objects.select_for_update().select_related("user").filter(
            pk=deposit_id, status=MpesaDeposit.Status.PAID, credited_at__isnull=False,
        ).first()
        prefix = "MPESA-DEPOSIT-"
        marker = f"LEGACY-LOCK-MPESA-{deposit_id}"
        amount_value = deposit.amount_usdt if deposit else None
    else:
        return "not_eligible"

    if not deposit or not amount_value:
        return "not_eligible"
    from investments.models import Investment
    already_moved = Transaction.objects.filter(reference=marker).exists()
    if already_moved:
        # A previous correction may have moved the principal before the bonus
        # policy was added. Backfill any missing depositor/referrer reward safely.
        if deposit_kind == "crypto":
            investment = Investment.objects.filter(deposit=deposit).first()
        else:
            correction = Transaction.objects.filter(reference=marker).first()
            if correction and correction.completed_at:
                investment = Investment.objects.filter(
                    user=deposit.user, principal=amount_value,
                    start_date__range=(correction.completed_at - timedelta(minutes=1), correction.completed_at + timedelta(minutes=1)),
                ).order_by("start_date").first()
            else:
                investment = None
        if investment:
            from referrals.services import grant_deposit_rewards
            grant_deposit_rewards(deposit=deposit, investment=investment)
        return "already_moved"
    source = Transaction.objects.filter(
        user=deposit.user,
        transaction_type=Transaction.TransactionType.DEPOSIT,
        reference=f"{prefix}{deposit_id}",
        status=Transaction.Status.COMPLETED,
    ).first()
    if not source:
        return "missing_ledger"
    if "principal locked" in source.description.lower():
        return "already_locked"

    amount = amount_value.quantize(Decimal("0.01"))
    if amount <= 0:
        return "not_eligible"
    wallet = Wallet.objects.select_for_update().get(user=deposit.user)
    if wallet.available_balance < amount:
        return "insufficient_available"
    if deposit_kind == "crypto" and Investment.objects.filter(deposit=deposit).exists():
        return "already_invested"

    before = wallet.available_balance
    wallet.available_balance -= amount
    wallet.locked_balance += amount
    wallet.save(update_fields=["available_balance", "locked_balance", "updated_at"])
    now = timezone.now()
    config = PlatformConfiguration.current()
    investment_fields = {
        "user": deposit.user,
        "principal": amount,
        "current_value": amount,
        "daily_rate": Decimal("0.0100"),
        "duration_days": config.principal_lock_days,
        "end_date": now + timedelta(days=config.principal_lock_days),
        "status": Investment.Status.ACTIVE,
    }
    from referrals.services import referral_lock_days
    investment_fields["duration_days"] = referral_lock_days(user=deposit.user, base_days=config.principal_lock_days)
    investment_fields["end_date"] = now + timedelta(days=investment_fields["duration_days"])
    if deposit_kind == "crypto":
        investment_fields["deposit"] = deposit
    investment = Investment.objects.create(**investment_fields)
    Transaction.objects.create(
        user=deposit.user,
        transaction_type=Transaction.TransactionType.INVESTMENT,
        amount=amount,
        balance_before=before,
        balance_after=wallet.available_balance,
        reference=marker,
        description=f"Correction: previously credited {deposit_kind.upper()} deposit moved from available to locked balance.",
        status=Transaction.Status.COMPLETED,
        completed_at=now,
    )
    from referrals.services import grant_deposit_rewards
    grant_deposit_rewards(deposit=deposit, investment=investment)
    return "moved"
