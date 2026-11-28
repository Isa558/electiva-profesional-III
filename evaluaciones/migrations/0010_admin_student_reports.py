from django.db import migrations


def grant_admin_student_reports(apps, schema_editor):
    Role = apps.get_model('evaluaciones', 'Role')
    role = Role.objects.using(schema_editor.connection.alias).filter(slug='administrador').first()
    if role is None:
        return

    permissions = role.permissions if isinstance(role.permissions, list) else []
    if 'results.view_all' not in permissions:
        role.permissions = [*permissions, 'results.view_all']
        role.save(update_fields=['permissions'])


class Migration(migrations.Migration):

    dependencies = [
        ('evaluaciones', '0009_repair_mojibake_in_academic_text'),
    ]

    operations = [
        migrations.RunPython(grant_admin_student_reports, migrations.RunPython.noop),
    ]
