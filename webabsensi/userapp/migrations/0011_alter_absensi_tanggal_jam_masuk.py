# Generated manually to switch Absensi.tanggal and Absensi.jam_masuk from auto_now_add to WIB defaults.

from django.db import migrations, models
import userapp.models


class Migration(migrations.Migration):

    dependencies = [
        ('userapp', '0010_jadwalkhusus'),
    ]

    operations = [
        migrations.AlterField(
            model_name='absensi',
            name='jam_masuk',
            field=models.TimeField(default=userapp.models._default_local_time),
        ),
        migrations.AlterField(
            model_name='absensi',
            name='tanggal',
            field=models.DateField(default=userapp.models._default_local_date),
        ),
    ]
