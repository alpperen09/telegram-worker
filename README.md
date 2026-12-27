<div align="center">

![Telegram Worker](https://img.shields.io/badge/TELEGRAM_WORKER-229ED9?style=for-the-badge&logo=telegram&logoColor=white)
![Platform](https://img.shields.io/badge/Linux-Docker_Compose-0078D7?style=for-the-badge&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/LICENSE-GPLv3-2EA043?style=for-the-badge&logo=github&logoColor=white)
![Tests](https://img.shields.io/badge/TESTS-7_PASSED-0EA5E9?style=for-the-badge&logo=python&logoColor=white)
![Python](https://img.shields.io/badge/PYTHON-3.12-F97316?style=for-the-badge&logo=python&logoColor=white)
![Version](https://img.shields.io/badge/VERSION-v0.5-F97316?style=for-the-badge&logo=rocket&logoColor=white)

<h3>Telegram Worker • Telegram kanallarında video arşivleme ve canlı aktarım</h3>

<p>
  <a href="#özellikler">Özellikler</a> •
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

- **Aktarım yöntemi** — Uygun videolar Telegram içinde kopyalanır. Akış gerektiğinde servis videoyu geçici dosya oluşturmadan 512 KiB parçalarla RAM üzerinden aktarır. En fazla dört indirme ve dört yükleme görevi paralel çalışır.
- **Açıklama ve spoiler** — Her worker için açıklamayı korumayı ve spoiler bulanıklığını kaldırmayı ayrı ayrı seçebilirsiniz.
- **Geçmiş taraması** — SQLite, her worker için tarama konumunu ve kopyalanan mesaj kimliklerini saklar. Yeniden başlatınca tarama kayıtlı konumdan sürer.
- **Canlı takip** — Aktarım sırasında tablo iki saniyede bir yenilenir. Hatalar, hız sınırı ve geçmiş taramasının tamamlanması için bot bildirimi alabilirsiniz.
- **Boşta çalışma** — Worker’lar mesaj kuyruğunda bekler. Bot boşta tek istekte 50 saniyeye kadar bekler ve komut geldiğinde yanıtı hemen alabilir. Aktarımlar durduktan 15 saniye sonra servis kullanılmayan belleği serbest bırakmayı dener.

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

**Worker ekranında** • **r** yenile • **p** duraklat veya devam et • **a** ad değiştir • **l** logları aç • **Enter** ana menüye dön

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
