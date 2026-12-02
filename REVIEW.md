# ai-trading-agent-v3 — kod review və backtest nəticələri

Test bazası: Binance USDT-M, 24 likvid perp (BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX, LINK, LTC, DOT, TRX, BCH, ATOM, NEAR, APT, ARB, OP, SUI, FIL, INJ, ETC, UNI, AAVE), 1h şamlar + real funding tarixçəsi, 2023-01 → 2026-10. Başlanğıc virtual hesab 1000 USDT, 3x isolated, əməliyyat başına 1.5% risk, taker 0.05%, slippage 0.03–0.05%.

Seçim dövrü (IS): 2023-03 → 2025-06. Yoxlama dövrü (OOS): 2025-07 → 2026-10.

## 1. Əsas nəticə: köhnə strategiyanın üstünlüyü yox idi

| Profil | Dövr | Nəticə | Max DD | Əməliyyat | Win % | PF | Orta R |
|---|---|---|---|---|---|---|---|
| Köhnə (1h/4h, SL 1.5 ATR, TP 3 ATR, breakeven) | IS | −95.9% | −96.2% | 2457 | 40.3 | 0.76 | −0.114 |
| Köhnə | OOS | −75.1% | −77.4% | 1406 | 41.9 | 0.83 | −0.099 |
| Köhnə, komissiya və slippage = 0 | IS | −56.5% | −63.2% | 2495 | 40.8 | 0.94 | −0.007 |
| **Yeni (4h/1d, breakout, 4 ATR trailing)** | IS | **+17.5%** | −16.8% | 124 | 37.9 | 1.19 | +0.108 |
| **Yeni** | OOS | **+20.0%** | −12.1% | 71 | 36.6 | 1.35 | +0.195 |
| **Yeni** | Tam | **+37.3%** | −16.8% | 194 | 37.1 | 1.23 | +0.130 |

* Köhnə profildə dörd setup-ın hamısı (breakout/pullback × long/short) hər iki dövrdə mənfidir.
* Xərclər sıfır olanda belə orta R ≈ 0-dır: siqnalın özü təsadüfi girişdən fərqlənmir, 1h-də dar stop isə xərci 1R-in ~12%-nə çatdırır.
* Sınadığım, amma kömək etməyən dəyişikliklər: trailing-siz, BTC filtrsiz, yalnız breakout, yalnız long, Donchian 55, nisbi güc (top 1/3) filtri, 6 mövqe × 1% risk.

## 2. Yeni profil haqqında dürüst qiymət

* 3.6 ildə +37% ≈ **illik ~9%**, max düşüş −17%. 1000 USDT-dən ~1373 USDT.
* 43 aydan 21-i müsbət, ən pis ay −9.1%, ən yaxşı +21.6%, ardıcıl 14 zərərli əməliyyat olub.
* Mənfəətin demək olar hamısı long tərəfdəndir (+358 USDT; short +11 USDT).
* **Statistik cəhətdən sübut olunmayıb:** R üzrə t-statistika 1.19 (194 əməliyyat). Bu, təsadüflə izah oluna bilən səviyyədir.
* Seçim qərəzi var: 4 ATR variantını OOS nəticələrinə baxdıqdan sonra seçdim. Əvvəlcədən seçdiyim variant (Donchian 55, 3 ATR) OOS-də −3.3% verdi. Qonşu parametrlərin mənzərəsi:

| Donchian | k (SL = trail, ATR) | IS | OOS |
|---|---|---|---|
| 20 | 3 | +13.8% | −12.3% |
| 20 | **4** | +17.5% | +20.0% |
| 20 | 5 | +19.2% | +25.2% |
| 20 | 6 | +6.1% | +10.7% |
| 55 | 3 | +14.7% | −3.3% |
| 55 | 4 | +15.6% | +0.4% |
| 55 | 5 | +1.7% | +9.1% |
| 55 | 6 | −1.9% | +2.5% |

* Dayanıqlıq: xərclər 2 dəfə artırılanda +28.9%; risk 1% olanda +25.3% (DD −11.5%); risk 3% olanda +65.0% (DD −31.0%).
* Backtest-in görmədiyi şeylər: LLM veto-nun təsiri, canlı skanerin seçdiyi dəyişən coin siyahısı (test sabit 24 coin üzərindədir və bu siyahı bu gün mövcud olan coinlərdən ibarətdir — survivorship bias), 4h şam daxilində SL/TP ardıcıllığı (pessimist götürülüb: əvvəl stop).

Nəticə: bu, "pul çap edən" sistem deyil; zəif, təsdiqlənməmiş trend-following üstünlüyüdür. Real pula keçməzdən əvvəl ən azı 2–3 ay (30+ bağlanmış əməliyyat) paper rejimdə backtest-lə müqayisə edin.

## 3. Tapılan və düzəldilən xətalar

### Kritik
1. **Eyni siqnal hər 2 dəqiqədə təkrar işlənirdi.** Bağlanmış şam növbəti şam bağlanana qədər eyni setup-ı verir; bot onu saatda ~30 dəfə LLM-ə göndərir və siqnaldan 50 dəqiqə sonra, tamam başqa qiymətdə girə bilirdi. → Hər siqnal şamı üçün bir qərar (`signal:seen`), köhnəlmiş siqnal limiti (`SIGNAL_MAX_AGE_SECONDS`), qaçan qiymət limiti (`MAX_CHASE_ATR`).
2. **Backtest canlı strategiyanı test etmirdi.** `engine.py` tək coin, HTF-siz, BTC filtrsiz, funding-siz ayrıca yazılmış kopya idi. → Boşaldılıb (fayl silinə bilər); `app/backtest/portfolio.py` canlı kodun eyni funksiyalarını çağırır.
3. **Paper rejim nəticələri şişirdirdi.** Giriş slippage-siz, çıxış yalnız 2 dəqiqədən bir `last` qiymətinə görə (aradakı fitil görünmürdü), gap olanda belə dəqiq SL qiymətində, funding hesablanmırdı. → 1 dəqiqəlik real şamlarla replay, gap açılış qiymətində, slippage və funding daxil.
4. **LLM açarı olmayanda bot heç vaxt əməliyyat açmırdı** (hər xəta = VETO). → `AI_VETO_MODE=auto|required|off`; açar yoxdursa açıq şəkildə quant-only.
5. **`SELL`/`SHORT` cavabı APPROVE sayılırdı** — LONG auditinə "SELL" deyən model əməliyyatı təsdiqləmiş olurdu. → Yalnız APPROVE/YES/PASS təsdiqdir.
6. **Live: stop-loss qoyulmasa mövqe müdafiəsiz qalırdı** (yalnız log). → Stop rədd olunarsa mövqe dərhal market ilə bağlanır.
7. **Live: SL yenilənəndə köhnə stop əvvəl ləğv olunurdu** — yeni order uğursuz olsa stop qalmırdı. → Əvvəl yeni stop, sonra köhnənin ləğvi.
8. **Live: leverage qurulmasa da order gedirdi** (hesabdakı köhnə leverage ilə). → Order ləğv edilir.

### Vacib
9. `TIMEFRAME=4h` olanda "BTC 4 saatlıq şok" filtri səssizcə 16 saatlıq pəncərəyə çevrilirdi.
10. EMA200 cəmi 220–230 şamla hesablanırdı (yığışmamış dəyər). → 1000 şam; tarixçəsi çatmayan yeni coinlər atlanır.
11. SL/TP və indikatorlar 6 onluğa yuvarlaqlaşdırılırdı — ucuz coinlərdə stop məsafəsini faizlərlə dəyişir. → 10 onluq.
12. Gündəlik zərər limiti Redis sayğacı idi (restartda/Redis-siz itir, 24 saat ilk zərərdən sayılır). → DB-dən, UTC günü üzrə.
13. Risk yoxlamaları LLM çağırışından sonra idi (boş yerə token). → Əvvəlcədən `precheck_risk`.
14. Cooldown order açılmamışdan qoyulurdu; rədd olunan order coini 2 saat bloklayırdı.
15. Live-da `CLOSED_EXCHANGE` çıxış qiyməti real fill yox, cari ticker idi. → `fetch_my_trades`.
16. Kapital `max(10.0, …)` ilə süni saxlanılırdı; `risk_usd or 15.0` kimi sabitlər.
17. Trailing hər 2 dəqiqədə cari qiymətə görə sıxılırdı. → Yalnız timeframe şamı bağlananda (backtest ilə eyni).
18. Bir mövqedəki xəta bütün monitor dövrünü dayandırırdı. → Hər mövqe ayrıca `try`.

## 4. Fayllar

| Fayl | Dəyişiklik |
|---|---|
| `app/execution/exits.py` (yeni) | PnL, slippage, trailing, `step_position` — ortaq riyaziyyat |
| `app/execution/sizing.py` (yeni) | Mövqe ölçüsü (DB-dən asılı deyil) |
| `app/backtest/portfolio.py` (yeni) | Portfel backtester |
| `app/backtest/engine.py` | Boşaldılıb, silinə bilər |
| `app/execution/position_manager.py` | 1m replay, funding, timeframe-trailing |
| `app/execution/broker.py` | Paper slippage; live təhlükəsizlik |
| `app/execution/risk.py` | `precheck_risk`, TP-siz rejim, cooldown sonradan |
| `app/worker.py` | `run_cycle`, siqnal dedupe, köhnəlmə yoxlaması |
| `app/strategy/quant_engine.py` | `StrategyParams`, chase guard, Donchian dövrü |
| `app/config.py`, `.env.example` | Yeni parametrlər, 4h/1d default |
| `app/db.py`, `db/init.sql` | `take_profit` nullable, funding və replay sütunları (avtomatik miqrasiya) |
| `app/main.py` | `/backtest` portfel backtester-i işlədir |
| `scripts/` | `download_history.py`, `backtest.py`, `paper_smoke_test.py` |
| `tests/` | 15 unit test |

## 5. Yoxlanılanlar və yoxlanılmayanlar

* Yoxlanıb: 15 unit test keçir; `scripts/paper_smoke_test.py` real Binance datası ilə tam dövrü keçdi (skan → paper order → 1m replay → stop ilə bağlanma, komissiya yazıldı).
* **Yoxlanılmayıb:** Postgres/Redis ilə Docker-də işə salma (SQL miqrasiyaları və yeni sorğular icra olunmayıb), testnet/live order yolu (`broker.py`-dakı dəyişikliklər real birjada sınanmayıb), dashboard.

## 6. İdeyalar (hələ tətbiq olunmayıb, təsiri ölçülməyib)

1. **Yalnız long + BTC rejimi**: short tərəf 3.6 ildə cəmi +11 USDT verib; söndürmək kapitalı long siqnallara boşaldar. Backtest-də ayrıca yoxlanmalıdır.
2. **Daha çox coin**: 883 siqnal "eyni istiqamət limiti"nə görə atlanıb. Limiti artırıb riski 1%-ə endirmək sınanıb və kömək etməyib, amma siqnal sıralaması (indi yalnız həcm/ADX) yaxşılaşdırıla bilər.
3. **Funding carry**: funding yüksək mənfi olanda long, yüksək müsbət olanda short tərəfi üstün tutmaq — trend strategiyası ilə zəif korrelyasiyalı ayrıca gəlir mənbəyi.
4. **Volatilliyə görə portfel riski**: açıq mövqelərin cəmi riskini (indi 3 × 1.5%) BTC-nin realizə olunmuş volatilliyinə görə miqyaslamaq.
5. **LLM veto-nun ölçülməsi**: hər VETO olunan siqnalın "kölgə" nəticəsini DB-yə yazmaq; 50+ haldan sonra LLM-in dəyər qatıb-qatmadığı görünəcək. İndi bu məlum deyil.
6. **Limit order ilə giriş** (maker komissiyası 0.02%): 4h profilində xərc onsuz da kiçikdir, qazanc məhduddur.
7. **Walk-forward**: parametrləri hər 6 aydan bir yalnız keçmiş data ilə yenidən seçən test — yuxarıdakı seçim qərəzini aradan qaldıran yeganə düzgün yoxlama.
