from collections import Counter
from decimal import Decimal

from django.core.management.base import BaseCommand

from transactions.models import Transaction
from wallet.models import CryptoDeposit, MpesaDeposit, Wallet
from wallet.services import lock_legacy_deposit


class Command(BaseCommand):
    help = "Move previously miscredited crypto and M-Pesa deposits from available to locked balance."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply the eligible balance corrections. Without this flag, only report what would move.",
        )

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        counts = Counter()
        candidates = []
        crypto_ids = CryptoDeposit.objects.filter(
            status__in=[CryptoDeposit.Status.COMPLETED, CryptoDeposit.Status.CONFIRMED],
            credited_at__isnull=False,
        ).values_list("id", flat=True)
        mpesa_ids = MpesaDeposit.objects.filter(
            status=MpesaDeposit.Status.PAID,
            credited_at__isnull=False,
        ).values_list("id", flat=True)
        candidates.extend(("crypto", deposit_id) for deposit_id in crypto_ids)
        candidates.extend(("mpesa", deposit_id) for deposit_id in mpesa_ids)

        for kind, deposit_id in candidates:
            if apply_changes:
                result = lock_legacy_deposit(deposit_kind=kind, deposit_id=deposit_id)
            else:
                marker = f"LEGACY-LOCK-{kind.upper()}-{deposit_id}"
                if Transaction.objects.filter(reference=marker).exists():
                    result = "already_moved"
                else:
                    result = self._dry_run_result(kind, deposit_id)
            counts[result] += 1

        mode = "Applied" if apply_changes else "Dry run"
        self.stdout.write(f"{mode}: examined {len(candidates)} credited deposit(s).")
        for result, count in sorted(counts.items()):
            self.stdout.write(f"{result}: {count}")
        if not apply_changes:
            self.stdout.write("Re-run with --apply to move eligible deposits.")

    @staticmethod
    def _dry_run_result(kind, deposit_id):
        if kind == "crypto":
            deposit = CryptoDeposit.objects.select_related("user").get(pk=deposit_id)
            prefix = "CRYPTO-DEPOSIT-"
            amount = deposit.amount
            from investments.models import Investment
            if Investment.objects.filter(deposit=deposit).exists():
                return "already_invested"
        else:
            deposit = MpesaDeposit.objects.select_related("user").get(pk=deposit_id)
            prefix = "MPESA-DEPOSIT-"
            amount = deposit.amount_usdt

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
        if not amount:
            return "not_eligible"
        wallet = Wallet.objects.get(user=deposit.user)
        return "would_move" if wallet.available_balance >= amount.quantize(Decimal("0.01")) else "insufficient_available"
