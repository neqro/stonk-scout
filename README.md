# Stonk Scout 🛰️📈

**Base Stocks Maxxing — Agentic Stock Finance track**

Coinbase'in Base üzerindeki tokenize hisseleri (`NVDAc`, `AAPLc`, `ANTc` … — sondaki küçük `c`) için
**tarihli ve kaynaklı araştırma notu** üreten zincir dışı bir ajan. Her not; token kimliğini, Chainlink
tabanlı NAV referansını, NAV ile piyasa fiyatı arasındaki prim/iskontoyu (NAV gap) ve yenilik + etki
puanıyla sıralanmış haber kanıtlarını içerir.

> **Not financial advice, research only.** Bu paket yatırım tavsiyesi vermez; yön/fiyat tahmini yapmaz.

## Güvenlik sınırı (şimdilik)

- ✅ Yalnızca **salt okunur HTTP GET**: Coinbase Tokenized Stocks API, Google News RSS, Financial Datasets.
- ✅ Base JSON-RPC (varsayılan `https://mainnet.base.org`, `STONK_SCOUT_BASE_RPC` ile değişir): yalnızca
  `eth_call`, `eth_getBlockByNumber`, `eth_blockNumber`, `eth_chainId`, `eth_getCode`, `eth_getLogs`.
  Diğer her yöntem (`eth_sendRawTransaction`, `eth_sign*`, `personal_*`, `wallet_*` …) istemci tarafında
  reddedilir (`rpc.ReadOnlyViolation`); `eth_call` yalnızca `to` + `data` taşır (`from`/`value` yok).
- ❌ Cüzdan yok, özel anahtar yok, imza yok, zincir üstü işlem yok, x402 ödemesi yok, deploy yok.
- Financial Datasets anahtarlı uçları `402 Payment Required` dönerse paket **ödeme denemez**, kaynağı atlar.

## Hızlı başlangıç

```bash
cd stonk-scout
python -m stonk_scout note NVDAc --dry-run              # markdown not (stdout), fiyat: Aerodrome
python -m stonk_scout gap NVDAc AAPLc TSLAc INTCc       # NAV vs Aerodrome tablosu (+ likidite, $1k etki)
python -m stonk_scout note NVDAc --price-source none     # piyasa fiyatı okumadan
python -m stonk_scout note NVDAc --dry-run --format json --out ../work/notes
python -m stonk_scout note NVDAc --price-fixture tests/fixtures/prices.json   # stub fiyatla NAV gap demosu
python -m stonk_scout actions NVDAc AAPLc --days 14     # zincir üstü kurumsal işlemler (Announcement logları)
python -m stonk_scout note NVDAc --actions-days 0       # kurumsal işlem bölümü kapalı (daha hızlı)
python -m stonk_scout list --limit 20                   # tüm tokenize hisseler + NAV
pip install pytest && python -m pytest -q               # testler (ağ kapalı)
cd x402 && npm test                                      # TS handler duman testi (node 22+, ağ kapalı)
```

İsteğe bağlı ortam değişkenleri:

| Değişken | Etkisi |
|---|---|
| `FINANCIAL_DATASETS_API_KEY` | FD `/news` kanıt kaynağını ve (dry-run dışı) `/prices/snapshot` çapraz kontrolünü açar |
| `STONK_SCOUT_CACHE` | Disk önbellek dizini (varsayılan `~/.cache/stonk_scout`, TTL 5 dk) |
| `STONK_SCOUT_BASE_RPC` | Base JSON-RPC URL'si (varsayılan `https://mainnet.base.org`, ~25 istek/sn sınırı) |
| `STONK_SCOUT_LOGS_RPC` | `eth_getLogs` için RPC (varsayılan `https://base-rpc.publicnode.com`: ≤50k blok aralık, ≤10 adres, adres zorunlu, eski bloklar arşiv token'ı ister) |

## Mimari

```
                ┌──────────────────────────┐
  cli.py ──────▶│ note.build_note(symbol)  │──▶ ResearchNote ──▶ .md / .json
                └──────────┬───────────────┘
        ┌──────────────────┼────────────────────┬─────────────────────┐
        ▼                  ▼                    ▼                     ▼
 stocks_client.py     evidence.py           nav_gap.py            scorer.py
 Coinbase API         EvidenceSource ABC    PriceSource ABC       novelty × impact
 (liste, metadata,    ├ GoogleNewsRSS       ├ Stub / Fixture      (yarı ömür, tekrar
  corporate action)   ├ FD /news (anahtar)  ├ Aerodrome (varsayılan)cezası, olay türü,
                      └ FD /tokenized-stocks└ FD underlying×mult   kaynak güvenilirliği)
                         (ücretsiz)
                           │
                    http.py: stdlib urllib GET + TTL önbellek (testlerde FakeHttp)
                    rpc.py + aerodrome.py: salt okunur Base eth_call (testlerde FakeRpcTransport)

 x402/handler.ts — aynı akışın Bankr x402 Cloud için TypeScript portu (Request → Response)
 bankr.x402.json — servis yapılandırma taslağı (fiyat 0.01 USDC, şema)
```

### Bileşenler

| Dosya | Görev |
|---|---|
| `stonk_scout/stocks_client.py` | `https://api.coinbase.com/v1/tokenized-stocks` istemcisi. `TokenizedStock` dataclass (contract_address, symbol, name, isin, multiplier, total_supply, nav_price, nav_price_updated_at, adgm_isin, …), sayfalama (`page_size`/`page_token`), `/metadata/{ticker}`, `/corporate-actions/{uuid}`, `/total-supply/{addr}`, `/chains`, önbellek. |
| `stonk_scout/evidence.py` | `Evidence` + `EvidenceSource` arayüzü; `GoogleNewsRSSSource`; `FinancialDatasetsClient` (`/tokenized-stocks` ücretsiz; `/news`, `/prices/snapshot` anahtarlı, yoksa zarifçe atlar); `collect_evidence` (tekilleştirme, hata toleransı). |
| `stonk_scout/nav_gap.py` | `prim_% = (piyasa − NAV) / NAV × 100`; NAV bayatlık kontrolü (varsayılan 72 sa); `PriceSource` ABC + `StubPriceSource`, `FixturePriceSource`, `AerodromePriceSource` (varsayılan; en derin Aerodrome USDC havuzunun spot fiyatı + TVL, %1 derinlik, $100/$1k alış-satış etkisi), `UnderlyingImpliedPriceSource`. |
| `stonk_scout/rpc.py` | Salt okunur JSON-RPC istemcisi (yöntem beyaz listesi, toplu istek, `-32007` hız sınırında yeniden deneme) + elle ABI kodlama/çözme. |
| `stonk_scout/aerodrome.py` | Havuz keşfi (`getPool` × 3 Slipstream fabrikası × tüm tick spacing'ler + v2 volatile/stable), `slot0`/`liquidity`/`getReserves`/`balanceOf` okuma, ondalık ayarlı fiyat, boş havuz eleme, quoter simülasyonu. |
| `stonk_scout/corporate_actions.py` | Token kontratının `Announcement(address indexed,string id,string description,string uri)` loglarını 50k blokluk parçalarla salt okunur tarar; başlangıç bloğu zaman damgasına göre ikili aramayla bulunur; aynı UUID'li duyuruları birleştirir, `/corporate-actions/{uuid}`'den durum + multiplier önce/sonra okur. Bekleyen işlem nota uyarı ekler. |
| `stonk_scout/scorer.py` | Deterministik sezgisel puan: `score = 0.4·novelty + 0.6·impact`. |
| `stonk_scout/note.py` | `ResearchNote` → Markdown/JSON (şema `stonk_scout.note/v1`), kaynak listesi, uyarılar, ibare. |
| `stonk_scout/cli.py` | `note <SYM> [--dry-run] [--format md|json] [--out DIR] [--price-source aerodrome|underlying|none] [--rpc-url] [--min-tvl] [--actions-days N] [--logs-rpc]`, `gap <SYM…>`, `actions <SYM…> [--days N]`, `list` |
| `x402/handler.ts` | Bankr x402 Cloud handler taslağı (`?ticker=NVDAc&format=json|md&days=7`). **Deploy edilmedi.** |
| `tests/` | 88 pytest testi (kurumsal işlemler: kaydedilmiş GOOGLc temettü logları `fixtures/logs_googl_announcement.json` + `FakeLogsTransport`); tüm HTTP `FakeHttp`, tüm RPC `FakeRpcTransport` (2026-11-23 Base mainnet'ten kaydedilmiş `fixtures/rpc_aerodrome.json`) ile taklit, `socket` engelli. Seçiciler testte saf-Python keccak256 ile yeniden doğrulanır. |

### Doğrulanan zincir üstü gerçekler (2026-11-23, salt okunur eth_call)

- **NAV birimi = token başına.** Base dokümanı: besleme "underlying price × multiplier" yayınlar
  (Token Price = Underlying × Multiplier). API `nav_price` zincir üstü Chainlink `latestRoundData()` ile birebir
  aynı (NVDA 136.11318129, AAPL 347.90525373, SNDK 680.84). Belirleyici örnek SNDKc: 8:1 split sonrası
  `multiplier()` = 8.0, `nav_price` 680.84 ≈ SNDK ~$85 × 8, Aerodrome havuz fiyatı ~677–679. Multiplier ikinci kez
  uygulanmaz; havuz fiyatı da token başınadır.
- B20 token'ları precompile (bytecode yok), `decimals()` = 8. Base USDC 6 ondalık; adres sırası gereği USDC
  hep `token0`, hisse `token1`.
- Aerodrome fabrikaları: v2 `0x420DD381b31aEf6683db6B902084cB0FFECe40Da`; Slipstream `0x5e7BB104…809A` (initial),
  `0xaDe65c38…716a` (gauge caps), `0xf8f2eB49…61Ef` (gauges v3; hisse havuzlarının tamamı burada, ağırlıkla tick spacing 10).
  Kaynak: github.com/aerodrome-finance/contracts ve /slipstream README'leri.

### Kurumsal işlem olayları (2026-11-24, salt okunur eth_getLogs)

- `Announcement(address indexed announcer, string id, string description, string uri)` topic0 `0xccebf821…13f7`.
  Bir işlem genelde iki duyuru üretir (kısa id veya `<uuid>:pre`, ardından uuid); hepsi aynı `uri`'yi taşır.
- `MultiplierUpdated(uint256)` topic0 `0x4dbe4840…` (yeni multiplier × 1e18; GOOGLc'de API `multiplier_after` ile birebir).
- `0x96d64daf…` tek `string id` taşıyan, adı doğrulanmamış bir olay.
- Base blok hızı değişken: 2026-09'dan bu yana ortalama ≈1,7, son 1M blokta ≈5 blok/sn → 14 gün ≈ 6M blok ≈ 121 getLogs (publicnode'da 7–40 sn).
- Canlı örnek: NVDAc Cash Dividend 2026-11-19 01:36 UTC duyuruldu (henüz uygulanmadı); AAPLc Cash Dividend 2026-11-12 uygulandı, multiplier 1.0 → 1.00050.

### Doğrulanan API gerçekleri (2026-11-23, curl)

- Liste kaydı alanları: `contract_address, symbol, name, decimals, icon_url, total_supply, isin, multiplier,
  nav_price, nav_price_updated_at, description, first_mint_date, adgm_isin`.
- **NAV/Chainlink referans alanı = `nav_price`** (+ `nav_price_updated_at`). Base dokümanı: Chainlink
  beslemesinden okunan total-return referans değeri, canlı alış/satış fiyatı değil. Besleme 24/5, hafta sonu
  son kapanışı tutar, kurumsal işlemde donar.
- Toplam **415** kayıt (varsayılan sayfa 100 → `next_page_token`; `page_size=1000` tek seferde verir).
  `docs/research.md`'deki "100 kayıt" bilgisi eskidi. **87 kayıtta `nav_price` yok** → not `no_nav` durumunu gösterir.
- `/corporate-actions` için listeleme ucu yok (404); yalnızca `/corporate-actions/{uuid}`. UUID, token
  kontratının zincir üstü `Announcement` olayındaki `uri`'den gelir.
- `/metadata/{ticker}` büyük/küçük harf duyarlı (`NVDA` → 404, `NVDAc` → 200); `prospectus_url` içerir.
- Financial Datasets `/tokenized-stocks?ticker=NVDAc` anahtarsız çalışır (`shares_per_token` = Coinbase `multiplier`);
  `/news` anahtarsız `402` döner.

## Nasıl çalışır (`note NVDAc`)

1. Coinbase listesinden `NVDAc` kaydı bulunur (sembol tam eşleşme veya kontrat adresi).
2. NAV gap: `nav_price` alınır, yaşı hesaplanır; piyasa fiyatı Aerodrome'dan salt okunur okunur
   (en derin USDC havuzu). Havuz yoksa/hepsi boşsa veya RPC'ye ulaşılamazsa `status=no_market_price`
   ve nedeni `note` alanında. Uydurma fiyat kullanılmaz; demo için `--price-fixture`/`--stub-price`.
3. Kanıt: dayanak ticker (`NVDA`) + şirket adıyla Google News RSS (son 7 gün), FD anahtarı varsa FD `/news`.
   Tarihi, URL'si veya kaynağı olmayan öğe kabul edilmez; URL'ye göre tekilleştirilir.
4. Puanlama: yaş (48 sa yarı ömür) × tekrar cezası (başlık Jaccard ≥ 0.6) = novelty;
   olay türü (earnings, guidance, M&A, SEC/dava, temettü/split, yönetim, analist, fiyat hareketi)
   × kaynak güvenilirliği × kanıt türü = impact.
5. Not: Markdown + JSON, kaynak listesi (Coinbase API, BaseScan, haber URL'leri), uyarılar, ibare.

## 26 Kasım sonrası deploy adımları (henüz YAPILMADI)

> Bunlar zincir üstü/ücretli adımlar; her biri ayrı onay gerektirir.

1. **Bankr hesabı + CLI**: `bankr login` (Bankr cüzdanı x402 gelirini alır). Builder Code'u ekle.
2. **Proje iskeleti**: repo kökünde `bankr x402 init`, ardından `bankr x402 add stonk-note`
   (scaffold `x402/stonk-note/index.ts` oluşturur) → içeriğini `x402/handler.ts` ile değiştir.
   Hazır `bankr.x402.json`'u (fiyat `0.01` USDC, şema, etiketler) birleştir.
3. **Gizli anahtarlar** (isteğe bağlı): `bankr x402 env set FINANCIAL_DATASETS_API_KEY=...`
   (Google News RSS ticari kullanım koşulları nedeniyle ücretli üründe FD `/news`'e geçilmesi önerilir).
4. **Yerel kontrol**: `cd x402 && npm test && npx tsc -p .`
5. **Deploy**: `bankr x402 deploy` → `https://x402.bankr.bot/<wallet>/stonk-note`.
6. **Doğrulama**: `curl -i ".../stonk-note?ticker=NVDAc"` → `402` beklenir;
   `bankr x402 call ".../stonk-note?ticker=NVDAc"` ile ücretli çağrı (küçük USDC harcar — onay al).
7. **Keşif**: marketplace listesi için Bankr'dan discovery etkinleştirmesi iste; X'te build-in-public paylaşımı.

## Bilinen eksikler / sonraki işler

- **Aerodrome fiyatı = spot orta fiyat**: işlem fiyatı değil. Havuzlar çok sığ olabilir (2026-11-23: NVDAc
  $1k alışta ≈ +%12, satışta ≈ −%59 etki); not, %1 derinlik < $1k ise uyarı ekler. %1 derinlik CL'de aktif
  tick likiditesiyle tahmindir (tick geçişi yok); gerçek etki için quoter sonuçlarına bakın.
- **Yalnızca USDC çiftleri**: WETH/cbBTC vb. karşılıklı havuzlar ve diğer DEX'ler (Uniswap v3/v4) taranmıyor.
- **TS handler'da quoter yok**: `x402/handler.ts` artık Aerodrome spot fiyatı + TVL + %1 derinlik okur
  (`x402/aerodrome.ts`, salt okunur eth_call); $100/$1k quoter etkisi Python'da kalır.
- **Kurumsal işlemler** yavaş: publicnode 50k blok sınırı yüzünden 14 gün ≈ 121 log isteği; tüm 415 token için toplu tarama/önbellek gerekli. TS handler'da henüz yok.
- **Puanlayıcı sezgisel**: anahtar kelime tabanlı; yanlış pozitifler olabilir (ör. "Forecast 2027" → `guidance`). Yön/duygu analizi yok.
- **Google News RSS**: bağlantılar `news.google.com` yönlendirmeleri; tam metin okunmuyor; ticari kullanım koşulları kısıtlı.
- **FD**: anahtar yoksa yalnızca ücretsiz `/tokenized-stocks` kullanılır; kazanç/finansallar/insider kanıt kaynakları henüz bağlanmadı.
- **TS handler** Python mantığının sadeleştirilmiş portu; iki puanlayıcı ileride tek kaynaktan üretilmeli.
- Bellek içi önbellek sunucusuz ortamda istekler arası garanti değil.
