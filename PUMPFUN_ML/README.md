# PUMPFUN_ML - model wczesnych wybic (pump.fun)

Cel: po 30-60 s od startu monety ocenic, czy wybije (jak monety z listy Popularne: 22x, 110x, 198x), oraz rozpoznawac falowanie
monet dojrzalych. Tylko badania i symulacja - bez kluczy portfela i bez transakcji.

## Etap 1 - dane (VPS, uslugi w docker-compose)
| Usluga | Plik | Co zbiera | Wyjscie (/opt/pumpfun-data/ml) |
|---|---|---|---|
| mlcollect | `src/data/live_collector.py` | kazda transakcja i start na krzywej pump.fun (Helius logsSubscribe; PumpPortal: starty/migracje; Yellowstone: interfejs) | `trades/`, `tokens/`, `migrations/` |
| mlmarket | `src/data/market_collector.py` | listy Popularne / Najwieksze ruchy / Zmigrowane co 2 min, swiece 1 min monet z list | `boards/`, `popular/`, `candles/` |
| mlsocial | `src/data/social_collector.py` | metadane z IPFS (opis, X, Telegram, strona); X/Reddit/Telegram/komentarze - adaptery, wlaczane kluczem | `social_meta/`, `social_signals/` |

Pomiar strumienia przed wlaczeniem na stale: workflow diag, zadanie `mlprobe` (60 s, bez zapisu).
Stan: https://pumpfun.agentlead.cloud/ml.html

## Trening (komputer z GPU)
`src/data/dataset.py`: sekwencje (cechy `SEQ_FEATURES`, Δt ze slotow), etykiety `y_2m`, `peak_x1h/6h/24h`, `popular_24h`,
podzial chronologiczny, skaler tylko na train. Etapy 2-4 (CfC/LTC, State-JEPA, LFM) i backtester - po zebraniu danych.
