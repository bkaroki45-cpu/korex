from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from wallet.models import CryptoDeposit, MpesaDeposit, PlatformConfiguration, WithdrawalNetwork, WithdrawalRequest
from wallet.services import approve_manual_deposit, complete_withdrawal, get_deposit_address, lock_legacy_deposit, record_provider_deposit, reject_withdrawal
from wallet.views import _alert_mpesa_confirmed, _alert_mpesa_prompt
from wallet.mpesa import MpesaError, current_usdt_kes_rate, quote_usdt_purchase
from transactions.models import Transaction
from referrals.services import create_referral
from wallet.services import credit_confirmed_mpesa_deposit


class CryptoDepositTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username="alice", email="alice@example.com", password="test-password")
        self.bob = User.objects.create_user(username="bob", email="bob@example.com", password="test-password")

    def test_each_user_receives_a_distinct_persistent_address(self):
        alice_address = get_deposit_address(self.alice)
        bob_address = get_deposit_address(self.bob)
        self.assertNotEqual(alice_address.address, bob_address.address)
        self.assertEqual(get_deposit_address(self.alice).pk, alice_address.pk)

    def test_confirmed_deposit_credits_only_the_address_owner_once(self):
        address = get_deposit_address(self.alice)
        deposit, created = record_provider_deposit(recipient_address=address.address, transaction_hash="a" * 64, amount=Decimal("500"), asset="USDT", network="TRC20", status=CryptoDeposit.Status.CONFIRMED)
        self.assertTrue(created)
        self.assertEqual(deposit.status, CryptoDeposit.Status.CONFIRMED)
        self.alice.wallet.refresh_from_db()
        self.bob.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("0.00"))
        self.assertFalse(self.alice.investments.exists())
        self.assertEqual(self.bob.wallet.available_balance, Decimal("0.00"))
        duplicate, created = record_provider_deposit(recipient_address=address.address, transaction_hash="a" * 64, amount=Decimal("500"), asset="USDT", network="TRC20", status=CryptoDeposit.Status.CONFIRMED)
        self.assertFalse(created)
        self.assertEqual(duplicate.pk, deposit.pk)
        approve_manual_deposit(deposit_id=deposit.id, admin_user=User.objects.create_superuser(username="deposit-admin", email="deposit-admin@example.com", password="test-password"))
        self.alice.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("520.00"))
        self.assertTrue(self.alice.investments.filter(deposit=deposit, principal=Decimal("520.00"), status="ACTIVE").exists())

    def test_referred_crypto_deposit_locks_member_bonus_and_pays_referrer_withdrawable(self):
        referrer = User.objects.create_user(username="referrer", email="referrer@example.com", password="test-password")
        create_referral(referred_user=self.alice, referral_code=referrer.referral_profile.referral_code)
        address = get_deposit_address(self.alice)
        deposit, _ = record_provider_deposit(recipient_address=address.address, transaction_hash="e" * 64, amount=Decimal("500"), asset="USDT", network="TRC20", status=CryptoDeposit.Status.CONFIRMED)
        approve_manual_deposit(deposit_id=deposit.id, admin_user=User.objects.create_superuser(username="referral-admin", email="referral-admin@example.com", password="test-password"))

        self.alice.wallet.refresh_from_db()
        referrer.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("520.00"))
        self.assertEqual(self.alice.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.alice.investments.get(deposit=deposit).principal, Decimal("520.00"))
        self.assertEqual(referrer.wallet.available_balance, Decimal("40.00"))
        self.assertEqual(referrer.wallet.locked_balance, Decimal("0.00"))

    def test_referred_mpesa_deposit_gets_locked_bonus(self):
        referrer = User.objects.create_user(username="mpesareferrer", email="mpesareferrer@example.com", password="test-password")
        create_referral(referred_user=self.alice, referral_code=referrer.referral_profile.referral_code)
        deposit = MpesaDeposit.objects.create(
            user=self.alice, amount_kes=Decimal("76500.00"), amount_usdt=Decimal("500.00"),
            rate_kes_per_usdt=Decimal("153.00"), paid_amount_kes=Decimal("76500.00"),
            phone_number="254708374149", checkout_request_id="bonus-checkout-1", status=MpesaDeposit.Status.PAID,
        )
        self.assertTrue(credit_confirmed_mpesa_deposit(deposit.id))

        self.alice.wallet.refresh_from_db()
        referrer.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("520.00"))
        self.assertEqual(self.alice.investments.get().principal, Decimal("520.00"))
        self.assertEqual(referrer.wallet.available_balance, Decimal("40.00"))

    def test_legacy_confirmed_deposit_moves_available_balance_to_locked_once(self):
        from django.utils import timezone

        address = get_deposit_address(self.alice)
        deposit = CryptoDeposit.objects.create(
            user=self.alice, deposit_address=address, amount=Decimal("500.00"),
            transaction_hash="legacy-" + "d" * 58, status=CryptoDeposit.Status.CONFIRMED,
            credited_at=timezone.now(), confirmed_at=timezone.now(),
        )
        self.alice.wallet.available_balance = Decimal("500.00")
        self.alice.wallet.save(update_fields=["available_balance"])
        Transaction.objects.create(
            user=self.alice, transaction_type=Transaction.TransactionType.DEPOSIT,
            amount=Decimal("500.00"), balance_before=Decimal("0.00"),
            balance_after=Decimal("500.00"), reference=f"CRYPTO-DEPOSIT-{deposit.id}",
            description="Confirmed USDT TRC20 deposit", status=Transaction.Status.COMPLETED,
        )

        self.assertEqual(lock_legacy_deposit(deposit_kind="crypto", deposit_id=deposit.id), "moved")
        self.assertEqual(lock_legacy_deposit(deposit_kind="crypto", deposit_id=deposit.id), "already_moved")
        self.alice.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("520.00"))
        self.assertTrue(self.alice.transactions.filter(transaction_type=Transaction.TransactionType.BONUS, amount=Decimal("20.00")).exists())
        self.assertEqual(self.alice.investments.get(deposit=deposit).principal, Decimal("520.00"))

    def test_replaying_legacy_reconciliation_backfills_missing_bonus_once(self):
        from django.utils import timezone
        from investments.models import Investment

        address = get_deposit_address(self.alice)
        deposit = CryptoDeposit.objects.create(
            user=self.alice, deposit_address=address, amount=Decimal("500.00"),
            transaction_hash="already-moved-" + "f" * 45, status=CryptoDeposit.Status.CONFIRMED,
            credited_at=timezone.now(), confirmed_at=timezone.now(),
        )
        investment = Investment.objects.create(
            user=self.alice, deposit=deposit, principal=Decimal("500.00"), current_value=Decimal("500.00"),
            daily_rate=Decimal("0.0100"), duration_days=39, end_date=timezone.now() + timedelta(days=39),
        )
        Transaction.objects.create(
            user=self.alice, transaction_type=Transaction.TransactionType.DEPOSIT,
            amount=Decimal("500.00"), balance_before=Decimal("0.00"), balance_after=Decimal("500.00"),
            reference=f"CRYPTO-DEPOSIT-{deposit.id}", description="Confirmed deposit; principal locked",
            status=Transaction.Status.COMPLETED,
        )
        Transaction.objects.create(
            user=self.alice, transaction_type=Transaction.TransactionType.INVESTMENT,
            amount=Decimal("500.00"), balance_before=Decimal("500.00"), balance_after=Decimal("0.00"),
            reference=f"LEGACY-LOCK-CRYPTO-{deposit.id}", description="Prior balance correction",
            status=Transaction.Status.COMPLETED,
        )
        self.alice.wallet.locked_balance = Decimal("500.00")
        self.alice.wallet.save(update_fields=["locked_balance"])

        self.assertEqual(lock_legacy_deposit(deposit_kind="crypto", deposit_id=deposit.id), "already_moved")
        self.assertEqual(lock_legacy_deposit(deposit_kind="crypto", deposit_id=deposit.id), "already_moved")
        self.alice.wallet.refresh_from_db()
        investment.refresh_from_db()
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("520.00"))
        self.assertEqual(investment.principal, Decimal("520.00"))
        self.assertEqual(Transaction.objects.filter(user=self.alice, transaction_type=Transaction.TransactionType.BONUS).count(), 1)

    def test_legacy_paid_mpesa_deposit_moves_available_balance_to_locked(self):
        from django.utils import timezone

        deposit = MpesaDeposit.objects.create(
            user=self.alice, amount_kes=Decimal("76500.00"), amount_usdt=Decimal("500.00"),
            rate_kes_per_usdt=Decimal("153.00"), paid_amount_kes=Decimal("76500.00"),
            phone_number="254708374149", checkout_request_id="legacy-checkout-1",
            status=MpesaDeposit.Status.PAID, credited_at=timezone.now(),
        )
        self.alice.wallet.available_balance = Decimal("500.00")
        self.alice.wallet.save(update_fields=["available_balance"])
        Transaction.objects.create(
            user=self.alice, transaction_type=Transaction.TransactionType.DEPOSIT,
            amount=Decimal("500.00"), balance_before=Decimal("0.00"),
            balance_after=Decimal("500.00"), reference=f"MPESA-DEPOSIT-{deposit.id}",
            description="M-Pesa payment received at locked rate", status=Transaction.Status.COMPLETED,
        )

        self.assertEqual(lock_legacy_deposit(deposit_kind="mpesa", deposit_id=deposit.id), "moved")
        self.alice.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.alice.wallet.locked_balance, Decimal("520.00"))

    def test_wrong_network_and_below_minimum_are_not_credited(self):
        address = get_deposit_address(self.alice)
        with self.assertRaises(ValueError):
            record_provider_deposit(recipient_address=address.address, transaction_hash="b" * 64, amount=Decimal("50"), asset="USDT", network="ERC20", status=CryptoDeposit.Status.CONFIRMED)
        deposit, _ = record_provider_deposit(recipient_address=address.address, transaction_hash="c" * 64, amount=Decimal("5"), asset="USDT", network="TRC20", status=CryptoDeposit.Status.CONFIRMED)
        self.assertEqual(deposit.status, CryptoDeposit.Status.REJECTED)
        self.alice.wallet.refresh_from_db()
        self.assertEqual(self.alice.wallet.available_balance, Decimal("0.00"))


class MpesaTelegramAlertTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="mpesauser", email="mpesa@example.com", password="test-password")
        self.deposit = MpesaDeposit.objects.create(
            user=self.user,
            amount_kes=Decimal("76500.00"),
            amount_usdt=Decimal("500.00"),
            rate_kes_per_usdt=Decimal("153.00"),
            paid_amount_kes=Decimal("76500.00"),
            phone_number="254708374149",
            checkout_request_id="checkout-request-1",
            receipt_number="RKP123456",
        )

    @patch("wallet.views.send_alert")
    def test_prompt_alert_contains_relevant_masked_details(self, send_alert):
        _alert_mpesa_prompt(self.deposit)
        text = send_alert.call_args.args[0]
        self.assertIn("M-Pesa payment prompt requested", text)
        self.assertIn("500.00 USDT", text)
        self.assertIn("***4149", text)
        self.assertNotIn(self.deposit.phone_number, text)

    @patch("wallet.views.send_alert")
    def test_confirmed_alert_contains_receipt_and_reference(self, send_alert):
        _alert_mpesa_confirmed(self.deposit)
        text = send_alert.call_args.args[0]
        self.assertIn("M-Pesa payment confirmed", text)
        self.assertIn("RKP123456", text)
        self.assertIn(f"MPESA-DEPOSIT-{self.deposit.id}", text)


class MpesaRateTests(TestCase):
    @patch("wallet.mpesa.cache.get", return_value=None)
    @patch("wallet.mpesa.cache.set")
    @patch("wallet.mpesa._request")
    def test_uses_live_usd_kes_fallback_when_primary_quote_is_unavailable(self, request, cache_set, cache_get):
        request.side_effect = [MpesaError("primary unavailable"), {"rates": {"KES": 129.55}}]

        rate = current_usdt_kes_rate()

        self.assertEqual(rate, Decimal("129.55"))
        self.assertEqual(request.call_count, 2)
        cache_set.assert_called_once_with("mpesa_usdt_kes_rate", "129.55", 30)


class DepositMinimumTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="minimum-user", email="minimum@example.com", password="test-password")
        self.client.force_login(self.user)

    @override_settings(MPESA_CONSUMER_KEY="consumer", MPESA_CONSUMER_SECRET="secret", MPESA_PASSKEY="passkey", MPESA_SHORTCODE="123456")
    def test_minimum_is_shown_on_deposit_pages_and_mpesa_accepts_ten_usdt(self):
        for url in (reverse("wallet:deposit_options"), reverse("wallet:deposit_crypto"), reverse("wallet:mpesa_deposit")):
            response = self.client.get(url)
            self.assertContains(response, "$10.00")
        response = self.client.get(reverse("wallet:mpesa_deposit"))
        self.assertContains(response, 'min="10.00"')

    @patch("wallet.mpesa.current_usdt_kes_rate", return_value=Decimal("130.00"))
    def test_mpesa_uses_configured_minimum_on_server(self, current_rate):
        amount, rate, kes_amount = quote_usdt_purchase("10.00")
        self.assertEqual((amount, rate, kes_amount), (Decimal("10.00000000"), Decimal("130.00"), Decimal("1300")))
        with self.assertRaisesMessage(MpesaError, "Minimum deposit is $10.00 USDT."):
            quote_usdt_purchase("9.99")


class LogoutNavigationTests(TestCase):
    def test_authenticated_layout_renders_desktop_and_mobile_logout_controls(self):
        user = User.objects.create_user(username="logout-user", email="logout@example.com", password="test-password")
        self.client.force_login(user)

        response = self.client.get(reverse("wallet:deposit_options"))

        self.assertContains(response, 'class="desktop-logout-form"')
        self.assertContains(response, 'class="mobile-logout-form"')
        self.assertContains(response, 'css/mobile-nav.css?v=20261117')
        self.assertContains(response, 'css/logout.css?v=20261117')


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="no-reply@example.com")
class WithdrawalRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="withdrawer", email="withdrawer@example.com", password="test-password")
        self.user.wallet.available_balance = Decimal("50.00")
        self.user.wallet.save(update_fields=["available_balance"])
        WithdrawalNetwork.objects.get_or_create(code="TRC20", defaults={"name": "TRON (TRC20)", "is_enabled": True})
        self.client.force_login(self.user)

    def test_request_above_withdrawable_balance_is_rejected(self):
        response = self.client.post("/wallet/withdraw/", {
            "amount": "55.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        self.assertRedirects(response, "/wallet/withdraw/")
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.available_balance, Decimal("50.00"))
        self.assertFalse(WithdrawalRequest.objects.filter(user=self.user).exists())

    def test_request_saves_destination_and_reserves_withdrawable_balance(self):
        response = self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        self.assertRedirects(response, "/wallet/withdraw/")
        self.user.refresh_from_db()
        self.user.wallet.refresh_from_db()
        request = WithdrawalRequest.objects.get(user=self.user)
        self.assertEqual(request.address, "TExampleWalletAddress")
        self.assertEqual(self.user.withdrawal_network, "TRC20")
        self.assertEqual(self.user.wallet.available_balance, Decimal("30.00"))

    def test_withdrawal_form_shows_mobile_money_methods_and_destination_guidance(self):
        response = self.client.get("/wallet/withdraw/")
        self.assertContains(response, '<option value="MPESA"')
        self.assertContains(response, "M-Pesa phone number")
        self.assertContains(response, "Withdrawal details")

    def test_mpesa_withdrawal_is_sent_for_manual_review(self):
        response = self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "MPESA", "withdrawal_address": "0712345678",
        })
        self.assertRedirects(response, "/wallet/withdraw/")
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        self.user.wallet.refresh_from_db()
        self.assertEqual(withdrawal.network, "MPESA")
        self.assertEqual(withdrawal.address, "M-PESA:254712345678")
        self.assertEqual(self.user.wallet.available_balance, Decimal("30.00"))

    def test_east_africa_withdrawal_is_sent_for_manual_review(self):
        response = self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "EAST_AFRICA", "withdrawal_address": "+255712345678",
        })
        self.assertRedirects(response, "/wallet/withdraw/")
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        self.assertEqual(withdrawal.network, "EAST_AFRICA")
        self.assertEqual(withdrawal.address, "EAST-AFRICA:+255712345678")
    def test_admin_completion_updates_the_user_transaction_status(self):
        self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        admin = User.objects.create_superuser(username="admin", email="admin@example.com", password="test-password")

        with self.captureOnCommitCallbacks(execute=True):
            complete_withdrawal(withdrawal_id=withdrawal.id, admin_user=admin)

        withdrawal.refresh_from_db()
        ledger_entry = Transaction.objects.get(reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}")
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.COMPLETED)
        self.assertEqual(ledger_entry.status, Transaction.Status.COMPLETED)
        self.assertIsNotNone(ledger_entry.completed_at)
        self.assertTrue(any(email.subject == "Your CLOUDD 1 withdrawal was successful" for email in mail.outbox))

    def test_admin_change_page_has_a_complete_button(self):
        self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        admin = User.objects.create_superuser(username="admin", email="admin@example.com", password="test-password")
        self.client.force_login(admin)

        change_url = reverse("admin:wallet_withdrawalrequest_change", args=[withdrawal.id])
        response = self.client.get(change_url)
        self.assertContains(response, "Mark withdrawal completed")

        response = self.client.post(reverse("admin:wallet_withdrawalrequest_complete", args=[withdrawal.id]))
        self.assertRedirects(response, change_url)
        withdrawal.refresh_from_db()
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.COMPLETED)

    def test_transaction_change_page_can_complete_a_pending_withdrawal(self):
        self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        ledger_entry = Transaction.objects.get(reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}")
        admin = User.objects.create_superuser(username="admin", email="admin@example.com", password="test-password")
        self.client.force_login(admin)

        change_url = reverse("admin:transactions_transaction_change", args=[ledger_entry.id])
        response = self.client.get(change_url)
        self.assertContains(response, "Mark withdrawal completed")

        response = self.client.post(reverse("admin:transactions_transaction_complete_withdrawal", args=[ledger_entry.id]))
        self.assertRedirects(response, change_url)
        withdrawal.refresh_from_db()
        ledger_entry.refresh_from_db()
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.COMPLETED)
        self.assertEqual(ledger_entry.status, Transaction.Status.COMPLETED)

    def test_completion_repairs_a_pending_transaction_for_a_completed_request(self):
        self.client.post("/wallet/withdraw/", {
            "amount": "20.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        ledger_entry = Transaction.objects.get(reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}")
        admin = User.objects.create_superuser(username="admin", email="admin@example.com", password="test-password")

        withdrawal.status = WithdrawalRequest.Status.COMPLETED
        withdrawal.save(update_fields=["status"])
        complete_withdrawal(withdrawal_id=withdrawal.id, admin_user=admin)

        ledger_entry.refresh_from_db()
        self.assertEqual(ledger_entry.status, Transaction.Status.COMPLETED)

    def test_rejected_withdrawal_restores_the_full_requested_amount(self):
        self.client.post("/wallet/withdraw/", {
            "amount": "40.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        self.user.wallet.refresh_from_db()
        self.assertEqual(self.user.wallet.available_balance, Decimal("10.00"))

        reject_withdrawal(withdrawal_id=withdrawal.id)

        withdrawal.refresh_from_db()
        self.user.wallet.refresh_from_db()
        ledger_entry = Transaction.objects.get(reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}")
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.REJECTED)
        self.assertEqual(self.user.wallet.available_balance, Decimal("50.00"))
        self.assertEqual(ledger_entry.status, Transaction.Status.REJECTED)

    def test_admin_change_form_rejection_restores_the_full_requested_amount(self):
        self.client.post("/wallet/withdraw/", {
            "amount": "40.00", "withdrawal_network": "TRC20", "withdrawal_address": "TExampleWalletAddress",
        })
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        admin = User.objects.create_superuser(username="admin-reject", email="admin-reject@example.com", password="test-password")
        self.client.force_login(admin)

        response = self.client.post(reverse("admin:wallet_withdrawalrequest_change", args=[withdrawal.id]), {"status": WithdrawalRequest.Status.REJECTED, "_save": "Save"})

        self.assertEqual(response.status_code, 302)
        withdrawal.refresh_from_db()
        self.user.wallet.refresh_from_db()
        ledger_entry = Transaction.objects.get(reference=f"WITHDRAWAL-REQUEST-{withdrawal.id}")
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.REJECTED)
        self.assertEqual(self.user.wallet.available_balance, Decimal("50.00"))
        self.assertEqual(ledger_entry.status, Transaction.Status.REJECTED)
