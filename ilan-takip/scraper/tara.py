#!/usr/bin/env python3
"""Kaynakları gezer, uygun ilanları data/ilanlar.json'a yazar, yenileri ntfy ile bildirir.

Ortam değişkenleri (hepsi isteğe bağlı):
  NTFY_TOPIC   bildirim konusu (GitHub Secret). Yoksa bildirim gönderilmez.
  NTFY_TOPIC_ORTA  ortaöğretim (lise) KPSS ilanları için ayrı konu; yoksa NTFY_TOPIC kullanılır.
  PROFIL_JSON  {"dogum_yili":1988,"puanlar":{"P1":..,"P2":..,"P3":..}} (GitHub Secret).
               Varsa puanı/yaşı tutmayan ilanlar için bildirim gönderilmez.
  VERI_DIZINI  data/ yerine başka bir klasöre yaz (yerel deneme).
Bayraklar: --kuru (yazma/bildirim yok, sadece yazdır), --sifirla (görülenleri unut).
"""
import copy
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

import analiz
import iskur_kurumdisi

KLASOR = Path(__file__).resolve().parent
VERI = Path(os.environ.get("VERI_DIZINI") or KLASOR.parent / "data")
UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
NS_ICERIK = "{http://purl.org/rss/1.0/modules/content/}encoded"
ILAN_SINIRI = 1200         # data/ilanlar.json'da tutulacak en çok ilan
ESKI_GUN = 60              # biyomedikal/mühendis/herhangi lisans dışındaki ilanlar bu süreden sonra listeden düşer
GORULEN_GUN = 500          # görülen kimliklerin saklanma süresi
BILDIRIM_GUN = 30          # bundan eski ilanlar için bildirim gönderme
KEEPALIVE_GUN = 10         # değişiklik olmasa da bu sürede bir kayıt yaz (Actions'ı canlı tutar)
DETAY_SINIRI = 12          # çalıştırma başına en çok kaç ilan sayfası açılsın
KK_API = "https://api.kariyerkapisi.gov.tr/api"
KK_ILAN = re.compile(r"^https://kariyerkapisi\.gov\.tr/IlanDetay\?i=([0-9a-fA-F-]{36})$")
KK_DURUM_AD = "Kariyer Kapısı ilan ayrıntıları (API)"
KK_TEKRAR_GUN = 21         # ayrıntısı alınamayan resmî ilanlar için yeniden deneme süresi
VARSAYILAN_BILDIRIM = ("guclu", "olasi", "lisans")
YAZMA_ARALIGI_SAAT = 6     # önemsiz değişiklikler (belediye/toplu alım) için veri dosyası en sık bu aralıkla yazılır
METIN_ESIGI = 200          # bundan kısa metin "okunamadı" sayılır (Google Haberler yalnızca başlık verir)


# ---------------------------------------------------------------- ağ ve ayrıştırma
def indir(url, zaman_asimi=25, tekrar=2):
    son = None
    for _ in range(tekrar + 1):
        try:
            istek = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip, identity",
                                                         "Accept-Language": "tr-TR,tr;q=0.9"})
            with urllib.request.urlopen(istek, timeout=zaman_asimi) as r:
                veri = r.read(6_000_000)
                if r.headers.get("Content-Encoding") == "gzip":
                    veri = gzip.decompress(veri)
                return veri, r.headers.get("Content-Type", ""), r.headers.get_content_charset() or "utf-8"
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            son = e
    raise RuntimeError(f"{url}: {son}")


class _Sayfa(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parcalar, self.baglar, self._atla, self._a = [], [], 0, None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._atla += 1
        elif tag == "a":
            self._a = {"href": dict(attrs).get("href"), "metin": []}
        elif tag in ("p", "br", "li", "tr", "div", "h1", "h2", "h3", "h4", "table"):
            self.parcalar.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self._atla = max(0, self._atla - 1)
        elif tag == "a" and self._a is not None:
            self.baglar.append((self._a["href"], " ".join("".join(self._a["metin"]).split())))
            self._a = None
        elif tag in ("td", "th"):
            self.parcalar.append(" ")

    def handle_data(self, d):
        if self._atla:
            return
        self.parcalar.append(d)
        if self._a is not None:
            self._a["metin"].append(d)


def html_coz(html):
    p = _Sayfa()
    try:
        p.feed(html)
    except Exception:  # bozuk HTML'de eldekiyle devam et
        pass
    metin = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.parcalar))
    return re.sub(r"\n\s*\n+", "\n", metin).strip(), p.baglar


def kisa_id(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]


def tarih_iso(s):
    try:
        return parsedate_to_datetime(s).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def rss_oku(veri, ad, gnews=False):
    kok = ET.fromstring(veri)
    ogeler = []
    for it in kok.iter("item"):
        baslik = (it.findtext("title") or "").strip()
        url = (it.findtext("link") or "").strip()
        if not baslik or not url:
            continue
        govde = ""
        icerik = it.findtext(NS_ICERIK)
        if icerik:
            govde = html_coz(icerik)[0]
        ogeler.append({
            "id": (it.findtext("guid") or url).strip() if gnews else kisa_id(url),
            "baslik": analiz.temiz_baslik(baslik) if gnews else baslik,
            "url": url, "govde": govde, "kaynak": ad, "kategori": (it.findtext("category") or "").strip(),
            "tarih": tarih_iso(it.findtext("pubDate")),
        })
    return ogeler


def sayfa_oku(html, taban, ad, filtre, resmi=False):
    _, baglar = html_coz(html)
    rx = re.compile(filtre) if filtre else None
    gorulen, ogeler = set(), []
    for href, metin in baglar:
        if not href or len(metin) < 15 or href.startswith(("#", "javascript:", "mailto:")):
            continue
        if rx and not rx.search(analiz.fold(metin)):
            continue
        url = urllib.parse.urljoin(taban, href)
        if url in gorulen:
            continue
        gorulen.add(url)
        ogeler.append({"id": kisa_id(url), "baslik": metin, "url": url, "govde": "", "kaynak": ad, "tarih": None,
                       "resmi": resmi})
    return ogeler


def gnews_url(sorgu):
    q = urllib.parse.quote_plus(sorgu + " when:30d")
    return f"https://news.google.com/rss/search?q={q}&hl=tr&gl=TR&ceid=TR:tr"


def kaynak_getir(k):
    """-> (kaynak_durumu, ogeler). Hata bir kaynağı düşürür, çalıştırmayı değil."""
    try:
        veri, _, kodlama = indir(k["url"])
        if k["tur"] == "rss":
            ogeler = rss_oku(veri, k["ad"], gnews=k.get("gnews", False))
        else:
            ogeler = sayfa_oku(veri.decode(kodlama, "replace"), k["url"], k["ad"], k.get("filtre"), k.get("resmi", False))
        return {"ad": k["ad"], "tamam": True, "hata": ""}, ogeler
    except Exception as e:  # noqa: BLE001 - tek kaynağın hatası diğerlerini durdurmamalı
        print(f"   kaynak hatası ({k['ad']}): {str(e)[:200]}")
        return {"ad": k["ad"], "tamam": False, "hata": "erişilemedi"}, []


def govde_getir(url):
    try:
        veri, tur, kodlama = indir(url, zaman_asimi=20, tekrar=1)
        if "html" not in tur.lower():
            return ""
        return analiz.govde_temizle(html_coz(veri.decode(kodlama, "replace"))[0])[:analiz.GOVDE_SINIRI]
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- Kariyer Kapısı (resmî ilan platformu)
# RSS yalnızca başlık verir (ilanın metni görsel/JS ile gelir). Sitenin kendi herkese açık API'si
# (ilan sayfasındaki script'in çağırdığı uç nokta) pozisyon listesini, ilan metnini ve kontenjanı verir.
def kk_guid(url):
    m = KK_ILAN.match(url or "")
    return m.group(1) if m else None


def api_post(url, nesne, zaman_asimi=15):
    istek = urllib.request.Request(
        url, data=json.dumps(nesne).encode("utf-8"), method="POST",
        headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json",
                 "Origin": "https://kariyerkapisi.gov.tr", "Referer": "https://kariyerkapisi.gov.tr/"})
    with urllib.request.urlopen(istek, timeout=zaman_asimi) as r:
        if r.status == 204:
            return None
        return json.loads(r.read(3_000_000).decode("utf-8", "replace"))


def bbcode_temizle(s):
    return re.sub(r"\[/?[A-Za-z*]+(?:=[^\]]*)?\]", " ", s or "")


def kk_govde(guid):
    """Bir resmî ilanın pozisyonlarını düz metne çevirir. Önce kısa kadro listesi, sonra ayrıntılar
    (çözümleme metnin başını okuduğu için "Mühendis (Biyomedikal)" gibi satırlar kesilmez)."""
    veri = api_post(f"{KK_API}/altilan/GetAltIlanInfoByIlanIdPublic", {"ilanGuid": guid})
    if not veri:
        return ""
    liste, ayrinti = [], []
    for a in veri:
        kont = ", ".join(f"{k.get('il')} ({k.get('kontenjan')})" for k in a.get("kontenjanList") or [])
        liste.append(f"{a.get('unvan') or ''} - {a.get('ilanBaslik') or ''}" + (f" [{kont}]" if kont else ""))
        ayrinti.append(f"{a.get('unvan') or ''} - {a.get('ilanBaslik') or ''}\n{bbcode_temizle(a.get('ilanMetni'))}")
    return ("Pozisyonlar:\n" + "\n".join(liste) + "\n\n" + "\n\n".join(ayrinti))[:analiz.GOVDE_SINIRI]


class KkApi:
    """İki ardışık hatada o çalıştırma için denemeyi bırakır (API engelliyse dakikalarca beklemeyelim).

    Bu API GitHub Actions'tan zaman aşımına uğruyor (site yurt dışı sunuculara kapalı görünüyor), bu yüzden
    ayar.json'da "kk_api": true yapılmadıkça hiç çağrılmaz. Türkiye'den çalışan bir ortamda (ör. Termux) açılabilir."""

    def __init__(self, etkin=False):
        self.etkin = etkin
        self.deneme = self.basari = self.ardisik = 0

    def getir(self, guid):
        """-> metin (başarı; ayrıntı yoksa boş) ya da None (kapalı / erişilemedi)."""
        if not self.etkin or self.ardisik >= 2:
            return None
        self.deneme += 1
        try:
            metin = kk_govde(guid)
        except Exception as e:  # noqa: BLE001
            self.ardisik += 1
            print(f"   KK ayrıntı hatası: {str(e)[:120]}")
            return None
        self.basari += 1
        self.ardisik = 0
        time.sleep(0.3)          # siteye nazik davran
        return metin


# ---------------------------------------------------------------- bildirim
def ntfy_gonder(konu, baslik, mesaj, tikla=None, oncelik=3, etiketler=()):
    govde = {"topic": konu, "title": baslik[:200], "message": mesaj[:900], "priority": oncelik, "tags": list(etiketler)}
    if tikla:
        govde["click"] = tikla
    istek = urllib.request.Request("https://ntfy.sh/", data=json.dumps(govde).encode("utf-8"),
                                   headers={"Content-Type": "application/json", "User-Agent": "ilan-takip"})
    with urllib.request.urlopen(istek, timeout=20) as r:
        r.read()


def ozet(ilan, ayar):
    g = ilan["gercekler"]
    parcalar = []
    if g["iller"]:
        isaret = lambda il: "★" + il if il in ayar["tercih_iller"] else il  # noqa: E731
        parcalar.append("📍 " + ", ".join(isaret(i) for i in g["iller"][:5]))
    if g.get("kpss_durum") == "yok":
        parcalar.append("KPSS'siz")
    for tur, mn in g["puan_turleri"].items():
        parcalar.append(f"KPSS{tur}" + (f" ≥ {mn:g}" if mn else ""))
    if not g["puan_turleri"] and g.get("genel_puanlar"):
        parcalar.append(f"KPSS taban ≥ {min(g['genel_puanlar'])}")
    if g.get("yas_riski") and not g["yas_siniri"]:
        parcalar.append("yaş/fiziki şart olabilir")
    if g["yas_siniri"]:
        parcalar.append(f"yaş < {g['yas_siniri']}")
    return " · ".join(parcalar)


EMOJI = {"guclu": "🔥", "olasi": "⚙️", "lisans": "📄", "toplu": "🏛️", "belediye": "🏛️", "profil": "🏛️", "orta": "🏫"}


def bildirim_basligi(i):
    kd = i["gercekler"].get("kpss_durum")
    if i["seviye"] == "guclu":
        return "🔥 Biyomedikal ilanı" + (" (KPSS'siz)" if kd == "yok" else " (KPSS'li)" if kd in ("var", "karma") else "")
    if i["seviye"] == "lisans":
        return "📄 Herhangi lisans · KPSS'li alım"
    if i["seviye"] in ("toplu", "belediye", "profil"):
        return "🏛️ İzlediğin kurumda ilan"
    return "⚙️ Mühendis ilanı"


def bildir(konu, yeniler, ayar, sayfa_url, ilk):
    if not yeniler:
        return
    if ilk or len(yeniler) > 5:
        satirlar = [EMOJI.get(i["seviye"], "•") + " " + i["baslik"][:90] for i in yeniler[:8]]
        baslik = f"Takip başladı: {len(yeniler)} uygun ilan" if ilk else f"{len(yeniler)} yeni uygun ilan"
        ntfy_gonder(konu, baslik, "\n".join(satirlar) + f"\n\nTümü: {sayfa_url}", tikla=sayfa_url, oncelik=3, etiketler=["briefcase"])
        return
    for i in yeniler:
        oncelik, etiket = {"guclu": (4, "dart"), "olasi": (3, "gear"), "lisans": (2, "page_facing_up"),
                           "toplu": (3, "classical_building"), "belediye": (3, "classical_building"),
                           "profil": (3, "classical_building")}.get(i["seviye"], (3, "gear"))
        uyari = "\n⚠ İlan metni okunamadı; bölüm ve puan şartını ilanda kontrol et." if i.get("metin_yok") else ""
        ntfy_gonder(konu, bildirim_basligi(i), f"{i['baslik']}\n{ozet(i, ayar)}{uyari}".strip(), tikla=i["url"],
                    oncelik=oncelik)             # başlıkta zaten emoji var; etiket eklenirse çift görünür


def orta_bildirilebilir(ilan, simdi, iller=None):
    """Ortaöğretim KPSS ilanı mı (kişisel puan/yaş aranmaz: profil anonimdir), profilin illerinden mi ve yeterince yeni mi?"""
    if not analiz.orta_kpss_mi(ilan) or not analiz.orta_il_uygun(ilan, iller):
        return False
    if ilan["tarih"]:
        yas = simdi - dt.datetime.strptime(ilan["tarih"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if yas.days > BILDIRIM_GUN:
            return False
    return True


def orta_olaylari(ilanlar, yeni_idler=None, simdi=None, iller=None):
    """Bildirilecek ortaöğretim KPSS olayları (yeniden eskiye): her olaydan tek ilan.

    yeni_idler verilirse yalnızca bu çalıştırmada gelenler; ama aynı olayın daha önce kaydedilmiş (zaten bildirilmiş/özetlenmiş)
    bir haberi varsa olay yeni sayılmaz. Verilmezse (açılış özeti) bildirilebilir tüm açık ilanlar olay başına bir kez."""
    eski_olaylar = {i["olay"] for i in ilanlar if i.get("olay") and yeni_idler is not None and i["id"] not in yeni_idler
                    and i.get("orta_kpss")}
    secilen, gorulen = [], set()
    for i in ilanlar:
        if (yeni_idler is not None and i["id"] not in yeni_idler) or not orta_bildirilebilir(i, simdi or simdi_al(), iller):
            continue
        olay = i.get("olay") or i["id"]
        if olay in eski_olaylar or olay in gorulen:
            continue
        gorulen.add(olay)
        secilen.append(i)
    return secilen


def iskur_calistir(ayar, durum, bugun, simdi_s, konu, kuru):
    """İŞKUR kurum dışı kamu işçi alımı taramasını çalıştırır ve bildirir.

    ayar.json'da açıkça "iskur_kurumdisi_acik": true olmadıkça hiçbir ağ/OCR çağrısı yapmaz
    (testler ve bu ayarı henüz açmamış ortamlar etkilenmesin)."""
    if not ayar.get("iskur_kurumdisi_acik"):
        return
    iskur_ilk = "iskur_gorulen" not in durum
    iskur_gorulen = durum.setdefault("iskur_gorulen", {})
    try:
        iskur_yeni, il_hatalari = iskur_kurumdisi.topla(ayar, iskur_gorulen, simdi_s)
        if il_hatalari:
            print(f"   İŞKUR: {len(il_hatalari)} il okunamadı: {', '.join(il_hatalari)}")
        print(f"İŞKUR kurum dışı: {len(iskur_yeni)} yeni ilan")
    except Exception as e:  # noqa: BLE001 - bu kaynağın hatası ana akışı durdurmasın
        print(f"UYARI: İŞKUR kurum dışı taraması başarısız: {str(e)[:200]}")
        iskur_yeni = []
    if not kuru and iskur_yeni:
        onceki_iskur = oku_json(VERI / "iskur_ilanlari.json", [])
        bugun_s = bugun.isoformat()
        guncel = [i for i in onceki_iskur if i.get("son_tarih", "") >= bugun_s
                  and i["pdf_url"] not in {y["pdf_url"] for y in iskur_yeni}]
        yaz_json(VERI / "iskur_ilanlari.json", guncel + iskur_yeni)
    if not kuru:
        yaz_json(VERI / "durum.json", durum)      # iskur_gorulen'i hemen kaydet (OCR pahalı, tekrar işlenmesin)
    if konu and not kuru:
        try:
            bildir_iskur(konu, iskur_yeni, iskur_ilk)
        except Exception as e:  # noqa: BLE001
            print(f"UYARI: İŞKUR bildirimi gönderilemedi: {e}")


def bildir_iskur(konu, yeni_ilanlar, ilk):
    """İŞKUR 'Kurum Dışı Kamu İşçi Alımı' kaynağından gelen yeni ilanlar (CV uygunluğu etiketli)."""
    if not yeni_ilanlar:
        return
    if ilk or len(yeni_ilanlar) > 6:
        satirlar = [iskur_kurumdisi.ETIKET_EMOJI.get(i["uygunluk"], "•") +
                    f" {i['meslek']} — {i['kurum']} ({i['son_tarih']})" for i in yeni_ilanlar[:10]]
        baslik = (f"İŞKUR kurum dışı takibi başladı: {len(yeni_ilanlar)} ilan" if ilk
                  else f"İŞKUR: {len(yeni_ilanlar)} yeni kurum dışı ilan")
        ntfy_gonder(konu, baslik, "\n".join(satirlar), oncelik=3, etiketler=["office"])
        return
    oncelik = {"yuksek": 4, "orta": 3, "dusuk": 2}
    for i in yeni_ilanlar:
        baslik, mesaj = iskur_kurumdisi.ilan_bildirim_metni(i)
        ntfy_gonder(konu, baslik, mesaj, tikla=i["pdf_url"], oncelik=oncelik.get(i["uygunluk"], 3))


def bildir_orta(konu, ilanlar, ayar, sayfa_url, baslangic=False):
    if not ilanlar:
        return
    sayfa = sayfa_url + "?profil=orta" if sayfa_url else None
    if baslangic or len(ilanlar) > 5:
        satirlar = ["🏫 " + i["baslik"][:90] for i in ilanlar[:8]]
        baslik = (f"Ortaöğretim KPSS takibi başladı: {len(ilanlar)} açık ilan" if baslangic
                  else f"{len(ilanlar)} yeni ortaöğretim KPSS ilanı")
        ntfy_gonder(konu, baslik, "\n".join(satirlar) + (f"\n\nTümü: {sayfa}" if sayfa else ""), tikla=sayfa, oncelik=3)
        return
    for i in ilanlar:
        ntfy_gonder(konu, "🏫 Ortaöğretim KPSS ilanı", f"{i['baslik']}\n{ozet(i, ayar)}".strip(), tikla=i["url"], oncelik=3)


# ---------------------------------------------------------------- ana akış
def oku_json(yol, varsayilan):
    try:
        return json.loads(Path(yol).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return varsayilan


def yaz_json(yol, veri):
    Path(yol).parent.mkdir(parents=True, exist_ok=True)
    Path(yol).write_text(json.dumps(veri, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


def bildirilebilir(ilan, profil_elemesi, simdi, seviyeler=VARSAYILAN_BILDIRIM, profil_id="bio"):
    if profil_id in ilan.get("ilgisiz", []):
        return False        # başka bir mesleğin kadrosu (veteriner, güvenlik görevlisi...): bu profil için bildirilmez
    izlenen = ilan.get("izlenen") and ilan["seviye"] != "dusuk"     # izlenen kurumdan her ilan (düşük ihtimal hariç)
    if (ilan["seviye"] not in seviyeler and not izlenen) or ilan["elendi"] or profil_elemesi:
        return False
    if ilan["seviye"] == "olasi" and ilan["gercekler"].get("kpss_durum") == "yok":
        return False        # KPSS'siz genel mühendis ilanı: listede görünür, bildirim gelmez
    if ilan["seviye"] == "olasi" and ilan.get("metin_yok"):
        return False        # genel "mühendis" ilanı metni okunmadan bildirilmez: çoğu belirli bir bölüm ister (ör. İnşaat)
    if ilan["tarih"]:
        yas = simdi - dt.datetime.strptime(ilan["tarih"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if yas.days > BILDIRIM_GUN:
            return False
    return True


def hatirlatma_bul(ayar, bugun, gonderilen, profil_id=None):
    """Tarihli hatırlatmalardan şimdi gönderilmesi gerekenleri döndürür.

    Her hatırlatma için `gunler_once` (örn. [14, 3, 0]) günlerinden gelmiş olanların EN YAKINI tek bildirim olur;
    akış o gün çalışmamış olsa da kaçan eski eşikler için ayrıca bildirim gönderilmez.
    Hatırlatmada `profiller` listesi varsa yalnızca bildirimi alan profil (profil_id) o listedeyse gönderilir.
    -> [(işaretlenecek_anahtarlar, başlık, mesaj, bağlantı)]"""
    sonuc = []
    for h in ayar.get("hatirlatmalar", []):
        if profil_id and h.get("profiller") and profil_id not in h["profiller"]:
            continue
        bas = dt.date.fromisoformat(h["baslangic"])
        bit = dt.date.fromisoformat(h.get("bitis", h["baslangic"]))
        if bugun > bit:
            continue
        uygun = sorted(g for g in h.get("gunler_once", [0]) if bugun >= bas - dt.timedelta(days=g))
        if not uygun:
            continue
        anahtarlar = [f"{h['ad']}|{h['baslangic']}|{g}" for g in uygun]
        if anahtarlar[0] in gonderilen:
            continue
        kalan = (bas - bugun).days
        zaman = f"{kalan} gün kaldı" if kalan > 0 else "başladı"
        aralik = f"{bas:%d.%m.%Y}" + (f" – {bit:%d.%m.%Y}" if bit != bas else "")
        mesaj = f"{h['ad']}\n{aralik}" + (f"\n{h['not']}" if h.get("not") else "")
        sonuc.append((anahtarlar, f"📅 {h['ad']}: {zaman}", mesaj, h.get("baglanti")))
    return sonuc


def simdi_al():
    return dt.datetime.now(dt.timezone.utc)


def calistir(kuru=False, sifirla=False):
    ayar = oku_json(KLASOR / "ayar.json", {})
    simdi = simdi_al()
    bugun = simdi.date()
    simdi_s = simdi.strftime("%Y-%m-%dT%H:%M:%SZ")
    konu = (os.environ.get("NTFY_TOPIC") or "").strip()
    if konu and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", konu):
        print("UYARI: NTFY_TOPIC geçersiz (8-64 harf/rakam/-/_); bildirim kapalı.")
        konu = ""
    konu_orta = (os.environ.get("NTFY_TOPIC_ORTA") or "").strip()
    if konu_orta and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", konu_orta):
        print("UYARI: NTFY_TOPIC_ORTA geçersiz (8-64 harf/rakam/-/_); ana konu kullanılacak.")
        konu_orta = ""
    konu_orta = konu_orta or konu      # ayrı konu yoksa ana konuya gider (başlık 🏫 ile ayrılır)
    try:
        profil = json.loads(os.environ.get("PROFIL_JSON") or "null")
    except ValueError:
        print("UYARI: PROFIL_JSON okunamadı; puan/yaş filtresi bildirimde kapalı.")
        profil = None
    depo = os.environ.get("GITHUB_REPOSITORY", "")
    sayfa_url = (f"https://{depo.split('/')[0]}.github.io/{depo.split('/')[1]}/ilan-takip/" if "/" in depo else "")

    durum = oku_json(VERI / "durum.json", {})
    if sifirla:
        durum = {}
    ilk = "gorulen" not in durum
    gorulen = durum.setdefault("gorulen", {})

    bitis = dt.date.fromisoformat(ayar["bitis_tarihi"])
    if bugun > bitis:
        if konu and not durum.get("bitis_bildirildi") and not kuru:
            ntfy_gonder(konu, "Takip süresi doldu", f"{ayar['bitis_tarihi']} tarihinde 2 yıllık takip sona erdi. "
                        "Uzatmak için ilan-takip/scraper/ayar.json içindeki bitis_tarihi'ni ileri al.")
            durum["bitis_bildirildi"] = True
            yaz_json(VERI / "durum.json", durum)
        print("Takip süresi doldu.")
        return "bitti"

    # 1) kaynakları paralel getir
    kaynaklar = [{"ad": f"Google Haberler: {q}", "tur": "rss", "url": gnews_url(q), "gnews": True}
                 for q in ayar.get("google_haberler", [])] + ayar.get("kaynaklar", [])
    with ThreadPoolExecutor(max_workers=4) as havuz:
        sonuclar = list(havuz.map(kaynak_getir, kaynaklar))
    kaynak_durumlari = [d for d, _ in sonuclar]
    adaylar = [o for _, ogeler in sonuclar for o in ogeler]
    for d, ogeler in sonuclar:
        print(f"{'ok ' if d['tamam'] else 'HATA'} {len(ogeler):3d}  {d['ad']}")
    if not any(d["tamam"] for d in kaynak_durumlari):
        print("Hiçbir kaynağa ulaşılamadı; çalıştırma boş geçildi.")
        return "hata"

    # 1b) İŞKUR "Kurum Dışı Kamu İşçi Alımı" (il il, PDF+OCR; bildirim her uygunluk seviyesinde gönderilir)
    # ayar.json'da açıkça "iskur_kurumdisi_acik": true olmadıkça çalışmaz (varsayılan kapalı: testler ve
    # ayar dosyasını henüz güncellemeyen ortamlar gerçek ağ/OCR çağrısı yapmasın).
    iskur_calistir(ayar, durum, bugun, simdi_s, konu, kuru)

    # 2) çözümle
    onceki = oku_json(VERI / "ilanlar.json", {})
    ilanlar = [] if sifirla else copy.deepcopy(onceki.get("ilanlar", []))
    tazelendi = False
    for i in ilanlar:       # sonradan eklenen gerçekler (genel puan, yaş riski): metni okunamayan ilanlarda başlıktan hesaplanır
        if i.get("metin_yok") or i["kaynak"].startswith("Google Haberler"):
            yeni_g = analiz.gercekler(i["baslik"], analiz.fold(i["baslik"]))
            for k in ("genel_puanlar", "yas_riski", "iller"):
                if yeni_g[k] and i["gercekler"].get(k) != yeni_g[k]:
                    i["gercekler"][k] = yeni_g[k]
                    tazelendi = True
    for i in ilanlar:       # öğrenim düzeyi sonradan eklendi: kayıtlı ilanlar için başlıktan hesaplanır
        if "egitim" not in i["gercekler"]:
            i["gercekler"]["egitim"] = analiz.egitim_duzeyleri(analiz.fold(i["baslik"]))
            tazelendi = True
    for i in ilanlar:       # gizle listesi değişince eski kayıtların "ilgisiz" bilgisi de güncellenir
        if i["seviye"] in analiz.GIZLENEBILIR:
            yeni_il = analiz.ilgisiz_profiller(i["baslik"], ayar)
            if yeni_il != i.get("ilgisiz", []):
                if yeni_il:
                    i["ilgisiz"] = yeni_il
                else:
                    i.pop("ilgisiz", None)
                tazelendi = True
    for i in ilanlar:       # ortaöğretim KPSS bayrağı (sayfadaki "KPSS puanına göre" listesi ve bildirim); kurallar değişince güncellenir
        if analiz.orta_kpss_mi(i) != bool(i.get("orta_kpss")):
            if analiz.orta_kpss_mi(i):
                i["orta_kpss"] = True
            else:
                i.pop("orta_kpss", None)
            tazelendi = True
    for i in ilanlar:       # bu bayraktan önce kaydedilmiş ilanlar: Google Haberler ve Kariyer Kapısı yalnızca başlık verir
        if "metin_yok" not in i and (i["kaynak"].startswith("Google Haberler") or kk_guid(i["url"])):
            i["metin_yok"] = True
    seviyeler = tuple(ayar.get("bildirim_seviyeleri", VARSAYILAN_BILDIRIM))
    bildirim_profili = ayar.get("bildirim_profili", "bio")
    orta_iller = next((p.get("iller") for p in ayar.get("profiller", []) if p.get("egitim") == "ortaogretim"), None)
    # Sınıflama kuralları genişleyince (ayar.analiz_surumu): daha önce elenip kaydedilmemiş ilanlar yeniden değerlendirilir.
    # Kayıtlı ilanlar yinelenmez; yeniden değerlendirilenler bildirim göndermez.
    eski_gorulen = set()
    if not ilk and durum.get("analiz_surumu", 1) < ayar.get("analiz_surumu", 1):
        eski_gorulen = set(gorulen)
        saklanan = {i["id"] for i in ilanlar} | {"t:" + kisa_id(analiz.fold(i["baslik"])[:90]) for i in ilanlar}
        for k in [k for k in gorulen if k not in saklanan]:
            del gorulen[k]
        tazelendi = True
        print("Sınıflama sürümü değişti: görülmüş ama kaydedilmemiş ilanlar yeniden değerlendiriliyor.")
    tk_gorulen = {k for k in gorulen if k.startswith("t:")}
    yeniler, orta_yeniler, detay, kk = [], [], 0, KkApi(bool(ayar.get("kk_api", False)))

    def kaydet(o, govde, ayrinti, ilk_gorulme):
        d = analiz.degerlendir(o["baslik"], govde, ayar, profil, yil=bugun.year, resmi=o.get("resmi", False))
        if d is None:
            return None, None
        ilan = {"id": o["id"], "baslik": o["baslik"], "url": o["url"], "kaynak": o["kaynak"], "tarih": o["tarih"],
                "ilk_gorulme": ilk_gorulme, "seviye": d["seviye"], "nedenler": d["nedenler"],
                "gercekler": d["gercekler"], "elendi": d["elendi"]}
        if ayrinti is not None:
            ilan["ayrinti"] = ayrinti       # False: resmî ilanın ayrıntısı henüz alınamadı, yeniden denenecek
        if d["izlenen"]:
            ilan["izlenen"] = True
        if d["profiller"]:
            ilan["profiller"] = d["profiller"]      # bu ilan hangi profillerin bölüm/görev anahtarına uyuyor
        if d["ilgisiz"]:
            ilan["ilgisiz"] = d["ilgisiz"]          # hangi profiller için başka bir mesleğin kadrosu (gizlenir, bildirilmez)
        if len((govde or "").strip()) < METIN_ESIGI:
            ilan["metin_yok"] = True        # yalnızca başlıkla sınıflandı: bölüm/puan şartı bilinmiyor
        if analiz.orta_kpss_mi(ilan):
            ilan["orta_kpss"] = True        # ortaöğretim KPSS puanıyla alım (ortaöğretim profilinin listesi ve bildirimi)
        return ilan, d

    for o in adaylar:
        tk = "t:" + kisa_id(analiz.fold(o["baslik"])[:90])
        if o["id"] in gorulen or tk in tk_gorulen:
            continue
        tekrar = o["id"] in eski_gorulen or tk in eski_gorulen        # yeniden değerlendirme: yeni ilan sayılmaz
        gorulen[o["id"]] = gorulen[tk] = bugun.isoformat()
        tk_gorulen.add(tk)
        if (analiz.sinifla(o["baslik"], o["govde"], o.get("resmi", False), analiz.izlenen_mi(o["baslik"], ayar)) is None
                and analiz.sinifla_ek(o["baslik"], o["govde"], ayar) is None):
            continue
        govde, ayrinti = o["govde"], None
        guid = kk_guid(o["url"])
        if guid:
            metin = kk.getir(guid)
            ayrinti = (metin is not None) if kk.etkin else None
            govde = (metin or "") + "\n" + o.get("kategori", "")
        elif not govde and "news.google.com" not in o["url"] and detay < DETAY_SINIRI:
            govde, detay = govde_getir(o["url"]), detay + 1
        ilan, d = kaydet(o, govde, ayrinti, (o["tarih"] or simdi_s) if tekrar else simdi_s)
        if ilan is None:
            continue
        if guid and ayrinti is None:
            ilan["nedenler"] = ["Resmî Kariyer Kapısı ilanı: kadro listesi ve şartlar ilan sayfasında (otomatik okunamıyor)"]
        ilanlar.append(ilan)
        print(f"  + [{d['seviye']:6}] {o['baslik'][:100]}" + (f"   (eleme: {'; '.join(d['elendi'] + d['elendi_profil'])})" if d["elendi"] or d["elendi_profil"] else ""))
        if tekrar:
            continue
        if bildirilebilir(ilan, d["elendi_profil"], simdi, seviyeler, bildirim_profili):
            yeniler.append(ilan)
        if orta_bildirilebilir(ilan, simdi, orta_iller):
            orta_yeniler.append(ilan)

    # Ayrıntısı alınamamış resmî ilanları yeniden dene (API geçici olarak kapalı olabilir).
    sinir_tekrar = (bugun - dt.timedelta(days=KK_TEKRAR_GUN)).isoformat()
    guncel = []
    for ilan in ilanlar:
        guid = kk_guid(ilan["url"])
        if guid and ilan.get("ayrinti") is False and ilan["ilk_gorulme"][:10] >= sinir_tekrar:
            metin = kk.getir(guid)
            if metin is not None:
                o = {k: ilan[k] for k in ("id", "baslik", "url", "kaynak", "tarih")}
                o["resmi"] = True
                yeni_ilan, d = kaydet(o, metin, True, ilan["ilk_gorulme"])
                if yeni_ilan is None:
                    print(f"  - ayrıntı okundu, ilgisiz çıktı: {ilan['baslik'][:90]}")
                    continue
                print(f"  ~ [{d['seviye']:6}] ayrıntı alındı: {ilan['baslik'][:90]}")
                ilan = yeni_ilan
                if bildirilebilir(ilan, d["elendi_profil"], simdi, seviyeler, bildirim_profili):
                    yeniler.append(ilan)
        guncel.append(ilan)
    ilanlar = guncel

    if kk.deneme:
        kaynak_durumlari.append({"ad": KK_DURUM_AD, "tamam": kk.basari > 0, "hata": "" if kk.basari else "erişilemedi"})
    else:
        eski = next((k for k in onceki.get("kaynaklar", []) if k.get("ad") == KK_DURUM_AD), None)
        if eski:
            kaynak_durumlari.append(eski)

    ilanlar.sort(key=lambda i: (i["ilk_gorulme"], i["tarih"] or ""), reverse=True)
    eski_sinir = (bugun - dt.timedelta(days=ESKI_GUN)).isoformat()
    ilanlar = [i for i in ilanlar if i["seviye"] in ("guclu", "olasi", "lisans") or i["ilk_gorulme"][:10] >= eski_sinir]
    ilanlar = ilanlar[:ILAN_SINIRI]
    olaylar = analiz.olay_ata(ilanlar)      # aynı ilanı anlatan haberler tek olay: sayfada tek kart, bildirimde tek mesaj
    for i in ilanlar:
        if i["id"] in olaylar:
            i["olay"] = olaylar[i["id"]]
        else:
            i.pop("olay", None)
    sinir = (bugun - dt.timedelta(days=GORULEN_GUN)).isoformat()
    durum["gorulen"] = {k: v for k, v in gorulen.items() if v >= sinir}

    # 3) yaz (değişiklik yoksa dosyaya dokunma; ama KEEPALIVE_GUN'de bir kayıt yaz)
    ayar_yankisi = {k: ayar[k] for k in ("kpss_yillari", "tercih_iller", "yakin_iller", "engelli_iller")}
    ayar_yankisi["hatirlatmalar"] = ayar.get("hatirlatmalar", [])
    ayar_yankisi["izlenen"] = ayar.get("izlenen", {})
    ayar_yankisi["profiller"] = ayar.get("profiller", [])
    yeni_icerik = {"ilanlar": ilanlar, "kaynaklar": kaynak_durumlari, "ayar": ayar_yankisi}
    eski_icerik = {"ilanlar": onceki.get("ilanlar", []), "kaynaklar": onceki.get("kaynaklar", []),
                   "ayar": onceki.get("ayar", {})}
    son_kayit = dt.date.fromisoformat(durum.get("son_kayit", "2000-01-01"))
    yeni_eklenen = [i for i in ilanlar if i["ilk_gorulme"] == simdi_s]
    onemli = bool(yeniler) or any(i["seviye"] in ("guclu", "olasi", "lisans") or i.get("izlenen") for i in yeni_eklenen)
    yapi_degisti = yeni_icerik["ayar"] != eski_icerik["ayar"] or yeni_icerik["kaynaklar"] != eski_icerik["kaynaklar"]
    son_yazma = dt.datetime.fromisoformat(durum.get("son_yazma", "2000-01-01T00:00:00+00:00"))
    bekleme_doldu = (simdi - son_yazma) >= dt.timedelta(hours=YAZMA_ARALIGI_SAAT)
    # Bildirilen/önemli ilan, ayar ya da kaynak durumu değişince hemen; yalnızca önemsiz ilan eklendiyse
    # en fazla YAZMA_ARALIGI_SAAT'te bir yazılır (depo büyümesini sınırlar). Önemsiz ilanlar bir sonraki yazmada eklenir.
    degisti = ilk or onemli or yapi_degisti or tazelendi or (yeni_icerik != eski_icerik and bekleme_doldu)
    if not kuru and (degisti or (bugun - son_kayit).days >= KEEPALIVE_GUN):
        yaz_json(VERI / "ilanlar.json", {
            "surum": 1, "guncelleme": simdi.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "baslangic": ayar["baslangic_tarihi"], "bitis": ayar["bitis_tarihi"], "depo": depo,
            "ayar": ayar_yankisi, "kaynaklar": kaynak_durumlari, "ilanlar": ilanlar})
        durum["son_kayit"] = bugun.isoformat()
        durum["analiz_surumu"] = ayar.get("analiz_surumu", 1)
        durum["son_yazma"] = simdi.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        yaz_json(VERI / "durum.json", durum)

    # 4) bildir
    print(f"Yeni ilan: {len([i for i in ilanlar if i['ilk_gorulme'] == simdi_s])}, bildirilecek: {len(yeniler)}")
    if konu and not kuru:
        try:
            bildir(konu, yeniler, ayar, sayfa_url, ilk)
        except Exception as e:  # noqa: BLE001 - bildirim hatası veri kaydını bozmamalı
            print(f"UYARI: bildirim gönderilemedi: {e}")

    # 4b) ortaöğretim (anonim profil): ortaöğretim KPSS puanıyla alım yapan her yeni ilan, puan/yaş aranmadan bildirilir
    if konu_orta and not kuru and ayar.get("orta_bildirimi"):
        try:
            if durum.get("orta_basladi") != kisa_id(konu_orta):
                bildir_orta(konu_orta, orta_olaylari(ilanlar, None, simdi, orta_iller), ayar, sayfa_url, baslangic=True)
                durum["orta_basladi"] = kisa_id(konu_orta)       # konu değişirse özet yeniden gönderilir
                yaz_json(VERI / "durum.json", durum)
            else:
                bildir_orta(konu_orta, [i for i in orta_olaylari(ilanlar, {y["id"] for y in orta_yeniler}, simdi, orta_iller)
                                        if konu_orta != konu or i not in yeniler], ayar, sayfa_url)
        except Exception as e:  # noqa: BLE001
            print(f"UYARI: ortaöğretim bildirimi gönderilemedi: {e}")

    # 5) tarihli hatırlatmalar (yalnızca başarıyla gönderilince "gönderildi" diye işaretlenir)
    if konu and not kuru:
        gonderilen = set(durum.get("hatirlatma", []))
        degisti_h = False
        for anahtarlar, baslik, mesaj, baglanti in hatirlatma_bul(ayar, bugun, gonderilen, bildirim_profili):
            try:
                ntfy_gonder(konu, baslik, mesaj, tikla=baglanti, oncelik=4)
            except Exception as e:  # noqa: BLE001
                print(f"UYARI: hatırlatma gönderilemedi: {e}")
                continue
            print(f"Hatırlatma gönderildi: {baslik}")
            gonderilen.update(anahtarlar)
            degisti_h = True
        if degisti_h:
            durum["hatirlatma"] = sorted(gonderilen)[-100:]
            yaz_json(VERI / "durum.json", durum)
    return "tamam"


if __name__ == "__main__":
    sonuc = calistir(kuru="--kuru" in sys.argv, sifirla="--sifirla" in sys.argv)
    cikti = os.environ.get("GITHUB_OUTPUT")
    if cikti:
        with open(cikti, "a", encoding="utf-8") as f:
            f.write(f"bitti={'true' if sonuc == 'bitti' else 'false'}\n")
    sys.exit(1 if sonuc == "hata" else 0)
