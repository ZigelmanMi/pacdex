# Pacdex

Solana **Dex listing** scout + Jupiter **micro-live**. Без Bybit.

Ищет свежие TOKEN/SOL пулы (DexScreener / Gecko), фильтрует по age / vol / heat / chase, торгует маленький тикет.

## Правила (defaults)

| | |
|--|--|
| Вход | age 3–10m · vol5 ≥ $5k · heat ≥ 2.5x · chase ≤ 3.0x · vs peak ≤ 0.85 |
| TP | 1.6x (+60%), полный выход |
| SL | 0.35x · 4 no-growth confirm · min hold 12m |
| Time-stop | 45m если peak &lt; 1.15x |
| Max hold | 90m |
| Zombie (live) | 3 fail цены Dex → Jupiter sell |
| Тикет live | **0.03 SOL** · max_open **2** |

## Setup

```bash
git clone https://github.com/ZigelmanMi/pacdex.git
cd pacdex
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # заполнить ключи локально, chmod 600
```

**Не коммитить** `.env`, private key, seed, Helius key, state JSON.

## CLI

```bash
# Paper (без свапов)
python main.py listing init --cash 200 --buy-usd 10
python main.py listing step
python main.py listing status

# Live (реальные Jupiter-свапы) — LISTING_LIVE_ENABLED=1
python main.py listing-live init
python main.py listing-live step
python main.py listing-live status
python main.py listing-live close --symbol TOKEN

python main.py dashboard --host 127.0.0.1 --port 8090
# http://127.0.0.1:8090/listing
```

Kill-switch: `LISTING_LIVE_ENABLED=0`.

## Layout

```
main.py
src/listing_paper.py   scout + paper engine
src/listing_live.py    Jupiter micro-live
src/solana_swap.py     quote/swap/sign
dashboard/             FastAPI UI
tools/                 backtests / A-B
deploy/                cron examples
tests/
.env.example
```

## Notes for reviewers

- Poll ~каждые 2м — не sniper (нет gRPC/Jito).
- Dex mark иногда расходится с Jupiter fill.
- При winrate &lt; ~55% матожидание отрицательное при текущем R:R.
- Идеи welcome: вход, partial TP / trailing, более частый manage открытых позиций.
