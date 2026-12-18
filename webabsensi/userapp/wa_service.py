"""Layanan pengiriman WhatsApp otomatis multi-provider (Vercel-ready).

Mendukung:
1. Fonnte (direkomendasikan untuk Vercel / serverless; mendukung batch broadcast + delay)
   Env: WA_PROVIDER=fonnte (opsional, auto-detect), FONNTE_TOKEN=<token>
2. StarSender
   Env: WA_PROVIDER=starsender (opsional, auto-detect), STARSENDER_API_KEY=<key>
3. Custom Gateway (misal Wa-gateaway/server.js di VPS/Railway/Tunnel/Lokal)
   Env: WA_PROVIDER=custom, WA_GATEWAY_URL=https://.../send-message, WA_GATEWAY_SECRET=<opsional>
"""

import os
import re
import requests
from django.conf import settings


def normalisasi_nomor_wa(number):
    """Ubah nomor HP Indonesia ke format 628xxx. Kembalikan '' jika tidak valid."""
    digits = re.sub(r'\D', '', str(number or ''))
    if not digits or len(digits) < 8:
        return ''
    if digits.startswith('0'):
        return '62' + digits[1:]
    if digits.startswith('8'):
        return '62' + digits
    return digits


def _get_wa_config():
    """Ambil konfigurasi WA dari Django settings / environment variables."""
    provider = (
        getattr(settings, 'WA_PROVIDER', '') or os.environ.get('WA_PROVIDER', '')
    ).strip().lower()
    fonnte_token = (
        getattr(settings, 'FONNTE_TOKEN', '')
        or os.environ.get('FONNTE_TOKEN', '')
        or os.environ.get('WA_API_TOKEN', '')
    ).strip()
    starsender_key = (
        getattr(settings, 'STARSENDER_API_KEY', '')
        or os.environ.get('STARSENDER_API_KEY', '')
    ).strip()
    gateway_url = (
        getattr(settings, 'WA_GATEWAY_URL', '') or os.environ.get('WA_GATEWAY_URL', '')
    ).strip()
    gateway_secret = (
        getattr(settings, 'WA_GATEWAY_SECRET', '') or os.environ.get('WA_GATEWAY_SECRET', '')
    ).strip()
    broadcast_delay = (
        getattr(settings, 'WA_BROADCAST_DELAY', '')
        or os.environ.get('WA_BROADCAST_DELAY', '3-8')
    ).strip()

    # Auto-detect provider jika WA_PROVIDER belum diisi eksplisit
    if not provider:
        if fonnte_token:
            provider = 'fonnte'
        elif starsender_key:
            provider = 'starsender'
        elif gateway_url:
            provider = 'custom'
        elif not os.environ.get('VERCEL'):
            # Fallback localhost hanya di environment lokal (non-Vercel)
            provider = 'custom'
            gateway_url = 'http://localhost:3001/send-message'

    return {
        'provider': provider,
        'fonnte_token': fonnte_token,
        'starsender_key': starsender_key,
        'gateway_url': gateway_url,
        'gateway_secret': gateway_secret,
        'broadcast_delay': broadcast_delay,
    }


def get_wa_status():
    """Ringkasan status konfigurasi WA Gateway untuk ditampilkan di Dashboard Admin.
    Tidak pernah mengembalikan token/secret.
    """
    cfg = _get_wa_config()
    provider = cfg['provider']

    if provider == 'fonnte' and cfg['fonnte_token']:
        return {
            'configured': True,
            'provider': 'fonnte',
            'provider_label': 'Fonnte',
            'detail': 'Token Fonnte terkonfigurasi dan siap mengirim notifikasi otomatis.',
        }
    if provider == 'starsender' and cfg['starsender_key']:
        return {
            'configured': True,
            'provider': 'starsender',
            'provider_label': 'StarSender',
            'detail': 'API Key StarSender terkonfigurasi dan siap mengirim notifikasi otomatis.',
        }
    if provider == 'custom' and cfg['gateway_url']:
        return {
            'configured': True,
            'provider': 'custom',
            'provider_label': 'Custom Gateway',
            'detail': f"Menggunakan endpoint custom ({cfg['gateway_url']}).",
        }
    return {
        'configured': False,
        'provider': '',
        'provider_label': 'Belum Aktif',
        'detail': 'Tambahkan FONNTE_TOKEN di Environment Variables Vercel (atau .env lokal) lalu redeploy.',
    }


def _send_fonnte(target_str, message, token, delay=None, timeout=10):
    """Kirim pesan tunggal atau massal via Fonnte REST API. Mengembalikan (ok, info)."""
    if not token:
        msg = "FONNTE_TOKEN belum dikonfigurasi."
        print(f"DEBUG WA (Fonnte): {msg}")
        return False, msg

    payload = {
        'target': target_str,
        'message': message,
        'countryCode': '62',
    }
    if delay:
        payload['delay'] = str(delay)

    try:
        response = requests.post(
            'https://api.fonnte.com/send',
            headers={'Authorization': token},
            data=payload,
            timeout=timeout,
        )
        if response.status_code != 200:
            msg = f"HTTP {response.status_code} dari Fonnte: {response.text[:150]}"
            print(f"DEBUG WA (Fonnte) {msg}")
            return False, msg
        try:
            body = response.json()
            if body.get('status') is False:
                reason = body.get('reason') or str(body)
                print(f"DEBUG WA (Fonnte) ditolak: {reason}")
                return False, f"Fonnte menolak pengiriman: {reason}"
            detail = body.get('detail') or 'Pesan berhasil diproses Fonnte.'
            return True, str(detail)
        except ValueError:
            return True, 'Pesan berhasil dikirim via Fonnte.'
    except Exception as e:
        msg = f"Gagal menghubungi server Fonnte: {e}"
        print(f"DEBUG WA (Fonnte) Error: {e}")
        return False, msg


def _send_starsender(clean_no, message, api_key, timeout=10):
    """Kirim pesan via StarSender REST API. Mengembalikan (ok, info)."""
    if not api_key:
        msg = "STARSENDER_API_KEY belum dikonfigurasi."
        print(f"DEBUG WA (StarSender): {msg}")
        return False, msg

    try:
        response = requests.post(
            'https://api.starsender.online/api/send',
            headers={
                'Authorization': api_key,
                'Content-Type': 'application/json',
            },
            json={
                'messageType': 'text',
                'to': clean_no,
                'body': message,
            },
            timeout=timeout,
        )
        if response.status_code != 200:
            msg = f"HTTP {response.status_code} dari StarSender: {response.text[:150]}"
            print(f"DEBUG WA (StarSender) {msg}")
            return False, msg
        try:
            body = response.json()
            if body.get('success') is False or body.get('status') is False:
                reason = body.get('message') or str(body)
                print(f"DEBUG WA (StarSender) ditolak: {reason}")
                return False, f"StarSender menolak pengiriman: {reason}"
        except ValueError:
            pass
        return True, 'Pesan berhasil dikirim via StarSender.'
    except Exception as e:
        msg = f"Gagal menghubungi StarSender: {e}"
        print(f"DEBUG WA (StarSender) Error: {e}")
        return False, msg


def _send_custom(clean_no, message, gateway_url, secret='', timeout=8):
    """Kirim pesan ke Node.js Wa-gateaway sendiri. Mengembalikan (ok, info)."""
    if not gateway_url:
        msg = "WA_GATEWAY_URL belum dikonfigurasi."
        print(f"DEBUG WA (Custom): {msg}")
        return False, msg

    headers = {'Content-Type': 'application/json'}
    if secret:
        headers['X-API-KEY'] = secret

    try:
        response = requests.post(
            gateway_url,
            headers=headers,
            json={'number': clean_no, 'message': message},
            timeout=timeout,
        )
        if response.status_code == 200:
            return True, f"Pesan berhasil dikirim via Custom Gateway ({gateway_url})."
        return False, f"Custom Gateway merespons HTTP {response.status_code}: {response.text[:150]}"
    except Exception as e:
        msg = f"Koneksi ke Custom Gateway gagal: {e}"
        print(f"DEBUG WA (Custom Gateway) Gagal: {e}")
        return False, msg


def kirim_wa_gateway_detail(number, message):
    """Kirim satu pesan WhatsApp dan kembalikan tuple (berhasil: bool, keterangan: str)."""
    clean_no = normalisasi_nomor_wa(number)
    if not clean_no:
        return False, "Nomor WhatsApp tidak valid (minimal 8 digit angka)."

    cfg = _get_wa_config()
    provider = cfg['provider']

    if not provider:
        msg = "Belum ada provider WA aktif. Set FONNTE_TOKEN di Environment Variables Vercel / .env."
        print(f"DEBUG WA: {msg}")
        return False, msg

    if provider == 'fonnte':
        return _send_fonnte(clean_no, message, cfg['fonnte_token'])
    if provider == 'starsender':
        return _send_starsender(clean_no, message, cfg['starsender_key'])
    if provider == 'custom':
        return _send_custom(clean_no, message, cfg['gateway_url'], cfg['gateway_secret'])

    msg = f"Provider WA '{provider}' tidak dikenali."
    print(f"DEBUG WA: {msg}")
    return False, msg


def kirim_wa_gateway(number, message):
    """Kirim satu pesan WhatsApp menggunakan provider aktif dari env (return bool)."""
    ok, _ = kirim_wa_gateway_detail(number, message)
    return ok


def kirim_wa_broadcast(numbers, message, delay=None):
    """Kirim broadcast ke banyak nomor dengan aman di Vercel.

    - Untuk Fonnte: menggabungkan target dalam batch + parameter delay di server Fonnte
      sehingga cepat (tidak kena timeout Vercel) dan aman dari spam/banned.
    - Untuk provider lain: mengirim satu per satu ke nomor unik yang valid.

    Mengembalikan jumlah nomor yang berhasil diproses/diantrekan.
    """
    unique_numbers = []
    seen = set()
    for num in numbers:
        clean = normalisasi_nomor_wa(num)
        if clean and clean not in seen:
            seen.add(clean)
            unique_numbers.append(clean)

    if not unique_numbers:
        return 0

    cfg = _get_wa_config()
    provider = cfg['provider']

    if not provider:
        print("DEBUG WA Broadcast: Belum ada provider WA aktif.")
        return 0

    if provider == 'fonnte':
        delay_val = delay or cfg['broadcast_delay'] or '3-8'
        sent_count = 0
        # Kirim per batch 250 nomor agar payload tetap ringkas
        batch_size = 250
        for i in range(0, len(unique_numbers), batch_size):
            batch = unique_numbers[i:i + batch_size]
            target_str = ','.join(batch)
            ok, _ = _send_fonnte(target_str, message, cfg['fonnte_token'], delay=delay_val, timeout=15)
            if ok:
                sent_count += len(batch)
        return sent_count

    sent_count = 0
    for clean_no in unique_numbers:
        if kirim_wa_gateway(clean_no, message):
            sent_count += 1
    return sent_count
