"""
WelcomeHome AppDaemon app: light the way when someone comes home at night.

hass H-65 (owner request 2026-12-02). While the house is in night mode
(irisone.time_state == "night"), an adult who has been away comes home: the
welcome lights (group.welcome_home_lightning) that are off come on at once.
They go off again, room by room with random delays, once every adult who is
home is in bed (home + phone charging + phone in the bedroom, held 3 min), or
at a safety cap after the last arrival.

Arrival signals, in the order they were measured to fire (H-65.2, 20 arrivals):
  1. the person's GPS state becomes "home" after >= min_away (first, every time);
  2. the driveway camera sees a person while an away adult's phone is near home;
  3. the Bermuda BLE tracker becomes "home" for an away adult (late, a fallback).

Only lights that were off before the welcome are switched, and only those are
switched off again: a light the night scene keeps on (entré ute) stays on, and
a light a person switched by hand while welcome is active is left alone.

The decision logic is the pure class `Welcome`; the AppDaemon class only feeds
it states and carries out the actions it returns.

Copyright (c) 2026 the_louie
BSD 2-Clause License - see LICENSE file for details
"""

import json
import math
import os
import random
from dataclasses import dataclass, field

import appdaemon.plugins.hass.hassapi as hass

NIGHT = "night"
DEFAULTS = {
    "min_away_s": 900,        # away at least 15 min before a "home" counts as arriving
    "in_bed_hold_s": 180,     # in-bed signal held this long
    "min_on_s": 300,          # never switch off sooner than this after an arrival
    "cap_s": 7200,            # off anyway this long after the last arrival
    "reassert_s": 960,        # re-check once: a running night-scene stagger takes <= 15 min
    "approach_m": 3000,       # driveway trigger: away adult's phone within this distance
    "approach_fresh_s": 900,  # ... and its GPS position no older than this
    "light_delay_min": 2, "light_delay_max": 5,
    "room_delay_min": 60, "room_delay_max": 300,
}


def distance_m(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def in_bed_candidate(home, charging, area, charging_states, bedroom) -> bool:
    """Home, phone charging, phone in the bedroom. Anything missing is False (H-60)."""
    if not home or not charging or not area:
        return False
    return (home == "home" and str(charging).lower() in charging_states
            and str(area).casefold() == bedroom.casefold())


def stagger_plan(entities, area_of, cfg, rnd=random) -> list[tuple[float, str]]:
    """(delay_s, entity) for a room-by-room switch-off in random room order."""
    rooms: dict[str, list[str]] = {}
    for e in entities:
        rooms.setdefault(area_of.get(e, "unknown"), []).append(e)
    order = list(rooms)
    rnd.shuffle(order)
    plan, t = [], 0.0
    for n, room in enumerate(order):
        if n:
            t += rnd.uniform(cfg["room_delay_min"], cfg["room_delay_max"])
        for i, e in enumerate(rooms[room]):
            if i:
                t += rnd.uniform(cfg["light_delay_min"], cfg["light_delay_max"])
            plan.append((round(t, 1), e))
    return plan


@dataclass
class Welcome:
    """Pure decision core. Times are epoch seconds. Methods return actions:
    ("on", [entities]) / ("off", [entities], reason) / ("log", text)."""

    persons: list[str]
    cfg: dict
    active: bool = False
    last_arrival: float | None = None
    switched: list[str] = field(default_factory=list)   # entities welcome turned on
    manual: list[str] = field(default_factory=list)     # changed by hand while active
    reassert_at: float | None = None
    away_since: dict = field(default_factory=dict)      # person -> epoch, absent = home
    bed_since: dict = field(default_factory=dict)       # person -> epoch in-bed began

    # --- persistence -------------------------------------------------------
    def dump(self) -> dict:
        return {k: getattr(self, k) for k in
                ("active", "last_arrival", "switched", "manual", "reassert_at",
                 "away_since", "bed_since")}

    def load(self, d: dict) -> None:
        for k, v in (d or {}).items():
            if hasattr(self, k):
                setattr(self, k, v)

    # --- signals -----------------------------------------------------------
    def was_away(self, person, now) -> bool:
        since = self.away_since.get(person)
        return since is not None and now - since >= self.cfg["min_away_s"]

    def gps(self, person, state, now, time_state, lights_off):
        """The person's GPS/person state changed."""
        if state == "home":
            arriving = self.was_away(person, now)
            self.away_since.pop(person, None)
            if arriving:
                return self.arrival(f"{person} home (GPS)", now, time_state, lights_off)
            return []
        if state not in ("", "unknown", "unavailable"):
            self.away_since.setdefault(person, now)
        return []

    def ble_home(self, person, now, time_state, lights_off):
        """Bermuda says home. Only an adult GPS has had away long enough counts."""
        if self.was_away(person, now):
            return self.arrival(f"{person} home (Bluetooth)", now, time_state, lights_off)
        return []

    def driveway(self, near: dict, now, time_state, lights_off):
        """A person on the driveway camera. near: person -> metres from home (fresh GPS)."""
        close = [p for p, m in near.items()
                 if m is not None and m <= self.cfg["approach_m"] and self.was_away(p, now)]
        if close:
            return self.arrival(f"driveway person, {'/'.join(close)} near", now,
                                time_state, lights_off)
        return []

    def arrival(self, why, now, time_state, lights_off):
        if time_state != NIGHT:
            return [("log", f"arrival ignored, not night ({time_state}): {why}")]
        self.last_arrival = now
        self.reassert_at = now + self.cfg["reassert_s"]
        new = [e for e in lights_off if e not in self.switched and e not in self.manual]
        self.switched += new
        first = not self.active
        self.active = True
        text = (f"{'welcome' if first else 'another arrival'}: {why}; "
                f"on {len(new)}, {len(self.switched)} held")
        acts = [("log", text)]
        return acts + ([("on", new)] if new else [])

    def manual_change(self, entity):
        """A person switched a welcome light by hand: leave it alone from now on."""
        if self.active and entity not in self.manual:
            self.manual.append(entity)
            if entity in self.switched:
                self.switched.remove(entity)

    def tick(self, now, time_state, in_bed: dict, home: list, lights_off):
        """Once a minute. in_bed: person -> bool (instant), home: persons home by GPS."""
        for p in self.persons:
            if in_bed.get(p):
                self.bed_since.setdefault(p, now)
            else:
                self.bed_since.pop(p, None)
        if not self.active:
            return []
        if time_state != NIGHT:
            self._reset()
            return [("log", f"night ended ({time_state}): automatic_lights takes over")]
        held = [p for p in home
                if p in self.bed_since and now - self.bed_since[p] >= self.cfg["in_bed_hold_s"]]
        age = now - (self.last_arrival or now)
        if home and len(held) == len(home) and age >= self.cfg["min_on_s"]:
            return self._off(f"all home in bed ({'/'.join(held)})")
        if age >= self.cfg["cap_s"]:
            return self._off(f"cap {self.cfg['cap_s'] // 60} min after the last arrival")
        if self.reassert_at is not None and now >= self.reassert_at:
            self.reassert_at = None
            again = [e for e in self.switched if e in lights_off]
            if again:
                return [("log", f"re-assert: {len(again)} welcome light(s) were off"),
                        ("on", again)]
        return []

    def _off(self, reason):
        off = list(self.switched)
        self._reset()
        return [("off", off, reason)]

    def _reset(self):
        self.active, self.last_arrival, self.reassert_at = False, None, None
        self.switched, self.manual = [], []


def validate(args) -> dict:
    """Config shape errors raise (fail loud, like the other apps)."""
    persons = args.get("persons")
    if not isinstance(persons, dict) or not persons:
        raise ValueError("persons: mapping of name -> signals")
    for name, s in persons.items():
        if not isinstance(s, dict) or "person" not in s or "charging" not in s:
            raise ValueError(f"persons.{name}: 'person' and 'charging' are required")
        unknown = set(s) - {"person", "tracker", "charging", "charging_states", "area", "ble"}
        if unknown:
            raise ValueError(f"persons.{name}: unknown keys {sorted(unknown)}")
    if not str(args.get("group", "")).startswith("group."):
        raise ValueError("group: e.g. group.welcome_home_lightning")
    if not str(args.get("state_file", "")).startswith("/"):
        raise ValueError("state_file: absolute path")
    cfg = dict(DEFAULTS)
    for k in DEFAULTS:
        if k in args:
            v = args[k]
            if not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"{k}: a number >= 0")
            cfg[k] = v
    if cfg["room_delay_min"] > cfg["room_delay_max"] or cfg["light_delay_min"] > cfg["light_delay_max"]:
        raise ValueError("delay min must be <= max")
    return {
        "persons": persons, "group": args["group"], "state_file": args["state_file"],
        "bedroom": args.get("bedroom_area", "Sovrum"),
        "driveway": args.get("driveway_person"),
        "time_state": args.get("time_state_entity", "irisone.time_state"),
        "area_override": dict(args.get("area_override") or {}),
        "dry_run": bool(args.get("dry_run", False)),
        "cfg": cfg,
    }


class WelcomeHome(hass.Hass):
    """AppDaemon wrapper: feeds Welcome and carries out its actions."""

    def initialize(self):
        self.c = validate(self.args)
        self.w = Welcome(list(self.c["persons"]), self.c["cfg"])
        self._own_cmd: dict[str, float] = {}   # entity -> epoch of our last command
        self._timers = []
        try:
            with open(self.c["state_file"], encoding="utf-8") as f:
                self.w.load(json.load(f))
            self.log(f"[WH002] state restored: active={self.w.active}, "
                     f"held={len(self.w.switched)}, away={sorted(self.w.away_since)}")
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            self.log(f"[WH003] state file unreadable, starting clean: {e}", level="WARNING")
        now = self._now()
        for name, s in self.c["persons"].items():
            for key in ("person", "tracker", "charging", "area", "ble"):
                if s.get(key) and not self.entity_exists(s[key]):
                    self.log(f"[WH004] {name}.{key}: {s[key]} does not exist", level="ERROR")
            st = self._s(s["person"])
            if st and st != "home":
                self.w.away_since.setdefault(name, now)   # unknown departure: count from now
            elif st == "home":
                self.w.away_since.pop(name, None)
            self.listen_state(self._on_person, s["person"], name=name)
            if s.get("ble"):
                self.listen_state(self._on_ble, s["ble"], new="home", name=name)
        if self.c["driveway"]:
            self.listen_state(self._on_driveway, self.c["driveway"], new="on")
        for e in self._members():
            self.listen_state(self._on_light, e, attribute="all")
        self.run_every(self._tick, "now+10", 60)
        self._save()
        self.log(f"[WH001] welcome home up: {len(self.c['persons'])} person(s), "
                 f"{len(self._members())} lights in {self.c['group']}, "
                 f"driveway={self.c['driveway']}, dry_run={self.c['dry_run']}, "
                 f"away={sorted(self.w.away_since)}")

    # --- helpers -----------------------------------------------------------
    def _now(self) -> float:
        return self.get_now().timestamp()

    def _s(self, ent, attribute=None):
        if not ent:
            return ""
        v = self.get_state(ent, attribute=attribute) if attribute else self.get_state(ent)
        return "" if v in (None, "unknown", "unavailable") else v

    def _members(self) -> list[str]:
        return list(self.get_state(self.c["group"], attribute="entity_id") or [])

    def _lights_off(self) -> list[str]:
        return [e for e in self._members() if self.get_state(e) == "off"]

    def _ts(self):
        return self._s(self.c["time_state"])

    def _save(self):
        tmp = self.c["state_file"] + ".tmp"
        os.makedirs(os.path.dirname(self.c["state_file"]), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.w.dump(), f)
        os.replace(tmp, self.c["state_file"])

    def _area_of(self, entities):
        """entity -> area, for the room-by-room stagger (same lookup as automatic_lights)."""
        found = {}
        try:
            for area in self.areas() or []:
                for e in self.area_entities(area) or []:
                    found[e] = area
        except Exception as err:  # an area is only a stagger hint
            self.log(f"[WH005] area lookup failed, one room: {err}", level="WARNING")
        return {e: self.c["area_override"].get(e) or found.get(e, "unknown") for e in entities}

    # --- actions -------------------------------------------------------------
    def _do(self, actions):
        for a in actions:
            if a[0] == "log":
                self.log(f"[WH010] {a[1]}")
            elif a[0] == "on":
                self.log(f"[WH011] on now: {a[1]}{' (dry run)' if self.c['dry_run'] else ''}")
                if not self.c["dry_run"]:
                    for e in a[1]:
                        self._own_cmd[e] = self._now()
                        self.turn_on(e)
            elif a[0] == "off":
                plan = stagger_plan(a[1], self._area_of(a[1]), self.c["cfg"])
                self.log(f"[WH012] off ({a[2]}), room by room over "
                         f"{plan[-1][0] if plan else 0:.0f} s: {[e for _, e in plan]}"
                         f"{' (dry run)' if self.c['dry_run'] else ''}")
                if not self.c["dry_run"]:
                    for h in self._timers:
                        self.cancel_timer(h, silent=True)
                    self._timers = [self.run_in(self._off_one, max(delay, 0.1), entity=e)
                                    for delay, e in plan]
        self._save()

    def _off_one(self, kwargs):
        e = kwargs["entity"]
        if self.w.active:
            return   # a new arrival came in during the stagger: keep it on
        if self.get_state(e) == "on":
            self._own_cmd[e] = self._now()
            self.turn_off(e)

    # --- callbacks -----------------------------------------------------------
    def _on_person(self, entity, attribute, old, new, kwargs):
        self._do(self.w.gps(kwargs["name"], new or "", self._now(), self._ts(),
                            self._lights_off()))

    def _on_ble(self, entity, attribute, old, new, kwargs):
        self._do(self.w.ble_home(kwargs["name"], self._now(), self._ts(), self._lights_off()))

    def _on_driveway(self, entity, attribute, old, new, kwargs):
        now = self._now()
        hlat = self.get_state("zone.home", attribute="latitude")
        hlon = self.get_state("zone.home", attribute="longitude")
        near = {}
        for name, s in self.c["persons"].items():
            tr = s.get("tracker") or s["person"]
            lat = self.get_state(tr, attribute="latitude")
            lon = self.get_state(tr, attribute="longitude")
            upd = self.get_state(tr, attribute="last_updated")
            fresh = False
            if upd:
                try:
                    fresh = now - self.convert_utc(upd).timestamp() <= self.c["cfg"]["approach_fresh_s"]
                except (ValueError, TypeError):
                    fresh = False
            if None not in (lat, lon, hlat, hlon) and fresh:
                near[name] = distance_m(float(lat), float(lon), float(hlat), float(hlon))
        self._do(self.w.driveway(near, now, self._ts(), self._lights_off()))

    def _on_light(self, entity, attribute, old, new, kwargs):
        if not self.w.active or not isinstance(new, dict) or not isinstance(old, dict):
            return
        if new.get("state") == old.get("state"):
            return
        user = ((new.get("context") or {}).get("user_id"))
        ours = self._now() - self._own_cmd.get(entity, 0) < 30
        if user and not ours:
            self.w.manual_change(entity)
            self.log(f"[WH013] {entity} switched by hand to {new.get('state')}: left alone")
            self._save()

    def _tick(self, kwargs):
        now = self._now()
        in_bed, home = {}, []
        for name, s in self.c["persons"].items():
            st = self._s(s["person"])
            if st == "home":
                home.append(name)
            states = [x.lower() for x in s.get("charging_states", ["charging", "full"])]
            in_bed[name] = in_bed_candidate(st, self._s(s["charging"]), self._s(s.get("area")),
                                            states, self.c["bedroom"])
        acts = self.w.tick(now, self._ts(), in_bed, home, self._lights_off())
        if acts:
            self._do(acts)
