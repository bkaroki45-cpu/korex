from decimal import Decimal

from django.db import migrations


def set_signal_minimum(apps, schema_editor):
    PlatformConfiguration = apps.get_model("wallet", "PlatformConfiguration")
    PlatformConfiguration.objects.all().update(signal_minimum_balance=Decimal("100.00"))


class Migration(migrations.Migration):
    dependencies = [("wallet", "0011_alter_platformconfiguration_minimum_deposit_and_more")]

    operations = [migrations.RunPython(set_signal_minimum, migrations.RunPython.noop)]
