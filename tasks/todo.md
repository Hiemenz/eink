# AI Brain Framework - Implementation Plan

## Architecture
- [ ] Config system (YAML loader)
- [ ] LLM interface layer (Anthropic, OpenAI, Ollama)
- [ ] Memory system (DuckDB)
- [ ] Tool system (web_search, file_manager, code_runner, scheduler, git_tools)
- [ ] Base Agent class
- [ ] Specialized agents (Research, Builder, Operator, Planner)
- [ ] Task Orchestrator
- [ ] Job Scheduler
- [ ] Plugin/Skills system with auto-discovery
- [ ] Brain Agent (central reasoning loop)
- [ ] Main entry point / daemon runner
- [ ] Example skills (crypto_monitor, weather_agent)
- [ ] README
- [ ] Update pyproject.toml

## Review
- [ ] Verify all imports resolve
- [ ] Verify modular design
- [ ] Commit and push

---

# Radar accuracy, black roads, dynamic/full radar, Discord selector (2026-10-16)

Findings (verified against live data, not assumed):
- RainViewer tiles are byte-identical for color schemes 0-8: only "Universal Blue" is served.
  `_remap_radar_seven_color` assumed NWS green/yellow/red, so every echo became light blue -> "no cells".
- Default zoom 7 window is ~±130 km; the cells on the NWS image are just outside it.
- NWS GIF draws highways in exact (156,15,15); quantizer turns that red/orange.

- [x] Remap Universal Blue ramp (blue/dark-blue/tan snow) into intensity tiers
- [x] Ridge highways -> black
- [x] Wider default view (zoom 6) and lighter Overpass query at zoom <= 6
- [x] radar_mode `full` (full-screen, uniform scale) and `dynamic` (panel -> full radar when precip nearby)
- [x] Discord: `!menu` selects (module / radar mode / display model), `!radar`, `!model`
- [x] Tests, rendered verification, docs

## Review
- Rendered panel / full / dynamic / NWS-panel against live data; RainViewer full view matches the NWS band
  (same SE line, real green/yellow cores, arrows on cells); roads pure black in both sources.
- Overpass was flaky (6 timeouts in a row): added mirror fallback, 15-min failure backoff, compact
  multi-viewport cache. Zoom-6 and zoom-7 caches pre-populated.
- 1729 tests pass. Not committed.
- Open: "Slack" request was built on the Discord bot (the only two-way control channel; Slack here is error alerts only).

---

# Trusted Train header scene + weather audit (2026-11-10)

Repo note: this repo has no Streamlit app, no "Global Home" page and no `master` branch. The scene is
built as a self-contained module (`dashboard/trusted_train.py`) plus a small demo page; bulletin-board
slides are a parameter with placeholder defaults. Work is on `feature/trusted-train` (never on main).

- [x] Branch, dev tooling (black, isort), optional `dashboard` extra (streamlit)
- [ ] Static scene: sky, far hills, crest + plateau, terraces, lake, rails, title car, buildings; screenshot
- [ ] Preview/perf tool (headless Chrome over DevTools Protocol)
- [ ] Core interactions: hover tips, bulletin board, mailbox, far train, seeded chance walkers
- [ ] Monday/Wednesday staff walk with generated ground-following keyframes
- [ ] Fall festival
- [ ] Winter/Christmas: structures, post office + Grinch, kings, Dickens + carol clock, set pieces
- [ ] Night: lit windows, theatre, Lights on the Lake
- [ ] Rotating shows (2-3 per load)
- [ ] Still mode, reduced motion
- [ ] Tests (every season x mode), black + isort, perf measurement
- [ ] Weather display audit: bugs + feature suggestions (report only)

---

# Franklin, TN landmarks + calendar-driven festivals (2026-11-12)

Scope confirmed with user: Franklin landmarks, seasonal festivals, real-date events; same CSS-animated
scene (no e-ink version). Skaneateles look (lakefront, inn, storefront) stays as is.

- [x] Calendar: `franklin_event(day)` (Main Street Festival, Farmers Market Sat, Fourth, Pilgrimage, luminaria, Dickens of a Christmas) + `event=` override on `train_html`
- [x] Heritage row on the meadow: Carter House, Carnton, Williamson County courthouse + Public Square, Factory at Franklin
- [x] Event props: spring tents + stage, farmers market, July 4 bunting/flags/night fireworks, Pilgrimage stage + Ferris wheel, luminaria, Dickens banner + full cast
- [x] `tools/train_preview.py --event`, tests (calendar windows, every event renders, bad event/theme rejected), rendered check of each event

## Review
- Rendered every event (light + dark where it matters) in headless Chrome; heritage row visible behind the stage/tents.
- 41 new tests in `tests/test_trusted_train.py` (calendar windows, resolve rules, every event x mode, still mode).
- Not committed. Event dates are approximations of Franklin's usual weekends, not a live feed.

---

# Make-believe village + day cycle (2026-11-12)

User asked for a make-believe town that changes through the day, more village than city. Decisions: rename the
Franklin/Skaneateles names to invented ones; day cycle follows the real clock.

- [x] Rename: events (spring_fair, village_market, founders_day, harvest_fair, lantern_night, carol_weekend), landmarks (Hollis Manor, Ashgrove Hall, Town Hall on the Green, Old Mill), shops (Bakery, Grocer, Market Hall, Village Hall); `village_event()`
- [x] `mode="clock"` (new default): night art fades over day art, sun/moon arcs, golden-hour tint, night-only/day-only layers fade; same level table drives CSS keyframes and the still snapshot
- [x] Tests: day levels, orbit, clock offsets, still snapshot, no real-world names left
- [ ] Not done: windmill / well / more cottages (village layout beyond renames), hour-based people (commuters, shops closing)

## Review
- Rendered 6:20, 12:20, 18:20, 22:20: early light, midday sun, golden hour, full night with lit windows and moon.
- Bug caught by looking at the render, not the tests: keyframe stops were comma-joined (invalid CSS), so nothing animated and the scene sat at the wrong hour. Lesson added.
- Page size grew ~150KB -> ~260KB (every sprite carries a night image). Real-browser perf not re-measured.

---

# National radar when quiet (2026-11-25)

- [x] Hourly full-US view (one refresh cycle) when no echoes near home and no alert; `national_radar_when_quiet`
- [x] State borders from `data/us_states_albers.json` (inverse Albers), no Overpass calls
- [x] Rendered over the local radar's path so the next cycle always replaces it on the panel
- [x] Tests; live render checked by eye

## Review
- Live render looked right (12:20 PM data). Rain was near home then, so the quiet trigger is only tested with mocks.
- Not pushed to the physical panel by hand. Not committed.

---

# Radar info in the bottom key (2026-11-25)

- [x] Radar captions moved into the bottom key; corner box kept only for layouts with no key
- [x] Follow-up: key stays 36px (the 52px version was rejected). Compact color scale on the right, two info rows on the left, nearest rain added; current weather on full-screen and US views
- [x] Live renders checked in panel, full-screen and US views; tests pass

---

# Roads over radar (2026-11-25)

- [x] Draw roads on top of the echo; white outline slimmed to 1px per side
- [x] Before/after render from live radar; regression test added
- [x] Follow-up: NWS style, black chosen over red. Interstates only at 1px, dashed state borders (shared edges drawn once), city names from `radar_cities`
- [x] Full-screen preview rendered in a scratch copy from live radar; all tests pass
- [ ] User approves the preview, then commit, PR and merge (merging auto-deploys to the color display)

---

# Alerts for Franklin, colored by level (2026-11-26)

- [x] Alerts from api.weather.gov for `forecast_location` (the old page watched Davidson County)
- [x] Warning red / watch orange / advisory yellow; most urgent wins; statements ignored
- [x] Panel, banner and QR code follow; tests; full-screen preview
- [ ] User approves previews, then commit, PR and merge (with the radar change)

---

# Fixes after seeing the real screen (2026-11-26)

- [x] Advisory green; map lines white over blue/black echo (black vanished into the panel's navy blue)
- [x] Alert banner 21px to match the station bar; both labels centered on capital height
- [x] Panel QR no longer clipped: whole-pixel modules, shorter forecast link; preview decoded with OpenCV

## Review
- Previews rendered from live radar and a live advisory; user approved. Phone scan from the real panel is untested.
- The large QR on the full-screen radar is unchanged apart from its link.

---

# White alert text and inverted QR (2026-11-26)

- [x] White text on advisory and watch (warning already was)
- [x] QR codes white on black; full-screen QR now uses the same whole-pixel renderer

## Review
- User approved. OpenCV read the inverted panel QR only after un-inverting it; phone scanning is untested.
- The full-screen QR was not previewed or decoded.

---

# QR in the alert color (2026-11-26)

- [x] QR field takes the alert color, dots stay white (tinted after the panel B/W snap)

## Review
- User approved the sample. OpenCV read the codes only after converting them back to black on white;
  scanning the colored code from the real panel is untested. Full-screen QR not previewed.

---

# Solid white moon on alert screens (2026-11-26)

- [x] Draw the panel moon solid white after the alert color swap (normal screen unchanged)

## Review
- User approved the preview of advisory, watch and warning. The alert-screen moon no longer shows
  the phase shape; the phase name and percentage beside it still do.

---

# Holiday balloon parade (2026-11-26)

Original characters only. Preview before any commit.

- [x] Mac page: 11 more balloons (Twinkle, Mitzi, Jingle, Peppermint Pete, Nana Fruitcake, Maple, Bubbles, Doodle, raccoon band x3)
- [x] Franklin backdrop: Main Street, courthouse square + tree, theatre sign with editable greeting, carolers
- [x] Alive: snow + buildup, night mode, crowd with flags, Santa confetti, Christmas countdown, wind gust + runaway hat
- [x] Color display module: balloon of the day, parade snapshots, snow/rain from weather data
- [x] Verify with screenshots + tests; no change to what the display currently shows

## Review (preview stage, not committed)
- parade/holiday_parade.html: animated Franklin parade (25 original/local balloons + Santa finale), night,
  snow, crowd, carolers, confetti, countdown, wind, runaway hat, touch controls and an upright phone layout.
- modules/holiday_parade.py + tools/parade_sprites.py: seven-color stills. active_module is unchanged.
- Checked with headless Chromium screenshots on Linux. Not tried on a Mac, a phone or the color panel.
- Fixed while testing: sprites cropped by Chromium's minimum window width.

---

# Holiday parade: four public domain balloons (2026-11-26)

- [x] Draw 1928 black-and-white mouse, 1929 comic sailor, silent-era cat and 1883-book wooden boy, with no names shown
- [x] Re-export sprites; unnamed balloons are filed by art function and have no caption
- [x] Parade tests pass (14); previewed the large sprites and one street snapshot
- [x] User approved the preview; commit, PR and auto-merge

---

# Less screen flashing (2026-11-27)

- [x] Quiet: redraw hourly, alternating local and US view. Active (visible rain nearby or alert): every run
- [x] Quiet check counts only echo visible on the panel (faint echo had stopped the US view from ever showing)
- [x] Compare with what is on the panel, not the previous run
- [x] Drop the extra white clear before each color redraw; deep clear every 20th redraw against ghosting
- [x] Tests, plus a replay of the color display's logs to estimate redraw counts
- [ ] User approval before merge (merging deploys to the color display)

---

# SitRep severe map replaces the US view (2026-12-05)

Source: NWS Nashville's hand-built Situation Report PDF (`sitrep_url`). Its page 1 is a severe-weather outlook
map for the next day; the same URL is overwritten as the briefing changes.

- [x] modules/sitrep.py: fetch the PDF; find the page about severe storms / tornadoes (text), take its main
      landscape map, skip it when the PDF is older than `sitrep_max_age_hours` (36)
- [x] Render: map fitted to 640x480, quantized with the usual pipeline; a 160 px right column with the heading,
      when the SitRep was issued and the home temperature (text snapped to pure black/white)
- [x] generate(): in the US view's turn (quiet, once an hour) use the SitRep map when there is one, else the US map
- [x] config.yml: `sitrep_url`, `sitrep_max_age_hours`; off when no url
- [x] Tests (page picking, staleness, fallback), preview with the real PDF, then PR
- Not doing: flood / other SitRep maps (user skipped the question); showing it outside the quiet slot (user: "replace" the US view)
