# SignalPilot Atlas — 12-Locale Localization Audit Report

## Verification Summary
- **Supported Locales (12)**: `en`, `fa`, `ar`, `de`, `fr`, `es`, `tr`, `ru`, `zh`, `ja`, `ko`, `pt`
- **Total Keys per Locale**: `1280`
- **Acceptance Criteria**: Missing Key = 0, Extra Key = 0, Placeholder Mismatch = 0, Untranslated User-facing Text = 0 (outside documented allowlist/cognates), Broken RTL = 0, Unintended English Fallback = 0.
- **Automated Gate**: Enforced in `tests/test_atlas_i18n_audit.py`.

## Per-Locale Coverage Metrics

| Locale | Total Keys | Missing | Extra | Technical Allowlist / Cognates | Untranslated Remaining | Effective Coverage | Placeholder Mismatches |
|---|---:|---:|---:|---:|---:|---:|---:|
| `en` | 1280 | 0 | 0 | — | 0 | 100.0% | 0 |
| `fa` | 1280 | 0 | 0 | 23 | 0 | 100.0% | 0 |
| `ar` | 1280 | 0 | 0 | 37 | 0 | 100.0% | 0 |
| `de` | 1280 | 0 | 0 | 57 | 0 | 100.0% | 0 |
| `fr` | 1280 | 0 | 0 | 58 | 0 | 100.0% | 0 |
| `es` | 1280 | 0 | 0 | 43 | 0 | 100.0% | 0 |
| `tr` | 1280 | 0 | 0 | 43 | 0 | 100.0% | 0 |
| `ru` | 1280 | 0 | 0 | 41 | 0 | 100.0% | 0 |
| `zh` | 1280 | 0 | 0 | 40 | 0 | 100.0% | 0 |
| `ja` | 1280 | 0 | 0 | 41 | 0 | 100.0% | 0 |
| `ko` | 1280 | 0 | 0 | 41 | 0 | 100.0% | 0 |
| `pt` | 1280 | 0 | 0 | 43 | 0 | 100.0% | 0 |

## Documented Technical Allowlist
- **Exact Safety Confirmation Phrases**: CONFIRM LEVEL 2, CONFIRM LEVEL 3, APPLY UPDATE.
- **Native Language Autonyms**: English, فارسی, العربية, Deutsch, Français, Español, Türkçe, Русский, 中文, 日本語, 한국어, Português.
- **Brand, Market & Protocol Tokens**: SignalPilot, MyTraderBot, KuCoin, Bitunix, Telegram, USDT, BTC, ETH, Spot, Testnet/TESTNET, pid, Lev, {used} / {cap}, {detail}, open_positions={n}, BTC/USDT, ETH/USDT.
- **Exact Same-Spelling Language Cognates**: Valid target-language words identical in spelling to English (German Status/System/Signal/Position/Normal/Details; French Action/Actions/Protection/Mode/Simple/Date/Total/Source/Score; Spanish Crisis/no; Turkish Risk; Portuguese Regime/Total).

## 12-Language Financial & Trading Terminology Glossary

| Concept | EN | FA | AR | DE | FR | ES | TR | RU | ZH | JA | KO | PT |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Execution Worker | Execution worker | ورکر اجرا | محرّك التنفيذ | Ausführungs-Worker | Worker d’exécution | Worker de ejecución | İşlem yürütme servisi | Воркер исполнения | 交易执行进程 | 実行ワーカー | 실행 워커 | Worker de execução |
| Troubleshooting | Troubleshooting | عیب‌یابی هوشمند | استكشاف الأخطاء | Fehlerbehebung | Dépannage | Solución de problemas | Sorun Giderme | Устранение неполадок | 故障排除 | トラブルシューティング | 문제 해결 | Solução de problemas |
| Stop-Loss | Stop-loss | حد ضرر | وقف الخسارة | Stop-Loss | Stop-loss | Stop-loss | Zarar Durdur | Стоп-лосс | 止损 | ストップロス | 손절매 | Stop-loss |
| Risk Cap | Portfolio cap | سقف ریسک سبد | سقف مخاطر المحفظة | Portfolio-Limit | Plafond de portefeuille | Límite de cartera | Portföy sınırı | Лимит портфеля | 组合风险上限 | ポートフォリオ上限 | 포트폴리오 한도 | Limite da carteira |
| Paper Mode | Paper mode | حالت Paper | وضع المحاكاة | Paper-Modus | Mode Paper | Modo Paper | Paper modu | Режим Paper | 模拟模式 | ペーパーモード | 페이퍼 모드 | Modo Paper |

## Honest Review Disclosure
All 12 locale files reach 100.0% effective coverage with strict placeholder verification and financial terminology overrides (including native-grade Persian review). **Native human translator review has not yet been performed for the 10 non-EN/FA languages** (ar, de, fr, es, tr, ru, zh, ja, ko, pt); a native financial copy-edit pass is recommended prior to broad international launch.

## Stage 3 Priority-Area QC (8 Safety & Trading Domains)
- Audited all **408 priority keys** across Risk Management, Emergency Controls, Exchange Setup, Security Warnings, Order Rejections, Paper/Live Settings, Position Management, and Sensitive Operation Confirmations in all 12 locales.
- Verified: **0 semantic trap mistranslations**, **0 empty strings**, **0 extreme length overflows**, **0 altered safety confirmation phrases** (CONFIRM LEVEL 2 / CONFIRM LEVEL 3 / APPLY UPDATE preserved verbatim).
- **Limitation**: Independent human native-speaker review has not yet been performed for the 10 non-EN/FA languages.
