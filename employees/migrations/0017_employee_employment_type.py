from django.db import migrations, models


class Migration(migrations.Migration):
    """Add Employee.employment_type. Every existing row defaults to REGULAR,
    so nothing changes for current employees."""

    dependencies = [
        ('employees', '0016_uniq_employee_id_per_admin'),
    ]

    operations = [
        migrations.AddField(
            model_name='employee',
            name='employment_type',
            field=models.CharField(
                choices=[('REGULAR', 'Regular Employee'), ('CONTRACT', 'Contract Employee')],
                db_index=True, default='REGULAR', max_length=10,
            ),
        ),
    ]
