from decimal import Decimal
import secrets
from datetime import timedelta

from django.db import transaction

from investments.models import Investment
from memberships.models import Membership
from .models import Referral, ReferralProfile

TEAM_LEADER_MIN_ACTIVE_REFERRALS = 5
REFERRAL_LOCK_START_DAYS = 30
REFERRAL_LOCK_REDUCTION_DAYS = 2
MINIMUM_REFERRAL_LOCK_DAYS = 1


def new_referral_code():
    from accounts.models import User
    while True:
        code = secrets.token_urlsafe(6).upper()
        if not ReferralProfile.objects.filter(referral_code=code).exists() and not User.objects.filter(referral_code=code).exists():
            return code


def _lock_days_for_referral_count(referral_count, base_days):
    if referral_count < 1:
        return base_days
    discounted_days = REFERRAL_LOCK_START_DAYS - REFERRAL_LOCK_REDUCTION_DAYS * (referral_count - 1)
    return max(MINIMUM_REFERRAL_LOCK_DAYS, min(base_days, discounted_days))


def referral_lock_days(*, user, base_days):
    """Return the user's lock duration: 30 days for referral one, then -2 days each."""
    count = Referral.objects.filter(referrer=user, is_active=True).count()
    return _lock_days_for_referral_count(count, base_days)


def _shorten_active_investments_for_referrals(referrer):
    referral_count = Referral.objects.filter(referrer=referrer, is_active=True).count()
    if not referral_count:
        return
    for investment in Investment.objects.select_for_update().filter(
        user=referrer, status=Investment.Status.ACTIVE,
    ):
        new_duration = _lock_days_for_referral_count(referral_count, investment.duration_days)
        if new_duration >= investment.duration_days:
            continue
        new_end_date = investment.start_date + timedelta(days=new_duration)
        if investment.end_date:
            new_end_date = min(investment.end_date, new_end_date)
        investment.duration_days = new_duration
        investment.end_date = new_end_date
        investment.save(update_fields=["duration_days", "end_date", "updated_at"])


@transaction.atomic
def refresh_referrer_status(referrer):
    profile, _ = ReferralProfile.objects.select_for_update().get_or_create(user=referrer, defaults={"referral_code": new_referral_code()})
    direct_users = Referral.objects.filter(referrer=referrer, is_active=True).values("referred_user")
    active_users = Investment.objects.filter(user_id__in=direct_users, status=Investment.Status.ACTIVE).values("user").distinct()
    profile.total_referrals = Referral.objects.filter(referrer=referrer).count()
    profile.active_referrals = active_users.count()
    profile.team_volume = sum((investment.principal for investment in Investment.objects.filter(user_id__in=active_users, status=Investment.Status.ACTIVE)), Decimal("0.00"))
    profile.save(update_fields=["total_referrals", "active_referrals", "team_volume", "updated_at"])
    membership, _ = Membership.objects.select_for_update().get_or_create(user=referrer)
    if profile.active_referrals >= TEAM_LEADER_MIN_ACTIVE_REFERRALS:
        membership.membership_type, membership.daily_sessions, membership.earning_rate = Membership.MembershipType.TEAM_LEADER, 3, Decimal("0.0300")
    else:
        membership.membership_type, membership.daily_sessions, membership.earning_rate = Membership.MembershipType.REGULAR, 2, Decimal("0.0200")
    membership.save(update_fields=["membership_type", "daily_sessions", "earning_rate", "updated_at"])
    return profile, membership


@transaction.atomic
def create_referral(*, referred_user, referral_code):
    profile = ReferralProfile.objects.select_for_update().filter(referral_code=referral_code.strip().upper()).select_related("user").first()
    if not profile:
        raise ValueError("That referral code is not valid.")
    if profile.user_id == referred_user.id:
        raise ValueError("You cannot use your own referral code.")
    referral, created = Referral.objects.get_or_create(referrer=profile.user, referred_user=referred_user)
    if not created:
        raise ValueError("This account already has a referral relationship.")
    _shorten_active_investments_for_referrals(profile.user)
    refresh_referrer_status(profile.user)
    return referral


def _reward_for(amount, recipient):
    tiers = ((Decimal("500"), Decimal("1000"), Decimal("20") if recipient == "user" else Decimal("40")),
        (Decimal("1000"), Decimal("2000"), Decimal("50") if recipient == "user" else Decimal("70")),
        (Decimal("2000"), Decimal("3000"), Decimal("100") if recipient == "user" else Decimal("150")),
        (Decimal("3000"), Decimal("5000"), Decimal("180") if recipient == "user" else Decimal("270")))
    for low, high, reward in tiers:
        if low <= amount < high:
            return reward
    if amount >= Decimal("10000"):
        return (amount * (Decimal("0.06") if recipient == "user" else Decimal("0.12"))).quantize(Decimal("0.01"))
    if amount >= Decimal("5000"):
        return (amount * (Decimal("0.04") if recipient == "user" else Decimal("0.08"))).quantize(Decimal("0.01"))
    return Decimal("0.00")


@transaction.atomic
def grant_deposit_rewards(*, deposit, investment):
    """Give the depositor a locked bonus and the referrer a withdrawable reward."""
    from transactions.models import Transaction
    from wallet.models import Wallet

    deposit_amount = getattr(deposit, "amount", None)
    if deposit_amount is None:
        deposit_amount = getattr(deposit, "amount_usdt", None)
    if not deposit_amount:
        return
    referral = Referral.objects.select_related("referrer", "referred_user").filter(
        referred_user=deposit.user, is_active=True,
    ).first()
    recipients = [(deposit.user, "user")]
    if referral:
        recipients.append((referral.referrer, "referrer"))
    for recipient, kind in recipients:
        provider = "MPESA-" if hasattr(deposit, "checkout_request_id") else ""
        reference = f"REFERRAL-{provider}DEPOSIT-{deposit.id}-{kind}"
        if Transaction.objects.filter(reference=reference).exists():
            continue
        reward = _reward_for(deposit_amount, kind)
        if not reward:
            continue
        wallet = Wallet.objects.select_for_update().get(user=recipient)
        if kind == "user":
            before = wallet.locked_balance
            wallet.locked_balance += reward
            wallet.save(update_fields=["locked_balance", "updated_at"])
            investment = Investment.objects.select_for_update().get(pk=investment.pk)
            investment.principal += reward
            investment.current_value += reward
            investment.save(update_fields=["principal", "current_value", "updated_at"])
            transaction_type = Transaction.TransactionType.BONUS
            balance_after = wallet.locked_balance
            description = f"${reward:.2f} deposit bonus added to locked trade balance for deposit {deposit.id}"
        else:
            before = wallet.available_balance
            wallet.available_balance += reward
            wallet.save(update_fields=["available_balance", "updated_at"])
            transaction_type = Transaction.TransactionType.REFERRAL
            balance_after = wallet.available_balance
            description = f"${reward:.2f} referral reward credited to available balance for deposit {deposit.id}"
        if kind == "referrer":
            profile, _ = ReferralProfile.objects.select_for_update().get_or_create(user=recipient, defaults={"referral_code": new_referral_code()})
            profile.referral_earnings += reward
            profile.save(update_fields=["referral_earnings", "updated_at"])
        Transaction.objects.create(user=recipient, transaction_type=transaction_type, amount=reward,
            balance_before=before, balance_after=balance_after, reference=reference,
            description=description, status=Transaction.Status.COMPLETED)


@transaction.atomic
def grant_activation_rewards(*, user, amount, reference_prefix, description, investment):
    """Credit the CLOUDD 1 referral gifts for any qualifying activated trade balance."""
    from transactions.models import Transaction
    from wallet.models import Wallet

    referral = Referral.objects.select_related("referrer", "referred_user").filter(
        referred_user=user, is_active=True,
    ).first()
    recipients = [(user, "user")]
    if referral:
        recipients.append((referral.referrer, "referrer"))

    for recipient, kind in recipients:
        reference = f"{reference_prefix}-{kind}"
        if Transaction.objects.filter(reference=reference).exists():
            continue
        reward = _reward_for(amount, kind)
        if not reward:
            continue
        wallet = Wallet.objects.select_for_update().get(user=recipient)
        if kind == "user":
            before = wallet.locked_balance
            wallet.locked_balance += reward
            wallet.save(update_fields=["locked_balance", "updated_at"])
            investment = Investment.objects.select_for_update().get(pk=investment.pk)
            investment.principal += reward
            investment.current_value += reward
            investment.save(update_fields=["principal", "current_value", "updated_at"])
            transaction_type = Transaction.TransactionType.BONUS
            balance_after = wallet.locked_balance
            reward_description = f"${reward:.2f} deposit bonus added to locked trade balance"
        else:
            before = wallet.available_balance
            wallet.available_balance += reward
            wallet.save(update_fields=["available_balance", "updated_at"])
            transaction_type = Transaction.TransactionType.REFERRAL
            balance_after = wallet.available_balance
            reward_description = f"${reward:.2f} referral reward credited to available balance"
        if kind == "referrer":
            profile, _ = ReferralProfile.objects.select_for_update().get_or_create(user=recipient, defaults={"referral_code": new_referral_code()})
            profile.referral_earnings += reward
            profile.save(update_fields=["referral_earnings", "updated_at"])
        Transaction.objects.create(
            user=recipient, transaction_type=transaction_type,
            amount=reward, balance_before=before, balance_after=balance_after,
            reference=reference, description=f"{description} {reward_description}", status=Transaction.Status.COMPLETED,
        )
    if referral:
        refresh_referrer_status(referral.referrer)
