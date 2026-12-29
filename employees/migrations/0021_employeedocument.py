import django.core.validators
import django.db.models.deletion
from django.db import migrations, models

import employees.models


class Migration(migrations.Migration):
    """Multi-file ID/KYC documents per employee (new table; additive only)."""

    dependencies = [
        ('employees', '0020_employee_additional_info'),
    ]

    operations = [
        migrations.CreateModel(
            name='EmployeeDocument',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('doc_type', models.CharField(
                    choices=[
                        ('aadhar_front', 'Aadhar Front'),
                        ('aadhar_back', 'Aadhar Back'),
                        ('pan_card', 'PAN Card'),
                        ('passport_front', 'Passport Front'),
                        ('passport_back', 'Passport Back'),
                        ('passport_pdf', 'Passport (PDF)'),
                        ('certificate', 'Certificate'),
                    ],
                    db_index=True, max_length=20)),
                ('file', models.FileField(
                    upload_to=employees.models.employee_doc_upload_to,
                    validators=[django.core.validators.FileExtensionValidator(['pdf', 'jpg', 'jpeg', 'png'])])),
                ('uploaded_at', models.DateTimeField(auto_now_add=True)),
                ('employee', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='documents', to='employees.employee')),
            ],
            options={
                'ordering': ['doc_type', 'uploaded_at', 'id'],
            },
        ),
    ]
