import traceback
import json
from copy import deepcopy
from uuid import uuid4
from math import isclose, isfinite
from numbers import Real
from typing import Mapping
from datetime import date, datetime
from pathlib import Path
from supabase import create_client
import pandas as pd
import streamlit as st
from modules.utils_supabase import ambil_semua_baris
# TUM_PAGINATION_TERPADU_V1
from modules.tangki_ukur_mobil.cerapan_tangki_ukur_mobil_generator import (
    generate_cerapan_tangki_ukur_mobil_pdf
)
from modules.tangki_ukur_mobil.sertifikat_tangki_ukur_mobil_generator import (
    generate_sertifikat_tangki_ukur_mobil_pdf
)


# =========================================================
# KONFIGURASI
# =========================================================
MODE_INPUT = "📝 Input Data Pengujian"
MODE_PREVIEW = "📄 Preview Data"
MODE_HISTORY = "📚 Riwayat TUM"

OUTPUT_DIR = Path("output/tangki_ukur_mobil")

JENIS_PENGUJIAN_OPTIONS = [
    "Tera",
    "Tera Ulang",
    "Lainnya"
]
LOKASI_OPTIONS = ["Dalam Kantor", "Perusahaan"]

NAMA_KOMPARTEMEN = ["I", "II", "III", "IV"]


# =========================================================
# CERAPAN PERHITUNGAN TUM (TAHAP 1)
# Acuan: sheet MTU, Excel Cerapan TUM 24 KL (24 Juli 2026).
# Fungsi hitung_cerapan_tum dipanggil terpisah per kompartemen.
# Mesin perhitungan; UI berada di bagian CERAPAN PERHITUNGAN TUM (TAHAP 2).
# =========================================================
SUHU_BEJANA = tuple(f"{kolom}{baris}" for baris in range(27, 33)
                    for kolom in ("I", "J", "K"))
SUHU_TUM = ("U27", "U28", "U29")
VOLUME_RUANG_KOSONG = ("AK27", "AK28", "AK29", "AK30", "AK31")

# Label sel sesuai lembar MTU, satuan dari konteks perhitungan.
INPUT_WAJIB = {
    "Y15": "Koefisien muai kubik bahan TUM (gm, /°C)",
    "Y16": "Koefisien muai kubik bejana standar (gs, /°C)",
    "AC35": "Volume yang ditakar (L)",
    "AB27": "Volume keluar untuk uji kepekaan (L)",
    "AE29": "Volume masuk untuk uji kepekaan (L)",
    "AH27": "Tinggi salib sebelum/atas pembacaan indeks (mm)",
    "AH28": "Tinggi salib pada indeks acuan (mm)",
    "AH29": "Tinggi salib sesudah/bawah pembacaan indeks (mm)",
    "AE33": "t2 awal (mm)",
    "R64": "Isi cairan yang tertinggal (L)",
}
INPUT_OPSIONAL = {
    **{sel: "Suhu bejana standar (°C)" for sel in SUHU_BEJANA},
    **{sel: "Suhu TUM (°C)" for sel in SUHU_TUM},
    **{
        sel: "Volume penakaran ruang kosong (L)"
        for sel in VOLUME_RUANG_KOSONG
    },
    "I8": "Merek/buatan (referensi identitas pada Excel)",
    "D27": "Catatan volume bejana standar baris 27",
    "D28": "Catatan volume bejana standar baris 28",
    "D29": "Catatan volume bejana standar baris 29",
    "U53": "Penyebut yang ditulis pada tampilan bagian c (bukan rumus AC52)",
    "AI66": "T yang ditulis manual pada sisi kanan kontrol tinggi (mm)",
}
# Minimal satu suhu numerik dari setiap kelompok wajib tersedia.
SEL_INPUT = frozenset(INPUT_WAJIB) | frozenset(INPUT_OPSIONAL)
VERSI_RUMUS = "MTU-2026-07-24-v1"
VERSI_RUMUS_DINAMIS = "MTU-2026-07-24-v2"
TUM_PENAKARAN_MIN = 1
TUM_PENAKARAN_MAX = 10
TUM_PENAKARAN_JUMLAH = "jumlah_baris_penakaran"
TUM_PENAKARAN_TAMBAHAN = "penakaran_tambahan"
TUM_KOEF_DEFAULT = {"Y15": "0,0000335", "Y16": "0,0000447"}


class KesalahanCerapanTUM(ValueError):
    """Input belum lengkap atau membuat hasil Excel tidak terdefinisi."""


def _kosong(nilai):
    return nilai is None or (isinstance(nilai, str) and not nilai.strip())


def _angka(nilai, sel):
    # Tidak mengubah teks pengukuran menjadi angka secara diam-diam.
    if isinstance(nilai, bool) or not isinstance(nilai, Real):
        raise KesalahanCerapanTUM(f"{sel}: masukkan angka yang valid.")
    try:
        angka = float(nilai)
    except (OverflowError, ValueError) as error:
        raise KesalahanCerapanTUM(f"{sel}: angka di luar jangkauan.") from error
    if not isfinite(angka):
        raise KesalahanCerapanTUM(f"{sel}: angka harus berhingga.")
    return angka


def _rata_rata(data, daftar_sel, nama):
    # Excel AVERAGE mengabaikan sel kosong. Teks yang bukan kosong ditolak
    # sebagai kesalahan input agar tidak ada pengukuran yang hilang diam-diam.
    nilai = [_angka(data[sel], sel) for sel in daftar_sel
             if not _kosong(data.get(sel))]
    if not nilai:
        raise KesalahanCerapanTUM(f"{nama}: minimal satu suhu harus diisi.")
    return sum(nilai) / len(nilai)


def massa_jenis_air(suhu_c):
    """Polinomial Excel L33/X33, suhu °C, nilai numerik dalam kg/m³.

    Lembar sumber memberi label kg/dm³, tetapi angka sekitar 995,6
    merupakan skala kg/m³. CTL tetap identik karena memakai rasio.
    """
    t = _angka(suhu_c, "Suhu")
    try:
        rho = (999.8395639 + 0.0679829989 * t - 0.009106025564 * t**2
               + 0.0001005272999 * t**3 - 0.000001126713526 * t**4
               + 0.000000006591795606 * t**5)
    except OverflowError as error:
        raise KesalahanCerapanTUM("Suhu di luar jangkauan perhitungan.") from error
    if not isfinite(rho) or rho <= 0:
        raise KesalahanCerapanTUM("Massa jenis tidak valid; periksa suhu.")
    return rho


def hitung_cerapan_tum(data_input: Mapping) -> dict:
    """Hitung satu kompartemen mengikuti rumus Excel tanpa pembulatan antara."""
    if not isinstance(data_input, Mapping):
        raise KesalahanCerapanTUM("Input harus berupa mapping/dict sel Excel.")
    dinamis = TUM_PENAKARAN_JUMLAH in data_input
    asing = set(data_input) - SEL_INPUT - {TUM_PENAKARAN_JUMLAH, TUM_PENAKARAN_TAMBAHAN}
    if asing:
        raise KesalahanCerapanTUM(
            "Sel bukan input atau tidak dikenal: " + ", ".join(sorted(map(str, asing)))
        )

    c = {sel: None for sel in sorted(SEL_INPUT)}
    c.update({key: value for key, value in data_input.items() if key in SEL_INPUT})
    jumlah = data_input.get(TUM_PENAKARAN_JUMLAH, 3)
    if (type(jumlah) is not int or not TUM_PENAKARAN_MIN <= jumlah <= TUM_PENAKARAN_MAX
            or (not dinamis and TUM_PENAKARAN_TAMBAHAN in data_input)):
        raise KesalahanCerapanTUM("Jumlah baris penakaran tidak valid.")
    extra = data_input.get(TUM_PENAKARAN_TAMBAHAN, [])
    if not isinstance(extra, list) or len(extra) != max(0, jumlah-3):
        raise KesalahanCerapanTUM("Jumlah data tambahan penakaran tidak sesuai.")
    extra_bersih = []
    for i, row in enumerate(extra, 4):
        if not isinstance(row, Mapping) or set(row) != {"volume", "ts", "tm"}:
            raise KesalahanCerapanTUM(f"Baris penakaran {i}: struktur data tidak valid.")
        volume = row["volume"]
        if not _kosong(volume) and not isinstance(volume, str):
            volume = _angka(volume, f"Volume baris {i}")
        extra_bersih.append({
            "volume": None if _kosong(volume) else volume,
            "ts": None if _kosong(row["ts"]) else _angka(row["ts"], f"Suhu bejana baris {i}"),
            "tm": None if _kosong(row["tm"]) else _angka(row["tm"], f"Suhu TUM baris {i}"),
        })
    if dinamis and jumlah < 3:
        for baris in range(27 + jumlah, 30):
            if any(not _kosong(c[f"{col}{baris}"]) for col in ("D", "I", "U")):
                raise KesalahanCerapanTUM("Baris penakaran yang dihapus masih memiliki data.")

    for sel, label in INPUT_WAJIB.items():
        if _kosong(c[sel]):
            raise KesalahanCerapanTUM(f"{sel}: {label} belum diisi.")
        c[sel] = _angka(c[sel], sel)

    for sel in (*SUHU_BEJANA, *SUHU_TUM, *VOLUME_RUANG_KOSONG, "U53", "AI66"):
        if not _kosong(c[sel]):
            c[sel] = _angka(c[sel], sel)
        else:
            c[sel] = None

    for sel in ("I8", "D27", "D28", "D29"):
        nilai = c[sel]
        if _kosong(nilai):
            c[sel] = None
        elif not isinstance(nilai, str):
            c[sel] = _angka(nilai, sel)

    for sel in ("AC35",):
        if c[sel] <= 0:
            raise KesalahanCerapanTUM(f"{sel}: volume harus lebih dari nol.")
    for sel in ("Y15", "Y16", "AB27", "AE29", "AH27", "AH28", "AH29",
                "AE33", "R64", *VOLUME_RUANG_KOSONG, "U53", "AI66"):
        if c[sel] is not None and c[sel] < 0:
            raise KesalahanCerapanTUM(f"{sel}: nilai tidak boleh negatif.")

    # Referensi identitas dan volume pada tabel awal.
    c["I10"] = 0.0 if c["I8"] is None else c["I8"]
    c["AF9"] = c["I10"]
    for baris in (27, 28, 29):
        asal = c[f"D{baris}"]
        c[f"P{baris}"] = 0.0 if asal is None else asal

    # Kepekaan dan suhu rata-rata.
    c["AE31"] = c["AH27"] - c["AH29"]
    c["AE32"] = c["AB27"] + c["AE29"]
    if c["AE32"] <= 0:
        raise KesalahanCerapanTUM("AE32: total volume uji kepekaan harus > 0 L.")
    if c["AE31"] <= 0:
        raise KesalahanCerapanTUM("AE31: AH27 harus lebih besar dari AH29.")
    # Rata-rata aritmetika semua suhu terisi, seperti AVERAGE Excel.
    # Baris tambahan tidak mengubah referensi sel asli.
    suhu = {**c}
    ts_extra = tuple(f"ts_extra_{i}" for i in range(len(extra_bersih)))
    tm_extra = tuple(f"tm_extra_{i}" for i in range(len(extra_bersih)))
    for i, row in enumerate(extra_bersih):
        suhu[ts_extra[i]] = row["ts"]
        suhu[tm_extra[i]] = row["tm"]
    c["I33"] = _rata_rata(suhu, (*SUHU_BEJANA, *ts_extra), "Suhu bejana standar")
    c["L33"] = massa_jenis_air(c["I33"])
    c["U33"] = _rata_rata(suhu, (*SUHU_TUM, *tm_extra), "Suhu TUM")
    c["X33"] = massa_jenis_air(c["U33"])

    # Excel memperlakukan sel kosong AK27:AK31 sebagai nol ketika dijumlahkan.
    def ak(sel):
        return 0.0 if c[sel] is None else c[sel]
    if all(
        c[sel] is None
        for sel in VOLUME_RUANG_KOSONG
    ):
        raise KesalahanCerapanTUM(
            "Minimal satu volume penakaran ruang kosong harus diisi."
        )
    c["AM33"] = ak("AK27") + ak("AK28") + ak("AK29") + ak("AK30") + ak("AK31")

    # Koreksi volume: rumus AC36 sampai AD42.
    c["AC36"] = c["L33"] / c["X33"]
    c["AC37"] = 1 + c["Y16"] * (c["I33"] - 28) + c["Y15"] * (28 - c["U33"])
    c["AC38"] = c["AC35"] * c["AC36"] * c["AC37"]
    c["AC39"] = c["AC35"]
    c["AC40"] = c["AC38"] - c["AC39"]
    c["AD41"] = -c["AC40"]
    c["AD42"] = c["AC40"] + c["AD41"]

    # Posisi indeks dari bibir lubang (a) dan dasar TUM (b).
    c["V44"] = c["AH29"]
    c["AC44"] = c["AH27"]
    c["U46"] = c["AD42"]
    c["Q47"] = c["AH28"]
    c["X47"] = c["AH27"]
    c["AB47"] = c["AH29"]
    c["U48"] = c["AE32"]
    c["AF47"] = c["Q47"] + (c["U46"] / c["U48"]) * (c["X47"] - c["AB47"])
    c["R49"] = c["AE33"] + c["AH28"] - c["AF47"]

    # Sel pembantu asli.
    c["AU48"] = c["R49"] + c["AF47"]
    c["AU49"] = c["AE33"] + c["AH28"]
    c["AU50"] = c["AH28"] - c["AF47"]
    c["AU51"] = c["AE33"] + c["AU50"]

    # Kepekaan di sekitar indeks (c).
    c["S51"] = c["AH27"]
    c["X51"] = c["AH29"]
    c["AC52"] = c["AE31"] / c["AE32"]

    # Sel pembantu asli (bukan pengganti kepekaan AC52).
    c["AU58"] = 1 / 0.68
    c["AV57"] = c["U46"] / c["AU58"]
    c["AV53"] = c["Q47"] + c["AV57"]

    # Perubahan deformasi (d). S56 mengikuti S55 sesuai rumus Excel.
    c["S55"] = c["AH28"]
    c["S56"] = c["S55"]
    c["O58"] = c["S56"]
    c["S58"] = c["S55"]
    c["Z58"] = c["AC52"]
    c["AD58"] = (c["O58"] - c["S58"]) * (1 / c["AC52"])
    c["AJ58"] = (0.1 / 100) * c["AC39"]

    # Interpolasi volume ruang kosong (e), bukan total AM33.
    c["V60"] = c["AF47"]
    c["Z60"] = c["AH29"]
    c["R61"] = ak("AK30")
    c["AD61"] = ak("AK29")
    c["V62"] = c["AH28"]
    c["Z62"] = c["Z60"]
    if c["V62"] == c["Z62"]:
        raise KesalahanCerapanTUM("AG61: AH28 dan AH29 tidak boleh sama (pembagi nol).")
    c["AG61"] = c["R61"] + ((c["V60"] - c["Z60"]) / (c["V62"] - c["Z62"])) * c["AD61"]
    c["AN61"] = (0.75 / 100) * c["AC39"]

    # Isi cairan tertinggal (f) dan kontrol tinggi TUM (g).
    c["AB64"] = (0.05 / 100) * c["AC39"]
    c["R66"] = c["AE33"] + c["AH28"]
    c["Z66"] = c["R49"] + c["AF47"]

    for sel, nilai in c.items():
        if isinstance(nilai, Real) and not isfinite(nilai):
            raise KesalahanCerapanTUM(f"{sel}: hasil tidak berhingga; periksa input.")

    peringatan = [
        "AD41 = -AC40 membuat selisih AD42 selalu nol; bukan bukti koreksi aktual.",
        "S56 = S55 membuat perubahan deformasi AD58 selalu nol; bukan hasil ukur independen.",
        "Volume seharusnya AC39 disamakan dengan volume ditakar AC35 seperti Excel.",
        "Ruang kosong AM33 (total penakaran) dan AG61 (interpolasi bagian e) berbeda konsep. "
        "Pemetaan AG61 ke cerapan teknis perlu diperiksa sebelum produksi.",
    ]
    if not c["AH29"] < c["AH28"] <= c["AH27"]:
        peringatan.append("AH28 berada di luar rentang salib AH29–AH27.")
    if c["U53"] is not None and not isclose(c["U53"], c["AE32"], rel_tol=0, abs_tol=1e-9):
        peringatan.append("U53 (angka yang tertulis di tampilan bagian c) berbeda dari AE32 "
                          "(penyebut AC52 yang benar-benar dipakai rumus).")
    if c["AI66"] is not None and not isclose(c["AI66"], c["Z66"], rel_tol=0, abs_tol=1e-9):
        peringatan.append("T manual AI66 berbeda dari hasil kontrol tinggi Z66.")
    if c["AC37"] <= 0:
        peringatan.append("CTS tidak positif; periksa suhu dan koefisien muai.")
    if c["AG61"] < 0:
        peringatan.append("Hasil interpolasi ruang kosong negatif; periksa pembacaan.")

    hasil = {
        "suhu_bejana_rata_c": c["I33"],
        "suhu_tum_rata_c": c["U33"],
        "massa_jenis_bejana_kg_m3": c["L33"],
        "massa_jenis_tum_kg_m3": c["X33"],
        "delta_kepekaan_mm": c["AE31"],
        "volume_uji_kepekaan_l": c["AE32"],
        "volume_ditakar_l": c["AC35"],
        "CTL": c["AC36"],
        "CTS": c["AC37"],
        "volume_terkoreksi_l": c["AC38"],
        "volume_seharusnya_l": c["AC39"],
        "koreksi_l": c["AC40"],
        "koreksi_ditambahkan_l": c["AD41"],
        "selisih_l": c["AD42"],
        "t1_mm": c["AF47"],
        "t2_mm": c["R49"],
        "kepekaan_mm_per_l": c["AC52"],
        "deformasi_l": c["AD58"],
        "bkd_deformasi_l": c["AJ58"],
        "ruang_kosong_total_penakaran_l": c["AM33"],
        "ruang_kosong_interpolasi_l": c["AG61"],
        "bkd_ruang_kosong_l": c["AN61"],
        "cairan_tertinggal_l": c["R64"],
        "bkd_cairan_tertinggal_l": c["AB64"],
        "kontrol_tinggi_1_mm": c["R66"],
        "kontrol_tinggi_2_mm": c["Z66"],
        "selisih_kontrol_tinggi_mm": c["Z66"] - c["R66"],
        "T_mm": c["Z66"],
    }
    # Kunci sama dengan data teknis pada aplikasi TUM saat ini. Hanya isian
    # yang berasal dari perhitungan; t3/t4/D/P/Q/S tetap milik cerapan kedua.
    teknis = {
        "t1": c["AF47"], "t2": c["R49"], "T": c["Z66"],
        "kepekaan": c["AC52"],
        "ruang_kosong": c["AG61"],
    }
    return {
        "versi_rumus": VERSI_RUMUS_DINAMIS if dinamis else VERSI_RUMUS,
        "input": {
            **{sel: c[sel] for sel in sorted(SEL_INPUT)},
            **({TUM_PENAKARAN_JUMLAH: jumlah, TUM_PENAKARAN_TAMBAHAN: extra_bersih} if dinamis else {}),
        },
        "hasil_perhitungan": hasil,
        "data_teknis": teknis,
        "sel_excel": c,
        "peringatan": peringatan,
    }

# =========================================================
# SUPABASE TANGKI UKUR MOBIL
# =========================================================
def _tum_json_obj(value):
    """Supabase JSON/JSONB lazimnya dict; dukung juga data lama berupa JSON teks."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _tum_data_siap_db(data):
    """Validasi dan salin seluruh snapshot sebelum operasi tulis apa pun."""
    if not isinstance(data, dict) or not data:
        raise ValueError("Data Tangki Ukur Mobil belum tersedia.")
    if data.get("_tum_riwayat_warning"):
        raise ValueError("Riwayat cerapan perlu diperiksa dan disimpan ulang melalui Input Data.")
    mode = data.get("mode_cerapan_tum", TUM_MODE_CERAPAN_MANUAL)
    if mode not in (TUM_MODE_CERAPAN_EXCEL, TUM_MODE_CERAPAN_MANUAL):
        raise ValueError("Mode cerapan TUM tidak dikenal.")
    if mode == TUM_MODE_CERAPAN_MANUAL and data.get("cerapan_perhitungan"):
        raise ValueError("Cerapan perhitungan tidak boleh dibuang dalam mode manual.")
    errors = validasi_data_tum(data)
    if errors:
        raise ValueError("; ".join(errors))
    try:
        n = int(data.get("jumlah_kompartemen", 1))
        units = data["data_kompartemen"]
        nominal = data["isi_nominal_list"]
        if not 1 <= n <= len(NAMA_KOMPARTEMEN) or not isinstance(units, list) or len(units) != n:
            raise ValueError("Jumlah data teknis harus sesuai jumlah kompartemen (1–4).")
        if mode == TUM_MODE_CERAPAN_EXCEL:
            if (not isinstance(nominal, list) or len(nominal) != n
                    or any(not isfinite(safe_float(x)) or safe_float(x) <= 0 for x in nominal)):
                raise ValueError("Isi nominal harus positif untuk setiap kompartemen.")
            siap = _tum_siapkan_cerapan_perhitungan_pdf(data)
            for unit in units:
                for key in (*TUM_TEKNIS_OTOMATIS, *TUM_TEKNIS_MANUAL):
                    val = unit.get(key)
                    if isinstance(val, bool) or not isinstance(val, Real) or not isfinite(val) or val < 0:
                        raise ValueError(f"Kompartemen {unit.get('kompartemen')}: {key} harus angka valid dan tidak negatif.")
        else:
            siap = deepcopy(data)
        siap["mode_cerapan_tum"] = mode
        siap["cerapan_perhitungan"] = siap.get("cerapan_perhitungan") or {}
        # Pastikan kompatibel dengan JSONB, termasuk larangan NaN/Infinity.
        json.dumps(siap, ensure_ascii=False, allow_nan=False)
    except (TypeError, KeyError, OverflowError) as exc:
        raise ValueError(f"Data TUM tidak lengkap atau tidak valid: {exc}") from exc
    return siap


def get_supabase_tum():
    url = st.secrets["SUPABASE_URL"]
    key = st.secrets["SUPABASE_KEY"]

    return create_client(
        url,
        key
    )

# =========================================================
# SIMPAN / UPDATE MASTER PERUSAHAAN TUM
# =========================================================
def simpan_atau_update_perusahaan_tum(
    supabase,
    nama_perusahaan,
    alamat,
):
    """
    Aturan standar SMART METRO:

    1. Perusahaan belum ada
       → INSERT perusahaan baru.

    2. Perusahaan sudah ada dan alamat berubah
       → UPDATE alamat.

    3. Perusahaan sudah ada dan alamat sama
       → gunakan perusahaan_id lama.

    Berlaku untuk:
    - perusahaan dari daftar;
    - perusahaan input manual.
    """

    nama_perusahaan = str(
        nama_perusahaan
        or ""
    ).strip()

    alamat = str(
        alamat
        or ""
    ).strip()

    # =====================================================
    # VALIDASI
    # =====================================================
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

        payload_update = {}

        # =================================================
        # NAMA BERUBAH
        # =================================================
        if nama_perusahaan != nama_lama:
            payload_update[
                "nama_perusahaan"
            ] = nama_perusahaan

        # =================================================
        # ALAMAT BERUBAH
        # =================================================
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
    # PERUSAHAAN BARU → INSERT
    # =====================================================
    response_insert = (
        supabase
        .table("perusahaan")
        .insert({
            "nama_perusahaan": (
                nama_perusahaan
            ),
            "alamat": (
                alamat
            ),
        })
        .execute()
    )

    if not response_insert.data:
        raise RuntimeError(
            "Perusahaan baru gagal disimpan "
            "ke Supabase."
        )

    return (
        response_insert
        .data[0]["id"]
    )
# =========================================================
# PECAH TIPE / NOMOR SERI TANGKI
# =========================================================
def pecah_tipe_nomor_seri_tum(
    value
):
    text = str(
        value
        or ""
    ).strip()

    if not text:
        return "", ""

    parts = [
        part.strip()
        for part in text.split("/")
        if part.strip()
    ]

    if len(parts) >= 2:
        tipe = parts[0]

        nomor_seri = " / ".join(
            parts[1:]
        )

        return (
            tipe,
            nomor_seri
        )

    # Jika user tidak memakai tanda "/"
    # simpan teks yang sama agar identitas
    # master tetap tidak kosong.
    return (
        text,
        text
    )


# =========================================================
# CARI / BUAT MASTER TANGKI UKUR MOBIL
# =========================================================
def get_or_create_master_tum(
    supabase,
    perusahaan_id,
    data,
    sedang_edit=False,
):
    """
    1 Tangki Ukur Mobil = 1 master UTTP.

    Identitas utama:
    perusahaan_id
    + jenis_uttp
    + nomor_seri

    Jika master sudah dikenal dari riwayat/edit,
    prioritaskan _uttp_id.
    """

    jenis_uttp = (
        "Tangki Ukur Mobil"
    )

    merek = str(
        data.get(
            "merek_tangki",
            ""
        )
        or ""
    ).strip()

    tipe_no_seri = str(
        data.get(
            "tipe_no_seri_tangki",
            ""
        )
        or ""
    ).strip()

    (
        tipe,
        nomor_seri
    ) = pecah_tipe_nomor_seri_tum(
        tipe_no_seri
    )

    isi_nominal_list = data.get(
        "isi_nominal_list",
        []
    )
    
    if isinstance(
        isi_nominal_list,
        list
    ):
        kapasitas = sum(
            safe_float(nilai)
            for nilai in isi_nominal_list
        )
    else:
        kapasitas = safe_float(
            data.get(
                "isi_nominal",
                0
            )
        )
    jumlah_kompartemen = int(
        data.get(
            "jumlah_kompartemen",
            1
        )
        or 1
    )
    
    if jumlah_kompartemen < 1:
        jumlah_kompartemen = 1
    
    if jumlah_kompartemen > 4:
        jumlah_kompartemen = 4
    # =====================================================
    # VALIDASI MASTER
    # =====================================================
    if not merek:
        raise ValueError(
            "Merek Tangki belum diisi."
        )

    if not tipe_no_seri:
        raise ValueError(
            "Tipe / Nomor Seri Tangki belum diisi."
        )

    if not nomor_seri:
        raise ValueError(
            "Nomor seri Tangki tidak ditemukan."
        )

    if kapasitas <= 0:
        raise ValueError(
            "Isi nominal Tangki harus lebih besar dari 0."
        )

    # =====================================================
    # PAYLOAD MASTER UTTP
    # =====================================================
    payload_uttp = {
        "perusahaan_id": (
            perusahaan_id
        ),

        "jenis_uttp": (
            jenis_uttp
        ),

        "merk": (
            merek
        ),

        "tipe": (
            tipe
        ),

        "nomor_seri": (
            nomor_seri
        ),

        "kapasitas": (
            kapasitas
        ),

        "satuan_kapasitas": (
            "L"
        ),
        "jumlah_kompartemen": (
            jumlah_kompartemen
        ),

        # Lokasi master alat,
        # bukan lokasi kegiatan pengujian.
        "lokasi": (
            "Perusahaan"
        ),

        "status": (
            "aktif"
        ),
    }

    # =====================================================
    # PRIORITAS MASTER YANG SUDAH DIKENAL
    # Untuk Edit / Pengujian Baru dari Riwayat
    # =====================================================
    uttp_id_lama = (
        data.get(
            "_uttp_id"
        )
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

    if uttp_id_lama is not None:
        response_update = (
            supabase
            .table("uttp")
            .update(payload_uttp)
            .eq("id", uttp_id_lama)
            .eq("perusahaan_id", perusahaan_id)
            .eq("jenis_uttp", jenis_uttp)
            .execute()
        )

        if response_update.data:
            return uttp_id_lama, False

        if not sedang_edit:
            raise RuntimeError(
                "Master Tangki Ukur Mobil lama "
                "tidak ditemukan atau tidak sesuai dengan perusahaan."
            )

        master_lama = (
            supabase
            .table("uttp")
            .select("perusahaan_id")
            .eq("id", uttp_id_lama)
            .eq("jenis_uttp", jenis_uttp)
            .limit(1)
            .execute()
        )

        if not master_lama.data:
            raise RuntimeError(
                "Master Tangki Ukur Mobil lama tidak ditemukan."
            )

        if master_lama.data[0]["perusahaan_id"] == perusahaan_id:
            raise RuntimeError(
                "Master Tangki Ukur Mobil lama gagal diperbarui."
            )

    # =====================================================
    # CARI MASTER BERDASARKAN IDENTITAS
    # =====================================================
    response_existing = (
        supabase
        .table("uttp")
        .select(
            "id"
        )
        .eq(
            "perusahaan_id",
            perusahaan_id
        )
        .eq(
            "jenis_uttp",
            jenis_uttp
        )
        .eq(
            "nomor_seri",
            nomor_seri
        )
        .limit(1)
        .execute()
    )

    # =====================================================
    # SUDAH ADA → UPDATE MASTER
    # =====================================================
    if response_existing.data:

        uttp_id = (
            response_existing
            .data[0]["id"]
        )

        response_update = (
            supabase
            .table("uttp")
            .update(
                payload_uttp
            )
            .eq(
                "id",
                uttp_id
            )
            .execute()
        )

        if not response_update.data:
            raise RuntimeError(
                "Master Tangki Ukur Mobil "
                "gagal diperbarui."
            )

        return (
            uttp_id,
            False
        )

    # =====================================================
    # BELUM ADA → INSERT MASTER BARU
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
            "Master Tangki Ukur Mobil "
            "gagal disimpan."
        )

    return (
        response_insert
        .data[0]["id"],
        True
    )
# =========================================================
# SIMPAN / UPDATE PENGUJIAN TUM KE SUPABASE
# =========================================================
def simpan_pengujian_tum_ke_supabase(
    data
):
    """
    DATA BARU
    ---------
    perusahaan      → INSERT / UPDATE
    uttp             → INSERT / UPDATE master TUM
    pengujian        → INSERT
    pengujian_uttp   → INSERT

    EDIT
    ----
    perusahaan      → UPDATE bila berubah
    uttp             → UPDATE master lama
    pengujian        → UPDATE
    pengujian_uttp   → UPDATE
    """

    data = _tum_data_siap_db(data)
    supabase = get_supabase_tum()

    # =====================================================
    # STATUS EDIT
    # =====================================================
    edit_session = st.session_state.get("tum_edit_pengujian_id")
    edit_data = data.get("_edit_pengujian_id")
    edit_id = edit_session if edit_session is not None else edit_data
    if edit_id is not None:
        try:
            if isinstance(edit_id, bool) or not float(edit_id).is_integer() or int(float(edit_id)) <= 0:
                raise ValueError("ID harus bilangan bulat positif.")
            edit_id = int(float(edit_id))
            if edit_data is not None and int(float(edit_data)) != edit_id:
                raise ValueError("ID form dan riwayat berbeda.")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("ID pengujian yang akan diedit tidak valid.") from exc

    sedang_edit = (
        edit_id is not None
    )

    # =====================================================
    # DATA UTAMA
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

    nama_penera_1 = str(
        data.get(
            "nama_penera_1",
            data.get(
                "nama_penera",
                ""
            )
        )
        or ""
    ).strip()

    nama_penera_2 = str(
        data.get(
            "nama_penera_2",
            ""
        )
        or ""
    ).strip()

    # Untuk dokumen TUM yang disimpan/final,
    # default hasil = SAH.
    hasil_akhir = str(
        data.get(
            "hasil_akhir",
            data.get(
                "hasil",
                "SAH"
            )
        )
        or "SAH"
    ).strip()

    data_kompartemen = (
        data.get(
            "data_kompartemen",
            []
        )
        or []
    )

    # =====================================================
    # VALIDASI
    # =====================================================
    if not pemilik:
        raise ValueError(
            "Nama pemilik / perusahaan belum diisi."
        )

    if not alamat:
        raise ValueError(
            "Alamat perusahaan belum diisi."
        )

    if not nomor_sertifikat:
        raise ValueError(
            "Nomor sertifikat belum diisi."
        )

    if not nomor_order:
        raise ValueError(
            "Nomor order belum diisi."
        )

    if not nama_penera_1:
        raise ValueError(
            "Penera 1 belum dipilih."
        )

    if not data_kompartemen:
        raise ValueError(
            "Data kompartemen belum tersedia."
        )

    # =====================================================
    # CEK DUPLIKAT NOMOR SERTIFIKAT
    #
    # Saat Edit:
    # nomor sertifikat milik dirinya sendiri
    # tidak dianggap duplikat.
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
    # JIKA EDIT → PASTIKAN DATA LAMA BENAR-BENAR TUM
    # =====================================================
    anchor = None
    relasi_lama = []
    header_edit_berhasil = False
    relasi_edit_berhasil = False
    if sedang_edit:

        response_anchor = (
            supabase
            .table("pengujian")
            .select("*")
            .eq(
                "id",
                edit_id
            )
            .limit(1)
            .execute()
        )

        if not response_anchor.data:
            raise RuntimeError(
                "Pengujian Tangki Ukur Mobil "
                "yang akan diedit tidak ditemukan."
            )

        anchor = (
            response_anchor.data[0]
        )

        detail_anchor = _tum_json_obj(anchor.get("data_pengujian"))

        schema_anchor = str(
            detail_anchor.get(
                "schema_tum",
                ""
            )
            or ""
        ).strip()

        if schema_anchor != "1":
            raise RuntimeError(
                "Data yang dipilih bukan pengujian "
                "Tangki Ukur Mobil struktur baru."
            )
        if (detail_anchor.get("mode_cerapan_tum") == TUM_MODE_CERAPAN_EXCEL
                and data["mode_cerapan_tum"] != TUM_MODE_CERAPAN_EXCEL):
            raise ValueError("Pengujian dengan cerapan Excel tidak boleh ditimpa oleh mode manual.")
        # Jangan memperbarui UTTP yang berbeda dari pengujian yang diedit.
        anchor_uttp = anchor.get("uttp_id")
        if anchor_uttp is not None:
            if data.get("_uttp_id") is not None and str(data["_uttp_id"]) != str(anchor_uttp):
                raise ValueError("Master UTTP tidak sesuai dengan pengujian yang akan diedit.")
            data["_uttp_id"] = anchor_uttp
        relasi_lama = (
            supabase.table("pengujian_uttp").select("*")
            .eq("pengujian_id", edit_id).order("id").execute().data or []
        )
        if len(relasi_lama) > 1:
            raise RuntimeError("Terdapat lebih dari satu relasi TUM. Periksa riwayat database sebelum edit.")
        if relasi_lama:
            lama = _tum_json_obj(relasi_lama[0].get("data_detail"))
            if (lama.get("mode_cerapan_tum") == TUM_MODE_CERAPAN_EXCEL or lama.get("cerapan_perhitungan")) and data["mode_cerapan_tum"] != TUM_MODE_CERAPAN_EXCEL:
                raise ValueError("Cerapan Excel lama tidak boleh dihapus melalui mode manual.")
            if anchor_uttp is None:
                data["_uttp_id"] = relasi_lama[0].get("uttp_id")

    # =====================================================
    # MASTER PERUSAHAAN
    # =====================================================
    perusahaan_id = (
        simpan_atau_update_perusahaan_tum(
            supabase=supabase,
            nama_perusahaan=pemilik,
            alamat=alamat,
        )
    )

    uttp_id = None
    uttp_dibuat_baru = False
    pengujian_id = None

    try:

        # =================================================
        # MASTER TANGKI UKUR MOBIL
        # =================================================
        (
            uttp_id,
            uttp_dibuat_baru
        ) = (
            get_or_create_master_tum(
                supabase=supabase,
                perusahaan_id=perusahaan_id,
                data=data,
                sedang_edit=sedang_edit,
            )
        )

        # =================================================
        # TANGGAL
        # =================================================
        tanggal_pengujian = (
            parse_date_value(
                data.get(
                    "tanggal_pengujian"
                )
            )
        )

        tanggal_tanda_tangan = (
            parse_date_value(
                data.get(
                    "tanggal_tanda_tangan"
                ),
                tanggal_pengujian
            )
        )

        masa_berlaku = (
            parse_date_value(
                data.get(
                    "masa_berlaku"
                ),
                tambah_2_tahun(
                    tanggal_pengujian
                )
            )
        )

        # =================================================
        # HEADER / SNAPSHOT PENGUJIAN
        # =================================================
        data_pengujian_header = {
            "schema_tum": 1,
            "mode_cerapan_tum": data["mode_cerapan_tum"],
            # Identitas pada saat pengujian; master dapat berubah di kemudian hari.
            "pemilik": pemilik,
            "alamat": alamat,
            "merek_tangki": str(data.get("merek_tangki") or "").strip(),
            "tipe_no_seri_tangki": str(data.get("tipe_no_seri_tangki") or "").strip(),
            "jumlah_kompartemen": int(data["jumlah_kompartemen"]),

            # =============================================
            # IDENTITAS / KONTEKS TUM
            # =============================================
            "nama_alat": (
                data.get(
                    "nama_alat",
                    "Tangki Ukur Mobil"
                )
            ),

            "jenis_cairan": (
                data.get(
                    "jenis_cairan",
                    ""
                )
            ),

            "nomor_polisi": (
                data.get(
                    "nomor_polisi",
                    ""
                )
            ),

            "merek_kendaraan": (
                data.get(
                    "merek_kendaraan",
                    ""
                )
            ),
            "isi_nominal": (
                data.get(
                    "isi_nominal",
                    ""
                )
            ),

            "isi_nominal_list": (
                data.get(
                    "isi_nominal_list",
                    []
                )
            ),

            "nomor_chasis_no_mesin": (
                data.get(
                    "nomor_chasis_no_mesin",
                    data.get(
                        "nomor_rangka_no_mesin",
                        ""
                    )
                )
            ),

            # =============================================
            # KEGIATAN
            # =============================================
            "lokasi_pengujian": (
                data.get(
                    "lokasi_pengujian",
                    ""
                )
            ),

            "lokasi_kegiatan": (
                data.get(
                    "lokasi_kegiatan",
                    ""
                )
            ),

            "metode": (
                data.get(
                    "metode",
                    ""
                )
            ),

            "suhu_dasar": (
                safe_float(
                    data.get(
                        "suhu_dasar",
                        0
                    )
                )
            ),

            # =============================================
            # DATA PENERA
            # =============================================
            "nip_penera_1": str(
                data.get(
                    "nip_penera_1",
                    data.get(
                        "nip_penera",
                        ""
                    )
                )
                or ""
            ).strip(),

            "golongan_penera_1": str(
                data.get(
                    "golongan_penera_1",
                    data.get(
                        "golongan_penera",
                        ""
                    )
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

        # =================================================
        # PAYLOAD PENGUJIAN
        # =================================================
        payload_pengujian = {
            "perusahaan_id": (
                perusahaan_id
            ),

            # TUM = 1 pengujian : 1 UTTP
            "uttp_id": (
                uttp_id
            ),

            "tanggal_pengujian": (
                tanggal_pengujian.isoformat()
            ),

            "tanggal_sertifikat": (
                tanggal_tanda_tangan.isoformat()
            ),

            "jenis_pengujian": (
                jenis_pengujian
            ),

            "hasil": (
                hasil_akhir
            ),

            "nomor_order": (
                nomor_order
            ),

            "nomor_sertifikat": (
                nomor_sertifikat
            ),

            "penera_1": (
                nama_penera_1
            ),

            "penera_2": (
                nama_penera_2
                if nama_penera_2
                else None
            ),

            "berlaku_sampai": (
                masa_berlaku.isoformat()
            ),

            "data_pengujian": (
                data_pengujian_header
            ),
        }

        # =================================================
        # DATA DETAIL TEKNIS TUM
        # =================================================
        data_detail = {
            "schema_tum_detail": 1,
            "mode_cerapan_tum": data["mode_cerapan_tum"],
            "cerapan_perhitungan": data["cerapan_perhitungan"],
            "data_kompartemen": data_kompartemen,
        }

        # =================================================
        # RELASI PENGUJIAN - UTTP
        # =================================================
        payload_relasi = {
            "uttp_id": (
                uttp_id
            ),

            "urutan": 1,

            "hasil": (
                hasil_akhir
            ),

            "data_detail": (
                data_detail
            ),

            # Kolom khusus PUBBM
            "no_dispenser": None,
            "posisi": None,
            "media": None,
            "k_faktor": None,
        }

        # =================================================
        # DATA BARU
        # =================================================
        if not sedang_edit:

            response_pengujian = (
                supabase
                .table("pengujian")
                .insert(
                    payload_pengujian
                )
                .execute()
            )

            if not response_pengujian.data:
                raise RuntimeError(
                    "Pengujian Tangki Ukur Mobil "
                    "gagal disimpan."
                )

            pengujian_id = (
                response_pengujian
                .data[0]["id"]
            )

            # =============================================
            # RELASI PENGUJIAN - UTTP
            # =============================================
            response_relasi = (
                supabase
                .table("pengujian_uttp")
                .insert({
                    "pengujian_id": (
                        pengujian_id
                    ),
                    **payload_relasi,
                })
                .execute()
            )

            if not response_relasi.data:
                raise RuntimeError(
                    "Relasi pengujian Tangki Ukur Mobil "
                    "gagal disimpan."
                )

            return {
                "mode": "baru",

                "pengujian": (
                    response_pengujian.data
                ),

                "pengujian_uttp": (
                    response_relasi.data
                ),

                "uttp_id": (
                    uttp_id
                ),

                "perusahaan_id": (
                    perusahaan_id
                ),
            }

        # =================================================
        # MODE EDIT
        # =================================================
        pengujian_id = (
            edit_id
        )

        # =================================================
        # UPDATE HEADER PENGUJIAN
        # =================================================
        response_pengujian = (
            supabase
            .table("pengujian")
            .update(
                payload_pengujian
            )
            .eq(
                "id",
                pengujian_id
            )
            .execute()
        )

        if not response_pengujian.data:
            raise RuntimeError(
                "Pengujian Tangki Ukur Mobil "
                "gagal diperbarui."
            )

        header_edit_berhasil = True

        # =================================================
        # RELASI SUDAH ADA
        # =================================================
        if relasi_lama:

            relasi_utama = (
                relasi_lama[0]
            )

            response_relasi = (
                supabase
                .table("pengujian_uttp")
                .update(
                    payload_relasi
                )
                .eq(
                    "id",
                    relasi_utama["id"]
                )
                .execute()
            )

        # =================================================
        # RELASI BELUM ADA
        # =================================================
        else:

            response_relasi = (
                supabase
                .table("pengujian_uttp")
                .insert({
                    "pengujian_id": (
                        pengujian_id
                    ),
                    **payload_relasi,
                })
                .execute()
            )

        if not response_relasi.data:
            raise RuntimeError(
                "Relasi pengujian Tangki Ukur Mobil "
                "gagal diperbarui."
            )

        relasi_edit_berhasil = True
        # =================================================
        # SELESAI EDIT
        # =================================================
        return {
            "mode": "edit",

            "pengujian": (
                response_pengujian.data
            ),

            "pengujian_uttp": (
                response_relasi.data
            ),

            "uttp_id": (
                uttp_id
            ),

            "perusahaan_id": (
                perusahaan_id
            ),
        }

    except Exception:
        # API tabel Supabase bukan satu transaksi. Jika update relasi gagal,
        # kembalikan header hanya saat pembacaan ulang membuktikan relasi masih
        # persis seperti semula. Jangan menimpa jika status koneksi tidak pasti.
        if sedang_edit and header_edit_berhasil and not relasi_edit_berhasil:
            try:
                sekarang = (
                    supabase.table("pengujian_uttp").select("*")
                    .eq("pengujian_id", edit_id).order("id").execute().data or []
                )
                header_sekarang = (
                    supabase.table("pengujian").select("*").eq("id", edit_id).limit(1).execute().data or []
                )
                if (sekarang == relasi_lama and len(header_sekarang) == 1
                        and all(header_sekarang[0].get(key) == value for key, value in payload_pengujian.items())):
                    lama_header = {key: anchor.get(key) for key in payload_pengujian}
                    supabase.table("pengujian").update(lama_header).eq("id", edit_id).execute()
            except Exception:
                pass

        # =================================================
        # ROLLBACK PENGUJIAN BARU
        # =================================================
        if (
            not sedang_edit
            and pengujian_id is not None
        ):
            try:
                (
                    supabase
                    .table("pengujian")
                    .delete()
                    .eq(
                        "id",
                        pengujian_id
                    )
                    .execute()
                )

            except Exception:
                pass

        # =================================================
        # MASTER TUM BARU YANG GAGAL DIGUNAKAN
        # =================================================
        if (
            uttp_dibuat_baru
            and uttp_id is not None
            # Header edit mungkin sudah menunjuk ke master baru.
            and (not sedang_edit or pengujian_id is None)
        ):
            try:
                (
                    supabase
                    .table("uttp")
                    .delete()
                    .eq(
                        "id",
                        uttp_id
                    )
                    .execute()
                )

            except Exception:
                pass

        raise
# =========================================================
# SIMPAN TUM DENGAN PENGAMAN DUPLIKASI
# =========================================================
def pastikan_tum_tersimpan_db(data):
    """Satu form = satu pengujian. Edit selalu menunjuk ID yang diketahui."""
    siap = _tum_data_siap_db(data)
    if st.session_state.get("tum_sudah_disimpan_db", False):
        if st.session_state.get("tum_db_snapshot") == data and st.session_state.get("tum_last_pengujian_id") is not None:
            return {"mode": "sudah_tersimpan", "pengujian_id": st.session_state["tum_last_pengujian_id"]}
        raise RuntimeError("Pengujian telah disimpan. Pilih Edit Pengujian atau Pengujian Baru.")

    hasil = simpan_pengujian_tum_ke_supabase(siap)
    rows = hasil.get("pengujian") or []
    pengujian_id = rows[0].get("id") if rows else None
    if pengujian_id is None:
        raise RuntimeError("ID pengujian hasil penyimpanan tidak tersedia. Periksa Riwayat sebelum mencoba lagi.")
    data["_uttp_id"] = hasil["uttp_id"]
    st.session_state["tum_last_pengujian_id"] = pengujian_id
    st.session_state["tum_db_snapshot"] = deepcopy(data)
    st.session_state["tum_sudah_disimpan_db"] = True
    return hasil

# =========================================================
# AMBIL RIWAYAT PENGUJIAN TUM
# =========================================================
def _tum_pulihkan_detail_riwayat(header, detail, alat):
    units = detail.get("data_kompartemen") or []
    header["data_kompartemen"] = deepcopy(units) if isinstance(units, list) else []
    n = header.get("jumlah_kompartemen") or len(header["data_kompartemen"]) or alat.get("jumlah_kompartemen") or 1
    try:
        header["jumlah_kompartemen"] = int(n)
    except (TypeError, ValueError, OverflowError):
        header["jumlah_kompartemen"] = 1

    mode_h, mode_d = header.get("mode_cerapan_tum"), detail.get("mode_cerapan_tum")
    paket = _tum_json_obj(detail.get("cerapan_perhitungan"))
    excel = mode_h == TUM_MODE_CERAPAN_EXCEL or mode_d == TUM_MODE_CERAPAN_EXCEL or bool(paket)
    header["mode_cerapan_tum"] = TUM_MODE_CERAPAN_EXCEL if excel else TUM_MODE_CERAPAN_MANUAL
    header["cerapan_perhitungan"] = deepcopy(paket) if excel else {}
    if excel:
        try:
            if mode_h != mode_d or not paket:
                raise ValueError("Header dan detail cerapan tidak lengkap atau tidak konsisten.")
            _tum_siapkan_cerapan_perhitungan_pdf(header)
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            header["_tum_riwayat_warning"] = f"Cerapan perhitungan perlu diperiksa: {exc}"
    return header


def ambil_riwayat_tum():
    supabase = get_supabase_tum()

    # =====================================================
    # 1. AMBIL SEMUA PENGUJIAN
    # =====================================================
    semua_pengujian = ambil_semua_baris(
        supabase,
        "pengujian",
        "*",
    )
    # Urutan riwayat: tanggal terbaru dulu, ID terakhir sebagai tie-breaker.
    semua_pengujian.sort(
        key=lambda row: (
            str(row.get("tanggal_pengujian") or ""),
            int(row.get("id") or 0),
        ),
        reverse=True,
    )

    # =====================================================
    # HANYA DATA TUM
    # =====================================================
    daftar_pengujian = []

    for row in semua_pengujian:

        detail = _tum_json_obj(row.get("data_pengujian"))

        schema_tum = str(
            detail.get(
                "schema_tum",
                ""
            )
            or ""
        ).strip()

        if schema_tum == "1":
            daftar_pengujian.append(
                row
            )

    if not daftar_pengujian:
        return []

    # =====================================================
    # 2. AMBIL RELASI PENGUJIAN - UTTP
    # =====================================================
    daftar_pengujian_id = [
        row["id"]
        for row in daftar_pengujian
        if row.get("id") is not None
    ]

    semua_relasi = ambil_semua_baris(
        supabase,
        "pengujian_uttp",
        "id, pengujian_id, uttp_id, urutan, hasil, data_detail",
        filter_kolom="pengujian_id",
        filter_nilai=daftar_pengujian_id,
    )

    relasi_map = {}

    for relasi in semua_relasi:
        relasi_map[
            relasi.get(
                "pengujian_id"
            )
        ] = relasi

    # =====================================================
    # 3. AMBIL MASTER UTTP
    # =====================================================
    daftar_uttp_id = list({
        row["uttp_id"]
        for row in (*semua_relasi, *daftar_pengujian)
        if row.get("uttp_id") is not None
    })

    uttp_map = {}

    data_master_uttp = ambil_semua_baris(
        supabase,
        "uttp",
        "id, perusahaan_id, jenis_uttp, merk, tipe, nomor_seri, "
        "kapasitas, satuan_kapasitas, jumlah_kompartemen, lokasi, status",
        filter_kolom="id",
        filter_nilai=daftar_uttp_id,
    )
    uttp_map = {row["id"]: row for row in data_master_uttp}

    # =====================================================
    # 4. AMBIL MASTER PERUSAHAAN
    # =====================================================
    daftar_perusahaan_id = list({
        row.get("perusahaan_id")
        for row in daftar_pengujian
        if row.get("perusahaan_id") is not None
    })

    perusahaan_map = {}

    data_master_perusahaan = ambil_semua_baris(
        supabase,
        "perusahaan",
        "id, nama_perusahaan, alamat",
        filter_kolom="id",
        filter_nilai=daftar_perusahaan_id,
    )
    perusahaan_map = {row["id"]: row for row in data_master_perusahaan}

    # =====================================================
    # 5. BANGUN DATA RIWAYAT
    # =====================================================
    hasil = []

    for header in daftar_pengujian:

        pengujian_id = (
            header.get("id")
        )

        perusahaan = (
            perusahaan_map.get(
                header.get(
                    "perusahaan_id"
                ),
                {}
            )
        )

        relasi = (
            relasi_map.get(
                pengujian_id,
                {}
            )
            or {}
        )

        uttp_id = (
            relasi.get(
                "uttp_id"
            )
            or header.get(
                "uttp_id"
            )
        )

        alat = (
            uttp_map.get(
                uttp_id,
                {}
            )
        )

        data_detail = _tum_json_obj(relasi.get("data_detail"))
        detail_header = _tum_json_obj(header.get("data_pengujian"))

        # =================================================
        # IDENTITAS INTERNAL
        # =================================================
        detail_header[
            "_uttp_id"
        ] = uttp_id

        # =================================================
        # PERUSAHAAN
        # =================================================
        detail_header["pemilik"] = str(
            detail_header.get("pemilik") or perusahaan.get("nama_perusahaan") or ""
        ).strip()

        detail_header["alamat"] = str(
            detail_header.get("alamat") or perusahaan.get("alamat") or ""
        ).strip()

        # =================================================
        # MASTER TANGKI
        # =================================================
        detail_header["merek_tangki"] = str(
            detail_header.get("merek_tangki") or alat.get("merk") or ""
        ).strip()

        tipe = str(
            alat.get(
                "tipe",
                ""
            )
            or ""
        ).strip()

        nomor_seri = str(
            alat.get(
                "nomor_seri",
                ""
            )
            or ""
        ).strip()

        if tipe and nomor_seri:
            tipe_no_seri = (
                f"{tipe} / {nomor_seri}"
            )

        else:
            tipe_no_seri = (
                tipe
                or nomor_seri
            )

        detail_header["tipe_no_seri_tangki"] = (
            detail_header.get("tipe_no_seri_tangki") or tipe_no_seri
        )

        if not str(
            detail_header.get(
                "isi_nominal",
                ""
            )
            or ""
        ).strip():

            detail_header[
                "isi_nominal"
            ] = (
                alat.get(
                    "kapasitas",
                    0
                )
            )

        detail_header[
            "satuan_isi_nominal"
        ] = (
            alat.get(
                "satuan_kapasitas",
                "L"
            )
            or "L"
        )

        # Jumlah dan pengukuran berasal dari snapshot kegiatan, bukan master
        # yang mungkin sudah diperbarui oleh pengujian berikutnya.
        _tum_pulihkan_detail_riwayat(detail_header, data_detail, alat)

        # =================================================
        # HEADER PENGUJIAN
        # =================================================
        detail_header[
            "jenis_pengujian"
        ] = header.get(
            "jenis_pengujian",
            ""
        )

        detail_header[
            "tanggal_pengujian"
        ] = header.get(
            "tanggal_pengujian"
        )

        detail_header[
            "tanggal_tanda_tangan"
        ] = header.get(
            "tanggal_sertifikat"
        )

        detail_header[
            "masa_berlaku"
        ] = header.get(
            "berlaku_sampai"
        )

        detail_header[
            "nomor_order"
        ] = header.get(
            "nomor_order",
            ""
        )

        detail_header[
            "nomor_sertifikat"
        ] = header.get(
            "nomor_sertifikat",
            ""
        )

        detail_header[
            "nama_penera_1"
        ] = header.get(
            "penera_1",
            ""
        )

        detail_header[
            "nama_penera_2"
        ] = header.get(
            "penera_2",
            ""
        ) or ""

        detail_header[
            "nama_penera"
        ] = header.get(
            "penera_1",
            ""
        )

        detail_header[
            "hasil"
        ] = header.get(
            "hasil",
            "SAH"
        )

        detail_header[
            "hasil_akhir"
        ] = header.get(
            "hasil",
            "SAH"
        )

        # Alias lama untuk Preview dan generator dokumen.
        detail_header["nomor_rangka_no_mesin"] = detail_header.get("nomor_chasis_no_mesin", "")
        detail_header["tanggal"] = detail_header.get("tanggal_pengujian")
        detail_header["tanggal_penera"] = format_tanggal_indonesia(detail_header["tanggal_pengujian"]) if detail_header.get("tanggal_pengujian") else ""
        detail_header["masa_berlaku_indonesia"] = format_tanggal_indonesia(detail_header["masa_berlaku"]) if detail_header.get("masa_berlaku") else ""
        detail_header["metode_suhu"] = f'{detail_header.get("metode", "")} / {safe_float(detail_header.get("suhu_dasar")):g}°'
        detail_header["nip_penera"] = detail_header.get("nip_penera_1", "")
        detail_header["golongan_penera"] = detail_header.get("golongan_penera_1", "")
        detail_header["keterangan"] = detail_header.get("jenis_pengujian", "")

        hasil.append({
            "id": (
                pengujian_id
            ),

            "data": (
                detail_header
            ),
        })

    return hasil
# =========================================================
# HELPER TANGGAL
# =========================================================
def bulan_ke_romawi(bulan):
    return [
        "I", "II", "III", "IV", "V", "VI",
        "VII", "VIII", "IX", "X", "XI", "XII"
    ][bulan - 1]


def parse_date_value(value, default_value=None):
    if default_value is None:
        default_value = date.today()

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    if isinstance(value, str) and value.strip():
        try:
            return datetime.strptime(
                value.strip(),
                "%Y-%m-%d"
            ).date()
        except ValueError:
            pass

    return default_value


def format_tanggal_indonesia(value):
    t = parse_date_value(value)

    bulan = [
        "Januari", "Februari", "Maret", "April",
        "Mei", "Juni", "Juli", "Agustus",
        "September", "Oktober", "November", "Desember",
    ]

    return f"{t.day} {bulan[t.month - 1]} {t.year}"


def tambah_2_tahun(tanggal):
    """
    Contoh cerapan TUM yang digunakan sebagai acuan menunjukkan
    jadwal pengujian ulang 2 tahun setelah tanggal pengujian.
    """
    tanggal = parse_date_value(tanggal)

    try:
        return date(
            tanggal.year + 2,
            tanggal.month,
            tanggal.day,
        )
    except ValueError:
        return date(
            tanggal.year + 2,
            tanggal.month,
            28,
        )


def generate_nomor_sertifikat(tanggal):
    t = parse_date_value(tanggal)

    return (
        f"500.2.3.15/0000/BID-K/"
        f"{bulan_ke_romawi(t.month)}/{t.year}"
    )


def generate_nomor_order(tanggal):
    t = parse_date_value(tanggal)

    return (
        f"0000/SCD/"
        f"{bulan_ke_romawi(t.month)}/{t.year}"
    )

def _tum_ambil_nomor_berhalaman(supabase, nama_kolom, pola):
    """Query nomor dokumen dengan filter server dan pagination stabil."""
    if nama_kolom not in {"nomor_order", "nomor_sertifikat"}:
        raise ValueError("Kolom nomor dokumen tidak didukung")

    semua = []
    offset = 0
    ukuran_halaman = 500
    while True:
        response = (
            supabase.table("pengujian")
            .select(f"id, {nama_kolom}")
            .ilike(nama_kolom, pola)
            .order("id")
            .range(offset, offset + ukuran_halaman - 1)
            .execute()
        )
        halaman = response.data or []
        semua.extend(halaman)
        if len(halaman) < ukuran_halaman:
            break
        offset += ukuran_halaman
    return semua


def ambil_nomor_order_tum_berikutnya(
    tanggal,
    supabase=None,
):
    if supabase is None:
        supabase = get_supabase_tum()

    tanggal = parse_date_value(
        tanggal
    )

    romawi = bulan_ke_romawi(
        tanggal.month
    )

    tahun = tanggal.year

    semua_nomor = _tum_ambil_nomor_berhalaman(
        supabase, "nomor_order", f"%/SCD/{romawi}/{tahun}"
    )

    tertinggi = 0

    for row in semua_nomor:
        nomor = str(
            row.get(
                "nomor_order",
                ""
            )
            or ""
        ).strip()

        bagian = nomor.split("/")

        if len(bagian) < 4:
            continue

        try:
            angka = int(
                bagian[0]
            )
        except ValueError:
            continue

        tertinggi = max(
            tertinggi,
            angka
        )

    return (
        f"{tertinggi + 1:04d}"
        f"/SCD/{romawi}/{tahun}"
    )


def ambil_nomor_sertifikat_tum_berikutnya(
    tanggal,
    supabase=None,
):
    if supabase is None:
        supabase = get_supabase_tum()

    tanggal = parse_date_value(
        tanggal
    )

    romawi = bulan_ke_romawi(
        tanggal.month
    )

    tahun = tanggal.year

    semua_nomor = _tum_ambil_nomor_berhalaman(
        supabase, "nomor_sertifikat", f"%/BID-K/{romawi}/{tahun}"
    )

    tertinggi = 0

    for row in semua_nomor:
        nomor = str(
            row.get(
                "nomor_sertifikat",
                ""
            )
            or ""
        ).strip()

        bagian = nomor.split("/")

        if len(bagian) < 5:
            continue

        try:
            angka = int(
                bagian[1]
            )
        except ValueError:
            continue

        tertinggi = max(
            tertinggi,
            angka
        )

    return (
        "500.2.3.15/"
        f"{tertinggi + 1:04d}"
        f"/BID-K/{romawi}/{tahun}"
    )
# =========================================================
# DATA MASTER
# =========================================================
@st.cache_data(ttl=60)
def load_data_perusahaan():
    try:
        supabase = get_supabase_tum()

        data = ambil_semua_baris(
            supabase,
            "perusahaan",
            "id, nama_perusahaan, alamat",
        )

        if not data:
            return pd.DataFrame(
                columns=[
                    "ID",
                    "Nama Perusahaan",
                    "Alamat",
                ]
            )

        df = pd.DataFrame(data)

        df = df.rename(
            columns={
                "id": "ID",
                "nama_perusahaan":
                    "Nama Perusahaan",
                "alamat": "Alamat",
            }
        )

        for col in [
            "Nama Perusahaan",
            "Alamat",
        ]:
            if col not in df.columns:
                df[col] = ""

            df[col] = (
                df[col]
                .fillna("")
                .astype(str)
                .str.strip()
            )

        return (
            df[
                df["Nama Perusahaan"] != ""
            ]
            .drop_duplicates(
                subset=["Nama Perusahaan"],
                keep="first",
            )
            .sort_values(
                "Nama Perusahaan"
            )
            .reset_index(drop=True)
        )

    except Exception as exc:
        st.warning(
            "Data perusahaan dari Supabase "
            f"tidak dapat dibaca: {exc}"
        )

        return pd.DataFrame(
            columns=[
                "ID",
                "Nama Perusahaan",
                "Alamat",
            ]
        )

@st.cache_data(ttl=60)
def load_data_penera():
    try:
        supabase = get_supabase_tum()

        data = ambil_semua_baris(
            supabase,
            "penera",
            "id, nama, nip, golongan, status",
            filter_eq={"status": "aktif"},
        )

        if not data:
            return pd.DataFrame(
                columns=[
                    "ID",
                    "Nama",
                    "NIP",
                    "Golongan",
                    "Status",
                ]
            )

        df = pd.DataFrame(data)

        df = df.rename(
            columns={
                "id": "ID",
                "nama": "Nama",
                "nip": "NIP",
                "golongan": "Golongan",
                "status": "Status",
            }
        )

        for col in [
            "Nama",
            "NIP",
            "Golongan",
            "Status",
        ]:
            if col not in df.columns:
                df[col] = ""

            df[col] = (
                df[col]
                .fillna("")
                .astype(str)
                .str.strip()
            )

        # Hindari NIP seperti 1987....0
        df["NIP"] = (
            df["NIP"]
            .str.replace(
                r"\.0$",
                "",
                regex=True,
            )
        )

        return (
            df[
                df["Nama"] != ""
            ]
            .sort_values("Nama")
            .reset_index(drop=True)
        )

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

# =========================================================
# SESSION STATE
# =========================================================
def init_tum_state():
    if "tum_generated_files" not in st.session_state:
        st.session_state.tum_generated_files = {}
    if "tum_saved_data" not in st.session_state:
        st.session_state.tum_saved_data = {}

    saved = st.session_state.tum_saved_data

    tanggal_uji = parse_date_value(
        saved.get(
            "tanggal_pengujian",
            date.today()
        )
    )
    tanggal_sertifikat = (
        parse_date_value(
            saved.get(
                "tanggal_tanda_tangan",
                tanggal_uji
            ),
            tanggal_uji
        )
    )
    masa_berlaku = parse_date_value(
        saved.get(
            "masa_berlaku",
            tambah_2_tahun(
                tanggal_uji
            )
        ),
        tambah_2_tahun(
            tanggal_uji
        )
    )
    saved_jenis_pengujian = str(
        saved.get(
            "jenis_pengujian",
            "Tera"
        )
    ).strip()

    if saved_jenis_pengujian in [
        "Tera",
        "Tera Ulang"
    ]:
        jenis_pengujian_default = (
            saved_jenis_pengujian
        )
        jenis_pengujian_lainnya_default = ""
    else:
        jenis_pengujian_default = "Lainnya"
        jenis_pengujian_lainnya_default = (
            saved_jenis_pengujian
        )
    defaults = {
        "tum_mode": MODE_INPUT,
        "tum_data_perusahaan": load_data_perusahaan(),
        "tum_data_penera": load_data_penera(),

        "tum_nama_perusahaan": saved.get(
            "pemilik",
            ""
        ),
        "tum_alamat": saved.get(
            "alamat",
            ""
        ),
        "tum_input_manual_perusahaan": False,

        "tum_jenis_cairan": saved.get(
            "jenis_cairan",
            ""
        ),

        "tum_nomor_polisi": saved.get(
            "nomor_polisi",
            ""
        ),
        
        "tum_jenis_pengujian":
            jenis_pengujian_default,

        "tum_jenis_pengujian_lainnya":
            jenis_pengujian_lainnya_default,

        "tum_lokasi_pengujian": saved.get(
            "lokasi_pengujian",
            "Perusahaan"
        ),

        "tum_tanggal_pengujian": tanggal_uji,
        "tum_tanggal_tanda_tangan":
            tanggal_sertifikat,
        "tum_masa_berlaku": masa_berlaku,

        "tum_metode": saved.get(
            "metode",
            "Penakaran masuk"
        ),

        "tum_suhu_dasar": float(
            saved.get(
                "suhu_dasar",
                28.0
            )
        ),

        "tum_nomor_sertifikat": (
            saved.get(
                "nomor_sertifikat"
            )
            or generate_nomor_sertifikat(
                tanggal_uji
            )
        ),
        
        "tum_nomor_order": (
            saved.get(
                "nomor_order"
            )
            or generate_nomor_order(
                tanggal_uji
            )
        ),

        "tum_penera_1_select": saved.get(
            "nama_penera_1",
            ""
        ),

        "tum_nama_penera_1": saved.get(
            "nama_penera_1",
            ""
        ),

        "tum_nip_penera_1": saved.get(
            "nip_penera_1",
            ""
        ),

        "tum_golongan_penera_1": saved.get(
            "golongan_penera_1",
            ""
        ),

        "tum_penera_2_select": saved.get(
            "nama_penera_2",
            ""
        ),

        "tum_nama_penera_2": saved.get(
            "nama_penera_2",
            ""
        ),

        "tum_nip_penera_2": saved.get(
            "nip_penera_2",
            ""
        ),

        "tum_golongan_penera_2": saved.get(
            "golongan_penera_2",
            ""
        ),
        # =====================================================
        # STATUS DATABASE
        # =====================================================
        "tum_sudah_disimpan_db": False,
        "tum_last_pengujian_id": None,
    }

    for key, value in defaults.items():

        # Nomor dokumen:
        # jika belum ada ATAU kosong,
        # selalu gunakan default yang sudah dihitung.
        if key in (
            "tum_nomor_sertifikat",
            "tum_nomor_order",
        ):
            if not str(
                st.session_state.get(
                    key,
                    ""
                )
                or ""
            ).strip():
                st.session_state[
                    key
                ] = value
    
        # State lainnya tetap seperti sebelumnya.
        elif key not in st.session_state:
            st.session_state[
                key
            ] = value
    
    # Selalu ambil cache terbaru (Streamlit cache_data TTL 60 detik).
    # Form pengguna tetap aman; hanya dataframe referensi yang disegarkan.
    st.session_state["tum_data_perusahaan"] = load_data_perusahaan()
    st.session_state["tum_data_penera"] = load_data_penera()

    # =====================================================
    # PENGAMAN NOMOR DOKUMEN
    # Jika state sudah ada tetapi kosong,
    # isi kembali dengan nomor default TUM.
    # =====================================================
    if not str(
        st.session_state.get(
            "tum_nomor_sertifikat",
            ""
        )
        or ""
    ).strip():
        st.session_state[
            "tum_nomor_sertifikat"
        ] = generate_nomor_sertifikat(
            st.session_state.get(
                "tum_tanggal_pengujian",
                date.today()
            )
        )
    
    if not str(
        st.session_state.get(
            "tum_nomor_order",
            ""
        )
        or ""
    ).strip():
        st.session_state[
            "tum_nomor_order"
        ] = generate_nomor_order(
            st.session_state.get(
                "tum_tanggal_pengujian",
                date.today()
            )
        )


def reset_form_tum():
    for key in list(
        st.session_state.keys()
    ):
        if key.startswith("tum_"):
            st.session_state.pop(
                key,
                None
            )


# =========================================================
# CALLBACK
# =========================================================
def update_perusahaan_tum():
    selected = str(
        st.session_state.get(
            "tum_perusahaan_select",
            ""
        )
    ).strip()

    df = st.session_state.get(
        "tum_data_perusahaan"
    )

    if (
        not selected
        or df is None
        or df.empty
    ):
        return

    row = df[
        df[
            "Nama Perusahaan"
        ].astype(str).str.strip()
        == selected
    ]

    if row.empty:
        return

    st.session_state.tum_nama_perusahaan = (
        selected
    )

    st.session_state.tum_alamat = str(
        row.iloc[0].get(
            "Alamat",
            ""
        )
        or ""
    ).strip()

    st.session_state.tum_input_manual_perusahaan = (
        False
    )


def update_penera_tum(
    nomor
):
    select_key = (
        f"tum_penera_{nomor}_select"
    )

    selected = str(
        st.session_state.get(
            select_key,
            ""
        )
    ).strip()

    df = st.session_state.get(
        "tum_data_penera"
    )

    nama_key = (
        f"tum_nama_penera_{nomor}"
    )
    nip_key = (
        f"tum_nip_penera_{nomor}"
    )
    golongan_key = (
        f"tum_golongan_penera_{nomor}"
    )

    if (
        not selected
        or df is None
        or df.empty
    ):
        st.session_state[
            nama_key
        ] = ""

        st.session_state[
            nip_key
        ] = ""

        st.session_state[
            golongan_key
        ] = ""

        return

    row = df[
        df["Nama"]
        .astype(str)
        .str.strip()
        == selected
    ]

    if row.empty:
        return

    data_penera = row.iloc[0]

    st.session_state[
        nama_key
    ] = selected

    st.session_state[
        nip_key
    ] = str(
        data_penera.get(
            "NIP",
            ""
        )
    ).strip()

    st.session_state[
        golongan_key
    ] = str(
        data_penera.get(
            "Golongan",
            ""
        )
    ).strip()

def sinkron_nomor_sertifikat_tum():
    st.session_state[
        "tum_nomor_sertifikat"
    ] = str(
        st.session_state.get(
            "tum_nomor_sertifikat_widget",
            ""
        )
        or ""
    ).strip()


def sinkron_nomor_order_tum():
    st.session_state[
        "tum_nomor_order"
    ] = str(
        st.session_state.get(
            "tum_nomor_order_widget",
            ""
        )
        or ""
    ).strip()
def update_tanggal_tum():
    tanggal = st.session_state.get(
        "tum_tanggal_pengujian",
        date.today()
    )

    st.session_state[
        "tum_masa_berlaku"
    ] = tambah_2_tahun(
        tanggal
    )

    nomor_sertifikat_baru = (
        generate_nomor_sertifikat(
            tanggal
        )
    )

    nomor_order_baru = (
        generate_nomor_order(
            tanggal
        )
    )

    # State data permanen
    st.session_state[
        "tum_nomor_sertifikat"
    ] = nomor_sertifikat_baru

    st.session_state[
        "tum_nomor_order"
    ] = nomor_order_baru

    # State widget
    st.session_state[
        "tum_nomor_sertifikat_widget"
    ] = nomor_sertifikat_baru

    st.session_state[
        "tum_nomor_order_widget"
    ] = nomor_order_baru

def kembali_ke_input_tum():
    if st.session_state.get("tum_sudah_disimpan_db"):
        id_pengujian = st.session_state.get("tum_last_pengujian_id")
        if id_pengujian is None:
            raise RuntimeError("ID pengujian tidak tersedia. Pilih pengujian melalui Riwayat.")
        gunakan_data_lama_untuk_edit_tum({
            "id": id_pengujian, "data": st.session_state["tum_saved_data"]
        })
    else:
        st.session_state.tum_mode = MODE_INPUT


# =========================================================
# VALIDASI
# =========================================================
def validasi_data_tum(
    data
):
    errors = []

    wajib = {
        "pemilik":
            "Nama pemilik/perusahaan belum diisi.",

        "alamat":
            "Alamat belum diisi.",

        "isi_nominal":
            "Isi nominal belum diisi.",

        "merek_tangki":
            "Merek tangki belum diisi.",

        "tipe_no_seri_tangki":
            "Tipe / Nomor Seri Tangki belum diisi.",

        "merek_kendaraan":
            "Merek kendaraan belum diisi.",

        "nomor_chasis_no_mesin":
            "Nomor Chasis / Nomor Mesin belum diisi.",

        "nama_penera_1":
            "Penera 1 belum dipilih.",
    }

    for key, pesan in wajib.items():
        value = data.get(
            key,
            ""
        )

        if not str(value).strip():
            errors.append(
                pesan
            )

    # =====================================================
    # VALIDASI ISI NOMINAL
    # =====================================================
    isi_nominal_list = data.get(
        "isi_nominal_list",
        []
    )

    if not isinstance(
        isi_nominal_list,
        list
    ):
        isi_nominal_list = []

    isi_nominal_valid = [
        safe_float(nilai)
        for nilai in isi_nominal_list
        if safe_float(nilai) > 0
    ]

    if not isi_nominal_valid:
        errors.append(
            "Isi nominal harus lebih besar dari 0."
        )

    jumlah_kompartemen = int(
        data.get(
            "jumlah_kompartemen",
            1
        )
    )

    data_kompartemen = data.get(
        "data_kompartemen",
        []
    )

    if (
        len(data_kompartemen)
        < jumlah_kompartemen
    ):
        errors.append(
            "Data kompartemen belum lengkap."
        )

    errors.extend(_validasi_integrasi_tum(data))

    return errors


# =========================================================
# HELPER DATA TEKNIS
# =========================================================
def get_saved_kompartemen(
    saved,
    index
):
    items = saved.get(
        "data_kompartemen",
        []
    )

    if (
        isinstance(items, list)
        and len(items) > index
        and isinstance(
            items[index],
            dict
        )
    ):
        return items[index]

    return {}

def format_isi_nominal_tum(
    value
):

    # =====================================================
    # JIKA DATA BERUPA LIST
    # Contoh:
    # [5000.0, 5000.0]
    # =====================================================
    if isinstance(
        value,
        list
    ):

        bagian = value

    else:

        text = str(
            value
            or ""
        ).strip()

        if not text:
            return "-"

        bagian = [
            item.strip()
            for item in text.split("/")
            if item.strip()
        ]

    hasil = []

    for item in bagian:

        try:
            angka = float(
                item
            )

            if angka.is_integer():

                angka_teks = (
                    f"{angka:.0f}"
                )

            else:

                angka_teks = (
                    f"{angka:g}"
                )

        except (
            TypeError,
            ValueError
        ):

            angka_teks = str(
                item
            ).strip()

        if angka_teks:

            hasil.append(
                f"{angka_teks} L"
            )

    return " / ".join(
        hasil
    )
def safe_float(
    value,
    default=0.0
):
    if value is None:
        return float(default)

    if isinstance(
        value,
        (int, float)
    ):
        return float(value)

    text = str(value).strip()

    if not text:
        return float(default)

    # Hilangkan spasi
    text = text.replace(" ", "")

    try:
        # Jika ada titik dan koma sekaligus
        # separator terakhir dianggap desimal.
        #
        # Contoh:
        # 1.234,56 -> 1234.56
        # 1,234.56 -> 1234.56
        if "," in text and "." in text:

            if text.rfind(",") > text.rfind("."):
                # Format Indonesia
                # 1.234,56
                text = (
                    text
                    .replace(".", "")
                    .replace(",", ".")
                )

            else:
                # Format internasional
                # 1,234.56
                text = text.replace(",", "")

        # Hanya koma:
        # 12,5 -> 12.5
        elif "," in text:
            text = text.replace(",", ".")

        return float(text)

    except (
        TypeError,
        ValueError
    ):
        return float(default)


# =========================================================
# NAVIGASI
# =========================================================
def render_navigation():
    col_nav1, col_nav2 = st.columns(2)

    with col_nav1:
        if st.button(
            "← Kembali ke Home",
            use_container_width=True,
            key="tum_nav_home"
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


# =========================================================
# UI PENERA
# =========================================================
def render_penera(
    nomor
):
    df = st.session_state.get(
        "tum_data_penera"
    )

    select_key = (
        f"tum_penera_{nomor}_select"
    )
    nama_key = (
        f"tum_nama_penera_{nomor}"
    )
    nip_key = (
        f"tum_nip_penera_{nomor}"
    )
    golongan_key = (
        f"tum_golongan_penera_{nomor}"
    )

    label = (
        f"Penera {nomor}"
        + (
            ""
            if nomor == 1
            else " (Opsional)"
        )
    )

    if (
        df is not None
        and not df.empty
    ):
        options = (
            df["Nama"]
            .dropna()
            .astype(str)
            .tolist()
        )

        st.selectbox(
            label,
            options=[""] + options,
            key=select_key,
            on_change=update_penera_tum,
            args=(nomor,),
        )

        st.text_input(
            "Nama",
            key=nama_key,
            disabled=True,
        )

        st.text_input(
            "NIP",
            key=nip_key,
            disabled=True,
        )

        st.text_input(
            "Golongan",
            key=golongan_key,
            disabled=True,
        )

    else:
        st.info(
            "Data penera tidak ditemukan. "
            "Silakan input manual."
        )

        st.text_input(
            label,
            key=nama_key,
        )

        st.text_input(
            "NIP",
            key=nip_key,
        )

        st.text_input(
            "Golongan",
            key=golongan_key,
        )


# =========================================================
# UI DATA TEKNIS KOMPARTEMEN
# =========================================================
# =========================================================
# UI CERAPAN PERHITUNGAN TUM (TAHAP 2)
# =========================================================
TUM_HITUNG_DRAFT = "tum_cerapan_hitung_draft"
TUM_HITUNG_HASIL = "tum_cerapan_hitung_hasil"
TUM_HITUNG_PILIH = "tum_cerapan_hitung_pilih_kompartemen"
TUM_HITUNG_PREFIX = "tum_cerapan_hitung_sel_"

# Tiga baris penakaran yang terlihat pada format Excel MTU.
# Kolom J/K pada tiga baris ini merupakan bagian sel gabungan I:K.
TUM_SUHU_BEJANA_UI = ("I27", "I28", "I29")
TUM_SEL_TEKS_UI = ("D27", "D28", "D29")
TUM_SEL_ANGKA_UI = (
    "Y15", "Y16", "AC35",
    *TUM_SUHU_BEJANA_UI, *SUHU_TUM,
    "AB27", "AE29", "AH27", "AH28", "AH29", "AE33",
    *VOLUME_RUANG_KOSONG, "R64", "AI66",
)
TUM_SEL_UI = (*TUM_SEL_TEKS_UI, *TUM_SEL_ANGKA_UI)


def _tum_hitung_key(nama_kompartemen, sel):
    return f"{TUM_HITUNG_PREFIX}{nama_kompartemen}_{sel}"


def _tum_hitung_angka_ui(teks, sel):
    """Desimal titik/koma, tanpa pemisah ribuan; kosong bukan nol."""
    if _kosong(teks):
        return None
    s = str(teks).strip().replace(",", ".")
    try:
        nilai = float(s)
    except (ValueError, OverflowError) as exc:
        raise KesalahanCerapanTUM(
            f"{sel}: gunakan angka tanpa pemisah ribuan "
            "(misalnya 24000 atau 30,2)."
        ) from exc
    return _angka(nilai, sel)


def _tum_penakaran_sel(no):
    if no <= 3:
        return tuple(f"{col}{26+no}" for col in ("D", "I", "U"))
    return tuple(f"penakaran_{no}_{key}" for key in ("volume", "ts", "tm"))


def _tum_penakaran_jumlah(draft):
    jumlah = draft.get(TUM_PENAKARAN_JUMLAH)
    if type(jumlah) is int and TUM_PENAKARAN_MIN <= jumlah <= TUM_PENAKARAN_MAX:
        return jumlah
    # Snapshot lama: tampilkan semua baris yang pernah diisi.
    return max([2] + [no for no in range(1, 4)
                      if any(not _kosong(draft.get(sel)) for sel in _tum_penakaran_sel(no))])


def _tum_penakaran_ubah(nama, delta):
    draft = st.session_state[TUM_HITUNG_DRAFT][nama]
    lama = _tum_penakaran_jumlah(draft)
    baru = max(TUM_PENAKARAN_MIN, min(TUM_PENAKARAN_MAX, lama + delta))
    if baru < lama:
        for no in range(baru+1, lama+1):
            for sel in _tum_penakaran_sel(no):
                draft.pop(sel, None)
                st.session_state.pop(_tum_hitung_key(nama, sel), None)
                st.session_state.pop(
                    _tum_hitung_key(nama, f"{sel}_kapasitas"), None
                )

                st.session_state.pop(
                    _tum_hitung_key(nama, f"{sel}_kali"), None
                )
    draft[TUM_PENAKARAN_JUMLAH] = baru

def _tum_penakaran_pisah(teks):
    teks = str(teks or "").strip()
    teks = teks.replace("×", "x").replace("X", "x")

    bagian = teks.split("x", 1)

    return (
        bagian[0].strip(),
        bagian[1].strip() if len(bagian) > 1 else ""
    )


def _tum_penakaran_total(draft):
    total = 0.0
    ada_data = False

    for no in range(1, _tum_penakaran_jumlah(draft) + 1):
        vol, _, _ = _tum_penakaran_sel(no)

        volume, kali = _tum_penakaran_pisah(
            draft.get(vol, "")
        )

        if not volume and not kali:
            continue

        v = _tum_hitung_angka_ui(volume, f"Volume baris {no}")
        k = _tum_hitung_angka_ui(kali, f"Jumlah penakaran baris {no}")

        if v is None or k is None or v <= 0 or k <= 0 or not k.is_integer():
            raise KesalahanCerapanTUM(
                f"Lengkapi volume dan jumlah penakaran baris {no}."
            )

        total += v * k
        ada_data = True

    if not isfinite(total):
        raise KesalahanCerapanTUM("Total volume tidak valid.")

    return total if ada_data else None

def _tum_hitung_draft_ke_input(draft, merek):
    # Identitas diambil dari form yang sama, bukan diminta ulang.
    data = {"I8": str(merek or "").strip() or None}
    for sel in TUM_SEL_TEKS_UI:
        data[sel] = None if _kosong(draft.get(sel)) else str(draft[sel]).strip()
    for sel in TUM_SEL_ANGKA_UI:
        if sel != "AC35":
            data[sel] = _tum_hitung_angka_ui(draft.get(sel), sel)

    data["AC35"] = _tum_penakaran_total(draft)
    for sel, default in TUM_KOEF_DEFAULT.items():
        if sel not in draft:
            data[sel] = _tum_hitung_angka_ui(default, sel)
    jumlah = _tum_penakaran_jumlah(draft)
    if TUM_PENAKARAN_JUMLAH in draft:
        data[TUM_PENAKARAN_JUMLAH] = jumlah
        data[TUM_PENAKARAN_TAMBAHAN] = []
        for no in range(4, jumlah+1):
            vol, ts, tm = _tum_penakaran_sel(no)
            data[TUM_PENAKARAN_TAMBAHAN].append({
                "volume": None if _kosong(draft.get(vol)) else str(draft[vol]).strip(),
                "ts": _tum_hitung_angka_ui(draft.get(ts), f"Suhu bejana baris {no}"),
                "tm": _tum_hitung_angka_ui(draft.get(tm), f"Suhu TUM baris {no}"),
            })
    return data


def _tum_hitung_kalkulasi_semua(drafts, nama_aktif, merek, metode, suhu_dasar):
    """Hitung ulang dari draft, tidak menggunakan hasil lama ketika input berubah."""
    hasil, status = {}, {}
    metode_sesuai = metode == "Penakaran masuk"
    suhu_sesuai = isclose(float(suhu_dasar), 28.0, rel_tol=0, abs_tol=1e-9)
    for nama in nama_aktif:
        draft = drafts.get(nama, {})
        if not metode_sesuai or not suhu_sesuai:
            status[nama] = ("tidak_sesuai", "Acuan Excel hanya penakaran masuk pada 28 °C.")
            continue
        # Koefisien template saja bukan hasil pengukuran.
        if not any(not _kosong(v) for k, v in draft.items()
                   if k not in (*TUM_KOEF_DEFAULT, TUM_PENAKARAN_JUMLAH)):
            status[nama] = ("kosong", "Belum ada input pengukuran.")
            continue
        try:
            data = _tum_hitung_draft_ke_input(draft, merek)
            kurang = [INPUT_WAJIB[sel] for sel in INPUT_WAJIB if data.get(sel) is None]
            extra = data.get(TUM_PENAKARAN_TAMBAHAN, [])
            if not any(data.get(sel) is not None for sel in TUM_SUHU_BEJANA_UI) and not any(row["ts"] is not None for row in extra):
                kurang.append("Minimal satu suhu bejana standar")
            if not any(data.get(sel) is not None for sel in SUHU_TUM) and not any(row["tm"] is not None for row in extra):
                kurang.append("Minimal satu suhu TUM")
            if kurang:
                status[nama] = ("belum_lengkap", ", ".join(kurang))
                continue
            hasil[nama] = hitung_cerapan_tum(data)
            status[nama] = ("terhitung", "Perhitungan tersedia; bukan penetapan SAH.")
        except (KesalahanCerapanTUM, ArithmeticError) as exc:
            status[nama] = ("invalid", str(exc))
    return hasil, status


def _tum_hitung_bersihkan_kompartemen(nama):
    """Buang nilai pengujian kompartemen yang dihapus/nomor baru."""
    for state_key in (TUM_HITUNG_DRAFT, TUM_HITUNG_HASIL, TUM_HITUNG_SUMBER_RUANG):
        items = st.session_state.get(state_key, {})
        if isinstance(items, dict):
            items.pop(nama, None)
    prefix = f"{TUM_HITUNG_PREFIX}{nama}_"
    for key in list(st.session_state.keys()):
        if key.startswith(prefix):
            st.session_state.pop(key, None)
    st.session_state.pop(f"tum_cerapan_hitung_ruang_{nama}", None)
    st.session_state.setdefault(TUM_TEKNIS_MANUAL_DRAFT, {})[nama] = {}
    if st.session_state.get(TUM_HITUNG_PILIH) == nama:
        st.session_state.pop(TUM_HITUNG_PILIH, None)


def _tum_hitung_input_ui(draft, nama, sel, label, *, placeholder=None, collapsed=False):
    """Pulihkan widget dari draft, termasuk sesudah widget dibersihkan Streamlit."""
    key = _tum_hitung_key(nama, sel)
    if key not in st.session_state:
        lama = draft.get(sel)
        st.session_state[key] = "" if lama is None else str(lama)
    # Pertahankan format desimal koefisien muai
    if sel in ("Y15", "Y16"):

        from decimal import Decimal, InvalidOperation

        nilai = str(
            st.session_state.get(key, "")
        ).strip()

        if "e" in nilai.lower():
            try:
                st.session_state[key] = format(
                    Decimal(nilai.replace(",", ".")),
                    "f"
                ).replace(".", ",")

            except InvalidOperation:
                pass
    teks = st.text_input(
        label,
        key=key,
        placeholder=placeholder,
        label_visibility="collapsed" if collapsed else "visible",
    )
    draft[sel] = teks
    return teks


def _tum_hitung_format(nilai, desimal=3):
    # Tampilan Indonesia; angka hasil di state tetap presisi penuh.
    return f"{nilai:,.{desimal}f}".translate(str.maketrans({",": ".", ".": ","}))


def _tum_hitung_tabel_hasil(hasil):
    c = hasil["sel_excel"]
    st.markdown("#### Hasil koreksi volume")
    rows = [
        ("Suhu rata-rata bejana", "I33", "°C", 2),
        ("Suhu rata-rata TUM", "U33", "°C", 2),
        ("Massa jenis air bejana", "L33", "kg/m³", 6),
        ("Massa jenis air TUM", "X33", "kg/m³", 6),
        ("Volume yang ditakar", "AC35", "L", 0),
        ("CTL", "AC36", "", 10),
        ("CTS", "AC37", "", 10),
        ("Volume sebenarnya pada 28 °C", "AC38", "L", 4),
        ("Volume seharusnya", "AC39", "L", 0),
        ("Koreksi", "AC40", "L", 4),
        ("Koreksi yang ditambahkan", "AD41", "L", 4),
        ("Selisih ΔV", "AD42", "L", 4),
    ]
    def tabel(rows):
        st.dataframe(
            pd.DataFrame([
                {
                    "Parameter": label,
                    "Hasil": (
                        (
                            _tum_hitung_format(c[sel], desimal).replace(".", "")
                            if sel in ("AC38", "AC39")
                            else _tum_hitung_format(c[sel], desimal)
                        )
                        + (f" {satuan}" if satuan else "")
                    )
                }
                for label, sel, satuan, desimal in rows
            ]),
            hide_index=True,
            use_container_width=True,
        )
    tabel(rows)
    st.markdown("#### Hasil Teknis Perhitungan")

    kol = st.columns(3) + st.columns(3)

    for i, (label, sel, satuan, desimal) in enumerate((
        ("t1", "AF47", "mm", 0),
        ("t2", "R49", "mm", 0),
        ("T", "Z66", "mm", 0),
        ("Kepekaan", "AC52", "mm/L", 3),
        ("Ruang Kosong", "AM33", "L", 2),
        ("Cairan Tertinggal", "R64", "L", 2),
    )):

        nilai = _tum_hitung_format(
            c[sel], desimal
        )

        if desimal > 0 and sel != "AC52":
            nilai = nilai.rstrip("0").rstrip(",")

        kol[i].metric(
            label,
            f"{nilai} {satuan}"
        )

    tabel([
        ("Selisih tinggi salib Δk", "AE31", "mm", 2),
        ("Total volume uji kepekaan v'", "AE32", "L", 2),
        ("Perubahan volume deformasi", "AD58", "L", 2),
        ("Batas deformasi", "AJ58", "L", 2),
    ])


def render_cerapan_perhitungan_tum(jumlah_kompartemen, isi_nominal_list, merek,
                                    metode, suhu_dasar):
    st.subheader("🧮 Cerapan Perhitungan TUM")
    st.caption("Penakaran masuk, suhu dasar 28 °C. Isi nilai berdasarkan pengukuran sebenarnya. "
               "Gunakan desimal titik atau koma, tanpa pemisah ribuan. Kolom kosong bukan hasil nol.")
    st.caption("Hasil otomatis terhubung ke Cerapan Data Teknis. "
               "Data disimpan ke Supabase saat Generate Sertifikat.")

    nama_aktif = NAMA_KOMPARTEMEN[:jumlah_kompartemen]
    drafts = st.session_state.setdefault(TUM_HITUNG_DRAFT, {})
    for nama in nama_aktif:
        drafts.setdefault(nama, {})
    if st.session_state.get(TUM_HITUNG_PILIH) not in nama_aktif:
        st.session_state[TUM_HITUNG_PILIH] = nama_aktif[0]

    nama = st.selectbox("Pilih Kompartemen", nama_aktif,
                        key=TUM_HITUNG_PILIH,
                        format_func=lambda x: f"Kompartemen {x}")
    draft = drafts[nama]
    for sel, default in TUM_KOEF_DEFAULT.items():
        draft.setdefault(sel, default)
    draft.setdefault(TUM_PENAKARAN_JUMLAH, _tum_penakaran_jumlah(draft))
    i = nama_aktif.index(nama)
    nominal = isi_nominal_list[i] if i < len(isi_nominal_list) else None
    if nominal is not None and nominal > 0:
        st.caption(f"Isi nominal pada identitas: {_tum_hitung_format(nominal, 0)} L. "
                   "Volume yang ditakar diisi sesuai hasil pengukuran.")
    else:
        st.caption("Isi nominal kompartemen ini belum diisi pada identitas tangki.")
    def inp(sel, label, **kwargs):
        return _tum_hitung_input_ui(draft, nama, sel, label, **kwargs)

    st.markdown("#### 1. Koefisien muai kubik dan volume")
    col = st.columns(3)
    with col[0]:
        inp("Y15", "Bahan TUM, gm (/°C)", placeholder="Contoh: 0,0000335")
    with col[1]:
        inp("Y16", "Bejana standar, gs (/°C)", placeholder="Contoh: 0,0000447")
    with col[2]:
        slot_volume = st.empty()

    st.markdown("#### 2. Penakaran dengan Bejana Ukur Standar")
    st.caption("Catatan volume penakaran (opsional) dapat ditulis seperti pada Excel, "
               "misalnya 1000 x 8. Isi minimal satu suhu bejana dan satu suhu TUM.")
    lebar = [0.5, 1.5, 1.5, 1.5, 1.5]

    head = st.columns(lebar)

    for cel, label in zip(
        head,
        (
            "No.",
            "Volume bejana (L)",
            "Jumlah penakaran",
            "Suhu bejana (°C)",
            "Suhu TUM (°C)"
        )
    ):
        cel.markdown(f"**{label}**")

    jumlah_baris = _tum_penakaran_jumlah(draft)

    for no in range(1, jumlah_baris + 1):

        vol, ts, tm = _tum_penakaran_sel(no)

        volume_lama, kali_lama = _tum_penakaran_pisah(
            draft.get(vol, "")
        )

        col = st.columns(lebar)

        col[0].write(str(no))

        key_volume = _tum_hitung_key(nama, f"{vol}_kapasitas")
        key_kali = _tum_hitung_key(nama, f"{vol}_kali")

        if key_volume not in st.session_state:
            st.session_state[key_volume] = volume_lama

        if key_kali not in st.session_state:
            st.session_state[key_kali] = kali_lama

        with col[1]:
            volume = st.text_input(
                f"Volume bejana {no}",
                key=key_volume,
                placeholder="1000" if no == 1 else "2000" if no == 2 else "Volume",
                label_visibility="collapsed"
            )

        with col[2]:
            kali = st.text_input(
                f"Jumlah penakaran {no}",
                key=key_kali,
                placeholder="8",
                label_visibility="collapsed"
            )

        draft[vol] = (
            f"{volume} x {kali}"
            if volume or kali else ""
        )

        with col[3]:
            inp(
                ts,
                f"Suhu bejana standar {no}",
                placeholder="°C",
                collapsed=True
            )

        with col[4]:
            inp(
                tm,
                f"Suhu TUM {no}",
                placeholder="°C",
                collapsed=True
            )

    try:
        total_volume = _tum_penakaran_total(draft)

        slot_volume.metric(
            "Volume yang ditakar (L)",
            f"{_tum_hitung_format(total_volume, 0)} L"
            if total_volume is not None else "—"
        )

    except KesalahanCerapanTUM as exc:
        slot_volume.warning(str(exc))
    c_tambah, c_hapus = st.columns(2)
    c_tambah.button("➕ Tambah Baris Penakaran", key=f"tum_penakaran_tambah_{nama}",
                    disabled=jumlah_baris >= TUM_PENAKARAN_MAX, on_click=_tum_penakaran_ubah,
                    args=(nama, 1), use_container_width=True)
    c_hapus.button("➖ Hapus Baris Terakhir", key=f"tum_penakaran_hapus_{nama}",
                   disabled=jumlah_baris <= TUM_PENAKARAN_MIN, on_click=_tum_penakaran_ubah,
                   args=(nama, -1), use_container_width=True)

    st.markdown("#### 3. Uji Kepekaan dan Tinggi Salib")

    col = st.columns(3)

    with col[0]:
        st.markdown("**Kondisi Awal**")

        inp(
            "AH28",
            "Tinggi salib t1 awal (mm)",
            placeholder="Contoh: 260"
        )

        inp(
            "AE33",
            "Tinggi t2 awal (mm)",
            placeholder="Contoh: 1634"
        )

    with col[1]:
        st.markdown("**Pengurangan Cairan**")

        inp(
            "AB27",
            "Volume keluar (L)",
            placeholder="Contoh: 10"
        )

        inp(
            "AH27",
            "Tinggi salib setelah dikurangi (mm)",
            placeholder="Contoh: 265"
        )

    with col[2]:
        st.markdown("**Penambahan Cairan**")

        inp(
            "AE29",
            "Volume masuk (L)",
            placeholder="Contoh: 20"
        )

        inp(
            "AH29",
            "Tinggi salib setelah ditambah (mm)",
            placeholder="Contoh: 256"
        )
    # =====================================================
    # HASIL KEPEKAAN DAN BATAS MINIMUM
    # =====================================================
    hasil_kepekaan = None
    batas_kepekaan = None

    try:
        volume_keluar = _tum_hitung_angka_ui(
            draft.get("AB27"), "AB27"
        )

        volume_masuk = _tum_hitung_angka_ui(
            draft.get("AE29"), "AE29"
        )

        tinggi_keluar = _tum_hitung_angka_ui(
            draft.get("AH27"), "AH27"
        )

        tinggi_masuk = _tum_hitung_angka_ui(
            draft.get("AH29"), "AH29"
        )

        if all(v is not None for v in [
            volume_keluar,
            volume_masuk,
            tinggi_keluar,
            tinggi_masuk
        ]):

            delta_volume = volume_keluar + volume_masuk
            delta_tinggi = tinggi_keluar - tinggi_masuk

            if (
                volume_keluar >= 0
                and volume_masuk >= 0
                and tinggi_keluar >= 0
                and tinggi_masuk >= 0
                and delta_volume > 0
                and delta_tinggi > 0
            ):
                hasil_kepekaan = (
                    delta_tinggi / delta_volume
                )
            else:
                st.warning(
                    "Periksa kembali volume dan tinggi salib."
                )

    except (KesalahanCerapanTUM, ValueError):
        st.warning("Periksa input uji kepekaan.")

    # Batas kepekaan berdasarkan isi nominal
    if nominal is not None and isfinite(nominal) and nominal > 0:
        batas_kepekaan = 2 / (nominal * 0.001)

    col_hasil, col_batas = st.columns(2)

    with col_hasil:
        st.metric(
            "Hasil Kepekaan",
            (
                f"{_tum_hitung_format(hasil_kepekaan, 6).rstrip('0').rstrip(',')} mm/L"
                if hasil_kepekaan is not None
                else "-"
            )
        )

    with col_batas:
        st.metric(
            "Kepekaan Minimum",
            (
                f"{_tum_hitung_format(batas_kepekaan, 6).rstrip('0').rstrip(',')} mm/L"
                if batas_kepekaan is not None
                else "-"
            )
        )
    # =====================================================
    # PENAKARAN RUANG KOSONG
    # =====================================================
    st.markdown("#### 4. Penakaran Ruang Kosong")

    key_jumlah_ruang = _tum_hitung_key(
        nama, "jumlah_ruang_kosong"
    )

    jumlah_ruang_tersimpan = max(
        [3] + [
            i + 1
            for i, sel in enumerate(VOLUME_RUANG_KOSONG)
            if not _kosong(draft.get(sel))
        ]
    )

    jumlah_ruang = max(
        jumlah_ruang_tersimpan,
        st.session_state.get(key_jumlah_ruang, 3)
    )

    jumlah_ruang = min(jumlah_ruang, 5)

    area_penakaran = st.container()

    if st.button(
        "➕ Tambah Penakaran",
        key=f"tum_tambah_ruang_kosong_{nama}",
        disabled=jumlah_ruang >= 5
    ):
        jumlah_ruang += 1

    st.session_state[key_jumlah_ruang] = jumlah_ruang

    with area_penakaran:

        cols = st.columns(jumlah_ruang)

        contoh_volume = ["1000", "100", "90", "50", "20"]

        for i in range(jumlah_ruang):
            with cols[i]:
                inp(
                    VOLUME_RUANG_KOSONG[i],
                    f"Volume {i + 1} (L)",
                    placeholder=f"Contoh: {contoh_volume[i]}"
                )

    # HITUNG TOTAL PENAKARAN RUANG KOSONG
    try:
        nilai_ruang = [
            _tum_hitung_angka_ui(draft.get(sel), sel)
            for sel in VOLUME_RUANG_KOSONG
        ]

        nilai_ruang = [
            v for v in nilai_ruang if v is not None
        ]

        if any(v < 0 for v in nilai_ruang):
            raise ValueError("Volume tidak boleh negatif.")

        total_ruang_kosong = (
            sum(nilai_ruang) if nilai_ruang else None
        )

        col_total, col_batas = st.columns(2)

        with col_total:
            st.metric(
                "Total Ruang Kosong",
                (
                    f"{_tum_hitung_format(total_ruang_kosong, 3).rstrip('0').rstrip(',')} L"
                    if total_ruang_kosong is not None
                    else "-"
                )
            )

        with col_batas:
            if nominal is not None and nominal > 0:
                batas_ruang = nominal * 0.0075

                st.metric(
                    "Batas Minimum (0,75%)",
                    f"{_tum_hitung_format(batas_ruang, 3).rstrip('0').rstrip(',')} L"
                )
            else:
                st.metric("Batas Minimum (0,75%)", "-")

    except (KesalahanCerapanTUM, ValueError):
        st.warning("Periksa kembali input volume ruang kosong.")

    # =====================================================
    # 5. PENGUJIAN CAIRAN TERTINGGAL
    # =====================================================
    st.markdown("#### 5. Pengujian Cairan Tertinggal")

    col1, col2 = st.columns(2)

    with col1:
        inp(
            "R64",
            "Volume cairan tertinggal (L)",
            placeholder="Contoh: 4"
        )

    with col2:
        if nominal is not None and nominal > 0:

            batas_cairan = nominal * 0.0005

            st.metric(
                "Batas Maksimum (0,05%)",
                f"{_tum_hitung_format(batas_cairan, 3).rstrip('0').rstrip(',')} L"
            )

        else:
            st.metric("Batas Maksimum (0,05%)", "-")

    # =====================================================
    # 6. KONTROL TINGGI TUM
    # =====================================================
    st.markdown("#### 6. Kontrol Tinggi TUM")

    t1_awal = None
    t2_awal = None
    tinggi_total = None

    try:
        t1_awal = _tum_hitung_angka_ui(
            draft.get("AH28"), "AH28"
        )

        t2_awal = _tum_hitung_angka_ui(
            draft.get("AE33"), "AE33"
        )

        if t1_awal is not None and t2_awal is not None:
            if t1_awal >= 0 and t2_awal >= 0:
                tinggi_total = t1_awal + t2_awal

    except (KesalahanCerapanTUM, ValueError):
        st.warning("Periksa kembali nilai t1 dan t2.")

    def format_tinggi(nilai):
        if nilai is None:
            return "-"

        return (
            f"{_tum_hitung_format(nilai, 3).rstrip('0').rstrip(',')} mm"
        )

    col1, col2, col3 = st.columns(3)

    with col1:
        st.metric(
            "Tinggi t1 Awal",
            format_tinggi(t1_awal)
        )

    with col2:
        st.metric(
            "Tinggi t2 Awal",
            format_tinggi(t2_awal)
        )

    with col3:
        st.metric(
            "Total Tinggi (T)",
            format_tinggi(tinggi_total)
        )

    # Semua kompartemen dievaluasi ulang saat render, termasuk yang tidak dipilih.
    # Jika sebuah input dihapus/invalid, hasil lama tidak ikut bertahan.
    hasil_semua, status = _tum_hitung_kalkulasi_semua(
        drafts, nama_aktif, merek, metode, suhu_dasar
    )
    st.session_state[TUM_HITUNG_DRAFT] = drafts
    st.session_state[TUM_HITUNG_HASIL] = hasil_semua

    st.markdown("---")
    st.markdown("#### Status perhitungan kompartemen")
    labels = {"kosong": "Belum diisi", "belum_lengkap": "Belum lengkap",
              "invalid": "Periksa input", "tidak_sesuai": "Metode/suhu tidak sesuai",
              "terhitung": "Terhitung"}
    st.caption(" | ".join(f"{n}: {labels[status[n][0]]}" for n in nama_aktif))

    kode, pesan = status[nama]
    if kode == "terhitung":
        hasil = hasil_semua[nama]
        if nominal is not None and nominal > 0 and not isclose(
            hasil["sel_excel"]["AC39"], nominal, rel_tol=0, abs_tol=1e-9
        ):
            st.warning("Volume seharusnya menurut rumus Excel (AC39) berbeda dari isi nominal "
                       "kompartemen pada identitas. Periksa kembali sebelum menerbitkan SKHP.")
        _tum_hitung_tabel_hasil(hasil)
    elif kode == "kosong":
        st.info(pesan)
    elif kode == "belum_lengkap":
        st.info(f"Lengkapi data untuk menampilkan hasil: {pesan}.")
    else:
        st.warning(pesan)
    return hasil_semua


def render_kontrol_kompartemen_tum(saved):

    if "tum_jumlah_kompartemen" not in st.session_state:
        st.session_state.tum_jumlah_kompartemen = int(
            saved.get("jumlah_kompartemen", 1)
        )

    jumlah_kompartemen = max(
        1,
        min(4, int(st.session_state.tum_jumlah_kompartemen))
    )

    st.session_state.tum_jumlah_kompartemen = jumlah_kompartemen

    key_jumlah = "tum_jumlah_kompartemen_display"

    if st.session_state.get(key_jumlah) != jumlah_kompartemen:
        st.session_state[key_jumlah] = jumlah_kompartemen

    def ubah_jumlah_kompartemen():

        target = int(st.session_state[key_jumlah])

        while st.session_state.tum_jumlah_kompartemen < target:
            tambah_kompartemen_tum()

        while st.session_state.tum_jumlah_kompartemen > target:
            hapus_kompartemen_tum()

    col_jumlah, _ = st.columns([1, 3])

    with col_jumlah:
        st.number_input(
            "Jumlah Kompartemen",
            min_value=1,
            max_value=4,
            step=1,
            key=key_jumlah,
            on_change=ubah_jumlah_kompartemen,
        )

    return int(st.session_state.tum_jumlah_kompartemen)


# =========================================================
# INTEGRASI KEDUA CERAPAN TUM (TAHAP 3)
# =========================================================
TUM_MODE_CERAPAN_EXCEL = "excel"
TUM_MODE_CERAPAN_MANUAL = "manual"
TUM_HITUNG_SUMBER_RUANG = "tum_cerapan_hitung_sumber_ruang"
TUM_TEKNIS_MANUAL_DRAFT = "tum_teknis_manual_draft"
TUM_HITUNG_UNSAVED = "tum_cerapan_hitung_unsaved"
TUM_TEKNIS_OTOMATIS = ("t1", "t2", "T", "kepekaan", "ruang_kosong")
TUM_TEKNIS_MANUAL = ("t3", "t4", "D", "P", "Q", "S")
TUM_SUMBER_RUANG = ("AG61", "AM33")


def _tum_pulihkan_cerapan(saved):
    """Pulihkan snapshot lokal, tanpa mengisi hasil pengujian baru dari riwayat."""
    snapshots = saved.get("cerapan_perhitungan", {})
    if not isinstance(snapshots, dict):
        snapshots = {}
    if TUM_HITUNG_DRAFT not in st.session_state:
        st.session_state[TUM_HITUNG_DRAFT] = {}
        for nama, snap in snapshots.items():
            if nama in NAMA_KOMPARTEMEN and isinstance(snap, dict):
                inp = _tum_json_obj(snap.get("input"))
                st.session_state[TUM_HITUNG_DRAFT][nama] = {
                    sel: "" if inp.get(sel) is None else str(inp[sel])
                    for sel in TUM_SEL_UI
                }
                draft = st.session_state[TUM_HITUNG_DRAFT][nama]
                if TUM_PENAKARAN_JUMLAH in inp:
                    draft[TUM_PENAKARAN_JUMLAH] = inp[TUM_PENAKARAN_JUMLAH]
                    for no, row in enumerate(inp.get(TUM_PENAKARAN_TAMBAHAN, []), 4):
                        for sel, key in zip(_tum_penakaran_sel(no), ("volume", "ts", "tm")):
                            draft[sel] = "" if row.get(key) is None else str(row[key])
    if TUM_HITUNG_SUMBER_RUANG not in st.session_state:
        st.session_state[TUM_HITUNG_SUMBER_RUANG] = {
            nama: snap.get("sumber_ruang_kosong")
            for nama, snap in snapshots.items()
            if isinstance(snap, dict) and snap.get("sumber_ruang_kosong") in TUM_SUMBER_RUANG
        }


def _tum_mode_cerapan_aktif(saved, metode, suhu_dasar, gunakan_excel_edit=False):
    """Excel hanya berlaku pada metode/suhu yang ada di sumber pengguna."""
    if metode != "Penakaran masuk" or not isclose(float(suhu_dasar), 28.0, rel_tol=0, abs_tol=1e-9):
        return TUM_MODE_CERAPAN_MANUAL
    # Edit pengujian lama tanpa cerapan Excel tidak diubah secara otomatis.
    if saved.get("_edit_pengujian_id") and saved.get("mode_cerapan_tum") != TUM_MODE_CERAPAN_EXCEL and not saved.get("cerapan_perhitungan"):
        return TUM_MODE_CERAPAN_EXCEL if gunakan_excel_edit else TUM_MODE_CERAPAN_MANUAL
    return TUM_MODE_CERAPAN_EXCEL


def _tum_teknis_paket_snapshot(nama_aktif, hasil_hitung, sumber_ruang):
    """Salin hasil yang lengkap saja; AG61/AM33 tidak boleh tertukar."""
    paket = {}
    for nama in nama_aktif:
        hasil = hasil_hitung.get(nama)
        sumber = sumber_ruang.get(nama)
        if not isinstance(hasil, dict) or sumber not in TUM_SUMBER_RUANG:
            continue
        snap = deepcopy(hasil)
        nilai = snap["sel_excel"][sumber]
        if not isinstance(nilai, Real) or not isfinite(nilai) or nilai < 0:
            continue
        teknis = dict(snap["data_teknis"])
        teknis["ruang_kosong"] = nilai
        snap["sumber_ruang_kosong"] = sumber
        snap["data_teknis_terintegrasi"] = teknis
        paket[nama] = snap
    return paket


def _validasi_integrasi_tum(data):
    if data.get("mode_cerapan_tum") != TUM_MODE_CERAPAN_EXCEL:
        return []
    errors = []
    jumlah = int(data.get("jumlah_kompartemen", 1))
    nama_aktif = NAMA_KOMPARTEMEN[:jumlah]
    if data.get("metode") != "Penakaran masuk" or not isclose(
        float(data.get("suhu_dasar", 28)), 28.0, rel_tol=0, abs_tol=1e-9
    ):
        errors.append("Cerapan Excel hanya untuk Penakaran masuk pada suhu dasar 28 °C.")
    paket = data.get("cerapan_perhitungan", {})
    teknis = data.get("data_kompartemen", [])
    nominal = data.get("isi_nominal_list", [])
    if not 1 <= jumlah <= len(NAMA_KOMPARTEMEN):
        return ["Jumlah kompartemen di luar rentang 1–4."]
    if not isinstance(paket, dict) or not isinstance(teknis, list) or not isinstance(nominal, list):
        return ["Struktur cerapan perhitungan atau data teknis tidak valid."]
    if set(paket) != set(nama_aktif) or len(teknis) != jumlah:
        errors.append("Snapshot cerapan dan data teknis harus tersedia tepat satu untuk setiap kompartemen.")
    if len(nominal) != jumlah or any(not isfinite(safe_float(n)) or safe_float(n) <= 0 for n in nominal):
        errors.append("Isi nominal setiap kompartemen harus diisi dan jumlahnya sesuai jumlah kompartemen.")
    for i, nama in enumerate(nama_aktif):
        snap = paket.get(nama)
        if not snap:
            errors.append(f"Kompartemen {nama}: lengkapi Cerapan Perhitungan dan pilih sumber ruang kosong.")
            continue
        try:
            verifikasi = hitung_cerapan_tum(snap["input"])
            if snap.get("versi_rumus") != verifikasi["versi_rumus"]:
                raise KesalahanCerapanTUM("Versi rumus cerapan tidak sesuai.")
            sumber = snap["sumber_ruang_kosong"]
            if sumber not in TUM_SUMBER_RUANG:
                raise KesalahanCerapanTUM("Sumber ruang kosong belum dipilih.")
            expected = dict(verifikasi["data_teknis"])
            expected["ruang_kosong"] = verifikasi["sel_excel"][sumber]
            if expected["ruang_kosong"] < 0:
                raise KesalahanCerapanTUM("Ruang kosong tidak boleh negatif.")
            unit = teknis[i]
            if unit.get("kompartemen") != nama:
                raise KesalahanCerapanTUM("Identitas kompartemen tidak sesuai.")
            for field in TUM_TEKNIS_OTOMATIS:
                aktual = unit.get(field)
                if not isinstance(aktual, Real) or not isclose(
                    aktual, expected[field], rel_tol=1e-12, abs_tol=1e-9
                ):
                    raise KesalahanCerapanTUM(f"{field} tidak sesuai hasil perhitungan terbaru.")
        except (KesalahanCerapanTUM, KeyError, IndexError, TypeError, AttributeError, ArithmeticError) as exc:
            errors.append(f"Kompartemen {nama}: {exc}")
    return errors


def _tum_siapkan_cerapan_perhitungan_pdf(data):
    """Gunakan snapshot tersimpan, periksa ulang rumus sebelum mencetak."""
    if data.get("mode_cerapan_tum") != TUM_MODE_CERAPAN_EXCEL:
        raise ValueError("Pengujian ini tidak memiliki Cerapan Perhitungan Excel.")
    errors = _validasi_integrasi_tum(data)
    if errors:
        raise ValueError("; ".join(errors))
    siap = deepcopy(data)
    for nama, snap in siap["cerapan_perhitungan"].items():
        baru = hitung_cerapan_tum(snap["input"])
        if data.get("merek_tangki") and str(baru["input"].get("I8") or "").strip() != str(data["merek_tangki"]).strip():
            raise ValueError(f"Kompartemen {nama}: identitas merek tidak sesuai dengan cerapan.")
        if (baru["sel_excel"] != snap.get("sel_excel")
                or baru["hasil_perhitungan"] != snap.get("hasil_perhitungan")
                or baru["data_teknis"] != snap.get("data_teknis")):
            raise ValueError(f"Kompartemen {nama}: hasil perhitungan berubah. Simpan ulang data.")
        sumber = snap["sumber_ruang_kosong"]
        baru["sumber_ruang_kosong"] = sumber
        baru["data_teknis_terintegrasi"] = {
            **baru["data_teknis"], "ruang_kosong": baru["sel_excel"][sumber]
        }
        if baru["data_teknis_terintegrasi"] != snap.get("data_teknis_terintegrasi"):
            raise ValueError(f"Kompartemen {nama}: snapshot data teknis tidak konsisten.")
        siap["cerapan_perhitungan"][nama] = baru
    return siap


def render_generate_cerapan_perhitungan_tum(data):
    """Generate/download PDF baru, tidak melakukan penyimpanan database."""
    with st.container(border=True):
        st.markdown("### 🧮 Cerapan Perhitungan TUM")
        if st.button(
            "Generate Cerapan Perhitungan",
            type="primary",
            use_container_width=True,
            key="tum_generate_cerapan_perhitungan",
        ):
            files = st.session_state.tum_generated_files
            files.pop("cerapan_perhitungan", None)
            files.pop("cerapan_perhitungan_nama", None)
            try:
                # Import lokal agar alur manual lama tetap tersedia jika file
                # generator baru belum ditempatkan di folder modul.
                from modules.tangki_ukur_mobil.cerapan_perhitungan_tum_generator import (
                    generate_cerapan_perhitungan_tum_pdf
                )
                siap = _tum_siapkan_cerapan_perhitungan_pdf(data)
                label_order = str(data.get("nomor_order") or "TUM")
                nama_aman = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label_order)[:100]
                nama_download = f"Cerapan_Perhitungan_TUM_{nama_aman}.pdf"
                OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                # Nama fisik unik mencegah tab/sesi lain menimpa PDF.
                filename = OUTPUT_DIR / f"Cerapan_Perhitungan_TUM_{nama_aman}_{uuid4().hex}.pdf"
                generate_cerapan_perhitungan_tum_pdf(siap, filename)
                files["cerapan_perhitungan"] = str(filename)
                files["cerapan_perhitungan_nama"] = nama_download
                st.success("✅ Cerapan Perhitungan TUM berhasil dibuat.")
            except Exception as exc:
                st.error(f"Gagal membuat Cerapan Perhitungan TUM: {exc}")
        files = st.session_state.tum_generated_files
        path = files.get("cerapan_perhitungan")
        if path and Path(path).is_file():
            st.download_button(
                "⬇️ Download Cerapan Perhitungan",
                data=Path(path).read_bytes(),
                file_name=files.get("cerapan_perhitungan_nama", "Cerapan_Perhitungan_TUM.pdf"),
                mime="application/pdf",
                use_container_width=True,
                key="tum_download_cerapan_perhitungan",
            )
        else:
            st.caption("Cerapan perhitungan belum digenerate.")


def render_ringkasan_perhitungan_tum(data):
    st.subheader("🧮 Ringkasan Cerapan Perhitungan")
    rows = []
    for nama in NAMA_KOMPARTEMEN:
        snap = data.get("cerapan_perhitungan", {}).get(nama)
        if snap is None:
            continue
        h = snap["hasil_perhitungan"]
        rows.append({
            "Kompartemen": nama,
            "Volume terkoreksi (L)": h["volume_terkoreksi_l"],
            "Koreksi (L)": h["koreksi_l"],
            "Total penakaran (L)": h["ruang_kosong_total_penakaran_l"],
            "Interpolasi (L)": h["ruang_kosong_interpolasi_l"],
            "Sumber ruang kosong": snap["sumber_ruang_kosong"],
        })
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


def _tum_path_dokumen(data, prefix):
    order = str(data.get("nomor_order") or "TUM")
    nama_aman = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in order)[:100]
    nama = f"{prefix}_{nama_aman}.pdf"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return OUTPUT_DIR / f"{prefix}_{nama_aman}_{uuid4().hex}.pdf", nama


def _tum_periksa_file_pdf(path):
    if not path.is_file():
        raise RuntimeError("Generator tidak membuat file PDF.")
    with path.open("rb") as file:
        if file.read(5) != b"%PDF-":
            raise RuntimeError("File hasil generator bukan PDF yang valid.")


def _tum_download_dokumen(files, key, label, default):
    path = files.get(key)
    if path and Path(path).is_file():
        st.download_button(label, data=Path(path).read_bytes(),
                           file_name=files.get(f"{key}_nama", default), mime="application/pdf",
                           use_container_width=True, key=f"tum_download_{key}")
    else:
        st.caption("Dokumen belum digenerate.")


def render_generate_cerapan_teknis_tum(data, pakai_excel):
    with st.container(border=True):
        st.markdown("### 📝 Cerapan Data Teknis TUM" if pakai_excel else "### 📝 Cerapan Tangki Ukur Mobil")
        files = st.session_state.tum_generated_files
        if st.button("Generate Cerapan Data Teknis" if pakai_excel else "Generate Cerapan",
                     type="primary", use_container_width=True, key="tum_generate_cerapan"):
            files.pop("cerapan", None)
            files.pop("cerapan_nama", None)
            try:
                siap = _tum_siapkan_cerapan_perhitungan_pdf(data) if pakai_excel else deepcopy(data)
                path, nama = _tum_path_dokumen(data, "Cerapan_TUM")
                generate_cerapan_tangki_ukur_mobil_pdf(siap, str(path))
                _tum_periksa_file_pdf(path)
                files["cerapan"], files["cerapan_nama"] = str(path), nama
                st.success("✅ Cerapan Tangki Ukur Mobil berhasil dibuat.")
            except Exception as exc:
                st.error(f"❌ Gagal membuat Cerapan: {exc}")
        _tum_download_dokumen(files, "cerapan", "⬇️ Download Cerapan Data Teknis" if pakai_excel else "⬇️ Download Cerapan", "Cerapan_TUM.pdf")


def render_generate_sertifikat_tum(data):
    with st.container(border=True):
        st.markdown("### 📜 Sertifikat Tangki Ukur Mobil")
        files = st.session_state.tum_generated_files
        if st.button("Generate Sertifikat", type="primary", use_container_width=True,
                     key="tum_generate_sertifikat",
                     help="Terbitkan SKHP untuk hasil yang dinyatakan SAH oleh penera."):
            files.pop("sertifikat", None)
            files.pop("sertifikat_nama", None)
            path = None
            try:
                siap = _tum_data_siap_db(data)
                if str(siap.get("hasil_akhir", siap.get("hasil", "SAH"))).strip().upper() != "SAH":
                    raise ValueError("Pengujian tidak berstatus SAH. SKHP tidak dapat diterbitkan.")
                if not str(siap.get("nomor_sertifikat") or "").strip() or not str(siap.get("nomor_order") or "").strip():
                    raise ValueError("Nomor order dan nomor sertifikat wajib diisi.")
                # Buat PDF terlebih dahulu, tetapi jangan tampilkan unduhan
                # sampai seluruh data pengujian berhasil disimpan.
                path, nama = _tum_path_dokumen(data, "Sertifikat_TUM")
                generate_sertifikat_tangki_ukur_mobil_pdf(siap, str(path), siap["nomor_sertifikat"])
                _tum_periksa_file_pdf(path)
                pastikan_tum_tersimpan_db(data)
                files["sertifikat"], files["sertifikat_nama"] = str(path), nama
                st.success("✅ Sertifikat berhasil dibuat dan pengujian tersimpan ke Supabase.")
            except Exception as exc:
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                st.error(f"❌ Sertifikat belum diterbitkan: {exc}. Jika penyimpanan gagal, periksa Riwayat sebelum mencoba kembali.")
        if st.session_state.get("tum_sudah_disimpan_db"):
            _tum_download_dokumen(files, "sertifikat", "⬇️ Download Sertifikat", "Sertifikat_TUM.pdf")
        else:
            st.caption("Sertifikat tersedia setelah penyimpanan berhasil.")


def _tum_cerapan_berubah(saved, mode, paket, teknis, nominal):
    """Bandingkan draft dengan snapshot terakhir yang benar-benar disimpan."""
    if mode != TUM_MODE_CERAPAN_EXCEL and saved.get("mode_cerapan_tum") != TUM_MODE_CERAPAN_EXCEL:
        return False
    return (saved.get("mode_cerapan_tum") != mode
            or saved.get("cerapan_perhitungan", {}) != paket
            or saved.get("data_kompartemen", []) != teknis
            or saved.get("isi_nominal_list", []) != nominal)


def _tum_teknis_manual_unit(saved, nama, indeks):
    """Persist input manual di luar widget state agar navigasi tidak menghapusnya."""
    drafts = st.session_state.setdefault(TUM_TEKNIS_MANUAL_DRAFT, {})
    if nama not in drafts:
        lama = get_saved_kompartemen(saved, indeks)
        # Jika sumber sebelumnya Excel, nilai otomatis tidak dijadikan hasil
        # manual (terutama ketika pengguna berganti metode).
        fields = TUM_TEKNIS_MANUAL if saved.get("mode_cerapan_tum") == TUM_MODE_CERAPAN_EXCEL             else (*TUM_TEKNIS_MANUAL, "t1", "t2", "kepekaan", "ruang_kosong")
        drafts[nama] = {f: safe_float(lama.get(f, 0)) for f in fields}
    return drafts[nama]


def render_data_teknis(saved, jumlah_kompartemen=None, mode=TUM_MODE_CERAPAN_MANUAL, hasil_hitung=None):
    st.subheader("📐 Data Teknis Kompartemen")
    if jumlah_kompartemen is None:
        jumlah_kompartemen = render_kontrol_kompartemen_tum(saved)

    with st.expander("🖼️ Lihat Gambar Pengukuran Tangki Ukur Mobil"):
        gambar_tum = Path("assets/gambar_pengukuran_tum.png")
        if gambar_tum.exists():
            st.image(str(gambar_tum), use_container_width=True)
            st.caption("Referensi posisi pengukuran t1, t2, t3, t4, T, D, P, Q, dan S.")
        else:
            st.info("Gambar pengukuran TUM belum tersedia.")

    nama_aktif = NAMA_KOMPARTEMEN[:jumlah_kompartemen]
    excel = mode == TUM_MODE_CERAPAN_EXCEL
    hasil_hitung = hasil_hitung or {}
    sumber_ruang = st.session_state.setdefault(TUM_HITUNG_SUMBER_RUANG, {})
    if excel:
        st.caption("t1, t2, T, kepekaan dan ruang kosong berasal dari Cerapan Perhitungan. "
                   "Isi t3, t4, D, P, Q dan S secara manual.")
        belum = [nama for nama in nama_aktif if nama not in hasil_hitung]
        if belum:
            st.info("Lengkapi Cerapan Perhitungan kompartemen " + ", ".join(belum) +
                    ". Nilai otomatis belum tersedia.")
    else:
        st.caption("Mode data teknis manual. T dihitung dari t3 + t4 seperti aplikasi lama.")

    widths = [2.3] + [1.5] * jumlah_kompartemen
    header = st.columns(widths)
    header[0].markdown("**DATA TEKNIS**")
    for i, nama in enumerate(nama_aktif):
        header[i + 1].markdown(f"**{nama}**")
    manual = [_tum_teknis_manual_unit(saved, nama, i) for i, nama in enumerate(nama_aktif)]

    def auto_value(i, field):
        h = hasil_hitung.get(nama_aktif[i])
        return h["data_teknis"].get(field) if h else None

    def tampil_otomatis(value, desimal):
        if value is None:
            st.caption("Belum terhitung")
        else:
            st.markdown(f"**{_tum_hitung_format(value, desimal)}**")

    def row_field(label, field, fmt="%.0f", step=1.0, desimal=1):
        row = st.columns(widths)
        row[0].write(label)
        values = []
        for i, nama in enumerate(nama_aktif):
            with row[i + 1]:
                if excel and field in TUM_TEKNIS_OTOMATIS:
                    value = auto_value(i, field)
                    tampil_otomatis(value, desimal)
                else:
                    key = f"tum_{field}_{i + 1}"
                    if key not in st.session_state:
                        st.session_state[key] = float(manual[i].get(field, 0))
                    value = st.number_input(
                        f"{field} Kompartemen {nama}",
                        min_value=0.0, step=step, format=fmt, key=key,
                        label_visibility="collapsed",
                    )
                    manual[i][field] = value
                values.append(value)
        return values

    t1 = row_field("t1 (mm)", "t1")
    t2 = row_field("t2 (mm)", "t2")
    t3 = row_field("t3 (mm)", "t3")
    t4 = row_field("t4 (mm)", "t4")

    t_value = [auto_value(i, "T") if excel else t3[i] + t4[i] for i in range(jumlah_kompartemen)]
    row = st.columns(widths)
    row[0].markdown("**T (mm)**")
    for i, nama in enumerate(nama_aktif):
        with row[i + 1]:
            tampil_otomatis(t_value[i], 1)
            if excel and t_value[i] is not None and (t3[i] or t4[i]):
                t_manual = t3[i] + t4[i]
                if not isclose(t_value[i], t_manual, rel_tol=0, abs_tol=1e-9):
                    st.caption(f"t3+t4: {_tum_hitung_format(t_manual, 1)} mm (kontrol)")
    d = row_field("D (mm)", "D")
    p = row_field("P (mm)", "P")
    q = row_field("Q (mm)", "Q")
    s = row_field("S (mm)", "S")

    st.markdown("### Kepekaan")
    st.caption("Satuan: mm/L")
    kepekaan = row_field("Kepekaan", "kepekaan", fmt="%.3f", step=0.001, desimal=3)

    st.markdown("### Ruang Kosong")
    st.caption("Satuan: L")

    if excel:

        row = st.columns(widths)
        row[0].write("Ruang Kosong")

        ruang_kosong = []

        for i, nama in enumerate(nama_aktif):

            h = hasil_hitung.get(nama)

            with row[i + 1]:

                if not h:
                    sumber_ruang.pop(nama, None)
                    tampil_otomatis(None, 1)
                    ruang_kosong.append(None)
                    continue

                # Gunakan total penakaran ruang kosong
                nilai = h["sel_excel"]["AM33"]

                if (
                    nilai is not None
                    and isfinite(nilai)
                    and nilai >= 0
                ):
                    sumber_ruang[nama] = "AM33"

                    tampil_otomatis(nilai, 1)

                    ruang_kosong.append(nilai)

                else:
                    sumber_ruang.pop(nama, None)

                    tampil_otomatis(None, 1)

                    ruang_kosong.append(None)

    else:
        ruang_kosong = row_field(
            "Ruang Kosong",
            "ruang_kosong",
            desimal=1
        )

    hasil = [
        {"kompartemen": nama,
         "t1": t1[i], "t2": t2[i], "t3": t3[i], "t4": t4[i],
         "T": t_value[i], "D": d[i], "P": p[i], "Q": q[i], "S": s[i],
         "kepekaan": kepekaan[i], "ruang_kosong": ruang_kosong[i]}
        for i, nama in enumerate(nama_aktif)
    ]
    return hasil, jumlah_kompartemen


# =========================================================
# TAMBAH / COPY KOMPARTEMEN
# =========================================================
def tambah_kompartemen_tum():
    jumlah = int(
        st.session_state.get(
            "tum_jumlah_kompartemen",
            1
        )
    )

    if jumlah < 4:
        _tum_hitung_bersihkan_kompartemen(NAMA_KOMPARTEMEN[jumlah])
        st.session_state.tum_jumlah_kompartemen = (
            jumlah + 1
        )


def tambah_copy_kompartemen_tum():
    jumlah = int(
        st.session_state.get(
            "tum_jumlah_kompartemen",
            1
        )
    )

    if jumlah >= 4:
        return

    sumber = jumlah
    tujuan = jumlah + 1
    # Copy hanya data teknis lama; hasil ukur cerapan perhitungan baru tetap kosong.
    _tum_hitung_bersihkan_kompartemen(NAMA_KOMPARTEMEN[jumlah])

    # Copy manual fields only when Excel mode is active. In the old
    # manual workflow preserve the previous Copy behavior.
    fields = TUM_TEKNIS_MANUAL if st.session_state.get("tum_cerapan_mode_aktif") == TUM_MODE_CERAPAN_EXCEL else (
        "t1", "t2", *TUM_TEKNIS_MANUAL, "kepekaan", "ruang_kosong"
    )
    draft = st.session_state.setdefault(TUM_TEKNIS_MANUAL_DRAFT, {})
    asal = draft.get(NAMA_KOMPARTEMEN[sumber - 1], {})
    target = draft.setdefault(NAMA_KOMPARTEMEN[tujuan - 1], {})
    for field in fields:
        nilai = st.session_state.get(f"tum_{field}_{sumber}", asal.get(field, 0.0))
        st.session_state[f"tum_{field}_{tujuan}"] = nilai
        target[field] = nilai

    st.session_state.tum_jumlah_kompartemen = (
        tujuan
    )

def hapus_kompartemen_tum():
    jumlah = int(
        st.session_state.get(
            "tum_jumlah_kompartemen",
            1
        )
    )

    if jumlah <= 1:
        return

    fields = [
        "t1",
        "t2",
        "t3",
        "t4",
        "D",
        "P",
        "Q",
        "S",
        "kepekaan",
        "ruang_kosong",
    ]

    for field in fields:
        st.session_state.pop(
            f"tum_{field}_{jumlah}",
            None
        )

    _tum_hitung_bersihkan_kompartemen(NAMA_KOMPARTEMEN[jumlah - 1])
    st.session_state.tum_jumlah_kompartemen = (
        jumlah - 1
    )
# =========================================================
# GUNAKAN RIWAYAT UNTUK EDIT TUM
# =========================================================
def gunakan_data_lama_untuk_edit_tum(
    riwayat
):
    pengujian_id = (
        riwayat.get(
            "id"
        )
    )

    data_riwayat = dict(
        riwayat.get(
            "data",
            {}
        )
        or {}
    )

    if pengujian_id is None:
        raise ValueError(
            "ID pengujian Tangki Ukur Mobil "
            "tidak ditemukan."
        )

    # =====================================================
    # TANDAI SEBAGAI EDIT
    # =====================================================
    data_riwayat[
        "_edit_pengujian_id"
    ] = pengujian_id

    # =====================================================
    # BERSIHKAN STATE TUM LAMA
    # =====================================================
    for key in list(
        st.session_state.keys()
    ):
        if key.startswith(
            "tum_"
        ):
            st.session_state.pop(
                key,
                None
            )

    # =====================================================
    # MASUKKAN DATA RIWAYAT KE FORM
    # =====================================================
    st.session_state[
        "tum_saved_data"
    ] = data_riwayat

    st.session_state[
        "tum_edit_pengujian_id"
    ] = pengujian_id

    st.session_state[
        "tum_sudah_disimpan_db"
    ] = False

    st.session_state[
        "tum_last_pengujian_id"
    ] = None

    st.session_state[
        "tum_generated_files"
    ] = {}

    st.session_state[
        "tum_mode"
    ] = MODE_INPUT


# =========================================================
# GUNAKAN RIWAYAT UNTUK PENGUJIAN BARU TUM
# =========================================================
def gunakan_riwayat_untuk_pengujian_baru_tum(
    riwayat
):
    data_lama = dict(
        riwayat.get(
            "data",
            {}
        )
        or {}
    )

    uttp_id = (
        data_lama.get(
            "_uttp_id"
        )
    )

    if uttp_id is None:
        raise ValueError(
            "Master Tangki Ukur Mobil "
            "pada riwayat tidak ditemukan."
        )

    tanggal_baru = (
        date.today()
    )

    masa_baru = (
        tambah_2_tahun(
            tanggal_baru
        )
    )

    # =====================================================
    # DATA KEGIATAN BARU
    #
    # Identitas tangki tetap.
    # Data teknis pengujian lama TIDAK dibawa.
    # =====================================================
    data_baru = {
        "_edit_pengujian_id": None,

        # Master UTTP lama tetap dipakai
        "_uttp_id": (
            uttp_id
        ),

        # =================================================
        # PERUSAHAAN
        # =================================================
        "pemilik": (
            data_lama.get(
                "pemilik",
                ""
            )
        ),

        "alamat": (
            data_lama.get(
                "alamat",
                ""
            )
        ),

        # =================================================
        # IDENTITAS TANGKI
        # =================================================
        "nama_alat": (
            data_lama.get(
                "nama_alat",
                "Tangki Ukur Mobil"
            )
        ),

        "jenis_cairan": (
            data_lama.get(
                "jenis_cairan",
                ""
            )
        ),

        "isi_nominal": (
            data_lama.get(
                "isi_nominal",
                0
            )
        ),

        "isi_nominal_list": deepcopy(data_lama.get("isi_nominal_list") or []),
        "satuan_isi_nominal": "L",

        "merek_tangki": (
            data_lama.get(
                "merek_tangki",
                ""
            )
        ),

        "tipe_no_seri_tangki": (
            data_lama.get(
                "tipe_no_seri_tangki",
                ""
            )
        ),

        # =================================================
        # KENDARAAN
        # =================================================
        "merek_kendaraan": (
            data_lama.get(
                "merek_kendaraan",
                ""
            )
        ),

        "nomor_chasis_no_mesin": (
            data_lama.get(
                "nomor_chasis_no_mesin",
                data_lama.get(
                    "nomor_rangka_no_mesin",
                    ""
                )
            )
        ),

        "nomor_rangka_no_mesin": (
            data_lama.get(
                "nomor_chasis_no_mesin",
                data_lama.get(
                    "nomor_rangka_no_mesin",
                    ""
                )
            )
        ),

        "nomor_polisi": (
            data_lama.get(
                "nomor_polisi",
                ""
            )
        ),

        # =================================================
        # KEGIATAN BARU
        # =================================================
        "jenis_pengujian": (
            "Tera Ulang"
        ),

        "keterangan": (
            "Tera Ulang"
        ),

        "lokasi_pengujian": (
            data_lama.get(
                "lokasi_pengujian",
                "Perusahaan"
            )
        ),

        "tanggal_pengujian": (
            tanggal_baru.isoformat()
        ),

        "tanggal": (
            tanggal_baru.isoformat()
        ),

        "tanggal_penera": (
            format_tanggal_indonesia(
                tanggal_baru
            )
        ),

        "tanggal_tanda_tangan": (
            tanggal_baru.isoformat()
        ),

        "masa_berlaku": (
            masa_baru.isoformat()
        ),

        "masa_berlaku_indonesia": (
            format_tanggal_indonesia(
                masa_baru
            )
        ),

        "metode": (
            data_lama.get(
                "metode",
                "Penakaran masuk"
            )
        ),

        "suhu_dasar": (
            data_lama.get(
                "suhu_dasar",
                28.0
            )
        ),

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

        # =================================================
        # PENERA
        # Boleh dipakai sebagai default.
        # =================================================
        "nama_penera_1": (
            data_lama.get(
                "nama_penera_1",
                ""
            )
        ),

        "nip_penera_1": (
            data_lama.get(
                "nip_penera_1",
                ""
            )
        ),

        "golongan_penera_1": (
            data_lama.get(
                "golongan_penera_1",
                ""
            )
        ),

        "nama_penera_2": (
            data_lama.get(
                "nama_penera_2",
                ""
            )
        ),

        "nip_penera_2": (
            data_lama.get(
                "nip_penera_2",
                ""
            )
        ),

        "golongan_penera_2": (
            data_lama.get(
                "golongan_penera_2",
                ""
            )
        ),

        # =================================================
        # JUMLAH KOMPARTEMEN
        # Berasal dari master UTTP.
        # =================================================
        "jumlah_kompartemen": int(
            data_lama.get(
                "jumlah_kompartemen",
                1
            )
            or 1
        ),

        # =================================================
        # PENTING:
        # HASIL TEKNIS LAMA TIDAK DIBAWA
        # =================================================
        "data_kompartemen": [],
    }

    # =====================================================
    # BERSIHKAN STATE
    # =====================================================
    for key in list(
        st.session_state.keys()
    ):
        if key.startswith(
            "tum_"
        ):
            st.session_state.pop(
                key,
                None
            )

    # Ini kegiatan BARU, bukan Edit
    st.session_state.pop(
        "tum_edit_pengujian_id",
        None
    )

    st.session_state[
        "tum_saved_data"
    ] = data_baru

    st.session_state[
        "tum_sudah_disimpan_db"
    ] = False

    st.session_state[
        "tum_last_pengujian_id"
    ] = None

    st.session_state[
        "tum_generated_files"
    ] = {}

    st.session_state[
        "tum_mode"
    ] = MODE_INPUT
# =========================================================
# MAIN APP
# =========================================================
def run():
    init_tum_state()

    st.title(
        "🚛 Pengujian Tangki Ukur Mobil"
    )

    render_navigation()

    st.markdown("---")

    with st.sidebar:
        st.header(
            "📋 Menu Navigasi"
        )

        mode = st.radio(
            "Pilih Mode:",
            [
                MODE_INPUT,
                MODE_PREVIEW,
                MODE_HISTORY,
            ],
            key="tum_mode"
        )

    # =====================================================
    # INPUT
    # =====================================================
    if mode == MODE_INPUT:
        st.header(
            "Masukkan Data Pengujian Tangki Ukur Mobil"
        )
        if st.session_state.get("tum_sudah_disimpan_db"):
            st.success("Pengujian ini telah tersimpan. Pilih tindakan untuk melanjutkan.")
            col_edit, col_baru = st.columns(2)
            col_edit.button("✏️ Edit Pengujian Ini", key="tum_edit_final_input", on_click=kembali_ke_input_tum, use_container_width=True)
            col_baru.button("➕ Pengujian Baru", key="tum_baru_final_input", on_click=reset_form_tum, use_container_width=True)
            return
        if st.session_state.get(
            "tum_edit_pengujian_id"
        ):
            st.warning(
                "✏️ Anda sedang mengedit pengujian "
                "Tangki Ukur Mobil yang sudah tersimpan."
            )
        saved = (
            st.session_state
            .tum_saved_data
        )

        # =========================================================
        # IDENTITAS PEMILIK
        # =========================================================
        st.subheader(
            "🏢 Identitas Pemilik"
        )

        df_perusahaan = (
            st.session_state.get(
                "tum_data_perusahaan"
            )
        )

        if (
            df_perusahaan is not None
            and not df_perusahaan.empty
        ):

            options = (
                df_perusahaan[
                    "Nama Perusahaan"
                ]
                .dropna()
                .astype(str)
                .str.strip()
                .tolist()
            )

            if (
                "tum_perusahaan_select"
                not in st.session_state
            ):
                nama_lama = str(
                    st.session_state.get(
                        "tum_nama_perusahaan",
                        ""
                    )
                    or ""
                ).strip()

                st.session_state[
                    "tum_perusahaan_select"
                ] = (
                    nama_lama
                    if nama_lama in options
                    else ""
                )

            st.selectbox(
                "Cari & Pilih Nama Perusahaan",
                options=[""] + options,
                placeholder=(
                    "Ketik atau pilih perusahaan..."
                ),
                key="tum_perusahaan_select",
                on_change=(
                    update_perusahaan_tum
                ),
                disabled=(
                    st.session_state.get(
                        "tum_input_manual_perusahaan",
                        False
                    )
                ),
            )

            selected_perusahaan = str(
                st.session_state.get(
                    "tum_perusahaan_select",
                    ""
                )
                or ""
            ).strip()

            if (
                selected_perusahaan
                and not st.session_state.get(
                    "tum_input_manual_perusahaan",
                    False
                )
            ):
                st.session_state[
                    "tum_nama_perusahaan"
                ] = selected_perusahaan

            st.text_area(
                "Alamat",
                height=90,
                key="tum_alamat"
            )

            st.checkbox(
                "Input manual nama perusahaan",
                key=(
                    "tum_input_manual_perusahaan"
                ),
            )

            if st.session_state.get(
                "tum_input_manual_perusahaan",
                False
            ):
                st.text_input(
                    "Nama Pemilik / Perusahaan",
                    key=(
                        "tum_nama_perusahaan"
                    ),
                )

        else:

            st.warning(
                "Master perusahaan belum tersedia."
            )

            st.text_input(
                "Nama Pemilik / Perusahaan",
                key="tum_nama_perusahaan",
            )

            st.text_area(
                "Alamat",
                height=90,
                key="tum_alamat",
            )


        if st.session_state.get(
            "tum_input_manual_perusahaan",
            False
        ):
            pemilik = str(
                st.session_state.get(
                    "tum_nama_perusahaan",
                    ""
                )
                or ""
            ).strip()

        else:
            pemilik = str(
                st.session_state.get(
                    "tum_perusahaan_select",
                    ""
                )
                or st.session_state.get(
                    "tum_nama_perusahaan",
                    ""
                )
                or ""
            ).strip()


        alamat = str(
            st.session_state.get(
                "tum_alamat",
                ""
            )
            or ""
        ).strip()


        st.markdown("---")


        # =========================================================
        # NOMOR DOKUMEN
        # =========================================================
        st.subheader(
            "📊 Nomor Dokumen"
        )

        col_tgl1, col_tgl2 = (
            st.columns(2)
        )

        with col_tgl1:

            tanggal_pengujian = (
                st.date_input(
                    "Tanggal Pengujian",
                    key=(
                        "tum_tanggal_pengujian"
                    ),
                    on_change=(
                        update_tanggal_tum
                    ),
                )
            )

        with col_tgl2:

            tanggal_tanda_tangan = (
                st.date_input(
                    "Tanggal Sertifikat",
                    key=(
                        "tum_tanggal_tanda_tangan"
                    ),
                )
            )


        if st.button(
            "🔢 Generate Nomor Order & Sertifikat",
            type="primary",
            use_container_width=True,
            key="tum_generate_nomor",
        ):

            supabase_nomor = (
                get_supabase_tum()
            )

            nomor_order_baru = (
                ambil_nomor_order_tum_berikutnya(
                    tanggal_pengujian,
                    supabase_nomor,
                )
            )

            nomor_sertifikat_baru = (
                ambil_nomor_sertifikat_tum_berikutnya(
                    tanggal_tanda_tangan,
                    supabase_nomor,
                )
            )

            st.session_state[
                "tum_nomor_order"
            ] = nomor_order_baru

            st.session_state[
                "tum_nomor_order_widget"
            ] = nomor_order_baru

            st.session_state[
                "tum_nomor_sertifikat"
            ] = nomor_sertifikat_baru

            st.session_state[
                "tum_nomor_sertifikat_widget"
            ] = nomor_sertifikat_baru


        if (
            "tum_nomor_order_widget"
            not in st.session_state
        ):
            st.session_state[
                "tum_nomor_order_widget"
            ] = str(
                st.session_state.get(
                    "tum_nomor_order",
                    ""
                )
                or ""
            )


        if (
            "tum_nomor_sertifikat_widget"
            not in st.session_state
        ):
            st.session_state[
                "tum_nomor_sertifikat_widget"
            ] = str(
                st.session_state.get(
                    "tum_nomor_sertifikat",
                    ""
                )
                or ""
            )


        col_no1, col_no2 = (
            st.columns(2)
        )

        with col_no1:

            nomor_order = st.text_input(
                "Nomor Order",
                key=(
                    "tum_nomor_order_widget"
                ),
                on_change=(
                    sinkron_nomor_order_tum
                ),
            )

        with col_no2:

            nomor_sertifikat = (
                st.text_input(
                    "Nomor Sertifikat",
                    key=(
                        "tum_nomor_sertifikat_widget"
                    ),
                    on_change=(
                        sinkron_nomor_sertifikat_tum
                    ),
                )
            )


        st.session_state[
            "tum_nomor_order"
        ] = nomor_order

        st.session_state[
            "tum_nomor_sertifikat"
        ] = nomor_sertifikat


        st.markdown("---")


        # =========================================================
        # FORM UTAMA
        # =========================================================
        col1, col2 = st.columns(2)

        # =================================================
        # DATA TANGKI DAN KENDARAAN
        # =================================================
        with col1:
            st.subheader(
                "Data Tangki & Kendaraan"
            )

            jenis_cairan = st.text_input(
                "Jenis Cairan",
                value=str(
                    saved.get(
                        "jenis_cairan",
                        ""
                    )
                ),
                placeholder="Contoh: BBM atau KIMIA",
                key="tum_jenis_cairan"
            )

            nama_alat = (
                f'Tangki Ukur untuk cairan '
                f'"{jenis_cairan}"'
            )

            st.text_input(
                "Alat Ukur yang Ditera",
                value=nama_alat,
                disabled=True,
                key=(
                    f"tum_nama_alat_preview_"
                    f"{jenis_cairan}"
                ),
            )

            c_nominal, c_satuan = (
                st.columns([3, 1])
            )

            with c_nominal:

                # =====================================================
                # DATA LAMA / DATA EDIT
                # =====================================================
                saved_nominal_list = saved.get(
                    "isi_nominal_list",
                    []
                )
            
                if not isinstance(
                    saved_nominal_list,
                    list
                ):
                    saved_nominal_list = []
            
                # =====================================================
                # JUMLAH INPUT ISI NOMINAL
                # =====================================================
                if (
                    "tum_jumlah_isi_nominal"
                    not in st.session_state
                ):
            
                    if saved_nominal_list:
            
                        st.session_state[
                            "tum_jumlah_isi_nominal"
                        ] = len(
                            saved_nominal_list
                        )
            
                    else:
            
                        # Data lama masih berupa:
                        # "5000"
                        # atau
                        # "5000 / 5000"
                        isi_nominal_lama = str(
                            saved.get(
                                "isi_nominal",
                                ""
                            )
                            or ""
                        ).strip()
            
                        if "/" in isi_nominal_lama:
            
                            nominal_lama_list = [
                                item.strip()
                                for item in (
                                    isi_nominal_lama.split(
                                        "/"
                                    )
                                )
                                if item.strip()
                            ]
            
                            st.session_state[
                                "tum_jumlah_isi_nominal"
                            ] = max(
                                1,
                                len(
                                    nominal_lama_list
                                ),
                            )
            
                        else:
            
                            st.session_state[
                                "tum_jumlah_isi_nominal"
                            ] = 1
            
                jumlah_isi_nominal = (
                    st.session_state[
                        "tum_jumlah_isi_nominal"
                    ]
                )
            
                # =====================================================
                # SIAPKAN NILAI LAMA
                # =====================================================
                isi_nominal_lama = str(
                    saved.get(
                        "isi_nominal",
                        ""
                    )
                    or ""
                ).strip()
            
                nominal_lama_list = [
                    item.strip()
                    for item in (
                        isi_nominal_lama.split(
                            "/"
                        )
                    )
                    if item.strip()
                ]
            
                isi_nominal_list = []
            
                # =====================================================
                # INPUT NOMINAL
                # =====================================================
                for i in range(
                    jumlah_isi_nominal
                ):
                
                    nilai_default = ""
                
                    if (
                        len(saved_nominal_list) > i
                    ):

                        nilai_saved = safe_float(
                            saved_nominal_list[i]
                        )

                        if float(
                            nilai_saved
                        ).is_integer():

                            nilai_default = (
                                f"{nilai_saved:.0f}"
                            )

                        else:

                            nilai_default = (
                                f"{nilai_saved:g}"
                            )
                
                    elif (
                        len(nominal_lama_list) > i
                    ):
                        nilai_default = str(
                            nominal_lama_list[i]
                        )
                
                    c_nominal_item, c_satuan_item = (
                        st.columns(
                            [4, 1]
                        )
                    )
                
                    with c_nominal_item:
                
                        isi_nominal_input = (
                            st.text_input(
                                (
                                    "Isi Nominal"
                                    if i == 0
                                    else (
                                        f"Isi Nominal "
                                        f"{i + 1}"
                                    )
                                ),
                                value=(
                                    nilai_default
                                ),
                                placeholder=(
                                    "Contoh: 5000"
                                ),
                                key=(
                                    f"tum_isi_nominal_{i}"
                                ),
                            )
                        )
                
                    with c_satuan_item:
                
                        st.text_input(
                            "Satuan",
                            value="L",
                            disabled=True,
                            key=(
                                f"tum_satuan_isi_nominal_{i}"
                            ),
                        )
                
                    isi_nominal_list.append(
                        safe_float(
                            isi_nominal_input
                        )
                    )
            
                # =====================================================
                # TOMBOL TAMBAH / HAPUS
                # =====================================================
                col_tambah, col_hapus = (
                    st.columns(2)
                )
            
                with col_tambah:
            
                    if st.button(
                        "➕ Tambah Isi Nominal",
                        key=(
                            "tum_tambah_isi_nominal"
                        ),
                        use_container_width=True,
                    ):
            
                        st.session_state[
                            "tum_jumlah_isi_nominal"
                        ] += 1
            
                        st.rerun()
            
                with col_hapus:
            
                    if (
                        jumlah_isi_nominal > 1
                        and st.button(
                            "➖ Hapus Terakhir",
                            key=(
                                "tum_hapus_isi_nominal"
                            ),
                            use_container_width=True,
                        )
                    ):
            
                        st.session_state[
                            "tum_jumlah_isi_nominal"
                        ] -= 1
            
                        st.rerun()
            
                # =====================================================
                # FORMAT HASIL
                # Contoh:
                # 5000 / 5000
                # =====================================================
                isi_nominal_teks = " / ".join(
                    (
                        f"{nilai:.0f}"
                        if float(nilai).is_integer()
                        else str(nilai)
                    )
                    for nilai in isi_nominal_list
                    if nilai > 0
                )
            
                # Dipakai untuk kompatibilitas kode lama
                isi_nominal = (
                    isi_nominal_teks
                )

            merek_tangki = st.text_input(
                "Merek Tangki",
                value=str(
                    saved.get(
                        "merek_tangki",
                        ""
                    )
                ),
                key="tum_merek_tangki"
            )

            tipe_no_seri_tangki = st.text_input(
                "Tipe / Nomor Seri Tangki",
                value=str(
                    saved.get(
                        "tipe_no_seri_tangki",
                        ""
                    )
                ),
                placeholder="Contoh: Square / ABC123",
                key="tum_tipe_no_seri_tangki"
            )

            merek_kendaraan = st.text_input(
                "Merek Kendaraan",
                value=str(
                    saved.get(
                        "merek_kendaraan",
                        ""
                    )
                ),
                placeholder="Contoh: HINO / FL8JW1A-BGJ TRONTON (6X2)",
                key="tum_merek_kendaraan"
            )

            nomor_chasis_no_mesin = st.text_input(
                "Nomor Chasis / Nomor Mesin",
                value=str(
                    saved.get(
                        "nomor_chasis_no_mesin",
                        ""
                    )
                ),
                placeholder="Contoh: MJEFL8JW1GJB11778 / J08EUGJ54459",
                key="tum_nomor_chasis_no_mesin"
            )
            nomor_polisi = st.text_input(
                "Nomor Polisi",
                value=str(
                    saved.get(
                        "nomor_polisi",
                        ""
                    )
                ),
                placeholder="Contoh: B 9364 CFU",
                key="tum_nomor_polisi"
            )
        # =================================================
        # DATA PENGUJIAN
        # =================================================
        with col2:
            st.subheader(
                "Data Pengujian"
            )
            jenis_pengujian = (
                st.selectbox(
                    "Jenis Pengujian",
                    options=(
                        JENIS_PENGUJIAN_OPTIONS
                    ),
                    key=(
                        "tum_jenis_pengujian"
                    )
                )
            )

            lokasi_pengujian = (
                st.selectbox(
                    "Lokasi Pengujian",
                    options=(
                        LOKASI_OPTIONS
                    ),
                    key=(
                        "tum_lokasi_pengujian"
                    )
                )
            )

            masa_berlaku = (
                st.date_input(
                    "Pengujian Ulang / Masa Berlaku",
                    key="tum_masa_berlaku",
                    disabled=True,
                    help=(
                        "Otomatis 2 tahun setelah "
                        "tanggal pengujian mengikuti "
                        "contoh cerapan TUM."
                    ),
                )
            )

            metode = st.selectbox(
                "Metode",
                options=[
                    "Penakaran masuk",
                    "Penakaran keluar",
                ],
                key="tum_metode"
            )

            c_suhu, c_suhu_unit = (
                st.columns([3, 1])
            )

            with c_suhu:
                suhu_dasar = (
                    st.number_input(
                        "Suhu Dasar",
                        value=float(
                            st.session_state.get(
                                "tum_suhu_dasar",
                                28.0
                            )
                        ),
                        step=1.0,
                        format="%.0f",
                        key="tum_suhu_dasar"
                    )
                )

            with c_suhu_unit:
                st.text_input(
                    "Satuan ",
                    value="°C",
                    disabled=True,
                    key="tum_satuan_suhu"
                )

        # =================================================
        # PENERA
        # =================================================
        st.markdown("---")

        st.subheader("👤 Data Penera")

        render_penera(1)

        tambah_penera_2 = st.checkbox(
            "Tambah Penera 2",
            value=bool(
                saved.get(
                    "nama_penera_2",
                    ""
                )
            ),
            key="tum_tambah_penera_2"
        )

        if tambah_penera_2:
            st.markdown("#### Penera 2")
            render_penera(2)

        # =========================================================
        # JUMLAH KOMPARTEMEN
        # =========================================================
        if (
            "tum_jumlah_kompartemen"
            not in st.session_state
        ):
            st.session_state.tum_jumlah_kompartemen = int(
                saved.get(
                    "jumlah_kompartemen",
                    1
                )
            )

        if saved.get("_tum_riwayat_warning"):
            st.warning(saved["_tum_riwayat_warning"] + " Lengkapi dan simpan ulang data sebelum menerbitkan dokumen.")
        _tum_pulihkan_cerapan(saved)
        gunakan_excel_edit = False
        if (saved.get("_edit_pengujian_id") and saved.get("mode_cerapan_tum") != TUM_MODE_CERAPAN_EXCEL and not saved.get("cerapan_perhitungan")
                and metode == "Penakaran masuk" and isclose(float(suhu_dasar), 28.0)):
            key_edit = "tum_aktifkan_excel_edit_widget"
            if key_edit not in st.session_state:
                st.session_state[key_edit] = st.session_state.get("tum_pilihan_excel_edit", False)
            gunakan_excel_edit = st.checkbox(
                "Gunakan Cerapan Perhitungan untuk edit pengujian lama",
                key=key_edit,
                help="Biarkan tidak dicentang untuk mempertahankan data teknis lama.",
            )
            st.session_state["tum_pilihan_excel_edit"] = gunakan_excel_edit

        mode_cerapan = _tum_mode_cerapan_aktif(saved, metode, suhu_dasar, gunakan_excel_edit)
        st.session_state["tum_cerapan_mode_aktif"] = mode_cerapan
        jumlah_kompartemen = render_kontrol_kompartemen_tum(saved)

        tab_perhitungan, tab_teknis = st.tabs([
            "🧮 Cerapan Perhitungan TUM",
            "📐 Cerapan Data Teknis TUM",
        ])
        with tab_perhitungan:
            if mode_cerapan == TUM_MODE_CERAPAN_EXCEL:
                hasil_hitung = render_cerapan_perhitungan_tum(
                    jumlah_kompartemen=jumlah_kompartemen,
                    isi_nominal_list=isi_nominal_list,
                    merek=merek_tangki,
                    metode=metode,
                    suhu_dasar=suhu_dasar,
                )
            else:
                hasil_hitung = {}
                st.session_state[TUM_HITUNG_HASIL] = {}
                st.info("Data teknis manual digunakan untuk pengujian lama yang belum memiliki "
                        "cerapan Excel, atau metode/suhu di luar Penakaran masuk 28 °C.")
        with tab_teknis:
            data_kompartemen, jumlah_kompartemen = render_data_teknis(
                saved, jumlah_kompartemen, mode_cerapan, hasil_hitung
            )

        paket_cerapan = _tum_teknis_paket_snapshot(
            NAMA_KOMPARTEMEN[:jumlah_kompartemen],
            hasil_hitung, st.session_state.get(TUM_HITUNG_SUMBER_RUANG, {})
        ) if mode_cerapan == TUM_MODE_CERAPAN_EXCEL else {}
        st.session_state[TUM_HITUNG_UNSAVED] = _tum_cerapan_berubah(
            saved, mode_cerapan, paket_cerapan, data_kompartemen, isi_nominal_list
        )
        # =================================================
        # SIMPAN / RESET
        # =================================================
        col_simpan, col_reset = (
            st.columns(2)
        )

        with col_simpan:
            simpan_btn = st.button(
                "💾 Simpan Data",
                type="primary",
                use_container_width=True,
                key=(
                    "tum_simpan_data"
                )
            )

        with col_reset:
            st.button(
                "🔄 Reset Form",
                use_container_width=True,
                key=(
                    "tum_reset_form"
                ),
                on_click=(
                    reset_form_tum
                ),
            )

        nama_penera_1 = str(
            st.session_state.get(
                "tum_nama_penera_1",
                ""
            )
        ).strip()

        nip_penera_1 = str(
            st.session_state.get(
                "tum_nip_penera_1",
                ""
            )
        ).strip()

        golongan_penera_1 = str(
            st.session_state.get(
                "tum_golongan_penera_1",
                ""
            )
        ).strip()

        if tambah_penera_2:
            nama_penera_2 = str(
                st.session_state.get(
                    "tum_nama_penera_2",
                    ""
                )
            ).strip()

            nip_penera_2 = str(
                st.session_state.get(
                    "tum_nip_penera_2",
                    ""
                )
            ).strip()

            golongan_penera_2 = str(
                st.session_state.get(
                    "tum_golongan_penera_2",
                    ""
                )
            ).strip()

        else:
            nama_penera_2 = ""
            nip_penera_2 = ""
            golongan_penera_2 = ""

        lokasi_kegiatan = (
            "Dalam Kantor"
            if lokasi_pengujian == "Dalam Kantor"
            else pemilik
        )
        data_tum = {
            # =====================================================
            # ID INTERNAL DATABASE
            # =====================================================
            "_edit_pengujian_id": (
                st.session_state.get(
                    "tum_edit_pengujian_id"
                )
                or saved.get(
                    "_edit_pengujian_id"
                )
            ),
            
            "_uttp_id": (
                saved.get(
                    "_uttp_id"
                )
            ),
            "nama_alat":
                nama_alat,

            "jenis_cairan":
                jenis_cairan,

            "isi_nominal": (
                isi_nominal
            ),
            "isi_nominal_list": (
                isi_nominal_list
            ),

            "satuan_isi_nominal":
                "L",

            "merek_tangki":
                merek_tangki,

            "tipe_no_seri_tangki":
                tipe_no_seri_tangki,

            "merek_kendaraan":
                merek_kendaraan,

            "nomor_chasis_no_mesin":
                nomor_chasis_no_mesin,
            
            "nomor_polisi":
                nomor_polisi,
            # Alias untuk generator nanti
            "nomor_rangka_no_mesin":
                nomor_chasis_no_mesin,

            "pemilik":
                pemilik,

            "alamat":
                alamat,

            "jenis_pengujian":
                jenis_pengujian,

            "keterangan":
                jenis_pengujian,

            "lokasi_pengujian":
                lokasi_pengujian,

            "lokasi_kegiatan":
                lokasi_kegiatan,

            "tanggal_pengujian":
                tanggal_pengujian.strftime(
                    "%Y-%m-%d"
                ),
            "tanggal_tanda_tangan":
                tanggal_tanda_tangan.strftime(
                    "%Y-%m-%d"
                ),
            "tanggal":
                tanggal_pengujian.strftime(
                    "%Y-%m-%d"
                ),

            "tanggal_penera":
                format_tanggal_indonesia(
                    tanggal_pengujian
                ),

            "masa_berlaku":
                masa_berlaku.strftime(
                    "%Y-%m-%d"
                ),

            "masa_berlaku_indonesia":
                format_tanggal_indonesia(
                    masa_berlaku
                ),

            "metode":
                metode,

            "suhu_dasar":
                float(
                    suhu_dasar
                ),

            "metode_suhu":
                (
                    f"{metode} / "
                    f"{int(suhu_dasar)}°"
                ),

            "nomor_sertifikat":
                nomor_sertifikat,

            "nomor_order":
                nomor_order,

            "nama_penera_1":
                nama_penera_1,

            "nip_penera_1":
                nip_penera_1,

            "golongan_penera_1":
                golongan_penera_1,

            "nama_penera_2":
                nama_penera_2,

            "nip_penera_2":
                nip_penera_2,

            "golongan_penera_2":
                golongan_penera_2,

            # Alias agar generator nantinya
            # mudah memakai pola aplikasi lama.
            "nama_penera":
                nama_penera_1,

            "nip_penera":
                nip_penera_1,

            "golongan_penera":
                golongan_penera_1,

            "jumlah_kompartemen":
                jumlah_kompartemen,

            "data_kompartemen":
                data_kompartemen,
            "mode_cerapan_tum": mode_cerapan,
            "cerapan_perhitungan": paket_cerapan,

        }

        # Pertahankan status dari riwayat; perhitungan tidak menentukan hasil SAH.
        data_tum["hasil_akhir"] = saved.get("hasil_akhir") or saved.get("hasil") or "SAH"
        if saved:
            st.session_state[TUM_HITUNG_UNSAVED] = (
                st.session_state.get(TUM_HITUNG_UNSAVED, False)
                or any(data_tum.get(k) != saved[k] for k in data_tum if k in saved and not k.startswith("_"))
            )
        if simpan_btn:
            if (saved.get("mode_cerapan_tum") == TUM_MODE_CERAPAN_EXCEL
                    and saved.get("_edit_pengujian_id") and mode_cerapan != TUM_MODE_CERAPAN_EXCEL):
                st.error("Cerapan Excel pengujian ini tidak boleh dihapus. Gunakan kembali metode penakaran masuk dan suhu dasar 28 °C, atau mulai pengujian baru.")
                st.stop()
            errors = validasi_data_tum(data_tum)
            if not errors:
                try:
                    _tum_data_siap_db(data_tum)
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    errors.append(str(exc))

            if errors:
                st.error(
                    "Data belum dapat disimpan. "
                    "Periksa bagian berikut:"
                )

                for pesan in errors:
                    st.write(
                        f"- {pesan}"
                    )

                st.stop()

            st.session_state[
                "tum_saved_data"
            ] = data_tum
            st.session_state[TUM_HITUNG_UNSAVED] = False

            # =====================================================
            # DATA FORM BERUBAH / BARU
            # Belum disimpan ke database.
            # =====================================================
            st.session_state[
                "tum_sudah_disimpan_db"
            ] = False
            
            st.session_state[
                "tum_last_pengujian_id"
            ] = None
            
            st.session_state[
                "tum_generated_files"
            ] = {}

            st.success(
                "✅ Data form tersimpan. Data masuk Supabase saat Generate Sertifikat."
            )

            st.balloons()

    # =====================================================
    # PREVIEW
    # =====================================================
    elif mode == MODE_PREVIEW:
        st.header(
            "Preview Data Tangki Ukur Mobil"
        )

        data = st.session_state.get(
            "tum_saved_data",
            {}
        )

        if not data:
            st.warning(
                "⚠️ Silakan input dan simpan "
                "data pengujian terlebih dahulu."
            )
            return

        if st.session_state.get("tum_sudah_disimpan_db"):
            st.success("Pengujian telah tersimpan ke Supabase.")
            col_edit, col_baru = st.columns(2)
            col_edit.button("✏️ Edit Pengujian Ini", key="tum_kembali_edit", on_click=kembali_ke_input_tum, use_container_width=True)
            col_baru.button("➕ Pengujian Baru", key="tum_baru_final_preview", on_click=reset_form_tum, use_container_width=True)
        else:
            st.button("✏️ Kembali dan Edit Data", key="tum_kembali_edit", on_click=kembali_ke_input_tum, use_container_width=True)
        st.write(f"**Nomor Order:** {data.get('nomor_order', '-')}")
        st.write(f"**Nomor SKHP:** {data.get('nomor_sertifikat', '-')}")

        st.markdown("---")

        col_a, col_b = st.columns(2)

        with col_a:
            st.subheader(
                "🚛 Identitas Tangki"
            )

            st.write(
                f"**Alat Ukur:** "
                f"{data.get('nama_alat', '-')}"
            )

            st.write(
                "**Isi Nominal:** "
                + format_isi_nominal_tum(
                    data.get(
                        "isi_nominal",
                        ""
                    )
                )
            )

            st.write(
                f"**Merek Tangki:** "
                f"{data.get('merek_tangki', '-')}"
            )

            st.write(
                f"**Tipe / No. Seri:** "
                f"{data.get('tipe_no_seri_tangki', '-')}"
            )

            st.write(
                f"**Merek / Tipe Kendaraan:** "
                f"{data.get('merek_kendaraan', '-')}"
            )

            st.write(
                f"**Nomor Rangka / No. Mesin:** "
                f"{data.get('nomor_rangka_no_mesin', '-')}"
            )
            
            st.write(
                f"**Nomor Polisi:** "
                f"{data.get('nomor_polisi', '-')}"
            )

            st.write(
                f"**Pemilik:** "
                f"{data.get('pemilik', '-')}"
            )

            st.write(
                f"**Alamat:** "
                f"{data.get('alamat', '-')}"
            )

        with col_b:
            st.subheader(
                "📋 Data Pengujian"
            )

            st.write(
                f"**Jenis Pengujian:** "
                f"{data.get('jenis_pengujian', '-')}"
            )

            st.write(
                f"**Lokasi:** "
                f"{data.get('lokasi_kegiatan', '-')}"
            )

            st.write(
                f"**Tanggal:** "
                f"{data.get('tanggal_penera', '-')}"
            )

            st.write(
                f"**Pengujian Ulang:** "
                f"{data.get('masa_berlaku_indonesia', '-')}"
            )

            st.write(
                f"**Metode / Suhu Dasar:** "
                f"{data.get('metode_suhu', '-')}"
            )

            st.write(
                f"**Penera 1:** "
                f"{data.get('nama_penera_1', '-')}"
            )

            st.write(
                f"**Penera 2:** "
                f"{data.get('nama_penera_2') or '-'}"
            )

            st.write(
                f"**Jumlah Kompartemen:** "
                f"{data.get('jumlah_kompartemen', '-')}"
            )

        st.markdown("---")

        st.subheader(
            "📐 Data Teknis"
        )

        komp_df = pd.DataFrame(
            data.get(
                "data_kompartemen",
                []
            )
        )

        if not komp_df.empty:
            urutan = [
                "kompartemen",
                "t1",
                "t2",
                "t3",
                "t4",
                "T",
                "D",
                "P",
                "Q",
                "S",
                "kepekaan",
                "ruang_kosong",
            ]

            kolom_tersedia = [
                col
                for col in urutan
                if col in komp_df.columns
            ]

            komp_df = komp_df[
                kolom_tersedia
            ]

            st.dataframe(
                komp_df,
                use_container_width=True,
                hide_index=True
            )

        if data.get("_tum_riwayat_warning"):
            st.warning(data["_tum_riwayat_warning"] + " Edit dan simpan ulang data terlebih dahulu.")
            return
        pakai_excel = data.get("mode_cerapan_tum") == TUM_MODE_CERAPAN_EXCEL
        if pakai_excel:
            try:
                siap_preview = _tum_siapkan_cerapan_perhitungan_pdf(data)
                render_ringkasan_perhitungan_tum(siap_preview)
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                st.error(f"Cerapan tidak lengkap atau tidak konsisten: {exc}. Edit dan simpan ulang data.")
                return
        if st.session_state.get(TUM_HITUNG_UNSAVED, False):
            st.warning("Ada perubahan data yang belum disimpan. Kembali ke Input Data "
                       "Pengujian dan klik Simpan Data sebelum membuat dokumen.")
            return

        st.markdown("---")
        st.subheader("📄 Generate Dokumen")

        if pakai_excel:
            col_hitung, col_doc1, col_doc2 = st.columns(3)
            with col_hitung:
                render_generate_cerapan_perhitungan_tum(data)
        else:
            col_doc1, col_doc2 = st.columns(2)

        with col_doc1:
            render_generate_cerapan_teknis_tum(data, pakai_excel)
        with col_doc2:
            render_generate_sertifikat_tum(data)

    # =====================================================
    # RIWAYAT TANGKI UKUR MOBIL
    # =====================================================
    elif mode == MODE_HISTORY:
    
        st.header(
            "📚 Riwayat Pengujian Tangki Ukur Mobil"
        )
    
        try:
            daftar_riwayat = (
                ambil_riwayat_tum()
            )
    
            if not daftar_riwayat:
                st.info(
                    "Belum ada riwayat pengujian "
                    "Tangki Ukur Mobil."
                )
                return
    
            opsi_riwayat = {}
    
            for item in daftar_riwayat:
    
                data_riwayat = (
                    item.get(
                        "data",
                        {}
                    )
                    or {}
                )
    
                label = (
                    f"{data_riwayat.get('tanggal_pengujian', '')}"
                    f" | "
                    f"{data_riwayat.get('pemilik', '')}"
                    f" | "
                    f"{data_riwayat.get('nomor_sertifikat', '')}"
                )
    
                opsi_riwayat[
                    label
                ] = item
    
            pilihan = st.selectbox(
                "Pilih Riwayat Pengujian",
                options=[
                    ""
                ] + list(
                    opsi_riwayat.keys()
                ),
                key="tum_riwayat_pilih",
            )
    
            if pilihan:
    
                riwayat = (
                    opsi_riwayat[
                        pilihan
                    ]
                )
    
                data_riwayat = (
                    riwayat.get(
                        "data",
                        {}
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
                        data_riwayat.get(
                            "pemilik",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Merek Tangki:**",
                        data_riwayat.get(
                            "merek_tangki",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Tipe / No. Seri:**",
                        data_riwayat.get(
                            "tipe_no_seri_tangki",
                            "-"
                        )
                    )
    
                    nilai_nominal_riwayat = (
                        data_riwayat.get(
                            "isi_nominal_list"
                        )
                        or data_riwayat.get(
                            "isi_nominal",
                            ""
                        )
                    )

                    st.write(
                        "**Isi Nominal:**",
                        format_isi_nominal_tum(
                            nilai_nominal_riwayat
                        )
                    )
    
                    st.write(
                        "**Jumlah Kompartemen:**",
                        data_riwayat.get(
                            "jumlah_kompartemen",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Nomor Polisi:**",
                        data_riwayat.get(
                            "nomor_polisi",
                            "-"
                        )
                    )
    
                with col2:
                    st.write(
                        "**Tanggal Pengujian:**",
                        data_riwayat.get(
                            "tanggal_pengujian",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Jenis Pengujian:**",
                        data_riwayat.get(
                            "jenis_pengujian",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Nomor Order:**",
                        data_riwayat.get(
                            "nomor_order",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Nomor Sertifikat:**",
                        data_riwayat.get(
                            "nomor_sertifikat",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Penera 1:**",
                        data_riwayat.get(
                            "nama_penera_1",
                            "-"
                        )
                    )
    
                    st.write(
                        "**Penera 2:**",
                        data_riwayat.get(
                            "nama_penera_2",
                            ""
                        )
                        or "-"
                    )
    
                data_kompartemen = (
                    data_riwayat.get(
                        "data_kompartemen",
                        []
                    )
                    or []
                )
    
                if data_kompartemen:
    
                    st.markdown(
                        "### Data Teknis Kompartemen"
                    )
    
                    st.dataframe(
                        pd.DataFrame(
                            data_kompartemen
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )
                if data_riwayat.get("mode_cerapan_tum") == TUM_MODE_CERAPAN_EXCEL:
                    if data_riwayat.get("_tum_riwayat_warning"):
                        st.warning(data_riwayat["_tum_riwayat_warning"])
                    else:
                        render_ringkasan_perhitungan_tum(data_riwayat)
                st.markdown("---")

                col_edit, col_baru = (
                    st.columns(2)
                )
                
                # =================================================
                # EDIT PENGUJIAN
                # =================================================
                with col_edit:
                
                    if st.button(
                        "✏️ Edit Pengujian",
                        type="primary",
                        use_container_width=True,
                        key=(
                            "tum_edit_riwayat_"
                            f"{riwayat.get('id')}"
                        ),
                    ):
                
                        gunakan_data_lama_untuk_edit_tum(
                            riwayat
                        )
                
                        st.rerun()
                
                
                # =================================================
                # PENGUJIAN BARU
                # =================================================
                with col_baru:
                
                    if st.button(
                        "➕ Pengujian Baru",
                        use_container_width=True,
                        key=(
                            "tum_baru_riwayat_"
                            f"{riwayat.get('id')}"
                        ),
                    ):
                
                        gunakan_riwayat_untuk_pengujian_baru_tum(
                            riwayat
                        )
                
                        st.rerun()
    
        except Exception as exc:
            st.error(
                "Gagal membaca riwayat "
                f"Tangki Ukur Mobil: {exc}"
            )
    
            st.code(
                traceback.format_exc()
            )
    st.markdown(
        """
        <div style='text-align:center; color:#888; font-size:12px;'>
            <p>Aplikasi Pengujian Tangki Ukur Mobil © 2026</p>
        </div>
        """,
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    run()
