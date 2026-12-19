from django.core.paginator import Paginator
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from userapp.models import Siswa, Absensi, RfidLog, Kelas, JadwalSesi, JadwalKhusus
from userapp.wa_service import (
    kirim_wa_gateway,
    kirim_wa_gateway_detail,
    kirim_wa_broadcast,
    get_wa_status,
)
from userapp.schedule_utils import build_class_schedule_slots, pick_active_slot
from django.db import models, transaction
from django.utils import timezone
import datetime
import openpyxl
import re
import time


_IMPORT_SESSION_KEY = 'import_siswa_preview'


def _norm_key(value):
    """Normalisasi teks header: lowercase, spasi dirapatkan."""
    return re.sub(r'\s+', ' ', str(value or '')).strip().lower()


def _norm_rombel(value):
    """Nama kelas/rombel: UPPERCASE + spasi dirapatkan."""
    return re.sub(r'\s+', ' ', str(value or '')).strip().upper()


def _norm_phone(value):
    """Ubah nomor HP ke format WhatsApp: 08xx / +62xx / 8xx -> 62xx."""
    digits = re.sub(r'\D', '', str(value or ''))
    if not digits:
        return '-'
    if digits.startswith('62'):
        return digits
    if digits.startswith('0'):
        return '62' + digits[1:]
    if digits.startswith('8'):
        return '62' + digits
    return digits


def _parse_siswa_excel(file_excel):
    """Baca file Excel Dapodik/EMIS.

    Header dideteksi otomatis (bukan selalu baris 1), kolom dipetakan by nama:
    Nama, NISN, HP (fallback Telepon), Rombel Saat Ini.
    """
    wb = openpyxl.load_workbook(file_excel, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))

    colmap = {}
    header_idx = None
    for idx, row in enumerate(rows[:30]):
        keys = [_norm_key(c) for c in row]
        if 'nama' not in keys:
            continue
        for col, key in enumerate(keys):
            if key == 'nama':
                colmap.setdefault('nama', col)
            elif key == 'nisn':
                colmap.setdefault('nisn', col)
            elif key == 'hp':
                colmap.setdefault('hp', col)
            elif key == 'telepon':
                colmap.setdefault('telepon', col)
            elif key.startswith('rombel'):
                colmap.setdefault('rombel', col)
        header_idx = idx
        break

    if header_idx is None or 'nama' not in colmap:
        raise ValueError("baris header dengan kolom 'Nama' tidak ditemukan")

    def cell(row, key):
        col = colmap.get(key)
        if col is None or col >= len(row):
            return None
        return row[col]

    items = []
    for row in rows[header_idx + 1:]:
        nama = re.sub(r'\s+', ' ', str(cell(row, 'nama') or '')).strip()
        if not nama or _norm_key(nama) == 'nama':
            continue                          # baris kosong / baris header ulang

        nisn = str(cell(row, 'nisn') or '').strip()
        if nisn.endswith('.0'):                # Excel kadang baca NISN jadi float
            nisn = nisn[:-2]

        items.append({
            'nama': nama.upper(),
            'nisn': nisn,
            'no_telepon': _norm_phone(cell(row, 'hp') or cell(row, 'telepon')),
            'rombel': _norm_rombel(cell(row, 'rombel')),
        })
    return items


def _run_import_siswa(items, jenjang, kelas_map=None):
    """Import baris siswa: kelas mengikuti rombel, NISN jadi NIK/NIS.

    NISN yang sudah ada -> datanya diperbarui (nama, kelas, no. telepon).
    """
    kelas_map = kelas_map or {}
    jenjang = (jenjang or 'KB').upper()

    kelas_per_rombel = {}
    kelas_dibuat, jenjang_diubah = [], []

    for rombel in sorted({i['rombel'] for i in items if i['rombel']}):
        info = kelas_map.get(rombel, {})
        nama_kelas = _norm_rombel(info.get('nama_kelas') or rombel)
        jenjang_kelas = (info.get('jenjang') or jenjang).upper()

        kelas, created = Kelas.objects.get_or_create(
            nama_kelas=nama_kelas, defaults={'jenjang': jenjang_kelas})
        if created:
            kelas_dibuat.append(nama_kelas)
        elif kelas.jenjang != jenjang_kelas:
            jenjang_diubah.append(f"{nama_kelas} ({kelas.jenjang}->{jenjang_kelas})")
            kelas.jenjang = jenjang_kelas
            kelas.save(update_fields=['jenjang'])

        kelas_per_rombel[rombel] = kelas

    dibuat, diperbarui, tanpa_nisn, tanpa_kelas, gagal = 0, 0, 0, 0, 0

    for item in items:
        kelas = kelas_per_rombel.get(item['rombel'])
        if kelas is None:
            tanpa_kelas += 1
            continue

        nisn = item['nisn'] or '-'
        if not item['nisn']:
            tanpa_nisn += 1

        try:
            _, created = Siswa.objects.update_or_create(
                nik=nisn,
                defaults={
                    'nama': item['nama'],
                    'kelas': kelas,
                    'no_telepon': item['no_telepon'],
                })
        except Exception:
            gagal += 1
            continue

        if created:
            dibuat += 1
        else:
            diperbarui += 1

    return {
        'dibuat': dibuat,
        'diperbarui': diperbarui,
        'tanpa_nisn': tanpa_nisn,
        'tanpa_kelas': tanpa_kelas,
        'gagal': gagal,
        'kelas_dibuat': kelas_dibuat,
        'jenjang_diubah': jenjang_diubah,
    }


def _flash_import_result(request, hasil):
    parts = [f"{hasil['dibuat']} siswa baru",
             f"{hasil['diperbarui']} siswa diperbarui"]
    if hasil['kelas_dibuat']:
        parts.append("kelas dibuat: " + ", ".join(hasil['kelas_dibuat']))
    if hasil['jenjang_diubah']:
        parts.append("jenjang kelas diubah: " +
                     ", ".join(hasil['jenjang_diubah']))
    if hasil['tanpa_nisn']:
        parts.append(f"{hasil['tanpa_nisn']} baris tanpa NISN")
    if hasil['tanpa_kelas']:
        parts.append(f"{hasil['tanpa_kelas']} baris tanpa rombel dilewati")
    if hasil['gagal']:
        parts.append(f"{hasil['gagal']} baris gagal disimpan")

    messages.success(request, "Import selesai: " + "; ".join(parts))


def login_view(request):
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password')
            user = authenticate(username=username, password=password)
            if user is not None:
                login(request, user)
                messages.info(request, f"Selamat datang, {username}.")
                return redirect('dashboard')
            else:
                messages.error(request, "Username atau password salah.")
        else:
            messages.error(request, "Username atau password salah.")
    form = AuthenticationForm()
    return render(request, 'login.html', {'form': form})


def logout_view(request):
    logout(request)
    messages.info(request, "Anda berhasil logout.")
    return redirect('login')


@login_required(login_url='login')
def dashboard_view(request):
    today = timezone.localdate()

    # Handle Set Jadwal Khusus Pulang dari Dashboard
    if request.method == 'POST' and request.POST.get('action') == 'set_jadwal_khusus':
        cakupan = request.POST.get('cakupan', 'semua')
        jenjang = request.POST.get('jenjang') or None
        kelas_id = request.POST.get('kelas_id') or None
        jam_pulang_mulai = request.POST.get('jam_pulang_mulai')
        jam_pulang_akhir = request.POST.get('jam_pulang_akhir') or '17:00'
        alasan = request.POST.get('alasan', 'Kegiatan Khusus / Pulang Lebih Awal').strip()
        broadcast_wa = request.POST.get('broadcast_wa') == '1'

        try:
            kelas_obj = Kelas.objects.get(id=kelas_id) if kelas_id else None
            jadwal_k = JadwalKhusus.objects.create(
                tanggal=today,
                cakupan=cakupan,
                jenjang=jenjang,
                kelas=kelas_obj,
                jam_pulang_mulai=jam_pulang_mulai,
                jam_pulang_akhir=jam_pulang_akhir,
                alasan=alasan,
                aktif=True
            )

            # Broadcast WA jika dicentang
            wa_sent_count = 0
            if broadcast_wa:
                target_siswa = Siswa.objects.exclude(no_telepon__isnull=True).exclude(no_telepon='')
                if cakupan == 'jenjang' and jenjang:
                    target_siswa = target_siswa.filter(kelas__jenjang=jenjang)
                elif cakupan == 'kelas' and kelas_obj:
                    target_siswa = target_siswa.filter(kelas=kelas_obj)

                pesan_broadcast = (
                    f"Assalamu'alaikum Wr. Wb.\n\n"
                    f"*PENGUMUMAN KEPULANGAN KHUSUS HARI INI*\n"
                    f"Diberitahukan kepada seluruh wali murid:\n"
                    f"Pada hari ini ({today.strftime('%d-%m-%Y')}), kegiatan belajar mengajar selesai dan absen kepulangan dibuka mulai pukul *{jam_pulang_mulai} WIB*.\n"
                    f"Keterangan/Alasan: *{alasan}*.\n\n"
                    f"Mohon bagi penjemput dapat menyesuaikan waktu kepulangan santri.\n"
                    f"Terima kasih atas perhatian dan kerja samanya.\n\n"
                    f"_Pondok Pesantren / Sekolah Al-Wafa_"
                )

                nomor_targets = list(target_siswa.values_list('no_telepon', flat=True))
                wa_sent_count = kirim_wa_broadcast(nomor_targets, pesan_broadcast)

            msg_sukses = f"Jadwal pulang khusus berhasil diatur (Mulai jam {jam_pulang_mulai})."
            if broadcast_wa:
                msg_sukses += f" Broadcast WA berhasil dikirim ke {wa_sent_count} wali murid."
            messages.success(request, msg_sukses)
        except Exception as e:
            messages.error(request, f"Gagal menyimpan jadwal khusus: {e}")
        return redirect('dashboard')

    # Handle Tes Kirim WA dari Dashboard
    if request.method == 'POST' and request.POST.get('action') == 'test_wa':
        test_number = (request.POST.get('test_number') or '').strip()
        test_message = (request.POST.get('test_message') or '').strip()
        if not test_message:
            test_message = (
                "Assalamu'alaikum Wr. Wb.\n\n"
                "Ini adalah pesan uji coba dari *Sistem Absensi Digital Al-Wafa*.\n"
                "Jika pesan ini diterima, integrasi WhatsApp otomatis sudah aktif dan berjalan normal.\n\n"
                "_Sistem Absensi Digital Al-Wafa_"
            )
        ok, detail = kirim_wa_gateway_detail(test_number, test_message)
        if ok:
            messages.success(request, f"Tes WA berhasil dikirim ke {test_number}! ({detail})")
        else:
            messages.error(request, f"Tes WA gagal: {detail}")
        return redirect('dashboard')

    # Handle Hapus / Nonaktifkan Jadwal Khusus
    if request.method == 'POST' and request.POST.get('action') == 'hapus_jadwal_khusus':
        jadwal_id = request.POST.get('jadwal_id')
        JadwalKhusus.objects.filter(id=jadwal_id).delete()
        messages.success(request, "Jadwal khusus berhasil dinonaktifkan/dihapus.")
        return redirect('dashboard')

    # Hitung ringkasan data
    total_siswa = Siswa.objects.count()
    absen_hari_ini = Absensi.objects.filter(
        tanggal=today).count()
    belum_hadir = total_siswa - absen_hari_ini
    if belum_hadir < 0:
        belum_hadir = 0

    # Ambil jadwal khusus hari ini
    jadwal_khusus_hari_ini = JadwalKhusus.objects.filter(
        tanggal=today, aktif=True
    ).select_related('kelas')

    # Ambil 5 aktivitas absensi terakhir hari ini
    recent_activity = Absensi.objects.select_related(
        'siswa', 'siswa__kelas').order_by('-tanggal', '-created_at')[:5]

    daftar_kelas = Kelas.objects.all().order_by('nama_kelas')

    context = {
        'total_siswa': total_siswa,
        'absen_hari_ini': absen_hari_ini,
        'belum_hadir': belum_hadir,
        'recent_activity': recent_activity,
        'jadwal_khusus_hari_ini': jadwal_khusus_hari_ini,
        'daftar_kelas': daftar_kelas,
        'jenjang_choices': Kelas.JENJANG_CHOICES,
        'wa_status': get_wa_status(),
    }
    return render(request, 'dashboardadmin.html', context)


@login_required(login_url='login')
def data_kelas_view(request):
    # Handle Delete
    if 'delete' in request.GET:
        try:
            id_delete = request.GET.get('delete')
            Kelas.objects.filter(id=id_delete).delete()
            messages.success(request, "Data kelas berhasil dihapus")
        except Exception as e:
            messages.error(request, f"Gagal menghapus: {e}")
        return redirect('data_kelas')

    if request.method == 'POST':
        nama_kelas = request.POST.get('nama_kelas')
        jenjang = request.POST.get('jenjang')
        id_kelas = request.POST.get('id_kelas')  # Hidden field for edit

        # Ambil data jadwal dari form
        jmm = request.POST.get('jadwal_masuk_mulai')
        jma = request.POST.get('jadwal_masuk_akhir')
        jpm = request.POST.get('jadwal_pulang_mulai')
        jpa = request.POST.get('jadwal_pulang_akhir')

        if id_kelas:
            # === UPDATE EXISTING CLASS ===
            try:
                kelas = Kelas.objects.get(id=id_kelas)

                # Cek jika nama berubah, apakah nama baru sudah ada?
                if kelas.nama_kelas != nama_kelas and Kelas.objects.filter(nama_kelas=nama_kelas).exists():
                    messages.error(
                        request, f"Nama kelas {nama_kelas} sudah digunakan oleh kelas lain!")
                else:
                    kelas.nama_kelas = nama_kelas
                    kelas.jenjang = jenjang
                    kelas.jadwal_masuk_mulai = jmm
                    kelas.jadwal_masuk_akhir = jma
                    kelas.jadwal_pulang_mulai = jpm
                    kelas.jadwal_pulang_akhir = jpa
                    kelas.save()
                    messages.success(
                        request, f"Data kelas {nama_kelas} berhasil diperbarui")
            except Kelas.DoesNotExist:
                messages.error(request, "Kelas tidak ditemukan")

        else:
            # === CREATE NEW CLASS ===
            if nama_kelas:
                if Kelas.objects.filter(nama_kelas=nama_kelas).exists():
                    messages.error(request, f"Kelas {nama_kelas} sudah ada!")
                else:
                    Kelas.objects.create(
                        nama_kelas=nama_kelas,
                        jenjang=jenjang,
                        jadwal_masuk_mulai=jmm,
                        jadwal_masuk_akhir=jma,
                        jadwal_pulang_mulai=jpm,
                        jadwal_pulang_akhir=jpa
                    )
                    messages.success(
                        request, f"Kelas {nama_kelas} berhasil ditambahkan")
        return redirect('data_kelas')

    data_kelas = Kelas.objects.prefetch_related(
        'sesi_jadwal').all().order_by('nama_kelas')
    return render(request, 'datakelas.html', {'data_kelas': data_kelas})


@login_required(login_url='login')
def kelola_sesi_view(request, kelas_id):
    if request.method == 'POST':
        action = request.POST.get('action')
        kelas = get_object_or_404(Kelas, id=kelas_id)

        try:
            if action == 'add':
                JadwalSesi.objects.create(
                    kelas=kelas,
                    nama_sesi=request.POST.get('nama_sesi'),
                    jam_masuk_mulai=request.POST.get('jam_masuk_mulai'),
                    jam_masuk_akhir=request.POST.get('jam_masuk_akhir'),
                    jam_pulang_mulai=request.POST.get('jam_pulang_mulai'),
                    jam_pulang_akhir=request.POST.get('jam_pulang_akhir')
                )
                messages.success(request, "Sesi jadwal berhasil ditambahkan")

            elif action == 'delete':
                sesi_id = request.POST.get('sesi_id')
                JadwalSesi.objects.filter(id=sesi_id, kelas=kelas).delete()
                messages.success(request, "Sesi jadwal berhasil dihapus")

        except Exception as e:
            messages.error(request, f"Error: {e}")

    return redirect('data_kelas')


@login_required(login_url='login')
def data_siswa_view(request):
    # Handle Bulk Delete
    if request.method == 'POST' and request.POST.get('action') == 'bulk_delete':
        selected_ids = request.POST.getlist('selected_ids')
        if selected_ids:
            deleted_count = Siswa.objects.filter(id__in=selected_ids).delete()[0]
            messages.success(request, f"Berhasil menghapus {deleted_count} data siswa.")
        return redirect('data_siswa')

    # Handle Single Delete
    if 'delete' in request.GET:
        try:
            id_delete = request.GET.get('delete')
            Siswa.objects.filter(id=id_delete).delete()
            messages.success(request, "Data siswa berhasil dihapus")
        except Exception as e:
            messages.error(request, f"Gagal menghapus: {e}")
        return redirect('data_siswa')

    if request.method == 'POST' and not request.POST.get('action'):
        nama = request.POST.get('nama')
        nik = request.POST.get('nik')
        kelas_id = request.POST.get('kelas_id')
        no_telepon = request.POST.get('no_telepon')
        foto = request.FILES.get('foto')

        try:
            # Validasi NIK unik
            if Siswa.objects.filter(nik=nik).exists():
                messages.error(request, f"NIK/NIS {nik} sudah terdaftar!")
            else:
                kelas_obj = Kelas.objects.get(id=kelas_id) if kelas_id else None
                Siswa.objects.create(
                    nama=nama,
                    nik=nik,
                    kelas=kelas_obj,
                    no_telepon=no_telepon,
                    foto=foto
                )
                messages.success(
                    request, f"Berhasil menambahkan siswa: {nama}")
        except OSError as e:
            messages.error(
                request,
                f"Gagal menyimpan foto: penyimpanan media tidak bisa ditulis ({e}). "
                "Set env SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_BUCKET di server."
            )
        except Exception as e:
            messages.error(request, f"Gagal menyimpan: {str(e)}")
        return redirect('data_siswa')

    data_siswa = Siswa.objects.select_related('kelas').all().order_by('-id')
    selected_jenjang = request.GET.get('jenjang', '')
    selected_kelas = request.GET.get('kelas_id', '')
    if selected_jenjang:
        data_siswa = data_siswa.filter(kelas__jenjang=selected_jenjang)
    if selected_kelas:
        data_siswa = data_siswa.filter(kelas_id=selected_kelas)

    daftar_kelas = Kelas.objects.all()
    context = {
        'data_siswa': data_siswa,
        'daftar_kelas': daftar_kelas,
        'jenjang_choices': Kelas.JENJANG_CHOICES,
        'selected_jenjang': selected_jenjang,
        'selected_kelas': int(selected_kelas) if selected_kelas.isdigit() else '',
    }
    return render(request, 'datasiswa.html', context)


@login_required(login_url='login')
def riwayat_absensi_view(request):
    absensi_list = Absensi.objects.select_related(
        'siswa', 'siswa__kelas').all().order_by('-tanggal', '-jam_masuk')
    siswa_qs = Siswa.objects.select_related('kelas').all().order_by('kelas__nama_kelas', 'nama')

    jenjang = request.GET.get('jenjang', '')
    kelas_id = request.GET.get('kelas_id', '')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    status = request.GET.get('status', '')

    if jenjang:
        absensi_list = absensi_list.filter(siswa__kelas__jenjang=jenjang)
        siswa_qs = siswa_qs.filter(kelas__jenjang=jenjang)
    if kelas_id:
        absensi_list = absensi_list.filter(siswa__kelas_id=kelas_id)
        siswa_qs = siswa_qs.filter(kelas_id=kelas_id)
    if start_date:
        absensi_list = absensi_list.filter(tanggal__gte=start_date)
    if end_date:
        absensi_list = absensi_list.filter(tanggal__lte=end_date)
    if status == 'tepat':
        absensi_list = absensi_list.exclude(
            models.Q(status_kehadiran__icontains='Telat') | models.Q(status_kehadiran__icontains='Terlambat')
        )
    elif status == 'terlambat':
        absensi_list = absensi_list.filter(
            models.Q(status_kehadiran__icontains='Telat') | models.Q(status_kehadiran__icontains='Terlambat')
        )

    # Hitung rekap per siswa dari absensi_list yang sudah terfilter
    stats_map = {}
    total_tepat = 0
    total_terlambat = 0
    for a in absensi_list:
        is_late = 'telat' in (a.status_kehadiran or '').lower() or 'terlambat' in (a.status_kehadiran or '').lower()
        if is_late:
            total_terlambat += 1
        else:
            total_tepat += 1
        st = stats_map.setdefault(a.siswa_id, {'hadir': 0, 'tepat': 0, 'terlambat': 0, 'pulang': 0})
        st['hadir'] += 1
        st['terlambat' if is_late else 'tepat'] += 1
        if a.jam_keluar:
            st['pulang'] += 1

    rekap_siswa = []
    for s in siswa_qs:
        st = stats_map.get(s.id, {'hadir': 0, 'tepat': 0, 'terlambat': 0, 'pulang': 0})
        rekap_siswa.append({
            'siswa': s,
            'hadir': st['hadir'],
            'tepat': st['tepat'],
            'terlambat': st['terlambat'],
            'belum_pulang': st['hadir'] - st['pulang'],
        })

    if request.GET.get('export') == 'excel':
        wb = openpyxl.Workbook()
        # Sheet 1: Rekap Kehadiran Siswa
        ws_rekap = wb.active
        ws_rekap.title = "Rekap Kehadiran"
        ws_rekap.append(["No", "Nama Siswa", "NIK/NIS", "Kelas", "Jenjang", "Total Hadir", "Tepat Waktu", "Terlambat", "Belum Scan Pulang"])
        for idx, r in enumerate(rekap_siswa, 1):
            s = r['siswa']
            ws_rekap.append([
                idx, s.nama, s.nik,
                s.kelas.nama_kelas if s.kelas else "-",
                s.kelas.jenjang if s.kelas else "-",
                r['hadir'], r['tepat'], r['terlambat'], r['belum_pulang']
            ])

        # Sheet 2: Detail Riwayat Absensi
        ws_detail = wb.create_sheet(title="Detail Absensi")
        ws_detail.append(["No", "Tanggal", "Hari", "Nama Siswa", "NIK/NIS", "Kelas", "Jenjang", "Jam Masuk", "Jam Keluar", "Status"])
        for idx, a in enumerate(absensi_list, 1):
            ws_detail.append([
                idx,
                a.tanggal.strftime("%Y-%m-%d"),
                a.hari,
                a.siswa.nama,
                a.siswa.nik,
                a.siswa.kelas.nama_kelas if a.siswa.kelas else "-",
                a.siswa.kelas.jenjang if a.siswa.kelas else "-",
                a.jam_masuk.strftime("%H:%M:%S") if a.jam_masuk else "-",
                a.jam_keluar.strftime("%H:%M:%S") if a.jam_keluar else "Belum Pulang",
                a.status_kehadiran or "Tepat Waktu",
            ])

        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response["Content-Disposition"] = 'attachment; filename="Rekap_Absensi.xlsx"'
        wb.save(response)
        return response

    context = {
        'data_absensi': absensi_list,
        'rekap_siswa': rekap_siswa,
        'total_hadir': total_tepat + total_terlambat,
        'total_tepat': total_tepat,
        'total_terlambat': total_terlambat,
        'total_siswa_filter': len(rekap_siswa),
        'daftar_kelas': Kelas.objects.all(),
        'jenjang_choices': Kelas.JENJANG_CHOICES,
        'selected_jenjang': jenjang,
        'selected_kelas': int(kelas_id) if kelas_id.isdigit() else '',
        'start_date': start_date,
        'end_date': end_date,
        'selected_status': status,
    }
    return render(request, 'riwayatabsensi.html', context)


@login_required(login_url='login')
def registrasi_rfid_view(request):
    # Cek apakah ada kartu unknown terakhir (untuk auto-fill)
    last_log = RfidLog.objects.order_by('-id').first()
    suggested_uid = ""

    if last_log and last_log.status == 'unknown':
        suggested_uid = last_log.rfid_uid

    check_result = None  # Variabel untuk menampung hasil pengecekan kartu

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'check':
            # Logic Pengecekan Kartu
            rfid_check = (request.POST.get('rfid_uid') or '').strip()
            if rfid_check:
                try:
                    siswa = Siswa.objects.select_related('kelas').get(rfid_uid=rfid_check)
                    check_result = {
                        'status': 'registered',
                        'siswa': siswa,
                        'message': 'Kartu Terdaftar'
                    }
                    messages.info(
                        request, f"Kartu terdaftar atas nama: {siswa.nama}")
                except Siswa.DoesNotExist:
                    check_result = {
                        'status': 'available',
                        'uid': rfid_check,
                        'message': 'Kartu Belum Terdaftar (Tersedia)'
                    }
                    messages.info(
                        request, "Kartu belum terdaftar. Bisa digunakan.")
        elif action == 'unlink':
            # Lepas kartu RFID dari siswa yang salah
            source_id = request.POST.get('source_siswa_id')
            try:
                siswa_lama = Siswa.objects.get(id=source_id)
                uid_lama = siswa_lama.rfid_uid
                if not uid_lama:
                    messages.warning(request, f"{siswa_lama.nama} memang belum memiliki kartu RFID.")
                else:
                    siswa_lama.rfid_uid = None
                    siswa_lama.save(update_fields=['rfid_uid'])
                    messages.success(
                        request,
                        f"Kartu RFID ({uid_lama}) berhasil dilepas dari {siswa_lama.nama}. "
                        f"Kartu kini tersedia untuk didaftarkan ke siswa lain."
                    )
                return redirect('registrasi_rfid')
            except Siswa.DoesNotExist:
                messages.error(request, "Data siswa pemilik kartu tidak ditemukan.")
        elif action == 'transfer':
            # Pindahkan kartu RFID langsung ke siswa lain dalam 1 transaksi atomik
            source_id = request.POST.get('source_siswa_id')
            target_id = request.POST.get('target_siswa_id')
            if not source_id or not target_id:
                messages.error(request, "Pilih siswa tujuan terlebih dahulu untuk memindahkan kartu.")
            elif str(source_id) == str(target_id):
                messages.warning(request, "Siswa tujuan sama dengan pemilik kartu saat ini.")
            else:
                try:
                    with transaction.atomic():
                        siswa_lama = Siswa.objects.select_for_update().get(id=source_id)
                        siswa_baru = Siswa.objects.select_for_update().get(id=target_id)
                        uid_pindah = siswa_lama.rfid_uid
                        if not uid_pindah:
                            messages.error(request, f"{siswa_lama.nama} tidak memiliki kartu RFID untuk dipindahkan.")
                        elif siswa_baru.rfid_uid:
                            messages.error(
                                request,
                                f"{siswa_baru.nama} sudah memiliki kartu RFID ({siswa_baru.rfid_uid}). "
                                f"Lepas kartu miliknya terlebih dahulu sebelum memindahkan."
                            )
                        else:
                            siswa_lama.rfid_uid = None
                            siswa_lama.save(update_fields=['rfid_uid'])
                            siswa_baru.rfid_uid = uid_pindah
                            siswa_baru.save(update_fields=['rfid_uid'])
                            messages.success(
                                request,
                                f"Kartu RFID ({uid_pindah}) berhasil dipindahkan dari "
                                f"{siswa_lama.nama} ke {siswa_baru.nama}."
                            )
                            return redirect('registrasi_rfid')
                except Siswa.DoesNotExist:
                    messages.error(request, "Data siswa asal atau tujuan tidak ditemukan.")
                except Exception as e:
                    messages.error(request, f"Gagal memindahkan kartu: {e}")
        else:
            # Logic Registrasi (Existing / Baru)
            rfid_uid = (request.POST.get('rfid_uid') or '').strip()
            siswa_id = request.POST.get('siswa_id')  # ID Siswa Existing

            # Opsi 1: Link ke siswa existing
            if siswa_id:
                try:
                    siswa = Siswa.objects.get(id=siswa_id)
                    # Cek apakah UID sudah dipakai orang lain
                    if Siswa.objects.exclude(id=siswa.id).filter(rfid_uid=rfid_uid).exists():
                        messages.error(
                            request, f"RFID {rfid_uid} sudah dipakai siswa lain!")
                    else:
                        siswa.rfid_uid = rfid_uid
                        siswa.save()
                        messages.success(
                            request, f"Kartu berhasil dihubungkan ke {siswa.nama}")
                        return redirect('registrasi_rfid')
                except Siswa.DoesNotExist:
                    messages.error(request, "Data siswa tidak ditemukan.")

            # Opsi 2: Buat siswa baru (Fallback jika admin mengisi manual data baru)
            else:
                nama = request.POST.get('nama')
                nik = request.POST.get('nik')
                kelas_id = request.POST.get('kelas_id')
                no_telepon = request.POST.get('no_telepon')

                if not nama:  # Minimal nama harus ada
                    messages.error(request, "Pilih siswa atau isi data baru!")
                elif Siswa.objects.filter(rfid_uid=rfid_uid).exists():
                    messages.error(
                        request, f"RFID UID {rfid_uid} sudah digunakan!")
                elif Siswa.objects.filter(nik=nik).exists():
                    messages.error(request, f"NIK {nik} sudah terdaftar!")
                else:
                    try:
                        cls_obj = Kelas.objects.get(
                            id=kelas_id) if kelas_id else None
                        Siswa.objects.create(
                            nama=nama,
                            nik=nik,
                            kelas=cls_obj,
                            no_telepon=no_telepon,
                            rfid_uid=rfid_uid
                        )
                        messages.success(
                            request, f"Berhasil mendaftarkan siswa baru: {nama}")
                        return redirect('registrasi_rfid')
                    except Exception as e:
                        messages.error(request, f"Gagal menyimpan: {str(e)}")

    # Ambil 5 log unknown terakhir buat referensi admin
    unknown_logs = RfidLog.objects.filter(status='unknown').order_by('-id')[:5]

    # Ambil daftar siswa yang belum punya RFID (untuk dropdown)
    siswa_tanpa_rfid = Siswa.objects.filter(
        models.Q(rfid_uid__isnull=True) | models.Q(rfid_uid='')).order_by('nama')

    # Ambil daftar kelas untuk form baru
    daftar_kelas = Kelas.objects.all()

    context = {
        'suggested_uid': suggested_uid,
        'unknown_logs': unknown_logs,
        'siswa_tanpa_rfid': siswa_tanpa_rfid,
        'daftar_kelas': daftar_kelas,
        'check_result': check_result
    }
    return render(request, 'tambahrfid.html', context)


@login_required(login_url='login')
def edit_siswa_view(request, id):
    siswa = get_object_or_404(Siswa, id=id)
    daftar_kelas = Kelas.objects.all()

    if request.method == 'POST':
        nama = request.POST.get('nama')
        nik = request.POST.get('nik')
        kelas_id = request.POST.get('kelas_id')
        no_telepon = request.POST.get('no_telepon')
        rfid_uid = (request.POST.get('rfid_uid') or '').strip()
        hapus_rfid = request.POST.get('hapus_rfid') == '1'
        foto = request.FILES.get('foto')
        hapus_foto = request.POST.get('hapus_foto') == '1'

        try:
            # Nik unique check (exclude self)
            if Siswa.objects.exclude(id=id).filter(nik=nik).exists():
                messages.error(
                    request, f"NIK/NIS {nik} sudah digunakan siswa lain.")
            elif not hapus_rfid and rfid_uid and Siswa.objects.exclude(id=id).filter(rfid_uid=rfid_uid).exists():
                pemilik = Siswa.objects.exclude(id=id).filter(rfid_uid=rfid_uid).first()
                messages.error(
                    request,
                    f"RFID UID {rfid_uid} sudah digunakan oleh {pemilik.nama}. "
                    f"Lepas kartu dari siswa tersebut terlebih dahulu."
                )
            else:
                kelas_obj = None
                if kelas_id:
                    kelas_obj = Kelas.objects.get(id=kelas_id)

                siswa.nama = nama
                siswa.nik = nik
                siswa.kelas = kelas_obj
                siswa.no_telepon = no_telepon
                if hapus_rfid or not rfid_uid:
                    siswa.rfid_uid = None
                else:
                    siswa.rfid_uid = rfid_uid
                if hapus_foto:
                    if siswa.foto:
                        siswa.foto.delete(save=False)
                    siswa.foto = None
                elif foto:
                    siswa.foto = foto
                siswa.save()
                messages.success(
                    request, f"Data siswa {nama} berhasil diperbarui.")
                return redirect('data_siswa')
        except OSError as e:
            messages.error(
                request,
                f"Gagal menyimpan foto: penyimpanan media tidak bisa ditulis ({e}). "
                "Set env SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_BUCKET di server."
            )
        except Exception as e:
            messages.error(request, f"Gagal update: {e}")

    return render(request, 'edit_siswa.html', {'siswa': siswa, 'daftar_kelas': daftar_kelas})


@login_required(login_url='login')
def cetak_id_card_view(request, id):
    siswa = get_object_or_404(
        Siswa.objects.filter(models.Q(foto__isnull=False) & ~models.Q(foto='')),
        id=id
    )
    kelas_nama = siswa.kelas.nama_kelas if siswa.kelas else "Tanpa-Kelas"
    judul_dokumen = f"ID-Card_{siswa.nama}_{kelas_nama}_{siswa.nik}".replace(' ', '_')
    return render(request, 'cetak_id_card.html', {
        'siswa': siswa,
        'judul_dokumen': judul_dokumen
    })


@login_required(login_url='login')
def cetak_id_card_bulk_view(request):
    siswa_list = Siswa.objects.select_related('kelas').filter(
        models.Q(foto__isnull=False) & ~models.Q(foto='')
    )
    
    # Priority 1: Specific IDs from bulk selection
    ids = request.GET.get('ids')
    judul_suffix = ""
    if ids:
        id_list = [i for i in ids.split(',') if i.isdigit()]
        siswa_list = siswa_list.filter(id__in=id_list)
        judul_suffix = f"{len(id_list)}_Siswa_Pilihan"
    else:
        # Priority 2: Current filters
        jenjang = request.GET.get('jenjang')
        kelas_id = request.GET.get('kelas_id')
        parts = []
        if jenjang:
            siswa_list = siswa_list.filter(kelas__jenjang=jenjang)
            parts.append(jenjang)
        if kelas_id:
            siswa_list = siswa_list.filter(kelas_id=kelas_id)
            kelas_obj = Kelas.objects.filter(id=kelas_id).first()
            if kelas_obj:
                parts.append(kelas_obj.nama_kelas)
            else:
                parts.append(f"Kelas_{kelas_id}")
        judul_suffix = "_".join(parts) if parts else "Semua_Siswa"

    judul_dokumen = f"ID-Card_Massal_{judul_suffix}".replace(' ', '_')
            
    return render(request, 'cetak_id_card_bulk.html', {
        'siswa_list': siswa_list,
        'judul_dokumen': judul_dokumen
    })


@login_required(login_url='login')
def import_siswa_view(request):
    """Import siswa dari Excel ODS/Dapodik: nama, NISN, HP, dan kelas per baris
    mengikuti kolom 'Rombel Saat Ini'. Dropdown jenjang menentukan jenjang
    kelas yang dipakai/dibuat pada import ini."""
    if request.method != 'POST':
        return redirect('data_siswa')

    file_excel = request.FILES.get('file_excel')
    jenjang = (request.POST.get('jenjang') or 'KB').upper()

    if not file_excel:
        messages.error(request, "File tidak ditemukan.")
        return redirect('data_siswa')
    if not file_excel.name.lower().endswith('.xlsx'):
        messages.error(request, "Format file harus .xlsx")
        return redirect('data_siswa')

    try:
        items = _parse_siswa_excel(file_excel)
    except Exception as e:
        messages.error(request, f"Gagal membaca file: {e}")
        return redirect('data_siswa')

    if not items:
        messages.warning(
            request, "Tidak ada baris data yang bisa diimport. Pastikan ada kolom 'Nama'.")
        return redirect('data_siswa')

    rombel_excel = sorted({i['rombel'] for i in items if i['rombel']})
    kelas_ada = {k.nama_kelas.strip().upper(): k for k in Kelas.objects.all()}
    rombel_baru = [r for r in rombel_excel if r not in kelas_ada]

    # Rombel belum ada di tabel Kelas -> minta konfirmasi nama kelas dulu
    if rombel_baru:
        request.session[_IMPORT_SESSION_KEY] = {
            'items': items,
            'jenjang': jenjang,
            'rombel_baru': rombel_baru,
            'rombel_ada': [r for r in rombel_excel if r in kelas_ada],
        }
        return render(request, 'import_konfirmasi.html', {
            'rombel_baru': rombel_baru,
            'rombel_ada': [r for r in rombel_excel if r in kelas_ada],
            'jenjang': jenjang,
            'jenjang_choices': Kelas.JENJANG_CHOICES,
            'jumlah_baris': len(items),
        })

    hasil = _run_import_siswa(items, jenjang)
    _flash_import_result(request, hasil)
    return redirect('data_siswa')


@login_required(login_url='login')
def import_konfirmasi_view(request):
    """Langkah 2: user menentukan nama kelas untuk rombel baru, lalu import dijalankan."""
    data = request.session.get(_IMPORT_SESSION_KEY)
    if request.method != 'POST':
        return redirect('data_siswa')
    if not data:
        messages.error(
            request, "Sesi import sudah tidak tersedia. Silakan upload ulang file Excel.")
        return redirect('data_siswa')

    mapping = {}
    for i, rombel in enumerate(data.get('rombel_baru', [])):
        nama_kelas = _norm_rombel(request.POST.get(f'nama_{i}') or rombel)
        jenjang_kelas = (
            request.POST.get(f'jenjang_{i}') or data.get('jenjang') or 'KB').upper()
        mapping[rombel] = {'nama_kelas': nama_kelas,
                           'jenjang': jenjang_kelas}

    request.session.pop(_IMPORT_SESSION_KEY, None)

    hasil = _run_import_siswa(data['items'], data.get('jenjang', 'KB'), mapping)
    _flash_import_result(request, hasil)
    return redirect('data_siswa')


@login_required(login_url='login')
def export_siswa_view(request):
    """Export data semua siswa (semua kelas) ke .xlsx, opsional filter jenjang."""
    jenjang = request.GET.get('jenjang', '')
    siswa_list = Siswa.objects.select_related(
        'kelas').all().order_by('kelas__nama_kelas', 'nama')
    if jenjang:
        siswa_list = siswa_list.filter(kelas__jenjang=jenjang)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Data Siswa'
    ws.append(['No', 'Nama', 'NIK/NIS', 'Kelas', 'Jenjang',
               'No. Telepon', 'RFID UID', 'Status RFID', 'Tanggal Daftar'])

    for index, s in enumerate(siswa_list, 1):
        ws.append([
            index,
            s.nama,
            s.nik,
            s.kelas.nama_kelas if s.kelas else '-',
            s.kelas.jenjang if s.kelas else '-',
            s.no_telepon or '-',
            s.rfid_uid or '-',
            'Terdaftar' if s.rfid_uid else 'Belum Ada',
            timezone.localtime(s.created_at).strftime(
                '%Y-%m-%d %H:%M') if s.created_at else '-',
        ])

    for column, width in zip('ABCDEFGHI', (6, 32, 16, 220, 10, 18, 18, 14, 18)):
        ws.column_dimensions[column].width = width

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    label = jenjang or 'Semua'
    response['Content-Disposition'] = f'attachment; filename="Data_Siswa_{label}.xlsx"'
    wb.save(response)
    return response


@login_required(login_url='login')
def absensi_manual_view(request):
    from django.utils import timezone

    if request.method == 'POST':
        siswa_id = request.POST.get('siswa_id')
        kirim_wa = request.POST.get('kirim_wa') == '1'
        try:
            siswa = Siswa.objects.select_related('kelas').get(id=siswa_id)

            # Logika Absensi (Diadaptasi dari RfidScanView untuk Multi-Session)
            now_aware = timezone.localtime(timezone.now())
            current_time = now_aware.time()
            time_str = current_time.strftime('%H:%M')
            today = now_aware.date()

            # Ambil Jadwal dari KELAS siswa tersebut
            kelas_siswa = siswa.kelas
            nama_kelas = str(kelas_siswa) if kelas_siswa else "-"

            # Cek apakah ada absensi terbuka (belum pulang) hari ini
            open_absensi = Absensi.objects.select_related('sesi').filter(
                siswa=siswa, tanggal=today, jam_keluar__isnull=True).first()

            msg = ""
            status_type = "success"
            wa_note = ""

            # 1. Logic PULANG (Jika ada open absensi)
            if open_absensi:
                # Tentukan jadwal pulang untuk sesi ini
                if open_absensi.sesi:
                    j_pulang_mulai = open_absensi.sesi.jam_pulang_mulai
                    j_pulang_akhir = open_absensi.sesi.jam_pulang_akhir
                    nama_sesi = open_absensi.sesi.nama_sesi
                elif kelas_siswa:
                    j_pulang_mulai = kelas_siswa.jadwal_pulang_mulai
                    j_pulang_akhir = kelas_siswa.jadwal_pulang_akhir
                    nama_sesi = "Reguler"
                else:
                    j_pulang_mulai = datetime.time(12, 0)
                    j_pulang_akhir = datetime.time(17, 0)
                    nama_sesi = ""

                # Manual override: Admin boleh memulangkan kapan saja
                status_pulang = ""
                keterangan_pulang = "Tepat Waktu"
                alasan_info = "Sesuai Jadwal Kepulangan (Input Admin)"
                if current_time < j_pulang_mulai:
                    status_pulang = " (Pulang Cepat)"
                    keterangan_pulang = "Pulang Cepat"
                    alasan_info = "Izin / Pulang Lebih Awal (Input Admin)"
                elif current_time > j_pulang_akhir:
                    status_pulang = " (Telat Jemput)"
                    keterangan_pulang = "Telat Jemput"
                    alasan_info = "Penjemputan melebihi batas jadwal (Input Admin)"

                open_absensi.jam_keluar = current_time
                open_absensi.save()

                if kirim_wa and getattr(siswa, 'no_telepon', None):
                    isi_wa = (
                        f"Assalamu'alaikum Wr. Wb.\n\n"
                        f"Pemberitahuan Absensi:\n"
                        f"Nama: *{siswa.nama}*\n"
                        f"Kelas: *{nama_kelas}*\n"
                        f"Status: *Absen Pulang ({keterangan_pulang})*\n"
                        f"Waktu: *{time_str} WIB*\n"
                        f"Keterangan/Alasan: *{alasan_info}*\n\n"
                        f"Terima kasih.\n"
                        f"_Sistem Absensi Digital Al-Wafa_"
                    )
                    if kirim_wa_gateway(siswa.no_telepon, isi_wa):
                        wa_note = " — Notif WA terkirim."
                    else:
                        wa_note = " — Notif WA tidak terkirim."

                msg = f"Absen Pulang Berhasil: {siswa.nama} ({nama_sesi}){status_pulang}{wa_note}"

            # 2. Logic MASUK
            else:
                if not kelas_siswa:
                    msg = f"Siswa {siswa.nama} belum memiliki kelas. Atur kelas terlebih dahulu di menu Data Siswa."
                    status_type = "warning"
                else:
                    slots = build_class_schedule_slots(kelas_siswa)
                    absen_hari_ini = list(Absensi.objects.filter(siswa=siswa, tanggal=today))
                    completed_sesi_ids = {a.sesi_id for a in absen_hari_ini if a.sesi_id is not None}
                    reguler_completed = any(a.sesi_id is None for a in absen_hari_ini)

                    active_slot, reason_code, next_slot = pick_active_slot(
                        slots,
                        current_time,
                        completed_sesi_ids=completed_sesi_ids,
                        reguler_completed=reguler_completed,
                    )

                    if active_slot:
                        j_masuk_akhir = active_slot['jam_masuk_akhir']
                        c_nama_sesi = active_slot['nama']
                        real_sesi_obj = active_slot['sesi_obj']

                        if current_time <= j_masuk_akhir:
                            status_kehadiran = "Tepat Waktu"
                        else:
                            status_kehadiran = "Terlambat"

                        Absensi.objects.create(
                            siswa=siswa,
                            tanggal=today,
                            jam_masuk=current_time,
                            hari=now_aware.strftime("%A"),
                            status_kehadiran=status_kehadiran,
                            sesi=real_sesi_obj
                        )

                        if kirim_wa and getattr(siswa, 'no_telepon', None):
                            isi_wa = (
                                f"Assalamu'alaikum Wr. Wb.\n\n"
                                f"Pemberitahuan Absensi:\n"
                                f"Nama: *{siswa.nama}*\n"
                                f"Kelas: *{nama_kelas}*\n"
                                f"Status: *Absen Masuk ({status_kehadiran})*\n"
                                f"Waktu: *{time_str} WIB*\n\n"
                                f"Terima kasih.\n"
                                f"_Sistem Absensi Digital Al-Wafa_"
                            )
                            if kirim_wa_gateway(siswa.no_telepon, isi_wa):
                                wa_note = " — Notif WA terkirim."
                            else:
                                wa_note = " — Notif WA tidak terkirim."

                        sesi_label = f" ({c_nama_sesi})" if c_nama_sesi else ""
                        msg = f"Absen Masuk Berhasil: {siswa.nama}{sesi_label} - {status_kehadiran}{wa_note}"
                    elif reason_code == 'all_done':
                        msg = f"{siswa.nama} sudah menyelesaikan semua sesi absensi (Masuk & Pulang) hari ini."
                        status_type = "warning"
                    elif reason_code == 'too_early' and next_slot:
                        jam_buka = next_slot['jam_masuk_mulai'].strftime('%H:%M')
                        msg = f"Belum waktunya absen masuk. Sesi terdekat ({next_slot['nama']}) baru dibuka jam {jam_buka} WIB."
                        status_type = "warning"
                    else:
                        msg = f"Jadwal kelas {nama_kelas} belum tersedia."
                        status_type = "warning"

            # Log Aktivitas Manual
            RfidLog.objects.create(
                rfid_uid="MANUAL-" + str(request.user.username),
                status='success',
                keterangan=f"[MANUAL] {msg} - {siswa.kelas}"
            )

            if status_type == "success":
                messages.success(request, msg)
            else:
                messages.warning(request, msg)

        except Siswa.DoesNotExist:
            messages.error(request, "Siswa tidak ditemukan.")
        except Exception as e:
            messages.error(request, f"Terjadi kesalahan: {e}")

        return redirect('absensi_manual')

    # GET Request
    siswas = Siswa.objects.select_related(
        'kelas').all().order_by('kelas__nama_kelas', 'nama')
    return render(request, 'absensi_manual.html', {'siswas': siswas})
