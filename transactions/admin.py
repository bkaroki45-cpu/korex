from django import forms
from django.contrib import admin, messages
from django.shortcuts import get_object_or_404, redirect
from django.urls import path

from .models import Transaction
from .services import create_admin_transaction
from wallet.models import WithdrawalRequest
from wallet.services import complete_withdrawal


class ManualDepositForm(forms.ModelForm):
    transaction_type = forms.ChoiceField(
        choices=tuple(choice for choice in Transaction.TransactionType.choices
                      if choice[0] != Transaction.TransactionType.TRANSFER),
        help_text="Deposits are locked and activate a trade balance. Investment, withdrawal, loss, and credit types update the wallet when saved.",
    )

    class Meta:
        model = Transaction
        fields = ("user", "transaction_type", "amount", "description")

    def clean(self):
        cleaned = super().clean()
        user, amount, transaction_type = (cleaned.get("user"), cleaned.get("amount"), cleaned.get("transaction_type"))
        if not user or amount is None or not transaction_type:
            return cleaned
        if amount <= 0:
            self.add_error("amount", "Enter an amount greater than zero.")
            return cleaned
        if transaction_type == Transaction.TransactionType.DEPOSIT:
            from wallet.models import PlatformConfiguration
            if amount < PlatformConfiguration.current().minimum_deposit:
                self.add_error("amount", "The amount is below the minimum deposit.")
        elif transaction_type == Transaction.TransactionType.INVESTMENT and amount < 500:
            self.add_error("amount", "Investments must be at least $500.00.")
        elif transaction_type in (Transaction.TransactionType.WITHDRAWAL, Transaction.TransactionType.LOSS):
            if amount > user.wallet.available_balance:
                self.add_error("amount", "The user's withdrawable balance is too low for this transaction.")
        elif transaction_type == Transaction.TransactionType.INVESTMENT:
            if amount > user.wallet.available_balance:
                self.add_error("amount", "The user's withdrawable balance is too low for this investment.")
        return cleaned


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    form = ManualDepositForm
    change_form_template = "admin/transactions/transaction/change_form.html"
    list_display = (
        "reference",
        "user",
        "transaction_type",
        "amount",
        "status",
        "created_at",
    )

    list_filter = (
        "transaction_type",
        "status",
        "created_at",
    )

    search_fields = (
        "reference",
        "user__email",
        "user__username",
    )

    readonly_fields = (
        "created_at",
        "completed_at",
    )
    autocomplete_fields = ("user",)
    list_select_related = ("user",)
    date_hierarchy = "created_at"
    list_per_page = 25

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:transaction_id>/complete-withdrawal/",
                self.admin_site.admin_view(self.complete_withdrawal_view),
                name="transactions_transaction_complete_withdrawal",
            ),
        ]
        return custom_urls + urls

    def complete_withdrawal_view(self, request, transaction_id):
        ledger_entry = get_object_or_404(Transaction, pk=transaction_id)
        if request.method != "POST":
            return redirect("admin:transactions_transaction_change", transaction_id)

        prefix = "WITHDRAWAL-REQUEST-"
        if (
            ledger_entry.transaction_type != Transaction.TransactionType.WITHDRAWAL
            or not ledger_entry.reference.startswith(prefix)
            or not ledger_entry.reference[len(prefix):].isdigit()
        ):
            self.message_user(request, "This is not a withdrawal transaction linked to a withdrawal request.", level=messages.ERROR)
            return redirect("admin:transactions_transaction_change", transaction_id)

        withdrawal = get_object_or_404(
            WithdrawalRequest,
            pk=int(ledger_entry.reference[len(prefix):]),
            user=ledger_entry.user,
        )
        try:
            complete_withdrawal(withdrawal_id=withdrawal.id, admin_user=request.user)
        except ValueError as error:
            self.message_user(request, str(error), level=messages.ERROR)
        else:
            self.message_user(request, "Withdrawal and the user's transaction were marked Completed.", level=messages.SUCCESS)
        return redirect("admin:transactions_transaction_change", transaction_id)

    def get_fields(self, request, obj=None):
        if obj:
            return ("user", "transaction_type", "amount", "balance_before", "balance_after", "reference", "description", "status", "created_at", "completed_at")
        return ("user", "transaction_type", "amount", "description")

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return ("user", "transaction_type", "amount", "balance_before", "balance_after", "reference", "description", "status", "created_at", "completed_at")
        return ()

    def save_model(self, request, obj, form, change):
        if change:
            return
        transaction = create_admin_transaction(
            user=obj.user,
            amount=obj.amount,
            transaction_type=form.cleaned_data["transaction_type"],
            admin_user=request.user,
            description=obj.description,
        )
        obj.pk = transaction.pk

    def has_delete_permission(self, request, obj=None):
        return False
