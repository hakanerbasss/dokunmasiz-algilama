#!/usr/bin/env python3
"""İŞKUR "Kurum Dışı Kamu İşçi Alımı İlanları" sayfasını (il il) tarar.

Bu kaynak ayar.json'daki genel "kaynaklar" listesinden FARKLI çalışır: ilan metni HTML'de
değil, PDF eklerinde (EK-1 formu) geliyor ve çoğu PDF taranmış görüntü — bu yüzden her yeni
PDF indirilip OCR (tesseract, tur dil paketi) ile okunuyor. Çalıştırma başına en çok
PDF_SINIRI yeni PDF işlenir; kalanlar bir sonraki çalıştırmada (3 saatte bir) işlenir.

Devlet'in EK-1 "Kurum Dışı Kamu İşçi Alımı İlan Formu" şablonu sabit alanlı: Meslek Adı,
Açık İş Sayısı, Niteliği, Deneyim Süresi, Başvuru Tarihleri, Müracaat Koşulları. Bir PDF
birden çok sayfa/pozisyon içerebilir (her sayfa ayrı bir meslek).
"""
import datetime as dt
import html
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ANA_SAYFA = "https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
PDF_SINIRI = 20           # çalıştırma başına en çok işlenecek yeni PDF sayısı
OCR_SAYFA_SINIRI = 12     # bir PDF'ten en çok kaç sayfa okunur
METIN_ESIGI = 80          # pdftotext çıktısı bundan kısaysa taranmış kabul edilip OCR'a düşülür

SATIR_RX = re.compile(
    r'<tr class="clickable-row"[^>]*data-file-url="(?P<url>[^"]+)"[^>]*>.*?'
    r'<span>(?P<tarih>\d{2}\.\d{2}\.\d{4})[^<]*</span>.*?'
    r'<td>(?P<kurum>[^<]+)</td>', re.S)

ALAN_RX = {
    "meslek": re.compile(r"Meslek Ad[ıi]\s*:\s*([^\n]+)", re.I),
    "kisi": re.compile(r"Aç[ıi]k\s*[İIi]ş\s*Say[ıi]s[ıi]\s*:\s*([0-9]+)", re.I),
    "deneyim": re.compile(r"Deneyim\s*S[üu]resi\s*:\s*([^\n]+)", re.I),
    "nitelik": re.compile(r"Niteli[ğg]i\s*\([^)]*\)\s*:\s*([^\n]+)", re.I),
    "basvuru_tarih": re.compile(r"Ba[şs]vuru\s*Tarihleri\s*:\s*([^\n]+)", re.I),
}
KOSUL_RX = re.compile(r"M[ÜU]RACAAT\s*KO[ŞS]ULLARI[^\n]*\n(.*?)(?:BA[ŞS]VURU\s*[İIi]Ç[İIi]N|$)", re.S | re.I)
# bazı EK-1 taramalarında "MÜRACAAT KOŞULLARI" başlığı OCR'da hiç çıkmıyor; o durumda şartlar
# metni doğrudan "Çalışma Saatleri:" satırından sonra, başvuru adresinden önce geliyor
KOSUL_YEDEK_RX = re.compile(
    r"Çal[ıi][şs]ma\s*Saatleri\s*:[^\n]*\n(.*?)(?:BA[ŞS]VURU\s*[İIi]Ç[İIi]N|Ba[şs]vurular?\s+yukar[ıi]da|$)",
    re.S | re.I)


def _ascii_guvenli(url):
    """urllib yalnızca ASCII URL kabul eder; href'ler Türkçe karakter içerebilir (ör. İSPER dosya adları)."""
    parcalar = urllib.parse.urlsplit(url)
    yol = urllib.parse.quote(urllib.parse.unquote(parcalar.path), safe="/%")
    return urllib.parse.urlunsplit((parcalar.scheme, parcalar.netloc, yol, parcalar.query, parcalar.fragment))


def indir_ref(url, referer, zaman_asimi=25):
    istek = urllib.request.Request(_ascii_guvenli(url), headers={"User-Agent": UA, "Referer": referer,
                                                                 "Accept-Language": "tr-TR,tr;q=0.9"})
    with urllib.request.urlopen(istek, timeout=zaman_asimi) as r:
        return r.read(8_000_000)


def il_sayfasi_oku(il):
    """-> [{"url":..., "son_tarih": "YYYY-MM-DD", "kurum": ...}, ...] (bu ildeki tüm satırlar)."""
    url = ANA_SAYFA + "?il=" + urllib.parse.quote(il)
    veri = indir_ref(url, ANA_SAYFA).decode("utf-8", "replace")
    sonuc = []
    for m in SATIR_RX.finditer(veri):
        gun, ay, yil = m.group("tarih").split(".")
        sonuc.append({
            "url": urllib.parse.urljoin(ANA_SAYFA, html.unescape(m.group("url"))),
            "son_tarih": f"{yil}-{ay}-{gun}",
            "kurum": html.unescape(m.group("kurum")).strip(),
            "il": il,
        })
    return sonuc


def pdf_metni(yol):
    """Önce gömülü metni dener (hızlı); yetersizse sayfa sayfa OCR'a düşer. -> [sayfa_metni, ...]"""
    try:
        cikti = subprocess.run(["pdftotext", "-layout", str(yol), "-"], capture_output=True,
                               timeout=30, check=True).stdout.decode("utf-8", "replace")
    except Exception:
        cikti = ""
    sayfalar = cikti.split("\f") if cikti else []
    if sum(len(s.strip()) for s in sayfalar) >= METIN_ESIGI:
        return [s for s in sayfalar if s.strip()]
    # taranmış görüntü: OCR
    with tempfile.TemporaryDirectory() as gecici:
        taban = Path(gecici) / "s"
        try:
            subprocess.run(["pdftoppm", "-png", "-r", "200", str(yol), str(taban), "-l", str(OCR_SAYFA_SINIRI)],
                          capture_output=True, timeout=90, check=True)
        except Exception:
            return []
        sonuc = []
        for png in sorted(Path(gecici).glob("s-*.png")):
            try:
                metin = subprocess.run(["tesseract", str(png), "-", "-l", "tur"], capture_output=True,
                                       timeout=40, check=True).stdout.decode("utf-8", "replace")
            except Exception:
                metin = ""
            if metin.strip():
                sonuc.append(metin)
        return sonuc


_KUYRUK_RX = re.compile(r"\s*Aç[ıi]k\s*[İIi]ş\s*Say[ıi]s[ıi].*$", re.I | re.S)
_BASLIK_METNI = {"EK-1", "KURUM DIŞI KAMU İŞÇİ ALIMI İLAN FORMU", "KURUM BİLGİLERİ",
                 "TALEP/BAŞVURU BİLGİLERİ", "TALEP/BAŞVURU BİLGİLERi"}


def alanlari_cikar(sayfa_metni):
    d = {k: (rx.search(sayfa_metni).group(1).strip() if rx.search(sayfa_metni) else None)
         for k, rx in ALAN_RX.items()}
    km = KOSUL_RX.search(sayfa_metni) or KOSUL_YEDEK_RX.search(sayfa_metni)
    d["kosullar"] = re.sub(r"\s+", " ", km.group(1)).strip()[:500] if km else ""
    if not d["meslek"]:
        # bazı formlarda "Meslek Adı:" etiketi OCR'da düşüyor; sabit şablon başlıklarını atlayıp
        # ilk büyük-harf satırını dene
        ilk = sayfa_metni.strip().splitlines()[:8]
        aday = next((s.strip() for s in ilk if s.isupper() and 3 < len(s.strip()) < 60
                     and s.strip() not in _BASLIK_METNI), None)
        d["meslek"] = aday
    if d["meslek"]:
        # OCR'da "Meslek Adı:X Açık İş Sayısı:N" aynı satıra düşebiliyor; kuyruğu temizle
        d["meslek"] = _KUYRUK_RX.sub("", d["meslek"]).strip(" -:")
    return d


# ---------------------------------------------------------------- uygunluk değerlendirmesi
def uygunluk_degerlendir(alanlar, profil):
    """-> (etiket, not) etiket: 'yuksek' | 'orta' | 'dusuk'. Sezgisel; kesin değildir."""
    metin = ((alanlar.get("meslek") or "") + " " + (alanlar.get("kosullar") or "")).lower()

    def icerir(*kelimeler):
        return any(k in metin for k in kelimeler)

    if profil.get("cinsiyet") == "erkek" and icerir("bayan personel", "kadın personel", "kadın adaylar"):
        return "dusuk", "Kadın personel şartı var"
    # ehliyet sınıfı şartı
    sahip = {s.upper() for s in profil.get("ehliyet_siniflari", [])}
    istenen = set(re.findall(r"\b([A-E]2?)\s*s[ıi]n[ıi]f", metin))
    if istenen and not (istenen & sahip):
        return "dusuk", f"{', '.join(sorted(istenen))} sınıfı ehliyet isteniyor, sizde yok"

    # mühendislik / lisans alan eşleşmesi -> en güçlü aday
    if icerir("mühendisliği", "mühendislik alanlarından", "mühendislik bölüm"):
        alan_eslesti = any(a in metin for a in profil.get("lisans_anahtarlari", []))
        if alan_eslesti or "vb. mühendislik" in metin or "ilgili mühendislik" in metin:
            return "yuksek", "Mühendislik mezuniyeti aranıyor, lisansınızla örtüşebilir"
        return "dusuk", "Belirli bir mühendislik dalı isteniyor, alanınız farklı olabilir"

    if icerir("yazılım mühendisliği", "bilgisayar mühendisliği", "bilgisayar programcılığı", "bilişim sistemleri"):
        if any(a in profil.get("lisans_anahtarlari", []) for a in ("yazılım", "bilgisayar", "yapay zeka")):
            return "yuksek", "Yazılım/bilgisayar alanı — yazılım becerileriniz uyabilir"

    # açıkça uygun olmayan meslek dalları (profilin dışında bir branş istiyor)
    if icerir("veteriner hekim", "diş hekim", "hemşire", "ebe", "eczac", "fizyoterapist", "mimar",
              "ziraat mühendis", "orman mühendis", "peyzaj mimar", "öğretmenliği", "güzel sanatlar",
              "konservatuvar", "çocuk gelişimi", "aşçı", "garson", "kasap"):
        return "dusuk", "Farklı bir meslek/branş isteniyor"

    # genel işçi/hizmet tipi: eğitim barı düşükse ve istenmeyen bir şart yoksa "orta" (başvurulabilir)
    if icerir("ilkokul", "ilköğretim", "ortaokul", "ortaöğretim", "en az lise", "okur yazar"):
        return "orta", "Genel işçi/hizmet pozisyonu, eğitim şartını karşılıyorsunuz"

    return "orta", "Şartlar PDF'te — elle kontrol edin"


# ---------------------------------------------------------------- dışa açılan ana fonksiyon
def topla(ayar, gorulen_urls, simdi_iso, ilerleme_yaz=print):
    """gorulen_urls: {data_file_url: ilk_görülme_iso} — bu çalıştırmada güncellenir (yerinde).
    -> (yeni_ilanlar, il_hatalari) yeni_ilanlar: bildirime hazır sözlük listesi."""
    iller = list(dict.fromkeys((ayar.get("tercih_iller") or []) + (ayar.get("yakin_iller") or [])))
    profil = ayar.get("iskur_profil", {})
    bugun = dt.date.today()

    satirlar, il_hatalari = [], []
    for il in iller:
        try:
            satirlar.extend(il_sayfasi_oku(il))
        except Exception as e:  # noqa: BLE001 - bir ilin hatası diğerlerini durdurmasın
            il_hatalari.append(il)
            ilerleme_yaz(f"   iskur kaynak hatası ({il}): {str(e)[:150]}")

    yeni_satirlar = [s for s in satirlar if s["url"] not in gorulen_urls]
    islenen, yeni_ilanlar = 0, []
    for s in yeni_satirlar:
        if islenen >= PDF_SINIRI:
            break  # kalanlar bir sonraki çalıştırmada işlenir (gorulen_urls'e eklenmedi)
        if s["son_tarih"] < bugun.isoformat():
            gorulen_urls[s["url"]] = simdi_iso  # süresi geçmiş: işleme ama bir daha denemeye de gerek yok
            continue
        try:
            veri = indir_ref(s["url"], ANA_SAYFA, zaman_asimi=30)
        except Exception as e:  # noqa: BLE001
            ilerleme_yaz(f"   iskur PDF indirilemedi: {str(e)[:120]}")
            continue
        islenen += 1
        gorulen_urls[s["url"]] = simdi_iso
        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(veri)
            f.flush()
            sayfalar = pdf_metni(f.name)
        for sayfa_metni in sayfalar:
            alanlar = alanlari_cikar(sayfa_metni)
            if not alanlar.get("meslek"):
                continue
            etiket, not_ = uygunluk_degerlendir(alanlar, profil)
            yeni_ilanlar.append({
                "kurum": s["kurum"], "il": s["il"], "son_tarih": s["son_tarih"], "pdf_url": s["url"],
                "meslek": alanlar["meslek"], "kisi": alanlar.get("kisi"), "deneyim": alanlar.get("deneyim"),
                "basvuru_tarih": alanlar.get("basvuru_tarih"), "kosullar": alanlar.get("kosullar"),
                "uygunluk": etiket, "uygunluk_not": not_,
            })
        ilerleme_yaz(f"   iskur + {s['kurum'][:40]:40} ({len(sayfalar)} sayfa)")
    return yeni_ilanlar, il_hatalari


ETIKET_EMOJI = {"yuksek": "🔥", "orta": "⚙️", "dusuk": "🔻"}


def ilan_bildirim_metni(i):
    kisi = f" ({i['kisi']} kişi)" if i.get("kisi") else ""
    baslik = f"{ETIKET_EMOJI.get(i['uygunluk'], '•')} İŞKUR: {i['meslek']}{kisi}"
    satirlar = [f"{i['kurum']} — {i['il']}", f"Son başvuru: {i['son_tarih']}"]
    if i.get("deneyim"):
        satirlar.append(f"Deneyim: {i['deneyim']}")
    satirlar.append(f"Uygunluk: {i['uygunluk_not']}")
    if i.get("kosullar"):
        satirlar.append(i["kosullar"][:300])
    return baslik, "\n".join(satirlar)
