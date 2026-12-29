import django.core.validators
from django.db import migrations, models

import employees.models


def _doc_field():
    return models.FileField(
        blank=True, null=True,
        upload_to=employees.models.employee_doc_upload_to,
        validators=[django.core.validators.FileExtensionValidator(['pdf', 'jpg', 'jpeg', 'png'])],
    )


class Migration(migrations.Migration):
    """Employee "Additional Information" (wizard step 4): personal, nominee and
    ID-proof text fields plus five document uploads. Every column is nullable,
    so this is additive-only and safe on existing rows."""

    dependencies = [
        ('employees', '0019_employee_paint_team_type'),
    ]

    operations = [
        migrations.AddField(model_name='employee', name='address',
                            field=models.TextField(blank=True, null=True)),
        migrations.AddField(model_name='employee', name='parents_name',
                            field=models.CharField(blank=True, max_length=150, null=True)),
        migrations.AddField(model_name='employee', name='spouse_name',
                            field=models.CharField(blank=True, max_length=150, null=True)),
        migrations.AddField(model_name='employee', name='nominee_name',
                            field=models.CharField(blank=True, max_length=150, null=True)),
        migrations.AddField(model_name='employee', name='nominee_relation',
                            field=models.CharField(blank=True, max_length=50, null=True)),
        migrations.AddField(
            model_name='employee', name='aadhar_number',
            field=models.CharField(
                blank=True, max_length=12, null=True,
                validators=[django.core.validators.RegexValidator(
                    '^\\d{12}$', 'Aadhar number must be exactly 12 digits.')],
            ),
        ),
        migrations.AddField(model_name='employee', name='pan_number',
                            field=models.CharField(blank=True, max_length=10, null=True)),
        migrations.AddField(model_name='employee', name='passport_number',
                            field=models.CharField(blank=True, max_length=20, null=True)),
        migrations.AddField(model_name='employee', name='aadhar_front', field=_doc_field()),
        migrations.AddField(model_name='employee', name='aadhar_back', field=_doc_field()),
        migrations.AddField(model_name='employee', name='pan_card_doc', field=_doc_field()),
        migrations.AddField(model_name='employee', name='passport_doc', field=_doc_field()),
        migrations.AddField(model_name='employee', name='certificates', field=_doc_field()),
    ]
