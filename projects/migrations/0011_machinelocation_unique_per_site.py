"""
Relax MachineLocation uniqueness from tenant-wide (admin_id, name) to
per-site (admin_id, site, name), so the same machine name can exist under
different sites of one tenant.

Schema-only: no rows are modified, merged or deleted. Every existing row
already satisfies the looser rule (it was unique across the whole tenant).
"""
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0010_tighten_nullable_fks'),
    ]

    operations = [
        migrations.AlterUniqueTogether(
            name='machinelocation',
            unique_together={('admin_id', 'site', 'name')},
        ),
    ]
