<div align="center">

![Telegram Worker](https://img.shields.io/badge/TELEGRAM_WORKER-229ED9?style=for-the-badge&logo=telegram&logoColor=white)
![Platform](https://img.shields.io/badge/Linux-Docker_Compose-0078D7?style=for-the-badge&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/LICENSE-GPLv3-2EA043?style=for-the-badge&logo=github&logoColor=white)
![Tests](https://img.shields.io/badge/TESTS-11_PASSED-0EA5E9?style=for-the-badge&logo=python&logoColor=white)
![Python](https://img.shields.io/badge/PYTHON-3.12-F97316?style=for-the-badge&logo=python&logoColor=white)
![Version](https://img.shields.io/badge/VERSION-v0.5-F97316?style=for-the-badge&logo=rocket&logoColor=white)

<h3>Telegram Worker • Telegram kanallarında video arşivleme ve canlı aktarım</h3>

<p>
  <a href="#özellikler">Özellikler</a> •
  <a href="#floodwait-koruması-ve-önlemler">FloodWait Koruması</a> •
  <a href="#arayüz-galerisi">Arayüz Galerisi</a> •
  <a href="#kurulum">Kurulum</a> •
  <a href="#kısayollar">Kısayollar</a> •
  <a href="#yönetim-botu">Yönetim Botu</a> •
  <a href="#sık-sorulan-sorular">Sık Sorulan Sorular</a> •
  <a href="#güncelleme">Güncelleme</a> •
  <a href="https://github.com/alpperen09/telegram-worker/releases/download/v0.5/telegram-worker-v0.5.zip">İndir</a>
</p>

<p>
  <strong>Türkçe</strong> &nbsp;|&nbsp; <a href="./README.en.md">English</a>
</p>

<br>

<img src="docs/screenshots/tr/menu.svg" alt="Telegram Worker ana menüsü" width="620">

</div>

---

## Nedir?

**Telegram Worker**, seçtiğiniz kanallardaki videoları kendi kanalınıza veya **Kayıtlı Mesajlar** bölümüne kopyalar. Her worker bir kaynak ile bir hedefi eşleştirir. Örneğin bir kanaldaki eski dersleri arşivlerken başka bir kanalda yalnızca yeni yayınları takip edebilirsiniz.

Servis Docker Compose ile arka planda çalışır. SSH bağlantısını kapatsanız bile aktarımlar sürer. Worker’ları terminalden veya isteğe bağlı Telegram botundan yönetebilirsiniz.

**Kardeş proje · [tgvdownloader](https://github.com/alpperen09/tgvdownloader)** — Telegram Web’de videoları kendiniz seçmek isterseniz bu Chrome uzantısıyla onları tek tek veya toplu olarak bilgisayarınıza indirebilir ya da kendi kanalınıza gönderebilirsiniz.

> [!IMPORTANT]
> Yalnızca erişim ve paylaşım izniniz olan içerikleri aktarın.

---

## Arayüz Galerisi

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/screenshots/tr/progress.svg" alt="Aktarım ilerlemesi" width="100%">
      <br><strong>Canlı durum</strong> — Dosya adı, boyut ve ilerleme
    </td>
    <td align="center" width="50%">
      <img src="docs/screenshots/tr/workers.svg" alt="Worker tablosu" width="100%">
      <br><strong>Worker yönetimi</strong> — Kaynak, hedef ve sayaçlar
    </td>
  </tr>
</table>

_Görseller uygulamanın terminal arayüzünden örnek verilerle üretildi. Büyütmek için görsele tıklayın._

---

## Özellikler

| Aktarım modu | Geçmiş videolar | Yeni videolar |
| --- | :---: | :---: |
| **Geçmiş + Yeni** | ✓ | ✓ |
| **Sadece Yeni** | — | ✓ |
| **Sadece Geçmiş** | ✓ | — |

- **Aktarım yöntemi** — Uygun videolar Telegram içinde kopyalanır. Akış gerektiğinde geçici dosya oluşturmadan 512 KiB parçalarla RAM üzerinden aktarılır: geçmiş taramasında 4×4 paralel boru hattı, canlı dinleme ve telafi aktarımlarında ise `FloodWait` riskini düşürmek için **tek akışlı (1×1 sıralı)** aktarım kullanılır.
- **Tek sıralı çoklu kanal aktarımı** — Aynı anda birden fazla kaynak kanaldan video gelse bile aktarımlar eşzamanlı değil, tek global kilit üzerinden sırayla yapılır; canlı videolarda her aktarım arasında 8–12 sn sakin bekleme uygulanır.
- **Çevrimdışı telafi (Catch-Up)** — `Geçmiş + Yeni` ve `Sadece Yeni` worker’larda hem oluştururken hem aktifken açılıp kapatılabilir. Worker duraklatıldığında veya sunucu kapalıyken gelen yeni videolar açılışta otomatik tespit edilir, yönetim botuyla kaç video bulunduğu bildirilir ve tek akışla sırayla aktarılır.
- **Açıklama ve spoiler** — Her worker için açıklamayı korumayı ve spoiler bulanıklığını kaldırmayı ayrı ayrı seçebilirsiniz.
- **Geçmiş taraması** — SQLite, her worker için tarama konumunu ve kopyalanan mesaj kimliklerini saklar. Yeniden başlatınca tarama kayıtlı konumdan sürer.
- **Canlı takip** — Aktarım sırasında tablo iki saniyede bir yenilenir; sırada bekleyen videolar (`⏳ Sırada bekliyor`) anlık görünür. Hatalar, hız sınırı, telafi ve geçmiş taramasının tamamlanması için bot bildirimi alabilirsiniz.
- **Boşta çalışma** — Worker’lar mesaj kuyruğunda bekler. Bot boşta tek istekte 50 saniyeye kadar bekler ve komut geldiğinde yanıtı hemen alabilir. Aktarımlar durduktan 15 saniye sonra servis kullanılmayan belleği serbest bırakmayı dener.

---

## FloodWait Koruması ve Önlemler

Telegram API hız sınırına (`FloodWaitError`) takılmamak için servis hem yerleşik koruma katmanları içerir hem de sunucu/hesap tarafında bazı pratik kurallara uyulması önerilir.

### Dahili (Otomatik) Korumalar

- **Canlıda tek akışlı (1×1) aktarım** — Canlı dinlenen kanallarda ve çevrimdışı telafi aktarımlarında paralel indirme/yükleme görevleri kapalıdır. Bir 512 KiB parça indirilir, aynı parça yüklenir ve sonraki parçaya geçmeden **0.2 sn** beklenir; kapak görüntüsü (thumbnail) de sırayla yüklenir.
- **Kanallar arası global sıralama** — Aynı anda 2 veya daha fazla kaynak kanaldan video gelse bile aynı anda yalnızca **1 video** aktarılır. Diğer videolar sırayla (`⏳ Sırada bekliyor`) bekler ve hiçbir kanal diğerini kilitlemez.
- **Videolar arası rastgele bekleme (jitter)** — Arka arkaya gelen canlı videolarda her aktarım arasında rastgele **8–12 sn** beklenir. Tekil bir video geldiğinde öncesinde yakın zamanlı aktarım yoksa beklemeden başlar.
- **Otomatik FloodWait bekleme ve ek soğuma** — Telegram hız sınırı dönerse servis gerekli süreyi (600 sn’ye kadar) otomatik bekler, kaldığı parçadan devam eder ve o aktarımın ardından tüm worker’lar için ek **15 sn** soğuma süresi uygular.

Süreleri kendi kullanımınıza göre `docker-compose.yml` içindeki `environment` bölümünden özelleştirebilirsiniz:

| Ortam Değişkeni | Varsayılan | Açıklama |
| --- | :---: | --- |
| `TGWORKER_LIVE_DELAY_MIN` | `8.0` | Canlı videolar arası en az bekleme süresi (saniye) |
| `TGWORKER_LIVE_DELAY_MAX` | `12.0` | Canlı videolar arası en fazla bekleme süresi (saniye) |
| `TGWORKER_LIVE_CHUNK_DELAY` | `0.2` | Canlı tek akışta 512 KiB parçalar arası bekleme (saniye) |
| `TGWORKER_HISTORY_DELAY` | `1.5` | Geçmiş arşiv taramasında videolar arası bekleme (saniye) |
| `TGWORKER_FLOOD_COOLDOWN` | `15.0` | `FloodWait` uyarısından sonra tüm worker’lara eklenen soğuma (saniye) |

### Hesap ve Sunucu (AWS / VPS) İçin Önerilen Önlemler

- **Aynı hesapla paralel başka araç çalıştırmayın** — `FloodWait` limiti telefon numarası/hesap bazlıdır; aynı oturumla eşzamanlı başka bot, script veya toplu indirme aracı çalıştırmak ortak kotayı hızla tüketir.
- **Hesap yaşı ve Telegram Premium** — Yeni açılmış Telegram hesapları hız sınırına çok daha çabuk takılır; eski ve düzenli kullanılan hesaplar ile **Telegram Premium** hesapların indirme/yükleme limitleri belirgin şekilde daha rahattır.
- **Bulut (AWS EC2 / VPS) IP’lerinde sakin aralıklar kullanın** — Veri merkezi IP aralıklarında sabit ve hızlı seri gönderimler daha kolay limite takılır. Yoğun kanallarda `TGWORKER_LIVE_DELAY_MIN` / `MAX` değerlerini 12–20 sn bandına çıkarmak faydalıdır.
- **Geçmiş arşiv taraması ile canlı takibi aynı anda yormayın** — Büyük bir kanalın geçmiş taraması (4×4 hızlı mod) sürerken aynı hesapta çok sayıda yoğun canlı kanal açmak genel kotayı zorlayabilir; önce büyük arşiv taramasını bitirip ardından canlı kanalları yoğunlaştırmak daha güvenlidir.
- **Çok sayıda video birikmişse acele etmeyin** — Çevrimdışı telafi açıldığında biriken videolar otomatik olarak tek akışla ve sakin aralıklarla aktarılır; süreci hızlandırmak için aynı kaynak kanala ikinci bir worker eklemeyin.

---

## Kurulum

Ubuntu veya başka bir Linux sunucusunda Docker ve Docker Compose gerekir. AWS EC2 üzerinde de aynı adımları uygulayın. Yönetim arayüzü yerel Unix soketini kullanır. Uygulama için gelen bağlantı portu açmanız gerekmez.

### 1. Projeyi indirin

```bash
git clone https://github.com/alpperen09/telegram-worker.git tgworker
cd tgworker
chmod +x startcli.sh
./startcli.sh
```

<details>
<summary><strong>Alternatif kurulum • ZIP indir</strong></summary>

```bash
curl -fL https://github.com/alpperen09/telegram-worker/releases/download/v0.5/telegram-worker-v0.5.zip -o telegram-worker.zip
unzip telegram-worker.zip
cd telegram-worker
chmod +x startcli.sh
./startcli.sh
```

</details>

### 2. Telegram hesabını bağlayın

1. [my.telegram.org](https://my.telegram.org) üzerinden **API ID** ve **API Hash** alın.
2. İlk açılışta dili seçin. API bilgilerini ve telefon numaranızı ülke koduyla girin.
3. Telegram doğrulama kodunu ve etkinse iki adımlı doğrulama şifrenizi girin. Bot kurulumunu daha sonraya bırakabilirsiniz.

### 3. İlk worker’ı oluşturun

**[1] Yeni worker ekle** seçeneğini açın. Kanal adını yazarak kaynağı arayın. Ardından paylaşım yetkiniz olan hedefi seçin. Aktarım modunu, açıklama ve spoiler ayarlarını onaylayın. **[2]** ile ilerlemeyi izleyin.

---

## Kısayollar

| Ana menü | İşlem |
| :---: | --- |
| **1** | Worker ekle |
| **2** | Worker’ları izle ve yönet |
| **3** | Worker sil |
| **4** | Logları görüntüle |
| **5** | Telegram hesabı ve API ayarları |
| **6** | Yönetim botunu yapılandır |
| **7** | Türkçe ve İngilizce arasında geçiş yap |
| **0** | Servisi çalışır bırakarak çık |

**Worker ekranında** • **r** yenile • **p** duraklat veya devam et • **t** çevrimdışı telafiyi aç/kapat • **a** ad değiştir • **l** logları aç • **Enter** ana menüye dön

## Yönetim Botu

[@BotFather](https://t.me/BotFather) ile bot oluşturun. Botunuza **/start** gönderin ve **[6]** menüsünden tokenı kaydedin. Test bildirimiyle bağlantıyı kontrol edin. Bot yalnızca bağlı Telegram hesabının komutlarını kabul eder. Bildirimleri ayrı bir kanala yönlendirecekseniz bota orada paylaşım yetkisi verin.

| Komut | İşlev |
| --- | --- |
| `/start` | Ana panel |
| `/workers` | Worker listesi ve yönetim |
| `/add` | Yeni worker sihirbazı |
| `/logs` | Son loglar |
| `/status` | Hesap ve aktarım durumu |

---

## Güncelleme

> [!WARNING]
> `data/` dizini Telegram oturumunu, API bilgilerini ve varsa bot tokenını içerir. Yedekleri gizli tutun. Aynı dizinle iki servis çalıştırmayın.

Git ile kurduysanız önce **[2]** ekranında aktif aktarım olmadığını doğrulayın. Proje dizininde eski servisi durdurun.

```bash
docker compose stop -t 60 tgworker
docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' tgworker
```

Çıktı `exited 0` olduğunda tüm veri dizinini yedekleyin. Yedekleme başarılıysa güncellemeyi başlatın.

```bash
(umask 077 && sudo tar -C "$PWD" -czf - data > "$HOME/tgworker-$(date +%Y%m%d-%H%M%S).tar.gz") &&
git pull --ff-only &&
docker compose up -d --build
```

ZIP kurulumunda aynı durdurma ve yedekleme adımlarını izleyin. Yeni paketi ayrı dizine çıkarın. Mevcut `data/` dizinini koruyarak uygulama dosyalarını güncelleyin ve `docker compose up -d --build` çalıştırın. Her iki yöntemde de `./startcli.sh` ile oturumu, worker durumlarını ve sayaçları kontrol edin.

## Sık Sorulan Sorular

<details>
<summary><strong>SSH bağlantısını kapatırsam aktarım durur mu?</strong></summary>

Hayır. **[0]** ile terminalden çıkabilirsiniz. Servisin durumunu `docker compose ps`, canlı logları `docker compose logs -f` ile izleyin. Servisi tamamen durdurmak için `docker compose down` kullanın.
</details>

<details>
<summary><strong>Güncelleme sonrasında yeniden kod istenirse ne yapmalıyım?</strong></summary>

Hesabı sıfırlamadan önce doğru proje dizininde olduğunuzu kontrol edin. `data/session.session` Telegram oturumunu, `data/state.db` ayarları ve aktarım geçmişini tutar. Compose bu dizini `/app/data` yoluna bağlamalıdır.
</details>

<details>
<summary><strong>Geçici olarak durdurmak istediğim worker’ı silmeli miyim?</strong></summary>

**[2] → p** ile duraklatın. Worker silindiğinde o worker’a ait kopyalama kayıtları da silinir. Yeni oluşturulan worker eski kayıtları devralmaz.
</details>

---

## Sürüm Geçmişi

<details open>
<summary><strong>Güncel</strong> — FloodWait korumalı canlı aktarım ve çevrimdışı telafi</summary>

- Canlı dinlenen kanallarda tek akışlı (1×1 sıralı) aktarım, 8–12 sn rastgele bekleme aralığı ve tüm kaynak kanallar arası tek global sıralama kilidi.
- `Geçmiş + Yeni` ve `Sadece Yeni` worker’lar için açılıp kapatılabilen **Çevrimdışı Telafi (Catch-Up)** sistemi ve sunucu açılışında kaçırılan video sayısı için yönetim botu bildirimi.
- Yeni worker eklerken ve aktif worker’larda CLI (`t`) ve Telegram botu (`🔄 Telafi Aç/Kapat`) üzerinden anlık telafi kontrolü ve 11 otomatik test.
</details>

<details>
<summary><strong>v0.5</strong> — Boşta kaynak kullanımı ve Docker</summary>

- Kaynağa göre mesaj yönlendirme ve aktarım sonrası bellek temizliği.
- Aynı veri dizinini kullanan ikinci servise karşı kilit ve 60 saniyelik kapanış süresi.
- Docker derlemesinden oturum dosyalarının hariç tutulması ve yedi otomatik test.
</details>

<details>
<summary><strong>v0.4 – v0.0</strong> — Önceki sürümler</summary>

- **v0.4** — Türkçe ve İngilizce arayüz, kalıcı dil seçimi.
- **v0.3** — Canlı ad değişikliği, spoiler ayarları ve iki saniyelik ekran yenileme.
- **v0.2** — Paralel indirme ve yükleme, aktarım hızı kaydı.
- **v0.1** — Yönetim botu ve hata bildirimleri.
- **v0.0** — İlk sürüm.
</details>

## Mimari, Testler ve Katkı

```text
app/
├── daemon.py   # Telegram bağlantısı, worker’lar ve Unix soketi
├── relay.py    # Video kopyalama ve RAM üzerinden aktarım
├── config.py   # SQLite, ayarlar ve geçmiş
├── cli.py      # Terminal ekranları
├── bot.py      # Yönetim botu ve bildirimler
└── i18n.py     # Türkçe ve İngilizce metinler
```

Testler geçici veritabanı ve sahte Telegram istemcisi kullanır. Gerçek oturum gerektirmez.

```bash
docker build -t tgworker-test:local .
docker run --rm --network none -v "$PWD/tests:/tests:ro" tgworker-test:local python -m unittest discover -s /tests -v
```

[Hata bildirirken](https://github.com/alpperen09/telegram-worker/issues) adımları ve ilgili logları ekleyin. Telefon numarası, kanal bilgileri, API anahtarı ve bot tokenını gizleyin. Oturum dosyasını paylaşmayın.

### Lisans

[GNU Genel Kamu Lisansı v3.0](./LICENSE)

---

<div align="center">
  <sub>Telegram Worker • Linux ve Docker Compose • <a href="./README.en.md">English Documentation</a></sub>
</div>
