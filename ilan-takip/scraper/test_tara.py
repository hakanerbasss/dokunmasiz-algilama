import datetime as dt
import json
import os
import tempfile
import unittest
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

import tara

AYAR = {
    "baslangic_tarihi": "2026-10-08", "bitis_tarihi": "2099-01-01", "kpss_yillari": [2026],
    "tercih_iller": ["Kocaeli"], "yakin_iller": [], "engelli_iller": ["Van"],
    "google_haberler": [],
    "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"},
                  {"ad": "Deneme Sayfa", "tur": "sayfa", "url": "https://kurum.test/", "filtre": "personel", "resmi": True}],
}


UZUN = " Başvuru şartları ve kadro bilgileri ilan metninde ayrıntılı olarak yer almaktadır." * 4   # >= 200 karakter


def rss(*ogeler):
    simdi = format_datetime(dt.datetime.now(dt.timezone.utc))
    govdeler = []
    for baslik, link, icerik in ogeler:
        ic = f"<content:encoded><![CDATA[{icerik}]]></content:encoded>" if icerik else ""
        govdeler.append(f"<item><title>{baslik}</title><link>{link}</link><pubDate>{simdi}</pubDate>{ic}</item>")
    return ('<?xml version="1.0"?><rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">'
            "<channel><title>x</title>" + "".join(govdeler) + "</channel></rss>").encode("utf-8")


SAYFA = """<html><body><nav><a href="/iletisim">İletişim ve adres bilgileri sayfası</a></nav>
<a href="/duyuru/1">KPSS-2026/6 Tercih Kılavuzu Yayımlandı</a>
<a href="/duyuru/2">Kurumumuz 5 sözleşmeli personel alacak: Mühendis kadrosu</a>
<a href="#">Başa dön ve sayfanın üstüne git lütfen</a></body></html>""".encode("utf-8")


class RssSayfa(unittest.TestCase):
    def test_rss_oku(self):
        veri = rss(("Mühendis alımı", "https://x.test/a", "<p>Kadro: Mühendis (Biyomedikal)</p><script>x()</script>"))
        o = tara.rss_oku(veri, "Kaynak")[0]
        self.assertEqual(o["baslik"], "Mühendis alımı")
        self.assertIn("Biyomedikal", o["govde"])
        self.assertNotIn("x()", o["govde"])
        self.assertTrue(o["tarih"].endswith("Z"))

    def test_gnews_baslik_temizlenir(self):
        veri = rss(("Belediye mühendis alacak - Yeni Şafak", "https://news.google.com/rss/articles/abc", ""))
        self.assertEqual(tara.rss_oku(veri, "G", gnews=True)[0]["baslik"], "Belediye mühendis alacak")

    def test_sayfa_oku(self):
        o = tara.sayfa_oku(SAYFA.decode(), "https://kurum.test/", "K", "tercih|personel", resmi=True)
        self.assertEqual([x["url"] for x in o], ["https://kurum.test/duyuru/1", "https://kurum.test/duyuru/2"])
        self.assertTrue(all(x["resmi"] for x in o))

    def test_sayfa_oku_filtresiz(self):
        o = tara.sayfa_oku(SAYFA.decode(), "https://kurum.test/", "K", None)
        urls = [x["url"] for x in o]
        self.assertIn("https://kurum.test/duyuru/1", urls)
        self.assertFalse([u for u in urls if u.endswith("#")])            # '#' bağlantıları atlanır


class Taban(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kok = Path(self.tmp.name)
        (self.kok / "ayar").mkdir()
        self.ayar(AYAR)
        self.veri = self.kok / "data"
        self.bildirimler = []
        self.sayfalar = {}
        self.api = {}            # guid -> liste (başarı) ya da Exception (erişilemedi)
        self.api_cagri = []
        self.yamalar = [
            mock.patch.object(tara, "KLASOR", self.kok / "ayar"),
            mock.patch.object(tara, "VERI", self.veri),
            mock.patch.object(tara, "indir", side_effect=self._indir),
            mock.patch.object(tara, "ntfy_gonder", side_effect=lambda *a, **k: self.bildirimler.append((a, k))),
            mock.patch.object(tara, "api_post", side_effect=self._api),
            mock.patch.object(tara, "YAZMA_ARALIGI_SAAT", 0),
            mock.patch.object(tara.time, "sleep", return_value=None),
            mock.patch.dict(os.environ, {"NTFY_TOPIC": "deneme-konu-12345", "GITHUB_REPOSITORY": "ben/depo"}, clear=False),
        ]
        for y in self.yamalar:
            y.start()
        os.environ.pop("PROFIL_JSON", None)

    def tearDown(self):
        for y in self.yamalar:
            y.stop()
        self.tmp.cleanup()

    def ayar(self, ayar):
        (self.kok / "ayar" / "ayar.json").write_text(json.dumps(ayar), encoding="utf-8")

    def _indir(self, url, **kw):
        if url not in self.sayfalar:
            raise RuntimeError("erişilemedi: " + url)
        return self.sayfalar[url], "text/xml", "utf-8"

    def _api(self, url, nesne, **kw):
        self.api_cagri.append(nesne["ilanGuid"])
        sonuc = self.api.get(nesne["ilanGuid"], RuntimeError("API kapalı"))
        if isinstance(sonuc, Exception):
            raise sonuc
        return sonuc

    def ilanlar(self):
        return json.loads((self.veri / "ilanlar.json").read_text(encoding="utf-8"))



class Akis(Taban):
    def test_ilk_calisma_ozet_bildirir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Kocaeli Üniversitesi mühendis alacak, KPSS şartı", "https://haber.test/1", UZUN),
            ("Jaguar yeni model tanıttı", "https://haber.test/2", ""))
        self.sayfalar["https://kurum.test/"] = SAYFA
        self.assertEqual(tara.calistir(), "tamam")
        d = self.ilanlar()
        self.assertEqual([i["baslik"] for i in d["ilanlar"] if i["seviye"] == "olasi"][:1],
                         ["Kocaeli Üniversitesi mühendis alacak, KPSS şartı"])
        self.assertTrue(all(k["tamam"] for k in d["kaynaklar"]))
        self.assertEqual(d["depo"], "ben/depo")
        self.assertEqual(len(self.bildirimler), 1)                       # ilk çalışma: tek özet
        self.assertIn("Takip başladı", self.bildirimler[0][0][1])

    def test_ikinci_calisma_sessiz_ve_dosyalara_dokunmaz(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Belediye mühendis alacak, KPSS", "https://haber.test/1", ""))
        self.sayfalar["https://kurum.test/"] = SAYFA
        tara.calistir()
        once = (self.veri / "ilanlar.json").read_bytes(), (self.veri / "durum.json").read_bytes()
        self.bildirimler.clear()
        tara.calistir()
        self.assertEqual(self.bildirimler, [])
        self.assertEqual(((self.veri / "ilanlar.json").read_bytes(), (self.veri / "durum.json").read_bytes()), once)

    def test_yeni_ilan_tek_bildirim_elenen_bildirilmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Belediye mühendis alacak, KPSS", "https://haber.test/1", ""))
        self.sayfalar["https://kurum.test/"] = SAYFA
        tara.calistir()
        self.bildirimler.clear()
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Belediye mühendis alacak, KPSS", "https://haber.test/1", ""),
            ("Kocaeli Devlet Hastanesi biyomedikal mühendisi alacak", "https://haber.test/3", ""),
            ("Van Üniversitesi KPSS ile mühendis alacak", "https://haber.test/4", ""),
            ("Üniversite 2024 KPSS ile mühendis alımı yapacak", "https://haber.test/5", ""))
        tara.calistir()
        self.assertEqual(len(self.bildirimler), 1)
        (konu, baslik, mesaj), kw = self.bildirimler[0]
        self.assertEqual(konu, "deneme-konu-12345")
        self.assertIn("Biyomedikal", baslik)
        self.assertIn("★Kocaeli", mesaj)
        self.assertEqual(kw["tikla"], "https://haber.test/3")
        tum = {i["url"]: i for i in self.ilanlar()["ilanlar"]}
        self.assertTrue(tum["https://haber.test/4"]["elendi"])           # saklanır ama bildirilmez
        self.assertTrue(tum["https://haber.test/5"]["elendi"])

    def test_profil_secret_puani_tutmayani_bildirmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Kocaeli KPSS mühendis alımı", "https://haber.test/9", "KPSSP3 puan türünden en az 70 puan." + UZUN))
        self.sayfalar["https://kurum.test/"] = SAYFA
        tara.calistir()                                                   # ilk çalışma (özet)
        self.bildirimler.clear()
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Kocaeli KPSS mühendis alımı", "https://haber.test/9", "KPSSP3 puan türünden en az 70 puan." + UZUN),
            ("Tekirdağ KPSS mühendis alımı", "https://haber.test/10", "KPSSP3 puan türünden en az 70 puan." + UZUN),
            ("Zonguldak KPSS mühendis alımı", "https://haber.test/11", "KPSSP3 en az 60 puan." + UZUN))
        with mock.patch.dict(os.environ, {"PROFIL_JSON": json.dumps({"dogum_yili": 1988, "puanlar": {"P3": 63.9}})}):
            tara.calistir()
        self.assertEqual([k["tikla"] for _, k in self.bildirimler], ["https://haber.test/11"])
        # ilanlar.json kişisel veri içermemeli
        self.assertNotIn("63.9", (self.veri / "ilanlar.json").read_text(encoding="utf-8"))
        self.assertNotIn("1988", (self.veri / "ilanlar.json").read_text(encoding="utf-8"))

    def test_gecersiz_konu_bildirimi_kapatir(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Belediye mühendis alacak, KPSS", "https://haber.test/1", ""))
        self.sayfalar["https://kurum.test/"] = SAYFA
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "bu konu geçersiz!"}):
            tara.calistir()
        self.assertEqual(self.bildirimler, [])

    def test_tek_kaynak_cokerse_digerleri_calisir(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Belediye mühendis alacak, KPSS", "https://haber.test/1", ""))
        self.assertEqual(tara.calistir(), "tamam")                        # kurum.test erişilemez
        d = self.ilanlar()
        self.assertEqual([k["tamam"] for k in d["kaynaklar"]], [True, False])
        self.assertEqual(d["kaynaklar"][1]["hata"], "erişilemedi")        # sabit metin: commit gürültüsü yok

    def test_hic_kaynak_yoksa_hata_ve_dosya_yok(self):
        self.assertEqual(tara.calistir(), "hata")
        self.assertFalse((self.veri / "ilanlar.json").exists())

    def test_sure_bitince_bir_kez_haber_verir(self):
        self.ayar({**AYAR, "bitis_tarihi": "2020-01-01"})
        self.assertEqual(tara.calistir(), "bitti")
        self.assertEqual(tara.calistir(), "bitti")
        self.assertEqual(len(self.bildirimler), 1)
        self.assertIn("Takip süresi doldu", self.bildirimler[0][0][1])

    def test_kuru_calisma_yazmaz_bildirmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Belediye mühendis alacak, KPSS", "https://haber.test/1", ""))
        self.sayfalar["https://kurum.test/"] = SAYFA
        tara.calistir(kuru=True)
        self.assertFalse(self.veri.exists())
        self.assertEqual(self.bildirimler, [])


GUID_A = "11111111-1111-1111-1111-111111111111"
GUID_B = "22222222-2222-2222-2222-222222222222"
GUID_C = "33333333-3333-3333-3333-333333333333"
API_BIO = [
    {"ilanBaslik": "Mühendis (Biyomedikal)", "unvan": "Mühendis",
     "ilanMetni": "[b]Aranan nitelikler[/b]\nBiyomedikal Mühendisliği lisans mezunu olmak.\n2026 KPSS (B) P3 puanından en az 60 puan.",
     "kontenjanList": [{"il": "Kocaeli", "kontenjan": 1}], "degerlemeAsamaList": []},
    {"ilanBaslik": "Büro Personeli", "unvan": "Büro Personeli", "ilanMetni": "Lise mezunu olmak.",
     "kontenjanList": [{"il": "Van", "kontenjan": 2}], "degerlemeAsamaList": []},
]
API_SIRADAN = [{"ilanBaslik": "Hemşire", "unvan": "Hemşire", "ilanMetni": "Sağlık meslek lisesi mezunu. " * 40,
                "kontenjanList": [{"il": "Ankara", "kontenjan": 3}], "degerlemeAsamaList": []}]


def kk_rss(*ogeler):
    govde = "".join(
        f'<item><guid isPermaLink="true">https://kariyerkapisi.gov.tr/IlanDetay?i={g}</guid>'
        f"<link>https://kariyerkapisi.gov.tr/IlanDetay?i={g}</link><category>Sözleşmeli Personel İlanları</category>"
        f"<title>{b}</title><pubDate>{format_datetime(dt.datetime.now(dt.timezone.utc))}</pubDate></item>"
        for b, g in ogeler)
    return f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>KK</title>{govde}</channel></rss>'.encode("utf-8")


class Kategoriler(Taban):
    """Üç ayrı liste ve resmî Kariyer Kapısı akışı."""

    KK = "https://kariyerkapisi.gov.tr/RSS"

    def setUp(self):
        super().setUp()
        self.ayar({**AYAR, "kk_api": True,
                   "kaynaklar": [{"ad": "Kariyer Kapısı (resmî RSS)", "tur": "rss", "url": self.KK, "resmi": True},
                                         {"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        self.sayfalar[self.KK] = kk_rss()
        tara.calistir()                      # "ilk çalışma" bitsin; sonraki çalışmalar tekil bildirim gönderir
        self.bildirimler.clear()
        self.api_cagri.clear()

    def test_kk_api_varsayilan_kapali(self):
        self.ayar({**AYAR, "kaynaklar": [{"ad": "Kariyer Kapısı (resmî RSS)", "tur": "rss", "url": self.KK, "resmi": True}]})
        self.sayfalar[self.KK] = kk_rss(("KOCAELİ ÜNİVERSİTESİ REKTÖRLÜĞÜ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_A))
        tara.calistir()
        d = self.ilanlar()
        ilan = [i for i in d["ilanlar"] if "KOCAELİ" in i["baslik"]][0]
        self.assertEqual(ilan["seviye"], "toplu")
        self.assertNotIn("ayrinti", ilan)                     # yeniden deneme etiketi yok
        self.assertIn("Resmî Kariyer Kapısı ilanı", ilan["nedenler"][0])
        self.assertEqual(self.api_cagri, [])                  # API hiç çağrılmaz
        self.assertNotIn(tara.KK_DURUM_AD, [k["ad"] for k in d["kaynaklar"]])

    def test_kk_govde_metni(self):
        self.api[GUID_A] = API_BIO
        metin = tara.kk_govde(GUID_A)
        self.assertTrue(metin.startswith("Pozisyonlar:\nMühendis - Mühendis (Biyomedikal) [Kocaeli (1)]"))
        self.assertIn("Biyomedikal Mühendisliği lisans mezunu", metin)
        self.assertNotIn("[b]", metin)

    def test_kk_biyomedikal_pozisyon_bulunur_ve_bildirilir(self):
        self.api[GUID_A] = API_BIO
        self.sayfalar[self.KK] = kk_rss(("KOCAELİ ÜNİVERSİTESİ REKTÖRLÜĞÜ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_A))
        tara.calistir()
        ilan = [i for i in self.ilanlar()["ilanlar"] if i["id"] == tara.kisa_id(f"https://kariyerkapisi.gov.tr/IlanDetay?i={GUID_A}")][0]
        self.assertEqual(ilan["seviye"], "guclu")
        self.assertTrue(ilan["ayrinti"])
        self.assertEqual(ilan["gercekler"]["puan_turleri"], {"P3": 60.0})
        self.assertEqual(ilan["gercekler"]["kpss_durum"], "var")
        self.assertEqual(len(self.bildirimler), 1)
        self.assertEqual(self.bildirimler[0][0][1], "🔥 Biyomedikal ilanı (KPSS'li)")
        durum = {k["ad"]: k["tamam"] for k in self.ilanlar()["kaynaklar"]}
        self.assertTrue(durum[tara.KK_DURUM_AD])

    def test_kk_siradan_ilan_ayrintiya_bakilinca_elenir(self):
        self.api[GUID_B] = API_SIRADAN
        self.sayfalar[self.KK] = kk_rss(("ANKARA ÜNİVERSİTESİ REKTÖRLÜĞÜ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_B))
        tara.calistir()
        self.assertEqual([i for i in self.ilanlar()["ilanlar"] if "ANKARA" in i["baslik"]], [])
        self.assertEqual(self.bildirimler, [])

    def test_kk_api_kapaliysa_baslikla_sinifla_sonra_yeniden_dene(self):
        self.sayfalar[self.KK] = kk_rss(("KOCAELİ ÜNİVERSİTESİ REKTÖRLÜĞÜ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_A))
        tara.calistir()                                                      # API kapalı
        d = self.ilanlar()
        ilan = [i for i in d["ilanlar"] if "KOCAELİ" in i["baslik"]][0]
        self.assertEqual((ilan["seviye"], ilan["ayrinti"]), ("toplu", False))
        self.assertFalse({k["ad"]: k["tamam"] for k in d["kaynaklar"]}[tara.KK_DURUM_AD])
        self.assertEqual(self.bildirimler, [])
        self.api[GUID_A] = API_BIO                                           # API açıldı: aynı ilan yükselir
        tara.calistir()
        ilan = [i for i in self.ilanlar()["ilanlar"] if "KOCAELİ" in i["baslik"]][0]
        self.assertEqual((ilan["seviye"], ilan["ayrinti"]), ("guclu", True))
        self.assertEqual(len(self.bildirimler), 1)
        self.assertEqual(len([i for i in self.ilanlar()["ilanlar"] if "KOCAELİ" in i["baslik"]]), 1)   # çoğalmaz
        self.assertTrue({k["ad"]: k["tamam"] for k in self.ilanlar()["kaynaklar"]}[tara.KK_DURUM_AD])

    def test_kk_iki_hatadan_sonra_denemeyi_birakir(self):
        self.sayfalar[self.KK] = kk_rss(("A ÜNİVERSİTESİ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_A),
                                        ("B ÜNİVERSİTESİ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_B),
                                        ("C ÜNİVERSİTESİ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_C))
        tara.calistir()
        self.assertEqual(len(self.api_cagri), 2)

    def test_kk_durum_sonraki_calismada_korunur(self):
        self.sayfalar[self.KK] = kk_rss(("KOCAELİ ÜNİVERSİTESİ - SÖZLEŞMELİ PERSONEL ALIM İLANI", GUID_A))
        tara.calistir()
        once = self.ilanlar()["kaynaklar"]
        tara.calistir()                      # yeni ilan yok, yeniden deneme API'yi çağırır ve yine hata alır
        self.assertEqual(self.ilanlar()["kaynaklar"], once)

    def test_metni_okunamayan_genel_muhendis_ilani_bildirilmez(self):
        # Gerede Belediyesi örneği: başlıkta yalnızca "mühendis" var, metinde "İnşaat Mühendisliği" ve "en az 75 puan"
        self.sayfalar["https://haber.test/feed"] = rss(
            ("GEREDE BELEDİYESİ SÖZLEŞMELİ MÜHENDİS ALACAK", "https://haber.test/30", ""))
        tara.calistir()
        self.assertEqual(self.bildirimler, [])
        ilan = [i for i in self.ilanlar()["ilanlar"] if "GEREDE" in i["baslik"]][0]
        self.assertEqual(ilan["seviye"], "olasi")
        self.assertTrue(ilan["metin_yok"])                                     # listede görünür, "metin okunamadı" etiketiyle

    def test_metni_okunan_muhendis_ilani_bildirilir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Belediye sözleşmeli mühendis alacak, KPSS", "https://haber.test/31", "Mühendislik fakültesi mezunu olmak." + UZUN))
        tara.calistir()
        self.assertEqual(len(self.bildirimler), 1)
        self.assertNotIn("metin_yok", self.ilanlar()["ilanlar"][0])

    def test_metinde_insaat_sarti_varsa_bildirilmez(self):
        govde = "İnşaat Mühendisliği bölümü mezunu olmak. 2026 KPSS P3 puanından en az 75 puan." + UZUN
        self.sayfalar["https://haber.test/feed"] = rss(("Gerede Belediyesi sözleşmeli mühendis alacak", "https://haber.test/32", govde))
        tara.calistir()
        self.assertEqual(self.bildirimler, [])
        self.assertEqual(self.ilanlar()["ilanlar"][0]["seviye"], "dusuk")      # bölüm listesinde biyomedikal yok

    def test_biyomedikal_basliktan_bildirilir_ama_uyari_eklenir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Üniversite KPSS ile sözleşmeli biyomedikal mühendisi alacak", "https://haber.test/33", ""))
        tara.calistir()
        self.assertEqual(len(self.bildirimler), 1)
        mesaj = self.bildirimler[0][0][2]
        self.assertIn("⚠ İlan metni okunamadı", mesaj)

    def test_eski_kayitlar_metin_yok_bayragini_alir(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        d = self.ilanlar()
        d["ilanlar"] = [{"id": "eski1", "baslik": "Eski ilan mühendis", "url": "https://news.google.com/rss/articles/x",
                         "kaynak": "Google Haberler: sözleşmeli mühendis alımı", "tarih": None, "ilk_gorulme": "2026-10-01T00:00:00Z",
                         "seviye": "olasi", "nedenler": [], "elendi": [],
                         "gercekler": {"kpss_durum": "belirsiz", "kpss_yillari": [], "puan_turleri": {}, "genel_puanlar": [],
                                       "yas_siniri": None, "iller": [], "ehliyet": False, "bolumler": []}}]
        (self.veri / "ilanlar.json").write_text(json.dumps(d), encoding="utf-8")
        tara.calistir()
        self.assertTrue([i for i in self.ilanlar()["ilanlar"] if i["id"] == "eski1"][0]["metin_yok"])     # dosya yeniden yazılmış

    def test_kpsssiz_biyomedikal_ayri_baslikla_bildirilir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Hastane KPSS'siz sözleşmeli biyomedikal mühendisi alacak", "https://haber.test/20", ""),
            ("Üniversite KPSS ile sözleşmeli biyomedikal mühendisi alacak", "https://haber.test/21", ""))
        tara.calistir()
        basliklar = sorted(a[1] for a, _ in self.bildirimler)
        self.assertEqual(basliklar, ["🔥 Biyomedikal ilanı (KPSS'li)", "🔥 Biyomedikal ilanı (KPSS'siz)"])

    def test_kpsssiz_genel_muhendis_bildirilmez_ama_listelenir(self):
        self.sayfalar["https://haber.test/feed"] = rss(("Savunma firması KPSS'siz mühendis alacak, kamu ortaklığı", "https://haber.test/22", ""))
        tara.calistir()
        self.assertEqual(self.bildirimler, [])
        self.assertTrue([i for i in self.ilanlar()["ilanlar"] if i["seviye"] == "olasi"])

    def test_herhangi_lisans_dusuk_oncelikle_bildirilir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("DHMİ 12 Personel Alımı Yapacak! Herhangi Bir Lisans Mezununa Memur Kadrosu Açıldı", "https://haber.test/23", ""))
        tara.calistir()
        (konu, baslik, mesaj), kw = self.bildirimler[0]
        self.assertEqual(baslik, "📄 Herhangi lisans · KPSS'li alım")
        self.assertEqual(kw["oncelik"], 2)
        self.assertEqual([i["seviye"] for i in self.ilanlar()["ilanlar"] if "DHMİ" in i["baslik"]], ["lisans"])

    def test_bildirim_seviyeleri_ayardan_degisir(self):
        self.ayar({**AYAR, "bildirim_seviyeleri": ["guclu"],
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(
            ("DHMİ 12 Personel Alımı Yapacak! Herhangi Bir Lisans Mezununa Memur Kadrosu Açıldı", "https://haber.test/23", ""),
            ("Belediye mühendis alacak, KPSS", "https://haber.test/24", ""))
        tara.calistir()
        self.assertEqual(self.bildirimler, [])


HAT = {"ad": "Deneme dönemi", "baslangic": "2026-12-17", "bitis": "2026-12-24", "gunler_once": [14, 3, 0],
       "not": "Kılavuzda 'Biyomedikal' ara.", "baglanti": "https://osym.test/"}


class OrtaogretimBildirimi(Taban):
    """Anonim ortaöğretim profili: ortaöğretim KPSS puanıyla alım yapan her yeni ilan, puan/yaş aranmadan bildirilir."""
    IZMIR = ("İzmir Büyükşehir Belediyesi 90 Zabıta Memuru Alacak: 65 KPSS ile Başvuru", "https://haber.test/orta1", "")
    IZMIR_2 = ("90 zabıta memuru alınacak! KPSS şartı 65", "https://haber.test/orta2", "")

    def setUp(self):
        super().setUp()
        self.ayar({**AYAR, "orta_bildirimi": True, "analiz_surumu": 2,
                   "profiller": [{"id": "bio", "ad": "Biyomedikal"},
                                 {"id": "orta", "ad": "Ortaöğretim", "isci_dahil": True, "egitim": "ortaogretim"}],
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        tara.calistir()                       # ilk çalışma: açık ortaöğretim ilanı yok, özet gönderilmez ama başlangıç işaretlenir
        self.bildirimler.clear()

    def orta(self):
        return [b for b in self.bildirimler if "Ortaöğretim" in b[0][1]]

    def test_ilk_ortaogretim_ilani_bildirilir_puan_yas_sormadan(self):
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR)
        tara.calistir()
        self.assertEqual(len(self.bildirimler), 1)
        (konu, baslik, mesaj), kw = self.bildirimler[0]
        self.assertEqual(konu, "deneme-konu-12345")              # ayrı konu yoksa ana konuya gider
        self.assertEqual(baslik, "🏫 Ortaöğretim KPSS ilanı")
        self.assertIn("KPSS taban ≥ 65", mesaj)
        self.assertEqual(kw["tikla"], "https://haber.test/orta1")
        kayit = self.ilanlar()["ilanlar"][0]
        self.assertTrue(kayit["orta_kpss"])
        self.assertEqual(kayit["gercekler"]["egitim"], [])

    def test_ayni_ilani_anlatan_haberler_tek_bildirim(self):
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR, self.IZMIR_2)
        tara.calistir()
        self.assertEqual(len(self.orta()), 1)
        kayitlar = self.ilanlar()["ilanlar"]
        self.assertEqual(len({i["olay"] for i in kayitlar}), 1)         # sayfada tek kart olarak gruplanır
        self.bildirimler.clear()
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR, self.IZMIR_2,
                                                       ("İzBB 90 zabıta memuru alacak! KPSS 65", "https://haber.test/orta3", ""))
        tara.calistir()
        self.assertEqual(self.orta(), [])                               # aynı olayın yeni haberi bir daha bildirilmez

    def test_farkli_ilanlar_ayri_bildirilir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Eyyübiye Belediyesi 9 Zabıta Memuru Alacak, KPSS 60", "https://haber.test/a", ""),
            ("Karatay Belediyesi 9 Zabıta Memuru Alacak, KPSS 60", "https://haber.test/b", ""))
        tara.calistir()
        self.assertEqual(len(self.orta()), 2)

    def test_kpssiz_lisans_ve_bilgi_haberi_bildirilmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("ROKETSAN personel alıyor: KPSS şartı yok, itfaiye eri alımı", "https://haber.test/c", ""),
            ("Kamu kurumlarına KPSS P3 ile lisans mezunu 500 sözleşmeli personel alınacak", "https://haber.test/d", ""),
            ("2026-KPSS Ortaöğretim Başvuru Kılavuzu", "https://haber.test/e", ""))
        tara.calistir()
        self.assertEqual(self.orta(), [])

    def test_orta_ilani_biyomedikal_listesine_ve_bildirimine_karismaz(self):
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR)
        tara.calistir()
        self.assertEqual([b for b in self.bildirimler if "Biyomedikal" in b[0][1] or "Mühendis" in b[0][1]], [])

    def test_ayri_konu_varsa_oraya_gider(self):
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR)
        with mock.patch.dict(os.environ, {"NTFY_TOPIC_ORTA": "ortaogretim-konu-1"}):
            tara.calistir()
        konular = [b[0][0] for b in self.bildirimler]
        self.assertIn("ortaogretim-konu-1", konular)
        self.assertEqual(len(self.orta()), 1)

    def test_bildirim_ayari_kapaliysa_gonderilmez(self):
        self.ayar({**AYAR, "orta_bildirimi": False, "analiz_surumu": 2, "profiller": [{"id": "orta", "ad": "x", "egitim": "ortaogretim"}],
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR)
        tara.calistir()
        self.assertEqual(self.bildirimler, [])
        self.assertTrue(self.ilanlar()["ilanlar"][0]["orta_kpss"])          # sayfada yine görünür

    def test_ilk_acilista_acik_ilanlar_tek_ozetle_gelir(self):
        shutil_durum = self.veri / "durum.json"
        durum = json.loads(shutil_durum.read_text(encoding="utf-8"))
        durum.pop("orta_basladi")                                           # bildirim yeni açılmış gibi
        shutil_durum.write_text(json.dumps(durum), encoding="utf-8")
        self.sayfalar["https://haber.test/feed"] = rss(self.IZMIR, self.IZMIR_2,
                                                       ("Eyyübiye Belediyesi 9 Zabıta Memuru Alacak, KPSS 60", "https://haber.test/a", ""))
        tara.calistir()
        self.assertEqual(len(self.orta()), 1)
        (konu, baslik, mesaj), kw = self.orta()[0]
        self.assertIn("takibi başladı: 2 açık ilan", baslik)                # iki haber grubu = iki olay
        self.assertTrue(kw["tikla"].endswith("?profil=orta"))
        self.bildirimler.clear()
        tara.calistir()
        self.assertEqual(self.bildirimler, [])                               # özet bir kez gider


class OrtaogretimIstanbul(Taban):
    """Ortaöğretim profili yalnızca İstanbul ile sınırlıysa başka ilin (ya da il yazmayan) ilanı bildirilmez."""
    def setUp(self):
        super().setUp()
        self.ayar({**AYAR, "orta_bildirimi": True, "analiz_surumu": 2,
                   "profiller": [{"id": "orta", "ad": "Ortaöğretim", "isci_dahil": True, "egitim": "ortaogretim", "iller": ["İstanbul"]}],
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        tara.calistir()
        self.bildirimler.clear()

    def test_yalniz_istanbul_bildirilir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("İzmir Büyükşehir Belediyesi 90 Zabıta Memuru Alacak: 65 KPSS ile Başvuru", "https://haber.test/izmir", ""),
            ("Eyyübiye Belediyesi 9 Zabıta Memuru Alacak, KPSS 60", "https://haber.test/urfa", ""),
            ("Sağlık Bakanlığı güvenlik görevlisi alımı: KPSS ile lise mezunu", "https://haber.test/ulusal", ""),
            ("Gaziosmanpaşa Belediyesi 36 Zabıta Memuru Alacak! 65 KPSS ile", "https://haber.test/gop", ""))
        tara.calistir()
        self.assertEqual([b[1]["tikla"] for b in self.bildirimler], ["https://haber.test/gop"])
        kayitlar = {i["url"]: i for i in self.ilanlar()["ilanlar"]}
        self.assertTrue(kayitlar["https://haber.test/izmir"]["orta_kpss"])       # sayfada işaretli kalır (sayfa ili ayrıca süzer)

    def test_acilis_ozeti_de_yalniz_istanbul(self):
        durum_yolu = self.veri / "durum.json"
        durum = json.loads(durum_yolu.read_text(encoding="utf-8"))
        durum.pop("orta_basladi")
        durum_yolu.write_text(json.dumps(durum), encoding="utf-8")
        self.sayfalar["https://haber.test/feed"] = rss(
            ("İzmir Büyükşehir Belediyesi 90 Zabıta Memuru Alacak: 65 KPSS ile Başvuru", "https://haber.test/izmir", ""),
            ("İBB 40 Zabıta Memuru Alacak! 60 KPSS ile", "https://haber.test/ibb", ""))
        tara.calistir()
        orta = [b for b in self.bildirimler if "Ortaöğretim" in b[0][1]]
        self.assertEqual(len(orta), 1)
        self.assertIn("takibi başladı: 1 açık ilan", orta[0][0][1])
        self.assertIn("İBB 40", orta[0][0][2])
        self.assertNotIn("İzmir", orta[0][0][2])


class YenidenTarama(Taban):
    """ayar.analiz_surumu artınca görülüp kaydedilmemiş ilanlar yeniden değerlendirilir; bildirim göndermez, yinelenmez."""
    def setUp(self):
        super().setUp()
        self.ayar({**AYAR, "orta_bildirimi": True, "analiz_surumu": 1,
                   "profiller": [{"id": "orta", "ad": "Ortaöğretim", "isci_dahil": True, "egitim": "ortaogretim"}],
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""),
                                                       ("Kamu Üniversitesine 60 KPSS Puanla En Az Lise Personel Alımı", "https://haber.test/1", ""))
        tara.calistir()
        self.bildirimler.clear()

    def test_kayitli_ilan_yinelenmez_ve_kaydedilmemis_ilan_bildirimsiz_eklenir(self):
        durum_yolu = self.veri / "durum.json"
        durum = json.loads(durum_yolu.read_text(encoding="utf-8"))
        eski_say = len(self.ilanlar()["ilanlar"])
        # Eski kural "Jaguar" ilanını da, aşağıdaki ilanı da görmüş ama kaydetmemişti
        durum["gorulen"][tara.kisa_id("https://haber.test/2")] = "2026-10-08"
        durum["gorulen"]["t:" + tara.kisa_id(tara.analiz.fold("Marmara Üniversitesi 63 Sözleşmeli Personel Alacak: Lise Mezunu Büro Personeli")[:90])] = "2026-10-08"
        durum_yolu.write_text(json.dumps(durum), encoding="utf-8")
        self.ayar({**AYAR, "orta_bildirimi": True, "analiz_surumu": 2,
                   "profiller": [{"id": "orta", "ad": "Ortaöğretim", "isci_dahil": True, "egitim": "ortaogretim"}],
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Jaguar yeni model tanıttı", "https://haber.test/0", ""),
            ("Kamu Üniversitesine 60 KPSS Puanla En Az Lise Personel Alımı", "https://haber.test/1", ""),
            ("Marmara Üniversitesi 63 Sözleşmeli Personel Alacak: Lise Mezunu Büro Personeli", "https://haber.test/2", ""))
        tara.calistir()
        kayitlar = self.ilanlar()["ilanlar"]
        self.assertEqual(len(kayitlar), eski_say + 1)                       # eskisi yinelenmedi, yenisi eklendi
        self.assertEqual(sorted(i["url"] for i in kayitlar).count("https://haber.test/1"), 1)
        self.assertEqual(self.bildirimler, [])                              # yeniden değerlendirme bildirim göndermez
        self.assertEqual(json.loads(durum_yolu.read_text(encoding="utf-8"))["analiz_surumu"], 2)
        tara.calistir()
        self.assertEqual(len(self.ilanlar()["ilanlar"]), eski_say + 1)

    def test_eski_kayitlara_egitim_ve_orta_bayragi_eklenir(self):
        d = self.ilanlar()
        for i in d["ilanlar"]:
            i["gercekler"].pop("egitim", None)
            i.pop("orta_kpss", None)
        (self.veri / "ilanlar.json").write_text(json.dumps(d), encoding="utf-8")
        tara.calistir()
        kayit = [i for i in self.ilanlar()["ilanlar"] if i["url"] == "https://haber.test/1"][0]
        self.assertEqual(kayit["gercekler"]["egitim"], ["ortaogretim"])
        self.assertTrue(kayit["orta_kpss"])


class HatirlatmaMantigi(unittest.TestCase):
    def bul(self, gun, gonderilen=()):
        return tara.hatirlatma_bul({"hatirlatmalar": [HAT]}, dt.date.fromisoformat(gun), set(gonderilen))

    def test_profile_ozel_hatirlatma_yalniz_ilgili_profile_gider(self):
        ayar = {"hatirlatmalar": [{**HAT, "profiller": ["bio", "ceei"]}]}
        bugun = dt.date.fromisoformat("2026-12-17")
        self.assertEqual(len(tara.hatirlatma_bul(ayar, bugun, set(), "bio")), 1)
        self.assertEqual(tara.hatirlatma_bul(ayar, bugun, set(), "orta"), [])
        self.assertEqual(len(tara.hatirlatma_bul(ayar, bugun, set())), 1)              # profil verilmezse süzülmez

    def test_esikler(self):
        self.assertEqual(self.bul("2026-12-02"), [])                                    # 15 gün kala: henüz değil
        b = self.bul("2026-12-03")[0]
        self.assertEqual(b[1], "📅 Deneme dönemi: 14 gün kaldı")
        self.assertIn("17.12.2026 – 24.12.2026", b[2])
        self.assertIn("Biyomedikal", b[2])
        self.assertEqual(b[3], "https://osym.test/")
        self.assertEqual(self.bul("2026-12-14")[0][1], "📅 Deneme dönemi: 3 gün kaldı")
        self.assertEqual(self.bul("2026-12-17")[0][1], "📅 Deneme dönemi: başladı")
        self.assertEqual(self.bul("2026-12-20")[0][1], "📅 Deneme dönemi: başladı")       # dönem sürerken de (bir kez)
        self.assertEqual(self.bul("2026-12-25"), [])                                    # bitti

    def test_ayni_esik_bir_kez(self):
        anahtarlar = self.bul("2026-12-03")[0][0]
        self.assertEqual(self.bul("2026-12-03", anahtarlar), [])
        self.assertEqual(self.bul("2026-12-10", anahtarlar), [])                        # 14 gün eşiği tamam, 3 gün henüz yok

    def test_kacan_esikler_tek_bildirim(self):
        b = self.bul("2026-12-15")                                                      # 2 gün kala, hiç gönderilmemiş
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0][1], "📅 Deneme dönemi: 2 gün kaldı")
        self.assertEqual(len(b[0][0]), 2)                                               # 14 ve 3 gün eşikleri de işaretlenir
        self.assertEqual(self.bul("2026-12-16", b[0][0]), [])


class Hatirlatma(Taban):
    def setUp(self):
        super().setUp()
        self.saat = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)
        self.yama = mock.patch.object(tara, "simdi_al", side_effect=lambda: self.saat)
        self.yama.start()
        self.ayar({**AYAR, "hatirlatmalar": [HAT], "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))

    def tearDown(self):
        self.yama.stop()
        super().tearDown()

    def gun(self, g):
        self.saat = dt.datetime.fromisoformat(g + "T09:00:00+00:00")
        self.bildirimler.clear()
        tara.calistir()
        return [(a[1], k) for a, k in self.bildirimler]

    def test_takvim_boyunca(self):
        self.assertEqual(self.gun("2026-12-02"), [])
        b = self.gun("2026-12-03")
        self.assertEqual([x[0] for x in b], ["📅 Deneme dönemi: 14 gün kaldı"])
        self.assertEqual(b[0][1]["oncelik"], 4)
        self.assertEqual(self.gun("2026-12-03"), [])                                    # aynı gün ikinci tarama: sessiz
        self.assertEqual(self.gun("2026-12-10"), [])
        self.assertEqual([x[0] for x in self.gun("2026-12-14")], ["📅 Deneme dönemi: 3 gün kaldı"])
        self.assertEqual([x[0] for x in self.gun("2026-12-17")], ["📅 Deneme dönemi: başladı"])
        self.assertEqual(self.gun("2026-12-18"), [])
        self.assertEqual(self.gun("2026-12-25"), [])

    def test_durum_kalici(self):
        self.gun("2026-12-03")
        durum = json.loads((self.veri / "durum.json").read_text(encoding="utf-8"))
        self.assertEqual(len(durum["hatirlatma"]), 1)

    def test_konu_yoksa_gonderilmez_ve_isaretlenmez(self):
        self.saat = dt.datetime(2026, 12, 3, 9, 0, tzinfo=dt.timezone.utc)
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": ""}):
            tara.calistir()
        self.assertEqual(self.bildirimler, [])
        self.assertEqual(self.gun("2026-12-03")[0][0], "📅 Deneme dönemi: 14 gün kaldı")   # konu gelince yine gönderilir

    def test_gonderim_hatasinda_isaretlenmez(self):
        self.saat = dt.datetime(2026, 12, 3, 9, 0, tzinfo=dt.timezone.utc)
        with mock.patch.object(tara, "ntfy_gonder", side_effect=OSError("ağ yok")):
            tara.calistir()
        self.assertEqual(self.gun("2026-12-03")[0][0], "📅 Deneme dönemi: 14 gün kaldı")   # bir sonraki taramada tekrar denenir

    def test_hatirlatma_ayari_sayfaya_yansir(self):
        tara.calistir()
        d = self.ilanlar()
        self.assertEqual(d["ayar"]["hatirlatmalar"][0]["ad"], "Deneme dönemi")


class IzlenenKurum(Taban):
    def setUp(self):
        super().setUp()
        self.ayar({**AYAR, "izlenen": {"kurumlar": ["Avcılar"], "belediye_illeri": ["İstanbul"]},
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        tara.calistir()
        self.bildirimler.clear()

    def test_izlenen_kurum_toplu_olsa_da_bildirilir(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Avcılar Belediyesi 20 personel alacak", "https://haber.test/1", ""),
            ("Kocaeli Belediyesi 20 personel alacak", "https://haber.test/2", ""))
        tara.calistir()
        self.assertEqual(len(self.bildirimler), 1)
        (konu, baslik, mesaj), kw = self.bildirimler[0]
        self.assertEqual(baslik, "🏛️ İzlediğin kurumda ilan")
        self.assertEqual(kw["tikla"], "https://haber.test/1")
        kayit = {i["url"]: i for i in self.ilanlar()["ilanlar"]}
        self.assertTrue(kayit["https://haber.test/1"]["izlenen"])
        self.assertNotIn("izlenen", kayit["https://haber.test/2"])

    SILE = ("Şile Belediyesi 6 Memur Alacak! Ön Lisans ve Lisans 65 KPSS ile Başvurabilecek", "https://haber.test/40", "")

    def test_profil_secret_varsa_puani_yetmeyen_izlenen_ilan_bildirilmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(self.SILE)
        with mock.patch.dict(os.environ, {"PROFIL_JSON": json.dumps({"dogum_yili": 1988, "puanlar": {"P3": 63.9}})}):
            tara.calistir()
        self.assertEqual(self.bildirimler, [])
        kayit = self.ilanlar()["ilanlar"][0]
        self.assertEqual(kayit["gercekler"]["genel_puanlar"], [65])          # sayfada "Elenenler"e düşecek (puan sayfada karşılaştırılır)
        self.assertNotIn("63.9", (self.veri / "ilanlar.json").read_text(encoding="utf-8"))

    def test_profil_secret_yoksa_bildirilir_ama_esik_mesajda_gorunur(self):
        self.sayfalar["https://haber.test/feed"] = rss(self.SILE)
        tara.calistir()
        self.assertEqual(len(self.bildirimler), 1)
        (konu, baslik, mesaj), kw = self.bildirimler[0]
        self.assertIn("KPSS taban ≥ 65", mesaj)
        self.assertNotIn("etiketler", kw)                                    # başlıkta emoji var, etiket çift emoji yapardı

    def test_zabita_ilaninda_yas_uyarisi(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Üsküdar Belediyesi 15 Memur ve Zabıta Memuru Alacak", "https://haber.test/41", ""))
        tara.calistir()
        self.assertIn("yaş/fiziki şart olabilir", self.bildirimler[0][0][2])

    def test_eski_kayitlarin_gercekleri_tazelenir(self):
        d = self.ilanlar()
        yakin = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        taban = {"nedenler": [], "elendi": [], "tarih": None, "seviye": "belediye", "ilk_gorulme": yakin,
                 "gercekler": {"kpss_durum": "belirsiz", "kpss_yillari": [], "puan_turleri": {}, "genel_puanlar": [],
                               "yas_siniri": None, "iller": [], "ehliyet": False, "bolumler": []}}
        d["ilanlar"] = [{**taban, "id": "e1", "baslik": self.SILE[0], "url": "https://news.google.com/rss/articles/e1",
                         "kaynak": "Google Haberler: belediye memur alımı"}]
        (self.veri / "ilanlar.json").write_text(json.dumps(d), encoding="utf-8")
        tara.calistir()
        self.assertEqual([i for i in self.ilanlar()["ilanlar"] if i["id"] == "e1"][0]["gercekler"]["genel_puanlar"], [65])

    def test_izlenen_kurumda_baska_meslek_bildirilmez_ama_kaydi_isaretlenir(self):
        self.ayar({**AYAR, "izlenen": {"kurumlar": ["Avcılar"], "belediye_illeri": ["İstanbul"]},
                   "profiller": [{"id": "bio", "ad": "Biyomedikal"}],
                   "gizle": {"brans": ["veteriner", "hekim"], "isci": ["zabıta", "temizlik"]},
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Avcılar Belediyesi veteriner hekim alacak, KPSS", "https://haber.test/50", ""),
            ("Avcılar Belediyesi 15 zabıta memuru alacak", "https://haber.test/51", ""),
            ("Avcılar Belediyesi 20 memur alacak", "https://haber.test/52", ""))
        tara.calistir()
        self.assertEqual([k["tikla"] for _, k in self.bildirimler], ["https://haber.test/52"])
        kayit = {i["url"]: i for i in self.ilanlar()["ilanlar"]}
        self.assertEqual(kayit["https://haber.test/50"]["ilgisiz"], ["bio"])
        self.assertNotIn("ilgisiz", kayit["https://haber.test/52"])

    def test_gizle_listesi_degisince_eski_kayitlar_guncellenir(self):
        self.ayar({**AYAR, "profiller": [{"id": "bio", "ad": "Biyomedikal"}], "gizle": {"brans": ["veteriner"], "isci": []},
                   "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        d = self.ilanlar()
        yakin = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        taban = {"nedenler": [], "elendi": [], "tarih": None, "kaynak": "x", "seviye": "belediye", "ilk_gorulme": yakin,
                 "gercekler": {"kpss_durum": "belirsiz", "kpss_yillari": [], "puan_turleri": {}, "genel_puanlar": [],
                               "yas_siniri": None, "iller": [], "ehliyet": False, "bolumler": []}}
        d["ilanlar"] = [{**taban, "id": "g1", "baslik": "Belediye veteriner alacak", "url": "https://x/g1"}]
        (self.veri / "ilanlar.json").write_text(json.dumps(d), encoding="utf-8")
        tara.calistir()
        self.assertEqual([i for i in self.ilanlar()["ilanlar"] if i["id"] == "g1"][0]["ilgisiz"], ["bio"])

    def test_izlenen_kurum_elenmisse_bildirilmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Avcılar Belediyesi 2024 KPSS ile personel alacak", "https://haber.test/3", ""))
        tara.calistir()
        self.assertEqual(self.bildirimler, [])


class ProfilVeBelediye(Taban):
    def setUp(self):
        super().setUp()
        self.ayar({**AYAR, "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}],
                   "profiller": [{"id": "bio", "ad": "Biyomedikal"},
                                 {"id": "ceei", "ad": "ÇEEİ", "anahtarlar": ["çalışma ekonomisi", "iş müfettişi"]}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        tara.calistir()
        self.bildirimler.clear()

    def test_belediye_ve_profil_ilanlari_saklanir_ama_bildirilmez(self):
        self.sayfalar["https://haber.test/feed"] = rss(
            ("Esenyurt Belediyesi 40 işçi alacak", "https://haber.test/1", ""),
            ("Bakanlık 100 iş müfettişi yardımcısı alacak", "https://haber.test/2", ""),
            ("Belediye ihale ilanı: mal alımı", "https://haber.test/3", ""))
        tara.calistir()
        kayit = {i["url"]: i for i in self.ilanlar()["ilanlar"]}
        self.assertEqual(kayit["https://haber.test/1"]["seviye"], "belediye")
        self.assertEqual((kayit["https://haber.test/2"]["seviye"], kayit["https://haber.test/2"]["profiller"]), ("profil", ["ceei"]))
        self.assertNotIn("https://haber.test/3", kayit)
        self.assertEqual(self.bildirimler, [])                       # bu kategoriler sayfada görünür, bildirim göndermez

    def test_profil_ayari_sayfaya_yansir(self):
        self.assertEqual([p["id"] for p in self.ilanlar()["ayar"]["profiller"]], ["bio", "ceei"])

    def test_eski_belediye_ilanlari_duser_ama_lisans_ve_muhendis_kalir(self):
        d = self.ilanlar()
        taban = {"nedenler": [], "elendi": [], "tarih": None, "kaynak": "x",
                 "gercekler": {"kpss_durum": "belirsiz", "kpss_yillari": [], "puan_turleri": {}, "genel_puanlar": [],
                               "yas_siniri": None, "iller": [], "ehliyet": False, "bolumler": []}}
        d["ilanlar"] = [{**taban, "id": "b1", "baslik": "Eski belediye", "url": "https://x/1", "seviye": "belediye", "ilk_gorulme": "2026-06-01T00:00:00Z"},
                        {**taban, "id": "l1", "baslik": "Eski lisans", "url": "https://x/2", "seviye": "lisans", "ilk_gorulme": "2026-06-01T00:00:00Z"}]
        (self.veri / "ilanlar.json").write_text(json.dumps(d), encoding="utf-8")
        tara.calistir()
        kalan = {i["id"] for i in self.ilanlar()["ilanlar"]}
        self.assertNotIn("b1", kalan)
        self.assertIn("l1", kalan)


class YazmaSikligi(Taban):
    """Önemsiz (belediye/toplu) ilanlar veri dosyasını en fazla 6 saatte bir yazdırır; önemliler hemen."""

    def setUp(self):
        super().setUp()
        self.yama2 = mock.patch.object(tara, "YAZMA_ARALIGI_SAAT", 6)
        self.yama2.start()
        self.saat = dt.datetime(2026, 11, 1, 9, 0, tzinfo=dt.timezone.utc)
        self.yama3 = mock.patch.object(tara, "simdi_al", side_effect=lambda: self.saat)
        self.yama3.start()
        self.ayar({**AYAR, "kaynaklar": [{"ad": "Deneme RSS", "tur": "rss", "url": "https://haber.test/feed"}]})
        self.sayfalar["https://haber.test/feed"] = rss(("Jaguar yeni model tanıttı", "https://haber.test/0", ""))
        tara.calistir()

    def tearDown(self):
        self.yama3.stop()
        self.yama2.stop()
        super().tearDown()

    def calistir(self, saat_ekle, *ogeler):
        self.saat += dt.timedelta(hours=saat_ekle)
        self.sayfalar["https://haber.test/feed"] = rss(*ogeler)
        tara.calistir()
        return {i["url"] for i in self.ilanlar()["ilanlar"]}

    def test_onemsiz_ilan_hemen_yazilmaz_sonra_yazilir(self):
        bel = ("Esenyurt Belediyesi 40 işçi alacak", "https://haber.test/1", "")
        self.assertNotIn("https://haber.test/1", self.calistir(3, bel))     # 3 saat: bekle
        self.assertIn("https://haber.test/1", self.calistir(4, bel))        # 7 saat: yazıldı

    def test_onemli_ilan_hemen_yazilir(self):
        self.assertIn("https://haber.test/2", self.calistir(
            1, ("Hastane KPSS ile sözleşmeli biyomedikal mühendisi alacak", "https://haber.test/2", "")))

    def test_izlenen_ya_da_lisans_hemen_yazilir(self):
        self.assertIn("https://haber.test/3", self.calistir(
            1, ("DHMİ 12 Personel Alımı Yapacak! Herhangi Bir Lisans Mezununa Memur Kadrosu Açıldı", "https://haber.test/3", "")))


class BelediyeGurultusu(unittest.TestCase):
    def test_personelle_ilgisiz_belediye_haberleri_elenir(self):
        import analiz as a
        ayar = {"kpss_yillari": [2026], "engelli_iller": []}
        for b in ["Adana Büyükşehir Belediyesi Koyun Keçi Karma Yemi Alımı", "Belediye otobüs alımı yapacak",
                  "Belediye arsa alımı için ihale açtı", "Belediye başkanı konuştu"]:
            self.assertIsNone(a.degerlendir(b, "", ayar, None, 2026), b)
        self.assertEqual(a.degerlendir("Milas Belediyesi 48 Personel Alacak! Başvurular Başladı", "", ayar, None, 2026)["seviye"], "belediye")


if __name__ == "__main__":
    unittest.main()
