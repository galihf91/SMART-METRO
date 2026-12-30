from datetime import datetime
from pathlib import Path
import textwrap
import re
from reportlab.platypus import Table, TableStyle, Paragraph
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


# =========================================================
# PATH PROYEK
# =========================================================
def find_project_root():
    current = Path(__file__).resolve()

    for parent in [current.parent] + list(current.parents):
        if (parent / "assets").exists() or (parent / "modules").exists():
            return parent

    return current.parent


BASE_DIR = find_project_root()
ASSETS_DIR = BASE_DIR / "assets"

WATERMARK_PATH = ASSETS_DIR / "logo_metrologi.png"
LOGO_PATH = ASSETS_DIR / "logo.png"


# =========================================================
# FORMAT DATA
# =========================================================
def parse_tanggal(value):
    if not value:
        return None

    if isinstance(value, datetime):
        return value

    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return datetime(value.year, value.month, value.day)

    try:
        return datetime.strptime(str(value), "%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def format_tanggal(value):
    tanggal = parse_tanggal(value)

    if tanggal is None:
        return str(value or "")

    bulan = [
        "Januari", "Februari", "Maret", "April",
        "Mei", "Juni", "Juli", "Agustus",
        "September", "Oktober", "November", "Desember",
    ]

    return f"{tanggal.day} {bulan[tanggal.month - 1]} {tanggal.year}"


def tambah_satu_tahun(value):
    tanggal = parse_tanggal(value)

    if tanggal is None:
        return value

    try:
        return tanggal.replace(year=tanggal.year + 1)
    except ValueError:
        return tanggal.replace(
            year=tanggal.year + 1,
            month=2,
            day=28,
        )


def get_tahun_pengujian(data):
    tanggal = parse_tanggal(
        data.get("tanggal_pengujian")
        or data.get("tanggal")
    )

    return tanggal.year if tanggal else datetime.now().year


def get_tahun_tanda(data):
    return str(get_tahun_pengujian(data))[-2:]


def terbilang_indonesia(angka):
    """Mengubah bilangan bulat non-negatif menjadi teks bahasa Indonesia."""
    try:
        angka = int(angka)
    except (TypeError, ValueError):
        return str(angka or "")

    if angka < 0:
        return "minus " + terbilang_indonesia(abs(angka))

    dasar = [
        "", "satu", "dua", "tiga", "empat",
        "lima", "enam", "tujuh", "delapan",
        "sembilan", "sepuluh", "sebelas",
    ]

    if angka < 12:
        return dasar[angka]

    if angka < 20:
        return terbilang_indonesia(angka - 10) + " belas"

    if angka < 100:
        puluhan = angka // 10
        sisa = angka % 10
        hasil = terbilang_indonesia(puluhan) + " puluh"
        if sisa:
            hasil += " " + terbilang_indonesia(sisa)
        return hasil

    if angka < 200:
        sisa = angka - 100
        hasil = "seratus"
        if sisa:
            hasil += " " + terbilang_indonesia(sisa)
        return hasil

    if angka < 1000:
        ratusan = angka // 100
        sisa = angka % 100
        hasil = terbilang_indonesia(ratusan) + " ratus"
        if sisa:
            hasil += " " + terbilang_indonesia(sisa)
        return hasil

    if angka < 2000:
        sisa = angka - 1000
        hasil = "seribu"
        if sisa:
            hasil += " " + terbilang_indonesia(sisa)
        return hasil

    if angka < 1_000_000:
        ribuan = angka // 1000
        sisa = angka % 1000
        hasil = terbilang_indonesia(ribuan) + " ribu"
        if sisa:
            hasil += " " + terbilang_indonesia(sisa)
        return hasil

    if angka < 1_000_000_000:
        jutaan = angka // 1_000_000
        sisa = angka % 1_000_000
        hasil = terbilang_indonesia(jutaan) + " juta"
        if sisa:
            hasil += " " + terbilang_indonesia(sisa)
        return hasil

    return str(angka)


def susun_nama_alat_sertifikat(data):
    """
    Menyusun nama alat halaman 1.
    Contoh:
    10 (sepuluh) Unit Timbangan Elektronik (Terlampir)
    """
    daftar_alat = data.get("daftar_alat_uttp", [])

    if not isinstance(daftar_alat, list):
        daftar_alat = []

    baris = []

    for item in daftar_alat:
        if not isinstance(item, dict):
            continue

        nama = str(item.get("nama_alat", "")).strip()

        try:
            jumlah = int(item.get("jumlah", 0))
        except (TypeError, ValueError):
            jumlah = 0

        if not nama or jumlah <= 0:
            continue

        baris.append(
            f"{jumlah} ({terbilang_indonesia(jumlah)}) "
            f"Unit {nama} (Terlampir)"
        )

    if baris:
        return "\n".join(baris)

    nama_alat = str(data.get("nama_alat", "UTTP")).strip()

    try:
        jumlah = int(data.get("jumlah_alat", 1))
    except (TypeError, ValueError):
        jumlah = 1

    return (
        f"{jumlah} ({terbilang_indonesia(jumlah)}) "
        f"Unit {nama_alat} (Terlampir)"
    )

# =========================================================
# PAGINASI TABEL LAMPIRAN (berbasis tinggi baris)
# =========================================================
TINGGI_TTD_LAMPIRAN = 3.7 * cm
BATAS_BAWAH_LAMPIRAN = 1.5 * cm
JUDUL_HAL1_LAMPIRAN = 4.2 * cm
JARAK_LANJUTAN_LAMPIRAN = 0.8 * cm


def _style_tabel_lampiran(is_lpg=False):
    ukuran_header = 9 if is_lpg else 10
    ukuran_isi = 9 if is_lpg else 10
    padding = 3 if is_lpg else 6

    return TableStyle([
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, 0), ukuran_header),
        ("FONTSIZE", (0, 1), (-1, -1), ukuran_isi),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("ALIGN", (0, 0), (-1, 0), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.7, colors.black),
        ("LEFTPADDING", (0, 0), (-1, -1), padding),
        ("RIGHTPADDING", (0, 0), (-1, -1), padding),
        ("TOPPADDING", (0, 0), (-1, -1), padding),
        ("BOTTOMPADDING", (0, 0), (-1, -1), padding),
    ])



def _cell_style_lampiran():
    styles = getSampleStyleSheet()
    return ParagraphStyle(
        "CellStyle",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=11,
        alignment=0,
        spaceAfter=0,
        spaceBefore=0,
    )

# =========================================================
# TABEL LAMPIRAN MODE PANGKALAN GAS LPG
# =========================================================
JENIS_LAYANAN_LPG = "UTTP Pangkalan GAS LPG"


def _is_lampiran_lpg(data):
    return (
        str((data or {}).get("jenis_layanan", "")).strip()
        == JENIS_LAYANAN_LPG
    )


def _is_lampiran_meter_air(data):
    if _is_lampiran_lpg(data):
        return False
    nama = str(data.get("nama_alat") or "").strip()
    daftar = data.get("daftar_alat_uttp") or []
    if isinstance(daftar, list) and daftar and isinstance(daftar[0], dict):
        nama = str(daftar[0].get("nama_alat") or nama).strip()
    return nama.lower() == "meter air"


def _volume_bus_meter_air(data):
    preset = data.get("bejana_preset") or {}
    kandidat = [
        str(data.get("bejana_volume_nominal") or ""),
        str(preset.get("volume_nominal") or "") if isinstance(preset, dict) else "",
    ]
    standar = data.get("alat_standar") or []
    if not isinstance(standar, list):
        standar = [standar]
    kandidat.extend(str(item) for item in standar)
    for item in kandidat:
        match = re.search(r"\b(5000|100)\s*L\b", item, flags=re.IGNORECASE)
        if match:
            return f"{match.group(1)} L"
    raise ValueError("Kapasitas Bejana Ukur Standar Meter Air belum dipilih.")


def _berlaku_sampai_sertifikat_uttp(data):
    tanggal_uji = data.get("tanggal_pengujian") or data.get("tanggal")
    if not _is_lampiran_meter_air(data):
        return tambah_satu_tahun(tanggal_uji)
    # Default mengikuti masa berlaku modul Meter Air mandiri (5 tahun).
    tanggal = parse_tanggal(tanggal_uji)
    if tanggal is None:
        raise ValueError("Tanggal pengujian Meter Air tidak valid.")
    try:
        return tanggal.replace(year=tanggal.year + 5)
    except ValueError:
        return tanggal.replace(year=tanggal.year + 5, month=2, day=28)


def _lebar_kolom_lampiran_meter_air(data):
    # Meter Air tanpa kolom Nama Alat; pertahankan lebar total dan posisi tabel.
    if _pakai_nomor_alat(data):
        # No., Merek, Model/Tipe, Nomor Seri, Nomor Alat, Kapasitas, Diameter, Kelas
        return [w * cm for w in (1.2, 2.55, 2.7, 3.0, 2.65, 2.25, 1.95, 1.3)]
    # No., Merek, Model/Tipe, Nomor Seri, Kapasitas, Diameter, Kelas
    return [w * cm for w in (1.15, 2.95, 3.35, 3.70, 2.65, 2.25, 1.3)]


def _lebar_kolom_lampiran_lpg():
    return [
        0.8 * cm,   # No.
        2.2 * cm,   # Jenis UTTP
        2.0 * cm,   # Merek
        2.8 * cm,   # Tipe / No. Seri
        3.8 * cm,   # Kapasitas / Daya Baca
        2.8 * cm,   # Nama Pemilik
        2.8 * cm,   # Alamat Pemilik
    ]


def _pakai_nomor_alat(data):
    return bool(
        data.get(
            "tampilkan_nomor_alat",
            any(
                item.get("nomor_alat")
                for item in data.get(
                    "daftar_rincian_uttp", []
                ) or []
                if isinstance(item, dict)
            )
        )
    )


def _indeks_nomor_alat(
    pakai_kolom_nama_alat,
    is_lpg=False,
):
    if is_lpg:
        return 4

    return 5 if pakai_kolom_nama_alat else 4


def _lebar_dengan_nomor_alat(
    data,
    col_widths,
    pakai_kolom_nama_alat,
    is_lpg=False,
):
    col_widths = list(col_widths)

    if not _pakai_nomor_alat(data):
        return col_widths

    lebar_nomor_alat = 2.1 * cm

    # Pertahankan lebar total tabel
    lebar_lain = sum(col_widths[1:])

    faktor = (
        lebar_lain - lebar_nomor_alat
    ) / lebar_lain

    col_widths = [
        col_widths[0]
    ] + [
        w * faktor
        for w in col_widths[1:]
    ]

    indeks = _indeks_nomor_alat(
        pakai_kolom_nama_alat,
        is_lpg,
    )

    col_widths.insert(
        indeks,
        lebar_nomor_alat
    )

    # Perbesar kolom nomor urut
    col_widths[0] = 1.2 * cm

    return col_widths

def _kolom_lampiran(data):
    """(col_widths, pakai_kolom_nama_alat, nama_alat)"""
    daftar_alat = data.get("daftar_alat_uttp", [])
    nama_alat_uttp = str(data.get("nama_alat", "UTTP")).strip()

    if (
        isinstance(daftar_alat, list)
        and daftar_alat
        and isinstance(daftar_alat[0], dict)
    ):
        nama_alat_uttp = str(
            daftar_alat[0].get("nama_alat", nama_alat_uttp)
        ).strip()

    if not nama_alat_uttp:
        nama_alat_uttp = "UTTP"

    if _is_lampiran_lpg(data):
        col_widths = _lebar_dengan_nomor_alat(
            data,
            _lebar_kolom_lampiran_lpg(),
            False,
            is_lpg=True,
        )
        return col_widths, False, nama_alat_uttp

    if _is_lampiran_meter_air(data):
        return _lebar_kolom_lampiran_meter_air(data), False, nama_alat_uttp

    pakai_kolom_nama_alat = nama_alat_uttp.strip().lower() == "timbangan"

    if pakai_kolom_nama_alat:
        col_widths = [
            0.7 * cm, 2.5 * cm, 2.5 * cm, 2.6 * cm,
            2.3 * cm, 2.4 * cm, 2.4 * cm, 1.2 * cm,
        ]
    else:
        col_widths = [
            0.8 * cm, 2.4 * cm, 3.0 * cm, 2.8 * cm,
            2.8 * cm, 2.8 * cm, 1.5 * cm,
        ]

    col_widths = _lebar_dengan_nomor_alat(
        data,
        col_widths,
        pakai_kolom_nama_alat,
    )

    return col_widths, pakai_kolom_nama_alat, nama_alat_uttp


def _header_tabel_lampiran(pakai_kolom_nama_alat, is_lpg=False):
    if is_lpg:
        return [
            "No.",
            "Jenis UTTP",
            "Merek",
            "Tipe / No. Seri",
            "Kapasitas / Daya Baca",
            "Nama Pemilik",
            "Alamat Pemilik",
        ]

    if pakai_kolom_nama_alat:
        return [
            "No.", "Nama Alat", "Merek", "Model / Tipe",
            "Nomor Seri", "Kapasitas", "Daya Baca", "Kelas",
        ]

    return [
        "No.", "Merek", "Model / Tipe",
        "Nomor Seri", "Kapasitas", "Daya Baca", "Kelas",
    ]

def _angka_rapi_lampiran(nilai):
    """Tampilkan angka tanpa nol desimal yang tidak perlu (1.0 menjadi 1)."""
    teks = str(nilai).strip()

    if not teks:
        return ""

    try:
        angka = float(teks.replace(",", "."))
    except ValueError:
        return teks

    if angka == int(angka):
        return str(int(angka))

    hasil = f"{angka:.10f}".rstrip("0").rstrip(".")
    return hasil.replace(".", ",")


def _baris_data_lampiran(
    item,
    nomor,
    pakai_kolom_nama_alat,
    cell_style,
    is_lpg=False,
):
    if not isinstance(item, dict):
        return None

    satuan = str(item.get("satuan", "")).strip()

    angka_kapasitas = _angka_rapi_lampiran(
        item.get("kapasitas", "")
    )
    kapasitas = (
        f"{angka_kapasitas} {satuan}".strip()
        if angka_kapasitas
        else ""
    )

    nilai_daya_baca = str(item.get("daya_baca", "")).strip()

    if nilai_daya_baca == "-":
        daya_baca = "-"
    else:
        angka_daya_baca = _angka_rapi_lampiran(
            nilai_daya_baca
        )
        daya_baca = (
            f"{angka_daya_baca} {satuan}".strip()
            if angka_daya_baca
            else ""
        )


    model_tipe = str(
        item.get("model_tipe", item.get("tipe_no_seri", ""))
    ).strip()

    nomor_seri = str(item.get("nomor_seri", "")).strip()

    # ---------- MODE PANGKALAN GAS LPG ----------
    if is_lpg:
        bagian_tipe = [
            nilai for nilai in (model_tipe, nomor_seri) if nilai
        ]
        tipe_no_seri = " / ".join(bagian_tipe)

        kapasitas_daya_baca = f"{kapasitas} / {daya_baca}"

        return [
            str(nomor),
            Paragraph(str(item.get("nama_alat", "")), cell_style),
            Paragraph(str(item.get("merek", "")), cell_style),
            Paragraph(tipe_no_seri, cell_style),
            Paragraph(kapasitas_daya_baca, cell_style),
            Paragraph(str(item.get("nama_pemilik", "")), cell_style),
            Paragraph(str(item.get("alamat", "")), cell_style),
        ]

    # ---------- MODE UTTP UMUM (TIDAK BERUBAH) ----------
    if pakai_kolom_nama_alat:
        return [
            str(nomor),
            Paragraph(str(item.get("nama_alat", "")), cell_style),
            Paragraph(str(item.get("merek", "")), cell_style),
            Paragraph(model_tipe, cell_style),
            Paragraph(nomor_seri, cell_style),
            kapasitas,
            daya_baca,
            str(item.get("kelas", "")),
        ]

    return [
        str(nomor),
        Paragraph(str(item.get("merek", "")), cell_style),
        Paragraph(model_tipe, cell_style),
        Paragraph(nomor_seri, cell_style),
        kapasitas,
        daya_baca,
        str(item.get("kelas", "")),
    ]



def _header_lampiran_dinamis(
    data,
    pakai_kolom_nama_alat,
    is_lpg=False,
):
    is_meter_air = _is_lampiran_meter_air(data)
    if is_meter_air:
        header = [
            "No.", "Merek", "Model / Tipe",
            "Nomor Seri", "Kapasitas", "Diameter", "Kelas",
        ]
    else:
        header = _header_tabel_lampiran(
            pakai_kolom_nama_alat,
            is_lpg,
        )

    if _pakai_nomor_alat(data):
        indeks = _indeks_nomor_alat(
            pakai_kolom_nama_alat,
            is_lpg,
        )
        header.insert(indeks, "Nomor Alat")

    if _pakai_nomor_alat(data) or is_meter_air:
        style_header = ParagraphStyle(
            "HeaderDinamis",
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=11,
            alignment=1,
        )

        header = [
            Paragraph(str(judul), style_header)
            for judul in header
        ]

    return header


def _baris_lampiran_dinamis(
    data,
    item,
    nomor,
    pakai_kolom_nama_alat,
    cell_style,
    is_lpg=False,
):
    from xml.sax.saxutils import escape

    if _is_lampiran_meter_air(data):
        if not isinstance(item, dict):
            return None

        def teks(nilai):
            return Paragraph(escape(str(nilai if nilai is not None else "")), cell_style)

        def besaran(nilai, satuan):
            angka = _angka_rapi_lampiran(nilai) if nilai is not None else ""
            return f"{angka} {satuan}" if angka else ""

        baris = [
            str(nomor),
            teks(item.get("merek", "")),
            teks(item.get("model_tipe") or item.get("model") or item.get("tipe_no_seri", "")),
            teks(item.get("nomor_seri", "")),
            teks(besaran(item.get("kapasitas"), "m³/h")),
            teks(besaran(item.get("diameter"), "mm")),
            teks(item.get("kelas", "")),
        ]
    else:
        baris = _baris_data_lampiran(
            item,
            nomor,
            pakai_kolom_nama_alat,
            cell_style,
            is_lpg=is_lpg,
        )

    if baris is None:
        return None

    if _pakai_nomor_alat(data):
        indeks = _indeks_nomor_alat(
            pakai_kolom_nama_alat,
            is_lpg,
        )

        nomor_alat = str(
            item.get("nomor_alat") or "-"
        ).strip()

        baris.insert(
            indeks,
            Paragraph(
                escape(nomor_alat),
                cell_style
            )
        )

    return baris

def _tinggi_baris_lampiran(baris, col_widths, is_lpg=False):
    tabel = Table([baris], colWidths=col_widths)
    tabel.setStyle(_style_tabel_lampiran(is_lpg))
    _, tinggi = tabel.wrap(sum(col_widths), 100000)
    return tinggi


def _bagi_daftar_lampiran(data, col_widths, pakai_kolom_nama_alat, height):
    """Bagi daftar rincian jadi halaman-halaman yang PASTI muat."""
    daftar_rincian = data.get("daftar_rincian_uttp", [])

    if not isinstance(daftar_rincian, list):
        daftar_rincian = []

    cell_style = _cell_style_lampiran()
    is_lpg = _is_lampiran_lpg(data)
   
    tinggi_header = _tinggi_baris_lampiran(
        _header_lampiran_dinamis(
            data,
            pakai_kolom_nama_alat,
            is_lpg,
        ),
        col_widths,
        is_lpg=is_lpg,
    )

    tinggi_hal1 = (
        height - 1.5 * cm - JUDUL_HAL1_LAMPIRAN
        - BATAS_BAWAH_LAMPIRAN - TINGGI_TTD_LAMPIRAN
        - tinggi_header
    )

    tinggi_lanjutan = (
        height - 1.5 * cm - JARAK_LANJUTAN_LAMPIRAN
        - BATAS_BAWAH_LAMPIRAN - TINGGI_TTD_LAMPIRAN
        - tinggi_header
    )

    halaman = []
    halaman_skrg = []
    tinggi_skrg = 0.0
    tinggi_maks = tinggi_hal1
    nomor = 0
  
    for item in daftar_rincian:
        nomor += 1

        baris = _baris_lampiran_dinamis(
            data,
            item,
            nomor,
            pakai_kolom_nama_alat,
            cell_style,
            is_lpg=is_lpg,
        )

        if baris is None:
            continue

        tinggi_baris = _tinggi_baris_lampiran(
            baris,
            col_widths,
            is_lpg=is_lpg,
        )

        if halaman_skrg and (tinggi_skrg + tinggi_baris > tinggi_maks):
            halaman.append(halaman_skrg)
            halaman_skrg = []
            tinggi_skrg = 0.0
            tinggi_maks = tinggi_lanjutan

        halaman_skrg.append(item)
        tinggi_skrg += tinggi_baris

    if halaman_skrg or not halaman:
        halaman.append(halaman_skrg)

    return halaman


# =========================================================
# ELEMEN BERSAMA
# =========================================================
def draw_watermark(c, width, height):
    if not WATERMARK_PATH.exists():
        return

    try:
        watermark = ImageReader(str(WATERMARK_PATH))

        c.saveState()

        try:
            c.setFillAlpha(0.15)
        except Exception:
            pass

        size = 12 * cm

        c.drawImage(
            watermark,
            (width - size) / 2,
            (height - size) / 2,
            width=size,
            height=size,
            mask="auto",
        )

        c.restoreState()

    except Exception as exc:
        print(f"Watermark UTTP tidak dapat dimuat: {exc}")


def draw_header(c, width, height):
    margin = 1.5 * cm
    right_limit = width - margin
    y = height - 1.2 * cm

    if LOGO_PATH.exists():
        try:
            logo = ImageReader(str(LOGO_PATH))

            c.drawImage(
                logo,
                margin,
                y - 2.2 * cm + 0.45 * cm,
                width=1.9 * cm,
                height=2.2 * cm,
                mask="auto",
            )

        except Exception as exc:
            print(f"Logo UTTP tidak dapat dimuat: {exc}")

    center_x = width / 2 + 0.4 * cm

    c.setFont("Helvetica", 14)
    c.drawCentredString(
        center_x,
        y,
        "PEMERINTAH KABUPATEN TANGERANG",
    )
    y -= 0.8 * cm

    c.setFont("Helvetica-Bold", 18)
    c.drawCentredString(
        center_x,
        y,
        "DINAS PERINDUSTRIAN DAN PERDAGANGAN",
    )
    y -= 0.45 * cm

    c.setFont("Helvetica", 10)
    c.drawCentredString(
        center_x,
        y,
        "Jl. Atik Soewardi, Gedung Usaha-Usaha Daerah Lt. 3 Tigaraksa, Tangerang, Banten 15720",
    )
    y -= 0.45 * cm

    c.drawCentredString(
        center_x,
        y,
        "Laman: disperindag.tangerangkab.go.id  Pos-el: disperindag@tangerangkab.go.id",
    )
    y -= 0.35 * cm

    c.setLineWidth(2)
    c.line(margin, y, right_limit, y)

    y -= 0.1 * cm

    c.setLineWidth(0.8)
    c.line(margin, y, right_limit, y)

    return y


def draw_footer(c, width, page_text):
    margin = 1.5 * cm
    right_limit = width - margin

    c.setLineWidth(0.5)
    c.line(margin, 1.8 * cm, right_limit, 1.8 * cm)

    c.setFont("Helvetica-Oblique", 10)
    c.drawString(
        margin,
        1.5 * cm,
        "Dilarang menggandakan sebagian dan atau seluruh isi Surat Keterangan Hasil Pengujian ini tanpa seizin dari",
    )
    c.drawString(
        margin,
        1.2 * cm,
        "Bidang Kemetrologian Kabupaten Tangerang",
    )
    c.drawRightString(
        right_limit,
        0.9 * cm,
        page_text,
    )


def draw_wrapped_text(
    c,
    text,
    x,
    y,
    max_width,
    font_name="Helvetica",
    font_size=12,
    line_height=0.45 * cm,
):
    text = str(text or "")
    paragraphs = text.splitlines() or [""]

    lines = []

    for paragraph in paragraphs:
        words = paragraph.split()

        if not words:
            lines.append("")
            continue

        current = ""

        for word in words:
            candidate = word if not current else f"{current} {word}"

            if c.stringWidth(
                candidate,
                font_name,
                font_size,
            ) <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word

        if current:
            lines.append(current)

    c.setFont(font_name, font_size)

    for index, line in enumerate(lines):
        c.drawString(
            x,
            y - index * line_height,
            line,
        )

    return y - max(0, len(lines) - 1) * line_height


def draw_wrapped_address(
    c,
    text,
    x,
    y,
    max_width,
    font_name="Helvetica",
    font_size=12,
    line_height=0.45 * cm,
):
    # Rapikan teks alamat
    text = re.sub(
        r"\s+",
        " ",
        str(text or "").replace("\n", " ")
    ).strip()

    if not text:
        return y

    # Kenali komponen alamat
    pola = re.compile(
        r"(?<!\w)"
        r"(?:Jalan|Jln\.?|Jl\.?|"
        r"Kampung|Kp\.?|"
        r"Desa|Ds\.?|"
        r"Kelurahan|Kel\.?|"
        r"Kecamatan|Kec\.?|"
        r"Kabupaten|Kab\.?|Kota)"
        r"(?=\s|,|$)",
        re.IGNORECASE
    )

    posisi = list(pola.finditer(text))
    bagian = []

    if posisi:
        awal = text[:posisi[0].start()].strip()

        if awal:
            bagian.extend(awal.split())

        for i, match in enumerate(posisi):
            start = match.start()
            end = (
                posisi[i + 1].start()
                if i + 1 < len(posisi)
                else len(text)
            )

            potongan = text[start:end].strip()

            if potongan:
                bagian.append(potongan)
    else:
        bagian = text.split()

    # Ukur lebar teks berdasarkan font PDF
    def muat(teks):
        return (
            c.stringWidth(
                teks,
                font_name,
                font_size
            ) <= max_width
        )

    lines = []
    current = ""

    for komponen in bagian:
        candidate = (
            f"{current} {komponen}".strip()
        )

        if muat(candidate):
            current = candidate
            continue

        if current:
            lines.append(current)
            current = ""

        if muat(komponen):
            current = komponen
            continue

        
        # Jika komponen terlalu panjang,
        # lindungi kata penanda + nama pertamanya
        daftar_kata = komponen.split()

        if (
            len(daftar_kata) > 1
            and pola.fullmatch(daftar_kata[0])
        ):
            # Contoh: "Jalan Raya" tidak boleh terpisah
            # Begitu juga "Desa Bunder", "Kecamatan Cikupa"
            satuan = [
                " ".join(daftar_kata[:2])
            ] + daftar_kata[2:]
        else:
            satuan = daftar_kata

        for kata in satuan:
            candidate = (
                f"{current} {kata}".strip()
            )

            if muat(candidate):
                current = candidate
            else:
                if current:
                    lines.append(current)
                    current = ""

                if muat(kata):
                    current = kata
                else:
                    # Antisipasi teks yang lebih lebar
                    # daripada kolom sertifikat
                    for huruf in kata:
                        if muat(current + huruf):
                            current += huruf
                        else:
                            if current:
                                lines.append(current)
                            current = huruf


    if current:
        lines.append(current)

    # Cetak alamat
    c.setFont(font_name, font_size)

    for index, line in enumerate(lines):
        c.drawString(
            x,
            y - index * line_height,
            line
        )

    # Kembalikan posisi baris terakhir
    return (
        y - max(0, len(lines) - 1) * line_height
    )

def draw_bullet_notes(
    c,
    text,
    x,
    y,
    max_width,
    font_size=12,
    leading=0.42 * cm,
):
    bullet_indent = 0.45 * cm

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()

        if not line:
            y -= leading
            continue

        if not line.startswith("•"):
            c.setFont("Helvetica", font_size)
            c.drawString(x, y, line)
            y -= leading
            continue

        body = line[1:].strip()

        c.setFont("Helvetica", font_size)
        c.drawString(x, y, "•")

        words = body.split()
        current = ""

        for word in words:
            candidate = word if not current else f"{current} {word}"

            if c.stringWidth(
                candidate,
                "Helvetica",
                font_size,
            ) <= max_width - bullet_indent:
                current = candidate
            else:
                if current:
                    c.drawString(
                        x + bullet_indent,
                        y,
                        current,
                    )
                    y -= leading
                current = word

        if current:
            c.drawString(
                x + bullet_indent,
                y,
                current,
            )
            y -= leading

    return y


# =========================================================
# CATATAN
# =========================================================
def buat_catatan_uttp(data):
    jenis_pengujian = str(
        data.get("jenis_pengujian", "Tera Ulang")
    ).strip()

    tahun_tanda = get_tahun_tanda(data)

    # Teks diambil dari generator sertifikat Meter Air yang sudah digunakan.
    if _is_lampiran_meter_air(data):
        if jenis_pengujian.lower() == "tera":
            return (
                "Pembubuhan Tanda Tera :\n"
                f'• Tanda Daerah D4, Tanda Pegawai Berhak H dan Tanda Tera Sah SL4 "{tahun_tanda}" '
                "pada lemping yang dililit dengan kawat yang disegel dengan Tanda Jaminan JP8.\n"
                "• Tanda Jaminan JP8 pada bagian yang dapat menjadi potensi dilakukan "
                "perubahan yang mempengaruhi karakteristik kemetrologiannya."
            )
        return (
            "Pembubuhan Tanda Tera Ulang :\n"
            f'• Tanda Tera SAH SP6 "{tahun_tanda}" pada Alat Justir.\n'
            "• Tanda Jaminan JP8 pada bagian yang dapat menjadi potensi dilakukan "
            "perubahan yang mempengaruhi karakteristik kemetrologiannya."
        )

    if jenis_pengujian.lower() == "tera":
        return (
            "Pembubuhan Tanda Tera :\n"
            f'• Tanda Tera Sah SL6 "{tahun_tanda}", '
            "Tanda Daerah D8 dan Tanda Pegawai Berhak H "
            "pada lemping yang dililit dengan kawat yang disegel "
            "dengan Tanda Jaminan JP8.\n"
            "• Tanda Jaminan JP8 pada bagian yang dapat menjadi "
            "potensi dilakukan perubahan yang mempengaruhi "
            "karakteristik kemetrologiannya."
        )

    return (
        "Pembubuhan Tanda Tera Ulang :\n"
        f'• Tanda Tera Sah SP6 "{tahun_tanda}" '
        "dan JP8 pada Alat Justir.\n"
        "• Tanda Jaminan JP8 pada bagian yang dapat menjadi "
        "potensi dilakukan perubahan yang mempengaruhi "
        "karakteristik kemetrologiannya."
    )


# =========================================================
# HALAMAN 1
# =========================================================
def draw_halaman_1(c, width, height, data, total_pages):
    margin = 1.5 * cm
    content_left = 3.0 * cm
    right_limit = width - margin

    draw_watermark(c, width, height)

    y = draw_header(c, width, height)
    y -= 0.8 * cm

    c.setFont("Helvetica-Bold", 12)
    c.drawCentredString(
        width / 2,
        y,
        "SURAT KETERANGAN HASIL PENGUJIAN",
    )
    y -= 0.45 * cm

    c.setFont("Helvetica-Oblique", 12)
    c.drawCentredString(
        width / 2,
        y,
        "Verification Report",
    )
    y -= 0.45 * cm

    c.setFont("Helvetica", 12)
    c.drawCentredString(
        width / 2,
        y,
        f"Nomor : {data.get('nomor_sertifikat', '')}",
    )
    y -= 0.9 * cm

    labels = [
        "Nomor Order",
        "Nama Alat",
        "Pemilik",
        "Alamat",
        "Penera",
        "Tanggal Pengujian",
        "Hasil",
        "Berlaku sampai",
        "Catatan",
    ]

    max_label_width = max(
        c.stringWidth(label, "Helvetica", 12)
        for label in labels
    )

    colon_x = content_left + max_label_width + 1.5 * cm
    value_x = colon_x + 0.3 * cm
    line_spacing = 0.45 * cm

    def draw_field(
        label,
        sublabel,
        value,
        y_value,
        bold_label=False,
        bold_value=False,
        value_font_size=12,
    ):
        label_font = (
            "Helvetica-Bold"
            if bold_label
            else "Helvetica"
        )
        sublabel_font = (
            "Helvetica-BoldOblique"
            if bold_label
            else "Helvetica-Oblique"
        )
        value_font = (
            "Helvetica-Bold"
            if bold_value
            else "Helvetica"
        )

        c.setFont(label_font, 12)
        c.drawString(content_left, y_value, label)

        underline_width = c.stringWidth(
            label,
            label_font,
            12,
        )
        c.line(
            content_left,
            y_value - 0.08 * cm,
            content_left + underline_width,
            y_value - 0.08 * cm,
        )

        c.setFont(sublabel_font, 12)
        c.drawString(
            content_left,
            y_value - line_spacing,
            sublabel,
        )

        c.setFont("Helvetica", 12)
        c.drawString(colon_x, y_value, ":")

        if label == "Alamat":

            low_y = draw_wrapped_address(
                c,
                value,
                value_x,
                y_value,
                right_limit - value_x,
                font_name=value_font,
                font_size=value_font_size,
            )

        else:

            low_y = draw_wrapped_text(
                c,
                value,
                value_x,
                y_value,
                right_limit - value_x,
                font_name=value_font,
                font_size=value_font_size,
            )

        return min(
            low_y - 0.5 * cm,
            y_value - 0.9 * cm,
        )

    y = draw_field(
        "Nomor Order",
        "Order Number",
        data.get("nomor_order", ""),
        y,
    )

    y = draw_field(
        "Nama Alat",
        "Measuring Instrument",
        susun_nama_alat_sertifikat(data),
        y,
        bold_label=True,
        bold_value=True,
    )

    y = draw_field(
        "Pemilik",
        "User",
        data.get("pemilik", ""),
        y,
        bold_label=True,
        bold_value=True,
    )

    y = draw_field(
        "Alamat",
        "Address",
        data.get("alamat", ""),
        y,
    )

    y -= 0.2 * cm

    # Penera
    c.setFont("Helvetica", 12)
    c.drawString(content_left, y, "Penera")
    c.line(
        content_left,
        y - 0.08 * cm,
        content_left + c.stringWidth(
            "Penera",
            "Helvetica",
            12,
        ),
        y - 0.08 * cm,
    )

    c.setFont("Helvetica-Oblique", 12)
    c.drawString(
        content_left,
        y - line_spacing,
        "Calibration Technician",
    )

    c.setFont("Helvetica", 12)
    c.drawString(colon_x, y, ":")

    penera_lines = []

    if data.get("penera_1"):
        penera_lines.append(
            f"{data.get('penera_1', '')} / "
            f"NIP. {data.get('nip_penera_1', '')}"
        )

    if (
        int(data.get("jumlah_penera", 1) or 1) == 2
        and data.get("penera_2")
    ):
        penera_lines.append(
            f"{data.get('penera_2', '')} / "
            f"NIP. {data.get('nip_penera_2', '')}"
        )

    if not penera_lines:
        penera_lines = [""]

    for index, penera in enumerate(penera_lines):
        font_size = 12

        while (
            c.stringWidth(
                penera,
                "Helvetica",
                font_size,
            ) > right_limit - value_x
            and font_size > 9
        ):
            font_size -= 0.25

        c.setFont("Helvetica", font_size)
        c.drawString(
            value_x,
            y - index * 0.45 * cm,
            penera,
        )

    y -= (
        1.15 * cm
        if len(penera_lines) > 1
        else 0.9 * cm
    )

    y = draw_field(
        "Tanggal Pengujian",
        "Date Of Verification",
        format_tanggal(
            data.get("tanggal_pengujian")
            or data.get("tanggal")
        ),
        y,
    )

    # Hasil
    jenis = data.get(
        "jenis_pengujian",
        "Tera Ulang",
    )
    hasil = (
        f"Disahkan untuk {jenis} "
        f"Tahun {get_tahun_pengujian(data)}"
    )

    c.setFont("Helvetica", 12)
    c.drawString(content_left, y, "Hasil")
    c.line(
        content_left,
        y - 0.08 * cm,
        content_left + c.stringWidth(
            "Hasil",
            "Helvetica",
            12,
        ),
        y - 0.08 * cm,
    )

    c.setFont("Helvetica-Oblique", 12)
    c.drawString(
        content_left,
        y - line_spacing,
        "Results",
    )

    c.setFont("Helvetica", 12)
    c.drawString(colon_x, y, ":")

    c.setFont("Helvetica", 12)
    c.drawString(value_x, y, hasil)

    c.setFont("Helvetica", 12)
    y -= 0.45 * cm
    c.drawString(
        value_x,
        y,
        "Berdasarkan Undang-Undang RI No. 2 Tahun 1981",
    )
    y -= 0.45 * cm
    c.drawString(
        value_x,
        y,
        "tentang Metrologi Legal",
    )
    y -= 0.65 * cm

    # Berlaku sampai
    berlaku_sampai = _berlaku_sampai_sertifikat_uttp(data)

    c.setFont("Helvetica", 12)
    c.drawString(content_left, y, "Berlaku sampai")
    c.line(
        content_left,
        y - 0.08 * cm,
        content_left + c.stringWidth(
            "Berlaku sampai",
            "Helvetica",
            12,
        ),
        y - 0.08 * cm,
    )

    c.setFont("Helvetica-Oblique", 12)
    c.drawString(
        content_left,
        y - line_spacing,
        "This report due to",
    )

    c.setFont("Helvetica", 12)
    c.drawString(colon_x, y, ":")

    c.setFont("Helvetica", 12)
    c.drawString(
        value_x,
        y,
        format_tanggal(berlaku_sampai),
    )
    y -= 1.0 * cm

    # Catatan
    c.setFont("Helvetica", 12)
    c.drawString(content_left, y, "Catatan")
    c.line(
        content_left,
        y - 0.08 * cm,
        content_left + c.stringWidth(
            "Catatan",
            "Helvetica",
            12,
        ),
        y - 0.08 * cm,
    )

    c.setFont("Helvetica-Oblique", 12)
    c.drawString(
        content_left,
        y - line_spacing,
        "Note",
    )

    c.setFont("Helvetica", 12)
    c.drawString(colon_x, y, ":")

    y = draw_bullet_notes(
        c,
        buat_catatan_uttp(data),
        value_x,
        y,
        right_limit - value_x,
        font_size=11,
        leading=0.42 * cm,
    )

    y -= 0.35 * cm

    c.setFont("Helvetica-Bold", 12)
    c.drawString(
        value_x,
        y,
        "Dilarang memutus segel tera tanpa sepengetahuan",
    )
    y -= 0.4 * cm
    c.drawString(
        value_x,
        y,
        "Unit Metrologi Legal.",
    )
    y -= 0.65 * cm

    # Tanda tangan Kepala Bidang
    signature_x = width - margin - 10 * cm

    tanggal_cetak = (
        data.get("tanggal_sertifikat")
        or data.get("tanggal_cetak")
        or data.get("tanggal_pengujian")
    )

    c.setFont("Helvetica", 12)
    c.drawString(
        signature_x,
        y,
        f"Tangerang, {format_tanggal(tanggal_cetak)}",
    )
    y -= 0.75 * cm

    c.drawString(
        signature_x,
        y,
        "A.n. Kepala Dinas Perindustrian dan Perdagangan",
    )
    y -= 0.4 * cm

    c.drawString(
        signature_x,
        y,
        "Kabupaten Tangerang",
    )
    y -= 0.4 * cm

    c.drawString(
        signature_x,
        y,
        "Kepala Bidang Kemetrologian",
    )
    y -= 1.8 * cm

    c.drawString(
        signature_x,
        y,
        "Priatin Saputra, S.Kom., M.Si.",
    )
    y -= 0.4 * cm

    c.drawString(
        signature_x,
        y,
        "Penata Tk. I (III/d)",
    )
    y -= 0.4 * cm

    c.drawString(
        signature_x,
        y,
        "NIP. 198505152011011004",
    )

    draw_footer(
        c,
        width,
        f"Halaman 1 dari {total_pages}"
    )
    _gambar_label_draf_uttp(c, width, height, data)


# =========================================================
# HALAMAN 2
# =========================================================
def _gambar_label_draf_uttp(c, width, height, data):
    # Pratinjau lokal diberi label di seluruh halaman sebelum integrasi database.
    if not data.get("_draft_uttp_meter_air"):
        return
    c.saveState()
    c.setFillColor(colors.HexColor("#A52323"))
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(width / 2, height - 0.55 * cm, "DRAF - BUKAN SKHP RESMI")
    c.restoreState()


def draw_halaman_2(
    c,
    width,
    height,
    data,
    total_pages,
    maksimal_baris=24,
    kelompok_halaman=None,
):

    margin_old = 1.5 * cm
    margin_left_content = 3.0 * cm
    right_limit_old = width - margin_old

    nomor_sertifikat = str(
        data.get("nomor_sertifikat", "")
    )

    daftar_rincian = data.get(
        "daftar_rincian_uttp",
        []
    )

    if not isinstance(daftar_rincian, list):
        daftar_rincian = []

    # Nama UTTP mengikuti pilihan pengguna
    daftar_alat = data.get(
        "daftar_alat_uttp",
        []
    )

    nama_alat_uttp = str(
        data.get("nama_alat", "UTTP")
    ).strip()

    if (
        isinstance(daftar_alat, list)
        and daftar_alat
        and isinstance(daftar_alat[0], dict)
    ):
        nama_alat_uttp = str(
            daftar_alat[0].get(
                "nama_alat",
                nama_alat_uttp
            )
        ).strip()

    if not nama_alat_uttp:
        nama_alat_uttp = "UTTP"
    tampilkan_kolom_nama_alat = (
        nama_alat_uttp.strip().lower() == "timbangan"
    )

    is_lpg = _is_lampiran_lpg(data)

    if is_lpg:
        table_margin_left = margin_left_content
        col_widths = _lebar_kolom_lampiran_lpg()
    elif tampilkan_kolom_nama_alat:
        # Tabel 8 kolom dibuat lebih lebar
        table_margin_left = 2.5 * cm

        col_widths = [
            0.7 * cm,   # No.
            2.5 * cm,   # Nama Alat
            2.5 * cm,   # Merek
            2.6 * cm,   # Model / Tipe
            2.3 * cm,   # Nomor Seri
            2.4 * cm,   # Kapasitas
            2.4 * cm,   # Daya Baca
            1.2 * cm,   # Kelas
        ]
    else:
        table_margin_left = margin_left_content

        col_widths = [
            0.8 * cm,   # No.
            2.4 * cm,   # Merek
            3.0 * cm,   # Model / Tipe
            2.8 * cm,   # Nomor Seri
            2.8 * cm,   # Kapasitas
            2.8 * cm,   # Daya Baca
            1.5 * cm,   # Kelas
        ]

    
    col_widths, tampilkan_kolom_nama_alat, _ = (
        _kolom_lampiran(data)
    )

    # Pertahankan posisi tabel lama untuk Timbangan dan LPG.
    if _is_lampiran_meter_air(data):
        table_margin_left = (width - sum(col_widths)) / 2
    elif _pakai_nomor_alat(data):
        table_margin_left = 2.1 * cm

    table_total_width = sum(col_widths)

    # Bagi daftar jadi halaman-halaman yang PASTI muat
    if kelompok_halaman is None:
        kelompok_halaman = _bagi_daftar_lampiran(
            data,
            col_widths,
            tampilkan_kolom_nama_alat,
            height,
        )

    if not kelompok_halaman:
        kelompok_halaman = [[]]
    
    cell_style = _cell_style_lampiran()

    table_center_x = (
        table_margin_left
        + table_total_width / 2
    )

    # =====================================================
    # BUAT SETIAP HALAMAN LAMPIRAN
    # =====================================================
    for halaman_index, kelompok_data in enumerate(
        kelompok_halaman
    ):
        nomor_halaman = halaman_index + 2

        # Halaman kedua sudah dibuat oleh generator.
        # Tambahkan halaman baru mulai lampiran kedua.
        if halaman_index > 0:
            c.showPage()

        y = height - margin_old

        # Header lampiran tetap muncul di semua halaman
        c.setFillGray(0)
        c.setFont("Helvetica", 10)

        c.drawRightString(
            right_limit_old,
            y,
            (
                "Lampiran Sertifikat Nomor : "
                f"{nomor_sertifikat}"
            )
        )

        # =================================================
        # HALAMAN LAMPIRAN PERTAMA / HALAMAN 2
        # =================================================
        if halaman_index == 0:
            y -= 0.9 * cm

            left_col_x = margin_left_content

            label_spesifikasi = [
                "Metode",
                "Standar",
                "Telusuran",
            ]

            max_label_width = max(
                c.stringWidth(
                    label,
                    "Helvetica",
                    12
                )
                for label in label_spesifikasi
            )

            colon_x_fixed = (
                left_col_x
                + max_label_width
                + 0.5 * cm
            )

            value_x = colon_x_fixed + 0.3 * cm

            # =============================================
            # METODE, STANDAR, DAN TELUSURAN
            # =============================================
            c.setFont("Helvetica-Bold", 12)
            c.drawString(
                left_col_x,
                y,
                "Metode, Standar, dan Telusuran"
            )

            y -= 0.45 * cm

            # Metode
            c.setFont("Helvetica", 12)
            c.drawString(left_col_x, y, "Metode")
            c.drawString(colon_x_fixed, y, ":")

            normal_text = (
                "Membandingkan langsung dengan standar ("
            )
            italic_text = "Direct Comparison"
            closing_text = ")"

            c.drawString(
                value_x,
                y,
                normal_text
            )

            normal_width = c.stringWidth(
                normal_text,
                "Helvetica",
                12
            )

            x_italic = value_x + normal_width

            c.setFont("Helvetica-Oblique", 12)
            c.drawString(
                x_italic,
                y,
                italic_text
            )

            italic_width = c.stringWidth(
                italic_text,
                "Helvetica-Oblique",
                12
            )

            c.setFont("Helvetica", 12)
            c.drawString(
                x_italic + italic_width,
                y,
                closing_text
            )

            y -= 0.45 * cm

            # Standar
            c.setFont("Helvetica", 12)
            c.drawString(
                left_col_x,
                y,
                "Standar"
            )
            c.drawString(
                colon_x_fixed,
                y,
                ":"
            )

            # Ambil pilihan alat standar dari aplikasi
            daftar_standar = data.get(
                "alat_standar",
                []
            )

            # Pastikan bentuk datanya selalu list
            if isinstance(daftar_standar, list):
                daftar_standar = [
                    str(item).strip().upper()
                    for item in daftar_standar
                    if str(item).strip()
                ]
            else:
                nilai_standar = str(
                    daftar_standar or ""
                ).strip().upper()

                daftar_standar = (
                    [nilai_standar]
                    if nilai_standar
                    else []
                )

            # Urutan kelas standar tertinggi ke terendah
            urutan_kelas_standar = {
                "F1": 1,
                "F2": 2,
                "M1": 3,
                "M2": 4,
            }

            daftar_standar = sorted(
                daftar_standar,
                key=lambda item: urutan_kelas_standar.get(
                    item,
                    999
                )
            )

            # Hilangkan pilihan yang sama
            daftar_standar = list(
                dict.fromkeys(daftar_standar)
            )

            # Nilai bawaan jika belum ada pilihan
            if not daftar_standar:
                daftar_standar = ["M2"]

            # Format penulisan
            if len(daftar_standar) == 1:
                kelas_standar_text = daftar_standar[0]

            elif len(daftar_standar) == 2:
                kelas_standar_text = (
                    f"{daftar_standar[0]} dan "
                    f"{daftar_standar[1]}"
                )

            else:
                kelas_standar_text = (
                    ", ".join(daftar_standar[:-1])
                    + ", dan "
                    + daftar_standar[-1]
                )

            if _is_lampiran_meter_air(data):
                standar_text = f"Bejana Ukur Standar {_volume_bus_meter_air(data)}"
            else:
                standar_text = (
                    "Anak Timbangan Standar Kelas "
                    f"{kelas_standar_text}"
                )

            c.drawString(
                value_x,
                y,
                standar_text
            )

            y -= 0.45 * cm

            # Telusuran
            c.drawString(
                left_col_x,
                y,
                "Telusuran"
            )

            c.drawString(
                colon_x_fixed,
                y,
                ":"
            )

            c.drawString(
                value_x,
                y,
                str(data.get("standar_telusuran") or "Direktorat Metrologi")
                if _is_lampiran_meter_air(data)
                else "Direktorat Metrologi Bandung"
            )

            y -= 0.8 * cm

            # =============================================
            # JUDUL DAFTAR UTTP
            # =============================================
            c.setFont("Helvetica-Bold", 12)

            if _is_lampiran_lpg(data):
                c.drawCentredString(
                    table_center_x,
                    y,
                    f"DAFTAR UTTP {nama_alat_uttp.upper()}",
                )

                y -= 0.45 * cm

                c.drawCentredString(
                    table_center_x,
                    y,
                    "PANGKALAN GAS LPG",
                )
            else:
                c.drawCentredString(
                    table_center_x,
                    y,
                    "DAFTAR UTTP",
                )

                y -= 0.45 * cm

                c.drawCentredString(
                    table_center_x,
                    y,
                    nama_alat_uttp.upper(),
                )

            y -= 0.7 * cm


        # =================================================
        # HALAMAN LANJUTAN / HALAMAN 3 DAN SETERUSNYA
        # =================================================
        else:
            # Langsung beri jarak dari header menuju tabel
            y -= 0.8 * cm

        # =================================================
        # DATA TABEL
        # =================================================
        table_data = [
            _header_lampiran_dinamis(
                data,
                tampilkan_kolom_nama_alat,
                is_lpg,
            )
        ]

        nomor_awal = sum(
            len(halaman)
            for halaman in kelompok_halaman[:halaman_index]
        )

        for nomor, item in enumerate(
            kelompok_data,
            start=nomor_awal + 1
        ):
            baris = _baris_lampiran_dinamis(
                data,
                item,
                nomor,
                tampilkan_kolom_nama_alat,
                cell_style,
                is_lpg=is_lpg,
            )


            if baris is not None:
                table_data.append(baris)


        if len(table_data) == 1:
            jumlah_kolom = len(table_data[0])
            table_data.append(
                ["1"] + [""] * (jumlah_kolom - 1)
            )

        table = Table(
            table_data,
            colWidths=col_widths,
            repeatRows=1,
        )

        table.setStyle(
            _style_tabel_lampiran(is_lpg)
        )

        table_width, table_height = table.wrap(
            table_total_width,
            height,
        )

        table.drawOn(
            c,
            table_margin_left,
            y - table_height,
        )

        y = y - table_height - 0.9 * cm

        # =================================================
        # TANDA TANGAN HANYA PADA HALAMAN TERAKHIR
        # =================================================
        if halaman_index == len(kelompok_halaman) - 1:
            signature_x = (
                width
                - margin_old
                - 7.0 * cm
            )

            c.setFont("Helvetica", 12)
            c.drawString(
                signature_x,
                y,
                "Pegawai Berhak,"
            )

            y -= 1.8 * cm

            pegawai = (
                data.get("pegawai_berhak")
                or data.get("penera_1")
                or ""
            )

            nip_pegawai = (
                data.get("nip_pegawai_berhak")
                or data.get("nip_penera_1")
                or ""
            )

            golongan = (
                data.get("golongan_pegawai_berhak")
                or data.get("golongan_penera_1")
                or ""
            )

            c.setFont("Helvetica", 12)

            c.drawString(
                signature_x,
                y,
                str(pegawai)
            )

            y -= 0.4 * cm

            if golongan:
                c.drawString(
                    signature_x,
                    y,
                    str(golongan)
                )

                y -= 0.4 * cm

            c.drawString(
                signature_x,
                y,
                f"NIP. {nip_pegawai}"
            )

        draw_footer(
            c,
            width,
            (
                f"Halaman {nomor_halaman} "
                f"dari {total_pages}"
            )
        )
        _gambar_label_draf_uttp(c, width, height, data)


# =========================================================
# GENERATOR UTAMA
# =========================================================
def generate_sertifikat_uttp_pdf(
    data,
    output_path="sertifikat_uttp.pdf",
):
    output_path = Path(output_path)

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    daftar_rincian = data.get(
        "daftar_rincian_uttp",
        []
    )

    if not isinstance(daftar_rincian, list):
        daftar_rincian = []

    if _is_lampiran_meter_air(data):
        _volume_bus_meter_air(data)
        _berlaku_sampai_sertifikat_uttp(data)
        if any(
            isinstance(item, dict) and str(item.get("nama_alat") or "Meter Air").strip().lower() != "meter air"
            for item in daftar_rincian
        ):
            raise ValueError("Lampiran Meter Air tidak boleh tercampur dengan jenis UTTP lain.")

    maksimal_baris = 20

    width, height = A4

    col_widths, pakai_kolom_nama_alat, _ = _kolom_lampiran(data)

    kelompok_halaman = _bagi_daftar_lampiran(
        data,
        col_widths,
        pakai_kolom_nama_alat,
        height,
    )

    jumlah_halaman_lampiran = max(1, len(kelompok_halaman))

    total_pages = 1 + jumlah_halaman_lampiran


    c = canvas.Canvas(
        str(output_path),
        pagesize=A4,
    )

    width, height = A4

    draw_halaman_1(
        c,
        width,
        height,
        data,
        total_pages,
    )

    c.showPage()

    draw_halaman_2(
        c,
        width,
        height,
        data,
        total_pages,
        maksimal_baris=maksimal_baris,
        kelompok_halaman=kelompok_halaman,
    )


    c.save()

    return str(output_path)


# Alias agar mudah dipanggil dari versi aplikasi lain.
generate_sertifikat_uttp = generate_sertifikat_uttp_pdf
