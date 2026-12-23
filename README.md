# LoL History — Oyuncu Karşılaşma ve Canlı Lobi Takip

League of Legends için kalıcı **PUUID** kimlik takibine dayanan kişisel karşılaşma arşivi ve gerçek zamanlı **Canlı Oyun Lobi Tarayıcısı**.

## Özellikler

- **Kalıcı PUUID Kimlik & Eski Nick Geçmişi:** Oyuncular değişmeyen `puuid` değerleriyle saklanır. Nick değiştirseler bile en güncel `Riot ID` gösterilir, eski nickler `player_aliases` tablosunda korunur ve aramada bulunur (Türkçe/Unicode aksansız arama dahil, örn. `quetzal` -> `Quetzälcoatl`).
- **Ters Kronolojik Backfill Güvenliği:** 1000+ maçlık sayfalama (`start` + `endTime` cursor rollover) desteklenir. Eski maçlar indirilirken güncel Riot ID hiçbir zaman eski nickle ezilmez.
- **Rate Limit Yönetimi:** Ücretsiz Development API Key limitlerine (20 istek / 1 sn, 100 istek / 2 dk) uyumlu kayan pencere sınırlayıcı, `RIOT_RATE_DELAY=1.25` arka plan beklemesi ve `429 Retry-After` otomatik yeniden deneme.
- **Canlı Oyun Lobi Tarayıcısı (Spectator-v5):**
  - Aktif maçtaysanız Mavi/Kırmızı takım olarak 10 oyuncuyu listeler.
  - Diğer 9 oyuncuyu SQLite arşivinde anında sorgular; daha önce denk geldiğiniz oyuncular için **`N. Karşılaşma`**, **`XG - YM`**, eski nickler ve önceki tüm maç detaylarıyla yüksek görünürlüklü uyarı kartı gösterir.
  - Canlı maçta değilseniz `"Şu an aktif maç bulunamadı"` bilgisini gösterir ve son oynanan yeni maçları otomatik çeker (*incremental sync*).
  - **Son Maç ile Lobi Önizle** butonu ile canlı maçta değilken bile uyarı kartlarını gerçek verilerle test edebilirsiniz.
- **Tüm Zamanlar Tekrar Eden Oyuncular Tablosu:** Arama (güncel + eski nick), mod filtresi (`Ranked`, `Normal`, `ARAM`), ilişki filtresi (`Takım Arkadaşı`, `Rakip`, `Sadece Takım Ark.`, `Sadece Rakip`, `3+ Maç`, `5+ Maç`, `Nick Değiştiren`) ve satır içi genişleyen tam maç geçmişi.
- **Web Arayüzünden API Key Güncelleme:** Süresi dolan Riot API anahtarı doğrudan arayüzden doğrulanıp `.env` dosyasına atomik olarak (`0600`) kaydedilir ve arka plan senkronizasyonu kaldığı yerden devam eder.

## Yerel Kurulum

```bash
git clone https://github.com/anilsolmaz/lol-history.git
cd lol-history

cp .env.example .env
chmod 600 .env
# .env dosyasına RIOT_API_KEY, RIOT_GAME_NAME, RIOT_TAG_LINE, RIOT_PLATFORM değerlerini girin.

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# İsteğe bağlı: tüm geçmiş maçları CLI üzerinden senkron indirmek için
python -m app.backfill

# Uygulamayı başlat (başlangıçta eksik maçlar arka planda otomatik indirilir)
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Tarayıcıda `http://127.0.0.1:8000` adresini açın.

## Production Yayınlama (AWS EC2 + Nginx + Cloudflare SSL)

1. **Cloudflare DNS:** `lolhistory.anilsolmaz.com` için EC2 sunucunuzun IP adresine `A` kaydı ekleyin.
2. **Ortam dosyası:** Sunucuda repoyu `/opt/lol-history` altına klonlayın, `.env` dosyasını oluşturun (`cp .env.example .env && chmod 600 .env`) ve `RIOT_API_KEY` değerini ekleyin.
3. **Uygulamayı başlatın:**
   - **Docker Compose ile (önerilen):**
     ```bash
     chmod +x deploy/deploy.sh
     ./deploy/deploy.sh docker
     ```
   - **Native Python venv + systemd ile:**
     ```bash
     ./deploy/deploy.sh systemd
     ```
   Her iki modda da uygulama yalnızca `127.0.0.1:8085` üzerinde dinler ve SQLite verisi (`./data/lol_history.db`) kalıcı olarak saklanır.
4. **Nginx Reverse Proxy + SSL (`https://lolhistory.anilsolmaz.com`):**
   ```bash
   sudo cp deploy/nginx/lolhistory.anilsolmaz.com.conf /etc/nginx/sites-available/lolhistory.anilsolmaz.com
   sudo ln -sf /etc/nginx/sites-available/lolhistory.anilsolmaz.com /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   sudo certbot --nginx -d lolhistory.anilsolmaz.com
   ```

## Riot API Key Nasıl Güncellenir?

Riot Development API Key her 24 saatte bir yenilenmelidir:

1. **Web Arayüzünden (Önerilen):** Sağ üstteki **"API Key Güncelle"** butonuna tıklayın, yeni `RGAPI-...` anahtarını yapıştırıp **"Doğrula ve Kaydet"** deyin. Anahtar Riot Account-v1 üzerinde doğrulanır, `.env` dosyasına güvenli şekilde yazılır ve senkronizasyon devam eder.
2. **Sunucudan Manuel:** `.env` içindeki `RIOT_API_KEY=` satırını güncelleyip servisi yeniden başlatın (`docker compose restart` veya `sudo systemctl restart lol-history`).

## Testler

```bash
.venv/bin/pytest -v
```
