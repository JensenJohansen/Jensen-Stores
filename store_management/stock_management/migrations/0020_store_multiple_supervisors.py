from django.conf import settings
from django.db import migrations, models


def copy_supervisors(apps, schema_editor):
    Store = apps.get_model("stock_management", "Store")
    for store in Store.objects.exclude(store_supervisor_id=None):
        store.store_supervisors.add(store.store_supervisor_id)


def reverse_copy(apps, schema_editor):
    Store = apps.get_model("stock_management", "Store")
    for store in Store.objects.all():
        first = store.store_supervisors.first()
        store.store_supervisor_id = first.id if first else None
        store.save(update_fields=["store_supervisor_id"])


class Migration(migrations.Migration):

    dependencies = [
        ("stock_management", "0019_purchase_credit_and_payment"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="store",
            name="store_supervisors",
            field=models.ManyToManyField(
                blank=True,
                related_name="supervised_stores",
                to=settings.AUTH_USER_MODEL,
                verbose_name="store supervisors",
            ),
        ),
        migrations.RunPython(copy_supervisors, reverse_copy),
        migrations.RemoveField(
            model_name="store",
            name="store_supervisor",
        ),
        migrations.RenameField(
            model_name="store",
            old_name="store_supervisors",
            new_name="store_supervisor",
        ),
        migrations.AlterField(
            model_name="store",
            name="store_supervisor",
            field=models.ManyToManyField(
                blank=True,
                related_name="store_keeper",
                to=settings.AUTH_USER_MODEL,
                verbose_name="store supervisors",
            ),
        ),
    ]
