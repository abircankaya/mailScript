# mailScript (Turkce)

Product ekibi bu projeyi sadece web panelden kullanir; dosya acmasi gerekmez.

## Ne Yapar?

1. Toplu gonderim: `vidy` veya `vidi` iceren mailleri atan kisilere toplu mail yollar.
2. Otomatik cevap: Yeni gelen mailleri periyodik kontrol eder ve otomatik cevap yollar.

## Baslatma

```bash
cd mailScript
python3 mail_web_app.py
```

Tarayicidan acin:
- `http://127.0.0.1:8765`

## Gereksinimler

- Python 3.9+
- IMAP/SMTP erisimi olan bir e-posta hesabi
- Gmail kullaniyorsaniz App Password

## Panelde Nereye Ne Yazilir?

1. `Hesap ve Filtre Ayarlari`
- `Support Mail`: Maillerin geldigi hesap (orn: `ahmet@support.com`)
- `Support Sifre / App Password`: Bu hesabin sifresi
- `Gonderici Mail`: Mailin gidecegi hesap (ayni hesap olabilir)
- `Gonderici Sifre / App Password`: Gonderici sifresi
- `Taranacak Maksimum Mail`: `0` yazarsan tum mailler taranir
- `Anahtar Kelimeler`: `vidy,vidi`
- `Eslesme Modu`: `any` veya `all`

2. `Toplu Gonderim`
- `Mail Konusu`: Toplu mail konusu
- `Toplu Mail Icerigi (Duz Metin)`: Gondermek istediginiz metin

3. `Otomatik Cevap`
- `Mail Konusu`: Otomatik cevap konusu
- `Otomatik Cevap Icerigi (Duz Metin)`: Otomatik cevap metni
- `Tarama Araligi (sn)`: Ornek `60`

## Butonlar

- `Ayarlari Kaydet`: Sadece ayarlari kaydeder
- `Hedefleri Listele (Gonderimsiz)`: Sadece liste, gonderim yok
- `Kendime Test Gonder`: Tek adrese test
- `Listedekilere Test Gonder`: Ekrandaki hedef listeye test gonderimi yapar (durum dosyasi yazilmaz)
- `Toplu Gonder`: Filtreye uyanlara toplu gonderim
- `Excele Aktar`: Son `Hedefleri Listele` sonucunu `.xlsx` olarak indirir
- `Tek Sefer Calistir`: Otomatik cevabi bir kere calistir
- `Oto Cevap Baslat`: Surekli otomatik cevap
- `Oto Cevap Durdur`: Otomatik cevap dongusunu durdur
- `Hedef Liste (Duzenlenebilir)`: Listede her adresin yanindaki `X` ile istemedigin adresi kaldirir
- `Kaldirilanlari Sifirla`: Manuel kaldirma listesini temizler

Not:
- Panelde yaptiginiz degisiklikler otomatik kaydedilir.
- Sistem uyumlulugu icin arka planda `.env` ve template dosyalari da otomatik guncellenir.
- Kayitlar ve durum bilgisi ekranda otomatik guncellenir (manuel yenileme gerekmez).
- `Excele Aktar` butonunu kullanmadan once en az bir kez `Hedefleri Listele` calistirin.
- `X` ile kaldirilan adresler sonraki tarama ve toplu gonderimde otomatik dislanir.
- Gonderimler HTML yerine yalnizca duz metin olarak yapilir.

## Lisans

MIT
