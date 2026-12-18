# koi 🎏

A tiny garden-pond monitor. koi reads a few cheap sensors around a backyard pond (water temperature,
pump power, water level) and sends a short note when something drifts out of range, so the fish
are fine while nobody is watching.

It runs on a schedule with GitHub Actions; there is no server to keep alive.

## What it watches

| Reading | Normal range | Note sent when |
|---|---|---|
| Water temperature | 18–28 °C | outside the range for 30 minutes |
| Pump power | 35–60 W | the pump stops or stalls |
| Water level | within 3 cm of the mark | the level drops after a hot day |

## Running it

```bash
pip install -r requirements.txt
python koi.py --dry-run
```

Settings live in a private configuration, not in this repository. `config.example.json` shows the shape.

## Licence

MIT
