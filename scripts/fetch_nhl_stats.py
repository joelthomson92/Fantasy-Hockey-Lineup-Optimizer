"""Pull NHL regular-season stats into nhl-stats.json for the lineup app.

Source: the NHL's public web API (api-web.nhle.com/v1). The script used to ask
api.nhle.com/stats/rest for ready-made totals, but on 2026-12-17 that API began
refusing season and date filters (HTTP 400 "Unsupported request"), so totals
are now added up here from individual games:

  /score/{date}                 the day's games, plus each goal's strength and assists
  /gamecenter/{id}/boxscore     every player's line for one game
  /club-stats/{team}/{season}/2 full names, and a cross-check of the totals

Each day's games are saved once in data/nhl/{season}/{date}.json, so a normal
morning only downloads the last few days (re-read to pick up the NHL's scoring
corrections). The first run downloads the whole season so far and takes several
minutes; if it's interrupted, the next run carries on from the saved days.

Last season never changes, so its totals are copied forward from the existing
nhl-stats.json (set NHL_REFRESH_LAST=1 to rebuild them from box scores). The app
turns the totals into fantasy points with your league's scoring, so changing
scoring never needs a new download.

Standard library only. Run:  python scripts/fetch_nhl_stats.py [output path]
Optional env: NHL_SEASON=20262027 (default: worked out from today's date).
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("NHL_API_BASE", "https://api-web.nhle.com/v1")
PAUSE = float(os.environ.get("NHL_PAUSE", "0.15"))  # seconds between requests
RECHECK_DAYS = 3  # re-read this many recent days for scoring corrections
SKATER_COLS = ["gp", "g", "a", "pm", "pim", "ppg", "ppp", "shg", "shp", "gwg", "sog", "hit", "blk"]
GOALIE_COLS = ["gp", "gs", "w", "l", "otl", "ga", "sv", "sho"]
WINDOWS = ["season", "l30", "l14", "last"]


class StatsError(Exception):
    """A problem worth showing on the Actions page as one readable line."""


def eastern_today():
    # Toronto is UTC-4 in the regular season's fall/spring and UTC-5 in winter;
    # games end late, so "yesterday" in either offset is the last full day.
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)).date()


def season_id(day):
    start = day.year if day.month >= 8 else day.year - 1
    return f"{start}{start + 1}"


def get_json(path, tries=5):
    url = f"{BASE}{path}"
    req = urllib.request.Request(url, headers={"User-Agent": "lineup-optimizer-stats/2.0", "Accept": "application/json"})
    for attempt in range(tries):
        wait = 3 * (attempt + 1)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
            time.sleep(PAUSE)
            return data
        except urllib.error.HTTPError as e:
            body = e.read(300).decode("utf-8", "replace").strip()
            problem = f"HTTP {e.code} from {url}: {body}"
            if e.code < 500 and e.code not in (408, 429):
                raise StatsError(problem)  # the request itself was refused; retrying won't help
            if e.code == 429:
                after = e.headers.get("Retry-After", "")
                wait = min(120, int(after)) if after.isdigit() else 15 * (attempt + 1)
        except Exception as e:  # network hiccup or a garbled reply
            problem = f"{type(e).__name__} from {url}: {e}"
        if attempt == tries - 1:
            raise StatsError(problem)
        print(f"  retry in {wait}s after {problem}", file=sys.stderr)
        time.sleep(wait)


def played(p):
    return p.get("toi", "00:00") not in ("", "0:00", "00:00")


def read_game(g):
    """One finished game -> per-player lines in SKATER_COLS / GOALIE_COLS order."""
    box = get_json(f"/gamecenter/{g['id']}/boxscore")
    teams = {"awayTeam": g["awayTeam"]["abbrev"], "homeTeam": g["homeTeam"]["abbrev"]}
    # The shootout winner is listed as a goal but doesn't count in anyone's stats.
    goals = [x for x in g.get("goals", []) if x.get("periodDescriptor", {}).get("periodType") != "SO"]
    scored = {t: [x for x in goals if x["teamAbbrev"] == t] for t in teams.values()}

    pp_pts, sh_goals, sh_pts = {}, {}, {}
    for x in goals:
        ids = [x["playerId"]] + [a["playerId"] for a in x.get("assists", [])]
        if x.get("strength") == "pp":
            for i in ids:
                pp_pts[i] = pp_pts.get(i, 0) + 1
        elif x.get("strength") == "sh":
            sh_goals[ids[0]] = sh_goals.get(ids[0], 0) + 1
            for i in ids:
                sh_pts[i] = sh_pts.get(i, 0) + 1

    # Game winner: the goal that put the winners one past the losers' final count.
    # Nobody gets one when the game is settled in a shootout.
    low, high = sorted(scored.values(), key=len)
    winner = high[len(low)]["playerId"] if len(high) > len(low) else None

    out = {"id": g["id"], "skaters": {}, "goalies": {}}
    box_goals = 0
    for side, team in teams.items():
        stats = box["playerByGameStats"][side]
        for p in stats["forwards"] + stats["defense"]:
            if not played(p):
                continue
            i = p["playerId"]
            box_goals += p["goals"]
            out["skaters"][str(i)] = [team, p["position"], p["name"]["default"],
                                      [1, p["goals"], p["assists"], p["plusMinus"], p["pim"], p["powerPlayGoals"],
                                       pp_pts.get(i, 0), sh_goals.get(i, 0), sh_pts.get(i, 0), int(i == winner),
                                       p["sog"], p["hits"], p["blockedShots"]]]
        in_net = [p for p in stats["goalies"] if played(p)]
        allowed = sum(len(v) for t, v in scored.items() if t != team)
        for p in in_net:
            d = p.get("decision", "")
            out["goalies"][str(p["playerId"])] = [team, "G", p["name"]["default"],
                                                  [1, int(bool(p.get("starter"))), int(d == "W"), int(d == "L"), int(d == "O"),
                                                   p["goalsAgainst"], p["saves"], int(allowed == 0 and len(in_net) == 1)]]
    # A goalie's own goal isn't in the box score's goalie line, so allow for that.
    goalie_ids = {int(i) for i in out["goalies"]}
    listed = sum(1 for x in goals if x["playerId"] not in goalie_ids)
    if not out["skaters"] or not out["goalies"]:
        raise StatsError(f"game {g['id']} is final but its box score is empty")
    if listed != box_goals:
        print(f"  game {g['id']}: goal list has {listed}, box score has {box_goals}; will re-read next run", file=sys.stderr)
        return out, False
    return out, True


def read_day(day):
    """All finished regular-season games on one date, and whether the day is settled."""
    games, done = [], True
    for g in get_json(f"/score/{day}").get("games", []):
        if g.get("gameType") != 2 or g.get("gameDate") != day:
            continue
        if g.get("gameState") in ("OFF", "FINAL"):
            game, ok = read_game(g)
            games.append(game)
            done = done and ok
        elif g.get("gameScheduleState") not in ("PPD", "CNCL"):
            done = False  # still being played
    return {"date": day, "done": done, "games": games}


def load_season(season, as_of, cache_dir):
    """Every day of one season up to as_of, from the saved files where possible."""
    start = dt.date(int(season[:4]), 9, 15)
    end = min(as_of, dt.date(int(season[4:]), 4, 30))
    folder = os.path.join(cache_dir, season)
    os.makedirs(folder, exist_ok=True)
    days, fresh = [], 0
    for n in range((end - start).days + 1):
        d = start + dt.timedelta(days=n)
        path = os.path.join(folder, f"{d}.json")
        rec = None
        if (as_of - d).days >= RECHECK_DAYS and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                rec = json.load(f)
        if not rec or not rec["done"]:
            rec = read_day(d.isoformat())
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, separators=(",", ":"))
            fresh += len(rec["games"])
            if rec["games"]:
                print(f"  {d}: {len(rec['games'])} games" + ("" if rec["done"] else " (not settled yet)"), flush=True)
        days.append(rec)
    print(f"{season}: {sum(len(r['games']) for r in days)} games, {fresh} downloaded now")
    return days


def add_up(days, group, since=None):
    """{player id: [team, position, short name, totals]}; the latest game sets the team."""
    total = {}
    for rec in days:
        if since and rec["date"] < since:
            continue
        for game in rec["games"]:
            for pid, (team, pos, name, vals) in game[group].items():
                have = total.get(pid)
                total[pid] = [team, pos, name, [a + b for a, b in zip(have[3], vals)] if have else list(vals)]
    return total


def club_totals(season, days):
    """The NHL's own season totals and full names, team by team."""
    teams = sorted({v[0] for rec in days for game in rec["games"] for v in game["skaters"].values()})
    names, totals = {}, {"skaters": {}, "goalies": {}}
    skater_keys = ["gamesPlayed", "goals", "assists", "plusMinus", "penaltyMinutes", "powerPlayGoals",
                   "shorthandedGoals", "gameWinningGoals", "shots"]
    goalie_keys = ["gamesPlayed", "gamesStarted", "wins", "losses", "overtimeLosses", "goalsAgainst", "saves", "shutouts"]
    for team in teams:
        doc = get_json(f"/club-stats/{team}/{season}/2")
        for group, keys in (("skaters", skater_keys), ("goalies", goalie_keys)):
            for p in doc.get(group, []):
                pid = str(p["playerId"])
                names[pid] = f"{p['firstName']['default']} {p['lastName']['default']}"
                vals = [int(p.get(k) or 0) for k in keys]
                have = totals[group].get(pid)
                totals[group][pid] = [a + b for a, b in zip(have, vals)] if have else vals
    return names, totals


def cross_check(mine, club):
    """Compare our season totals with the NHL's, for players with the same games played."""
    for group, pick in (("skaters", [0, 1, 2, 3, 4, 5, 7, 9, 10]), ("goalies", range(8))):
        cols = SKATER_COLS if group == "skaters" else GOALIE_COLS
        same = off = skipped = 0
        for pid, theirs in club[group].items():
            ours = [mine[group][pid][3][i] for i in pick] if pid in mine[group] else None
            if not ours or ours[0] != theirs[0]:
                skipped += 1
            elif ours == theirs:
                same += 1
            else:
                off += 1
                if off <= 10:
                    bad = ", ".join(f"{cols[i]} {a} vs NHL {b}" for i, a, b in zip(pick, ours, theirs) if a != b)
                    print(f"  {mine[group][pid][2]} ({pid}): {bad}")
        print(f"check {group}: {same} match the NHL's totals, {off} differ, {skipped} have a different games-played count")


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "nhl-stats.json"
    cache_dir = os.path.join(os.path.dirname(os.path.abspath(out_path)), "data", "nhl")
    as_of = eastern_today() - dt.timedelta(days=1)
    season = os.environ.get("NHL_SEASON") or season_id(as_of)
    prev = f"{int(season[:4]) - 1}{season[:4]}"
    since = {"season": None,
             "l30": (as_of - dt.timedelta(days=29)).isoformat(),
             "l14": (as_of - dt.timedelta(days=13)).isoformat()}
    old = {}
    if os.path.exists(out_path):
        try:
            with open(out_path, encoding="utf-8") as f:
                old = json.load(f)
        except ValueError:
            pass

    days = load_season(season, as_of, cache_dir)
    names, club = club_totals(season, days)
    result = {"skaters": {}, "goalies": {}}
    mine = {}
    for group, people in result.items():
        for w in ("season", "l30", "l14"):
            totals = add_up(days, group, since[w])
            if w == "season":
                mine[group] = totals
            for pid, (team, pos, short, vals) in totals.items():
                rec = people.setdefault(pid, [names.get(pid, short), team, pos, None, None, None, None])
                rec[3 + WINDOWS.index(w)] = vals

    # last season: copy forward from the previous file when it's there
    if old.get("lastSeason") == prev and not os.environ.get("NHL_REFRESH_LAST"):
        print(f"last season: {prev} reused from {out_path}")
        for group, people in result.items():
            for pid, rec in old.get(group, {}).items():
                if len(rec) > 6 and rec[6]:
                    people.setdefault(pid, rec[:3] + [None] * 4)[6] = rec[6]
    else:
        last_days = load_season(prev, as_of, cache_dir)
        last_names, _ = club_totals(prev, last_days)
        for group, people in result.items():
            for pid, (_, pos, short, vals) in add_up(last_days, group).items():
                # no team: where he was last season may not be where he is now
                people.setdefault(pid, [last_names.get(pid, short), "", pos] + [None] * 4)[6] = vals

    cross_check(mine, club)

    # Season totals only ever go up. If they dropped, data went missing: keep the old file.
    def games_played(doc):
        return sum(r[3][0] for r in doc.get("skaters", {}).values() if r[3])
    before, now = games_played(old) if old.get("season") == season else 0, games_played(result)
    if now < before * 0.99:
        raise StatsError(f"season totals shrank ({before} -> {now} skater games); kept the previous {out_path}")

    doc = {"app": "nhl-stats", "format": 1, "season": season, "lastSeason": prev, "asOf": as_of.isoformat(),
           "fetchedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "windows": {**since, "last": prev}, "skaterCols": SKATER_COLS, "goalieCols": GOALIE_COLS, **result}
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print(f"wrote {out_path}: {len(result['skaters'])} skaters, {len(result['goalies'])} goalies, as of {as_of}")


if __name__ == "__main__":
    try:
        main()
    except StatsError as e:
        sys.stdout.flush()
        print(f"::error title=NHL stats refresh failed::{e}")  # shows on the run's summary page
        sys.exit(1)
