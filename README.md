# Last Z farm helper

Sends gather marches on Last Z: Survival Shooter farm accounts running in BlueStacks on a Mac. It works over ADB (Android Debug Bridge) and finds buttons by template matching (comparing the screen against small cropped images). It never touches game files or logins. It only reads the screen and sends taps.

> Automation may break the game's terms of service. Use it on farm accounts only.

## What it does

Each cycle, per BlueStacks instance:

1. Checks the march queue for an idle (sleeping "zZ") squad. If there isn't one, it waits for the next cycle.
2. Search → resource tab (Lumberyard / Farmland / Mining Zone) → forces the level slider to **Lv.6** → Search.
3. Taps the tile → Gather → March.
4. Repeats until `max_marches` is reached or no squad is idle. Resources rotate in strict order (wood, food, ...).

The bot checks every 20-40 s for anything that's due. Before starting the gather flow it looks at the march queue on the world map, so busy squads cost one screenshot instead of a trip through the search panel.

Timed **routines** run whenever they're due:

- **alliance_help** (every 3-6 min): taps the handshake button left of Alliance, which helps every ally at once (healing, building, research). If the button isn't showing, nobody needs help and nothing is tapped.
- **auto_team_up** (every ~11.5 h): Event Center -> Danger Lurks -> Auto Team-Up -> Activate.
- **donate_tech** (every 100–130 min): Alliance → Alliance Techs → the leader's thumbs-up tech (checks the Develop, Combat and Dominator tabs) → taps the **blue zent Donate** button until attempts run out. The gem Donate button is never tapped: the bot only looks on the right half of the popup, and the zent template scores 0.40 against the gem button.
- **collect_hq** (every 60–100 min): Headquarters → city → taps all EXP, fuel, zent and silver bubbles, then re-centres and taps food and wood bubbles → World.
- **collect_explore** (every 8–9 h): taps the explorer chest → Collect → closes the reward screen. **Electricity is never collected**, because there's no template for it.

Every tap lands at a random point inside its button with a random hold time. Waits and check intervals are randomized too.

## Jobs: trucks and bounties, run by the same service

The farm bot is the only thing that drives the game. The truck hunt and the bounty tools are started by it when they're due (`jobs:` in `config.yaml`), one at a time, between marches and routines. A job that runs past its `max_minutes` is stopped, and a failed job is retried after `retry_minutes`. Everything logs to `logs/bot.log`.

| Job | How often | What it does |
|---|---|---|
| `truck_hunt` | every 40-50 min | Others' Trucks + Refresh until 1000 different trucks were seen (about 6 min). Shares trucks with 3+ gold frags, plundered at most once, to the Trucks chat. |
| `bounty_census` | every 50-70 min | Sweeps the next 4 servers of `bounty_census.servers` (the list rotates). Shares fresh finished bounties and saves the ones still running, with their finish times. |
| `bounty_follow` | every 4-6 min | Exits at once unless a saved bounty is finishing. Otherwise jumps to each one 20 s after it finishes and shares it. |

A bounty is shared only when all of this holds (`bounty_census:` in `config.yaml`):

- it has the rewards you asked for (`min_gold_books`, `min_boxes`);
- it finished no more than `max_finished_minutes` ago (10);
- it has been plundered at most `max_plundered` times (1; the game stops at 3);
- **after jumping to it, the game's fresh map data still shows it there.** A bounty the owner has collected is no longer sent, so it's skipped without opening anything.

Fixed-time routines (Friday recall and shield) always win: no job starts if it could still be running when one of them is due.

To change how often something runs, edit its `every_minutes` and run `./farm-start.sh` again. The manual tools (`./truck-hunt.sh`, `./bounty-census.sh`, `./truck-scout.sh`) still work: they ask the service to pause first.

### Capture helper

The hunt and the bounty tools read the game's own connection (read-only). Unattended runs can't type a password, so they use a root-owned script that does one fixed capture. `./farm-start.sh` prints the one-time setup commands if it's missing.

## Requirements

- macOS with BlueStacks, set to a fixed **1080x1920** resolution (the templates are cut at that size)
- `brew install android-platform-tools`
- Python 3 with `opencv-python-headless pyyaml numpy dpkt`

```bash
cd ~/GitHub/lastz-farm-bot
python3 -m venv .venv && source .venv/bin/activate
pip install opencv-python-headless pyyaml numpy dpkt
```

In BlueStacks: **Settings → Advanced → Android Debug Bridge** on. Then:

```bash
adb connect 127.0.0.1:5555
python3 farm_bot.py devices
```

## Commands

| Command | Purpose |
|---|---|
| `python3 farm_bot.py devices` | List ADB devices |
| `python3 farm_bot.py snap -d 127.0.0.1:5555` | Save a full screenshot (to crop new templates from) |
| `python3 farm_bot.py test -d 127.0.0.1:5555 -t <name>` | Match score for one template |
| `python3 farm_bot.py once -d 127.0.0.1:5555 -v` | One cycle with detailed logging |
| `python3 farm_bot.py run` | Run forever in the foreground |

## Running as a background service

```bash
source .venv/bin/activate
./farm-start.sh     # installs a launchd agent: runs in background, restarts on crash, starts at login
./farm-status.sh    # running/stopped, trucks and bounties over the last 24 h, next runs, then follows logs/bot.log
./farm-status.sh --once   # the summary only
./farm-stop.sh      # stop and remove from login startup
```

Run `./farm-start.sh` again after editing `config.yaml`.

The service runs under `caffeinate`, so the Mac won't idle-sleep. Closing the lid still sleeps it, which pauses everything. For overnight runs, keep it plugged in with the lid open. The display can turn off.

## Configuration (`config.yaml`)

- `devices`: one entry per BlueStacks instance (`serial`, `max_marches`, optional per-farm `resources`)
- `resources` + `shuffle_resources`: what to gather and in what order
- `cycle_minutes`: random interval between checks
- `active_hours`: optional run window (commented out = 24/7)
- `thresholds`: per-template match cutoffs
- `routines`: timed side tasks, each with `every_minutes`, `retry_minutes` and `steps` (`quiet: true` keeps a frequent one out of the log)
- `jobs`: the other scripts the bot runs (see above), each with `every_minutes`, `retry_minutes`, `max_minutes` and `run`
- `debug_keep_days`: delete the bot's own `debug/` screenshots older than this (off until you uncomment it)
- `reset_taps`: buttons to tap when backing out (for example `world_button` in the city, so the bot never presses back there)
- `gather_sequence` and routine `steps` use the same step types:
  - `find`: tap a template. Options:
    - `optional`
    - `repeat: N` to keep tapping while the button is still there
    - `region` to search only part of the screen
    - `offset` to tap relative to the match
    - `scroll_if_missing` to swipe until the template appears
    - `tap_if_missing` to try other tabs first
  - `ensure` + `fix`: confirm a state (for example `level_6`). If it's missing, press buttons N times and re-check.
  - `tap_frac`: tap a screen position given as a fraction
  - `back`, `sleep`

## Templates (`templates/`)

| File | Screen |
|---|---|
| `search_button` | Magnifying glass, world map |
| `resource_wood` / `resource_food` / `resource_zent` | Lumberyard / Farmland / Mining Zone tabs |
| `level_6`, `level_plus`, `level_minus` | Level slider in the search panel |
| `search_go` | Blue Search button |
| `gather_button` | Gather on the tile popup |
| `march_button` | March on the deploy panel |
| `idle_squad` | "zZ" on an idle squad in the march queue |
| `home_map` | Headquarters button, meaning the world map is showing (tap it to enter the city) |
| `world_button` | World button in the city (tap it to return to the map) |
| `alliance_button`, `alliance_techs` | Alliance menu → Alliance Techs |
| `tech_thumbs` | Leader's recommended tech (thumbs-up badge) |
| `tab_combat`, `tab_dominator` | Alliance tech tabs |
| `donate_zent` | Blue zent Donate button (never the gem one) |
| `popup_close`, `back_arrow` | Close the tech popup, back out of menus |
| `collect_exp`, `collect_zent`, `collect_food` | City collection bubbles |
| `help_hands` | Handshake (help all) button left of Alliance on the world map |

When a step fails, the bot saves a screenshot to `debug/`.

## Weekly Enemy Buster schedule (local Mac time)

- **Fri 20:30 → Sat 21:00:** no gather marches (`no_gather_windows`). Donations and collections keep running.
- **Fri 20:30:** `recall_troops` taps each squad with the gathering badge, then taps **Return**, repeating until none are left. It retries until 20:45.
- **Fri 21:00:** `shield_24h` goes HQ → World (map centres on your base) → base → Buff → Peace Shield → **Use** on the **24h** row only. It aborts unless the shield shows *Inactive* and the 24h row is where it expects. It never taps the gem *Purchase & Use* button.

Fixed-time routines use `at: ["Fri 20:30"]` and are checked every ~30 s, independent of the gather cycle.

## Emergency shield (`./emergency-shield.sh`)

Puts a 24h Peace Shield up right now, whatever the bot is doing.

```bash
./emergency-shield.sh                # use a 24h shield you own, otherwise buy one with diamonds
./emergency-shield.sh --no-diamonds  # only ever use one you own
./emergency-shield.sh --dry-run      # open the screen and say what it would tap; taps nothing there
./emergency-shield.sh --force        # also when a shield is already active
```

It takes the game from the farm bot at once (a running truck hunt or census is stopped and retried later), opens base -> Buff -> Peace Shield, and looks only at the 24h row: **Use** if you own one, otherwise **Purchase & Use**, which spends diamonds (2000 when this was written). It then checks for the **Activated** tag. If the tag doesn't appear, the game may be asking you to confirm the purchase: the script taps nothing more, opens a screenshot, and keeps the farm bot paused until you press Enter, so you can finish it by hand in BlueStacks.

The scheduled Friday shield is separate and still never spends diamonds.

## Gold-truck scout (`truck_scout.py`)

Sweeps another server's map for **S (gold) trucks carrying gold fragments** and shares each one with **(ReD)WaldoBigBish**. It never taps Plunder.

```bash
./truck-scout.sh                                 # asks which server
./truck-scout.sh -s 391                          # no prompt
./truck-scout.sh -s 391 --no-share --max-views 4 -v   # short test: finds and saves, doesn't share
```

What happens:

1. **Pauses the farm bot.** It writes `state/pause.request`. The farm bot finishes its current task and writes `state/paused.ack`. If the farm bot isn't running, this step is skipped. If the farm bot doesn't pause within `pause_wait_minutes`, the scout gives up and touches nothing.
2. **Jumps to the server:** Search → `#` box → server number → magnifier (`jump_steps`).
3. **Zooms out** with a two-finger pinch sent over ADB (`sendevent` on BlueStacks Virtual Touch). It uses small pinches and stops once **Rules** shows top-right. That's the truck level. Further out is the alliance-territory map, where trucks aren't drawn, so if it overshoots it pinches back in.
4. **Sweeps the map:** it drags to the top-left corner, then snakes row by row to the bottom. It detects the map's edge when a drag no longer moves the map, checking both image shift and the orange "you are here" box on the minimap.
5. On each screen it finds trucks **by colour** (olive paint, so any angle and burning ones match, and the teal-glowing state border doesn't) and opens each one:
   - The title isn't the gold **S Truck** → it's skipped.
   - The cargo row has no gold **S frag** piece → it's skipped.
   - Otherwise it saves a screenshot to `results/server<N>-<time>/` and **shares** the truck: share icon → the (ReD)WaldoBigBish row → checks that the confirm dialog names WaldoBigBish → **Share**. The same truck (by owner name) is never shared twice in one run.
6. Goes home (Headquarters → World) and **resumes the farm bot**, even after a Ctrl+C or a crash. As a backstop, the farm bot ignores any pause request older than 3 hours.

While the farm bot is paused, its fixed-time routines (the Fri 20:30 recall and the 21:00 shield) wait too.

Tools:

```bash
python3 truck_scout.py zoomtest -d 127.0.0.1:5555   # zoom to the truck level, save before/after to debug/
python3 truck_scout.py check -d 127.0.0.1:5555      # circle trucks, box S titles / gold frags on the current screen
```

Templates: `search_button`, `coord_go`, `zoomed_out_rules`, `truck_share`, `truck_s_badge`, `truck_gold_frag`, `share_to_waldo`, `share_confirm_waldo`, `share_confirm_button`, `share_close`. To share with someone else, crop their name from the share list into `share_to_waldo.png` and from the confirm dialog into `share_confirm_waldo.png`.

## Target finder (`./targets.sh`)

On demand, for any server: who is shielded and until when, which bases are open, and where to
teleport to have the most open bases nearby. It reads the game's map data (read-only), like the
truck and bounty tools.

```bash
./targets.sh -s 391                          # sweep server 391 now (pauses the farm bot, up to 8 min)
./targets.sh -s 391 --min-hq 24 --max-hq 30  # only HQs in that range
./targets.sh -s 391 --skip ReD ReDf NOX      # leave these tags out (default: targets.skip_alliances)
./targets.sh -s 391 --cached                 # no game time: use what the last sweep / find-player saved
./targets.sh -s 391 --discord                # also post the summary to the Discord webhook
python3 targets.py --pcap debug/overnight.pcap -s 392   # replay a saved capture
```

It prints three lists and saves every HQ to `results/targets-<server>-<time>.csv`:

1. **Shields ending soonest**: end time and time left.
2. **Best open bases**: score = (HQ / 30)^3, x1.5 if "farm" is in the name, x1.25 if the base's
   field 10 is older than `stale_days` (tagged `quiet?`; probably an inactive owner, not confirmed).
   The map has no resource counts, so this says who to scout, not what they hold.
3. **Best teleport spots**: the point with the most open-base score within `radius` tiles, then the
   next best among the rest. Teleport to the nearest free tile.

How shields are read: map field 11 on each HQ is the Peace Shield end time. On
`debug/overnight.pcap` every fresh value ran exactly 1h, 8h or 24h from when it appeared, and it
disappears when the owner breaks the shield by attacking. A shield is good until its end time; "no
shield" is only as fresh as the sighting, so re-run (or use the live sweep) right before you move.
`find-player.sh` now shows the shield too.

Settings are under `targets:` in `config.yaml`.

## Migration scores (`./migration-scores.sh`)

Opens every alliance member's profile and reads the migration score the game sends with it (about 20
minutes; pauses the farm bot). Prints the list with tiers and writes `results/migration-scores-*.csv`.

```bash
./migration-scores.sh                       # everyone; run again to pick up any it missed
./migration-scores.sh --list                # the saved list, no game time
./migration-scores.sh --tiers 60,160,270    # other cutoffs: where Medium, Advanced, Elite start (millions)
```

## Old schedulers

`old/` holds the scripts this replaced (`daily_cycle.py` and the `*-schedule.sh` launchd installers). `./farm-start.sh` removes their launchd entries. Delete the folder once you're happy with the new setup.

## To do

- Reconnect popup after the Mac wakes or the game drops its connection
- Optional fixed squad-to-resource pairing
- Second farm instance
