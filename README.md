# isarama

İŞKUR, Kariyer.net ve LinkedIn ilanlarını tek panelden toplayıp AI ile analiz etmenizi sağlayan iş arama otomasyonu.

## Hızlı Kurulum (GitHub'dan)

### 1) Depoyu klonlayın

```bash
git clone https://github.com/ahgq7/isarama.git
cd isarama
```

### 2) Sanal ortam oluşturun ve aktif edin

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Windows (PowerShell):

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

### 3) Bağımlılıkları kurun

```bash
pip install -r requirements.txt
```

### 4) Uygulamayı çalıştırın

```bash
python main.py
```

Alternatif:

```bash
python -m isarama
```

Panel varsayılan olarak `http://127.0.0.1:8765` adresinde çalışır.

## Gereksinimler

- Python 3.10+
- Google Chrome (kurulu olmalı)
- İnternet bağlantısı
- AI özellikleri için OpenRouter API anahtarı

## İlk Kullanım Akışı

1. Panelde sol taraftan arama kriterlerini girin.
2. `1. Session Oluştur ve Tarayıcıyı Hazırla` butonuna basın.
3. Açılan Chrome penceresinde ilgili platforma giriş yapın (gerekliyse).
4. `2. ... Aramasını Başlat` ile aramayı başlatın.
5. İsterseniz `3` ve `4` adımlarıyla ilan detaylarını toplayın.
6. AI Ayarları bölümünde API anahtarı, model ve CV yükleyin.
7. `5. AI Analiz` ile ilanları puanlatın.
8. İsterseniz `CV ATS Skoru` ile CV için ATS uyumluluk puanı alın.

## Veriler Nerede Tutuluyor?

Tüm session çıktıları ve ayarlar `job_search_data/` klasörüne yazılır.

- Session listesi: `job_search_data/sessions.json`
- Arama sonuçları: `job_search_data/*_session_*.csv`
- Detay çıktıları: `job_search_data/*_details.json` ve `*_details.csv`
- AI analiz çıktıları: `job_search_data/*_analysis.csv`
- AI ayarları: `job_search_data/settings.json`

## Sık Karşılaşılan Sorunlar

### Chrome açılıyor ama sayfa gelmiyor

- Aynı anda çok sayıda Chrome profili/otomasyon penceresi açıksa kapatıp tekrar deneyin.
- Paneli kapatıp yeniden `python main.py` ile başlatın.

### `Too many open files` hatası

- Eşzamanlı analiz sayısını düşürün.
- Gerekirse işletim sistemi dosya limiti (`ulimit -n`) artırılmalıdır.

### Port hatası (`9222` veya `8765`)

- O portu kullanan başka bir süreç varsa kapatın, sonra tekrar başlatın.
