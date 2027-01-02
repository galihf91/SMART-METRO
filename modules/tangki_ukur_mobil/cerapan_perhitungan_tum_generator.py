"""Generator PDF Cerapan Perhitungan Tangki Ukur Mobil (SMART METRO).

Acuan layout: sheet MTU, Cerapan TUM 24 KL tanggal 24 Juli 2026.
Satu lembar per kompartemen, menggunakan snapshot hasil pengukuran yang
sudah disimpan dari app_tangki_ukur_mobil.py. Tidak mengakses Supabase dan
tidak menetapkan hasil SAH/BATAL. Rumus dikerjakan oleh aplikasi utama.

Antarmuka:
    generate_cerapan_perhitungan_tum_pdf(data, filename)
"""

from datetime import date, datetime
from math import isclose, isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, Table, TableStyle, Spacer


KOMPARTEMEN = ("I", "II", "III", "IV")
SEL_WAJIB = (
    "Y15", "Y16", "AB27", "AE29", "AH27", "AH28", "AH29", "AE31", "AE32",
    "AE33", "I33", "L33", "U33", "X33", "AM33", "AC35", "AC36", "AC37",
    "AC38", "AC39", "AC40", "AD41", "AD42", "V44", "AC44", "U46", "Q47",
    "X47", "AB47", "AF47", "U48", "R49", "AC52", "S55", "S56", "AD58",
    "AJ58", "V60", "Z60", "R61", "AD61", "AG61", "AN61", "V62", "Z62",
    "R64", "AB64", "R66", "Z66", "Z62",
)
MARGIN_X = 24
MARGIN_TOP = 22
MARGIN_BOTTOM = 22
PAGE_W, PAGE_H = letter
BODY_W = PAGE_W - 2 * MARGIN_X
BODY_H = PAGE_H - MARGIN_TOP - MARGIN_BOTTOM


def _num(value, digits=None):
    """Format angka Indonesia, tanpa mengubah nilai perhitungan asli."""
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        raise ValueError("Nilai Boolean bukan angka pengukuran.")
    x = float(value)
    if not isfinite(x):
        raise ValueError("Nilai pengukuran tidak berhingga.")
    if x == 0:
        x = 0.0
    if digits is None:
        return f"{x:.12g}".replace(".", ",")
    return f"{x:,.{digits}f}".translate(str.maketrans({",": ".", ".": ","}))


def _text(value, empty=""):
    if value is None:
        return empty
    s = str(value).strip()
    return s or empty


def _tanggal(value):
    if isinstance(value, (date, datetime)):
        d = value
    else:
        try:
            d = date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            return _text(value)
    bulan = ("Januari", "Februari", "Maret", "April", "Mei", "Juni",
             "Juli", "Agustus", "September", "Oktober", "November", "Desember")
    return f"{d.day} {bulan[d.month - 1]} {d.year}"


def _penera(data, i):
    nama = _text(data.get(f"nama_penera_{i}"))
    nip = _text(data.get(f"nip_penera_{i}"))
    if i == 1:
        nama = nama or _text(data.get("nama_penera"))
        nip = nip or _text(data.get("nip_penera"))
    if not nama:
        return ""
    return f"{nama}\nNIP. {nip}" if nip else nama


def _periksa(data):
    """Pastikan snapshot terintegrasi lengkap dan sesuai dengan data teknis."""
    if not isinstance(data, dict) or data.get("mode_cerapan_tum") != "excel":
        raise ValueError("Cerapan perhitungan hanya tersedia untuk data terintegrasi Excel.")
    if data.get("metode") != "Penakaran masuk" or not isclose(
        float(data.get("suhu_dasar", 28)), 28.0, rel_tol=0, abs_tol=1e-9
    ):
        raise ValueError("Acuan Excel menggunakan Penakaran masuk, suhu dasar 28 °C.")
    jumlah = int(data.get("jumlah_kompartemen", 0))
    if not 1 <= jumlah <= 4:
        raise ValueError("Jumlah kompartemen harus antara 1 dan 4.")
    paket = data.get("cerapan_perhitungan")
    teknis = data.get("data_kompartemen")
    if not isinstance(paket, dict) or not isinstance(teknis, list) or len(teknis) != jumlah:
        raise ValueError("Snapshot cerapan belum lengkap.")
    nama_aktif = KOMPARTEMEN[:jumlah]
    if set(paket) != set(nama_aktif):
        raise ValueError("Snapshot tidak sesuai jumlah kompartemen.")
    for i, nama in enumerate(nama_aktif):
        h = paket[nama]
        c = h.get("sel_excel", {})
        if h.get("versi_rumus") not in (
            "MTU-2026-07-24-v1",
            "MTU-2026-07-24-v2",
        ):
            raise ValueError(
                f"Kompartemen {nama}: versi rumus tidak dikenali: "
                f"{h.get('versi_rumus')}"
            )
        if h.get("versi_rumus") == "MTU-2026-07-24-v2":
            inp = h.get("input", {})
            jumlah_baris = inp.get("jumlah_baris_penakaran")
            tambahan = inp.get("penakaran_tambahan")
            if (type(jumlah_baris) is not int or not 1 <= jumlah_baris <= 10
                    or not isinstance(tambahan, list) or len(tambahan) != max(0, jumlah_baris-3)):
                raise ValueError(f"Kompartemen {nama}: jumlah baris penakaran tidak valid.")
        for key in SEL_WAJIB:
            v = c.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(v):
                raise ValueError(f"Kompartemen {nama}: hasil {key} belum valid.")
        sumber = h.get("sumber_ruang_kosong")
        if sumber not in ("AG61", "AM33"):
            raise ValueError(f"Kompartemen {nama}: sumber ruang kosong belum dipilih.")
        if c[sumber] < 0:
            raise ValueError(f"Kompartemen {nama}: ruang kosong negatif.")
        unit = teknis[i]
        if unit.get("kompartemen") != nama:
            raise ValueError(f"Identitas kompartemen {nama} tidak sesuai.")
        for field, cell in {"t1": "AF47", "t2": "R49", "T": "Z66",
                            "kepekaan": "AC52", "ruang_kosong": sumber}.items():
            if unit.get(field) is None or not isclose(
                float(unit[field]), c[cell], rel_tol=1e-12, abs_tol=1e-9
            ):
                raise ValueError(f"Kompartemen {nama}: {field} tidak konsisten dengan cerapan.")
    return nama_aktif


class _Layout:
    def __init__(self, scale=1.0):
        self.scale = scale
        s = scale
        self.font = 8.8 * s
        self.styles = {}
        for name, alignment, bold, size in (
            ("left", TA_LEFT, False, 8.8), ("right", TA_RIGHT, False, 8.8),
            ("center", TA_CENTER, False, 8.8), ("bold", TA_LEFT, True, 8.8),
            ("cbold", TA_CENTER, True, 8.8), ("rbold", TA_RIGHT, True, 8.8),
            ("small", TA_LEFT, False, 8.0), ("csmall", TA_CENTER, False, 8.0),
            ("title", TA_CENTER, True, 10.0), ("heading", TA_LEFT, True, 9.4),
        ):
            self.styles[name] = ParagraphStyle(
                name=name, fontName="Helvetica-Bold" if bold else "Helvetica",
                fontSize=size*s, leading=(size+1.7)*s, alignment=alignment,
                spaceBefore=0, spaceAfter=0, splitLongWords=True,
            )

    def p(self, text, style="left"):
        # Seluruh data penera dan identitas diperlakukan sebagai teks biasa.
        return Paragraph(escape(_text(text)).replace("\n", "<br/>"), self.styles[style])

    def table(self, rows, widths, *, grid=False, extra=(), pad=2.0):
        t = Table(rows, colWidths=widths, hAlign="LEFT")
        commands = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), pad*self.scale),
            ("BOTTOMPADDING", (0, 0), (-1, -1), pad*self.scale),
        ]
        if grid:
            commands.append(("GRID", (0, 0), (-1, -1), 0.45, colors.black))
        commands.extend(extra)
        t.setStyle(TableStyle(commands))
        return t

    def space(self, height=5):
        return Spacer(1, height*self.scale)

    def komponen(self, data, nama, snap):
        c = snap["sel_excel"]
        p, t, sp = self.p, self.table, self.space
        n = lambda sel, digits=None: _num(c.get(sel), digits)
        out = []

        # =====================================================
        # KOP CERAPAN TANGKI UKUR MOBIL
        # =====================================================
        out.append(t([
            [
                p("CERAPAN TANGKI UKUR MOBIL", "title"),
                p("Kompartemen", "center"),
                p(nama, "center"),
            ],
            [
                "",
                p("Nomor Order", "center"),
                p(
                    _text(data.get("nomor_order"), "-"),
                    "csmall"
                ),
            ],
        ], [
            BODY_W - 176,
            86,
            90,
        ],
            grid=True,
            pad=4,
            extra=[
                ("SPAN", (0, 0), (0, 1)),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        ))

        out.append(sp(4))

        # Identitas kiri/kanan; baris membesar mengikuti teks, termasuk alamat.
        pemilik = _text(data.get("pemilik"), "-")
        left = [
            ("Tangki Ukur Untuk", _text(data.get("jenis_cairan") or data.get("nama_alat"), "-")),
            ("Merek / Buatan", _text(data.get("merek_tangki"), "-")),
            ("Tipe / No. Seri Tangki", _text(data.get("tipe_no_seri_tangki"), "-")),
            ("Pemakai / Pemilik", pemilik),
            ("Tanggal Pengujian", _tanggal(data.get("tanggal_pengujian"))),
        ]
        right = [
            ("Merek Kendaraan", _text(data.get("merek_kendaraan"), "-")),
            ("No. Rangka / Mesin", _text(data.get("nomor_chasis_no_mesin") or data.get("nomor_rangka_no_mesin"), "-")),
            ("No. Polisi", _text(data.get("nomor_polisi"), "-")),
            ("Pemilik (sesuai input)", pemilik),
            ("Alamat", _text(data.get("alamat"), "-")),
        ]
        ir = [[p("SPESIFIKASI ALAT", "heading"), "", p("DATA KENDARAAN", "heading"), ""]]
        for (lk, lv), (rk, rv) in zip(left, right):
            ir.append([p(lk), p(": "+lv), p(rk), p(": "+rv)])
        out.append(t(ir, [99, 183, 106, BODY_W-388], pad=1.0,
                     extra=[("SPAN", (0,0),(1,0)), ("SPAN",(2,0),(3,0))]))

        # Paraf kosong, tidak merekonstruksi tanda tangan penera.
        pg = [[p("Penguji", "bold"), p(_penera(data, 1) or "-"), p("Paraf 1:"), ""]]
        if _penera(data, 2):
            pg.append([p("Penguji 2", "bold"), p(_penera(data, 2)), p("Paraf 2:"), ""])
        out.append(t(pg, [99, 305, 53, BODY_W-457], pad=1.6,
                     extra=[("LINEBELOW", (3,0),(3,0), 0.4, colors.black)] +
                           ([("LINEBELOW",(3,1),(3,1),0.4,colors.black)] if len(pg)>1 else [])))
        out.append(sp(4))

        out.append(t([
            [p("Koefisien muai kubik bahan TUM (γm)"), p("= "+n("Y15", 10).rstrip("0").rstrip(",")+" /°C")],
            [p("Koefisien muai kubik bahan Bejana Ukur Standar (γs)"), p("= "+n("Y16", 10).rstrip("0").rstrip(",")+" /°C")],
        ], [338, BODY_W-338], pad=0.8))
        out.append(sp(3))

        # Tabel penakaran. Kapasitas bejana tidak diinventasi dari template.
        # Waktu tetesan adalah acuan tertulis pada Excel, bukan catatan durasi ukur aktual.
        widths = [25, 67, 40, 54, 67, 40, 54, 40, 41, 46]
        widths.append(BODY_W - sum(widths))
        assert sum(widths) == BODY_W
        rows = [
            [p("Penakaran dengan Bejana Ukur Standar", "cbold")] + [""]*10,
            [p("No.", "cbold"), p("Volume Bejana Standar\nAcuan tetesan 30 sekon", "cbold"), "", "",
             p("Volume TUM\nAcuan tetesan 30 sekon", "cbold"), "", "",
             p("Kepekaan\nAcuan tetesan 10 sekon", "cbold"), "", "",
             p("Ruang Kosong\nAcuan 20 sekon", "cbold")],
            [p(""), p("Volume\nVs (L)", "csmall"), p("Suhu\nts (°C)", "csmall"),
             p("Massa jenis\n(kg/m³)", "csmall"), p("Volume\nmasuk (L)", "csmall"),
             p("Suhu\ntm (°C)", "csmall"), p("Massa jenis\n(kg/m³)", "csmall"),
             p("Volume\nkeluar (L)", "csmall"), p("Volume\nmasuk (L)", "csmall"),
             p("Tinggi\nsalib (mm)", "csmall"), p("Volume\nmasuk (L)", "csmall")],
        ]
        # Hanya cetak baris penakaran yang benar-benar diisi.
        inp = snap.get("input", {})
        dinamis = snap.get("versi_rumus") == "MTU-2026-07-24-v2"
        jumlah_baris = inp.get("jumlah_baris_penakaran", 3) if dinamis else 3
        tambahan = inp.get("penakaran_tambahan", []) if dinamis else []

        def terisi(value):
            return value is not None and str(value).strip() != ""

        def volume_text(value):
            return _num(value) if isinstance(value, (int, float)) else value

        kiri = []
        for i in range(1, jumlah_baris + 1):
            if i <= 3:
                baris = 26 + i
                d = c.get(f"D{baris}")
                v = c.get(f"P{baris}")
                ts = c.get(f"I{baris}")
                tm = c.get(f"U{baris}")
                # Sel P yang kosong dapat bernilai 0 dari formula Excel,
                # tetapi bukan penakaran tambahan.
                if not terisi(d) and v == 0:
                    v = None
            else:
                row = tambahan[i-4]
                d = v = row["volume"]
                ts, tm = row["ts"], row["tm"]

            if not any(terisi(x) for x in (d, v, ts, tm)):
                continue

            kiri.append([
                p(len(kiri) + 1, "center"),
                p(volume_text(d), "center"),
                p(_num(ts, 1), "center"), "",
                p(volume_text(v), "center"),
                p(_num(tm, 1), "center"), "",
            ])

        kiri.append([
            "", p("Rata-rata", "cbold"), p(n("I33",2),"cbold"),
            p(n("L33",4),"cbold"), p("Rata-rata","cbold"),
            p(n("U33",2),"cbold"), p(n("X33",4),"cbold")
        ])

        kanan = [
            [p(n("AB27"),"center"),p("-","center"),p(n("AH27",1),"center"),p(n("AK27"),"center")],
            [p("t1","center"),p("-","center"),p(n("AH28",1),"center"),p(n("AK28"),"center")],
            [p("-","center"),p(n("AE29"),"center"),p(n("AH29",1),"center"),p(n("AK29"),"center")],
            [p(f"Δk = {n('AE31',1)} mm", "center"), "", "",
             p(n("AK30"), "center")],

            [p(f"v' = {n('AE32')} L", "center"), "", "",
             p(n("AK31"), "center")],

            [p(f"t2 awal = {n('AE33',1)} mm", "cbold"), "", "",
             p("Σ " + n("AM33") + " L", "cbold")],
        ]
        total_baris = max(len(kiri), len(kanan))
        for i in range(total_baris):
            rows.append(
                (kiri[i] if i < len(kiri) else [""]*7) +
                (kanan[i] if i < len(kanan) else [""]*4)
            )

        # Area kosong setelah rata-rata digabung agar tidak terlihat sebagai
        # baris penakaran tambahan. Kolom kepekaan tetap lengkap.
        out.append(t(rows, widths, grid=True, pad=1.9, extra=[
            ("SPAN",(0,0),(-1,0)), ("SPAN",(0,1),(0,2)),
            ("SPAN",(1,1),(3,1)), ("SPAN",(4,1),(6,1)), ("SPAN",(7,1),(9,1)),("SPAN", (7,6), (9,6)),("SPAN", (7,7), (9,7)),("SPAN", (7,8), (9,8)),
            ("LINEBELOW",(0,2),(-1,2),0.7,colors.black),
            ("BACKGROUND",(0,0),(-1,2),colors.HexColor("#F5F5F5")),
        ]))
        out.append(sp(4))

        # Koreksi volume seperti tabel Excel, dengan nilai pada presisi cetak.
        koreksi = [
            ("Volume yang ditakar (V)", "", "AC35", None, "L"),
            ("Koreksi akibat perbedaan suhu air (CTL)", "ρts / ρtm", "AC36", 13, ""),
            ("Koreksi akibat perbedaan suhu bahan (CTS)", "1 + γs(ts-28) + γm(28-tm)", "AC37", 8, ""),
            ("Volume kompartemen sebenarnya pada 28 °C", "V × CTL × CTS", "AC38", 4, "L"),
            ("Volume seharusnya", "", "AC39", None, "L"),
            ("Koreksi", "", "AC40", 4, "L"),
            ("Ditambahkan koreksi ke dalam TUM", "", "AD41", 4, "L"),
            ("Selisih (ΔV)", "", "AD42", 4, "L"),
        ]
        out.append(t([[p(label),p(formula,"small"),p("=","center"),
                       p(n(sel,dig),"rbold" if sel in ("AC35","AC38","AC39","AD42") else "right"),
                       p(unit)] for label,formula,sel,dig,unit in koreksi],
                     [238, 160, 19, 117, BODY_W-534], pad=0.9))
        out.append(sp(3))
        out.append(p(f"Indeks penunjukan terletak pada salib ukur antara {n('V44',1)} mm dan {n('AC44',1)} mm."))
        out.append(sp(2))

        # Poin a–g: teks rumus bersumber dari sel hasil, bukan angka contoh.
        # Penyebut v' adalah AE32, bukan angka 30 yang tertulis manual di template.
        a = f"{n('Q47',1)} + ({n('U46',4)} / {n('U48')}) × ({n('X47',1)} - {n('AB47',1)})"
        b = f"({n('AE33',1)} + {n('AH28',1)}) - {n('AF47',1)}"
        cp = f"({n('AH27',1)} - {n('AH29',1)}) / {n('AE32')}"
        dp = f"ha = {n('S55',1)} mm; hk = {n('S56',1)} mm\n({n('S56',1)} - {n('S55',1)}) × (1 / {n('AC52')})"
        # Z62 adalah referensi formula ke Z60; apabila tersedia, gunakan sel Z62.
        ep = f"{n('R61')} + [({n('V60',1)} - {n('Z60',1)}) / ({n('V62',1)} - {n('Z62',1)})] × {n('AD61')}"
        kontrol = f"t2 awal + t1 awal = {n('R66',1)} mm\nt2 + t1 = {n('Z66',1)} mm"
        if c.get("AI66") is not None:
            kontrol += f"\nT manual = {n('AI66',1)} mm"
        sumber = snap["sumber_ruang_kosong"]
        # Data baru memakai AM33; riwayat yang masih AG61 dicetak sesuai
        # snapshot aslinya, bukan diubah diam-diam.
        ruang_label = "Volume ruang kosong" if sumber == "AM33" else "Volume ruang kosong (interpolasi)"
        ruang_rumus = "Total penakaran" if sumber == "AM33" else ep
        poin = [
            ("a.", "Letak indeks penunjukan dari bibir lubang TUM (t1)", a, n("AF47",1)+" mm"),
            ("b.", "Letak indeks penunjukan dari dasar TUM (t2)", b, n("R49",1)+" mm"),
            ("c.", "Kepekaan di sekitar indeks penunjukan", cp, n("AC52",3)+" mm/L"),
            ("d.", "Perubahan deformasi", dp, n("AD58",1)+" L\nBKD < "+n("AJ58",1)+" L"),
            ("e.", ruang_label, ruang_rumus, n(sumber,1)+" L\nMin. "+n("AN61",1)+" L"),
            ("f.", "Isi cairan yang tertinggal", "Hasil pengukuran", n("R64",1)+" L\nBKD < "+n("AB64",1)+" L"),
            ("g.", "Kontrol tinggi TUM (T)", kontrol, n("Z66",1)+" mm"),
        ]
        out.append(t([[p(no,"bold"),p(label),p(formula,"small"),p(result,"rbold")]
                      for no,label,formula,result in poin], [18, 194, 234, BODY_W-446],
                     pad=2.1,
                     extra=[("LINEBELOW",(0,i),(-1,i),0.25,colors.HexColor("#B0B0B0")) for i in range(len(poin)-1)]))
        out.append(sp(3))

        notes = (
            "Acuan tertulis pada Excel: International Recommendation OIML R 80, "
            "Road and rail tankers, edisi 1989 (E).\n"
            "Catatan Excel: perubahan volume 0,1% dari volume nominal tidak boleh kurang dari 2 mm. "
            "BKD kebenaran: tera ±0,1%; tera ulang ±0,2% dari volume nominal.\n"
            "AD41 = -AC40 dan hk = ha mengikuti rumus template; hasil nol bukan bukti pengukuran independen."
        )
        out.append(p(notes, "small"))
        return out


def _ukur(items):
    return sum(item.wrap(BODY_W, BODY_H)[1] for item in items)


def generate_cerapan_perhitungan_tum_pdf(data, filename):
    """Render PDF dari snapshot lokal yang konsisten, satu halaman per kompartemen."""
    nama_aktif = _periksa(data)
    target = Path(filename)
    target.parent.mkdir(parents=True, exist_ok=True)

    # Validasi layout sebelum menulis: ukuran diturunkan sedikit hanya bila
    # identitas panjang. Jangan memotong teks atau menghasilkan lembar kosong.
    halaman = []
    for nama in nama_aktif:
        snap = data["cerapan_perhitungan"][nama]
        for scale in (1.0, 0.96, 0.92, 0.88):
            items = _Layout(scale).komponen(data, nama, snap)
            height = _ukur(items)
            if height <= BODY_H - 12:
                halaman.append((nama, items))
                break
        else:
            raise ValueError(f"Kompartemen {nama}: identitas terlalu panjang untuk satu lembar. "
                             "Periksa pengisian sebelum membuat PDF.")

    # Atomic write: kegagalan tidak meninggalkan file PDF setengah jadi.
    with NamedTemporaryFile(suffix=".pdf", prefix=".tum_", dir=target.parent, delete=False) as temp:
        temp_path = Path(temp.name)
    try:
        pdf = canvas.Canvas(str(temp_path), pagesize=letter, pageCompression=1)
        pdf.setTitle("Cerapan Perhitungan Tangki Ukur Mobil")
        pdf.setAuthor("Bidang Kemetrologian - Kabupaten Tangerang")
        for i, (nama, items) in enumerate(halaman, 1):
            y = PAGE_H - MARGIN_TOP
            for item in items:
                _, height = item.wrap(BODY_W, BODY_H)
                y -= height
                item.drawOn(pdf, MARGIN_X, y)
            pdf.setFont("Helvetica", 7.5)
            pdf.drawString(MARGIN_X, MARGIN_BOTTOM, f"Kompartemen {nama}")
            pdf.drawRightString(PAGE_W-MARGIN_X, MARGIN_BOTTOM, f"{i} / {len(halaman)}")
            pdf.showPage()
        pdf.save()
        temp_path.replace(target)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return str(target)
