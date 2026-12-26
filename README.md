# E-Ink Display

A weather station and information screen for a Raspberry Pi with a **Waveshare 7.3" 7-color e-paper display** (800×480). Its main job is the **weather screen**: live radar with a conditions panel beside it, NWS alerts that recolor the whole panel, and a river gauge for the local creek. Around that sit about 55 other screens (news, sports, a live street camera, election night, a holiday parade and more) that you can switch to or cycle through from Discord.

It is set up for Franklin, Tennessee, but the location, radar station and river gauge are all in `config.yml`.

## The weather screen

The default `weather` module draws the radar on the left and a 280px panel on the right:

- **Radar**: RainViewer tiles, rendered in the panel's seven inks (the NWS single-station GIF is the fallback). Roads and place names are drawn over the rain so you can tell where it is.
- **Conditions panel**: temperature, feels-like, today's high and low, humidity, pressure, visibility, UV, wind and rain totals.
- **River gauge**: the Harpeth's level on a ruler with the normal range, action stage and flood stage marked.
- **Sunrise, sunset and moon phase.**
- **Downtown Franklin parking**: how full each garage is.
- **Hourly forecast boxes**: temperature, rain chance and UV for the next few hours.
- **Alerts**: an active NWS warning, watch or advisory recolors the panel (red, orange or green) and shows its headline.
- **Quiet days**: when there is no rain nearby, it periodically swaps in a full US radar with fronts and a fun fact about a state.
- **QR code** linking to the live radar.

`radar_mode` in `config.yml` picks the layout: `panel` (the one above), `crop`, `fit`, `seven_color`, `full` or `dynamic`. `tools/eink_preview.py` darkens a rendered PNG to the colors the panel really shows, which are much duller than a screen.

## Other screens

Switch with `!display <name>` in Discord, or set `active_module` in `config.yml`. Most need no API key.

| Group | Modules |
|---|---|
| Weather and sky | `forecast_graph` (48-hour), `air_quality`, `pollen`, `aurora`, `moon_phase`, `river_height`, `iss_tracker`, `earthquakes` |
| Local (Franklin) | `franklin_cam`, `parking_garage`, `traffic`, `holiday_parade` |
| News and reading | `news_headlines`, `claude_news`, `congress_bills`, `word_of_day`, `quote_of_day`, `poem_of_day`, `on_this_day`, `saint_of_day`, `interesting_fact`, `questions` |
| Pictures | `nasa_apod`, `art_of_day`, `wiki_image`, `xkcd`, `movie_slideshow` |
| Games and puzzles | `chess_puzzle`, `sudoku_puzzle`, `game_of_life`, `sports_scores` |
| Money and data | `stocks`, `crypto_market`, `carbon_intensity`, `agenda`, `countdown` |
| Music | `now_playing` (Last.fm), `siriusxm_now_playing` |
| Election night | `election_house`, `election_senate`, `election_governor`, `election_local`, `election_voting`, `election_polls`, `election_control`, `election_cycle` |
| Utility | `text`, `terminal`, `qrcode_display`, `system_health`, `status_tiles`, `brain_status`, `business_idea`, `module_cycler` |

`module_cycler` rotates through a list of screens you choose.

## How it works

Each screen is one file in `modules/` exporting `generate(config)`, which fetches its data, draws an 800×480 image with Pillow and returns the path. `main.py` picks the active module, runs it, and pushes the result to the panel. `display.py` locks the e-paper driver so two refreshes can never collide.

`discord_bot.py` runs all the time. It takes commands, owns the refresh schedule (each module has its own interval in `utils.MODULE_INTERVALS`, 1 minute for now-playing up to 24 hours for daily items), and posts a preview of each refresh. Every run's result goes to `data/health.json`, so a module that quietly starts failing shows up in `!health`.

[ARCHITECTURE.md](ARCHITECTURE.md) has the full picture.

## Setup

Hardware: a Raspberry Pi with SPI on, and a Waveshare 7.3" ACeP 7-color display (`display_model: epd7in3f`). A 7.5" V2 black-and-white panel also works (`display_model: epd7in5_V2`).

```bash
uv sync
cp .env.example .env     # set DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID
uv run python main.py            # render once and push to the display
uv run python discord_bot.py     # the long-running bot and scheduler
```

On a laptop, the hardware push is skipped and the image path is printed instead.

To run the bot at boot, copy `systemd/eink-discord-bot.service.example` to `/etc/systemd/system/`, adjust the paths and user, then `systemctl enable --now eink-discord-bot`.

## Discord commands

| Command | What it does |
|---|---|
| `!display` | Numbered menu of screens; reply with a number |
| `!display <module>` | Switch to a screen |
| `!text <message>` | Show a custom message |
| `!questions [minutes]` | Rotate questions on an interval |
| `!set <key> [value]` | Change any config value (dot notation) |
| `!refresh` | Redraw now |
| `!status` | Current screen, radar station and location |
| `!health` | Last success and failures per module |
| `!modules` | Every module and its options |

There is also a small Flask page for the same switching from a browser: `uv run python server/app.py`, then open `http://localhost:5000` on the Pi. To use it from other devices, set `WEB_PASSWORD` in `.env` and open `http://<pi>.local:5000`.

## Configuration

Everything is in [`config.yml`](config.yml), with comments on each key. Runtime changes from Discord are written to `bot_state.json` and merged over it. The keys you will touch most:

| Key | What it does |
|---|---|
| `active_module` | The screen to show |
| `display_model` | `epd7in3f` or `epd7in5_V2` |
| `forecast_location` | Latitude and longitude for conditions, alerts, sun and moon |
| `station`, `radar_mode`, `radar_source` | Radar site, layout, and RainViewer or NWS |
| `panel_width`, `panel_header` | The conditions panel |
| `river_height` | USGS gauge number and its flood stages |
| `night_sleep` | Hours when the display stops refreshing |
| `update_interval` | Fallback refresh seconds for modules without their own |

A few modules need a free key: AirNow (`air_quality`), Merriam-Webster (`word_of_day`), Last.fm (`now_playing`), TomTom (`traffic`), ElectricityMaps (`carbon_intensity`, with a keyless UK fallback) and NASA (`nasa_apod`, where `DEMO_KEY` works).

To add a screen: write `modules/my_module.py` with `generate(config)`, add it to `MODULE_MAP` in `utils.py` (and an interval to `MODULE_INTERVALS` if it needs one), then add a config section.

## Also in the repo

- `ai_brain/`: an optional local-LLM agent loop (Ollama) whose state the `brain_status` screen shows. See [ai_brain/README.md](ai_brain/README.md).
- `parade/`: the sprites and preview pages for the holiday balloon parade.
- `tools/`: `eink_preview.py` (panel-color preview) and one-off generators for the election and parade art.
- `tasks/`: working notes (`roadmap.md`, `lessons.md`).

## Tests

```bash
uv run pytest
```

About 2,000 tests, with a file per module plus cross-cutting checks that every module honors the `generate(config)` contract.
