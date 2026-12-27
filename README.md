# telegram-worker

Telegram kanallarındaki videoları **cihaz diskine geçici dosya kaydetmeden** doğrudan kendi Telegram kanalınıza kopyalayan, Linux sunucular için **Docker Compose** tabanlı 7/24 çalışan terminal aracı ve opsiyonel **Telegram yönetim botu**.

> **Paylaşım, iletme ve indirmenin yasak olduğu (içerik korumalı / `noforwards`) kanallarda da sorunsuz çalışır.**  
> Korumalı kanallardaki videoları bilgisayarınıza veya sunucu diskine indirmeden, yalnızca RAM üzerinden **512 KiB**’lık parçalar halinde doğrudan hedef kanalınıza aktarır. Korumasız kanallarda ise sıfır trafikle anında sunucu-içi kopyalama yapar.

---

## Öne Çıkan Özellikler

- **Paylaşım ve indirme yasaklı kanallarda tam destek**: İçerik koruması (`noforwards`) açık olan kanallardaki videoları orijinal çözünürlüğü, süresi, kapak görüntüsü (thumbnail) ve açıklamasıyla (caption) birlikte hedef kanalınıza kopyalar.
- **Sıfır-disk 4×4 paralel boru hattı mimarisi**: Korumalı kanallarda dahi diske geçici video dosyası yazmaz; 4 paralel indirme + 4 paralel 512 KiB yükleme boru hattıyla yüksek aktarım hızı sunarken 500 MB–4 GB büyüklüğündeki videolarda bile yalnızca **~4.6 MB sabit RAM** tüketir ve her aktarımın `MB/sn` hızını loglar.
- **7/24 arka planda çalışma (Docker Compose)**: Terminal uygulamasından **Güvenli çıkış** yaptığınızda veya SSH bağlantınız koptuğunda tüm aktif workerlar arka planda çalışmaya devam eder.
- **Opsiyonel Telegram Yönetim Botu & Hata Bildirimleri**:
  - İlk kurulumda veya sonradan **`[6] Telegram yönetim botu ayarları`** üzerinden `@BotFather` tokenı ile eklenebilir.
  - Otomatik olarak **yalnızca kendi Telegram hesabınızın ID’sine kilitlenir**; başka kullanıcılar bota erişemez.
  - Telefondan butonlarla yeni worker ekleyebilir, workerları görüntüleyip duraklatabilir/silebilir ve logları okuyabilirsiniz.
  - Video aktarım hatası, kanal çözümleme hatası, hız sınırı (`FloodWait`) veya geçmiş tarama tamamlandığında anında bot sohbetine (veya seçtiğiniz ayrı bir bildirim kanalına) bildirim gönderir.
- **İsteğe bağlı blur / spoiler kaldırma**: Blurlu (`spoiler`) videolara sahip kanallardan kopyalama yaparken worker bazında blur’u kaldırmayı veya korumayı seçebilirsiniz; korumasız kanallarda sıfır trafikle anında, korumalı kanallarda sıfır-disk akışla uygulanır.
- **Çoklu worker yönetimi & canlı ekran**:
  - **Yeni worker ekle**: Bağlı Telegram hesabındaki tüm kanalları/grupları listeler (arama sonrası önceki listeyi temizleyerek yalnızca son sonuçları gösterir); önce kaynak kanalı, sonra yazma yetkinizin olduğu hedef kanalı seçmenizi ister.
  - **Workerları görüntüle & yönet**: Aktarım sürerken **2 saniyede bir otomatik canlı yenilenen** tablo ve üst durum kartı; worker’ı durdurmadan `a` ile ad değiştirme, `p` ile duraklat/devam ettir ve `l` ile worker logları.
  - **Worker sil**: Seçilen worker’ı anında durdurur ve kaldırır.
- **Esnek kopyalama modları**:
  - **Geçmiş + Yeni videolar**: Kanaldaki eski videoları baştan sona sırayla aktarır, ardından yeni gelen videoları canlı takip eder.
  - **Sadece yeni gelen videolar**: Kanalı canlı izler, yeni video paylaşıldıkça anında kopyalar.
  - **Sadece geçmiş videolar**: Tek seferlik arşiv aktarımı yapar.
- **Kaldığı yerden devam ve mükerrer koruma**: Sunucu veya konteyner yeniden başlasa bile kopyalanan video ID’leri SQLite veritabanında tutulduğu için aynı video tekrar gönderilmez.
- **Türkçe & İngilizce dil desteği**: `startcli.sh` ana menüsündeki **`[7] Dil / Language`** seçeneğiyle (ve ilk kurulumda) Türkçe ve İngilizce arasında anında geçiş yapılabilir; seçim SQLite’a kaydedilir ve CLI, arka plan servisi ile Telegram yönetim botunu eşzamanlı günceller.
- **Güzel ve sade terminal arayüzü**: `startcli.sh` üzerinden renkli, tablolu, etkileşimli yönetim ekranı.

---

## Gereksinimler

- **Linux sunucu** (Ubuntu / Debian / CentOS vb. — 1 GB RAM’li sunucularda bile rahatça çalışır)
- **Docker** ve **Docker Compose** (`docker compose version` çalışır durumda olmalı)
- Kendi Telegram hesabınız için **API ID** ve **API Hash** (ücretsiz, 1 dakikada alınır):
  1. [https://my.telegram.org](https://my.telegram.org) adresine gidin ve telefon numaranızla giriş yapın.
  2. **API development tools** menüsüne girip yeni bir uygulama oluşturun.
  3. Ekranda verilen `App api_id` ve `App api_hash` değerlerini not alın.

---

## Kurulum

### Yöntem 1: Hazır Release ZIP ile Kurulum (Önerilen)

```bash
curl -LO https://github.com/alpperen09/telegram-worker/releases/download/v0.4/telegram-worker-v0.4.zip
unzip telegram-worker-v0.4.zip
cd telegram-worker
chmod +x startcli.sh
./startcli.sh
```

### Yöntem 2: Git ile Kurulum

```bash
git clone https://github.com/alpperen09/telegram-worker.git
cd telegram-worker
chmod +x startcli.sh
./startcli.sh
```

> `./startcli.sh` ilk çalıştırmada Docker imajını otomatik derler, `tgworker` arka plan servisini başlatır ve yönetim ekranını açar.

---

### Ubuntu / EC2 üzerinde mevcut kurulumu güncelleme

Python 3.12 ve Telethon oturum biçimi korunur. Compose, sunucudaki `./data` dizinini doğrudan bağlar. Aynı dizini kullanan ikinci bir güncel daemon, oturumu açmadan çıkar. Önceki sürümlerde bu kilit bulunmadığından geçişte eski servisi mutlaka durdurun.

1. Yeni kaynak kodunu ayrı bir dizinde hazırlayın. İmajı önceden `docker build -t tgworker-upgrade:local .` ile derleyin. `data` dizinini imaja veya Git'e eklemeyin.
2. Eski kurulumda aktif aktarım olmadığını kontrol edin. `docker compose stop -t 60 tgworker` çalıştırın ve `docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' tgworker` çıktısının `exited 0` olduğunu doğrulayın.
3. Yeni servis kapalıyken eski kodu ve tüm `data` dizinini yalnızca sizin erişebildiğiniz ayrı bir dizine yedekleyin. SQLite yardımcı dosyalarını da saklayın. Telegram oturum dosyası ve bot bilgileri gizlidir.
4. Eski dizinde yalnızca uygulama ve kurulum dosyalarını güncelleyin. `data` yerinde kalsın. `docker compose up -d --build` çalıştırın. `./startcli.sh` üzerinden hesabı, worker durumlarını ve kopya sayılarını kontrol edin. Kurulum ekranı beklenmedik şekilde açılırsa oturumu sıfırlamadan önce veri bağlantısını kontrol edin.

**Boşta kaynak kullanımı** — Worker'lar yeni mesaj beklerken kuyrukta uyur. Yönetim botu Telegram'dan tek istekte 50 saniyeye kadar yanıt bekler. Komut geldiğinde bekleme hemen sona erer. Başlangıç, kanal listeleme ve aktarım sonrasında 15 saniyelik sakin dönemde kullanılmayan bellek bir kez temizlenir. Sürekli çalışan bir temizlik döngüsü yoktur.

Testleri sahte Telegram istemcisi ve geçici veritabanıyla çalıştırmak için proje dizininde şu komutları kullanın.

```bash
docker build -t tgworker-test:local .
docker run --rm --network none -v "$PWD/tests:/tests:ro" tgworker-test:local python -m unittest discover -s /tests -v
```

## Kullanım

### 1. İlk Kurulum (Yalnızca İlk Seferde)
`./startcli.sh` çalıştırıldığında Telegram oturumu henüz açılmamışsa kurulum sihirbazı otomatik başlar:
1. `Telegram API ID` ve `Telegram API Hash` bilgilerinizi girin.
2. Uluslararası formatta telefon numaranızı girin (örn. `+905551112233`).
3. Telegram uygulamanıza gelen doğrulama kodunu girin (hesabınızda İki Adımlı Doğrulama / 2FA açıksa şifrenizi de soracaktır).
4. İsteğe bağlı olarak hemen ardından **Telegram Yönetim Botu** tokenınızı ekleyebilir veya atlayıp sonradan ana menüden ekleyebilirsiniz.
5. Giriş tamamlandığında oturum sunucudaki `./data/` klasörüne kaydedilir; sonraki açılışlarda tekrar sorulmaz.

### 2. Yeni Worker Ekleme
Ana menüden **`[1] Yeni worker ekle`** seçeneğini seçin:
1. **Kaynak kanal seçimi**: Hesabınızdaki kanallar ve gruplar listelenir (`🔒 Korumalı` / `Açık` etiketiyle). Numara yazarak seçebilir veya metin yazarak hızlıca filtreleyebilirsiniz.
2. **Hedef kanal seçimi**: Videoların kopyalanacağı, gönderim yetkinizin bulunduğu kanallar veya **Kayıtlı Mesajlar** listelenir.
3. **Kopyalama modu, açıklama (caption) ve blur/spoiler ayarı**:
   - `Geçmiş + Yeni`, `Sadece Yeni` veya `Sadece Geçmiş` modunu seçin.
   - Orijinal video açıklamasının (caption) korunup korunmayacağını ve blurlu (`spoiler`) videolardaki bulanıklığın kaldırılıp kaldırılmayacağını belirleyin.
4. Onayladığınız anda worker arka planda çalışmaya başlar.

### 3. Workerları Görüntüleme, Duraklatma ve Silme
- **`[2] Workerları görüntüle & yönet`**: Tüm workerların durumunu, aktarılan/hatalı video sayısını ve anlık yüzde ilerlemesini gösterir. Aynı ekrandan `r` ile yenileyebilir, `p` ile worker duraklatıp devam ettirebilir, `a` ile worker adını durdurmadan değiştirebilir, `l` ile worker loglarını inceleyebilirsiniz.
- **`[3] Worker sil`**: İstediğiniz worker’ı ID’sini girerek anında durdurup silebilirsiniz.
- **`[4] Logları görüntüle`**: Sistem ve aktarım loglarını renkli tablo olarak izlersiniz.
- **`[7] Dil / Language`**: Türkçe ve İngilizce arayüz dili arasında anında geçiş yapabilirsiniz (CLI, servis ve Telegram yönetim botu birlikte güncellenir).

### 4. Telegram Yönetim Botu Kurulumu (Opsiyonel)
Telefondan SSH açmadan worker yönetmek ve hata/tamamlanma bildirimleri almak için:
1. Telegram’da `@BotFather` ile `/newbot` yazıp bir **Bot Token** alın.
2. Oluşturduğunuz bota girip bir kez **`/start`** tuşuna basın *(ayrı bir bildirim kanalı kullanacaksanız botu o kanala yönetici olarak ekleyin)*.
3. `./startcli.sh` ana menüsünden **`[6] Telegram yönetim botu ayarları`** → **`[1] Bot Token ekle / değiştir`** adımlarını izleyin ve **Test bildirimi** ile doğrulayın.

**Bot komutları:** `/start` (ana panel), `/workers` (worker listesi ve kontrol), `/add` (yeni worker ekleme sihirbazı), `/logs` (son loglar), `/status` (sistem durumu).

### 5. Güvenli Çıkış (Arka Planda Çalışmaya Devam Et)
İşiniz bittiğinde ana menüden **`[0] Güvenli çıkış`** seçeneğini seçin (veya `Ctrl+C` yapın):
- Yalnızca terminal yönetim ekranı kapanır.
- Docker Compose içindeki **`tgworker`** servisi, yönetim botu ve tüm aktif workerlar **arka planda kesintisiz çalışmaya devam eder**.
- SSH bağlantınızı güvenle kapatabilirsiniz. Yönetim ekranına tekrar girmek istediğinizde `./startcli.sh` çalıştırmanız yeterlidir.

---

## Yararlı Komutlar

```bash
# Terminal yönetim ekranını aç
./startcli.sh

# Arka plan servisinin durumunu gör
docker compose ps

# Arka plan canlı loglarını takip et
docker compose logs -f

# Servisi yeniden başlat
docker compose restart

# Servisi tamamen durdur
docker compose down
```

---

## Gizlilik ve Güvenlik

- Tüm oturum dosyaları (`session.session`), API bilgileri, bot tokenı ve worker veritabanı (`state.db`) **yalnızca kendi sunucunuzdaki `./data/` klasöründe** (`chmod 700`) saklanır.
- Yönetim botu yalnızca giriş yapan Telegram hesabının ID’sine yanıt verir; yetkisiz kullanıcıların komutları görmezden gelinir.
- CLI ile arka plan servisi yalnızca yerel Unix soketi (`/app/data/control.sock`) üzerinden haberleşir; dışarıya hiçbir ağ portu açılmaz.
- Üçüncü parti hiçbir sunucu, analitik veya dış servis kullanılmaz.
- Yalnızca erişim ve paylaşım hakkına sahip olduğunuz içerikler için kullanın.

## Lisans

[GNU General Public License v3.0](./LICENSE)
