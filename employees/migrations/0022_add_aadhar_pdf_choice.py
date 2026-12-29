from django.db import migrations, models


class Migration(migrations.Migration):
    """Adds 'aadhar_pdf' to EmployeeDocument.doc_type choices. Choices-only:
    no column or data change, existing rows stay valid."""

    dependencies = [
        ('employees', '0021_employeedocument'),
    ]

    operations = [
        migrations.AlterField(
            model_name='employeedocument',
            name='doc_type',
            field=models.CharField(
                choices=[
                    ('aadhar_front', 'Aadhar Front'),
                    ('aadhar_back', 'Aadhar Back'),
                    ('aadhar_pdf', 'Aadhar (PDF)'),
                    ('pan_card', 'PAN Card'),
                    ('passport_front', 'Passport Front'),
                    ('passport_back', 'Passport Back'),
                    ('passport_pdf', 'Passport (PDF)'),
                    ('certificate', 'Certificate'),
                ],
                db_index=True, max_length=20),
        ),
    ]
