from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.timezone import timedelta

from .models import EarningSession, Investment, Signal, SignalParticipation
from .services import SIGNAL_WINDOW, create_scheduled_signals, eligible_signals_for_user, kenya_today, mark_missed_signals, membership_for_user, participate_in_signal, settle_due_trades
from accounts.kyc import is_kyc_verified

MINIMUM_INVESTMENT = Decimal("100.00")
PLAN_DETAILS = {name: {"name": name.title(), "minimum": MINIMUM_INVESTMENT, "daily_rate": Decimal("0.0100"), "duration_days": 35}
                for name in ("starter", "growth", "premium")}


@login_required
def investments(request):
    server_now = timezone.now()
    today = kenya_today()
    create_scheduled_signals(today)
    mark_missed_signals()
    settle_due_trades()
    user_investments = Investment.objects.filter(user=request.user).order_by("-start_date")
    signals = eligible_signals_for_user(request.user, today)
    active_investments = user_investments.filter(status=Investment.Status.ACTIVE, end_date__gt=timezone.now())
    participation_ids = set(SignalParticipation.objects.filter(user=request.user, signal__in=signals).values_list("signal_id", flat=True))
    active_signal_ids = set(EarningSession.objects.filter(user=request.user, signal__in=signals, status=EarningSession.Status.ACTIVE).values_list("signal_id", flat=True))
    traded_signal_ids = set(EarningSession.objects.filter(user=request.user, signal__in=signals, status__in=[EarningSession.Status.TRADED, EarningSession.Status.SETTLED]).values_list("signal_id", flat=True))
    missed_signal_ids = set(EarningSession.objects.filter(user=request.user, signal__in=signals, status=EarningSession.Status.MISSED).values_list("signal_id", flat=True))
    paid_ids = set(user_investments.filter(earning_sessions__session_date=today, earning_sessions__status="ACTIVE").values_list("id", flat=True))
    trade_history = request.user.earning_sessions.select_related("signal").order_by("-created_at")
    return render(request, "investments/investments.html", {
        "investments": user_investments, "signals": signals, "active_investments": active_investments,
        "participation_ids": participation_ids, "active_signal_ids": active_signal_ids, "traded_signal_ids": traded_signal_ids,
        "missed_signal_ids": missed_signal_ids, "paid_ids": paid_ids, "today": today,
        "is_team_leader": membership_for_user(request.user).membership_type == "TEAM_LEADER",
        "kyc_verified": is_kyc_verified(request.user),
        "trade_history": trade_history,
        "traded_count": trade_history.filter(status__in=[EarningSession.Status.TRADED, EarningSession.Status.SETTLED]).count(),
        "missed_count": trade_history.filter(status=EarningSession.Status.MISSED).count(),
        "server_now_epoch_ms": int(server_now.timestamp() * 1000),
        "signal_window_seconds": int(SIGNAL_WINDOW.total_seconds()),
    })


@login_required
def create_investment(request, plan):
    plan = plan.lower()
    if plan not in PLAN_DETAILS:
        messages.error(request, "Invalid investment plan.")
        return redirect("investments:investments")
    plan_details, wallet = PLAN_DETAILS[plan].copy(), request.user.wallet
    from referrals.services import referral_lock_days
    plan_details["duration_days"] = referral_lock_days(user=request.user, base_days=35)
    if request.method == "POST":
        try:
            amount = Decimal(request.POST.get("amount", "")).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError):
            messages.error(request, "Please enter a valid investment amount.")
            return redirect("investments:create_investment", plan=plan)
        if amount < MINIMUM_INVESTMENT:
            messages.error(request, f"The minimum trade balance is ${MINIMUM_INVESTMENT:.2f}.")
            return redirect("investments:create_investment", plan=plan)
        with transaction.atomic():
            wallet = type(wallet).objects.select_for_update().get(pk=wallet.pk)
            if amount > wallet.available_balance:
                messages.error(request, "Insufficient available wallet balance.")
                return redirect("investments:create_investment", plan=plan)
            wallet.available_balance -= amount
            wallet.locked_balance += amount
            wallet.save(update_fields=["available_balance", "locked_balance", "updated_at"])
            Investment.objects.create(user=request.user, principal=amount, current_value=amount,
                daily_rate=Decimal("0.0100"), duration_days=plan_details["duration_days"],
                end_date=timezone.now() + timedelta(days=plan_details["duration_days"]), status=Investment.Status.ACTIVE)
            # A new active investment may qualify the referrer for Team Leader.
            try:
                referral = request.user.received_referral
            except Exception:
                referral = None
            if referral:
                from referrals.services import refresh_referrer_status
                refresh_referrer_status(referral.referrer)
        messages.success(request, f"Your ${amount} trade balance is active and locked for {plan_details['duration_days']} days.")
        return redirect("investments:investments")
    return render(request, "investments/create_investment.html", {"plan": plan, "plan_details": plan_details, "wallet": wallet})


@login_required
def participate(request, signal_id):
    if request.method != "POST":
        return redirect("investments:investments")
    investment_id = request.POST.get("investment_id")
    try:
        amount, payout_due_at = participate_in_signal(user=request.user, investment_id=int(investment_id), signal_id=signal_id)
    except Investment.DoesNotExist:
        messages.error(request, "Investment not found.")
    except Signal.DoesNotExist:
        messages.error(request, "Signal not found.")
    except (TypeError, ValueError) as error:
        messages.error(request, str(error) or "Choose a valid investment.")
    else:
        settlement_time = timezone.localtime(payout_due_at).strftime("%H:%M")
        messages.success(request, f"Trade recorded. ${amount} is scheduled to settle to your wallet after {settlement_time}.")
    return redirect("investments:investments")


@login_required
def earning_sessions(request, investment_id):
    # Kept for existing links/bookmarks; the Investments page is now the signal entry point.
    get_object_or_404(Investment, id=investment_id, user=request.user)
    return redirect("investments:investments")
