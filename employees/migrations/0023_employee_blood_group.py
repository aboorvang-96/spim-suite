from django.db import migrations, models


class Migration(migrations.Migration):
    """Adds the optional Employee.blood_group column (nullable, existing rows stay NULL)."""

    dependencies = [
        ('employees', '0022_add_aadhar_pdf_choice'),
    ]

    operations = [
        migrations.AddField(
            model_name='employee',
            name='blood_group',
            field=models.CharField(
                blank=True, null=True, max_length=3,
                choices=[('A+', 'A+'), ('A-', 'A-'), ('B+', 'B+'), ('B-', 'B-'),
                         ('AB+', 'AB+'), ('AB-', 'AB-'), ('O+', 'O+'), ('O-', 'O-')],
            ),
        ),
    ]
