from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from investments.models import Investment
from .services import create_referral, referral_lock_days

class ReferralLockDurationTests(TestCase):
    def test_lock_duration_is_30_days_then_reduces_by_two_per_referral(self):
        referrer = User.objects.create_user(username="lockreferrer", email="lockreferrer@example.com", password="test-password")
        self.assertEqual(referral_lock_days(user=referrer, base_days=39), 39)

        for index, expected_days in enumerate((30, 28, 26), start=1):
            referred = User.objects.create_user(username=f"referred{index}", email=f"referred{index}@example.com", password="test-password")
            create_referral(referred_user=referred, referral_code=referrer.referral_profile.referral_code)
            self.assertEqual(referral_lock_days(user=referrer, base_days=39), expected_days)

    def test_new_referral_shortens_existing_active_investment(self):
        referrer = User.objects.create_user(username="active-referrer", email="active-referrer@example.com", password="test-password")
        investment = Investment.objects.create(
            user=referrer, principal=Decimal("500.00"), current_value=Decimal("500.00"),
            duration_days=39, end_date=timezone.now() + timedelta(days=39), status=Investment.Status.ACTIVE,
        )
        referred = User.objects.create_user(username="active-referred", email="active-referred@example.com", password="test-password")

        create_referral(referred_user=referred, referral_code=referrer.referral_profile.referral_code)

        investment.refresh_from_db()
        self.assertEqual(investment.duration_days, 30)
