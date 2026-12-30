import re
import math
import traceback
from time import monotonic
from datetime import date
from pathlib import Path
from supabase import create_client

import pandas as pd
import streamlit as st

from modules.uttp.sertifikat_uttp_generator import (
    generate_sertifikat_uttp_pdf,
)

from modules.timbangan.cerapan_timbangan_generator import (
    generate_cerapan_pdf,
)
from modules.timbangan.form_peminjaman_standar_timbangan_generator import (
    generate_form_peminjaman_standar_timbangan_pdf
)

from modules.timbangan.form_peminjaman_ctt_timbangan_generator import (
    generate_form_peminjaman_ctt_timbangan_pdf
)
from modules.utils_perusahaan import ambil_kecamatan_dari_alamat
from modules.utils_supabase import ambil_semua_baris

def find_project_root():
    current = Path(__file__).resolve()

    for parent in [current.parent] + list(current.parents):
        if (parent / "modules").exists() or (parent / "app.py").exists():
            return parent

    return current.parent


PROJECT_ROOT = find_project_root()
OUTPUT_DIR = PROJECT_ROOT / "output" / "uttp"

BEJANA_PRESET_UTTP = {
    "100 L": {
        "merek": "ANKATAMA",
        "tipe_no_seri": "Basah / ATM 01324 / 2022",
        "volume_nominal": "100 L",
        "koefisien_muai": "0,0000477 / °C",
        "sb": 0.005,
        "waktu_tetesan": "30 s",
    },
    "5000 L": {
        "merek": "ANKATAMA",
        "tipe_no_seri": "Basah / ATM 01321",
        "volume_nominal": "5000 L",
        "koefisien_muai": "0,0000477 / °C",
        "sb": 0.0,
        "waktu_tetesan": "30 s",
    },
}

# =====================================================================
# NOMOR ORDER UTTP: PAKAI ULANG JIKA PERUSAHAAN + TANGGAL SAMA
# =====================================================================

def _uttp_nomor_order_siap_pakai(nomor):
    """True kalau nomor order sudah terisi dan bukan template 0000."""
    if not nomor:
        return False

    teks = str(nomor).strip()
    if not teks:
        return False

    depan = teks.split("/")[0].strip()
    if not depan.isdigit():
        return False

    return int(depan) > 0


def _uttp_ke_iso_tanggal(nilai_tanggal):
    """Ubah date / datetime / string menjadi format YYYY-MM-DD."""
    from datetime import datetime

    if nilai_tanggal is None:
        return None

    if hasattr(nilai_tanggal, "strftime"):
        return nilai_tanggal.strftime("%Y-%m-%d")

    teks = str(nilai_tanggal).strip()
    for pola in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(teks, pola).strftime("%Y-%m-%d")
        except ValueError:
            continue

    return teks


def _uttp_nama_normal(nama):
    """Rapikan nama untuk perbandingan: huruf besar, spasi ganda dibuang."""
    return " ".join(str(nama or "").upper().split())


def _ambil_nama_perusahaan_form_uttp():
    """Ambil nama perusahaan dari session_state form UTTP."""
    daftar_kunci = (
        "uttp_nama_perusahaan",
        "nama_perusahaan",
        "uttp_perusahaan_manual",
    )

    for kunci in daftar_kunci:
        nilai = st.session_state.get(kunci)
        if nilai and str(nilai).strip():
            return str(nilai).strip()

    for kunci, nilai in st.session_state.items():
        if not isinstance(kunci, str) or not isinstance(nilai, str):
            continue
        if not nilai.strip():
            continue

        kunci_kecil = kunci.lower()
        cocok = "nama" in kunci_kecil and (
            "perusahaan" in kunci_kecil or "pemilik" in kunci_kecil
        )
        if cocok:
            return nilai.strip()

    return ""


def _uttp_cari_perusahaan_id(supabase, nama):
    """
    Cari id perusahaan dari nama.
    Cara 1: cocok persis.
    Cara 2: cocok setelah dinormalisasi (spasi ganda / huruf besar-kecil),
    menyesuaikan cara kerja simpan_atau_update_perusahaan_uttp yang
    mencocokkan nama dengan ilike.
    """
    nama = str(nama or "").strip()
    if not nama:
        return None

    res_persis = (
        supabase.table("perusahaan")
        .select("id, nama_perusahaan")
        .eq("nama_perusahaan", nama)
        .limit(1)
        .execute()
    )
    if res_persis.data:
        return res_persis.data[0]["id"]

    target = _uttp_nama_normal(nama)
    res_mirip = (
        supabase.table("perusahaan")
        .select("id, nama_perusahaan")
        .ilike("nama_perusahaan", f"%{nama}%")
        .limit(50)
        .execute()
    )
    for baris in (res_mirip.data or []):
        if _uttp_nama_normal(baris.get("nama_perusahaan")) == target:
            return baris["id"]

    return None


def cari_nomor_order_sebelumnya_uttp(
    nama_perusahaan,
    tanggal_pengujian,
    perusahaan_id=None,
):
    """
    Cari nomor order yang sudah ada untuk perusahaan + tanggal pengujian sama.
    Membaca tabel `pengujian`, jadi berlaku lintas modul
    (Timbangan biasa, Jembatan, PUBBM, UTTP Umum).

    Ketemu  : kembalikan nomor order (dipakai ulang)
    Tidak ada: kembalikan None
    """
    from supabase import create_client

    try:
        tanggal_iso = _uttp_ke_iso_tanggal(tanggal_pengujian)
        if not tanggal_iso:
            return None

        supabase = create_client(
            st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_KEY"]
        )

        # 1. tentukan perusahaan_id
        if not perusahaan_id:
            if not str(nama_perusahaan or "").strip():
                return None

            perusahaan_id = _uttp_cari_perusahaan_id(
                supabase, nama_perusahaan
            )
            if not perusahaan_id:
                return None

        # 2. daftar uttp milik perusahaan ini (jalur cadangan)
        res_uttp = (
            supabase.table("uttp")
            .select("id")
            .eq("perusahaan_id", perusahaan_id)
            .limit(500)
            .execute()
        )
        uttp_ids = {
            baris.get("id")
            for baris in (res_uttp.data or [])
            if baris.get("id") is not None
        }

        # 3. semua pengujian pada tanggal itu
        res_pengujian = (
            supabase.table("pengujian")
            .select("id, nomor_order, perusahaan_id, uttp_id")
            .eq("tanggal_pengujian", tanggal_iso)
            .order("id", desc=False)
            .limit(500)
            .execute()
        )

        for baris in (res_pengujian.data or []):
            nomor = baris.get("nomor_order")
            if not _uttp_nomor_order_siap_pakai(nomor):
                continue

            id_perusahaan_baris = baris.get("perusahaan_id")
            id_uttp_baris = baris.get("uttp_id")

            milik_perusahaan = (
                id_perusahaan_baris == perusahaan_id
                or (not id_perusahaan_baris and id_uttp_baris in uttp_ids)
            )

            if milik_perusahaan:
                return str(nomor).strip()

    except Exception as e:
        st.warning(f"Gagal mengecek nomor order sebelumnya: {e}")

    return None

# =========================================================
# CERAPAN UTTP - INPUT PENGUKURAN PER ALAT (SAMPLE)
# =========================================================

VISUAL_ITEMS_CERAPAN_UTTP = [
    "Timbangan bersih, kering dan tidak berkarat",
    "Bahan & Konstruksi Sesuai (Tera)",
    "Posisi timbangan datar",
    "Telah dilakukan pemanasan timbangan",
]


def teks_bkd_cerapan_uttp(koef):
    if koef == 0.5:
        return "±0.5e"
    if koef == 1.0:
        return "±1e"
    if koef == 1.5:
        return "±1.5e"
    if koef == 2.0:
        return "±2e"
    if koef == 3.0:
        return "±3e"
    if koef > 0:
        return f"±{koef:g}e"
    return ""

def _desimal_dari_angka_uttp(nilai):
    """Jumlah angka desimal sebuah nilai (0.005 menjadi 3, 5 menjadi 0)."""
    try:
        teks = f"{float(nilai):.10f}".rstrip("0")
    except (TypeError, ValueError):
        return 0

    if "." not in teks:
        return 0

    return len(teks.split(".")[1])


def hitung_muatan_uji_cerapan_uttp(
    kelas,
    e_kg,
    kapasitas_max_kg,
    jumlah_titik,
):
    """
    Titik muatan uji (kg), disalin dari aturan aplikasi Timbangan.
    3 titik : Minimum, 50% Maksimum, Maksimum.
    5 titik : Minimum, tiga titik tengah, Maksimum.
    """
    kelas = str(kelas or "III").strip()
    e_kg = float(e_kg or 0)
    kapasitas_max_kg = float(kapasitas_max_kg or 0)

    if e_kg <= 0 or kapasitas_max_kg <= 0:
        return [0.0] * int(jumlah_titik)

    if kelas == "II":
        faktor_min = 50 if e_kg >= 0.0001 else 20
    else:
        faktor_min = {
            "I": 100,
            "III": 20,
            "IIII": 10,
        }.get(kelas, 20)

    minimum_kg = min(faktor_min * e_kg, kapasitas_max_kg)

    if int(jumlah_titik) == 3:
        return [
            minimum_kg,
            kapasitas_max_kg * 0.5,
            kapasitas_max_kg,
        ]

    if abs(minimum_kg - kapasitas_max_kg) < 1e-12:
        return [kapasitas_max_kg] * 5

    def valid_middle(nilai):
        return minimum_kg < nilai < kapasitas_max_kg

    def finalize(kandidat):
        tengah = []

        for nilai in kandidat:
            nilai = round(float(nilai), 12)
            if valid_middle(nilai) and nilai not in tengah:
                tengah.append(nilai)

        if len(tengah) < 3:
            for pecahan in (0.25, 0.50, 0.75):
                nilai = round(kapasitas_max_kg * pecahan, 12)
                if valid_middle(nilai) and nilai not in tengah:
                    tengah.append(nilai)
                if len(tengah) >= 3:
                    break

        if len(tengah) < 3:
            rentang = kapasitas_max_kg - minimum_kg
            for pecahan in (0.20, 0.40, 0.60, 0.80):
                nilai = round(minimum_kg + rentang * pecahan, 12)
                if valid_middle(nilai) and nilai not in tengah:
                    tengah.append(nilai)
                if len(tengah) >= 3:
                    break

        tengah = sorted(tengah)

        if len(tengah) > 3:
            pilihan = [
                tengah[0],
                tengah[len(tengah) // 2],
                tengah[-1],
            ]
            tengah = sorted(set(pilihan))

        while len(tengah) < 3:
            tengah.append(tengah[-1] if tengah else minimum_kg)

        return [
            minimum_kg,
            tengah[0],
            tengah[1],
            tengah[2],
            kapasitas_max_kg,
        ]

    if kelas == "II":
        titik_5000e = 5000 * e_kg
        titik_20000e = 20000 * e_kg
        titik_100000e = 100000 * e_kg

        if valid_middle(titik_100000e):
            return finalize([
                titik_5000e,
                titik_20000e,
                titik_100000e,
            ])

        if valid_middle(titik_20000e):
            titik_sebelum = titik_20000e * 0.5
            if not (titik_5000e < titik_sebelum < titik_20000e):
                titik_sebelum = (titik_5000e + titik_20000e) / 2.0
            return finalize([
                titik_5000e,
                titik_sebelum,
                titik_20000e,
            ])

        if valid_middle(titik_5000e):
            return finalize([
                titik_5000e,
                0.50 * kapasitas_max_kg,
                0.75 * kapasitas_max_kg,
            ])

        return finalize([
            0.25 * kapasitas_max_kg,
            0.50 * kapasitas_max_kg,
            0.75 * kapasitas_max_kg,
        ])

    faktor_tengah = {
        "I": [50000, 200000, 1000000],
        "III": [500, 1000, 2000],
        "IIII": [50, 200, 1000],
    }.get(kelas, [500, 1000, 2000])

    kandidat = [
        faktor * e_kg
        for faktor in faktor_tengah
        if valid_middle(faktor * e_kg)
    ]

    return finalize(kandidat)


def render_input_cerapan_uttp(
    index,
    nama_alat,
    data_lama,
    tampilkan_checkbox=True,
):
    """
    Input pengukuran cerapan versi LITE.
    - e = daya baca, kelas mengikuti isian user di form input data.
    - Visual: default tercentang semua, kecuali "Bahan & Konstruksi
      Sesuai (Tera)" yang hanya tercentang untuk jenis pengujian Tera.
    - Penunjukan selalu sama dengan Muatan Uji (disabled), jadi hasil SAH.
    - BKD dihitung otomatis dari muatan uji (kebenaran, eksentrisitas,
      repetability) mengikuti aturan aplikasi Timbangan.
    """
    data_lama = data_lama or {}
    cerapan_lama = data_lama.get("data_cerapan") or {}

    nama_alat_kecil = str(nama_alat or "").strip().lower()
    is_neraca_obat = nama_alat_kecil in {
        "neraca obat",
        "timbangan neraca obat",
    }
    is_timbangan_meja = nama_alat_kecil in {
        "timbangan meja",
        "meja",
    }

    cukup_satu_baris = is_neraca_obat or is_timbangan_meja

    satuan = str(data_lama.get("satuan", "kg") or "kg").strip()

    data_uttp = st.session_state.get("uttp_saved_data", {}) or {}
    jenis_pengujian = str(
        data_uttp.get("jenis_pengujian", "Tera Ulang") or "Tera Ulang"
    ).strip()

    kapasitas_kg = angka_numeric_uttp(data_lama.get("kapasitas")) or 0.0
    daya_baca_kg = angka_numeric_uttp(data_lama.get("daya_baca")) or 0.0
    kelas_uttp = str(data_lama.get("kelas", "") or "III").strip()

    if daya_baca_kg <= 0:
        daya_baca_kg = 0.0

    # ---- interval skala verifikasi (e) ----
    if is_neraca_obat:
        interval_skala_kg = kapasitas_kg / 10000.0
    elif is_timbangan_meja:
        interval_skala_kg = kapasitas_kg / 1000.0
    else:
        interval_skala_kg = daya_baca_kg

    desimal_tampil = _desimal_dari_angka_uttp(interval_skala_kg)
    step_tampil = interval_skala_kg if interval_skala_kg > 0 else 0.001
    format_tampil = f"%.{desimal_tampil}f"


    if tampilkan_checkbox:
        kunci_sample = f"uttp_rincian_sample_{index}"
        if kunci_sample not in st.session_state:
            st.session_state[kunci_sample] = bool(
                data_lama.get("sample_cerapan", False)
            )

        sample_cerapan = st.checkbox(
            "Jadikan sample cerapan",
            key=kunci_sample,
        )

        if not sample_cerapan:
            return False, {}

    # ---- kapasitas minimum ----
    if is_neraca_obat:
        kapasitas_min_awal_kg = float(
            cerapan_lama.get("kapasitas_min") or kapasitas_kg
        )

        st.markdown("---")
        st.subheader("Spesifikasi Alat")
        st.caption(
            "Neraca obat tidak memiliki daya baca. Interval skala "
            "verifikasi dihitung Maksimum / 10.000."
        )

        kapasitas_min_kg = st.number_input(
            f"Minimum Menimbang ({satuan})",
            value=float(kapasitas_min_awal_kg),
            step=float(step_tampil),
            format="%g",
            key=f"uttp_cerapan_kapasitas_min_{index}",
        )
    elif is_timbangan_meja:
        kapasitas_min_kg = 20.0 * interval_skala_kg
    else:
        kapasitas_min_kg = 0.0

    # ======================== PEMERIKSAAN VISUAL ========================
    st.markdown("---")
    st.subheader("Pemeriksaan Visual")

    visual_lama = cerapan_lama.get("visual", {}) or {}
    visual = {}

    kolom_visual = st.columns(4)

    for nomor_visual, item_visual in enumerate(
        VISUAL_ITEMS_CERAPAN_UTTP
    ):
        with kolom_visual[nomor_visual % 4]:
            is_bahan_konstruksi = (
                item_visual == "Bahan & Konstruksi Sesuai (Tera)"
            )

            if item_visual in visual_lama:
                default_visual = bool(visual_lama.get(item_visual))
            elif is_bahan_konstruksi:
                default_visual = (jenis_pengujian == "Tera")
            else:
                default_visual = True

            visual[item_visual] = st.checkbox(
                item_visual,
                value=default_visual,
                key=f"uttp_cerapan_visual_{index}_{nomor_visual}",
            )

    # ======================== PENGUJIAN KEBENARAN ========================
    st.markdown("---")
    st.subheader("Pengujian Kebenaran")

    benar_lama = list(cerapan_lama.get("hasil_pengujian", []) or [])

    if cukup_satu_baris:
        jumlah_titik = 1

    else:
        default_titik = 3 if len(benar_lama) == 3 else 5

        kunci_titik = f"uttp_cerapan_jumlah_titik_{index}"
        kunci_signature_titik = (
            f"uttp_cerapan_titik_signature_{index}"
        )
        signature_titik = (
            data_lama.get("_uttp_id"),
            len(benar_lama),
        )
        if st.session_state.get(kunci_signature_titik) != signature_titik:
            st.session_state[kunci_signature_titik] = signature_titik
            if len(benar_lama) in (3, 5):
                st.session_state[kunci_titik] = len(benar_lama)

        if kunci_titik not in st.session_state:
            st.session_state[kunci_titik] = default_titik

        jumlah_titik = st.radio(
            "Jumlah Titik Uji",
            options=[5, 3],
            horizontal=True,
            key=kunci_titik,
            format_func=lambda x: f"{x} Titik Uji",
            help=(
                "5 titik menggunakan susunan muatan uji standar. "
                "3 titik menggunakan Minimum Menimbang, 50% Maksimum, "
                "dan Maksimum."
            ),
        )


    if not is_neraca_obat:
        st.caption("e = d")

    if cukup_satu_baris:
        # Neraca Obat & Timbangan Meja: satu titik, muatan maksimum
        daftar_muatan_auto = [kapasitas_kg]
    else:
        daftar_muatan_auto = hitung_muatan_uji_cerapan_uttp(
            kelas_uttp,
            daya_baca_kg,
            kapasitas_kg,
            jumlah_titik,
        )



    st.write("**Masukkan Hasil Pengujian**")
    st.caption(
        "Penunjukan otomatis sama dengan Muatan Uji. "
        "BKD mengikuti nilai Muatan Uji."
    )

    kolom_header_benar = st.columns(
        [0.5, 2.1, 2.3, 1.4, 3.6, 1.2, 1.4]
    )

    for kolom_header, label_header in zip(
        kolom_header_benar,
        [
            "**No**",
            "**Muatan Uji**",
            "**Penunjukan**",
            "**BKD**",
            "**Pengamatan Penunjukan**",
            "**Hasil**",
            "**Cek**",
        ],
    ):
        kolom_header.write(label_header)

    hasil_pengujian = []

    titik_berubah = (
        len(benar_lama) != int(jumlah_titik)
    )

    for nomor_titik in range(1, int(jumlah_titik) + 1):
        item_lama = {}

        if len(benar_lama) == int(jumlah_titik):
            if (nomor_titik - 1) < len(benar_lama):
                calon_item = benar_lama[nomor_titik - 1]
                if isinstance(calon_item, dict):
                    item_lama = calon_item

        muatan_auto_kg = 0.0
        if (nomor_titik - 1) < len(daftar_muatan_auto):
            muatan_auto_kg = float(
                daftar_muatan_auto[nomor_titik - 1]
            )

        try:
            muatan_lama_kg = float(
                item_lama.get("muatan_uji", 0.0) or 0.0
            )
        except (TypeError, ValueError):
            muatan_lama_kg = 0.0

        if muatan_lama_kg <= 0:
            muatan_lama_kg = muatan_auto_kg

        if titik_berubah:
            muatan_lama_kg = muatan_auto_kg



        kolom_baris = st.columns([0.5, 2.1, 2.3, 1.4, 3.6, 1.2, 1.4])

        with kolom_baris[0]:
            st.text_input(
                f"No {nomor_titik}",
                value=str(nomor_titik),
                disabled=True,
                key=f"uttp_cerapan_benar_no_{index}_{nomor_titik}",
                label_visibility="collapsed",
            )

        with kolom_baris[1]:
            kunci_muatan = (
                f"uttp_cerapan_benar_muatan_{index}_{nomor_titik}"
            )

            # =================================================
            # ISI NILAI AWAL HANYA SEKALI
            # Jangan ditimpa lagi setelah user mengedit
            # =================================================
            if kunci_muatan not in st.session_state:
                st.session_state[
                    kunci_muatan
                ] = float(
                    muatan_lama_kg
                )

            muatan_tampil = st.number_input(
                f"Muatan Uji {nomor_titik}",
                step=float(step_tampil),
                format="%g",
                key=kunci_muatan,
                label_visibility="collapsed",
            )

        # Penunjukan selalu sama dengan Muatan Uji
        penunjukan_tampil = float(muatan_tampil)
        teks_penunjukan = format_tampil % penunjukan_tampil


        kunci_penunjukan = (
            f"uttp_cerapan_benar_penunjukan_{index}_{nomor_titik}"
        )
        st.session_state[kunci_penunjukan] = teks_penunjukan

        with kolom_baris[2]:
            st.text_input(
                f"Penunjukan {nomor_titik}",
                value=teks_penunjukan,
                disabled=True,
                key=kunci_penunjukan,
                label_visibility="collapsed",
            )

        # BKD mengikuti Muatan Uji
        koef_baris = hitung_koef_bkd_cerapan_uttp(
            kelas_uttp,
            muatan_tampil,
            interval_skala_kg,
            jenis_pengujian,
        )

        teks_bkd_baris = teks_bkd_cerapan_uttp(koef_baris)

        with kolom_baris[3]:
            st.write(teks_bkd_baris if teks_bkd_baris else "-")

        with kolom_baris[4]:
            st.write("penunjukan ≤ massa ATS ± BKD")

        with kolom_baris[5]:
            st.write("SAH")

        with kolom_baris[6]:
            st.write("✅")

        hasil_pengujian.append({
            "muatan_uji": float(muatan_tampil),
            "penunjukan": penunjukan_tampil,
        })

    # ======================== EKSENTRISITAS ========================
    eksentrisitas = []

    if not is_neraca_obat:
        st.markdown("---")
        st.subheader("Eksentrisitas (1/3 Maks)")

        muatan_eks_awal_kg = kapasitas_kg / 3.0

        _muatan_eks_tersimpan = cerapan_lama.get("muatan_eksentrisitas")
        if _muatan_eks_tersimpan:
            try:
                muatan_eks_awal_kg = float(_muatan_eks_tersimpan)
            except (TypeError, ValueError):
                pass

        muatan_eks_kg = st.number_input(
            f"Muatan Uji Eksentrisitas ({satuan})",
            value=float(muatan_eks_awal_kg),
            step=float(step_tampil),
            format="%g",
            key=f"uttp_cerapan_eksen_muatan_{index}",
        )

        koef_eksen = hitung_koef_bkd_cerapan_uttp(
            kelas_uttp,
            muatan_eks_kg,
            interval_skala_kg,
            jenis_pengujian,
        )
        teks_bkd_eksen = teks_bkd_cerapan_uttp(koef_eksen)


        kolom_header_eks = st.columns([0.8, 2.2, 1.4, 3.4, 1.4, 1.2])

        for kolom_header, label_header in zip(
            kolom_header_eks,
            [
                "**Posisi**",
                "**Penunjukan (I)**",
                "**BKD**",
                "**Pengamatan Penunjukan**",
                "**Hasil**",
                "**Cek**",
            ],
        ):
            kolom_header.write(label_header)

        eksen_lama = list(cerapan_lama.get("eksentrisitas", []) or [])

        for posisi in range(1, 5):
            teks_penunjukan_eksen = format_tampil % float(muatan_eks_kg)


            kunci_penunjukan_eksen = (
                f"uttp_cerapan_eksen_{index}_{posisi}"
            )
            st.session_state[kunci_penunjukan_eksen] = (
                teks_penunjukan_eksen
            )

            kolom_baris = st.columns([0.8, 2.2, 1.4, 3.4, 1.4, 1.2])

            with kolom_baris[0]:
                st.text_input(
                    f"Posisi {posisi}",
                    value=str(posisi),
                    disabled=True,
                    key=f"uttp_cerapan_eksen_posisi_{index}_{posisi}",
                    label_visibility="collapsed",
                )

            with kolom_baris[1]:
                st.text_input(
                    f"Penunjukan Eksentrisitas {posisi}",
                    value=teks_penunjukan_eksen,
                    disabled=True,
                    key=kunci_penunjukan_eksen,
                    label_visibility="collapsed",
                )

            with kolom_baris[2]:
                st.write(teks_bkd_eksen if teks_bkd_eksen else "-")

            with kolom_baris[3]:
                st.write("penunjukan ≤ massa ATS ± BKD")

            with kolom_baris[4]:
                st.write("SAH")

            with kolom_baris[5]:
                st.write("✅")

            eksentrisitas.append({
                "posisi": posisi,
                "penunjukan": float(muatan_eks_kg),
            })


        eksentrisitas_muatan_kg = float(muatan_eks_kg)
    else:
        eksentrisitas_muatan_kg = 0.0

    # ======================== REPETABILITY ========================
    st.markdown("---")
    st.subheader("Repetability")

    if not is_neraca_obat:
        st.caption("e = d")

    muatan_repet_awal_kg = kapasitas_kg * 0.5
    if cukup_satu_baris:
        muatan_repet_awal_kg = kapasitas_kg


    _muatan_repet_tersimpan = cerapan_lama.get("muatan_repetability")
    if _muatan_repet_tersimpan:
        try:
            muatan_repet_awal_kg = float(_muatan_repet_tersimpan)
        except (TypeError, ValueError):
            pass

    muatan_repet_kg = st.number_input(
        f"Muatan Uji Repetability ({satuan})",
        value=float(muatan_repet_awal_kg),
        step=float(step_tampil),
        format="%g",
        key=f"uttp_cerapan_repet_muatan_{index}",
    )


    koef_repet = hitung_koef_bkd_cerapan_uttp(
        kelas_uttp,
        muatan_repet_kg,
        interval_skala_kg,
        jenis_pengujian,
    )

    teks_bkd_repet = teks_bkd_cerapan_uttp(koef_repet)

    kolom_header_repet = st.columns([3.5, 1.5, 1.5])

    with kolom_header_repet[0]:
        st.write("**Penunjukan Akhir**")

    with kolom_header_repet[1]:
        st.write("**BKD**")

    with kolom_header_repet[2]:
        st.write("**Hasil**")

    repet_lama = list(cerapan_lama.get("repetability", []) or [])
    repetability = []

    for ulang in range(1, 4):
        teks_penunjukan_repet = format_tampil % float(muatan_repet_kg)


        kunci_penunjukan_repet = (
            f"uttp_cerapan_repet_{index}_{ulang}"
        )
        st.session_state[kunci_penunjukan_repet] = (
            teks_penunjukan_repet
        )

        kolom_baris = st.columns([3.5, 1.5, 1.5])

        with kolom_baris[0]:
            st.text_input(
                f"Penunjukan Akhir {ulang}",
                value=teks_penunjukan_repet,
                disabled=True,
                key=kunci_penunjukan_repet,
                label_visibility="collapsed",
            )

        with kolom_baris[1]:
            st.write(teks_bkd_repet if teks_bkd_repet else "-")

        with kolom_baris[2]:
            st.write("✅")

        repetability.append({
            "penunjukan": float(muatan_repet_kg),
            "penunjukan_akhir": float(muatan_repet_kg),
            "hasil": True,
        })



    data_cerapan = {
        "visual": visual,
        "hasil_pengujian": hasil_pengujian,
        "eksentrisitas": eksentrisitas,
        "repetability": repetability,
        "muatan_eksentrisitas": eksentrisitas_muatan_kg,
        "muatan_repetability": float(muatan_repet_kg),
        "kapasitas_min": float(kapasitas_min_kg),
        "interval_skala": float(interval_skala_kg),
        "repetability_sederhana": bool(cukup_satu_baris),
        "satu_baris_benar": bool(cukup_satu_baris),
        "sembunyikan_daya_baca": bool(is_timbangan_meja),
    }

    simpan_cerapan_otomatis_uttp(
        data_lama,
        data_cerapan,
        index,
    )

    return True, data_cerapan





def hitung_koef_bkd_cerapan_uttp(
    kelas,
    muatan_kg,
    interval_skala_kg,
    jenis_pengujian,
):
    """Koefisien BKD (kali e), sama dengan aturan di cerapan_timbangan_generator."""
    e_kg = float(interval_skala_kg or 0)

    if e_kg <= 0:
        return 0.0

    m = float(muatan_kg or 0) / e_kg

    batas = {
        "I": [(50000, 0.5), (200000, 1.0), (float("inf"), 1.5)],
        "II": [(5000, 0.5), (20000, 1.0), (100000, 1.5)],
        "III": [(500, 0.5), (2000, 1.0), (10000, 1.5)],
        "IIII": [(50, 0.5), (200, 1.0), (1000, 1.5)],
    }

    koef = 1.5

    for batas_m, nilai_koef in batas.get(
        str(kelas).strip(), batas["III"]
    ):
        if m <= batas_m:
            koef = nilai_koef
            break

    if str(jenis_pengujian).strip() == "Tera Ulang":
        koef *= 2.0

    return koef

def rakit_data_cerapan_uttp(data, rincian):
    """
    Menggabungkan identitas pengujian + spesifikasi alat + data pengukuran
    menjadi satu dict untuk generate_cerapan_pdf().
    """
    data = data or {}
    rincian = rincian or {}

    satuan = str(rincian.get("satuan", "kg") or "kg").strip()

    daya_baca = angka_numeric_uttp(rincian.get("daya_baca"))
    if daya_baca is None:
        daya_baca = 0.0

    hasil = {
        # ---------- identitas ----------
        "pemilik": (
            rincian.get("nama_pemilik")
            or data.get("pemilik", "")
        ),
        "alamat": (
            rincian.get("alamat")
            or data.get("alamat", "")
        ),


        "nomor_order": data.get("nomor_order", ""),
        "nomor_sertifikat": data.get("nomor_sertifikat", ""),

        # ---------- spesifikasi alat ----------
        "nama_alat": rincian.get("nama_alat", "Timbangan Elektronik"),
        "merek": rincian.get("merek", ""),
        "model": rincian.get("model_tipe", ""), 
        "no_seri": rincian.get("nomor_seri", ""),
        "no_alat": (
            str(rincian.get("nomor_alat") or "").strip()
            if data.get("tampilkan_nomor_alat", False)
            else ""
        ),
        "kapasitas_max": (
            angka_numeric_uttp(rincian.get("kapasitas")) or 0.0
        ),
        "kapasitas_min": 0.0,
        "daya_baca": daya_baca,
        "interval_skala": daya_baca,
        "kelas": rincian.get("kelas", ""),
        "satuan": satuan,

        # ---------- data pengujian ----------
        "tanggal": data.get("tanggal_pengujian"),
        "tanggal_penera": data.get("tanggal_pengujian"),
        "lokasi": data.get("lokasi", "") or "Perusahaan",
        "suhu": data.get("suhu", "Ambient"),
        "kelembaban": data.get("kelembaban", "Ambient"),
        "metode": data.get("metode", "") or "Beban Substitusi Tunggal",
        "at_standar": (
            data.get("at_standar")
            or ", ".join(data.get("alat_standar") or [])
            or "M2"
        ),

        "keterangan": (
            data.get("jenis_pengujian")
            or data.get("keterangan")
            or "Tera Ulang"
        ),

        # ---------- penera ----------
        "nama_penera": data.get("penera_1", ""),
        "nama_penera_2": data.get("penera_2", ""),
    }

    hasil.update(dict(rincian.get("data_cerapan") or {}))
    
    hasil["no_alat"] = (
        str(rincian.get("nomor_alat") or "").strip()
        if data.get("tampilkan_nomor_alat", False)
        else ""
    )

    # ---- format penunjukan mengikuti desimal daya baca ----
    desimal_daya_baca = _desimal_dari_angka_uttp(daya_baca)

    def _teks_penunjukan(nilai_kg):
        try:
            angka = float(nilai_kg)
        except (TypeError, ValueError):
            return ""

        teks = f"{angka:.{desimal_daya_baca}f}".replace(".", ",")
        return f"{teks} {satuan}"

    # ---- pengujian kebenaran ----
    benar_lengkap = []

    for item_benar in list(hasil.get("hasil_pengujian") or []):
        item_baru = dict(item_benar)
        item_baru["penunjukan_text"] = _teks_penunjukan(
            item_baru.get("penunjukan", 0.0)
        )
        benar_lengkap.append(item_baru)

    hasil["hasil_pengujian"] = benar_lengkap
    # ---- kapasitas minimum ----
    kapasitas_min_eksplisit = float(
        (rincian.get("data_cerapan") or {}).get("kapasitas_min") or 0.0
    )

    if kapasitas_min_eksplisit > 0:
        hasil["kapasitas_min"] = kapasitas_min_eksplisit
    elif benar_lengkap:
        kapasitas_min_kg = float(
            benar_lengkap[0].get(
                "muatan_uji",
                benar_lengkap[0].get("penunjukan", 0.0),
            ) or 0.0
        )

        if kapasitas_min_kg > 0:
            hasil["kapasitas_min"] = kapasitas_min_kg



    # ---- eksentrisitas: kolom Penunjukan + BKD ----
    kelas_cerapan = str(rincian.get("kelas", "") or "III").strip()
    jenis_cerapan = str(
        data.get("jenis_pengujian")
        or data.get("keterangan")
        or "Tera Ulang"
    ).strip()

    muatan_eks_kg = (
        angka_numeric_uttp(rincian.get("kapasitas")) or 0.0
    ) / 3.0

    koef_eksen = hitung_koef_bkd_cerapan_uttp(
        kelas_cerapan,
        muatan_eks_kg,
        hasil.get("interval_skala") or daya_baca,
        jenis_cerapan,
    )
    teks_bkd_eksen = teks_bkd_cerapan_uttp(koef_eksen)


    eksen_lengkap = []

    for item_eksen in list(hasil.get("eksentrisitas") or []):
        item_baru = dict(item_eksen)
        nilai_eksen = item_baru.get("penunjukan", 0.0)

        item_baru["penunjukan_tampil"] = nilai_eksen
        item_baru["penunjukan_text"] = _teks_penunjukan(nilai_eksen)
        item_baru["pengamatan_penunjukan"] = (
            "penunjukan ≤ massa ATS ± BKD"
        )
        item_baru["bkd_text"] = teks_bkd_eksen
        item_baru["hasil"] = True
        item_baru["hasil_text"] = "SAH"

        eksen_lengkap.append(item_baru)

    hasil["eksentrisitas"] = eksen_lengkap

    # ---- repetability: penunjukan pertama = penunjukan timbangan ----
    repet_lengkap = []

    for item_repet in list(hasil.get("repetability") or []):
        item_baru = dict(item_repet)

        nilai_repet = item_baru.get(
            "penunjukan_akhir",
            item_baru.get("penunjukan", 0.0),
        )
        teks_repet = _teks_penunjukan(nilai_repet)

        item_baru["penunjukan"] = nilai_repet
        item_baru["penunjukan_text"] = teks_repet
        item_baru["penunjukan_akhir"] = nilai_repet
        item_baru["penunjukan_akhir_text"] = teks_repet
        item_baru["naik_05e"] = 0.5 * daya_baca
        item_baru["naik_05e_text"] = (
            f"{0.5 * daya_baca:g}".replace(".", ",") + f" {satuan}"
        )

        item_baru["hasil"] = True

        repet_lengkap.append(item_baru)

    hasil["repetability"] = repet_lengkap
    
    # ---- generator PDF memakai kg, sedangkan input rincian
    #      memakai satuan alat. Faktor diambil dari fungsi generator
    #      supaya cocok untuk satuan apa pun (g, gr, gram, kg, mg). ----
    try:
        from modules.timbangan.cerapan_timbangan_generator import (
            nilai_dengan_satuan_dari_kg as _nilai_dalam_satuan,
        )

        teks_contoh_satuan = str(
            _nilai_dalam_satuan(0.001, satuan)
        )
        angka_contoh_satuan = float(
            teks_contoh_satuan.split()[0].replace(",", ".")
        )

        faktor_ke_kg = (
            0.001 / angka_contoh_satuan
            if angka_contoh_satuan > 0
            else 1.0
        )
    except Exception:
        faktor_ke_kg = {
            "kg": 1.0,
            "g": 0.001,
            "gr": 0.001,
            "gram": 0.001,
            "mg": 0.000001,
            "ton": 1000.0,
        }.get(str(satuan).strip().lower(), 1.0)


    if faktor_ke_kg != 1.0:

        def _ke_kg(nilai):
            try:
                return float(nilai) * faktor_ke_kg
            except (TypeError, ValueError):
                return 0.0

        hasil["kapasitas_max"] = _ke_kg(
            hasil.get("kapasitas_max", 0)
        )
        hasil["kapasitas_min"] = _ke_kg(
            hasil.get("kapasitas_min", 0)
        )
        hasil["daya_baca"] = _ke_kg(
            hasil.get("daya_baca", 0)
        )
        hasil["interval_skala"] = _ke_kg(
            hasil.get("interval_skala", 0)
        )

        for item_benar in list(hasil.get("hasil_pengujian") or []):
            item_benar["penunjukan"] = _ke_kg(
                item_benar.get("penunjukan", 0)
            )
            if "muatan_uji" in item_benar:
                item_benar["muatan_uji"] = _ke_kg(
                    item_benar.get("muatan_uji", 0)
                )

        for item_eksen in list(hasil.get("eksentrisitas") or []):
            item_eksen["penunjukan"] = _ke_kg(
                item_eksen.get("penunjukan", 0)
            )
            item_eksen["penunjukan_tampil"] = item_eksen["penunjukan"]

        for item_repet in list(hasil.get("repetability") or []):
            item_repet["penunjukan"] = _ke_kg(
                item_repet.get("penunjukan", 0)
            )
            item_repet["penunjukan_akhir"] = _ke_kg(
                item_repet.get("penunjukan_akhir", 0)
            )
            if "naik_05e" in item_repet:
                item_repet["naik_05e"] = _ke_kg(
                    item_repet.get("naik_05e", 0)
                )
    
    return hasil

def rapikan_teks_angka_uttp(nilai):
    """Teks angka untuk UI: 1.0 menjadi "1", 0.50 menjadi "0.5"."""
    if nilai is None:
        return ""
    if isinstance(nilai, str):
        return nilai.strip()
    try:
        angka = float(nilai)
    except (TypeError, ValueError):
        return str(nilai)
    if angka != angka:
        return ""
    teks = f"{angka:.6f}".rstrip("0").rstrip(".")
    if teks in ("", "-0"):
        teks = "0"
    return teks

def simpan_cerapan_otomatis_uttp(data_lama, data_cerapan, index=None):
    """Simpan cerapan terbaru ke pengujian_uttp.data_detail."""
    if not isinstance(data_lama, dict):
        return False
    if not isinstance(data_cerapan, dict):
        return False

    try:
        supabase = get_supabase_uttp()
    except Exception:
        return False

    kandidat_id = []

    for kunci in ("uttp_pengujian_id", "uttp_id_pengujian"):
        nilai = st.session_state.get(kunci)
        if nilai is not None:
            kandidat_id.append(nilai)

    data_edit = st.session_state.get("uttp_data_edit") or {}
    if isinstance(data_edit, dict):
        for kunci in ("pengujian_id", "id"):
            nilai = data_edit.get(kunci)
            if nilai is not None:
                kandidat_id.append(nilai)

    data_tersimpan = st.session_state.get("uttp_saved_data") or {}
    if isinstance(data_tersimpan, dict):
        for kunci in ("pengujian_id", "id"):
            nilai = data_tersimpan.get(kunci)
            if nilai is not None:
                kandidat_id.append(nilai)

    nilai_data = data_lama.get("pengujian_id")
    if nilai_data is not None:
        kandidat_id.append(nilai_data)

    pengujian_id = None

    for nilai in kandidat_id:
        if isinstance(nilai, (dict, list, tuple, set)):
            continue
        try:
            cek = (
                supabase
                .table("pengujian")
                .select("id")
                .eq("id", nilai)
                .limit(1)
                .execute()
            )
            if cek.data:
                pengujian_id = nilai
                break
        except Exception:
            continue

    if pengujian_id is None:
        return False

    urutan = data_lama.get("no")
    if urutan is None:
        urutan = data_lama.get("urutan")
    if urutan is None and index is not None:
        urutan = int(index) + 1
    if urutan is None:
        return False

    try:
        cek_relasi = (
            supabase
            .table("pengujian_uttp")
            .select("id, data_detail")
            .eq("pengujian_id", pengujian_id)
            .eq("urutan", int(urutan))
            .limit(1)
            .execute()
        )
        baris = cek_relasi.data or []
        if not baris:
            return False

        detail = dict(baris[0].get("data_detail") or {})

        if detail.get("cerapan") == data_cerapan:
            data_lama["data_cerapan"] = data_cerapan
            data_lama["cerapan"] = data_cerapan
            return True

        detail["cerapan"] = data_cerapan

        (
            supabase
            .table("pengujian_uttp")
            .update({"data_detail": detail})
            .eq("id", baris[0].get("id"))
            .execute()
        )

        data_lama["data_cerapan"] = data_cerapan
        data_lama["cerapan"] = data_cerapan
        return True
    except Exception as e:
        st.warning(f"Cerapan belum tersimpan: {e}")
        return False


# =========================================================
# SUPABASE UTTP UMUM
# =========================================================
def get_supabase_uttp():
    url = st.secrets["SUPABASE_URL"]
    key = st.secrets["SUPABASE_KEY"]

    return create_client(
        url,
        key
    )


# =========================================================
# KONVERSI NILAI NUMERIK
# =========================================================
def angka_numeric_uttp(value):
    """
    Mengubah:
    0,005 -> 0.005
    0.005 -> 0.005

    Nilai kosong / "-" -> None
    """

    if value is None:
        return None

    text = str(
        value
    ).strip()

    if (
        not text
        or text == "-"
    ):
        return None

    text = text.replace(
        ",",
        "."
    )

    try:
        return float(
            text
        )

    except (
        TypeError,
        ValueError
    ):
        return None


# =========================================================
# BERLAKU SAMPAI
# =========================================================
def berlaku_sampai_uttp(
    tanggal_pengujian
):
    tanggal_obj = parse_tanggal_uttp(
        tanggal_pengujian
    )

    try:
        tanggal_berlaku = (
            tanggal_obj.replace(
                year=(
                    tanggal_obj.year
                    + 1
                )
            )
        )

    except ValueError:
        # Kasus 29 Februari
        tanggal_berlaku = (
            tanggal_obj.replace(
                year=(
                    tanggal_obj.year
                    + 1
                ),
                month=2,
                day=28,
            )
        )

    return tanggal_berlaku.isoformat()


# =========================================================
# SIMPAN / UPDATE MASTER PERUSAHAAN
# =========================================================
def simpan_atau_update_perusahaan_uttp(
    supabase,
    nama_perusahaan,
    alamat,
):
    """
    Aturan:

    1. Perusahaan belum ada
       → INSERT perusahaan baru.

    2. Perusahaan sudah ada, alamat berubah
       → UPDATE alamat.

    3. Perusahaan sudah ada, alamat sama
       → gunakan ID perusahaan lama.

    Berlaku baik untuk:
    - perusahaan yang dipilih dari daftar;
    - perusahaan yang diinput manual.
    """

    nama_perusahaan = str(
        nama_perusahaan
        or ""
    ).strip()

    alamat = str(
        alamat
        or ""
    ).strip()

    if not nama_perusahaan:
        raise ValueError(
            "Nama pemilik / perusahaan belum diisi."
        )

    if not alamat:
        raise ValueError(
            "Alamat pemilik / perusahaan belum diisi."
        )

    # =====================================================
    # CARI PERUSAHAAN BERDASARKAN NAMA
    #
    # ilike digunakan supaya:
    # PT ABC
    # pt abc
    # dianggap perusahaan yang sama.
    # =====================================================
    response_cari = (
        supabase
        .table("perusahaan")
        .select(
            "id, nama_perusahaan, alamat"
        )
        .ilike(
            "nama_perusahaan",
            nama_perusahaan
        )
        .limit(1)
        .execute()
    )

    # =====================================================
    # PERUSAHAAN SUDAH ADA
    # =====================================================
    if response_cari.data:

        perusahaan_lama = (
            response_cari.data[0]
        )

        perusahaan_id = (
            perusahaan_lama["id"]
        )

        nama_lama = str(
            perusahaan_lama.get(
                "nama_perusahaan",
                ""
            )
            or ""
        ).strip()

        alamat_lama = str(
            perusahaan_lama.get(
                "alamat",
                ""
            )
            or ""
        ).strip()

        # =================================================
        # CEK APAKAH ADA PERUBAHAN
        # =================================================
        payload_update = {}

        # Nama ikut diperbarui agar kapitalisasi / penulisan
        # mengikuti input terbaru user.
        if nama_perusahaan != nama_lama:
            payload_update[
                "nama_perusahaan"
            ] = nama_perusahaan

        if alamat != alamat_lama:
            payload_update[
                "alamat"
            ] = alamat

        # =================================================
        # ADA PERUBAHAN → UPDATE
        # =================================================
        if payload_update:

            response_update = (
                supabase
                .table("perusahaan")
                .update(
                    payload_update
                )
                .eq(
                    "id",
                    perusahaan_id
                )
                .execute()
            )

            if not response_update.data:
                raise RuntimeError(
                    "Data perusahaan gagal diperbarui."
                )

        return perusahaan_id

    # =====================================================
    # PERUSAHAAN BELUM ADA → INSERT BARU
    # =====================================================
    response_insert = (
        supabase
        .table("perusahaan")
        .insert({
            "nama_perusahaan": (
                nama_perusahaan
            ),
            "alamat": alamat,
        })
        .execute()
    )

    if not response_insert.data:
        raise RuntimeError(
            "Perusahaan baru gagal disimpan "
            "ke Supabase."
        )

    return response_insert.data[0][
        "id"
    ]


# =========================================================
# CARI / BUAT MASTER UTTP UMUM
# =========================================================
def get_or_create_master_uttp_umum(
    supabase,
    perusahaan_id,
    rincian,
):
    """
    1 rincian UTTP = 1 master UTTP.

    Identitas utama master UTTP adalah ID database.

    Jika berasal dari Edit / Riwayat:
    - gunakan _uttp_id yang sudah tersimpan.

    Jika rincian baru:
    - buat master UTTP baru.

    Nomor seri hanya atribut alat dan tidak digunakan
    sebagai identitas unik karena nomor seri dapat sama
    pada lebih dari satu UTTP.
    """

    jenis_uttp = str(
        rincian.get(
            "nama_alat",
            ""
        )
        or ""
    ).strip()

    merk = str(
        rincian.get(
            "merek",
            ""
        )
        or ""
    ).strip()

    tipe = str(
        rincian.get(
            "model_tipe",
            ""
        )
        or ""
    ).strip()

    nomor_seri = str(
        rincian.get(
            "nomor_seri",
            ""
        )
        or ""
    ).strip()

    kapasitas = str(
        rincian.get(
            "kapasitas",
            ""
        )
        or ""
    ).strip()

    satuan = str(
        rincian.get(
            "satuan",
            ""
        )
        or ""
    ).strip()

    kelas = str(
        rincian.get(
            "kelas",
            ""
        )
        or ""
    ).strip()

    tanpa_daya_baca = bool(
        rincian.get(
            "tanpa_daya_baca",
            False
        )
    )

    if tanpa_daya_baca:
        daya_baca = None
        satuan_daya_baca = None
    else:
        daya_baca = angka_numeric_uttp(
            rincian.get(
                "daya_baca"
            )
        )

        satuan_daya_baca = (
            satuan
            if satuan
            else None
        )

    # =====================================================
    # VALIDASI IDENTITAS MASTER
    # =====================================================
    if not jenis_uttp:
        raise ValueError(
            "Jenis UTTP belum diisi."
        )

    if not merk:
        raise ValueError(
            "Merek UTTP belum diisi."
        )

    if not nomor_seri:
        raise ValueError(
            "Nomor seri UTTP belum diisi."
        )

    # =====================================================
    # PAYLOAD MASTER UTTP
    # =====================================================
    payload_uttp = {
        "perusahaan_id": perusahaan_id,

        "jenis_uttp": jenis_uttp,

        "merk": merk,

        "tipe": (
            tipe
            if tipe
            else None
        ),

        "nomor_seri": nomor_seri,

        "kapasitas": (
            kapasitas
            if kapasitas
            else None
        ),

        "satuan_kapasitas": (
            satuan
            if satuan
            else None
        ),

        "daya_baca": daya_baca,

        "satuan_daya_baca": (
            satuan_daya_baca
        ),

        "interval_skala_verifikasi": None,

        "kelas": (
            kelas
            if kelas
            else None
        ),

        "status": "aktif",
    }

    if jenis_uttp == "Meter Air":
        diameter = angka_numeric_uttp(rincian.get("diameter"))
        if diameter is None or not math.isfinite(diameter) or diameter <= 0:
            raise ValueError("Diameter Meter Air harus berupa angka positif.")
        payload_uttp.update({
            "satuan_kapasitas": "m³/h",
            "diameter": diameter,
            "satuan_diameter": "mm",
            "daya_baca": None,
            "satuan_daya_baca": None,
        })

    # =====================================================
    # ID MASTER UTTP DARI RIWAYAT / EDIT
    # =====================================================
    uttp_id_lama = rincian.get(
        "_uttp_id"
    )

    if (
        uttp_id_lama is not None
        and str(
            uttp_id_lama
        ).strip() != ""
    ):
        try:
            uttp_id_lama = int(
                float(
                    uttp_id_lama
                )
            )

        except (
            TypeError,
            ValueError
        ):
            uttp_id_lama = None

    # =====================================================
    # ADA ID UTTP LAMA
    # =====================================================
    if uttp_id_lama is not None:

        response_uttp_lama = (
            supabase
            .table("uttp")
            .select(
                "id, perusahaan_id"
            )
            .eq(
                "id",
                uttp_id_lama
            )
            .limit(1)
            .execute()
        )

        if response_uttp_lama.data:

            uttp_lama = (
                response_uttp_lama.data[0]
            )

            perusahaan_id_lama = (
                uttp_lama.get(
                    "perusahaan_id"
                )
            )

            try:
                perusahaan_id_lama = (
                    int(
                        perusahaan_id_lama
                    )
                    if perusahaan_id_lama
                    is not None
                    else None
                )

            except (
                TypeError,
                ValueError
            ):
                perusahaan_id_lama = None

            # =============================================
            # PERUSAHAAN SAMA
            # → UPDATE MASTER UTTP YANG SAMA
            # =============================================
            if (
                perusahaan_id_lama
                == perusahaan_id
            ):

                response_update = (
                    supabase
                    .table("uttp")
                    .update(
                        payload_uttp
                    )
                    .eq(
                        "id",
                        uttp_id_lama
                    )
                    .execute()
                )

                if not response_update.data:
                    raise RuntimeError(
                        "Master UTTP lama "
                        "gagal diperbarui."
                    )

                return (
                    uttp_id_lama,
                    False
                )

            # =============================================
            # PERUSAHAAN BERUBAH
            # → BUAT MASTER BARU
            # =============================================
            response_insert = (
                supabase
                .table("uttp")
                .insert(
                    payload_uttp
                )
                .execute()
            )

            if not response_insert.data:
                raise RuntimeError(
                    "Master UTTP baru gagal "
                    "dibuat untuk perusahaan baru."
                )

            return (
                response_insert.data[0]["id"],
                True
            )

        # =================================================
        # ID LAMA SUDAH TIDAK ADA
        # → BUAT MASTER BARU
        # =================================================
        response_insert = (
            supabase
            .table("uttp")
            .insert(
                payload_uttp
            )
            .execute()
        )

        if not response_insert.data:
            raise RuntimeError(
                "Master UTTP baru gagal dibuat."
            )

        return (
            response_insert.data[0]["id"],
            True
        )

    # =====================================================
    # RINCIAN BARU
    #
    # Tidak ada _uttp_id.
    # SELALU buat master UTTP baru.
    #
    # Nomor seri TIDAK dipakai untuk mencari master.
    # =====================================================
    response_insert = (
        supabase
        .table("uttp")
        .insert(
            payload_uttp
        )
        .execute()
    )

    if not response_insert.data:
        raise RuntimeError(
            "Master UTTP gagal disimpan."
        )

    return (
        response_insert.data[0]["id"],
        True
    )

# =========================================================
# SIMPAN PENGUJIAN UTTP UMUM
# =========================================================
def simpan_pengujian_uttp_umum_ke_supabase(
    data, *, konfirmasi_meter_air=False, terbitkan_meter_air=False
):
    """
    Struktur:

    1 sertifikat / kegiatan
        = 1 row pengujian

    1 rincian alat
        = 1 row master uttp

    hubungan kegiatan dengan alat
        = pengujian_uttp
    """

    if not data:
        raise ValueError(
            "Data pengujian UTTP belum tersedia."
        )

    is_meter_air = data.get("nama_alat") == "Meter Air"
    ada_meter_air = any(
        item.get("nama_alat") == "Meter Air"
        for item in (data.get("daftar_rincian_uttp") or [])
        if isinstance(item, dict)
    )
    if ada_meter_air and not is_meter_air:
        raise ValueError("Meter Air tidak boleh tercampur dengan jenis UTTP lain.")
    if is_meter_air:
        return simpan_pengujian_meter_air_uttp(
            data, konfirmasi=konfirmasi_meter_air, terbitkan=terbitkan_meter_air
        )

    supabase = get_supabase_uttp()
    # =====================================================
    # STATUS EDIT
    # =====================================================
    edit_id = st.session_state.get(
        "uttp_edit_pengujian_id"
    )

    if edit_id is None:
        edit_id = data.get(
            "_edit_pengujian_id"
        )

    if edit_id is not None:
        try:
            edit_id = int(
                float(
                    edit_id
                )
            )
        except (
            TypeError,
            ValueError
        ):
            edit_id = None

    sedang_edit = (
        edit_id is not None
    )
    # =====================================================
    # DATA HEADER
    # =====================================================
    pemilik = str(
        data.get(
            "pemilik",
            ""
        )
        or ""
    ).strip()

    alamat = str(
        data.get(
            "alamat",
            ""
        )
        or ""
    ).strip()

    nomor_sertifikat = str(
        data.get(
            "nomor_sertifikat",
            ""
        )
        or ""
    ).strip()

    nomor_order = str(
        data.get(
            "nomor_order",
            ""
        )
        or ""
    ).strip()

    jenis_pengujian = str(
        data.get(
            "jenis_pengujian",
            "Tera Ulang"
        )
        or "Tera Ulang"
    ).strip()

    lokasi_pengujian = str(
        data.get(
            "lokasi_pengujian",
            ""
        )
        or ""
    ).strip()

    penera_1 = str(
        data.get(
            "penera_1",
            ""
        )
        or ""
    ).strip()

    penera_2 = str(
        data.get(
            "penera_2",
            ""
        )
        or ""
    ).strip()

    daftar_rincian = (
        data.get(
            "daftar_rincian_uttp",
            []
        )
        or []
    )

    if not nomor_sertifikat:
        raise ValueError(
            "Nomor sertifikat belum diisi."
        )

    if not nomor_order:
        raise ValueError(
            "Nomor order belum diisi."
        )

    if not daftar_rincian:
        raise ValueError(
            "Daftar rincian UTTP belum tersedia."
        )

    # =====================================================
    # CEK NOMOR SERTIFIKAT
    # Dilakukan sebelum database lain diubah.
    # =====================================================
    query_sertifikat = (
        supabase
        .table("pengujian")
        .select("id")
        .eq(
            "nomor_sertifikat",
            nomor_sertifikat
        )
    )

    if sedang_edit:
        query_sertifikat = (
            query_sertifikat
            .neq(
                "id",
                edit_id
            )
        )

    response_sertifikat = (
        query_sertifikat
        .limit(1)
        .execute()
    )

    if response_sertifikat.data:
        raise ValueError(
            "Nomor sertifikat sudah pernah digunakan. "
            "Silakan gunakan nomor sertifikat yang berbeda."
        )

    # =====================================================
    # PERUSAHAAN
    # =====================================================
    perusahaan_id = (
        simpan_atau_update_perusahaan_uttp(
            supabase=supabase,
            nama_perusahaan=pemilik,
            alamat=alamat,
        )
    )

    # =====================================================
    # TANGGAL
    # =====================================================
    tanggal_pengujian = (
        parse_tanggal_uttp(
            data.get(
                "tanggal_pengujian"
            )
        )
    )

    tanggal_sertifikat = (
        parse_tanggal_uttp(
            data.get(
                "tanggal_sertifikat"
            )
        )
    )

    # =====================================================
    # DATA HEADER JSON
    # =====================================================
    data_pengujian_header = {
        "schema_uttp_umum": 1,
        "tampilkan_nomor_alat": bool(
            data.get("tampilkan_nomor_alat", False)
        ),
        "jenis_layanan": str(
            data.get(
                "jenis_layanan",
                "UTTP Umum"
            )
            or "UTTP Umum"
        ).strip(),

        # ================================================
        # DATA FORM UTAMA
        # ================================================
        "lokasi_pengujian": (
            lokasi_pengujian
        ),

        # ================================================
        # DATA CERAPAN
        # ================================================
        "lokasi": str(
            data.get(
                "lokasi",
                ""
            )
            or ""
        ).strip(),

        "metode": str(
            data.get(
                "metode",
                ""
            )
            or ""
        ).strip(),

        "alat_standar": (
            data.get(
                "alat_standar",
                []
            )
            or []
        ),
        "daftar_alat_standar_peminjaman": (
            data.get(
                "daftar_alat_standar_peminjaman",
                []
            )
            or []
        ),
        "nip_penera_1": str(
            data.get(
                "nip_penera_1",
                ""
            )
            or ""
        ).strip(),

        "golongan_penera_1": str(
            data.get(
                "golongan_penera_1",
                ""
            )
            or ""
        ).strip(),

        "nip_penera_2": str(
            data.get(
                "nip_penera_2",
                ""
            )
            or ""
        ).strip(),

        "golongan_penera_2": str(
            data.get(
                "golongan_penera_2",
                ""
            )
            or ""
        ).strip(),
    }
    # =====================================================
    # MASTER UTTP + RELASI
    # =====================================================
    daftar_relasi = []
    uttp_baru_dibuat = []
    uttp_id_dalam_form = set()

    try:

        # =================================================
        # 1. SIAPKAN MASTER UTTP
        # =================================================
        for urutan, rincian in enumerate(
            daftar_rincian,
            start=1
        ):
            (
                uttp_id,
                dibuat_baru
            ) = (
                get_or_create_master_uttp_umum(
                    supabase=supabase,
                    perusahaan_id=perusahaan_id,
                    rincian=rincian,
                )
            )

            # =============================================
            # PENGAMAN:
            # UTTP YANG SAMA TIDAK BOLEH MUNCUL 2 KALI
            # DALAM SATU KEGIATAN
            # =============================================
            if (
                uttp_id
                in uttp_id_dalam_form
            ):
                raise ValueError(
                    "UTTP yang sama ditemukan "
                    "lebih dari satu kali dalam "
                    "satu pengujian."
                )

            uttp_id_dalam_form.add(
                uttp_id
            )

            if dibuat_baru:
                uttp_baru_dibuat.append(
                    uttp_id
                )

            daftar_relasi.append({
                "uttp_id": (
                    uttp_id
                ),

                "urutan": (
                    urutan
                ),

                "hasil": "SAH",

                "data_detail": {
                    "nomor_alat": str(
                        rincian.get("nomor_alat") or ""
                    ).strip(),
                    "nama_pemilik": str(
                        rincian.get("nama_pemilik", "") or ""
                    ).strip(),
                    "alamat": str(
                        rincian.get("alamat", "") or ""
                    ).strip(),
                    "perusahaan_id": rincian.get("perusahaan_id"),
                    "cerapan": (
                        rincian.get("data_cerapan") or {}
                    ),
                },


            })
        # =================================================
        # 2. PAYLOAD HEADER PENGUJIAN
        # =================================================
        payload_pengujian = {
            "perusahaan_id": (
                perusahaan_id
            ),

            # Relasi alat berada pada pengujian_uttp
            "uttp_id": None,

            "tanggal_pengujian": (
                tanggal_pengujian.isoformat()
            ),

            "tanggal_sertifikat": (
                tanggal_sertifikat.isoformat()
            ),

            "jenis_pengujian": (
                jenis_pengujian
            ),

            "hasil": "SAH",

            "nomor_order": (
                nomor_order
            ),

            "nomor_sertifikat": (
                nomor_sertifikat
            ),

            "penera_1": (
                penera_1
            ),

            "penera_2": (
                penera_2
                if penera_2
                else None
            ),

            "berlaku_sampai": (
                berlaku_sampai_uttp(tanggal_pengujian)
            ),

            "data_pengujian": (
                data_pengujian_header
            ),
        }

        # =================================================
        # 3. DATA BARU
        # =================================================
        if not sedang_edit:

            response_pengujian = (
                supabase
                .table(
                    "pengujian"
                )
                .insert(
                    payload_pengujian
                )
                .execute()
            )

            if not response_pengujian.data:
                raise RuntimeError(
                    "Header pengujian UTTP "
                    "gagal disimpan."
                )

            pengujian_id = (
                response_pengujian
                .data[0]["id"]
            )

            payload_relasi = [
                {
                    "pengujian_id": (
                        pengujian_id
                    ),
                    **relasi,
                }
                for relasi in daftar_relasi
            ]

            response_relasi = (
                supabase
                .table(
                    "pengujian_uttp"
                )
                .insert(
                    payload_relasi
                )
                .execute()
            )

            if not response_relasi.data:
                raise RuntimeError(
                    "Relasi pengujian dan UTTP "
                    "gagal disimpan secara lengkap."
                )

            return {
                "mode": "baru",

                "pengujian": (
                    response_pengujian.data
                ),

                "pengujian_uttp": (
                    response_relasi.data
                ),

                "uttp_ids": [
                    item["uttp_id"]
                    for item in daftar_relasi
                ],
            }

        # =================================================
        # 4. MODE EDIT
        # =================================================

        # =================================================
        # PASTIKAN HEADER LAMA ADA
        # =================================================
        response_anchor = (
            supabase
            .table(
                "pengujian"
            )
            .select(
                "id, uttp_id, data_pengujian"
            )
            .eq(
                "id",
                edit_id
            )
            .limit(1)
            .execute()
        )

        if not response_anchor.data:
            raise RuntimeError(
                "Pengujian UTTP yang akan diedit "
                "tidak ditemukan."
            )

        pengujian_anchor = (
            response_anchor.data[0]
        )

        # =================================================
        # PENGAMAN STRUKTUR BARU
        # =================================================
        detail_anchor = (
            pengujian_anchor.get(
                "data_pengujian"
            )
            or {}
        )

        schema_anchor = str(
            detail_anchor.get(
                "schema_uttp_umum",
                ""
            )
            or ""
        ).strip()

        if schema_anchor != "1":
            raise RuntimeError(
                "Data yang dipilih bukan pengujian "
                "UTTP Umum struktur baru."
            )

        if (
            pengujian_anchor.get(
                "uttp_id"
            )
            is not None
        ):
            raise RuntimeError(
                "Pengujian masih menggunakan "
                "struktur lama dan belum dapat diedit."
            )

        pengujian_id = (
            edit_id
        )

        # =================================================
        # 5. UPDATE HEADER PENGUJIAN
        # =================================================
        response_update_header = (
            supabase
            .table(
                "pengujian"
            )
            .update(
                payload_pengujian
            )
            .eq(
                "id",
                pengujian_id
            )
            .execute()
        )

        if not response_update_header.data:
            raise RuntimeError(
                "Header pengujian UTTP "
                "gagal diperbarui."
            )

        # =================================================
        # 6. AMBIL RELASI LAMA
        # =================================================
        response_relasi_lama = (
            supabase
            .table(
                "pengujian_uttp"
            )
            .select(
                "id, uttp_id, data_detail"
            )
            .eq(
                "pengujian_id",
                pengujian_id
            )
            .execute()
        )

        relasi_lama = (
            response_relasi_lama.data
            or []
        )

        relasi_lama_per_uttp = {
            row.get(
                "uttp_id"
            ): row
            for row in relasi_lama
        }

        id_uttp_sekarang = {
            item[
                "uttp_id"
            ]
            for item in daftar_relasi
        }

        hasil_relasi = []

        # =================================================
        # 7. UPDATE / INSERT RELASI
        # =================================================
        for relasi in daftar_relasi:

            uttp_id = relasi[
                "uttp_id"
            ]

            relasi_lama_item = (
                relasi_lama_per_uttp.get(
                    uttp_id
                )
            )

            # =============================================
            # RELASI SUDAH ADA
            # =============================================
            if relasi_lama_item:
            
                # ==========================================
                # PERTAHANKAN DATA CERAPAN LAMA
                # ==========================================
                detail_lama = dict(
                    relasi_lama_item.get("data_detail")
                    or {}
                )

                detail_baru = dict(
                    relasi.get("data_detail")
                    or {}
                )

                # Baca cerapan lama dari Supabase
                cerapan_lama = (
                    detail_lama.get("cerapan")
                    or {}
                )

                # Kompatibilitas format data lama
                if (
                    not cerapan_lama
                    and detail_lama.get("visual")
                ):
                    cerapan_lama = detail_lama

                cerapan_baru = (
                    detail_baru.get("cerapan")
                    or {}
                )

                # Jika input tidak membawa cerapan,
                # gunakan cerapan yang sudah tersimpan
                if not cerapan_baru and cerapan_lama:
                    detail_baru["cerapan"] = cerapan_lama

                # Pertahankan field lain yang sudah ada
                detail_lama.update(detail_baru)

                # Gunakan hasil penggabungan
                relasi["data_detail"] = detail_lama

                response_relasi_item = (
                    supabase
                    .table(
                        "pengujian_uttp"
                    )
                    .update({
                        "urutan": (
                            relasi[
                                "urutan"
                            ]
                        ),

                        "hasil": (
                            relasi[
                                "hasil"
                            ]
                        ),

                        "data_detail": (
                            relasi[
                                "data_detail"
                            ]
                        ),
                    })
                    .eq(
                        "id",
                        relasi_lama_item[
                            "id"
                        ]
                    )
                    .execute()
                )

            # =============================================
            # UTTP BARU DITAMBAHKAN SAAT EDIT
            # =============================================
            else:

                response_relasi_item = (
                    supabase
                    .table(
                        "pengujian_uttp"
                    )
                    .insert({
                        "pengujian_id": (
                            pengujian_id
                        ),
                        **relasi,
                    })
                    .execute()
                )

            hasil_relasi.extend(
                response_relasi_item.data
                or []
            )

        # =================================================
        # 8. HAPUS RELASI UTTP YANG DIHAPUS DARI FORM
        #
        # Master UTTP tidak dihapus.
        # Hanya relasinya terhadap kegiatan ini.
        # =================================================
        for relasi_lama_item in relasi_lama:

            uttp_id_lama = (
                relasi_lama_item.get(
                    "uttp_id"
                )
            )

            if (
                uttp_id_lama
                not in id_uttp_sekarang
            ):
                (
                    supabase
                    .table(
                        "pengujian_uttp"
                    )
                    .delete()
                    .eq(
                        "id",
                        relasi_lama_item[
                            "id"
                        ]
                    )
                    .execute()
                )

        # =================================================
        # 9. SELESAI EDIT
        # =================================================
        hasil_simpan = {
            "mode": "edit",

            "pengujian": (
                response_update_header.data
            ),

            "pengujian_uttp": (
                hasil_relasi
            ),

            "uttp_ids": [
                item["uttp_id"]
                for item in daftar_relasi
            ],
        }

        st.session_state.pop(
            "uttp_edit_pengujian_id",
            None
        )

        return hasil_simpan

    except Exception as exc:

        # =================================================
        # ROLLBACK HEADER BARU
        #
        # Hanya untuk mode DATA BARU.
        # Jangan hapus header lama saat Edit.
        # =================================================
        if (
            not sedang_edit
            and "pengujian_id" in locals()
        ):
            (
                supabase
                .table(
                    "pengujian"
                )
                .delete()
                .eq(
                    "id",
                    pengujian_id
                )
                .execute()
            )

        # =================================================
        # HAPUS UTTP YANG BENAR-BENAR BARU DIBUAT
        #
        # UTTP lama tidak dihapus.
        # =================================================
        for uttp_id_baru in (
            uttp_baru_dibuat
        ):
            try:
                (
                    supabase
                    .table(
                        "uttp"
                    )
                    .delete()
                    .eq(
                        "id",
                        uttp_id_baru
                    )
                    .execute()
                )

            except Exception:
                pass

        raise
# =========================================================
# AMBIL RIWAYAT PENGUJIAN UTTP UMUM
# =========================================================
def _id_ma_uttp(value, label="ID"):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} tidak valid.")
    try:
        angka = int(value)
        if angka <= 0 or float(value) != angka:
            raise ValueError
        return angka
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} tidak valid.") from None


def _snapshot_identitas_ma_uttp(item):
    return {k: str(item.get(k) or "").strip() for k in (
        "nama_alat", "merek", "model_tipe", "nomor_seri", "nomor_alat",
        "kapasitas", "diameter", "kelas",
    )}


def _relasi_ma_uttp(supabase, pengujian_id):
    return ambil_semua_baris(
        supabase, "pengujian_uttp",
        "id, pengujian_id, uttp_id, urutan, hasil, data_detail",
        filter_kolom="pengujian_id", filter_nilai=[pengujian_id],
    )


def _header_ma_uttp(supabase, pengujian_id):
    rows = (supabase.table("pengujian").select("*")
            .eq("id", pengujian_id).limit(1).execute()).data or []
    if not rows:
        raise ValueError("Pengujian sumber tidak ditemukan.")
    row = rows[0]
    detail = row.get("data_pengujian") or {}
    if (str(detail.get("schema_uttp_umum")) != "1"
            or detail.get("subjenis_uttp_umum") != "Meter Air"
            or row.get("uttp_id") is not None):
        raise ValueError("Pengujian sumber bukan Meter Air UTTP Umum.")
    return row


def _filter_revision_ma_uttp(query, revision):
    kolom = "data_pengujian->>revision_meter_air_uttp"
    return query.is_(kolom, "null") if revision is None else query.eq(kolom, revision)


def _payload_header_ma_uttp(data, perusahaan_id, revision, status):
    rincian = data["daftar_rincian_uttp"]
    detail = {
        "schema_uttp_umum": 1,
        "subjenis_uttp_umum": "Meter Air",
        "nama_alat": "Meter Air",
        "jumlah_alat": len(rincian),
        "pemilik": str(data["pemilik"]).strip(),
        "alamat": str(data["alamat"]).strip(),
        "jenis_layanan": "UTTP Umum",
        "tampilkan_nomor_alat": bool(data.get("tampilkan_nomor_alat")),
        "lokasi_pengujian": data.get("lokasi_pengujian") or "",
        "lokasi": data.get("lokasi") or "",
        "metode": "Perbandingan Langsung",
        "alat_standar": data["alat_standar"],
        "daftar_alat_standar_peminjaman": data.get("daftar_alat_standar_peminjaman") or [],
        "nip_penera_1": str(data.get("nip_penera_1") or "").strip(),
        "golongan_penera_1": str(data.get("golongan_penera_1") or "").strip(),
        "nip_penera_2": str(data.get("nip_penera_2") or "").strip(),
        "golongan_penera_2": str(data.get("golongan_penera_2") or "").strip(),
        "bejana_volume_nominal": data["bejana_volume_nominal"],
        "bejana_preset": _bejana_cerapan_ma_uttp(data),
        "jumlah_sampel_cerapan": sum(bool(r.get("data_cerapan")) for r in rincian),
        "hasil_kegiatan_dikonfirmasi": True,
        "status_skhp_uttp_meter_air": status,
        "revision_meter_air_uttp": revision,
    }
    if data.get("standar_telusuran"):
        detail["standar_telusuran"] = data["standar_telusuran"]
    return {
        "perusahaan_id": perusahaan_id, "uttp_id": None,
        "tanggal_pengujian": str(data["tanggal_pengujian"]),
        "tanggal_sertifikat": str(data["tanggal_sertifikat"]),
        "jenis_pengujian": data["jenis_pengujian"], "hasil": "SAH",
        "nomor_order": str(data["nomor_order"]).strip(),
        "nomor_sertifikat": str(data["nomor_sertifikat"]).strip(),
        "penera_1": str(data["penera_1"]).strip(),
        "penera_2": (str(data.get("penera_2") or "").strip() or None)
                    if int(data.get("jumlah_penera") or 1) == 2 else None,
        "berlaku_sampai": berlaku_sampai_meter_air_uttp(data["tanggal_pengujian"]),
        "data_pengujian": detail,
    }


def _payload_relasi_ma_uttp(data, rincian, uttp_id, urutan):
    cerapan = dict(rincian.get("data_cerapan") or {})
    if cerapan:
        cerapan.update(hitung_cerapan_meter_air_uttp(
            cerapan["hasil_pengujian"], _bejana_cerapan_ma_uttp(data)["sb"]
        ))
    return {
        "uttp_id": uttp_id,
        "urutan": urutan,
        # SAH adalah keputusan kegiatan yang telah dikonfirmasi penera.
        "hasil": "SAH",
        "data_detail": {
            "nomor_alat": str(rincian.get("nomor_alat") or "").strip(),
            "nama_pemilik": "", "alamat": "", "perusahaan_id": None,
            "diameter": str(rincian["diameter"]).strip(), "satuan_diameter": "mm",
            "sample_cerapan": bool(cerapan),
            "hasil_cerapan": _status_cerapan_ma_uttp(data, rincian),
            "identitas_meter_air": _snapshot_identitas_ma_uttp(rincian),
            "cerapan": cerapan,
        },
    }


def _master_snapshot_ma_uttp(master):
    return {k: master.get(k) for k in (
        "perusahaan_id", "jenis_uttp", "merk", "tipe", "nomor_seri",
        "kapasitas", "satuan_kapasitas", "diameter", "satuan_diameter",
        "daya_baca", "satuan_daya_baca", "interval_skala_verifikasi",
        "kelas", "status",
    )}


def _identitas_master_sesuai_ma_uttp(master, snapshot):
    return (
        str(master.get("merk") or "").strip() == snapshot.get("merek", "")
        and str(master.get("tipe") or "").strip() == snapshot.get("model_tipe", "")
        and str(master.get("nomor_seri") or "").strip() == snapshot.get("nomor_seri", "")
        and angka_numeric_uttp(master.get("kapasitas")) == angka_numeric_uttp(snapshot.get("kapasitas"))
        and angka_numeric_uttp(master.get("diameter")) == angka_numeric_uttp(snapshot.get("diameter"))
        and str(master.get("kelas") or "").strip() == snapshot.get("kelas", "")
    )


def simpan_pengujian_meter_air_uttp(data, *, konfirmasi=False, terbitkan=False):
    """Simpan data baru atau edit khusus Meter Air, tanpa mengubah alur Timbangan."""
    from uuid import uuid4
    import copy

    if not konfirmasi or not terbitkan:
        raise ValueError("Penyimpanan Meter Air ke Supabase hanya melalui Generate Sertifikat.")
    _validasi_simpan_meter_air_uttp(data)
    edit_id = _id_ma_uttp(data.get("_edit_pengujian_id"), "ID edit")
    edit_state = _id_ma_uttp(st.session_state.get("uttp_edit_pengujian_id"), "ID edit sesi")
    tersimpan = _id_ma_uttp(st.session_state.get("uttp_ma_pengujian_tersimpan"), "ID tersimpan")
    # Setelah Generate, ID ini tetap menjadi target edit meskipun form/cerapan
    # diubah. Jangan pernah kembali ke INSERT karena nomor dokumen diubah.
    if tersimpan is not None and tersimpan != edit_id:
        raise ValueError("ID pengujian tersimpan belum sinkron. Buka Edit Pengujian di Riwayat UTTP.")
    if edit_state is not None and edit_state != edit_id:
        raise ValueError("ID edit form berbeda dari sesi. Buka kembali riwayat.")
    sumber_id = _id_ma_uttp(data.get("_ma_sumber_pengujian_id"), "ID sumber")
    if edit_id is not None and sumber_id != edit_id:
        raise ValueError("Sumber edit Meter Air tidak sesuai. Buka kembali riwayat.")
    supabase = get_supabase_uttp()
    rincian = data["daftar_rincian_uttp"]
    ids_input = [_id_ma_uttp(item.get("_uttp_id"), "ID alat") for item in rincian]
    ids_ada = [i for i in ids_input if i is not None]
    if len(ids_ada) != len(set(ids_ada)):
        raise ValueError("Satu alat tidak boleh digunakan dua kali dalam satu kegiatan.")

    # Seluruh pemeriksaan dilakukan sebelum operasi tulis.
    sumber = _header_ma_uttp(supabase, sumber_id) if sumber_id is not None else None
    detail_sumber = (sumber or {}).get("data_pengujian") or {}
    if str(detail_sumber.get("status_skhp_uttp_meter_air", "")).startswith("DIPROSES"):
        raise ValueError("Pengujian sumber sedang diproses / memerlukan pemeriksaan admin.")
    relasi_sumber = _relasi_ma_uttp(supabase, sumber_id) if sumber else []
    relasi_sumber.sort(key=lambda r: (int(r.get("urutan") or 0), r["id"]))
    sumber_per_uttp = {r["uttp_id"]: r for r in relasi_sumber}
    if any(i not in sumber_per_uttp for i in ids_ada):
        raise ValueError("Master alat tidak berasal dari riwayat yang dipilih.")
    if edit_id is not None:
        if detail_sumber.get("revision_meter_air_uttp") != data.get("_ma_revision"):
            raise ValueError("Data telah diperbarui oleh sesi lain. Buka ulang riwayat.")
        if len(relasi_sumber) != int(detail_sumber.get("jumlah_alat") or 0):
            raise ValueError("Jumlah relasi lama tidak lengkap; periksa Supabase dahulu.")
        if [r.get("urutan") for r in relasi_sumber] != list(range(1, len(relasi_sumber)+1)):
            raise ValueError("Urutan relasi lama tidak konsisten; periksa Supabase dahulu.")
        # UI menghapus/menambah unit dari akhir daftar; jangan pindahkan ID
        # master lama ke posisi lain karena dapat mengubah unit yang salah.
        for i, uid in enumerate(ids_input):
            if uid is not None and (i >= len(relasi_sumber) or relasi_sumber[i]["uttp_id"] != uid):
                raise ValueError("Urutan unit lama berubah. Buka kembali riwayat dan edit unit sesuai urutan.")
    nomor = str(data["nomor_sertifikat"]).strip()
    query = supabase.table("pengujian").select("id").eq("nomor_sertifikat", nomor)
    if edit_id is not None:
        query = query.neq("id", edit_id)
    if query.limit(1).execute().data:
        raise ValueError("Nomor sertifikat sudah digunakan oleh pengujian lain.")

    masters = {}
    for uid in ids_ada:
        rows = supabase.table("uttp").select("*").eq("id", uid).limit(1).execute().data or []
        if not rows or rows[0].get("jenis_uttp") != "Meter Air":
            raise ValueError(f"Master Meter Air ID {uid} tidak ditemukan / tidak sesuai.")
        masters[uid] = rows[0]

    # Cerapan harus dikosongkan oleh alur Pengujian Baru dari riwayat.
    # Jangan menyalin data hasil pengukuran dari kegiatan sumber.
    if sumber and edit_id is None:
        for item in rincian:
            uid = item.get("_uttp_id")
            if uid is None or not item.get("data_cerapan"):
                continue
            old = (sumber_per_uttp[_id_ma_uttp(uid)].get("data_detail") or {}).get("cerapan") or {}
            old_token = old.get("id_cerapan_uttp")
            new_token = item["data_cerapan"].get("id_cerapan_uttp")
            if not new_token or new_token == old_token:
                raise ValueError("Isi dan simpan cerapan baru untuk kegiatan tera ulang.")

    revision = uuid4().hex
    pengujian_id = edit_id
    lock_berhasil = False
    lock_dicoba = False
    header_baru_dicoba = False
    master_baru = []
    master_diperbarui = {}
    relasi_baru = []
    relasi_disentuh = []
    relasi_hapus_dicoba = []
    status_akhir = "TERBIT"
    try:
        if edit_id is not None:
            # Compare-and-set versi header; menahan edit/unduh ulang lain.
            lock_detail = dict(detail_sumber, revision_meter_air_uttp=revision,
                               status_skhp_uttp_meter_air="DIPROSES_EDIT")
            lock_dicoba = True
            q = supabase.table("pengujian").update({"data_pengujian": lock_detail}).eq("id", edit_id)
            res_lock = _filter_revision_ma_uttp(q, data.get("_ma_revision")).execute()
            if not res_lock.data:
                lock_dicoba = False
                raise ValueError("Data sedang diedit oleh sesi lain. Buka ulang riwayat.")
            lock_berhasil = True

        # Jika hanya mengedit SKHP/nomor order dari riwayat, jangan
        # mengembalikan alamat master perusahaan ke snapshot tahun lama.
        perusahaan_id = None
        if sumber and _uttp_nama_normal(data["pemilik"]) == _uttp_nama_normal(detail_sumber.get("pemilik")):
            id_perusahaan_sumber = sumber.get("perusahaan_id")
            if id_perusahaan_sumber is not None:
                baris_perusahaan = (supabase.table("perusahaan").select("id, nama_perusahaan, alamat")
                                    .eq("id", id_perusahaan_sumber).limit(1).execute()).data or []
                if baris_perusahaan:
                    perusahaan_id = id_perusahaan_sumber
                    perubahan = {}
                    alamat_baru = str(data["alamat"]).strip()
                    if alamat_baru != str(detail_sumber.get("alamat") or "").strip():
                        perubahan["alamat"] = alamat_baru
                    nama_baru = str(data["pemilik"]).strip()
                    if nama_baru != str(detail_sumber.get("pemilik") or "").strip():
                        perubahan["nama_perusahaan"] = nama_baru
                    if perubahan:
                        respon_perusahaan = supabase.table("perusahaan").update(perubahan).eq("id", perusahaan_id).execute()
                        if not respon_perusahaan.data:
                            raise RuntimeError("Master perusahaan gagal diperbarui.")
        if perusahaan_id is None:
            perusahaan_id = simpan_atau_update_perusahaan_uttp(supabase, data["pemilik"], data["alamat"])
        payloads = []
        for i, (item, uid) in enumerate(zip(rincian, ids_input), 1):
            master = masters.get(uid)
            if master and master.get("perusahaan_id") == perusahaan_id:
                identitas = _snapshot_identitas_ma_uttp(item)
                snapshot_lama = (sumber_per_uttp[uid].get("data_detail") or {}).get("identitas_meter_air") or {}
                # Koreksi data historis tidak boleh mengembalikan master yang
                # sudah berubah pada kegiatan berikutnya ke identitas lama.
                update_master = not _identitas_master_sesuai_ma_uttp(master, identitas)
                if edit_id is not None and snapshot_lama and not _identitas_master_sesuai_ma_uttp(master, snapshot_lama):
                    update_master = False
                if update_master:
                    master_diperbarui[uid] = _master_snapshot_ma_uttp(master)
                    uid_hasil, baru = get_or_create_master_uttp_umum(supabase, perusahaan_id, dict(item, _uttp_id=uid))
                else:
                    uid_hasil, baru = uid, False
            else:
                uid_hasil, baru = get_or_create_master_uttp_umum(supabase, perusahaan_id, dict(item, _uttp_id=None))
            if baru:
                master_baru.append(uid_hasil)
            payloads.append(_payload_relasi_ma_uttp(data, item, uid_hasil, i))

        # Header baru berstatus proses sampai seluruh relasi berhasil tersimpan.
        header_final = _payload_header_ma_uttp(data, perusahaan_id, revision, status_akhir)
        if edit_id is not None:
            for i, relasi in enumerate(payloads):
                if i < len(relasi_sumber):
                    lama = relasi_sumber[i]
                    relasi_disentuh.append(lama)
                    respon = (supabase.table("pengujian_uttp").update(relasi)
                              .eq("id", lama["id"]).eq("pengujian_id", edit_id).execute())
                    if not respon.data:
                        raise RuntimeError(f"Relasi unit {i+1} gagal diperbarui.")
                else:
                    respon = supabase.table("pengujian_uttp").insert(dict(relasi, pengujian_id=edit_id)).execute()
                    if not respon.data:
                        raise RuntimeError(f"Relasi tambahan unit {i+1} gagal disimpan.")
                    relasi_baru.extend(r["id"] for r in respon.data)
            # Hanya relasi milik kegiatan ini yang dihapus, master tetap utuh.
            for lama in relasi_sumber[len(payloads):]:
                relasi_hapus_dicoba.append(lama)
                respon = (supabase.table("pengujian_uttp").delete()
                          .eq("id", lama["id"]).eq("pengujian_id", edit_id).execute())
                if not respon.data:
                    raise RuntimeError("Relasi unit yang tidak lagi tercantum gagal dihapus.")
        else:
            sementara = copy.deepcopy(header_final)
            sementara["data_pengujian"]["status_skhp_uttp_meter_air"] = "DIPROSES_SIMPAN"
            # Cek lagi tepat sebelum insert; constraint unik database tetap
            # diperlukan jika dua sesi memakai nomor sama secara bersamaan.
            if supabase.table("pengujian").select("id").eq("nomor_sertifikat", nomor).limit(1).execute().data:
                raise ValueError("Nomor sertifikat baru saja digunakan pengujian lain.")
            header_baru_dicoba = True
            respon = supabase.table("pengujian").insert(sementara).execute()
            if not respon.data:
                raise RuntimeError("Header pengujian gagal disimpan.")
            pengujian_id = respon.data[0]["id"]
            respon = supabase.table("pengujian_uttp").insert([
                dict(relasi, pengujian_id=pengujian_id) for relasi in payloads
            ]).execute()
            if not respon.data or len(respon.data) != len(payloads):
                raise RuntimeError("Relasi pengujian gagal disimpan secara lengkap.")

        # Verifikasi relasi sebelum mengubah status dokumen menjadi TERBIT.
        relasi_akhir = _relasi_ma_uttp(supabase, pengujian_id)
        aktual = sorted(relasi_akhir, key=lambda r: int(r.get("urutan") or 0))
        if len(aktual) != len(payloads) or any(
            any(a.get(k) != b.get(k) for k in ("uttp_id", "urutan", "hasil", "data_detail"))
            for a, b in zip(aktual, payloads)
        ):
            raise RuntimeError("Verifikasi hasil penyimpanan relasi gagal.")

        final = _filter_revision_ma_uttp(
            supabase.table("pengujian").update(header_final).eq("id", pengujian_id),
            revision,
        ).execute()
        if not final.data:
            raise RuntimeError("Status akhir pengujian gagal diperbarui.")
        # Pastikan nilai yang benar-benar tersimpan sama dengan data PDF.
        header_simpan = final.data[0]
        if any(header_simpan.get(field) != header_final[field] for field in (
            "nomor_order", "nomor_sertifikat", "tanggal_pengujian", "tanggal_sertifikat",
            "berlaku_sampai", "hasil", "penera_1", "penera_2", "data_pengujian",
        )):
            raise RuntimeError("Header tersimpan tidak sesuai dengan data sertifikat.")
        return {
            "mode": "edit" if edit_id is not None else "baru",
            "pengujian": final.data, "pengujian_uttp": aktual,
            "uttp_ids": [r["uttp_id"] for r in aktual],
        }
    except Exception as exc:
        # Kompensasi REST, bukan transaksi database tunggal. Hanya pulihkan
        # baris yang benar-benar milik kegiatan ini / master yang disentuh.
        masalah = []
        boleh_pulihkan = True
        if edit_id is not None and lock_dicoba:
            try:
                sekarang = _header_ma_uttp(supabase, edit_id)
                boleh_pulihkan = sekarang.get("data_pengujian", {}).get("revision_meter_air_uttp") == revision
            except Exception as er:
                boleh_pulihkan = False
                masalah.append(f"verifikasi lock: {er}")
            if not boleh_pulihkan and lock_berhasil:
                masalah.append("Versi pengujian berubah; hentikan rollback otomatis.")
        if edit_id is not None and lock_dicoba and boleh_pulihkan:
            try:
                # Termasuk insert yang mungkin berhasil walaupun respons terputus.
                ids_lama = {r["id"] for r in relasi_sumber}
                for r in _relasi_ma_uttp(supabase, edit_id):
                    if r["id"] not in ids_lama:
                        supabase.table("pengujian_uttp").delete().eq("id", r["id"]).eq("pengujian_id", edit_id).execute()
                existing = {r["id"] for r in _relasi_ma_uttp(supabase, edit_id)}
                for lama in relasi_disentuh + relasi_hapus_dicoba:
                    payload = {k: lama[k] for k in ("uttp_id", "urutan", "hasil", "data_detail")}
                    if lama["id"] in existing:
                        supabase.table("pengujian_uttp").update(payload).eq("id", lama["id"]).eq("pengujian_id", edit_id).execute()
                    else:
                        supabase.table("pengujian_uttp").insert(dict(payload, id=lama["id"], pengujian_id=edit_id)).execute()
                # Validasi pemulihan sebelum melepas status lock.
                now_rel = _relasi_ma_uttp(supabase, edit_id)
                if sorted(now_rel, key=lambda r:r["id"]) != sorted(relasi_sumber, key=lambda r:r["id"]):
                    raise RuntimeError("Relasi lama belum pulih sepenuhnya.")
            except Exception as er:
                masalah.append(f"relasi pengujian {edit_id}: {er}")
        if edit_id is None and header_baru_dicoba and pengujian_id is None:
            try:
                # Jika insert berhasil tetapi respons tidak diterima, cari
                # dengan token UUID kegiatan ini, bukan nomor sertifikat.
                rows = (supabase.table("pengujian").select("id")
                        .eq("data_pengujian->>revision_meter_air_uttp", revision)
                        .limit(1).execute()).data or []
                if rows:
                    pengujian_id = rows[0]["id"]
            except Exception as er:
                masalah.append(f"verifikasi header baru: {er}")
        if edit_id is None and pengujian_id is not None:
            try:
                supabase.table("pengujian_uttp").delete().eq("pengujian_id", pengujian_id).execute()
                supabase.table("pengujian").delete().eq("id", pengujian_id).execute()
            except Exception as er:
                masalah.append(f"hapus pengujian baru {pengujian_id}: {er}")
        if boleh_pulihkan and not masalah:
            for uid, snapshot in master_diperbarui.items():
                try:
                    supabase.table("uttp").update(snapshot).eq("id", uid).execute()
                except Exception as er:
                    masalah.append(f"pulihkan master {uid}: {er}")
            for uid in master_baru:
                try:
                    supabase.table("uttp").delete().eq("id", uid).execute()
                except Exception as er:
                    masalah.append(f"hapus master baru {uid}: {er}")
        if edit_id is not None and lock_dicoba and boleh_pulihkan and not masalah:
            try:
                # Pulihkan header terakhir, setelah seluruh relasi/master pulih.
                old_payload = {k: sumber.get(k) for k in (
                    "perusahaan_id", "uttp_id", "tanggal_pengujian", "tanggal_sertifikat",
                    "jenis_pengujian", "hasil", "nomor_order", "nomor_sertifikat",
                    "penera_1", "penera_2", "berlaku_sampai", "data_pengujian",
                )}
                restored = _filter_revision_ma_uttp(
                    supabase.table("pengujian").update(old_payload).eq("id", edit_id),
                    revision,
                ).execute()
                if not restored.data:
                    raise RuntimeError("Header lama tidak berhasil dipulihkan.")
            except Exception as er:
                masalah.append(f"header pengujian {edit_id}: {er}")
        if masalah:
            raise RuntimeError(f"{exc}. Pemulihan belum lengkap; periksa Supabase: " + "; ".join(masalah)) from exc
        raise


def ambil_riwayat_uttp_umum():
    supabase = get_supabase_uttp()

    # =====================================================
    # 1. AMBIL HEADER PENGUJIAN
    # =====================================================
    # Baca seluruh header dengan pagination stabil berdasarkan ID.
    semua_pengujian = ambil_semua_baris(
        supabase, "pengujian", "*"
    )

    # =====================================================
    # HANYA PENGUJIAN UTTP UMUM
    # =====================================================
    daftar_pengujian = []

    for row in semua_pengujian:

        detail = (
            row.get(
                "data_pengujian"
            )
            or {}
        )

        schema_uttp_umum = str(
            detail.get(
                "schema_uttp_umum",
                ""
            )
            or ""
        ).strip()

        if schema_uttp_umum == "1":
            daftar_pengujian.append(
                row
            )

    if not daftar_pengujian:
        return []

    # =====================================================
    # 2. AMBIL SELURUH RELASI PENGUJIAN - UTTP
    # =====================================================
    daftar_pengujian_id = [
        row.get("id")
        for row in daftar_pengujian
        if row.get("id") is not None
    ]

    # Batch daftar ID dan pagination untuk relasi > 1.000 baris.
    semua_relasi = ambil_semua_baris(
        supabase,
        "pengujian_uttp",
        "id, pengujian_id, uttp_id, urutan, hasil, data_detail",
        filter_kolom="pengujian_id",
        filter_nilai=daftar_pengujian_id,
    )

    relasi_per_pengujian = {}

    for relasi in semua_relasi:

        pengujian_id = relasi.get(
            "pengujian_id"
        )

        relasi_per_pengujian.setdefault(
            pengujian_id,
            []
        ).append(
            relasi
        )

    # =====================================================
    # 3. MASTER UTTP
    # =====================================================
    daftar_uttp_id = list({
        relasi.get("uttp_id")
        for relasi in semua_relasi
        if relasi.get("uttp_id") is not None
    })

    uttp_map = {}

    if daftar_uttp_id:

        data_master_uttp = ambil_semua_baris(
            supabase,
            "uttp",
            "id, perusahaan_id, jenis_uttp, merk, tipe, nomor_seri, "
            "kapasitas, satuan_kapasitas, daya_baca, satuan_daya_baca, "
            "interval_skala_verifikasi, kelas, lokasi, status",
            filter_kolom="id",
            filter_nilai=daftar_uttp_id,
        )

        uttp_map = {row["id"]: row for row in data_master_uttp}

    # =====================================================
    # 4. MASTER PERUSAHAAN
    # =====================================================
    daftar_perusahaan_id = list({
        row.get("perusahaan_id")
        for row in daftar_pengujian
        if row.get("perusahaan_id") is not None
    })

    perusahaan_map = {}

    if daftar_perusahaan_id:

        data_master_perusahaan = ambil_semua_baris(
            supabase,
            "perusahaan",
            "id, nama_perusahaan, alamat",
            filter_kolom="id",
            filter_nilai=daftar_perusahaan_id,
        )

        perusahaan_map = {
            row["id"]: row for row in data_master_perusahaan
        }

    # =====================================================
    # 5. BANGUN RIWAYAT PER KEGIATAN
    # =====================================================
    hasil = []

    for header in daftar_pengujian:

        pengujian_id = header.get(
            "id"
        )

        perusahaan = perusahaan_map.get(
            header.get(
                "perusahaan_id"
            ),
            {}
        )

        detail_header = dict(
            header.get(
                "data_pengujian"
            )
            or {}
        )

        relasi_kegiatan = (
            relasi_per_pengujian.get(
                pengujian_id,
                []
            )
            or []
        )

        relasi_kegiatan = sorted(
            relasi_kegiatan,
            key=lambda item: int(
                item.get(
                    "urutan",
                    999999
                )
                or 999999
            )
        )

        daftar_rincian_uttp = []

        for nomor, relasi in enumerate(
            relasi_kegiatan,
            start=1
        ):

            uttp_id = relasi.get(
                "uttp_id"
            )

            alat = uttp_map.get(
                uttp_id,
                {}
            )
            
            data_detail_riwayat = relasi.get(
                "data_detail"
            ) or {}

            if not isinstance(data_detail_riwayat, dict):
                data_detail_riwayat = {}

            cerapan_riwayat = (
                data_detail_riwayat.get("cerapan") or {}
            )

            if not isinstance(cerapan_riwayat, dict):
                cerapan_riwayat = {}

            # dukungan data lama: cerapan tersimpan langsung tanpa pembungkus
            if (
                not cerapan_riwayat
                and data_detail_riwayat.get("visual")
            ):
                cerapan_riwayat = data_detail_riwayat

            nama_pemilik_riwayat = str(
                data_detail_riwayat.get("nama_pemilik", "") or ""
            ).strip()

            alamat_pemilik_riwayat = str(
                data_detail_riwayat.get("alamat", "") or ""
            ).strip()

            daya_baca = alat.get(
                "daya_baca"
            )

            tanpa_daya_baca = (
                daya_baca is None
            )

            satuan = str(
                alat.get(
                    "satuan_kapasitas",
                    ""
                )
                or alat.get(
                    "satuan_daya_baca",
                    ""
                )
                or ""
            ).strip()

            daftar_rincian_uttp.append({
                "_uttp_id": uttp_id,
                "nomor_alat": str(
                    data_detail_riwayat.get(
                        "nomor_alat",
                        ""
                    ) or ""
                ).strip(),
                "no": nomor,

                "nama_alat": str(
                    alat.get(
                        "jenis_uttp",
                        ""
                    )
                    or ""
                ).strip(),

                "merek": str(
                    alat.get(
                        "merk",
                        ""
                    )
                    or ""
                ).strip(),

                "model_tipe": str(
                    alat.get(
                        "tipe",
                        ""
                    )
                    or ""
                ).strip(),

                "nomor_seri": str(
                    alat.get(
                        "nomor_seri",
                        ""
                    )
                    or ""
                ).strip(),

                "kapasitas": rapikan_teks_angka_uttp(
                    alat.get(
                        "kapasitas",
                        ""
                    )
                ),


                "daya_baca": (
                    "-"
                    if tanpa_daya_baca
                    else rapikan_teks_angka_uttp(
                        daya_baca
                    )
                ),


                "tanpa_daya_baca": (
                    tanpa_daya_baca
                ),

                "satuan": satuan,

                "kelas": str(
                    alat.get(
                        "kelas",
                        ""
                    )
                    or ""
                ).strip(),

                "nilai_n": None,
                "nama_pemilik": nama_pemilik_riwayat,
                "alamat": alamat_pemilik_riwayat,
                "data_cerapan": cerapan_riwayat,

            })
            if detail_header.get("subjenis_uttp_umum") == "Meter Air":
                unit = daftar_rincian_uttp[-1]
                snapshot = data_detail_riwayat.get("identitas_meter_air") or {}
                if isinstance(snapshot, dict):
                    for k in (
                        "nama_alat", "merek", "model_tipe", "nomor_seri",
                        "nomor_alat", "kapasitas", "diameter", "kelas",
                    ):
                        if k in snapshot:
                            unit[k] = str(snapshot[k] or "")
                unit.update({
                    "nama_alat": "Meter Air",
                    "satuan": "m³/h",
                    "diameter": str(unit.get("diameter") or data_detail_riwayat.get("diameter") or ""),
                    "satuan_diameter": "mm",
                    "sample_cerapan": bool(data_detail_riwayat.get("sample_cerapan") or cerapan_riwayat),
                    "hasil_cerapan": data_detail_riwayat.get("hasil_cerapan") or "BELUM DIUJI",
                })

        # =================================================
        # GABUNGKAN HEADER + MASTER
        # =================================================
        detail_header[
            "pemilik"
        ] = str(
            perusahaan.get(
                "nama_perusahaan",
                ""
            )
            or ""
        ).strip()

        detail_header[
            "alamat"
        ] = str(
            perusahaan.get(
                "alamat",
                ""
            )
            or ""
        ).strip()

        detail_header[
            "daftar_rincian_uttp"
        ] = daftar_rincian_uttp

        detail_header[
            "jumlah_alat"
        ] = len(
            daftar_rincian_uttp
        )

        if detail_header.get("subjenis_uttp_umum") == "Meter Air":
            # Nama/alamat saat pengujian tidak ikut berubah apabila master
            # perusahaan diperbarui sesudah kegiatan ini.
            sumber = header.get("data_pengujian") or {}
            detail_header["_jumlah_alat_header_ma"] = sumber.get("jumlah_alat")
            for field in ("pemilik", "alamat"):
                if sumber.get(field):
                    detail_header[field] = sumber[field]

        kegiatan = dict(
            header
        )

        kegiatan[
            "data_pengujian"
        ] = detail_header

        hasil.append(
            kegiatan
        )

    # Pertahankan urutan tampilan lama: tanggal terbaru di atas.
    hasil.sort(
        key=lambda row: (
            str(row.get("tanggal_pengujian") or ""),
            int(row.get("id") or 0),
        ),
        reverse=True,
    )
    return hasil

def bulan_ke_romawi(bulan):
    romawi = [
        "I", "II", "III", "IV", "V", "VI",
        "VII", "VIII", "IX", "X", "XI", "XII",
    ]
    return romawi[bulan - 1]


def generate_nomor_sertifikat(tanggal):
    return (
        f"500.2.3.15/0000/BID-K/"
        f"{bulan_ke_romawi(tanggal.month)}/{tanggal.year}"
    )


def generate_nomor_order(tanggal):
    return (
        f"0000/SCD/"
        f"{bulan_ke_romawi(tanggal.month)}/{tanggal.year}"
    )

def ambil_nomor_order_berikutnya(tanggal, supabase=None):
    """Nomor order berikutnya dari tabel `pengujian` (bulan + tahun sama)."""
    if supabase is None:
        supabase = get_supabase_uttp()

    if isinstance(tanggal, str):
        tanggal = parse_tanggal_uttp(tanggal)

    romawi = bulan_ke_romawi(tanggal.month)
    tahun = tanggal.year

    response = (
        supabase
        .table("pengujian")
        .select("nomor_order")
        .ilike("nomor_order", f"%/SCD/{romawi}/{tahun}")
        .execute()
    )

    pola = re.compile(
        rf"^\s*(\d{{1,6}})\s*/\s*SCD\s*/\s*{romawi}\s*/\s*{tahun}\s*$",
        re.IGNORECASE,
    )

    tertinggi = 0
    for baris in (response.data or []):
        cocok = pola.match(str(baris.get("nomor_order") or "").strip())
        if cocok:
            tertinggi = max(tertinggi, int(cocok.group(1)))

    return f"{tertinggi + 1:04d}/SCD/{romawi}/{tahun}"


def ambil_nomor_sertifikat_berikutnya(tanggal, supabase=None):
    """Nomor sertifikat berikutnya. Format: 500.2.3.15/NNNN/BID-K/ROMAWI/TAHUN"""
    if supabase is None:
        supabase = get_supabase_uttp()

    if isinstance(tanggal, str):
        tanggal = parse_tanggal_uttp(tanggal)

    romawi = bulan_ke_romawi(tanggal.month)
    tahun = tanggal.year

    response = (
        supabase
        .table("pengujian")
        .select("nomor_sertifikat")
        .ilike("nomor_sertifikat", f"%/BID-K/{romawi}/{tahun}")
        .execute()
    )

    pola = re.compile(
        rf"^\s*500\.2\.3\.15\s*/\s*(\d{{1,6}})\s*/\s*BID-K"
        rf"\s*/\s*{romawi}\s*/\s*{tahun}\s*$",
        re.IGNORECASE,
    )

    tertinggi = 0
    for baris in (response.data or []):
        cocok = pola.match(str(baris.get("nomor_sertifikat") or "").strip())
        if cocok:
            tertinggi = max(tertinggi, int(cocok.group(1)))

    return f"500.2.3.15/{tertinggi + 1:04d}/BID-K/{romawi}/{tahun}"


def nomor_sertifikat_sudah_dipakai(nomor, kecuali_id=None, supabase=None):
    """True kalau `nomor` sudah dipakai baris LAIN di tabel pengujian."""
    if supabase is None:
        supabase = get_supabase_uttp()

    nomor = str(nomor or "").strip()
    if not nomor:
        return False

    res = (
        supabase
        .table("pengujian")
        .select("id")
        .eq("nomor_sertifikat", nomor)
        .limit(1)
        .execute()
    )

    data = res.data or []
    if not data:
        return False

    if kecuali_id is not None and str(data[0]["id"]) == str(kecuali_id):
        return False

    return True


def ambil_nomor_tersimpan(id_baris, kolom, supabase=None):
    """Ambil nomor_order / nomor_sertifikat dari baris pengujian tertentu."""
    if not id_baris:
        return ""

    if supabase is None:
        supabase = get_supabase_uttp()

    try:
        res = (
            supabase
            .table("pengujian")
            .select(kolom)
            .eq("id", id_baris)
            .limit(1)
            .execute()
        )
    except Exception:
        return ""

    if not res.data:
        return ""

    return str(res.data[0].get(kolom) or "").strip()


def bersihkan_nama_file_uttp(value):
    text = str(value or "").strip()

    text = re.sub(
        r'[\\/:*?"<>|]',
        "",
        text
    )

    text = re.sub(
        r"\s+",
        "_",
        text
    )

    return text.strip("_")


def bulan_singkat_uttp(tanggal):
    bulan = {
        1: "JAN",
        2: "FEB",
        3: "MAR",
        4: "APR",
        5: "MEI",
        6: "JUN",
        7: "JUL",
        8: "AGS",
        9: "SEP",
        10: "OKT",
        11: "NOV",
        12: "DES",
    }

    return bulan.get(
        tanggal.month,
        ""
    )


def format_nama_file_uttp(
    data,
    jenis_dokumen="Sertifikat"
):
    pemilik = bersihkan_nama_file_uttp(
        data.get(
            "pemilik",
            "PEMILIK"
        )
    )

    penera = bersihkan_nama_file_uttp(
        data.get(
            "penera_1",
            "PENERA"
        )
    )

    tanggal = parse_tanggal_uttp(
        data.get(
            "tanggal_pengujian"
        )
    )

    tanggal_text = (
        f"{tanggal.day:02d}_"
        f"{bulan_singkat_uttp(tanggal)}"
    )

    return (
        f"{pemilik}_"
        f"UTTP_"
        f"{jenis_dokumen}_"
        f"{penera}_"
        f"{tanggal_text}.pdf"
    )
def konversi_ke_gram(nilai, satuan):
    try:
        # Mendukung penulisan 0,005 maupun 0.005
        nilai_text = str(nilai).strip().replace(",", ".")
        nilai_angka = float(nilai_text)

    except (TypeError, ValueError):
        return None

    if satuan == "kg":
        return nilai_angka * 1000

    if satuan == "g":
        return nilai_angka

    return None

def tentukan_kelas_timbangan(
    kapasitas,
    daya_baca,
    satuan
):
    max_gram = konversi_ke_gram(
        kapasitas,
        satuan
    )

    e_gram = konversi_ke_gram(
        daya_baca,
        satuan
    )

    if (
        max_gram is None
        or e_gram is None
        or max_gram <= 0
        or e_gram <= 0
    ):
        return "", None

    max_kg = max_gram / 1000
    e_kg = e_gram / 1000

    n = max_kg / e_kg

    # Kelas IIII
    if n < 1000:
        return "IIII", n

    # Kelas III
    if 1000 <= n <= 10000:
        return "III", n

    # Kelas II
    if 10000 < n <= 100000:
        if max_kg > 75:
            return "III", n

        return "II", n

    # Kelas I
    if n > 100000:
        return "I", n

    return "", n

def _read_excel(path):
    if not path.exists():
        return None

    return pd.read_excel(path, engine="openpyxl")


@st.cache_data(ttl=60)
def load_data_penera():
    try:
        supabase = get_supabase_uttp()

        response = (
            supabase
            .table("penera")
            .select(
                "id, nama, nip, golongan, status"
            )
            .eq(
                "status",
                "aktif"
            )
            .order(
                "nama"
            )
            .execute()
        )

        rows = response.data or []

        if not rows:
            return pd.DataFrame(
                columns=[
                    "ID",
                    "Nama",
                    "NIP",
                    "Golongan",
                    "Status",
                ]
            )

        df = pd.DataFrame(rows)

        df = df.rename(
            columns={
                "id": "ID",
                "nama": "Nama",
                "nip": "NIP",
                "golongan": "Golongan",
                "status": "Status",
            }
        )

        for column in [
            "Nama",
            "NIP",
            "Golongan",
            "Status",
        ]:
            if column not in df.columns:
                df[column] = ""

            df[column] = (
                df[column]
                .fillna("")
                .astype(str)
                .str.strip()
            )

        # Hindari NIP tampil seperti 1987.....0
        df["NIP"] = (
            df["NIP"]
            .str.replace(
                r"\.0$",
                "",
                regex=True,
            )
        )

        df = (
            df[
                df["Nama"] != ""
            ]
            .drop_duplicates(
                subset=["Nama"],
                keep="first",
            )
            .sort_values("Nama")
            .reset_index(drop=True)
        )

        return df

    except Exception as exc:
        st.warning(
            "Data penera dari Supabase "
            f"tidak dapat dibaca: {exc}"
        )

        return pd.DataFrame(
            columns=[
                "ID",
                "Nama",
                "NIP",
                "Golongan",
                "Status",
            ]
        )


def load_data_perusahaan():
    """
    Ambil daftar perusahaan dari Supabase (tabel: perusahaan).
    Fallback: file Excel lokal data/data_perusahaan.xlsx.
    Hasil di-cache di session_state agar tidak query tiap rerun.
    """
    cache_key = "uttp_cache_data_perusahaan"

    cache = st.session_state.get(cache_key)
    waktu_cache = st.session_state.get(cache_key + "_waktu", 0.0)

    # Cache hanya berlaku 60 detik agar perusahaan baru cepat terlihat.
    if (
        isinstance(cache, pd.DataFrame)
        and not cache.empty
        and monotonic() - waktu_cache < 60
    ):
        return cache

    df = pd.DataFrame(
        columns=["Nama Perusahaan", "Alamat"]
    )

    try:
        supabase = get_supabase_uttp()

        rows = ambil_semua_baris(
            supabase,
            "perusahaan",
            "id, nama_perusahaan, alamat",
        )

        if rows:
            df = pd.DataFrame(rows)
            df = df.rename(
                columns={
                    "nama_perusahaan": "Nama Perusahaan",
                    "alamat": "Alamat",
                }
            )

    except Exception as exc:
        st.warning(
            f"Gagal mengambil data perusahaan dari Supabase: {exc}"
        )

    if df.empty:
        try:
            df_excel = _read_excel(
                PROJECT_ROOT / "data" / "data_perusahaan.xlsx"
            )

            if df_excel is not None:
                df = df_excel

        except Exception as exc:
            st.warning(
                f"Data perusahaan tidak dapat dibaca: {exc}"
            )

    for column in ["Nama Perusahaan", "Alamat"]:
        if column not in df.columns:
            df[column] = ""

    df["Nama Perusahaan"] = (
        df["Nama Perusahaan"]
        .fillna("")
        .astype(str)
        .str.strip()
    )

    df["Alamat"] = (
        df["Alamat"]
        .fillna("")
        .astype(str)
        .str.strip()
    )

    df = df[df["Nama Perusahaan"] != ""]

    df["_panjang_alamat"] = df["Alamat"].str.len()

    df = (
        df.sort_values("_panjang_alamat", ascending=False)
        .drop_duplicates(subset=["Nama Perusahaan"], keep="first")
        .drop(columns=["_panjang_alamat"])
        .sort_values("Nama Perusahaan")
        .reset_index(drop=True)
    )

    if not df.empty:
        st.session_state[cache_key] = df
        st.session_state[cache_key + "_waktu"] = monotonic()

    return df

def update_perusahaan_terpilih_uttp():
    selected = str(
        st.session_state.get(
            "uttp_perusahaan_select",
            ""
        )
    ).strip()

    df_perusahaan = st.session_state.get(
        "uttp_data_perusahaan"
    )

    if (
        not selected
        or df_perusahaan is None
        or df_perusahaan.empty
    ):
        return

    row = df_perusahaan[
        df_perusahaan["Nama Perusahaan"]
        .astype(str)
        .str.strip()
        == selected
    ]

    if row.empty:
        return

    data_perusahaan = row.iloc[0]

    alamat = data_perusahaan.get(
        "Alamat",
        ""
    )

    if pd.isna(alamat):
        alamat = ""

    st.session_state[
        "uttp_nama_perusahaan"
    ] = selected

    st.session_state[
        "uttp_alamat_input"
    ] = str(alamat).strip()

    st.session_state[
        "uttp_manual_perusahaan"
    ] = False
    
def update_nomor_dokumen_uttp():
    """
    Dipanggil saat Tanggal Pengujian / Tanggal Sertifikat berubah.
    - Nomor Order      : bulan Romawi = bulan Tanggal Pengujian
    - Nomor Sertifikat : bulan Romawi = bulan Tanggal Sertifikat
    Nomor yang sudah diedit manual TIDAK ditimpa.
    """
    tanggal_uji = st.session_state.get(
        "uttp_tanggal_pengujian",
        date.today()
    )

    tanggal_sert = st.session_state.get(
        "uttp_tanggal_sertifikat",
        tanggal_uji
    )

    nomor_order_skrg = str(
        st.session_state.get("uttp_nomor_order", "") or ""
    ).strip()

    if (not nomor_order_skrg) or nomor_order_skrg.startswith("0000/SCD/"):
        # ---- pakai ulang kalau perusahaan + tanggal pengujian sama ----
        nama_perusahaan_form = _ambil_nama_perusahaan_form_uttp()

        nomor_order_lama = cari_nomor_order_sebelumnya_uttp(
            nama_perusahaan_form,
            tanggal_uji,
        )

        if nomor_order_lama:
            st.session_state["uttp_nomor_order"] = nomor_order_lama
        else:
            try:
                st.session_state["uttp_nomor_order"] = (
                    ambil_nomor_order_berikutnya(tanggal_uji)
                )
            except Exception:
                pass


    nomor_sert_skrg = str(
        st.session_state.get("uttp_nomor_sertifikat", "") or ""
    ).strip()

    if (
        (not nomor_sert_skrg)
        or nomor_sert_skrg.startswith("500.2.3.15/0000/BID-K/")
    ):
        try:
            st.session_state["uttp_nomor_sertifikat"] = (
                ambil_nomor_sertifikat_berikutnya(tanggal_sert)
            )
        except Exception:
            pass

    
def parse_tanggal_uttp(value, default=None):
    if default is None:
        default = date.today()

    if isinstance(value, date):
        return value

    if value:
        try:
            return date.fromisoformat(
                str(value)
            )
        except ValueError:
            pass

    return default
    
def update_penera_1_uttp():
    selected = str(
        st.session_state.get(
            "uttp_penera_1",
            ""
        )
    ).strip()

    df_penera = st.session_state.get(
        "uttp_data_penera"
    )

    if (
        not selected
        or df_penera is None
        or df_penera.empty
    ):
        st.session_state[
            "uttp_nip_penera_1"
        ] = ""

        st.session_state[
            "uttp_golongan_penera_1"
        ] = ""

        return

    row = df_penera[
        df_penera["Nama"]
        .astype(str)
        .str.strip()
        == selected
    ]

    if row.empty:
        return

    data_penera = row.iloc[0]

    st.session_state[
        "uttp_nip_penera_1"
    ] = str(
        data_penera.get(
            "NIP",
            ""
        )
    ).strip()

    st.session_state[
        "uttp_golongan_penera_1"
    ] = str(
        data_penera.get(
            "Golongan",
            ""
        )
    ).strip()


def update_penera_2_uttp():
    selected = str(
        st.session_state.get(
            "uttp_penera_2",
            ""
        )
    ).strip()

    df_penera = st.session_state.get(
        "uttp_data_penera"
    )

    if (
        not selected
        or df_penera is None
        or df_penera.empty
    ):
        st.session_state[
            "uttp_nip_penera_2"
        ] = ""

        st.session_state[
            "uttp_golongan_penera_2"
        ] = ""

        return

    row = df_penera[
        df_penera["Nama"]
        .astype(str)
        .str.strip()
        == selected
    ]

    if row.empty:
        return

    data_penera = row.iloc[0]

    st.session_state[
        "uttp_nip_penera_2"
    ] = str(
        data_penera.get(
            "NIP",
            ""
        )
    ).strip()

    st.session_state[
        "uttp_golongan_penera_2"
    ] = str(
        data_penera.get(
            "Golongan",
            ""
        )
    ).strip()
def init_uttp_state():
    if "uttp_saved_data" not in st.session_state:
        st.session_state.uttp_saved_data = {}

    saved = st.session_state.uttp_saved_data

    tanggal_pengujian_saved = parse_tanggal_uttp(
        saved.get(
            "tanggal_pengujian"
        )
    )

    tanggal_sertifikat_saved = parse_tanggal_uttp(
        saved.get(
            "tanggal_sertifikat"
        )
    )

    rincian_saved = saved.get(
        "daftar_rincian_uttp",
        []
    )

    if not isinstance(rincian_saved, list):
        rincian_saved = []

    defaults = {
        # =================================================
        # FILE / STATUS DATABASE
        # =================================================
        "uttp_generated_files": {},

        "uttp_sudah_disimpan_db": False,

        "uttp_last_pengujian_id": None,

        # =================================================
        # MASTER DATA
        # =================================================
        "uttp_data_penera": (
            load_data_penera()
        ),

        "uttp_data_perusahaan": (
            load_data_perusahaan()
        ),

        # =================================================
        # PEMILIK
        # =================================================
        "uttp_nama_perusahaan": (
            saved.get(
                "pemilik",
                ""
            )
        ),

        "uttp_alamat_input": (
            saved.get(
                "alamat",
                ""
            )
        ),

        "uttp_manual_perusahaan": False,

        # =================================================
        # NAVIGASI
        # =================================================
        "uttp_mode": (
            "📝 Input Data Pengujian"
        ),

        # =================================================
        # JUMLAH RINCIAN
        # =================================================
        "uttp_jumlah_rincian_alat": max(
            1,
            len(rincian_saved)
        ),

        # =================================================
        # DATA PENGUJIAN
        # =================================================
        "uttp_jenis_pengujian": (
            saved.get(
                "jenis_pengujian",
                "Tera Ulang"
            )
        ),

        "uttp_lokasi_pengujian": (
            saved.get(
                "lokasi_pengujian",
                "Perusahaan"
            )
        ),

        "uttp_tanggal_pengujian": (
            tanggal_pengujian_saved
        ),

        "uttp_tanggal_sertifikat": (
            tanggal_sertifikat_saved
        ),

        "uttp_nomor_sertifikat": (
            saved.get(
                "nomor_sertifikat"
            )
            or generate_nomor_sertifikat(
                tanggal_sertifikat_saved
            )
        ),

        
        "uttp_nomor_order": (
            saved.get(
                "nomor_order"
            )
            or generate_nomor_order(
                tanggal_pengujian_saved
            )
        ),

        # =================================================
        # ALAT STANDAR
        # =================================================
        "uttp_alat_standar": (
            saved.get(
                "alat_standar",
                []
            )
        ),

        # =================================================
        # PENERA
        # =================================================
        "uttp_jumlah_penera": (
            saved.get(
                "jumlah_penera",
                1
            )
        ),

        "uttp_penera_1": (
            saved.get(
                "penera_1",
                ""
            )
        ),

        "uttp_penera_2": (
            saved.get(
                "penera_2",
                ""
            )
        ),

        "uttp_nip_penera_1": (
            saved.get(
                "nip_penera_1",
                ""
            )
        ),

        "uttp_golongan_penera_1": (
            saved.get(
                "golongan_penera_1",
                ""
            )
        ),

        "uttp_nip_penera_2": (
            saved.get(
                "nip_penera_2",
                ""
            )
        ),

        "uttp_golongan_penera_2": (
            saved.get(
                "golongan_penera_2",
                ""
            )
        ),
    }

    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value

    # Gunakan hasil master perusahaan terbaru saat cache kadaluwarsa.
    # load_data_perusahaan() sudah dipanggil saat menyusun defaults.
    st.session_state["uttp_data_perusahaan"] = defaults[
        "uttp_data_perusahaan"
    ]
    
    # =====================================================
    # REFRESH MASTER PENERA UTTP
    # =====================================================
    df_penera_uttp = st.session_state.get(
        "uttp_data_penera"
    )

    if (
        df_penera_uttp is None
        or not isinstance(
            df_penera_uttp,
            pd.DataFrame
        )
        or df_penera_uttp.empty
    ):
        st.session_state[
            "uttp_data_penera"
        ] = load_data_penera()

def reset_form_uttp():
    for key in list(st.session_state.keys()):
        if key.startswith("uttp_"):
            del st.session_state[key]
def kembali_ke_input_uttp():

    saved = st.session_state.get(
        "uttp_saved_data",
        {}
    ) or {}

    # =====================================================
    # IDENTITAS PEMILIK
    # =====================================================
    st.session_state[
        "uttp_nama_perusahaan"
    ] = str(
        saved.get(
            "pemilik",
            ""
        )
        or ""
    ).strip()

    st.session_state[
        "uttp_alamat_input"
    ] = str(
        saved.get(
            "alamat",
            ""
        )
        or ""
    ).strip()

    # =====================================================
    # DATA SERTIFIKAT
    # =====================================================
    st.session_state[
        "uttp_jenis_pengujian"
    ] = saved.get(
        "jenis_pengujian",
        "Tera Ulang"
    )

    st.session_state[
        "uttp_lokasi_pengujian"
    ] = saved.get(
        "lokasi_pengujian",
        "Perusahaan"
    )

    st.session_state[
        "uttp_tanggal_pengujian"
    ] = parse_tanggal_uttp(
        saved.get(
            "tanggal_pengujian"
        )
    )

    st.session_state[
        "uttp_tanggal_sertifikat"
    ] = parse_tanggal_uttp(
        saved.get(
            "tanggal_sertifikat"
        )
    )

    tanggal_pengujian_restore = (
        parse_tanggal_uttp(
            saved.get(
                "tanggal_pengujian"
            )
        )
    )
    
    st.session_state[
        "uttp_nomor_sertifikat"
    ] = str(
        saved.get(
            "nomor_sertifikat"
        )
        or generate_nomor_sertifikat(
            parse_tanggal_uttp(
                saved.get("tanggal_sertifikat")
            )
        )

    ).strip()
    
    st.session_state[
        "uttp_nomor_order"
    ] = str(
        saved.get(
            "nomor_order"
        )
        or generate_nomor_order(
            tanggal_pengujian_restore
        )
    ).strip()

    # =====================================================
    # ALAT STANDAR
    # =====================================================
    st.session_state[
        "uttp_alat_standar"
    ] = (
        saved.get(
            "alat_standar",
            []
        )
        or []
    )

    # =====================================================
    # JUMLAH RINCIAN
    # =====================================================
    daftar_rincian = (
        saved.get(
            "daftar_rincian_uttp",
            []
        )
        or []
    )

    st.session_state[
        "uttp_jumlah_rincian_alat"
    ] = max(
        1,
        len(
            daftar_rincian
        )
    )

    # =====================================================
    # PENERA
    # =====================================================
    st.session_state[
        "uttp_jumlah_penera"
    ] = int(
        saved.get(
            "jumlah_penera",
            1
        )
        or 1
    )

    st.session_state[
        "uttp_penera_1"
    ] = str(
        saved.get(
            "penera_1",
            ""
        )
        or ""
    ).strip()

    st.session_state[
        "uttp_nip_penera_1"
    ] = str(
        saved.get(
            "nip_penera_1",
            ""
        )
        or ""
    ).strip()

    st.session_state[
        "uttp_golongan_penera_1"
    ] = str(
        saved.get(
            "golongan_penera_1",
            ""
        )
        or ""
    ).strip()

    st.session_state[
        "uttp_penera_2"
    ] = str(
        saved.get(
            "penera_2",
            ""
        )
        or ""
    ).strip()

    st.session_state[
        "uttp_nip_penera_2"
    ] = str(
        saved.get(
            "nip_penera_2",
            ""
        )
        or ""
    ).strip()

    st.session_state[
        "uttp_golongan_penera_2"
    ] = str(
        saved.get(
            "golongan_penera_2",
            ""
        )
        or ""
    ).strip()

    # =====================================================
    # MODE INPUT
    # =====================================================
    if saved.get("nama_alat") == "Meter Air":
        st.session_state.pop("uttp_ma_removed_indices", None)
        st.session_state["uttp_nama_alat"] = "Meter Air"
        st.session_state["uttp_ma_bus"] = saved.get("bejana_volume_nominal", "100 L")
        st.session_state["uttp_tampilkan_nomor_alat"] = bool(saved.get("tampilkan_nomor_alat"))
        for index, item in enumerate(daftar_rincian):
            for field in ("merek", "model_tipe", "nomor_seri", "nomor_alat", "kapasitas", "diameter", "kelas"):
                st.session_state[f"uttp_ma_rincian_{field}_{index}"] = str(item.get(field) or "")

    st.session_state[
        "uttp_mode"
    ] = "📝 Input Data Pengujian"
def validasi_data_uttp(
    pemilik,
    alamat,
    daftar_rincian,
    alat_standar,
    penera_1,
    jumlah_penera,
    penera_2,
):
    errors = []

    if not str(
        pemilik
    ).strip():
        errors.append(
            "Nama pemilik/perusahaan belum diisi."
        )

    if not str(
        alamat
    ).strip():
        errors.append(
            "Alamat pemilik/perusahaan belum diisi."
        )

    if not alat_standar:
        errors.append(
            "Pilih minimal satu alat standar."
        )

    if not str(
        penera_1
    ).strip():
        errors.append(
            "Penera 1 belum dipilih."
        )

    if (
        jumlah_penera == 2
        and not str(
            penera_2
        ).strip()
    ):
        errors.append(
            "Penera 2 belum dipilih."
        )

    if not daftar_rincian:
        errors.append(
            "Daftar rincian UTTP belum tersedia."
        )

    for index, item in enumerate(
        daftar_rincian,
        start=1
    ):
        nama_alat = str(
            item.get(
                "nama_alat",
                ""
            )
        ).strip()

        merek = str(
            item.get(
                "merek",
                ""
            )
        ).strip()

        model_tipe = str(
            item.get(
                "model_tipe",
                ""
            )
        ).strip()

        nomor_seri = str(
            item.get(
                "nomor_seri",
                ""
            )
        ).strip()

        kapasitas = str(
            item.get(
                "kapasitas",
                ""
            )
        ).strip()

        daya_baca = str(
            item.get(
                "daya_baca",
                ""
            )
        ).strip()

        kelas = str(
            item.get(
                "kelas",
                ""
            )
        ).strip()

        if not nama_alat:
            errors.append(
                f"Rincian {index}: nama alat belum diisi."
            )

        if not merek:
            errors.append(
                f"Rincian {index}: merek belum diisi."
            )

        if not model_tipe:
            errors.append(
                f"Rincian {index}: model/tipe belum diisi."
            )

        if not nomor_seri:
            errors.append(
                f"Rincian {index}: nomor seri belum diisi."
            )

        if not kapasitas:
            errors.append(
                f"Rincian {index}: kapasitas belum diisi."
            )

        if nama_alat == "Meter Air":
            for field, label in (("kapasitas", "kapasitas"), ("diameter", "diameter")):
                nilai = angka_numeric_uttp(item.get(field))
                if nilai is None or not math.isfinite(nilai) or nilai <= 0:
                    errors.append(f"Rincian {index}: {label} harus berupa angka positif.")
            if not kelas:
                errors.append(f"Rincian {index}: kelas Meter Air belum diisi.")
            if len(alat_standar or []) != 1 or alat_standar[0] not in [
                f"Bejana Ukur Standar {v}" for v in BEJANA_PRESET_UTTP
            ]:
                errors.append(f"Rincian {index}: pilih BUS 100 L atau 5000 L.")
            continue

        tanpa_daya_baca = bool(
            item.get(
                "tanpa_daya_baca",
                False
            )
        )
        
        if (
            not tanpa_daya_baca
            and not daya_baca
        ):
            errors.append(
                f"Rincian {index}: daya baca belum diisi."
            )

        if not kelas:
            errors.append(
                f"Rincian {index}: kelas timbangan tidak valid."
            )

    return errors
    
# =========================================================
# GUNAKAN RIWAYAT UNTUK EDIT UTTP UMUM
# =========================================================
def gunakan_data_lama_untuk_edit_uttp(
    pengujian
):
    detail = (
        pengujian.get(
            "data_pengujian"
        )
        or {}
    )
    if detail.get("subjenis_uttp_umum") == "Meter Air":
        _muat_form_meter_air_uttp(pengujian, baru=False)
        return


    pengujian_id = (
        pengujian.get(
            "id"
        )
    )

    if pengujian_id is None:
        raise ValueError(
            "ID pengujian tidak ditemukan."
        )

    daftar_rincian = (
        detail.get(
            "daftar_rincian_uttp",
            []
        )
        or []
    )

    # =====================================================
    # TENTUKAN JENIS ALAT UTAMA
    # =====================================================
    daftar_jenis = {
        str(
            item.get(
                "nama_alat",
                ""
            )
            or ""
        ).strip()
        for item in daftar_rincian
        if str(
            item.get(
                "nama_alat",
                ""
            )
            or ""
        ).strip()
    }

    if len(daftar_jenis) == 1:
        nama_alat = next(
            iter(
                daftar_jenis
            )
        )

    else:
        nama_alat = "Timbangan"

    data_edit = {
        "_edit_pengujian_id": (
            pengujian_id
        ),
        "tampilkan_nomor_alat": bool(
            detail.get(
                "tampilkan_nomor_alat",
                False
            )
        ),
        "pemilik": (
            detail.get(
                "pemilik",
                ""
            )
        ),

        "alamat": (
            detail.get(
                "alamat",
                ""
            )
        ),

        "nama_alat": (
            nama_alat
        ),

        "jumlah_alat": len(
            daftar_rincian
        ),

        "daftar_alat_uttp": [
            {
                "nama_alat": (
                    nama_alat
                ),
                "jumlah": len(
                    daftar_rincian
                ),
                "keterangan": "Terlampir",
            }
        ],

        "daftar_rincian_uttp": (
            daftar_rincian
        ),

        "alat_standar": (
            detail.get(
                "alat_standar",
                []
            )
            or []
        ),
        "daftar_alat_standar_peminjaman": (
            detail.get(
                "daftar_alat_standar_peminjaman",
                []
            )
            or []
        ),
        "jenis_pengujian": (
            pengujian.get(
                "jenis_pengujian",
                "Tera Ulang"
            )
        ),

        "lokasi_pengujian": (
            detail.get(
                "lokasi_pengujian",
                "Perusahaan"
            )
        ),

        # ================================================
        # DATA CERAPAN
        # ================================================
        "lokasi": (
            detail.get(
                "lokasi",
                ""
            )
        ),

        "metode": (
            detail.get(
                "metode",
                ""
            )
        ),

        "jenis_layanan": (
            detail.get(
                "jenis_layanan",
                "UTTP Umum"
            )
        ),

        "tanggal_pengujian": (
            pengujian.get(
                "tanggal_pengujian"
            )
        ),

        "tanggal_sertifikat": (
            pengujian.get(
                "tanggal_sertifikat"
            )
        ),

        "nomor_sertifikat": (
            pengujian.get(
                "nomor_sertifikat",
                ""
            )
        ),

        "nomor_order": (
            pengujian.get(
                "nomor_order",
                ""
            )
        ),

        "jumlah_penera": (
            2
            if str(
                pengujian.get(
                    "penera_2",
                    ""
                )
                or ""
            ).strip()
            else 1
        ),

        "penera_1": (
            pengujian.get(
                "penera_1",
                ""
            )
        ),

        "nip_penera_1": (
            detail.get(
                "nip_penera_1",
                ""
            )
        ),

        "golongan_penera_1": (
            detail.get(
                "golongan_penera_1",
                ""
            )
        ),

        "penera_2": (
            pengujian.get(
                "penera_2",
                ""
            )
            or ""
        ),

        "nip_penera_2": (
            detail.get(
                "nip_penera_2",
                ""
            )
        ),

        "golongan_penera_2": (
            detail.get(
                "golongan_penera_2",
                ""
            )
        ),
    }

    # =====================================================
    # HAPUS STATE FORM LAMA
    # =====================================================
    for key in list(
        st.session_state.keys()
    ):
        if key.startswith(
            "uttp_"
        ):
            st.session_state.pop(
                key,
                None
            )

    # =====================================================
    # AKTIFKAN DATA EDIT
    # =====================================================
    st.session_state[
        "uttp_saved_data"
    ] = data_edit

    st.session_state[
        "uttp_edit_pengujian_id"
    ] = pengujian_id

    # Pengujian lama akan diedit,
    # jadi hasil Generate sebelumnya tidak berlaku.
    st.session_state[
        "uttp_sudah_disimpan_db"
    ] = False

    st.session_state[
        "uttp_last_pengujian_id"
    ] = None

    st.session_state[
        "uttp_generated_files"
    ] = {}

    st.session_state[
        "uttp_mode"
    ] = "📝 Input Data Pengujian"
# =========================================================
# GUNAKAN RIWAYAT UNTUK PENGUJIAN BARU
# =========================================================
def gunakan_riwayat_untuk_pengujian_baru_uttp(
    pengujian
):
    detail = (
        pengujian.get(
            "data_pengujian"
        )
        or {}
    )
    if detail.get("subjenis_uttp_umum") == "Meter Air":
        _muat_form_meter_air_uttp(pengujian, baru=True)
        return


    daftar_rincian = (
        detail.get(
            "daftar_rincian_uttp",
            []
        )
        or []
    )

    if not daftar_rincian:
        raise ValueError(
            "Riwayat tidak memiliki rincian UTTP."
        )

    # =====================================================
    # TENTUKAN JENIS ALAT UTAMA
    # =====================================================
    daftar_jenis = {
        str(
            item.get(
                "nama_alat",
                ""
            )
            or ""
        ).strip()
        for item in daftar_rincian
        if str(
            item.get(
                "nama_alat",
                ""
            )
            or ""
        ).strip()
    }

    if len(daftar_jenis) == 1:
        nama_alat = next(
            iter(
                daftar_jenis
            )
        )
    else:
        nama_alat = "Timbangan"

    # =====================================================
    # TANGGAL PENGUJIAN BARU
    # =====================================================
    tanggal_baru = date.today()

    # =====================================================
    # COPY RINCIAN
    #
    # _uttp_id TETAP DIPERTAHANKAN
    # supaya menggunakan master alat yang sama.
    # =====================================================
    rincian_baru = []

    for nomor, item in enumerate(
        daftar_rincian,
        start=1
    ):
        item_baru = dict(
            item
        )

        item_baru[
            "no"
        ] = nomor

        rincian_baru.append(
            item_baru
        )

    # =====================================================
    # DATA BARU
    # =====================================================
    data_baru = {
        # PENTING:
        # Tidak ada _edit_pengujian_id.
        # Ini kegiatan baru.
        "_edit_pengujian_id": None,

        "pemilik": (
            detail.get(
                "pemilik",
                ""
            )
        ),
        "tampilkan_nomor_alat": bool(
            detail.get(
                "tampilkan_nomor_alat",
                False
            )
        ),
        "alamat": (
            detail.get(
                "alamat",
                ""
            )
        ),

        "nama_alat": (
            nama_alat
        ),

        "jumlah_alat": len(
            rincian_baru
        ),

        "daftar_alat_uttp": [
            {
                "nama_alat": (
                    nama_alat
                ),
                "jumlah": len(
                    rincian_baru
                ),
                "keterangan": "Terlampir",
            }
        ],

        "daftar_rincian_uttp": (
            rincian_baru
        ),

        "alat_standar": (
            detail.get(
                "alat_standar",
                []
            )
            or []
        ),
        "daftar_alat_standar_peminjaman": (
            detail.get(
                "daftar_alat_standar_peminjaman",
                []
            )
            or []
        ),
        # Pengujian berikutnya umumnya Tera Ulang.
        "jenis_pengujian": "Tera Ulang",

        "lokasi_pengujian": (
            detail.get(
                "lokasi_pengujian",
                "Perusahaan"
            )
        ),

        # ================================================
        # DATA CERAPAN
        # ================================================
        "lokasi": (
            detail.get(
                "lokasi",
                ""
            )
        ),

        "metode": (
            detail.get(
                "metode",
                ""
            )
        ),

        "jenis_layanan": (
            detail.get(
                "jenis_layanan",
                "UTTP Umum"
            )
        ),

        "tanggal_pengujian": (
            tanggal_baru.isoformat()
        ),

        "tanggal_sertifikat": (
            tanggal_baru.isoformat()
        ),

        # Nomor dibuat baru.
        "nomor_sertifikat": (
            generate_nomor_sertifikat(
                tanggal_baru
            )
        ),

        "nomor_order": (
            generate_nomor_order(
                tanggal_baru
            )
        ),

        # Penera boleh memakai data sebelumnya,
        # nanti tetap dapat diubah di form.
        "jumlah_penera": (
            2
            if str(
                pengujian.get(
                    "penera_2",
                    ""
                )
                or ""
            ).strip()
            else 1
        ),

        "penera_1": (
            pengujian.get(
                "penera_1",
                ""
            )
        ),

        "nip_penera_1": (
            detail.get(
                "nip_penera_1",
                ""
            )
        ),

        "golongan_penera_1": (
            detail.get(
                "golongan_penera_1",
                ""
            )
        ),

        "penera_2": (
            pengujian.get(
                "penera_2",
                ""
            )
            or ""
        ),

        "nip_penera_2": (
            detail.get(
                "nip_penera_2",
                ""
            )
        ),

        "golongan_penera_2": (
            detail.get(
                "golongan_penera_2",
                ""
            )
        ),
    }

    # =====================================================
    # BERSIHKAN STATE FORM
    # =====================================================
    for key in list(
        st.session_state.keys()
    ):
        if key.startswith(
            "uttp_"
        ):
            st.session_state.pop(
                key,
                None
            )

    # =====================================================
    # PASTIKAN BUKAN MODE EDIT
    # =====================================================
    st.session_state.pop(
        "uttp_edit_pengujian_id",
        None
    )

    st.session_state[
        "uttp_saved_data"
    ] = data_baru

    st.session_state[
        "uttp_sudah_disimpan_db"
    ] = False

    st.session_state[
        "uttp_last_pengujian_id"
    ] = None

    st.session_state[
        "uttp_generated_files"
    ] = {}

    st.session_state[
        "uttp_mode"
    ] = "📝 Input Data Pengujian"
    
    for _kunci in list(st.session_state.keys()):
        _nama_kunci = str(_kunci)
        if not _nama_kunci.startswith("uttp_rincian_"):
            continue
        if "daya_baca" not in _nama_kunci:
            continue
        st.session_state[_kunci] = rapikan_teks_angka_uttp(
            st.session_state[_kunci]
        )

DEFAULT_BKD_METER_AIR_UTTP = (4.0, 4.0, 10.0)


def _angka_cerapan_ma(value):
    value = angka_numeric_uttp(value)
    return value if value is not None and math.isfinite(value) else None


def hitung_cerapan_meter_air_uttp(raw_tests, bejana_sb):
    """Hitung tiga pengujian dengan rumus modul Meter Air yang sudah ada."""
    sb = _angka_cerapan_ma(bejana_sb)
    if sb is None:
        raise ValueError("Kesalahan penunjukan BUS (SB) tidak valid.")

    hasil_pengujian = []
    for i in range(3):
        raw = raw_tests[i] if i < len(raw_tests) else {}
        values = {
            key: _angka_cerapan_ma(raw.get(key))
            for key in (
                "kecepatan_alir", "vb2", "pembacaan_akhir_meter", "vm1",
                "suhu", "tekanan", "bkd", "ketidaktetapan", "kepekaan",
            )
        }
        vb1 = 0.0
        vb = values["vb2"] - vb1 if values["vb2"] is not None else None
        akhir = values["pembacaan_akhir_meter"]
        awal = values["vm1"]
        vm2 = akhir - sb if akhir is not None else None
        vm = vm2 - awal if vm2 is not None and awal is not None else None
        error = (vm - vb) / vb * 100 if vm is not None and vb is not None and vb > 0 else None
        if error is not None and not math.isfinite(error):
            error = None

        # Pembacaan kosong tidak disamakan dengan nol. Meter yang berhenti
        # (pembacaan awal = akhir) tetap dapat menghasilkan TIDAK SAH.
        wajib = ("kecepatan_alir", "vb2", "pembacaan_akhir_meter", "vm1", "suhu", "tekanan", "bkd")
        lengkap = (
            all(values[key] is not None for key in wajib)
            and values["kecepatan_alir"] > 0
            and vb is not None and vb > 0
            and awal >= 0 and akhir >= awal
            and values["tekanan"] >= 0
            and values["bkd"] >= 0
            and error is not None
        )

        if not lengkap:
            hasil = "BELUM DIUJI"
        elif abs(error) <= values["bkd"]:
            hasil = "SAH"
        else:
            hasil = "TIDAK SAH"

        hasil_pengujian.append({
            "no": i + 1,
            **values,
            "vb1": vb1,
            "vb": vb,
            "vm2": vm2,
            "vm": vm,
            "kesalahan_meter_air": error,
            "hasil": hasil,
        })

    if any(item["hasil"] == "BELUM DIUJI" for item in hasil_pengujian):
        hasil_akhir = "BELUM LENGKAP"
    elif any(item["hasil"] == "TIDAK SAH" for item in hasil_pengujian):
        hasil_akhir = "BATAL"
    else:
        hasil_akhir = "SAH"

    return {
        "hasil_pengujian": hasil_pengujian,
        "hasil_akhir": hasil_akhir,
        "hasil": hasil_akhir,
    }


def _bejana_cerapan_ma_uttp(data):
    volume = data.get("bejana_volume_nominal")
    if volume not in BEJANA_PRESET_UTTP:
        raise ValueError("Pilih BUS 100 L atau 5000 L di Input Data Pengujian.")
    preset = data.get("bejana_preset")
    if not isinstance(preset, dict) or preset.get("volume_nominal") != volume:
        preset = BEJANA_PRESET_UTTP[volume]
    if _angka_cerapan_ma(preset.get("sb")) is None:
        raise ValueError("Nilai SB bejana ukur tidak valid.")
    return dict(preset)


def _konteks_cerapan_ma_uttp(data, rincian):
    # Cerapan harus ditinjau ulang jika alat, BUS, atau tanggal pengujian berubah.
    return {
        "tanggal_pengujian": str(data.get("tanggal_pengujian") or ""),
        "jenis_pengujian": str(data.get("jenis_pengujian") or ""),
        "bejana": _bejana_cerapan_ma_uttp(data),
        "alat": {
            key: str(rincian.get(key) or "").strip()
            for key in (
                "nama_alat", "merek", "model_tipe", "nomor_seri", "nomor_alat",
                "kapasitas", "diameter", "kelas",
            )
        },
    }


def _status_cerapan_ma_uttp(data, rincian):
    cerapan = rincian.get("data_cerapan") or {}
    if not cerapan:
        return "BELUM DIUJI"
    if cerapan.get("konteks_cerapan") != _konteks_cerapan_ma_uttp(data, rincian):
        return "PERLU DITINJAU"
    if cerapan.get("hasil_akhir") in ("SAH", "BATAL"):
        hasil = hitung_cerapan_meter_air_uttp(
            cerapan.get("hasil_pengujian") or [], _bejana_cerapan_ma_uttp(data)["sb"]
        )
        return hasil["hasil_akhir"]
    return "BELUM LENGKAP"


def _label_unit_ma_uttp(index, rincian, tampilkan_nomor_alat=False):
    label = (
        f"{index + 1}. Meter Air - {rincian.get('merek', '-')}"
        f" - {rincian.get('nomor_seri', '-')}"
    )
    if tampilkan_nomor_alat and rincian.get("nomor_alat"):
        label += f" | No. Alat: {rincian['nomor_alat']}"
    return label


def render_input_cerapan_meter_air_uttp(index, rincian, data, preset):
    cerapan_lama = rincian.get("data_cerapan") or {}
    saved_tests = cerapan_lama.get("hasil_pengujian") or []
    raw = [{}, {}, {}]
    widths = [2.8, 0.85, 1.35, 1.35, 1.35]
    prefix = f"uttp_ma_cerapan_unit_{index}_"

    header = st.columns(widths)
    for col, label in zip(header, ("URAIAN", "SATUAN", "UJI 1", "UJI 2", "UJI 3")):
        col.markdown(f"**{label}**")

    def input_row(label, satuan, field, defaults, step=0.01, fmt="%.3f", min_value=None):
        row = st.columns(widths)
        row[0].write(label)
        row[1].write(satuan)
        for i in range(3):
            item = saved_tests[i] if i < len(saved_tests) else {}
            default = _angka_cerapan_ma(item.get(field, defaults[i]))
            if min_value is not None and default is not None and default < min_value:
                default = None
            with row[i + 2]:
                raw[i][field] = st.number_input(
                    f"{label} Uji {i + 1}",
                    value=default,
                    min_value=min_value,
                    step=step,
                    format=fmt,
                    key=f"{prefix}{field}_{i}",
                    label_visibility="collapsed",
                    placeholder="Isi",
                )

    def output_row(label, satuan, values, decimals=3):
        row = st.columns(widths)
        row[0].write(label)
        row[1].write(satuan)
        for i, number in enumerate(values):
            row[i + 2].write("—" if number is None else f"{number:.{decimals}f}")

    input_row("Kecepatan Alir", "L/h", "kecepatan_alir", [None]*3, 1.0, "%.1f", 0.0)
    st.markdown("**Bejana Ukur**")
    input_row("1. Pembacaan Akhir (Vb2)", "L", "vb2", [None]*3, min_value=0.0)
    output_row("2. Pembacaan Awal (Vb1)", "L", [0.0]*3)
    output_row("3. Volume Vb = Vb2 - Vb1", "L", [r["vb2"] for r in raw])

    st.markdown("**Meter Air**")
    input_row("4. Pembacaan Akhir", "L", "pembacaan_akhir_meter", [None]*3, min_value=0.0)
    sb = float(preset["sb"])
    vm2 = [r["pembacaan_akhir_meter"] - sb if r["pembacaan_akhir_meter"] is not None else None for r in raw]
    output_row("5. Vm2 = Pembacaan Akhir - SB", "L", vm2)
    input_row("6. Pembacaan Awal (Vm1)", "L", "vm1", [None]*3, min_value=0.0)
    vm = [vm2[i] - raw[i]["vm1"] if vm2[i] is not None and raw[i]["vm1"] is not None else None for i in range(3)]
    output_row("7. Volume Vm = Vm2 - Vm1", "L", vm)
    input_row("8. Suhu (Tm)", "°C", "suhu", [25.0]*3, 0.1, "%.1f")
    input_row("9. Tekanan (Pm)", "kPa (kg/cm²)", "tekanan", [2.0]*3, 0.01, "%.2f", 0.0)

    kesalahan = [
        (vm[i] - raw[i]["vb2"]) / raw[i]["vb2"] * 100
        if vm[i] is not None and raw[i]["vb2"] is not None and raw[i]["vb2"] > 0
        else None
        for i in range(3)
    ]
    output_row("10. Kesalahan Meter Air", "%", kesalahan)
    input_row("11. BKD", "%", "bkd", DEFAULT_BKD_METER_AIR_UTTP, 0.1, "%.2f", 0.0)
    input_row("12. Ketidaktetapan", "%", "ketidaktetapan", [0.0]*3)
    if _angka_cerapan_ma(rincian.get("diameter")) == 15:
        input_row("13. Kepekaan (khusus DN = 15 mm)", "L/min", "kepekaan", [0.0]*3, min_value=0.0)
    else:
        output_row("13. Kepekaan (khusus DN = 15 mm)", "L/min", [None]*3)

    cerapan = hitung_cerapan_meter_air_uttp(raw, sb)
    cerapan["konteks_cerapan"] = _konteks_cerapan_ma_uttp(data, rincian)
    cerapan["jenis_cairan"] = "Air"
    cerapan["bejana_volume_nominal"] = preset["volume_nominal"]
    row = st.columns(widths)
    row[0].markdown("**Hasil Pengujian**")
    for i, item in enumerate(cerapan["hasil_pengujian"]):
        row[i + 2].write(item["hasil"])
    status = cerapan["hasil_akhir"]
    if status == "SAH":
        st.success("Keterangan: SAH")
    elif status == "BATAL":
        st.error("Keterangan: BATAL")
    else:
        st.info("Keterangan: BELUM LENGKAP. Isi kecepatan alir, volume BUS, pembacaan awal dan akhir meter, suhu, tekanan, serta BKD untuk ketiga pengujian.")
    return cerapan


def render_halaman_cerapan_meter_air_uttp(data):
    rincian = list(data.get("daftar_rincian_uttp") or [])
    if not rincian:
        st.info("Simpan daftar rincian Meter Air terlebih dahulu.")
        return

    try:
        preset = _bejana_cerapan_ma_uttp(data)
    except ValueError as exc:
        st.error(str(exc))
        return

    st.subheader("Parameter Pengujian")
    kiri, kanan = st.columns(2)
    with kiri:
        st.write(f"Lokasi pengujian: {data.get('lokasi_pengujian', '-')}")
        st.write("Jenis cairan: Air")
    with kanan:
        st.write(f"Bejana Ukur Standar {preset['volume_nominal']}")
        st.caption(f"{preset['merek']} | {preset['tipe_no_seri']} | SB: {preset['sb']} L")

    tampilkan_nomor = bool(data.get("tampilkan_nomor_alat"))
    labels = {
        i: _label_unit_ma_uttp(i, item, tampilkan_nomor)
        for i, item in enumerate(rincian)
    }
    st.markdown("---")
    selected = st.multiselect(
        "Pilih alat yang dicerapkan (sample)",
        list(labels),
        default=[i for i, item in enumerate(rincian) if item.get("data_cerapan")],
        format_func=lambda i: labels[i],
        key="uttp_ma_cerapan_pilih_sampel",
    )
    if not selected:
        st.info("Pilih satu atau lebih Meter Air untuk mengisi cerapan.")
        return

    hasil_baru = {}
    for i in selected:
        item = rincian[i]
        st.markdown("---")
        st.subheader(f"Alat {i + 1}: Meter Air")
        st.caption(
            f"Merek: {item.get('merek', '-')} | "
            f"Model: {item.get('model_tipe', '-')} | "
            f"No. Seri: {item.get('nomor_seri', '-')} | "
            f"Kapasitas: {item.get('kapasitas', '-')} m³/h | "
            f"Diameter: {item.get('diameter', '-')} mm | Kelas: {item.get('kelas', '-')}"
            + (f" | No. Alat: {item['nomor_alat']}"
               if tampilkan_nomor and item.get("nomor_alat") else "")
        )
        if _status_cerapan_ma_uttp(data, item) == "PERLU DITINJAU":
            st.warning("Identitas alat, jenis/tanggal pengujian atau BUS berubah. Tinjau pembacaan yang tersimpan dan simpan ulang cerapan.")
        hasil_baru[i] = render_input_cerapan_meter_air_uttp(i, item, data, preset)

    if st.button("💾 Simpan Data Cerapan", type="primary", use_container_width=True, key="uttp_ma_cerapan_simpan"):
        # Hanya unit yang dipilih diperbarui. Cerapan unit lain dipertahankan.
        from uuid import uuid4
        for i, isi in hasil_baru.items():
            rincian[i]["sample_cerapan"] = True
            isi["id_cerapan_uttp"] = uuid4().hex
            rincian[i]["data_cerapan"] = isi
        data["daftar_rincian_uttp"] = rincian
        st.session_state.uttp_saved_data = data
        st.session_state["uttp_ma_pdf_files"] = {}
        st.session_state.pop("uttp_ma_draf_skhp", None)
        st.session_state.pop("uttp_ma_pilih_pdf_cerapan", None)
        _tandai_perubahan_meter_air_uttp()
        belum = sum(isi["hasil_akhir"] == "BELUM LENGKAP" for isi in hasil_baru.values())
        if belum:
            st.warning(f"Cerapan {len(hasil_baru)} unit disimpan di sesi. {belum} unit masih belum lengkap.")
        else:
            st.success("Data cerapan tersimpan. Buka Preview & Generate Data untuk membuat PDF.")


def berlaku_sampai_meter_air_uttp(tanggal_pengujian):
    tanggal = parse_tanggal_uttp(tanggal_pengujian)
    try:
        return tanggal.replace(year=tanggal.year + 5).isoformat()
    except ValueError:
        return tanggal.replace(year=tanggal.year + 5, month=2, day=28).isoformat()


def rakit_data_cerapan_meter_air_uttp(data, rincian):
    status = _status_cerapan_ma_uttp(data, rincian)
    if status not in ("SAH", "BATAL"):
        raise ValueError("Cerapan belum lengkap atau perlu ditinjau ulang.")
    preset = _bejana_cerapan_ma_uttp(data)
    cerapan = hitung_cerapan_meter_air_uttp(rincian["data_cerapan"]["hasil_pengujian"], preset["sb"])
    tipe, _, nomor_seri_bus = preset["tipe_no_seri"].partition("/")
    return {
        **data,
        **{k: rincian.get(k, "") for k in (
            "nama_alat", "merek", "model_tipe", "nomor_seri", "nomor_alat",
            "kapasitas", "diameter", "kelas",
        )},
        **cerapan,
        # Penanda untuk opsi tambahan pada generator Meter Air bersama.
        "asal_modul": "uttp",
        "jenis_cairan": "Air",
        "masa_berlaku": berlaku_sampai_meter_air_uttp(data["tanggal_pengujian"]),
        "bejana_merek": preset["merek"],
        "bejana_tipe": tipe.strip(),
        "bejana_nomor_seri": nomor_seri_bus.strip(),
        "bejana_tipe_no_seri": preset["tipe_no_seri"],
        "bejana_volume_nominal": preset["volume_nominal"],
        "bejana_koefisien_muai": preset["koefisien_muai"],
        "bejana_sb": preset["sb"],
        "bejana_waktu_tetesan": preset["waktu_tetesan"],
        "nama_penera": data.get("penera_1", ""),
    }


def render_generate_cerapan_meter_air_uttp(data):
    st.subheader("📝 Cerapan Meter Air")
    rincian = list(data.get("daftar_rincian_uttp") or [])
    if not rincian:
        st.info("Belum ada daftar unit.")
        return
    try:
        statuses = {i: _status_cerapan_ma_uttp(data, item) for i, item in enumerate(rincian)}
    except ValueError as exc:
        st.error(str(exc))
        return
    labels = {
        i: _label_unit_ma_uttp(i, item, data.get("tampilkan_nomor_alat", False))
        for i, item in enumerate(rincian)
    }
    siap = [i for i in labels if statuses[i] in ("SAH", "BATAL")]
    if not siap:
        st.info("Isi dan simpan tiga pengujian unit sampel di menu Cerapan sebelum membuat PDF.")
        return

    pilihan = st.multiselect(
        "Pilih alat yang akan dicetak",
        options=siap, default=siap, format_func=lambda i: labels[i],
        key="uttp_ma_pilih_pdf_cerapan",
    )
    if st.button("🖨️ Buat Cerapan", type="primary", use_container_width=True,
                 disabled=not pilihan, key="uttp_ma_buat_cerapan"):
        # Gunakan generator bersama yang juga dipakai modul Meter Air.
        try:
            from modules.meter_air.cerapan_meter_air_generator import generate_cerapan_meter_air_pdf
            from tempfile import TemporaryDirectory
        except ImportError as exc:
            st.error(f"Generator cerapan Meter Air tidak dapat dimuat: {exc}. Periksa modules/meter_air/cerapan_meter_air_generator.py.")
            return
        files = dict(st.session_state.get("uttp_ma_pdf_files") or {})
        with TemporaryDirectory(prefix="uttp_cerapan_ma_") as folder:
            for i in pilihan:
                files.pop(i, None)
                try:
                    payload = rakit_data_cerapan_meter_air_uttp(data, rincian[i])
                    nama_dasar = Path(format_nama_file_uttp(data, "CERAPAN_METER_AIR")).stem
                    order = bersihkan_nama_file_uttp(data.get("nomor_order")) or "ORDER"
                    filename = f"{nama_dasar}_{order}_Alat{i + 1}.pdf"
                    path = Path(folder) / filename
                    generate_cerapan_meter_air_pdf(payload, str(path))
                    files[i] = {"filename": filename, "pdf": path.read_bytes()}
                except Exception as exc:
                    st.error(f"Gagal membuat cerapan unit {i + 1}: {exc}")
        st.session_state["uttp_ma_pdf_files"] = files
        if any(i in files for i in pilihan):
            st.success("Cerapan yang berhasil dibuat dapat diunduh di bawah.")

    files = st.session_state.get("uttp_ma_pdf_files") or {}
    for i in pilihan:
        item = files.get(i)
        if item and statuses[i] in ("SAH", "BATAL"):
            st.download_button(
                f"⬇️ Download Cerapan {i + 1}",
                data=item["pdf"], file_name=item["filename"], mime="application/pdf",
                use_container_width=True, key=f"uttp_ma_download_cerapan_{i}",
            )



def render_form_peminjaman_meter_air_uttp(data):
    """Form pinjam standar dan CTT, independen dari penerbitan SKHP."""
    import json
    from tempfile import TemporaryDirectory

    st.markdown("---")
    st.subheader("📄 Formulir Peminjaman")
    try:
        preset = _bejana_cerapan_ma_uttp(data)
    except ValueError as exc:
        st.error(str(exc))
        return

    # Teruskan data ke format generator yang sudah dipakai modul lain.
    # Nama alat ditulis BUS agar muat pada kolom jenis alat standar.
    # Pisahkan jenis (Basah) dari nomor seri, tanpa membuang nomor/tahun.
    nomor_seri_bus = str(preset.get("tipe_no_seri") or "").strip()
    if nomor_seri_bus.lower().startswith("basah /"):
        nomor_seri_bus = nomor_seri_bus.split("/", 1)[1].strip()
    daftar_alat = [{
        "jenis_alat": f"BUS {preset['volume_nominal']}",
        "nomor_seri": nomor_seri_bus,
        "jumlah": "1 Buah",
        "jumlah_angka": 1,
        "lama_peminjaman": "1 Hari",
    }]
    payload = {
        **data,
        "nama_penera": str(data.get("penera_1") or "").strip(),
        "nip_penera": str(data.get("nip_penera_1") or "").strip(),
        "golongan_penera": str(data.get("golongan_penera_1") or "").strip(),
        "keterangan": str(data.get("jenis_pengujian") or "Tera Ulang").strip(),
        "daftar_alat_standar_peminjaman": daftar_alat,
    }

    # Simpan bytes dalam sesi agar kedua tombol unduh tetap tersedia pada
    # rerun, dan tidak memakai file kegiatan lain yang kebetulan bernama sama.
    key_files = "uttp_ma_form_peminjaman_files_v2"
    signature = json.dumps({
        k: payload.get(k) for k in (
            "pemilik", "alamat", "nama_alat", "nomor_order", "nomor_sertifikat",
            "tanggal_pengujian", "lokasi", "lokasi_pengujian", "nama_penera",
            "nip_penera", "golongan_penera", "keterangan",
            "daftar_alat_standar_peminjaman", "penanggung_jawab_standar_nama",
            "penanggung_jawab_standar_nip", "penanggung_jawab_ctt_nama",
            "penanggung_jawab_ctt_nip",
        )
    }, sort_keys=True, ensure_ascii=False, default=str)
    saved = st.session_state.get(key_files) or {}
    files = dict(saved.get("files") or {}) if saved.get("signature") == signature else {}
    st.session_state[key_files] = {"signature": signature, "files": files}
    col_standar, col_ctt = st.columns(2)

    for kolom, jenis, judul, dokumen in (
        (col_standar, "standar", "⚖️ Generate Form Peminjaman Alat Standar", "FORM_PEMINJAMAN_ALAT_STANDAR"),
        (col_ctt, "ctt", "🔏 Generate Form Peminjaman CTT", "FORM_PEMINJAMAN_CTT"),
    ):
        with kolom:
            if st.button(judul, key=f"uttp_ma_generate_form_{jenis}", use_container_width=True):
                files.pop(jenis, None)
                try:
                    nama = Path(format_nama_file_uttp(data, dokumen)).stem
                    order = bersihkan_nama_file_uttp(data.get("nomor_order")) or "ORDER"
                    filename = f"{nama}_Meter_Air_{order}.pdf"
                    with TemporaryDirectory(prefix="uttp_ma_form_") as folder:
                        path = Path(folder) / filename
                        if jenis == "standar":
                            from modules.meter_air.form_peminjaman_standar_meter_air_generator import (
                                generate_form_peminjaman_standar_meter_air_pdf,
                            )
                            generate_form_peminjaman_standar_meter_air_pdf(
                                payload, str(path), nomor_surat_perintah="", daftar_alat=daftar_alat
                            )
                        else:
                            # Gunakan CTT Meter Air mandiri yang sudah ada.
                            from modules.meter_air.form_peminjaman_ctt_meter_air_generator import (
                                generate_form_peminjaman_ctt_meter_air_pdf,
                            )
                            generate_form_peminjaman_ctt_meter_air_pdf(payload, str(path))
                        pdf = path.read_bytes()
                        if not pdf.startswith(b"%PDF") or not pdf.rstrip().endswith(b"%%EOF"):
                            raise RuntimeError("Generator tidak menghasilkan PDF yang lengkap.")
                    files[jenis] = {"filename": filename, "pdf": pdf}
                    st.success("Form peminjaman berhasil dibuat.")
                except Exception as exc:
                    st.error(f"Gagal membuat form peminjaman {jenis}: {exc}")

            item = files.get(jenis)
            if item:
                label = "⬇️ Download Form Alat Standar" if jenis == "standar" else "⬇️ Download Form CTT"
                st.download_button(label, data=item["pdf"], file_name=item["filename"],
                    mime="application/pdf", use_container_width=True, key=f"uttp_ma_download_form_{jenis}")
            else:
                st.caption("Form belum dibuat.")

    st.session_state[key_files] = {"signature": signature, "files": files}


def _validasi_simpan_meter_air_uttp(data):
    """Validasi sebelum satu pun operasi tulis Supabase dilakukan."""
    import json

    rincian = data.get("daftar_rincian_uttp") or []
    if data.get("nama_alat") != "Meter Air" or data.get("jenis_layanan") != "UTTP Umum":
        raise ValueError("Meter Air hanya untuk jenis layanan UTTP Umum.")
    if not isinstance(rincian, list) or not rincian or any(
        not isinstance(item, dict) or item.get("nama_alat") != "Meter Air"
        for item in rincian
    ):
        raise ValueError("Daftar rincian harus berisi Meter Air saja.")
    if int(data.get("jumlah_alat") or 0) != len(rincian):
        raise ValueError("Jumlah alat tidak sesuai dengan daftar rincian.")
    if any(item.get("_uttp_id") is not None for item in rincian) and not data.get("_ma_sumber_pengujian_id"):
        raise ValueError("Master alat lama harus berasal dari Riwayat UTTP.")
    errors = validasi_data_uttp(
        data.get("pemilik") or "", data.get("alamat") or "", rincian,
        data.get("alat_standar") or [], data.get("penera_1") or "",
        int(data.get("jumlah_penera") or 1), data.get("penera_2") or "",
    )
    if errors:
        raise ValueError("; ".join(errors))
    preset = _bejana_cerapan_ma_uttp(data)
    if data.get("alat_standar") != [f"Bejana Ukur Standar {preset['volume_nominal']}"]:
        raise ValueError("Pilihan BUS tidak sesuai dengan standar pengujian.")
    if data.get("jenis_pengujian") not in ("Tera", "Tera Ulang"):
        raise ValueError("Jenis pengujian belum valid.")
    if not _uttp_nomor_order_siap_pakai(str(data.get("nomor_order") or "").strip()):
        raise ValueError("Nomor order belum valid. Isi nomor yang sebenarnya, bukan 0000.")
    nomor = str(data.get("nomor_sertifikat") or "").strip()
    if not nomor or nomor.startswith("500.2.3.15/0000/"):
        raise ValueError("Nomor sertifikat belum valid. Isi nomor yang sebenarnya, bukan 0000.")
    for key in ("tanggal_pengujian", "tanggal_sertifikat"):
        try:
            date.fromisoformat(str(data.get(key) or ""))
        except ValueError as exc:
            raise ValueError(f"{key.replace('_', ' ').capitalize()} belum valid.") from exc

    sampel = [(i, _status_cerapan_ma_uttp(data, item))
              for i, item in enumerate(rincian)
              if item.get("data_cerapan") or item.get("sample_cerapan")]
    if not sampel:
        raise ValueError("Simpan cerapan minimal satu unit sampel terlebih dahulu.")
    bermasalah = [(i, hasil) for i, hasil in sampel if hasil != "SAH"]
    if bermasalah:
        raise ValueError("Periksa cerapan: " + "; ".join(
            f"Unit {i + 1}: {hasil}" for i, hasil in bermasalah
        ))
    # Cegah payload NaN / Infinity atau tipe yang bukan JSON sebelum menulis.
    json.dumps(data, allow_nan=False, ensure_ascii=False)
    return len(sampel)


def _data_meter_air_uttp_dari_riwayat(pengujian):
    """Bangun form/sertifikat dari snapshot pengujian, bukan master terkini."""
    import copy
    detail = pengujian.get("data_pengujian") or {}
    if detail.get("subjenis_uttp_umum") != "Meter Air" or pengujian.get("id") is None:
        raise ValueError("Riwayat bukan pengujian Meter Air UTTP Umum.")
    if str(detail.get("status_skhp_uttp_meter_air", "")).startswith("DIPROSES"):
        raise ValueError("Pengujian sedang diproses atau perlu diperiksa di Supabase.")
    rincian = copy.deepcopy(detail.get("daftar_rincian_uttp") or [])
    if not rincian or len(rincian) != int(detail.get("_jumlah_alat_header_ma") or detail.get("jumlah_alat") or 0):
        raise ValueError("Daftar alat pada riwayat belum lengkap.")
    volume = detail.get("bejana_volume_nominal")
    if volume not in BEJANA_PRESET_UTTP:
        raise ValueError("Pilihan BUS pada riwayat tidak valid.")
    penera2 = str(pengujian.get("penera_2") or "").strip()
    data = {
        "_edit_pengujian_id": pengujian["id"],
        "_ma_sumber_pengujian_id": pengujian["id"],
        "_ma_revision": detail.get("revision_meter_air_uttp"),
        "nama_alat": "Meter Air", "jenis_layanan": "UTTP Umum",
        "pemilik": detail.get("pemilik") or "", "alamat": detail.get("alamat") or "",
        "jumlah_alat": len(rincian),
        "daftar_alat_uttp": [{"nama_alat": "Meter Air", "jumlah": len(rincian), "keterangan": "Terlampir"}],
        "daftar_rincian_uttp": rincian,
        "tampilkan_nomor_alat": bool(detail.get("tampilkan_nomor_alat")),
        "bejana_volume_nominal": volume,
        "bejana_preset": copy.deepcopy(detail.get("bejana_preset") or BEJANA_PRESET_UTTP[volume]),
        "alat_standar": copy.deepcopy(detail.get("alat_standar") or [f"Bejana Ukur Standar {volume}"]),
        "daftar_alat_standar_peminjaman": copy.deepcopy(detail.get("daftar_alat_standar_peminjaman") or []),
        "lokasi_pengujian": detail.get("lokasi_pengujian") or "Perusahaan",
        "lokasi": detail.get("lokasi") or "",
        "metode": detail.get("metode") or "",
        "jenis_pengujian": pengujian.get("jenis_pengujian") or "Tera Ulang",
        "tanggal_pengujian": pengujian.get("tanggal_pengujian"),
        "tanggal_sertifikat": pengujian.get("tanggal_sertifikat"),
        "nomor_order": pengujian.get("nomor_order") or "",
        "nomor_sertifikat": pengujian.get("nomor_sertifikat") or "",
        "jumlah_penera": 2 if penera2 else 1,
        "penera_1": pengujian.get("penera_1") or "", "penera_2": penera2,
        "nip_penera_1": detail.get("nip_penera_1") or "", "nip_penera_2": detail.get("nip_penera_2") or "",
        "golongan_penera_1": detail.get("golongan_penera_1") or "", "golongan_penera_2": detail.get("golongan_penera_2") or "",
    }
    if detail.get("standar_telusuran"):
        data["standar_telusuran"] = detail["standar_telusuran"]
    for unit in rincian:
        unit["tanpa_daya_baca"] = True
        unit["daya_baca"] = ""
        unit["satuan"] = "m³/h"
        cerapan = unit.get("data_cerapan") or {}
        konteks = cerapan.get("konteks_cerapan")
        if isinstance(konteks, dict) and "jenis_pengujian" not in konteks:
            # Kompatibilitas data Tahap 4: tambahkan jenis pengujian hanya
            # jika semua bagian konteks lama cocok dengan snapshot aslinya.
            expected = _konteks_cerapan_ma_uttp(data, unit)
            expected.pop("jenis_pengujian", None)
            if konteks == expected:
                cerapan["konteks_cerapan"] = dict(konteks, jenis_pengujian=data["jenis_pengujian"])
    return data


def _muat_form_meter_air_uttp(pengujian, *, baru=False):
    data = _data_meter_air_uttp_dari_riwayat(pengujian)
    if baru:
        tanggal = date.today()
        data.update({
            "_edit_pengujian_id": None, "_ma_revision": None,
            "tanggal_pengujian": tanggal.isoformat(),
            "tanggal_sertifikat": tanggal.isoformat(),
            "nomor_order": generate_nomor_order(tanggal),
            "nomor_sertifikat": generate_nomor_sertifikat(tanggal),
            "jenis_pengujian": "Tera Ulang",
            "bejana_preset": dict(BEJANA_PRESET_UTTP[data["bejana_volume_nominal"]]),
        })
        for unit in data["daftar_rincian_uttp"]:
            # Pertahankan master ID, kosongkan hasil pengujian dan cerapan lama.
            unit.pop("cerapan", None)
            unit["data_cerapan"] = {}
            unit["sample_cerapan"] = False
            unit["hasil_cerapan"] = "BELUM DIUJI"

    reset_form_uttp()
    st.session_state["uttp_saved_data"] = data
    if not baru:
        st.session_state["uttp_edit_pengujian_id"] = pengujian["id"]
    st.session_state["uttp_sudah_disimpan_db"] = False
    st.session_state["uttp_generated_files"] = {}
    st.session_state["uttp_last_pengujian_id"] = None
    st.session_state["uttp_jenis_layanan"] = "UTTP Umum"
    kembali_ke_input_uttp()


def _buat_pdf_skhp_meter_air_uttp(data):
    """Render PDF ke memori. Pemanggil hanya menampilkan setelah DB terverifikasi."""
    from tempfile import TemporaryDirectory
    payload = dict(data)
    payload.pop("_draft_uttp_meter_air", None)
    nama = format_nama_file_uttp(data, "SKHP_METER_AIR")
    nomor = bersihkan_nama_file_uttp(data.get("nomor_sertifikat"))
    filename = f"{Path(nama).stem}_{nomor}.pdf"
    with TemporaryDirectory(prefix="uttp_skhp_ma_") as folder:
        path = Path(folder) / filename
        generate_sertifikat_uttp_pdf(payload, str(path))
        pdf = path.read_bytes()
    if not pdf.startswith(b"%PDF") or not pdf.rstrip().endswith(b"%%EOF"):
        raise RuntimeError("Generator tidak menghasilkan PDF yang lengkap.")
    return {"filename": filename, "pdf": pdf}


def render_unduh_skhp_riwayat_meter_air_uttp(pengujian):
    detail = pengujian.get("data_pengujian") or {}
    if (detail.get("status_skhp_uttp_meter_air") != "TERBIT"
            or pengujian.get("hasil") != "SAH"
            or not detail.get("hasil_kegiatan_dikonfirmasi")):
        return
    signature = (pengujian.get("id"), detail.get("revision_meter_air_uttp"), pengujian.get("nomor_sertifikat"))
    key = "uttp_ma_pdf_riwayat"
    cached = st.session_state.get(key) or {}
    if cached.get("signature") != signature:
        st.session_state.pop(key, None)
    if st.button("📄 Buat Ulang PDF SKHP", key=f"uttp_ma_buat_ulang_{pengujian['id']}",
                 use_container_width=True):
        st.session_state.pop(key, None)
        try:
            data = _data_meter_air_uttp_dari_riwayat(pengujian)
            _validasi_simpan_meter_air_uttp(data)
            if pengujian.get("berlaku_sampai") != berlaku_sampai_meter_air_uttp(data["tanggal_pengujian"]):
                raise ValueError("Masa berlaku pada riwayat tidak cocok, periksa data dahulu.")
            st.session_state[key] = {**_buat_pdf_skhp_meter_air_uttp(data), "signature": signature}
        except Exception as exc:
            st.error(f"Gagal membuat ulang SKHP: {exc}")
    cached = st.session_state.get(key) or {}
    if cached.get("signature") == signature:
        st.download_button("⬇️ Download Sertifikat", data=cached["pdf"],
                           file_name=cached["filename"], mime="application/pdf",
                           key=f"uttp_ma_unduh_ulang_{pengujian['id']}", use_container_width=True)


def _tandai_perubahan_meter_air_uttp():
    """Data berubah di sesi; tidak ada operasi tulis Supabase di sini."""
    st.session_state["uttp_sudah_disimpan_db"] = False
    st.session_state["uttp_last_pengujian_id"] = None
    st.session_state.pop("uttp_ma_skhp_resmi", None)
    # ID edit, sumber, revision dan ID master jangan direset di sini.


def _catat_hasil_simpan_meter_air_uttp(data, hasil, pdf):
    """Setelah INSERT/UPDATE sukses, jadikan pengujian ini target edit berikutnya."""
    header = hasil["pengujian"][0]
    pengujian_id = _id_ma_uttp(header["id"], "ID pengujian tersimpan")
    if pengujian_id is None:
        raise RuntimeError("ID pengujian dari Supabase belum tersedia.")

    # Jika respons sudah berhasil tetapi data sesi tidak dapat disinkronkan,
    # jangan sampai percobaan berikutnya INSERT pengujian baru.
    st.session_state["uttp_ma_pengujian_tersimpan"] = pengujian_id
    detail = header.get("data_pengujian") or {}
    revision = detail.get("revision_meter_air_uttp")
    relasi = sorted(hasil["pengujian_uttp"], key=lambda item: int(item["urutan"]))
    rincian = data["daftar_rincian_uttp"]
    if (not revision or detail.get("status_skhp_uttp_meter_air") != "TERBIT"
            or len(relasi) != len(rincian)
            or [r["urutan"] for r in relasi] != list(range(1, len(rincian) + 1))):
        raise RuntimeError("Data telah dikirim ke Supabase tetapi hasilnya belum dapat disinkronkan. Buka Riwayat UTTP.")
    ids = [_id_ma_uttp(r["uttp_id"], "ID master tersimpan") for r in relasi]
    if None in ids or len(set(ids)) != len(ids):
        raise RuntimeError("ID master alat belum konsisten. Buka Riwayat UTTP.")

    # Pertahankan input dan cerapan, sambil menyimpan identitas database
    # dari hasil yang benar-benar terverifikasi (termasuk master baru).
    data_baru = dict(data,
        _edit_pengujian_id=pengujian_id,
        _ma_sumber_pengujian_id=pengujian_id,
        _ma_revision=revision,
        daftar_rincian_uttp=[dict(item, _uttp_id=uid) for item, uid in zip(rincian, ids)],
    )
    st.session_state["uttp_saved_data"] = data_baru
    st.session_state["uttp_edit_pengujian_id"] = pengujian_id
    st.session_state["uttp_last_pengujian_id"] = pengujian_id
    st.session_state["uttp_sudah_disimpan_db"] = True
    st.session_state["uttp_ma_skhp_resmi"] = dict(pdf, pengujian_id=pengujian_id)
    st.session_state.pop("uttp_cache_data_perusahaan", None)
    st.session_state.pop("uttp_cache_data_perusahaan_waktu", None)
    return pengujian_id


def render_simpan_meter_air_uttp(data):
    st.markdown("---")
    key = "uttp_ma_skhp_resmi"
    tersimpan = st.session_state.get("uttp_ma_pengujian_tersimpan")
    sudah_disimpan = bool(st.session_state.get("uttp_sudah_disimpan_db")) and tersimpan is not None

    if sudah_disimpan:
        # Cegah klik Generate berulang untuk data yang belum diedit.
        # Menu input dan cerapan tetap dapat dibuka.
        st.button("✅ Sudah Disimpan ke Database", type="primary",
                  use_container_width=True, disabled=True, key="uttp_ma_simpan_db")
    else:
        try:
            _validasi_simpan_meter_air_uttp(data)
        except (TypeError, ValueError) as exc:
            st.info(str(exc))
            return

        # Klik Generate Sertifikat adalah satu-satunya pemicu penyimpanan
        # pengujian resmi ke Supabase.
        if st.button("🎫 Generate Sertifikat", type="primary", use_container_width=True,
                     key="uttp_ma_simpan_db"):
            st.session_state.pop(key, None)
            try:
                with st.spinner("Membuat sertifikat dan menyimpan data ke Supabase..."):
                    # Render privat dahulu; hanya tawarkan PDF resmi setelah
                    # penyimpanan terverifikasi.
                    pdf = _buat_pdf_skhp_meter_air_uttp(data)
                    hasil = simpan_pengujian_uttp_umum_ke_supabase(
                        data, konfirmasi_meter_air=True, terbitkan_meter_air=True
                    )
                    tersimpan = _catat_hasil_simpan_meter_air_uttp(data, hasil, pdf)
                sudah_disimpan = True
                if hasil.get("mode") == "edit":
                    st.success("✅ Pengujian berhasil diperbarui dan sertifikat berhasil dibuat!")
                else:
                    st.success("✅ Pengujian berhasil disimpan ke Supabase dan sertifikat berhasil dibuat!")
                st.balloons()
            except Exception as exc:
                st.error(f"Generate SKHP Meter Air gagal: {exc}")
                st.warning("Periksa Riwayat UTTP dan Supabase, khususnya jika koneksi terputus. "
                           "Jangan memakai nomor sertifikat baru untuk mengulang penyimpanan yang statusnya belum jelas.")

    if sudah_disimpan:
        cached = st.session_state.get(key) or {}
        if cached.get("pengujian_id") == tersimpan:
            st.download_button("⬇️ Download Sertifikat", data=cached["pdf"],
                file_name=cached["filename"], mime="application/pdf",
                use_container_width=True, key="uttp_ma_download_skhp_resmi")
        else:
            st.info("Buka Riwayat UTTP untuk membuat ulang PDF sertifikat yang telah tersimpan.")
        st.markdown("---")
        st.button("➕ Buat Pengujian Baru", use_container_width=True,
                  key="uttp_ma_mulai_baru", on_click=reset_form_uttp)


def render_generate_draf_sertifikat_meter_air_uttp(data):
    """Pratinjau format SKHP Meter Air; tidak menyimpan ke Supabase."""
    from tempfile import TemporaryDirectory
    import json

    st.markdown("---")
    st.subheader("🎫 Draf Sertifikat Meter Air")
    rincian = data.get("daftar_rincian_uttp") or []
    key_pdf = "uttp_ma_draf_skhp"

    # Pastikan PDF lama tidak ditawarkan setelah data berubah.
    signature = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    cached = st.session_state.get(key_pdf) or {}
    if cached.get("signature") != signature:
        st.session_state.pop(key_pdf, None)

    # Draf memperlihatkan semua unit, tetapi hasil cerapan hanya milik
    # unit sampel yang benar-benar dicerap dan disimpan.
    try:
        sampel = [
            (i, _status_cerapan_ma_uttp(data, item))
            for i, item in enumerate(rincian)
            if item.get("data_cerapan") or item.get("sample_cerapan")
        ]
    except ValueError as exc:
        st.session_state.pop(key_pdf, None)
        st.error(str(exc))
        return

    if not rincian or not sampel:
        st.session_state.pop(key_pdf, None)
        st.info("Simpan cerapan minimal satu unit sampel sebelum membuat draf.")
        return

    bermasalah = [(i, hasil) for i, hasil in sampel if hasil != "SAH"]
    if bermasalah:
        st.session_state.pop(key_pdf, None)
        pesan = "; ".join(f"Unit {i + 1}: {hasil}" for i, hasil in bermasalah)
        st.warning(f"Draf SKHP belum dapat dibuat. Tinjau cerapan sampel: {pesan}.")
        return

    st.caption(
        f"{len(rincian)} unit pada lampiran | {len(sampel)} unit sampel dengan hasil SAH. "
        "Draf untuk pemeriksaan format, bukan penerbitan SKHP resmi."
    )

    if st.button(
        "🎫 Buat Draf Sertifikat",
        type="primary",
        use_container_width=True,
        key="uttp_ma_buat_draf_skhp",
    ):
        st.session_state.pop(key_pdf, None)
        try:
            payload = dict(data, _draft_uttp_meter_air=True)
            filename = "DRAF_" + format_nama_file_uttp(data, "SKHP_METER_AIR")
            with TemporaryDirectory(prefix="uttp_draf_ma_") as folder:
                path = Path(folder) / filename
                generate_sertifikat_uttp_pdf(payload, str(path))
                st.session_state[key_pdf] = {
                    "signature": signature,
                    "filename": filename,
                    "pdf": path.read_bytes(),
                }
            st.success("Draf sertifikat berhasil dibuat.")
        except Exception as exc:
            st.error(f"Gagal membuat draf sertifikat Meter Air: {exc}")

    cached = st.session_state.get(key_pdf)
    if cached and cached.get("signature") == signature:
        st.download_button(
            "⬇️ Download Draf Sertifikat",
            data=cached["pdf"],
            file_name=cached["filename"],
            mime="application/pdf",
            use_container_width=True,
            key="uttp_ma_download_draf_skhp",
        )


def render_rincian_meter_air_uttp(index, data_lama, tampilkan_nomor_alat):
    def field(label, name, contoh=""):
        return st.text_input(
            label,
            value=str(data_lama.get(name) or ""),
            placeholder=contoh,
            key=f"uttp_ma_rincian_{name}_{index}",
        )

    with st.container(border=True):
        st.markdown(f"### Rincian UTTP {index + 1}")
        kiri, kanan = st.columns(2)
        with kiri:
            st.text_input(
                "Nama Alat",
                value="Meter Air",
                disabled=True,
                key=f"uttp_ma_rincian_nama_alat_{index}",
            )
            merek = field("Merek", "merek")
            model = field("Model / Tipe", "model_tipe")
            seri = field("Nomor Seri", "nomor_seri")
            nomor_alat = (
                field("Nomor Alat / Nomor Pabrik", "nomor_alat")
                if tampilkan_nomor_alat else str(data_lama.get("nomor_alat") or "")
            )
        with kanan:
            kapasitas = field("Kapasitas (m³/h) — Q3", "kapasitas")
            diameter = field("Diameter (mm)", "diameter")
            st.caption('Acuan pengisian: 0,5" = 12,5 mm | 1" = 25 mm | 1,5" = 45 mm | 2" = 50 mm')
            opsi_kelas = ["I", "II"]
            kelas_lama = str(data_lama.get("kelas") or "").strip()
            key_kelas = f"uttp_ma_rincian_kelas_{index}"
            if st.session_state.get(key_kelas) not in opsi_kelas:
                st.session_state[key_kelas] = (
                    kelas_lama if kelas_lama in opsi_kelas else "II"
                )
            kelas = st.selectbox("Kelas", options=opsi_kelas, key=key_kelas)
            if kelas_lama and kelas_lama not in opsi_kelas:
                st.warning(f"Kelas sebelumnya: {kelas_lama}. Periksa pilihan kelas I atau II sebelum menyimpan.")
    return {
        "_uttp_id": data_lama.get("_uttp_id"),
        "no": index + 1,
        "nama_alat": "Meter Air",
        "merek": merek,
        "model_tipe": model,
        "nomor_seri": seri,
        "nomor_alat": nomor_alat,
        "kapasitas": kapasitas,
        "satuan": "m³/h",
        "diameter": diameter,
        "satuan_diameter": "mm",
        "kelas": kelas,
        "daya_baca": "",
        "tanpa_daya_baca": True,
        "nilai_n": None,
        "nama_pemilik": "",
        "alamat": "",
        "sample_cerapan": bool(data_lama.get("sample_cerapan")),
        "data_cerapan": data_lama.get("data_cerapan") or {},
    }


def run():
    init_uttp_state()

    st.title("📋 Aplikasi Automasi Sertifikat Tera UTTP")

    col_nav1, col_nav2 = st.columns(2)

    with col_nav1:
        if st.button(
            "← Kembali ke Home",
            use_container_width=True,
            key="uttp_nav_home",
        ):
            st.session_state.halaman = "home"
            st.rerun()

    with col_nav2:
        if st.button(
            "📋 Ke Pengujian UTTP",
            use_container_width=True,
            key="tb_nav_uttp"
        ):
            st.session_state.halaman_uttp = "home_uttp"
            st.rerun()

    st.markdown("---")

    with st.sidebar:
        mode = st.radio(
            "Menu",
            [
                "📝 Input Data Pengujian",
                "📐 Cerapan",
                "📄 Preview & Generate Data",
                "📚 Riwayat UTTP",
            ],
            key="uttp_mode",
        )

    if mode == "📝 Input Data Pengujian":
        st.header("Masukkan Data Pengujian UTTP")

        if st.session_state.get(
            "uttp_edit_pengujian_id"
        ):
            st.warning(
                "✏️ Anda sedang mengedit pengujian "
                "yang sudah tersimpan."
            )

        # =====================================================
        # IDENTITAS PEMILIK (LEBAR PENUH)
        # =====================================================
        with st.container():
            st.subheader("Identitas Pemilik")

            df_perusahaan = st.session_state.get(
                "uttp_data_perusahaan"
            )

            if (
                df_perusahaan is not None
                and not df_perusahaan.empty
            ):
                daftar_perusahaan = (
                    df_perusahaan["Nama Perusahaan"]
                    .dropna()
                    .astype(str)
                    .str.strip()
                    .tolist()
                )

                nama_tersimpan = str(
                    st.session_state.get(
                        "uttp_nama_perusahaan",
                        ""
                    )
                ).strip()

                if (
                    "uttp_perusahaan_select"
                    not in st.session_state
                ):
                    if nama_tersimpan in daftar_perusahaan:
                        st.session_state[
                            "uttp_perusahaan_select"
                        ] = nama_tersimpan
                    else:
                        st.session_state[
                            "uttp_perusahaan_select"
                        ] = ""

                        if nama_tersimpan:
                            st.session_state[
                                "uttp_manual_perusahaan"
                            ] = True

                st.selectbox(
                    "Cari & Pilih Nama Perusahaan",
                    options=[""] + daftar_perusahaan,
                    placeholder="Ketik atau pilih perusahaan...",
                    key="uttp_perusahaan_select",
                    on_change=update_perusahaan_terpilih_uttp,
                )

                st.text_area(
                    "Alamat",
                    height=90,
                    key="uttp_alamat_input",
                    help=(
                        "Alamat otomatis muncul setelah perusahaan "
                        "dipilih dan tetap dapat diedit."
                    ),
                )

                st.checkbox(
                    "Input manual nama perusahaan",
                    key="uttp_manual_perusahaan",
                )

                if st.session_state.uttp_manual_perusahaan:
                    st.text_input(
                        "Nama Pemilik / Perusahaan",
                        key="uttp_nama_perusahaan",
                    )

            else:
                st.info(
                    "Data perusahaan tidak ditemukan. "
                    "Silakan input manual."
                )

                st.text_input(
                    "Nama Pemilik / Perusahaan",
                    key="uttp_nama_perusahaan",
                )

                st.text_area(
                    "Alamat",
                    height=90,
                    key="uttp_alamat_input",
                )

        pemilik = str(
            st.session_state.get(
                "uttp_nama_perusahaan",
                ""
            )
        ).strip()

        alamat = str(
            st.session_state.get(
                "uttp_alamat_input",
                ""
            )
        ).strip()

        kecamatan_otomatis = (
            ambil_kecamatan_dari_alamat(
                alamat
            )
        )
        
        # =====================================================
        # NOMOR DOKUMEN
        # =====================================================
        st.markdown("---")
        st.subheader("📊 Nomor Dokumen")

        col_tgl1, col_tgl2 = st.columns(2)

        with col_tgl1:
            tanggal_pengujian = st.date_input(
                "Tanggal Pengujian",
                key="uttp_tanggal_pengujian",
                on_change=update_nomor_dokumen_uttp,
            )

        with col_tgl2:
            tanggal_sertifikat = st.date_input(
                "Tanggal Sertifikat",
                key="uttp_tanggal_sertifikat",
                on_change=update_nomor_dokumen_uttp,
            )

        if st.button(
            "🔢 Generate Nomor Order & Sertifikat",
            type="primary",
            use_container_width=True,
            key="uttp_btn_generate_nomor",
        ):
            # ---- NOMOR ORDER: pakai ulang kalau perusahaan + tanggal sama ----
            nama_perusahaan_form = _ambil_nama_perusahaan_form_uttp()

            if not nama_perusahaan_form:
                st.warning(
                    "Nama perusahaan belum terbaca dari form, jadi nomor "
                    "order tidak bisa dipakai ulang."
                )

            nomor_order_dipakai_ulang = cari_nomor_order_sebelumnya_uttp(
                nama_perusahaan_form,
                tanggal_pengujian,
            )

            if nomor_order_dipakai_ulang:
                st.session_state["uttp_nomor_order"] = (
                    nomor_order_dipakai_ulang
                )
                st.info(
                    f"♻️ Nomor order {nomor_order_dipakai_ulang} dipakai ulang "
                    "(nama perusahaan dan tanggal pengujian sama)."
                )
            else:
                try:
                    st.session_state["uttp_nomor_order"] = (
                        ambil_nomor_order_berikutnya(tanggal_pengujian)
                    )
                except Exception as exc_order:
                    st.error(f"❌ Gagal membuat nomor order: {exc_order}")

            # ---- NOMOR SERTIFIKAT: tetap seperti semula ----
            try:
                st.session_state["uttp_nomor_sertifikat"] = (
                    ambil_nomor_sertifikat_berikutnya(tanggal_sertifikat)
                )
            except Exception as exc_sert:
                st.error(f"❌ Gagal membuat nomor sertifikat: {exc_sert}")


        col_nomor1, col_nomor2 = st.columns(2)

        with col_nomor1:
            nomor_order = st.text_input(
                "Nomor Order",
                key="uttp_nomor_order",
            )

        with col_nomor2:
            nomor_sertifikat = st.text_input(
                "Nomor Sertifikat",
                key="uttp_nomor_sertifikat",
            )

        # =====================================================
        # DATA PENGUJIAN
        # =====================================================
        st.markdown("---")
        st.subheader("🗂️ Data Pengujian")
        opsi_jenis_layanan = [
            "UTTP Umum",
            "UTTP Pangkalan GAS LPG",
        ]

        if (
            st.session_state.get("uttp_jenis_layanan")
            not in opsi_jenis_layanan
        ):
            jenis_layanan_tersimpan = str(
                st.session_state.uttp_saved_data.get(
                    "jenis_layanan",
                    "",
                ) or ""
            ).strip()

            st.session_state["uttp_jenis_layanan"] = (
                jenis_layanan_tersimpan
                if jenis_layanan_tersimpan in opsi_jenis_layanan
                else "UTTP Umum"
            )

        jenis_layanan_uttp = st.selectbox(
            "Jenis Layanan",
            options=opsi_jenis_layanan,
            key="uttp_jenis_layanan",
            help=(
                "UTTP Umum: pengujian alat seperti biasa. "
                "UTTP Pangkalan GAS LPG: setiap rincian memiliki "
                "nama pemilik dan alamat sendiri."
            ),
        )

        is_lpg = (jenis_layanan_uttp == "UTTP Pangkalan GAS LPG")

        col_jenis, col_lokasi = st.columns(2)

        with col_jenis:
            jenis_pengujian = st.selectbox(
                "Jenis Pengujian",
                options=[
                    "Tera",
                    "Tera Ulang"
                ],
                key="uttp_jenis_pengujian",
            )

        with col_lokasi:
            lokasi_options = [
                "Dalam Kantor",
                "Perusahaan",
            ]

            if (
                st.session_state.get(
                    "uttp_lokasi_pengujian"
                )
                not in lokasi_options
            ):
                st.session_state[
                    "uttp_lokasi_pengujian"
                ] = "Perusahaan"

            lokasi_pengujian = st.selectbox(
                "Lokasi Pengujian",
                options=lokasi_options,
                key="uttp_lokasi_pengujian",
            )


        opsi_nama_alat = [
            "Timbangan Elektronik",
            "Timbangan",
            "Meter Air",
        ]


        daftar_tersimpan = (
            st.session_state.uttp_saved_data.get(
                "daftar_alat_uttp",
                []
            )
        )

        data_alat_tersimpan = (
            daftar_tersimpan[0]
            if isinstance(daftar_tersimpan, list)
            and daftar_tersimpan
            and isinstance(daftar_tersimpan[0], dict)
            else {}
        )

        nama_alat_tersimpan = str(
            data_alat_tersimpan.get(
                "nama_alat",
                opsi_nama_alat[0],
            )
        )

        if nama_alat_tersimpan not in opsi_nama_alat:
            nama_alat_tersimpan = opsi_nama_alat[0]

        
        # Mode Pangkalan GAS LPG: Nama Alat selalu Timbangan
        if is_lpg:
            st.session_state["uttp_nama_alat"] = "Timbangan"

        with st.container(border=True):
            col_alat, col_jumlah = st.columns([3, 1])

            with col_alat:
                if is_lpg:
                    nama_alat = st.selectbox(
                        "Nama Alat",
                        options=["Timbangan"],
                        key="uttp_nama_alat",
                        disabled=True,
                    )
                else:
                    nama_alat = st.selectbox(
                        "Nama Alat",
                        options=opsi_nama_alat,
                        index=opsi_nama_alat.index(
                            nama_alat_tersimpan
                        ),
                        key="uttp_nama_alat",
                    )


            with col_jumlah:
                jumlah_alat = int(
                    st.session_state.get(
                        "uttp_jumlah_rincian_alat",
                        1
                    )
                )

                st.text_input(
                    "Jumlah Unit",
                    value=str(jumlah_alat),
                    disabled=True,
                    key="uttp_jumlah_alat_tampil",
                )

        is_meter_air = nama_alat == "Meter Air"

        # Jenis alat berbeda tidak boleh menggunakan ID pengujian lama.
        if data_alat_tersimpan and (
            (nama_alat_tersimpan == "Meter Air") != is_meter_air
        ):
            st.warning("Reset form terlebih dahulu untuk mengganti jenis alat dari/ke Meter Air.")
            st.button(
                "🔄 Reset Form",
                key="uttp_reset_ganti_jenis_ma",
                on_click=reset_form_uttp,
            )
            return

        daftar_alat_uttp = [
            {
                "nama_alat": nama_alat,
                "jumlah": int(jumlah_alat),
                "keterangan": "Terlampir",
            }
        ]
        # =====================================================
        # ALAT STANDAR YANG DIGUNAKAN
        # =====================================================
        st.markdown("---")
        st.subheader("⚖️ Alat Standar yang Digunakan")

        alat_standar_tersimpan = (
            st.session_state.uttp_saved_data.get(
                "alat_standar",
                []
            )
        )

        if not isinstance(alat_standar_tersimpan, list):
            alat_standar_tersimpan = []

        bejana_data = {}
        if is_meter_air:
            pilihan_bus = list(BEJANA_PRESET_UTTP)
            bus_lama = st.session_state.uttp_saved_data.get(
                "bejana_volume_nominal", "100 L"
            )
            if bus_lama not in pilihan_bus:
                bus_lama = "100 L"
            volume_bus = st.selectbox(
                "Kapasitas Bejana Ukur Standar",
                options=pilihan_bus,
                index=pilihan_bus.index(bus_lama),
                key="uttp_ma_bus",
            )
            saved_ma = st.session_state.uttp_saved_data
            if (saved_ma.get("_edit_pengujian_id") is not None
                    and saved_ma.get("bejana_volume_nominal") == volume_bus):
                bejana_data = _bejana_cerapan_ma_uttp(saved_ma)
            else:
                bejana_data = dict(BEJANA_PRESET_UTTP[volume_bus])
            alat_standar = [f"Bejana Ukur Standar {volume_bus}"]
            st.info(f"Standar: {bejana_data['merek']} | {bejana_data['tipe_no_seri']}")
        else:
            opsi_alat_standar = [
                "M2",
                "M1",
                "F2",
                "F1",
            ]

            alat_standar = st.multiselect(
                "Pilih Kelas Anak Timbangan Standar",
                options=opsi_alat_standar,
                default=[
                    item
                    for item in alat_standar_tersimpan
                    if item in opsi_alat_standar
                ],
                placeholder="Pilih satu atau lebih kelas standar",
                key="uttp_alat_standar",
            )

            if alat_standar:
                st.info(
                    "Standar yang digunakan: "
                    + ", ".join(alat_standar)
                )
            else:
                st.warning(
                    "Pilih minimal satu kelas alat standar."
                )
        # =====================================================
        # ALAT STANDAR UNTUK FORM PEMINJAMAN
        # =====================================================
        st.markdown("---")
        st.subheader("⚖️ Alat Standar untuk Peminjaman")

        if is_meter_air:
            # Satu BUS sesuai pilihan pada data standar pengujian.
            daftar_alat_standar_peminjaman = [{
                "jenis_alat": alat_standar[0],
                "nomor_seri": bejana_data["tipe_no_seri"],
                "jumlah_angka": 1,
                "jumlah": "1 Buah",
                "lama_peminjaman": "1 Hari",
            }]
            st.write(f"{alat_standar[0]} — 1 Buah")
        else:
            st.caption(
                "Pilih alat standar dan jumlahnya. "
                "Gunakan tombol Tambah Alat Standar "
                "untuk menambahkan baris berikutnya."
            )

            opsi_alat_peminjaman = [
                "AT 20 kg",
                "AT 10 kg",
                "AT 5 kg",
                "AT 2 kg",
                "AT 1 kg",
                "AT M1",
                "AT F2",
            ]

            daftar_standar_tersimpan = (
                st.session_state.uttp_saved_data.get(
                    "daftar_alat_standar_peminjaman",
                    []
                )
            )

            if not isinstance(
                daftar_standar_tersimpan,
                list
            ):
                daftar_standar_tersimpan = []

            if (
                "uttp_jumlah_baris_alat_standar"
                not in st.session_state
            ):
                st.session_state[
                    "uttp_jumlah_baris_alat_standar"
                ] = max(
                    1,
                    len(
                        daftar_standar_tersimpan
                    )
                )

            jumlah_baris_alat_standar = int(
                st.session_state[
                    "uttp_jumlah_baris_alat_standar"
                ]
            )

            daftar_alat_standar_peminjaman = []

            for indeks in range(
                jumlah_baris_alat_standar
            ):

                data_standar_lama = (
                    daftar_standar_tersimpan[indeks]
                    if (
                        indeks
                        < len(
                            daftar_standar_tersimpan
                        )
                        and isinstance(
                            daftar_standar_tersimpan[indeks],
                            dict
                        )
                    )
                    else {}
                )

                alat_lama = str(
                    data_standar_lama.get(
                        "jenis_alat",
                        opsi_alat_peminjaman[0]
                    )
                )

                if alat_lama not in opsi_alat_peminjaman:
                    alat_lama = (
                        opsi_alat_peminjaman[0]
                    )

                col_alat_std, col_jumlah_std = (
                    st.columns([3, 1])
                )

                with col_alat_std:

                    alat_dipilih = st.selectbox(
                        f"Alat Standar {indeks + 1}",
                        options=opsi_alat_peminjaman,
                        index=(
                            opsi_alat_peminjaman.index(
                                alat_lama
                            )
                        ),
                        key=(
                            f"uttp_jenis_alat_standar_"
                            f"{indeks}"
                        ),
                    )

                jumlah_tetap_satu = (
                    alat_dipilih
                    in {
                        "AT M1",
                        "AT F2",
                    }
                )

                with col_jumlah_std:

                    if jumlah_tetap_satu:

                        jumlah_dipilih = (
                            st.number_input(
                                f"Jumlah {indeks + 1} (set)",
                                min_value=1,
                                max_value=1,
                                value=1,
                                step=1,
                                disabled=True,
                                key=(
                                    "uttp_jumlah_alat_standar_"
                                    f"{indeks}_tetap"
                                ),
                            )
                        )

                    else:

                        jumlah_awal = (
                            data_standar_lama.get(
                                "jumlah_angka",
                                1
                            )
                        )

                        try:
                            jumlah_awal = int(
                                jumlah_awal
                            )
                        except (
                            TypeError,
                            ValueError
                        ):
                            jumlah_awal = 1

                        jumlah_dipilih = (
                            st.number_input(
                                f"Jumlah {indeks + 1} (buah)",
                                min_value=1,
                                value=max(
                                    1,
                                    jumlah_awal
                                ),
                                step=1,
                                key=(
                                    "uttp_jumlah_alat_standar_"
                                    f"{indeks}"
                                ),
                            )
                        )

                satuan_jumlah = (
                    "Set"
                    if jumlah_tetap_satu
                    else "Buah"
                )

                daftar_alat_standar_peminjaman.append(
                    {
                        "jenis_alat": (
                            alat_dipilih
                        ),
                        "nomor_seri": "",
                        "jumlah_angka": int(
                            jumlah_dipilih
                        ),
                        "jumlah": (
                            f"{int(jumlah_dipilih)} "
                            f"{satuan_jumlah}"
                        ),
                        "lama_peminjaman": (
                            "1 Hari"
                        ),
                    }
                )

            col_tambah_std, col_hapus_std, _ = (
                st.columns(
                    [1.5, 1.5, 3]
                )
            )

            with col_tambah_std:

                if st.button(
                    "➕ Tambah Alat Standar",
                    key=(
                        "uttp_tambah_baris_"
                        "alat_standar"
                    ),
                    use_container_width=True,
                ):

                    st.session_state[
                        "uttp_jumlah_baris_alat_standar"
                    ] += 1

                    st.rerun()

            with col_hapus_std:

                if st.button(
                    "➖ Hapus Baris Terakhir",
                    key=(
                        "uttp_hapus_baris_"
                        "alat_standar"
                    ),
                    use_container_width=True,
                    disabled=(
                        jumlah_baris_alat_standar
                        <= 1
                    ),
                ):

                    indeks_terakhir = (
                        st.session_state[
                            "uttp_jumlah_baris_alat_standar"
                        ]
                        - 1
                    )

                    for key in [
                        (
                            "uttp_jenis_alat_standar_"
                            f"{indeks_terakhir}"
                        ),
                        (
                            "uttp_jumlah_alat_standar_"
                            f"{indeks_terakhir}"
                        ),
                        (
                            "uttp_jumlah_alat_standar_"
                            f"{indeks_terakhir}_tetap"
                        ),
                    ]:
                        st.session_state.pop(
                            key,
                            None
                        )

                    st.session_state[
                        "uttp_jumlah_baris_alat_standar"
                    ] -= 1

                    st.rerun()
        # =====================================================
        # DAFTAR RINCIAN UTTP
        # =====================================================
        st.markdown("---")
        st.subheader("📋 Daftar Rincian UTTP")

        st.caption(
            "Tambahkan rincian UTTP yang akan dicantumkan "
            "pada lampiran sertifikat."
        )

        rincian_tersimpan = (
            st.session_state.uttp_saved_data.get(
                "daftar_rincian_uttp",
                []
            )
        )

        if not isinstance(rincian_tersimpan, list):
            rincian_tersimpan = []

        
        tampilkan_nomor_alat = st.checkbox(
            "Tambahkan Nomor Alat / Nomor Pabrik",
            value=bool(
                st.session_state.uttp_saved_data.get(
                    "tampilkan_nomor_alat",
                    any(
                        item.get("nomor_alat")
                        for item in rincian_tersimpan
                        if isinstance(item, dict)
                    )
                )
            ),
            key="uttp_tampilkan_nomor_alat",
            help=(
                "Aktifkan untuk menambahkan kolom "
                "Nomor Alat pada lampiran sertifikat."
            ),
        )

        if tampilkan_nomor_alat:
            st.info(
                "Kolom Nomor Alat akan ditampilkan "
                "pada lampiran sertifikat."
            )

        daftar_rincian_uttp = []
        jumlah_rincian = int(
            st.session_state.uttp_jumlah_rincian_alat
        )

        for index in range(jumlah_rincian):
            data_lama = (
                rincian_tersimpan[index]
                if index < len(rincian_tersimpan)
                and isinstance(rincian_tersimpan[index], dict)
                else {}
            )

            if is_meter_air:
                if (
                    data_lama.get("nama_alat") != "Meter Air"
                    or index in st.session_state.get("uttp_ma_removed_indices", [])
                ):
                    data_lama = {}
                daftar_rincian_uttp.append(
                    render_rincian_meter_air_uttp(
                        index, data_lama, tampilkan_nomor_alat
                    )
                )
                continue

            with st.container(border=True):
                st.markdown(f"### Rincian UTTP {index + 1}")

                col_r1, col_r2 = st.columns(2)

                with col_r1:
                    # ==========================================
                    # NAMA ALAT PER RINCIAN
                    # ==========================================
                    opsi_nama_alat_rincian = [
                        "Timbangan Elektronik",
                        "Timbangan Pegas",
                        "Timbangan Bobot Ingsut",
                        "Timbangan Sentisimal",
                        "Timbangan Meja",
                        "Timbangan Neraca Obat",
                    ]


                    if nama_alat == "Timbangan":
                        nama_alat_rincian_lama = str(
                            data_lama.get(
                                "nama_alat",
                                "Timbangan Elektronik"
                            )
                        ).strip()

                        if (
                            nama_alat_rincian_lama
                            not in opsi_nama_alat_rincian
                        ):
                            nama_alat_rincian_lama = (
                                "Timbangan Elektronik"
                            )

                        nama_alat_rincian = st.selectbox(
                            "Nama Alat",
                            options=opsi_nama_alat_rincian,
                            index=opsi_nama_alat_rincian.index(
                                nama_alat_rincian_lama
                            ),
                            key=f"uttp_rincian_nama_alat_{index}",
                        )

                    else:
                        # Otomatis mengikuti pilihan alat utama
                        nama_alat_rincian = nama_alat

                        st.text_input(
                            "Nama Alat",
                            value=nama_alat_rincian,
                            disabled=True,
                            key=(
                                f"uttp_rincian_nama_alat_"
                                f"tampil_{index}"
                            ),
                        )

                    # ==========================================
                    # MEREK
                    # Harus di luar blok if/else
                    # ==========================================
                    merek_rincian = st.text_input(
                        "Merek",
                        value=str(
                            data_lama.get(
                                "merek",
                                ""
                            )
                        ),
                        key=f"uttp_rincian_merek_{index}",
                    )

                    # ==========================================
                    # TIPE / NOMOR SERI
                    # Harus di luar blok if/else
                    # ==========================================
                    model_tipe_rincian = st.text_input(
                        "Model / Tipe",
                        value=str(
                            data_lama.get(
                                "model_tipe",
                                data_lama.get("tipe_no_seri", "")
                            )
                        ),
                        placeholder="Contoh: ACS-30",
                        key=f"uttp_rincian_model_tipe_{index}",
                    )

                    nomor_seri_rincian = st.text_input(
                        "Nomor Seri",
                        value=str(
                            data_lama.get(
                                "nomor_seri",
                                ""
                            )
                        ),
                        placeholder="Contoh: SN123456",
                        key=f"uttp_rincian_nomor_seri_{index}",
                    )
                    
                    nomor_alat_rincian = ""

                    if tampilkan_nomor_alat:
                        nomor_alat_rincian = st.text_input(
                            "Nomor Alat / Nomor Pabrik",
                            value=str(
                                data_lama.get(
                                    "nomor_alat",
                                    ""
                                ) or ""
                            ),
                            placeholder="Contoh: TS-001",
                            key=(
                                f"uttp_rincian_nomor_alat_{index}"
                            ),
                        )

                with col_r2:
                    # ==============================
                    # KAPASITAS DAN SATUAN
                    # ==============================
                    col_kap_nilai, col_kap_satuan = st.columns([3, 1])

                    with col_kap_nilai:
                        kapasitas_rincian = st.text_input(
                            "Kapasitas",
                            value=str(
                                data_lama.get(
                                    "kapasitas",
                                    ""
                                )
                            ),
                            placeholder="Contoh: 60",
                            key=f"uttp_rincian_kapasitas_{index}",
                        )

                    with col_kap_satuan:
                        opsi_satuan = ["kg", "g"]

                        satuan_lama = str(
                            data_lama.get(
                                "satuan",
                                "kg"
                            )
                        )

                        if satuan_lama not in opsi_satuan:
                            satuan_lama = "kg"

                        satuan_rincian = st.selectbox(
                            "Satuan",
                            options=opsi_satuan,
                            index=opsi_satuan.index(
                                satuan_lama
                            ),
                            key=f"uttp_rincian_satuan_{index}",
                        )

                    # ==============================
                    # DAYA BACA
                    # ==============================
                    nama_alat_rincian_kecil = str(
                        nama_alat_rincian or ""
                    ).strip().lower()

                    daya_baca_wajib_kosong = (
                        nama_alat_rincian_kecil
                        in {
                            "timbangan meja",
                            "timbangan neraca obat",
                        }
                    )

                    kunci_tanpa_daya_baca = (
                        f"uttp_tanpa_daya_baca_{index}"
                    )

                    if daya_baca_wajib_kosong:
                        st.session_state[kunci_tanpa_daya_baca] = True
                        st.session_state[
                            f"uttp_rincian_daya_baca_{index}"
                        ] = ""

                    tanpa_daya_baca = st.checkbox(
                        "Tidak ada daya baca",
                        value=bool(
                            data_lama.get(
                                "tanpa_daya_baca",
                                False
                            )
                        ),
                        disabled=daya_baca_wajib_kosong,
                        key=kunci_tanpa_daya_baca,
                    )

                    
                    daya_baca_input = st.text_input(
                        f"Daya Baca ({satuan_rincian})",
                        value=(
                            ""
                            if tanpa_daya_baca
                            else str(
                                data_lama.get(
                                    "daya_baca",
                                    ""
                                )
                            )
                        ),
                        placeholder="Contoh: 0,005",
                        disabled=tanpa_daya_baca,
                        key=f"uttp_rincian_daya_baca_{index}",
                    )
                    
                    daya_baca_rincian = (
                        "-"
                        if tanpa_daya_baca
                        else daya_baca_input
                    )

                    # ==============================
                    # KELAS
                    # ==============================
                    if tanpa_daya_baca:
                        kelas_otomatis = "III"
                        nilai_n = None
                    else:
                        kelas_otomatis, nilai_n = tentukan_kelas_timbangan(
                            kapasitas_rincian,
                            daya_baca_rincian,
                            satuan_rincian
                        )
                    kelas_key = f"uttp_rincian_kelas_{index}"
                    kelas_signature_key = (
                        f"uttp_rincian_kelas_signature_{index}"
                    )

                    opsi_kelas = ["I", "II", "III", "IIII"]

                    signature_baru = (
                        str(kapasitas_rincian),
                        str(daya_baca_rincian),
                        str(satuan_rincian),
                    )

                    kelas_tersimpan = str(
                        data_lama.get("kelas", "") or ""
                    ).strip()

                    kelas_sekarang = st.session_state.get(kelas_key)

                    # Pastikan kunci kelas SELALU terisi sebelum selectbox
                    # dibuat, supaya tidak jatuh ke opsi pertama (kelas I).
                    if kelas_sekarang not in opsi_kelas:
                        if kelas_tersimpan in opsi_kelas:
                            st.session_state[kelas_key] = kelas_tersimpan
                        elif kelas_otomatis:
                            st.session_state[kelas_key] = kelas_otomatis
                        else:
                            st.session_state[kelas_key] = "III"

                        st.session_state[kelas_signature_key] = (
                            signature_baru
                        )

                    # Rekomendasi otomatis hanya jalan kalau
                    # Max / e / satuan berubah.
                    elif (
                        st.session_state.get(kelas_signature_key)
                        != signature_baru
                    ):
                        st.session_state[kelas_key] = (
                            kelas_otomatis
                            if kelas_otomatis
                            else "III"
                        )

                        st.session_state[kelas_signature_key] = (
                            signature_baru
                        )

                    kelas_rincian = st.selectbox(
                        "Kelas Timbangan",
                        options=opsi_kelas,
                        key=kelas_key,
                    )

                    if nilai_n is not None:
                        st.caption(
                            f"Jumlah skala verifikasi (n): "
                            f"{nilai_n:,.0f}".replace(",", ".")
                        )
                        
                    if (
                        kapasitas_rincian
                        and daya_baca_rincian
                        and not kelas_otomatis
                    ):
                        st.warning(
                            "Kombinasi kapasitas dan daya baca "
                            "tidak sesuai klasifikasi kelas timbangan."
                        )
                
                nama_pemilik_lpg = ""
                alamat_lpg = ""

                if is_lpg:
                    st.markdown("**Pemilik Pangkalan LPG**")

                    df_pemilik_lpg = load_data_perusahaan()

                    daftar_pemilik_lpg = []
                    peta_alamat_lpg = {}

                    if not df_pemilik_lpg.empty:
                        for _, baris_pemilik in df_pemilik_lpg.iterrows():
                            nama_baris = str(
                                baris_pemilik.get(
                                    "Nama Perusahaan", ""
                                ) or ""
                            ).strip()

                            alamat_baris = str(
                                baris_pemilik.get("Alamat", "") or ""
                            ).strip()

                            if nama_baris:
                                daftar_pemilik_lpg.append(nama_baris)
                                peta_alamat_lpg[nama_baris] = alamat_baris

                    opsi_pemilik_lpg = [
                        "➕ Tambah pemilik baru"
                    ] + daftar_pemilik_lpg

                    pemilik_tersimpan = str(
                        data_lama.get("nama_pemilik", "") or ""
                    ).strip()

                    alamat_tersimpan = str(
                        data_lama.get("alamat", "") or ""
                    ).strip()

                    kunci_pilih_pemilik = (
                        f"uttp_rincian_pemilik_pilih_{index}"
                    )

                    if kunci_pilih_pemilik not in st.session_state:
                        st.session_state[kunci_pilih_pemilik] = (
                            pemilik_tersimpan
                            if pemilik_tersimpan in daftar_pemilik_lpg
                            else "➕ Tambah pemilik baru"
                        )

                    pilihan_pemilik_lpg = st.selectbox(
                        "Nama Pemilik",
                        options=opsi_pemilik_lpg,
                        key=kunci_pilih_pemilik,
                        help=(
                            "Pilih pemilik yang sudah terdaftar, atau "
                            "'Tambah pemilik baru' untuk mengisi manual. "
                            "Data baru otomatis disimpan ke tabel "
                            "perusahaan saat klik Simpan Data."
                        ),
                    )

                    kolom_lpg1, kolom_lpg2 = st.columns(2)

                    if pilihan_pemilik_lpg == "➕ Tambah pemilik baru":
                        with kolom_lpg1:
                            nama_pemilik_lpg = st.text_input(
                                "Nama Pemilik Baru",
                                value=pemilik_tersimpan,
                                key=f"uttp_rincian_pemilik_{index}",
                            )

                        with kolom_lpg2:
                            alamat_lpg = st.text_input(
                                "Alamat Pemilik",
                                value=alamat_tersimpan,
                                key=f"uttp_rincian_alamat_{index}",
                            )
                    else:
                        nama_pemilik_lpg = pilihan_pemilik_lpg

                        alamat_master = peta_alamat_lpg.get(
                            pilihan_pemilik_lpg, ""
                        )

                        kunci_nama_tampil = (
                            f"uttp_rincian_pemilik_tampil_{index}"
                        )
                        st.session_state[kunci_nama_tampil] = (
                            nama_pemilik_lpg
                        )

                        kunci_alamat_pemilik = (
                            f"uttp_rincian_alamat_{index}"
                        )
                        kunci_pemilik_terakhir = (
                            f"uttp_rincian_pemilik_terakhir_{index}"
                        )

                        if (
                            st.session_state.get(
                                kunci_pemilik_terakhir
                            )
                            != nama_pemilik_lpg
                        ):
                            st.session_state[
                                kunci_pemilik_terakhir
                            ] = nama_pemilik_lpg

                            st.session_state[
                                kunci_alamat_pemilik
                            ] = (
                                alamat_master or alamat_tersimpan
                            )

                        with kolom_lpg1:
                            st.text_input(
                                "Nama Pemilik",
                                value=nama_pemilik_lpg,
                                disabled=True,
                                key=kunci_nama_tampil,
                            )

                        with kolom_lpg2:
                            alamat_lpg = st.text_input(
                                "Alamat Pemilik",
                                key=kunci_alamat_pemilik,
                            )



                
                daftar_rincian_uttp.append({
                    "_uttp_id": data_lama.get(
                        "_uttp_id"
                    ),
                
                    "no": index + 1,
                    "nama_alat": nama_alat_rincian,
                    "merek": merek_rincian,
                    "model_tipe": model_tipe_rincian,
                    "nomor_seri": nomor_seri_rincian,
                    "nomor_alat": nomor_alat_rincian,
                    "kapasitas": kapasitas_rincian,
                    "daya_baca": daya_baca_rincian,
                    "tanpa_daya_baca": tanpa_daya_baca,
                    "satuan": satuan_rincian,
                    "kelas": kelas_rincian,
                    "nilai_n": nilai_n,
                    "nama_pemilik": nama_pemilik_lpg,
                    "alamat": alamat_lpg,
                    
                    # Pertahankan cerapan dari riwayat
                    "sample_cerapan": bool(
                        data_lama.get("sample_cerapan")
                        or data_lama.get("data_cerapan")
                        or data_lama.get("cerapan")
                    ),
                    "data_cerapan": (
                        data_lama.get("data_cerapan")
                        or data_lama.get("cerapan")
                        or {}
                    ),
                })

        col_tambah, col_copy, col_hapus, _ = st.columns(
            [1.5, 1.8, 1.7, 2]
        )

        # =====================================================
        # TAMBAH RINCIAN KOSONG
        # =====================================================
        with col_tambah:
            if st.button(
                "➕ Tambah Rincian",
                use_container_width=True,
                key="uttp_tambah_rincian",
            ):
                st.session_state.uttp_jumlah_rincian_alat += 1
                st.rerun()


        # =====================================================
        # TAMBAH DAN COPY DATA SEBELUMNYA
        # =====================================================
        with col_copy:
            if st.button(
                "📋 Tambah & Copy Sebelumnya",
                use_container_width=True,
                key="uttp_copy_rincian",
            ):
                index_sebelumnya = jumlah_rincian - 1
                index_baru = jumlah_rincian

                if is_meter_air:
                    terakhir = daftar_rincian_uttp[-1]
                    for field in (
                        "merek", "model_tipe", "kapasitas", "diameter", "kelas"
                    ):
                        st.session_state[
                            f"uttp_ma_rincian_{field}_{index_baru}"
                        ] = terakhir.get(field, "")
                    # Unit baru harus mempunyai nomor seri dan nomor alat sendiri.
                    for field in ("nomor_seri", "nomor_alat"):
                        st.session_state[f"uttp_ma_rincian_{field}_{index_baru}"] = ""
                    st.session_state.uttp_jumlah_rincian_alat += 1
                    st.rerun()

                # Ambil data dari rincian terakhir
                nama_alat_copy = st.session_state.get(
                    f"uttp_rincian_nama_alat_{index_sebelumnya}",
                    "Timbangan Elektronik"
                )
                
                merek_copy = st.session_state.get(
                    f"uttp_rincian_merek_{index_sebelumnya}",
                    ""
                )

                model_tipe_copy = st.session_state.get(
                    f"uttp_rincian_model_tipe_{index_sebelumnya}",
                    ""
                )

                nomor_seri_copy = st.session_state.get(
                    f"uttp_rincian_nomor_seri_{index_sebelumnya}",
                    ""
                )

                kapasitas_copy = st.session_state.get(
                    f"uttp_rincian_kapasitas_{index_sebelumnya}",
                    ""
                )

                satuan_copy = st.session_state.get(
                    f"uttp_rincian_satuan_{index_sebelumnya}",
                    "kg"
                )

                daya_baca_copy = st.session_state.get(
                    f"uttp_rincian_daya_baca_{index_sebelumnya}",
                    ""
                )

                # Isi data pada rincian baru
                st.session_state[
                    f"uttp_rincian_nama_alat_{index_baru}"
                ] = nama_alat_copy
                
                st.session_state[
                    f"uttp_rincian_merek_{index_baru}"
                ] = merek_copy

                st.session_state[
                    f"uttp_rincian_model_tipe_{index_baru}"
                ] = model_tipe_copy

                st.session_state[
                    f"uttp_rincian_nomor_seri_{index_baru}"
                ] = nomor_seri_copy

                st.session_state[
                    f"uttp_rincian_kapasitas_{index_baru}"
                ] = kapasitas_copy

                st.session_state[
                    f"uttp_rincian_satuan_{index_baru}"
                ] = satuan_copy

                st.session_state[
                    f"uttp_rincian_daya_baca_{index_baru}"
                ] = daya_baca_copy
                st.session_state[
                    f"uttp_rincian_nomor_alat_{index_baru}"
                ] = ""
                # Tambah jumlah kartu
                st.session_state.uttp_jumlah_rincian_alat += 1

                st.rerun()


        # =====================================================
        # HAPUS RINCIAN TERAKHIR
        # =====================================================
        with col_hapus:
            if st.button(
                "➖ Hapus Rincian Terakhir",
                use_container_width=True,
                disabled=jumlah_rincian <= 1,
                key="uttp_hapus_rincian",
            ):
                index_terakhir = jumlah_rincian - 1

                if is_meter_air:
                    removed = set(st.session_state.get("uttp_ma_removed_indices", []))
                    removed.add(index_terakhir)
                    st.session_state["uttp_ma_removed_indices"] = sorted(removed)
                    for key in list(st.session_state.keys()):
                        if key.startswith("uttp_ma_rincian_") and key.endswith(f"_{index_terakhir}"):
                            st.session_state.pop(key, None)

                for key in [
                    f"uttp_rincian_nama_alat_{index_terakhir}",
                    f"uttp_rincian_nama_alat_tampil_{index_terakhir}",
                    f"uttp_rincian_merek_{index_terakhir}",
                    f"uttp_rincian_model_tipe_{index_terakhir}",
                    f"uttp_rincian_nomor_seri_{index_terakhir}",
                    f"uttp_rincian_nomor_alat_{index_terakhir}",
                    f"uttp_rincian_kapasitas_{index_terakhir}",
                    f"uttp_rincian_satuan_{index_terakhir}",
                    f"uttp_rincian_daya_baca_{index_terakhir}",
                    f"uttp_rincian_kelas_{index_terakhir}",
                ]:
                    st.session_state.pop(key, None)

                st.session_state.uttp_jumlah_rincian_alat -= 1
                st.rerun()

        st.markdown("---")
        st.subheader("Penera / Pegawai Berhak")

        df_penera = st.session_state.uttp_data_penera

        jumlah_penera = st.radio(
            "Jumlah Penera",
            [1, 2],
            horizontal=True,
            key="uttp_jumlah_penera",
        )

        col_penera1, col_penera2 = st.columns(2)

        # =====================================================
        # PENERA 1
        # =====================================================
        with col_penera1:
            penera_1 = st.selectbox(
                "Penera 1",
                options=[""] + df_penera["Nama"].tolist(),
                key="uttp_penera_1",
                on_change=update_penera_1_uttp,
            )

            nip_penera_1 = str(
                st.session_state.get(
                    "uttp_nip_penera_1",
                    ""
                )
            ).strip()

            golongan_penera_1 = str(
                st.session_state.get(
                    "uttp_golongan_penera_1",
                    ""
                )
            ).strip()

            st.text_input(
                "NIP Penera 1",
                disabled=True,
                key="uttp_nip_penera_1",
            )

            st.text_input(
                "Golongan Penera 1",
                disabled=True,
                key="uttp_golongan_penera_1",
            )


        # =====================================================
        # PENERA 2
        # =====================================================
        if jumlah_penera == 2:
            with col_penera2:
                penera_2 = st.selectbox(
                    "Penera 2",
                    options=[""] + df_penera["Nama"].tolist(),
                    key="uttp_penera_2",
                    on_change=update_penera_2_uttp,
                )

                nip_penera_2 = str(
                    st.session_state.get(
                        "uttp_nip_penera_2",
                        ""
                    )
                ).strip()

                golongan_penera_2 = str(
                    st.session_state.get(
                        "uttp_golongan_penera_2",
                        ""
                    )
                ).strip()

                st.text_input(
                    "NIP Penera 2",
                    disabled=True,
                    key="uttp_nip_penera_2",
                )

                st.text_input(
                    "Golongan Penera 2",
                    disabled=True,
                    key="uttp_golongan_penera_2",
                )
        else:
            penera_2 = ""
            nip_penera_2 = ""
            golongan_penera_2 = ""

        st.markdown("---")

        col_simpan, col_reset = st.columns(2)

        with col_simpan:
            simpan = st.button(
                "💾 Simpan Data",
                type="primary",
                use_container_width=True,
                key="uttp_simpan",
            )

        with col_reset:
            st.button(
                "🔄 Reset Form",
                use_container_width=True,
                key="uttp_reset",
                on_click=reset_form_uttp,
            )

        if simpan:
            # =================================================
            # VALIDASI
            # =================================================
            daftar_error = validasi_data_uttp(
                pemilik=pemilik,
                alamat=alamat,
                daftar_rincian=daftar_rincian_uttp,
                alat_standar=alat_standar,
                penera_1=penera_1,
                jumlah_penera=jumlah_penera,
                penera_2=penera_2,
            )

            if daftar_error:
                st.error(
                    "Data belum dapat disimpan. "
                    "Periksa bagian berikut:"
                )

                for pesan in daftar_error:
                    st.write(
                        f"- {pesan}"
                    )

                st.stop()
            
                # ---- simpan pemilik LPG ke master perusahaan ----
                if is_lpg:
                    try:
                        supabase_pemilik_lpg = get_supabase_uttp()
                        ada_pemilik_diproses = False

                        for rincian_lpg in daftar_rincian_uttp:
                            nama_pemilik_simpan = str(
                                rincian_lpg.get(
                                    "nama_pemilik", ""
                                ) or ""
                            ).strip()

                            alamat_pemilik_simpan = str(
                                rincian_lpg.get("alamat", "") or ""
                            ).strip()

                            if (
                                nama_pemilik_simpan
                                and alamat_pemilik_simpan
                            ):
                                perusahaan_id_lpg = (
                                    simpan_atau_update_perusahaan_uttp(
                                        supabase_pemilik_lpg,
                                        nama_pemilik_simpan,
                                        alamat_pemilik_simpan,
                                    )
                                )

                                rincian_lpg["perusahaan_id"] = (
                                    perusahaan_id_lpg
                                )
                                ada_pemilik_diproses = True

                        if ada_pemilik_diproses:
                            st.session_state.pop(
                                "uttp_cache_data_perusahaan",
                                None,
                            )
                    except Exception as exc_pemilik_lpg:
                        st.warning(
                            "Gagal menyimpan pemilik ke master "
                            "perusahaan: "
                            f"{exc_pemilik_lpg}"
                        )
            
            # ===============================================
            # PERTAHANKAN CERAPAN DARI SESSION SEBELUMNYA
            # ===============================================
            data_sebelumnya = (
                st.session_state.get("uttp_saved_data")
                or {}
            )

            rincian_sebelumnya = (
                data_sebelumnya.get("daftar_rincian_uttp")
                or []
            )

            for index, rincian in enumerate(daftar_rincian_uttp):
                if not isinstance(rincian, dict):
                    continue

                # Cerapan yang sudah ada pada form
                cerapan_sekarang = (
                    rincian.get("data_cerapan")
                    or rincian.get("cerapan")
                    or {}
                )

                # Cadangan dari data sebelum Simpan Data
                if (
                    not cerapan_sekarang
                    and index < len(rincian_sebelumnya)
                ):
                    rincian_lama = rincian_sebelumnya[index]

                    if isinstance(rincian_lama, dict):
                        # Pastikan alat yang dibandingkan sama
                        id_baru = rincian.get("_uttp_id")
                        id_lama = rincian_lama.get("_uttp_id")

                        if (
                            id_baru is not None
                            and str(id_baru) == str(id_lama)
                        ):
                            cerapan_sekarang = (
                                rincian_lama.get("data_cerapan")
                                or rincian_lama.get("cerapan")
                                or {}
                            )

                if cerapan_sekarang:
                    rincian["data_cerapan"] = cerapan_sekarang
                    rincian["sample_cerapan"] = True
            
            # ================================================
            # PERTAHANKAN PARAMETER CERAPAN SEBELUM SIMPAN
            # ================================================
            data_sebelumnya = (
                st.session_state.get("uttp_saved_data") or {}
            )

            metode_disimpan = (
                data_sebelumnya.get("metode")
                or st.session_state.get("uttp_cerapan_metode")
                or "Beban Substitusi Tunggal"
            )

            if is_meter_air:
                metode_disimpan = ""

            lokasi_lama = str(
                data_sebelumnya.get("lokasi") or ""
            ).strip()

            if lokasi_pengujian == "Dalam Kantor":
                lokasi_cerapan_disimpan = "Dalam Kantor"
            elif lokasi_pengujian == "Perusahaan":
                # Pertahankan nama lokasi khusus jika ada
                lokasi_cerapan_disimpan = (
                    lokasi_lama
                    if lokasi_lama not in (
                        "", "Perusahaan", "Dalam Kantor"
                    )
                    else "Perusahaan"
                )
            else:
                lokasi_cerapan_disimpan = lokasi_pengujian

            st.session_state.uttp_saved_data = {
                "_edit_pengujian_id": (
                    st.session_state.get(
                        "uttp_edit_pengujian_id"
                    )
                ),

                "pemilik": pemilik,
                "alamat": alamat,

                "daftar_alat_uttp": (
                    daftar_alat_uttp
                ),

                "daftar_rincian_uttp": (
                    daftar_rincian_uttp
                ),

                # Kelas standar untuk cerapan
                "alat_standar": (
                    alat_standar
                ),
                "tampilkan_nomor_alat": tampilkan_nomor_alat,
                **({
                    "bejana_volume_nominal": bejana_data["volume_nominal"],
                    "bejana_preset": bejana_data,
                    "_ma_sumber_pengujian_id": data_sebelumnya.get("_ma_sumber_pengujian_id"),
                    "_ma_revision": data_sebelumnya.get("_ma_revision"),
                    **({"standar_telusuran": data_sebelumnya["standar_telusuran"]}
                       if data_sebelumnya.get("standar_telusuran") else {}),
                } if is_meter_air else {}),
                # Alat fisik untuk Form Peminjaman
                "daftar_alat_standar_peminjaman": (
                    daftar_alat_standar_peminjaman
                ),

                "nama_alat": (
                    daftar_alat_uttp[0][
                        "nama_alat"
                    ]
                ),

                "jumlah_alat": (
                    daftar_alat_uttp[0][
                        "jumlah"
                    ]
                ),
                "jenis_pengujian": jenis_pengujian,
                "lokasi_pengujian": lokasi_pengujian,

                # Parameter yang dipakai mode Cerapan
                "lokasi": lokasi_cerapan_disimpan,
                "metode": metode_disimpan,

                "jenis_layanan": (
                    jenis_layanan_uttp
                ),
                "tanggal_pengujian": (
                    tanggal_pengujian.strftime("%Y-%m-%d")
                ),
                "tanggal_sertifikat": (
                    tanggal_sertifikat.strftime("%Y-%m-%d")
                ),
                "nomor_sertifikat": nomor_sertifikat,
                "nomor_order": nomor_order,
                "jumlah_penera": jumlah_penera,
                "penera_1": penera_1,
                "nip_penera_1": nip_penera_1,
                "golongan_penera_1": golongan_penera_1,
                "penera_2": penera_2,
                "nip_penera_2": nip_penera_2,
                "golongan_penera_2": golongan_penera_2,
            }
            
            # ================================================
            # RESET WIDGET CERAPAN SETELAH SIMPAN DATA
            # ================================================
            for kunci in (
                "uttp_cerapan_lokasi",
                "uttp_cerapan_lokasi_beda",
                "uttp_cerapan_lokasi_nama",
                "uttp_cerapan_metode",
                "uttp_cerapan_standar",
            ):
                st.session_state.pop(kunci, None)

            if is_meter_air:
                st.session_state.pop("uttp_ma_removed_indices", None)
                # Muat ulang input cerapan dari data tersimpan bila identitas/BUS berubah.
                for kunci in list(st.session_state.keys()):
                    if kunci.startswith("uttp_ma_cerapan_") or kunci == "uttp_ma_pilih_pdf_cerapan":
                        st.session_state.pop(kunci, None)
                st.session_state["uttp_ma_pdf_files"] = {}
                st.session_state.pop("uttp_ma_draf_skhp", None)
                _tandai_perubahan_meter_air_uttp()
            st.session_state.uttp_generated_files = {}

            # Data form baru / hasil edit belum dikirim ke database
            st.session_state[
                "uttp_sudah_disimpan_db"
            ] = False
            
            st.session_state[
                "uttp_last_pengujian_id"
            ] = None
            
            st.success(
                "✅ Data berhasil disimpan!"
            )
            st.balloons()
            
    elif mode == "📄 Preview & Generate Data":
        st.header("Preview dan Generate Sertifikat")
        col_kembali, col_kosong = st.columns(
            [1.5, 4]
        )

        with col_kembali:
            st.button(
                "← Kembali dan Edit Data",
                use_container_width=True,
                key="uttp_kembali_edit",
                on_click=kembali_ke_input_uttp,
            )
        data = st.session_state.uttp_saved_data

        if not data:
            st.warning(
                "Silakan simpan data pengujian terlebih dahulu."
            )
            return

        col_preview1, col_preview2 = st.columns(2)

        with col_preview1:
            st.subheader("📋 Preview Data")
            st.write(f"**Pemilik:** {data.get('pemilik', '-')}")
            st.write(f"**Alamat:** {data.get('alamat', '-')}")

            st.write("**Daftar Alat:**")
            for item in data.get("daftar_alat_uttp", []):
                st.write(
                    f"- {item.get('jumlah', 0)} Unit "
                    f"{item.get('nama_alat', '')}"
                )

            st.write("**Rincian UTTP:**")

            daftar_rincian_preview = data.get(
                "daftar_rincian_uttp",
                []
            )

            if not daftar_rincian_preview:
                st.caption(
                    "Belum ada rincian UTTP."
                )

            for nomor, item in enumerate(
                daftar_rincian_preview,
                start=1
            ):
                nama_alat_preview = item.get(
                    "nama_alat",
                    "-"
                )

                merek_preview = item.get(
                    "merek",
                    "-"
                )

                model_tipe_preview = item.get(
                    "model_tipe",
                    item.get("tipe_no_seri", "-")
                )

                nomor_seri_preview = item.get(
                    "nomor_seri",
                    "-"
                )

                kapasitas_preview = item.get(
                    "kapasitas",
                    "-"
                )

                daya_baca_preview = item.get(
                    "daya_baca",
                    "-"
                )

                satuan_preview = item.get(
                    "satuan",
                    ""
                )

                kelas_preview = item.get(
                    "kelas",
                    "-"
                )

                with st.container(
                    border=True
                ):
                    st.markdown(
                        f"**{nomor}. {nama_alat_preview}**"
                    )

                    col_rinci1, col_rinci2 = (
                        st.columns(2)
                    )

                    with col_rinci1:
                        st.write(
                            f"**Merek:** "
                            f"{merek_preview}"
                        )

                        st.write(
                            f"**Model / Tipe:** "
                            f"{model_tipe_preview}"
                        )

                        st.write(
                            f"**Nomor Seri:** "
                            f"{nomor_seri_preview}"
                        )

                    with col_rinci2:
                        st.write(
                            f"**Kapasitas:** "
                            f"{kapasitas_preview} "
                            f"{satuan_preview}"
                        )

                        if nama_alat_preview == "Meter Air":
                            st.write(f"**Diameter:** {item.get('diameter', '-')} mm")
                        elif not item.get(
                            "tanpa_daya_baca",
                            False
                        ):
                            st.write(
                                f"**Daya Baca:** "
                                f"{daya_baca_preview} "
                                f"{satuan_preview}"
                            )

                        st.write(
                            f"**Kelas:** "
                            f"{kelas_preview}"
                        )
            alat_standar_preview = data.get(
                "alat_standar",
                []
            )

            if isinstance(alat_standar_preview, list):
                alat_standar_text = ", ".join(
                    alat_standar_preview
                )
            else:
                alat_standar_text = str(
                    alat_standar_preview or "-"
                )

            st.write(
                f"**Alat Standar:** "
                f"{alat_standar_text or '-'}"
            )
            daftar_standar_preview = (
                data.get(
                    "daftar_alat_standar_peminjaman",
                    []
                )
                or []
            )

            if daftar_standar_preview:

                st.write(
                    "**Alat Standar untuk Peminjaman:**"
                )

                for item_standar in daftar_standar_preview:

                    jenis_alat_std = str(
                        item_standar.get(
                            "jenis_alat",
                            ""
                        )
                        or ""
                    ).strip()

                    jumlah_std = str(
                        item_standar.get(
                            "jumlah",
                            ""
                        )
                        or ""
                    ).strip()

                    st.write(
                        f"- {jenis_alat_std}: "
                        f"{jumlah_std}"
                    )
        with col_preview2:
            st.subheader("📄 Data Sertifikat")
            st.write(
                f"**Nomor Sertifikat:** "
                f"{data.get('nomor_sertifikat', '-')}"
            )
            st.write(
                f"**Nomor Order:** "
                f"{data.get('nomor_order', '-')}"
            )
            st.write(
                f"**Jenis Pengujian:** "
                f"{data.get('jenis_pengujian', '-')}"
            )
            st.write(
                f"**Lokasi Pengujian:** "
                f"{data.get('lokasi_pengujian', '-')}"
            )
            st.write(
                f"**Penera 1:** "
                f"{data.get('penera_1', '-')}"
            )

            st.write(
                f"**NIP Penera 1:** "
                f"{data.get('nip_penera_1', '-')}"
            )

            if data.get(
                "jumlah_penera",
                1
            ) == 2:
                st.write(
                    f"**Penera 2:** "
                    f"{data.get('penera_2', '-')}"
                )

                st.write(
                    f"**NIP Penera 2:** "
                    f"{data.get('nip_penera_2', '-')}"
                )

        st.markdown("---")

        if data.get("nama_alat") == "Meter Air":
            render_form_peminjaman_meter_air_uttp(data)
            render_generate_cerapan_meter_air_uttp(data)
            render_simpan_meter_air_uttp(data)
            return

        sudah_disimpan_db = bool(
            st.session_state.get(
                "uttp_sudah_disimpan_db",
                False
            )
        )
        
        if st.button(
            (
                "✅ Sudah Disimpan ke Database"
                if sudah_disimpan_db
                else "🎫 Generate Sertifikat"
            ),
            type="primary",
            use_container_width=True,
            disabled=sudah_disimpan_db,
            key="uttp_generate_sertifikat",
        ):
            try:
                OUTPUT_DIR.mkdir(
                    parents=True,
                    exist_ok=True,
                )

                nama_file = format_nama_file_uttp(
                    data,
                    "Sertifikat"
                )

                output_file = OUTPUT_DIR / nama_file

                # =====================================================
                # 1) SIMPAN DULU KE DATABASE
                # =====================================================
                hasil_simpan = (
                    simpan_pengujian_uttp_umum_ke_supabase(
                        data
                    )
                )

                pengujian_rows = (
                    hasil_simpan.get("pengujian", [])
                    or []
                )

                pengujian_id_hasil = None

                if pengujian_rows:
                    pengujian_id_hasil = (
                        pengujian_rows[0].get("id")
                    )

                # =====================================================
                # 2) BARU BUAT PDF
                # =====================================================
                generate_sertifikat_uttp_pdf(
                    data,
                    str(output_file),
                )

                st.session_state[
                    "uttp_sudah_disimpan_db"
                ] = True

                st.session_state[
                    "uttp_last_pengujian_id"
                ] = pengujian_id_hasil

                st.session_state.uttp_generated_files[
                    "sertifikat"
                ] = str(output_file)

                if (
                    hasil_simpan.get("mode")
                    == "edit"
                ):
                    st.success(
                        "✅ Pengujian berhasil diperbarui "
                        "dan sertifikat berhasil dibuat!"
                    )
                else:
                    st.success(
                        "✅ Pengujian berhasil disimpan ke "
                        "Supabase dan sertifikat berhasil dibuat!"
                    )

            except ValueError as exc:
                # mis. nomor sertifikat sudah dipakai
                st.error(
                    "❌ DITOLAK — "
                    f"{exc} Tidak ada nomor sertifikat dobel "
                    "di database. Dokumen tidak dibuat."
                )

            except Exception as exc:
                st.error(f"❌ Error: {exc}")
                st.code(traceback.format_exc())


        sertifikat_path = (
            st.session_state.uttp_generated_files.get(
                "sertifikat"
            )
        )

        if (
            sertifikat_path
            and Path(sertifikat_path).exists()
        ):
            with open(sertifikat_path, "rb") as file_pdf:
                st.download_button(
                    "⬇️ Download Sertifikat",
                    data=file_pdf.read(),
                    file_name=Path(
                        sertifikat_path
                    ).name,
                    mime="application/pdf",
                    use_container_width=True,
                    key="uttp_download_sertifikat",
                )
            if st.session_state.get(
                "uttp_sudah_disimpan_db",
                False
            ):
                st.markdown("---")
            
                if st.button(
                    "➕ Buat Pengujian Baru",
                    use_container_width=True,
                    key="uttp_pengujian_baru",
                ):
                    reset_form_uttp()
                    st.rerun()
        
        # =====================================================
        # FORMULIR PEMINJAMAN
        # =====================================================
        st.markdown("---")
        st.subheader("📄 Formulir Peminjaman")

        daftar_alat_form = (
            data.get(
                "daftar_alat_standar_peminjaman",
                []
            )
            or []
        )
        # =====================================================
        # DATA KHUSUS UNTUK FORM PEMINJAMAN
        # Generator Timbangan membaca:
        # nama_penera, nip_penera, golongan_penera, keterangan
        # =====================================================
        data_form_peminjaman = dict(
            data
        )

        data_form_peminjaman[
            "nama_penera"
        ] = str(
            data.get(
                "penera_1",
                ""
            )
            or ""
        ).strip()

        data_form_peminjaman[
            "nip_penera"
        ] = str(
            data.get(
                "nip_penera_1",
                ""
            )
            or ""
        ).strip()

        data_form_peminjaman[
            "golongan_penera"
        ] = str(
            data.get(
                "golongan_penera_1",
                ""
            )
            or ""
        ).strip()

        data_form_peminjaman[
            "keterangan"
        ] = str(
            data.get(
                "jenis_pengujian",
                "Tera Ulang"
            )
            or "Tera Ulang"
        ).strip()

        data_form_peminjaman[
            "daftar_alat_standar_peminjaman"
        ] = (
            daftar_alat_form
        )
        col_form1, col_form2 = st.columns(2)

        # =====================================================
        # FORM PEMINJAMAN ALAT STANDAR
        # =====================================================
        with col_form1:

            if st.button(
                "⚖️ Generate Form Peminjaman Alat Standar",
                key="uttp_generate_form_standar",
                use_container_width=True,
            ):
                try:

                    if not daftar_alat_form:
                        st.error(
                            "Belum ada alat standar untuk "
                            "peminjaman yang dipilih."
                        )

                    else:
                        OUTPUT_DIR.mkdir(
                            parents=True,
                            exist_ok=True,
                        )

                        nama_file = (
                            format_nama_file_uttp(
                                data,
                                "FORM_PEMINJAMAN_ALAT_STANDAR"
                            )
                        )

                        filename = (
                            OUTPUT_DIR
                            / nama_file
                        )

                        generate_form_peminjaman_standar_timbangan_pdf(
                            data_form_peminjaman,
                            str(filename),
                            nomor_surat_perintah="",
                        )

                        st.session_state[
                            "uttp_generated_files"
                        ][
                            "form_peminjaman_standar"
                        ] = str(
                            filename
                        )

                        st.success(
                            "✅ Form peminjaman alat standar "
                            "berhasil dibuat!"
                        )

                except Exception as exc:
                    st.error(
                        f"❌ Error membuat form alat standar: {exc}"
                    )
                    st.code(
                        traceback.format_exc()
                    )

        # =====================================================
        # FORM PEMINJAMAN CTT
        # =====================================================
        with col_form2:

            if st.button(
                "🔏 Generate Form Peminjaman CTT",
                key="uttp_generate_form_ctt",
                use_container_width=True,
            ):
                try:

                    OUTPUT_DIR.mkdir(
                        parents=True,
                        exist_ok=True,
                    )

                    nama_file = (
                        format_nama_file_uttp(
                            data,
                            "FORM_PEMINJAMAN_CTT"
                        )
                    )

                    filename = (
                        OUTPUT_DIR
                        / nama_file
                    )

                    generate_form_peminjaman_ctt_timbangan_pdf(
                        data_form_peminjaman,
                        str(filename),
                        nomor_surat_perintah="",
                    )

                    st.session_state[
                        "uttp_generated_files"
                    ][
                        "form_peminjaman_ctt"
                    ] = str(
                        filename
                    )

                    st.success(
                        "✅ Form peminjaman CTT "
                        "berhasil dibuat!"
                    )

                except Exception as exc:
                    st.error(
                        f"❌ Error membuat form CTT: {exc}"
                    )
                    st.code(
                        traceback.format_exc()
                    )

        # =====================================================
        # DOWNLOAD FORM
        # =====================================================
        form_standar_path = (
            st.session_state[
                "uttp_generated_files"
            ].get(
                "form_peminjaman_standar"
            )
        )

        form_ctt_path = (
            st.session_state[
                "uttp_generated_files"
            ].get(
                "form_peminjaman_ctt"
            )
        )

        col_download1, col_download2 = (
            st.columns(2)
        )

        with col_download1:

            if (
                form_standar_path
                and Path(
                    form_standar_path
                ).exists()
            ):

                with open(
                    form_standar_path,
                    "rb",
                ) as file_form:

                    st.download_button(
                        "⬇️ Download Form Alat Standar",
                        data=file_form.read(),
                        file_name=Path(
                            form_standar_path
                        ).name,
                        mime="application/pdf",
                        use_container_width=True,
                        key=(
                            "uttp_download_"
                            "form_standar"
                        ),
                    )

            else:
                st.caption(
                    "Form alat standar belum dibuat."
                )

        with col_download2:

            if (
                form_ctt_path
                and Path(
                    form_ctt_path
                ).exists()
            ):

                with open(
                    form_ctt_path,
                    "rb",
                ) as file_form:

                    st.download_button(
                        "⬇️ Download Form CTT",
                        data=file_form.read(),
                        file_name=Path(
                            form_ctt_path
                        ).name,
                        mime="application/pdf",
                        use_container_width=True,
                        key=(
                            "uttp_download_form_ctt"
                        ),
                    )

            else:
                st.caption(
                    "Form CTT belum dibuat."
                )
        
        # =====================================================
        # CERAPAN (SAMPLE)
        # =====================================================
        st.markdown("---")
        st.subheader("📝 Cerapan")

        daftar_rincian_cerapan = list(
            data.get("daftar_rincian_uttp", []) or []
        )

        opsi_cerapan = []

        for nomor_rincian, rincian_cerapan in enumerate(
            daftar_rincian_cerapan
        ):
            if not (rincian_cerapan.get("data_cerapan") or {}):
                continue

            label_cerapan = (
                f"{nomor_rincian + 1}. "
                f"{rincian_cerapan.get('nama_alat', 'Timbangan')}"
                f" - {rincian_cerapan.get('merek', '')}"
                f" - {rincian_cerapan.get('nomor_seri', '')}"
            )
            
            if data.get("tampilkan_nomor_alat", False):
                nomor_alat_label = str(
                    rincian_cerapan.get("nomor_alat") or ""
                ).strip()

                if nomor_alat_label:
                    label_cerapan += (
                        f" | No. Alat: {nomor_alat_label}"
                    )

            opsi_cerapan.append((nomor_rincian, label_cerapan))

        if not opsi_cerapan:
            st.info(
                "Belum ada alat yang ditandai sample cerapan. "
                "Buka mode input data, centang 'Jadikan sample cerapan' "
                "pada alat yang akan dicerap, lalu simpan."
            )
        else:
            peta_label_ke_index = {
                label: index_alat
                for index_alat, label in opsi_cerapan
            }

            pilihan_label = st.multiselect(
                "Alat yang dicerapkan (sample)",
                options=[label for _, label in opsi_cerapan],
                default=[label for _, label in opsi_cerapan],
                key="uttp_cerapan_pilih_alat",
            )

            pilihan_index = [
                peta_label_ke_index[label]
                for label in pilihan_label
            ]

            if st.button(
                "🖨️ Buat Cerapan",
                use_container_width=True,
                key="uttp_buat_cerapan",
            ):
                try:
                    output_cerapan_dir = OUTPUT_DIR
                    output_cerapan_dir.mkdir(
                        parents=True, exist_ok=True
                    )

                    nama_dasar = format_nama_file_uttp(
                        data, "CERAPAN"
                    )
                    if nama_dasar.endswith(".pdf"):
                        nama_dasar = nama_dasar[:-4]

                    for index_alat in pilihan_index:
                        rincian_terpilih = (
                            daftar_rincian_cerapan[index_alat]
                        )

                        data_alat_cerapan = rakit_data_cerapan_uttp(
                            data, rincian_terpilih
                        )

                        nama_file_cerapan = (
                            f"{nama_dasar}_Alat{index_alat + 1}.pdf"
                        )
                        path_cerapan = (
                            output_cerapan_dir / nama_file_cerapan
                        )

                        generate_cerapan_pdf(
                            data_alat_cerapan,
                            str(path_cerapan),
                        )

                        st.session_state.uttp_generated_files[
                            f"cerapan_{index_alat}"
                        ] = str(path_cerapan)

                        st.success(
                            f"✅ Cerapan alat {index_alat + 1} "
                            f"({rincian_terpilih.get('nama_alat', '')}) "
                            "berhasil dibuat."
                        )

                except Exception as exc:
                    st.error(f"❌ Error membuat cerapan: {exc}")
                    st.code(traceback.format_exc())

            if pilihan_index:
                kolom_download_cerapan = st.columns(
                    len(pilihan_index)
                )

                for urutan, index_alat in enumerate(pilihan_index):
                    with kolom_download_cerapan[urutan]:
                        path_cerapan = (
                            st.session_state.uttp_generated_files.get(
                                f"cerapan_{index_alat}"
                            )
                        )

                        if path_cerapan and Path(path_cerapan).exists():
                            with open(path_cerapan, "rb") as berkas:
                                st.download_button(
                                    label=(
                                        f"⬇️ Cerapan {index_alat + 1}"
                                    ),
                                    data=berkas.read(),
                                    file_name=Path(path_cerapan).name,
                                    mime="application/pdf",
                                    use_container_width=True,
                                    key=(
                                        "uttp_download_cerapan_"
                                        f"{index_alat}"
                                    ),
                                )
                        else:
                            st.caption(
                                f"Cerapan {index_alat + 1} belum dibuat."
                            )

    elif mode == "📐 Cerapan":
        st.header("📐 Cerapan UTTP")

        data_cerapan_hal = st.session_state.get(
            "uttp_saved_data",
            {},
        ) or {}

        if data_cerapan_hal.get("nama_alat") == "Meter Air":
            render_halaman_cerapan_meter_air_uttp(data_cerapan_hal)
            return

        daftar_rincian_hal = list(
            data_cerapan_hal.get("daftar_rincian_uttp", []) or []
        )

        # =====================================================
        # PARAMETER PENGUJIAN (berlaku untuk semua sample)
        # =====================================================
        st.subheader("Parameter Pengujian")

        kolom_param1, kolom_param2 = st.columns(2)

        with kolom_param1:
            lokasi_options = ["Perusahaan", "Dalam Kantor"]

            lokasi_tersimpan = str(
                data_cerapan_hal.get("lokasi")
                or data_cerapan_hal.get(
                    "lokasi_pengujian"
                )
                or "Perusahaan"
            ).strip()

            if (
                "uttp_cerapan_lokasi"
                not in st.session_state
            ):

                if lokasi_tersimpan in lokasi_options:

                    st.session_state[
                        "uttp_cerapan_lokasi"
                    ] = lokasi_tersimpan

                elif lokasi_tersimpan:

                    st.session_state[
                        "uttp_cerapan_lokasi"
                    ] = "Perusahaan"

                    st.session_state[
                        "uttp_cerapan_lokasi_beda"
                    ] = True

                    st.session_state[
                        "uttp_cerapan_lokasi_nama"
                    ] = lokasi_tersimpan

                else:

                    st.session_state[
                        "uttp_cerapan_lokasi"
                    ] = "Perusahaan"

            lokasi_pilihan = st.selectbox(
                "Lokasi Pengujian",
                options=lokasi_options,
                key="uttp_cerapan_lokasi",
                help="Pilih lokasi pelaksanaan pengujian.",
            )

            lokasi_final = lokasi_pilihan

            if lokasi_pilihan == "Perusahaan":
                beda_pemilik = st.checkbox(
                    "Nama perusahaan lokasi berbeda dengan identitas pemilik",
                    key="uttp_cerapan_lokasi_beda",
                )

                if beda_pemilik:
                    nama_lokasi = st.text_input(
                        "Nama perusahaan lokasi",
                        key="uttp_cerapan_lokasi_nama",
                    )
                    if str(nama_lokasi or "").strip():
                        lokasi_final = str(nama_lokasi).strip()

        with kolom_param2:
            opsi_metode = [
                "Beban Substitusi Tunggal",
                "Perbandingan Langsung",
            ]

            metode_tersimpan = str(
                data_cerapan_hal.get("metode", "") or ""
            ).strip()

            if (
                metode_tersimpan in opsi_metode
                and "uttp_cerapan_metode" not in st.session_state
            ):
                st.session_state["uttp_cerapan_metode"] = metode_tersimpan

            metode_pilihan = st.selectbox(
                "Metode Pengujian",
                options=opsi_metode,
                key="uttp_cerapan_metode",
                help="Pilih metode pengujian yang digunakan.",
            )

            opsi_standar = ["M2", "M1", "F2", "F1"]

            standar_tersimpan = (
                data_cerapan_hal.get("alat_standar", []) or []
            )

            if "uttp_cerapan_standar" not in st.session_state:
                st.session_state["uttp_cerapan_standar"] = [
                    item
                    for item in standar_tersimpan
                    if item in opsi_standar
                ]

            standar_pilihan = st.multiselect(
                "Kelas Anak Timbangan Standar",
                options=opsi_standar,
                key="uttp_cerapan_standar",
                placeholder="Pilih satu atau lebih kelas standar",
            )

        # Sinkronkan lokasi dasar dan lokasi cerapan
        data_cerapan_hal["lokasi_pengujian"] = lokasi_pilihan
        data_cerapan_hal["lokasi"] = lokasi_final

        # Pertahankan metode pilihan pengguna
        data_cerapan_hal["metode"] = metode_pilihan

        data_cerapan_hal["alat_standar"] = list(standar_pilihan)
        data_cerapan_hal["at_standar"] = ", ".join(standar_pilihan)

        st.session_state.uttp_saved_data = data_cerapan_hal

        st.markdown("---")

        
        if not daftar_rincian_hal:
            st.info(
                "Belum ada data pengujian. Isi dulu di menu "
                "'📝 Input Data Pengujian', lalu simpan."
            )
        else:
            opsi_alat_hal = []

            for index_alat, rincian_alat in enumerate(daftar_rincian_hal):
                label_alat_hal = (
                    f"{index_alat + 1}. "
                    f"{rincian_alat.get('nama_alat', 'Timbangan')}"
                    f" - {rincian_alat.get('merek', '')}"
                    f" - {rincian_alat.get('nomor_seri', '')}"
                )
                opsi_alat_hal.append((index_alat, label_alat_hal))

            peta_label_hal = {
                label: index_alat
                for index_alat, label in opsi_alat_hal
            }

            default_alat_hal = [
                label
                for index_alat, label in opsi_alat_hal
                if (
                    daftar_rincian_hal[index_alat].get("data_cerapan")
                    or {}
                )
            ]

            pilihan_label_hal = st.multiselect(
                "Pilih alat yang dicerapkan (sample)",
                options=[label for _, label in opsi_alat_hal],
                default=default_alat_hal,
                key="uttp_cerapan_pilih_alat_hal",
            )

            pilihan_index_hal = [
                peta_label_hal[label]
                for label in pilihan_label_hal
            ]

            st.caption(
                "Contoh: dari 10 timbangan, pilih 1, 2, 3 alat saja "
                "sebagai sample cerapan."
            )

            hasil_input_cerapan = {}

            for index_alat in pilihan_index_hal:
                rincian_alat = daftar_rincian_hal[index_alat]

                st.markdown("---")
                st.subheader(
                    f"Alat {index_alat + 1}: "
                    f"{rincian_alat.get('nama_alat', 'Timbangan')}"
                )
                st.caption(
                    f"Merek: {rincian_alat.get('merek', '-')} | "
                    f"Model: {rincian_alat.get('model_tipe', '-')} | "
                    f"No. Seri: {rincian_alat.get('nomor_seri', '-')} | "
                    f"Kapasitas: {rincian_alat.get('kapasitas', '-')} | "
                    f"Daya Baca: {rincian_alat.get('daya_baca', '-')} | "
                    f"Kelas: {rincian_alat.get('kelas', '-')}"
                )


                _, isi_cerapan_alat = render_input_cerapan_uttp(
                    index=index_alat,
                    nama_alat=rincian_alat.get("nama_alat", ""),
                    data_lama=rincian_alat,
                    tampilkan_checkbox=False,
                )

                hasil_input_cerapan[index_alat] = isi_cerapan_alat

            if st.button(
                "💾 Simpan Data Cerapan",
                type="primary",
                use_container_width=True,
                key="uttp_simpan_cerapan",
            ):
                for index_alat, isi_cerapan_alat in (
                    hasil_input_cerapan.items()
                ):
                    daftar_rincian_hal[index_alat][
                        "sample_cerapan"
                    ] = True
                    daftar_rincian_hal[index_alat][
                        "data_cerapan"
                    ] = isi_cerapan_alat

                data_cerapan_hal[
                    "daftar_rincian_uttp"
                ] = daftar_rincian_hal

                st.session_state.uttp_saved_data = data_cerapan_hal

                st.success(
                    "✅ Data cerapan disimpan. Lanjut ke menu "
                    "'📄 Preview & Generate Data' untuk membuat PDF."
                )

    
    # =========================================================
    # MODE RIWAYAT UTTP UMUM
    # =========================================================
    elif mode == "📚 Riwayat UTTP":

        st.header(
            "📚 Riwayat Pengujian UTTP"
        )

        try:
            daftar_riwayat = (
                ambil_riwayat_uttp_umum()
            )

            if not daftar_riwayat:
                st.info(
                    "Belum ada riwayat pengujian "
                    "UTTP Umum."
                )
                return

            # =================================================
            # PILIH DETAIL PENGUJIAN
            # =================================================
            opsi_pengujian = {}

            for pengujian in daftar_riwayat:

                detail = (
                    pengujian.get(
                        "data_pengujian"
                    )
                    or {}
                )

                label = (
                    f"{pengujian.get('tanggal_pengujian', '')}"
                    f" | "
                    f"{detail.get('pemilik', '')}"
                    f" | "
                    f"{pengujian.get('nomor_sertifikat', '')}"
                )

                if detail.get("subjenis_uttp_umum") == "Meter Air":
                    label += " | Meter Air"
                opsi_pengujian[
                    label
                ] = pengujian

            pilihan = st.selectbox(
                "Lihat Detail Pengujian",
                options=[
                    ""
                ] + list(
                    opsi_pengujian.keys()
                ),
                key="uttp_riwayat_pilih",
            )

            if pilihan:

                pengujian = (
                    opsi_pengujian[
                        pilihan
                    ]
                )

                detail = (
                    pengujian.get(
                        "data_pengujian"
                    )
                    or {}
                )

                st.subheader(
                    "Detail Pengujian"
                )

                col1, col2 = (
                    st.columns(2)
                )

                with col1:
                    st.write(
                        "**Pemilik:**",
                        detail.get(
                            "pemilik",
                            "-"
                        )
                    )

                    st.write(
                        "**Alamat:**",
                        detail.get(
                            "alamat",
                            "-"
                        )
                    )

                    st.write(
                        "**Tanggal Pengujian:**",
                        pengujian.get(
                            "tanggal_pengujian",
                            "-"
                        )
                    )

                    st.write(
                        "**Jenis Pengujian:**",
                        pengujian.get(
                            "jenis_pengujian",
                            "-"
                        )
                    )

                with col2:
                    st.write(
                        "**Nomor Sertifikat:**",
                        pengujian.get(
                            "nomor_sertifikat",
                            "-"
                        )
                    )

                    st.write(
                        "**Nomor Order:**",
                        pengujian.get(
                            "nomor_order",
                            "-"
                        )
                    )

                    st.write(
                        "**Penera:**",
                        pengujian.get(
                            "penera_1",
                            "-"
                        )
                    )

                    st.write(
                        "**Hasil:**",
                        pengujian.get(
                            "hasil",
                            "-"
                        )
                    )

                if detail.get("subjenis_uttp_umum") == "Meter Air":
                    st.write(f"**Standar:** Bejana Ukur Standar {detail.get('bejana_volume_nominal', '-')}")
                    st.write(f"**Berlaku sampai:** {pengujian.get('berlaku_sampai', '-')}")
                    st.caption(f"Status SKHP: {detail.get('status_skhp_uttp_meter_air', 'BELUM_TERBIT')}")

                st.markdown(
                    "### Daftar Rincian UTTP"
                )

                daftar_rincian = (
                    detail.get(
                        "daftar_rincian_uttp",
                        []
                    )
                    or []
                )

                if detail.get("subjenis_uttp_umum") == "Meter Air":
                    fields = [
                        ("no", "No."), ("nama_alat", "Nama Alat"),
                        ("merek", "Merek"), ("model_tipe", "Model / Tipe"),
                        ("nomor_seri", "Nomor Seri"),
                    ]
                    if detail.get("tampilkan_nomor_alat"):
                        fields.append(("nomor_alat", "Nomor Alat"))
                    fields.extend([
                        ("kapasitas", "Kapasitas (m³/h)"),
                        ("diameter", "Diameter (mm)"), ("kelas", "Kelas"),
                        ("hasil_cerapan", "Hasil Cerapan Unit"),
                    ])
                    st.dataframe(
                        pd.DataFrame([{label: item.get(k, "") for k, label in fields}
                                      for item in daftar_rincian]),
                        use_container_width=True, hide_index=True,
                    )
                    status_ma = detail.get("status_skhp_uttp_meter_air") or "BELUM_TERBIT"
                    if str(status_ma).startswith("DIPROSES"):
                        st.warning("Pengujian sedang diproses atau belum selesai. Periksa Supabase sebelum melanjutkan.")
                        return
                    render_unduh_skhp_riwayat_meter_air_uttp(pengujian)
                    col_edit_ma, col_baru_ma = st.columns(2)
                    with col_edit_ma:
                        label_edit = ("✏️ Edit Pengujian" if status_ma == "TERBIT"
                                      else "✏️ Edit / Terbitkan SKHP")
                        st.button(label_edit, type="primary", use_container_width=True,
                            key=f"uttp_ma_edit_{pengujian['id']}",
                            on_click=gunakan_data_lama_untuk_edit_uttp, args=(pengujian,))
                    with col_baru_ma:
                        st.button("➕ Pengujian Baru", use_container_width=True,
                            key=f"uttp_ma_baru_{pengujian['id']}",
                            on_click=gunakan_riwayat_untuk_pengujian_baru_uttp, args=(pengujian,))
                    return

                if daftar_rincian:

                    df_rincian = pd.DataFrame(
                        daftar_rincian
                    )

                    df_rincian = df_rincian.drop(
                        columns=[
                            "_uttp_id",
                            "tanpa_daya_baca",
                            "nilai_n",
                        ],
                        errors="ignore",
                    )

                    st.dataframe(
                        df_rincian,
                        use_container_width=True,
                        hide_index=True,
                    )
    
                st.markdown("---")

                col_edit, col_baru = st.columns(2)
                
                # =========================================================
                # EDIT PENGUJIAN
                # =========================================================
                with col_edit:
                    if st.button(
                        "✏️ Edit Pengujian",
                        type="primary",
                        use_container_width=True,
                        key=(
                            "uttp_edit_riwayat_"
                            f"{pengujian.get('id')}"
                        ),
                    ):
                        gunakan_data_lama_untuk_edit_uttp(
                            pengujian
                        )
                
                        st.rerun()
                
                
                # =========================================================
                # PENGUJIAN BARU DARI RIWAYAT
                # =========================================================
                with col_baru:
                    if st.button(
                        "➕ Pengujian Baru",
                        use_container_width=True,
                        key=(
                            "uttp_baru_riwayat_"
                            f"{pengujian.get('id')}"
                        ),
                    ):
                        gunakan_riwayat_untuk_pengujian_baru_uttp(
                            pengujian
                        )
                
                        st.rerun()
        except Exception as exc:
            st.error(
                "Gagal membaca riwayat UTTP: "
                f"{exc}"
            )

            st.code(
                traceback.format_exc()
            )
if __name__ == "__main__":
    run()
