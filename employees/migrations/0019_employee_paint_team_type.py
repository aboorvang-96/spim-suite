from django.db import migrations, models


class Migration(migrations.Migration):
    """Adds PAINT_TEAM to Employee.employment_type choices (choices only —
    no column or data change; max_length 10 already fits 'PAINT_TEAM')."""

    dependencies = [
        ('employees', '0018_employee_photo'),
    ]

    operations = [
        migrations.AlterField(
            model_name='employee',
            name='employment_type',
            field=models.CharField(
                choices=[
                    ('REGULAR', 'Regular Employee'),
                    ('CONTRACT', 'Contract Employee'),
                    ('PAINT_TEAM', 'Paint Team'),
                ],
                db_index=True, default='REGULAR', max_length=10,
            ),
        ),
    ]
