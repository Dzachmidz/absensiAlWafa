"""Helper pemilihan jadwal kelas (Jadwal Utama + Jadwal Sesi tambahan).

Aturan:
- Setiap kelas memiliki jadwal utama (Reguler: jadwal_masuk_mulai..jadwal_pulang_akhir)
  serta opsional daftar JadwalSesi tambahan (misalnya Sesi Sore).
- Jika ada JadwalSesi yang jam mulainya berdekatan (< 2 jam) dengan jadwal utama kelas,
  JadwalSesi tersebut dianggap menggantikan jadwal utama pada rentang waktu itu agar
  tidak terjadi jadwal ganda.
- Jika JadwalSesi berada di rentang waktu berbeda (misal Utama = Pagi 06:00,
  Sesi Tambahan = Sore 15:00), KEDUANYA aktif sesuai jamnya masing-masing.
"""


def _time_to_minutes(t):
    return t.hour * 60 + t.minute


def build_class_schedule_slots(kelas_siswa, waktu_opertasional=None):
    """Kembalikan daftar slot jadwal terurut berdasarkan jam_masuk_mulai.

    Setiap item berupa dict:
      {
        'nama': str,
        'sesi_obj': JadwalSesi | None,
        'jam_masuk_mulai': time,
        'jam_masuk_akhir': time,
        'jam_pulang_mulai': time,
        'jam_pulang_akhir': time,
      }
    """
    slots = []

    if kelas_siswa is None:
        if waktu_operasional is not None:
            slots.append({
                'nama': 'Reguler',
                'sesi_obj': None,
                'jam_masuk_mulai': waktu_operasional.jam_masuk_mulai,
                'jam_masuk_akhir': waktu_operasional.jam_masuk_akhir,
                'jam_pulang_mulai': waktu_operasional.jam_pulang_mulai,
                'jam_pulang_akhir': waktu_operasional.jam_pulang_akhir,
            })
        return slots

    sessions = list(kelas_siswa.sesi_jadwal.all())

    # Cek apakah jadwal utama kelas sudah dicakup oleh salah satu JadwalSesi
    # (jarak jam masuk mulai < 120 menit)
    utama_minutes = _time_to_minutes(kelas_siswa.jadwal_masuk_mulai)
    utama_tercakup = any(
        abs(_time_to_minutes(ses.jam_masuk_mulai) - utama_minutes) < 120
        for ses in sessions
    )

    if not utama_tercakup:
        slots.append({
            'nama': 'Reguler',
            'sesi_obj': None,
            'jam_masuk_mulai': kelas_siswa.jadwal_masuk_mulai,
            'jam_masuk_akhir': kelas_siswa.jadwal_masuk_akhir,
            'jam_pulang_mulai': kelas_siswa.jadwal_pulang_mulai,
            'jam_pulang_akhir': kelas_siswa.jadwal_pulang_akhir,
        })

    for ses in sessions:
        slots.append({
            'nama': ses.nama_sesi,
            'sesi_obj': ses,
            'jam_masuk_mulai': ses.jam_masuk_mulai,
            'jam_masuk_akhir': ses.jam_masuk_akhir,
            'jam_pulang_mulai': ses.jam_pulang_mulai,
            'jam_pulang_akhir': ses.jam_pulang_akhir,
        })

    slots.sort(key=lambda s: s['jam_masuk_mulai'])
    return slots


def pick_active_slot(slots, current_time, completed_sesi_ids=None, reguler_completed=False):
    """Pilih slot jadwal yang paling relevan untuk absen masuk pada current_time.

    Mengembalikan tuple (selected_slot, reason_code, next_slot):
      - selected_slot: slot yang valid & belum selesai hari ini (atau None)
      - reason_code: 'ok' | 'no_schedule' | 'all_done' | 'too_early'
      - next_slot: slot berikutnya yang belum mulai (berguna saat reason_code == 'too_early')
    """
    if not slots:
        return None, 'no_schedule', None

    completed_sesi_ids = set(completed_sesi_ids or [])

    def is_slot_done(slot):
        if slot['sesi_obj'] is None:
            return bool(reguler_completed)
        return slot['sesi_obj'].id in completed_sesi_ids

    unfinished = [s for s in slots if not is_slot_done(s)]
    if not unfinished:
        return None, 'all_done', None

    # Prioritas 1: slot yang sedang berada di dalam rentang [jam_masuk_mulai .. jam_pulang_akhir]
    for slot in unfinished:
        if slot['jam_masuk_mulai'] <= current_time <= slot['jam_pulang_akhir']:
            return slot, 'ok', None

    # Prioritas 2: slot terbaru yang jam_masuk_mulai-nya sudah terlewati
    started = [s for s in unfinished if s['jam_masuk_mulai'] <= current_time]
    if started:
        started.sort(key=lambda s: s['jam_masuk_mulai'], reverse=True)
        return started[0], 'ok', None

    # Semua slot yang tersisa belum mencapai jam_masuk_mulai
    upcoming = sorted(unfinished, key=lambda s: s['jam_masuk_mulai'])
    return None, 'too_early', upcoming[0]
