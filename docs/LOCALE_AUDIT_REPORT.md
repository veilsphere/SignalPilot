# SignalPilot 12-Locale Audit Report (A09)

## Counting Methodology
- **Key parity**: every locale JSON must have the exact same key set as `en.json` (`0` missing, `0` extra).
- **Placeholder parity**: every `{placeholder}` token in `en.json` must appear identically in each locale.
- **Technical allowlist**: values intentionally identical to English (e.g. `OK`, `USDT`, `API`, `PAPER`, `LIVE`, `SignalPilot`, `Telegram`, `{used} / {cap}`, short uppercase codes/symbols) are excluded from the untranslated denominator.
- **Effective Translation %**: `(non_technical_keys - genuine_untranslated) / non_technical_keys * 100`.

| Locale | Total Keys | Equal to EN | Technical Allowlist | Remaining Fallback | Effective Translated % | Placeholder Mismatches |
|---|---:|---:|---:|---:|---:|---:|
| `ar` | 1209 | 787 | 19 | 768 | 35.5% | 0 |
| `de` | 1209 | 814 | 23 | 791 | 33.3% | 0 |
| `es` | 1209 | 803 | 24 | 779 | 34.3% | 0 |
| `fa` | 1209 | 25 | 7 | 18 | 98.5% | 0 |
| `fr` | 1209 | 811 | 24 | 787 | 33.6% | 0 |
| `ja` | 1209 | 798 | 23 | 775 | 34.7% | 0 |
| `ko` | 1209 | 798 | 23 | 775 | 34.7% | 0 |
| `pt` | 1209 | 804 | 23 | 781 | 34.1% | 0 |
| `ru` | 1209 | 799 | 23 | 776 | 34.6% | 0 |
| `tr` | 1209 | 800 | 22 | 778 | 34.5% | 0 |
| `zh` | 1209 | 798 | 23 | 775 | 34.7% | 0 |
