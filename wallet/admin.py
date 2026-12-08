
from django.contrib import admin
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils.html import format_html

from .models import CryptoDeposit, DepositAddress, OnRampOrder, PlatformConfiguration, Wallet, WithdrawalNetwork, WithdrawalRequest
from .services import approve_manual_deposit, complete_withdrawal, reject_withdrawal


@admin.register(DepositAddress)
class DepositAddressAdmin(admin.ModelAdmin):
    list_display = ("user", "asset", "network", "address", "provider", "is_active", "created_at")
    list_filter = ("asset", "network", "provider", "is_active")
    search_fields = ("user__email", "address")
    readonly_fields = ("created_at",)


@admin.register(CryptoDeposit)
class CryptoDepositAdmin(admin.ModelAdmin):
    list_display = ("user", "account_id", "asset", "network", "amount", "transaction_hash", "status", "created_at", "approved_at")
    list_filter = ("asset", "network", "status")
    search_fields = ("user__email", "transaction_hash", "provider_reference", "deposit_address__address")
    readonly_fields = ("user", "deposit_address", "asset", "network", "amount", "transaction_hash", "provider_reference", "receiving_address", "proof", "credited_at", "confirmed_at", "approved_by", "approved_at", "created_at", "updated_at", "status")
    actions = ("mark_completed", "reject_deposits")
    list_select_related = ("user", "approved_by")
    date_hierarchy = "created_at"
    @admin.display(description="CloudD 1 Account ID")
    def account_id(self, obj): return obj.user.account_id
    @admin.action(description="Verify and complete selected deposits (credit wallet)")
    def mark_completed(self, request, queryset):
        for deposit in queryset:
            try: approve_manual_deposit(deposit_id=deposit.id, admin_user=request.user)
            except ValueError: pass
    @admin.action(description="Reject selected pending deposits")
    def reject_deposits(self, request, queryset):
        queryset.filter(status__in=[CryptoDeposit.Status.PENDING, CryptoDeposit.Status.CONFIRMING, CryptoDeposit.Status.CONFIRMED]).update(status=CryptoDeposit.Status.REJECTED)


@admin.register(OnRampOrder)
class OnRampOrderAdmin(admin.ModelAdmin):
    list_display = ("user", "provider", "amount_kes", "estimated_usdt", "status", "provider_reference", "created_at")
    list_filter = ("provider", "status")
    search_fields = ("user__email", "provider_reference")
    readonly_fields = ("created_at", "updated_at")

from .models import Wallet


@admin.register(Wallet)
class WalletAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "available_balance",
        "locked_balance",
        "total_profit",
        "total_deposited",
        "total_withdrawn",
        "updated_at",
    )

    search_fields = (
        "user__email",
        "user__username",
    )

    readonly_fields = (
        "updated_at",
    )
    fields = ("user", "available_balance", "locked_balance", "total_profit", "total_deposited", "total_withdrawn", "updated_at")
    list_select_related = ("user",)

@admin.register(WithdrawalNetwork)
class WithdrawalNetworkAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_enabled")

@admin.register(PlatformConfiguration)
class PlatformConfigurationAdmin(admin.ModelAdmin):
    list_display = ("deposit_asset", "deposit_network", "minimum_deposit", "minimum_withdrawal", "signal_minimum_balance", "withdrawal_fee_percent", "principal_lock_days", "signal_window_minutes", "settlement_minutes", "team_leader_requirement")

@admin.register(WithdrawalRequest)
class WithdrawalRequestAdmin(admin.ModelAdmin):
    change_form_template = "admin/wallet/withdrawalrequest/change_form.html"
    list_display = ("user", "account_id", "amount", "fee_amount", "payout_amount", "asset", "network", "status", "created_at", "completed_at", "complete_link")
    readonly_fields = ("user", "amount", "fee_amount", "payout_amount", "asset", "address", "network", "completed_by", "completed_at", "created_at")
    actions = ("mark_completed", "reject_requests")
    list_filter = ("status", "asset", "network", "created_at")
    search_fields = ("user__email", "user__account_id", "address")
    list_select_related = ("user", "completed_by")
    date_hierarchy = "created_at"
    @admin.display(description="CloudD 1 Account ID")
    def account_id(self, obj): return obj.user.account_id

    @admin.display(description="Process")
    def complete_link(self, obj):
        if obj.status != WithdrawalRequest.Status.PENDING:
            return "—"
        url = reverse("admin:wallet_withdrawalrequest_change", args=[obj.pk])
        return format_html('<a class="button" href="{}">Review &amp; complete</a>', url)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:withdrawal_id>/complete/",
                self.admin_site.admin_view(self.complete_view),
                name="wallet_withdrawalrequest_complete",
            ),
        ]
        return custom_urls + urls

    def save_model(self, request, obj, form, change):
        # Administrators can also choose "Rejected" on the individual change
        # page. Route that through the same atomic refund path as the bulk
        # action so it cannot leave the member's funds reserved.
        if change:
            previous = WithdrawalRequest.objects.get(pk=obj.pk)
            if previous.status == WithdrawalRequest.Status.PENDING and obj.status == WithdrawalRequest.Status.REJECTED:
                reject_withdrawal(withdrawal_id=obj.pk)
                obj.refresh_from_db()
                return
        super().save_model(request, obj, form, change)

    def complete_view(self, request, withdrawal_id):
        withdrawal = get_object_or_404(WithdrawalRequest, pk=withdrawal_id)
        if request.method != "POST":
            return redirect("admin:wallet_withdrawalrequest_change", withdrawal_id)
        try:
            complete_withdrawal(withdrawal_id=withdrawal_id, admin_user=request.user)
        except ValueError as error:
            self.message_user(request, str(error), level=messages.ERROR)
        else:
            self.message_user(request, "Withdrawal completed and the user's transaction was updated to Completed.", level=messages.SUCCESS)
        return redirect("admin:wallet_withdrawalrequest_change", withdrawal_id)
    @admin.action(description="Mark selected pending withdrawals as completed")
    def mark_completed(self, request, queryset):
        for withdrawal in queryset:
            try: complete_withdrawal(withdrawal_id=withdrawal.id, admin_user=request.user)
            except ValueError: pass
    @admin.action(description="Reject selected pending withdrawals")
    def reject_requests(self, request, queryset):
        for withdrawal in queryset.filter(status=WithdrawalRequest.Status.PENDING):
            reject_withdrawal(withdrawal_id=withdrawal.id)
