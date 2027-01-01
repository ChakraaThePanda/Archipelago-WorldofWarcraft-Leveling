"""
Archipelago desktop "bridge" client for the World of Warcraft Leveling apworld.

WoW's Lua addon sandbox has never exposed sockets or live file I/O to addons, which holds
true across Vanilla through Mists of Pandaria and every other client version. So the
actual Archipelago connection lives here, in this ordinary desktop Python process, and
talks to the WoW addon (ArchipelagoWoW, under addon/ in this repo) purely through two
SavedVariables files on disk:

  * ArchipelagoWoWDB (written by the game itself, at logout/ReloadUI only -- we only
    ever READ this file, see _handle_addon_file_change below). Its `pendingChecks` are
    level numbers the addon wants checked but hasn't seen confirmed yet.
  * ArchipelagoWoW_BridgeDB (written only by us, read by the game at its next login --
    see _write_bridge_file/_build_bridge_db below). Tells the addon what's connected,
    what the AP server has actually acked, and what items have arrived.

NOTE: this client connects to the Archipelago server the same way any other Archipelago
client does -- its own console/GUI (e.g. `/connect host:port`, or the GUI's connect
fields). There is deliberately no server-address/slot/password configuration on the
addon side at all (that was tried and reverted -- see
addon/README.md) -- the two things are independent: which AP *server/slot* you're
connected to is decided here, in this process, exactly like every other AP client;
which WoW *character* this process reads/writes SavedVariables for is a completely
separate question, resolved below (see "WHICH CHARACTER").

Both are plain Lua table literals; see savedvariables_io.py for the (deliberately
restricted, no-eval) parser/serializer used on both sides of that exchange.

Since the WoW client can only flush SavedVariables to disk at logout or ReloadUI(), the
addon's own log already says outright that there's no live/instant signaling -- this
client's whole job is to poll ArchipelagoWoWDB's mtime (every POLL_INTERVAL_SECONDS) and
react whenever it changes. Do not add filesystem-event watching or chat-log tailing here;
that idea was explicitly floated and explicitly deferred to a separate future experiment.

Structure/launch() pattern built on the standard Archipelago CommonClient usage --
server_loop/CommonContext/ClientCommandProcessor/get_base_parser/gui_enabled are all used
the normal way. This module is loaded by worlds/wow_leveling/__init__.py via
`from .WoWLevelingClient import launch as Main`.

WHICH CHARACTER: a WoW install can have many <Account>/<Realm>/<Character> combinations
under WTF/Account/, and on a machine used for more than one throwaway test character (or
one used for multiple realms/servers at once), "just pick whichever SavedVariables file
changed most recently" is a real footgun: logging into an unrelated alt for two minutes
to check mail would silently steal "active" status from the character actually playing
this room. So this is always explicit, never guessed, even with only one candidate:

  * /wow lists every character with an ArchipelagoWoW.lua (as
    "<Account>/<Realm>/<Character>", read straight from each file's own path, since
    SavedVariables layout already encodes this and the addon never needs to duplicate
    it) and lets you pin one by index or name.
  * The pin is remembered separately per slot in each Archipelago room (keyed by the
    room's seed_name, the same id the server sends once per generated multiworld in its
    RoomInfo packet, plus the connected team and slot), not as one single global choice.
    So a new slot never has anything pre-selected, and two WoW slots in the same seed or
    several rooms at once each keep their own pin; see _room_key/_apply_room_pin below.
  * Until this slot has a pin (or if the pinned character's file is gone), nothing is
    read, sent or written at all.

The bridge reply is always written into that same character's SavedVariables folder,
since SavedVariables are strictly per-character and the addon can only ever read its own
folder back.
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import sys
import threading
import time
import typing

import Utils
from CommonClient import gui_enabled, logger, get_base_parser, CommonContext, ClientCommandProcessor, server_loop
from NetUtils import ClientStatus

# Universal Tracker (optional, player-installed apworld) -- if present, inheriting from its
# TrackerGameContext instead of plain CommonContext gets this client a tracker tab and
# in-logic location coloring for free, derived from this world's own create_regions/rules
# rather than a separate poptracker pack. WoWLevelingContext.on_package's added
# super().on_package(cmd, args) call below is what actually feeds it RoomInfo/Connected/
# RoomUpdate. Falls back to plain CommonContext, no behavior change at all, when Universal
# Tracker isn't installed -- this client never bundles or requires it.
tracker_loaded = False
try:
    from worlds.tracker.TrackerClient import TrackerGameContext as SuperContext
    tracker_loaded = True
except ModuleNotFoundError:
    from CommonClient import CommonContext as SuperContext

from .savedvariables_io import LuaParseError, parse_saved_variables, dumps_lua_assignment, lua_table_to_list

# Both of these are the same package this client ships inside -- read-only imports here,
# never modified by this client. Both define `game = "World of Warcraft Leveling"` (see
# Items.py's WoWLevelingItem.game and __init__.py's WoWLevelingWorld.game / the registered
# Component("WoW Leveling Client", ...)); this constant, and the Component-name strings
# stripped in launch() below, must stay in sync with those two files if either ever
# changes the game name or Component name.
from .Items import (
    item_table as _item_table,
    GOLD_ITEM_NAME as _GOLD_ITEM_NAME,
    PROGRESSIVE_LEVELS_ITEM_NAME as _PROGRESSIVE_LEVELS_ITEM_NAME,
    SEQUENTIAL_LEVEL_ITEMS as _SEQUENTIAL_LEVEL_ITEMS,
)
from .Locations import LocationData as _LocationData, location_table as _location_table
from .Options import Goal as _GoalOption, Faction as _FactionOption
from .Regions import BRACKET_MAX_LEVEL as _BRACKET_MAX_LEVEL

GAME_NAME = "World of Warcraft Leveling"

ADDON_SV_FILENAME = "ArchipelagoWoW.lua"
BRIDGE_SV_FILENAME = "ArchipelagoWoW_Bridge.lua"
ADDON_DB_VAR = "ArchipelagoWoWDB"
BRIDGE_DB_VAR = "ArchipelagoWoW_BridgeDB"

# Short on purpose: sending a check and getting the resulting item back is a round trip
# (this poll tick sends LocationChecks, the server's ReceivedItems reply arrives some time
# later, handled asynchronously by on_package -- NOT within this same tick). Whatever this
# tick writes to the bridge file is only as fresh as the last completed round trip, so a
# long interval here directly means a longer window where clicking Sync Now shows stale
# data and needs a second reload to catch up (confirmed live: at 2.0s this was genuinely
# noticeable). 0.5s keeps that window well under normal human reaction time instead.
POLL_INTERVAL_SECONDS = 0.5
# How often the bridge file gets rewritten on disk even when nothing in it actually
# changed, purely so lastSyncEpoch (the addon's "synced Xs ago" display) doesn't go stale
# during an idle period. Deliberately much longer than POLL_INTERVAL_SECONDS: writing this
# file on literally every poll tick was pure overhead for no observable benefit, since
# nothing reads it that often. NOTE: this is *not* what caused the client-close hang once
# attributed to it (see SHUTDOWN_TIMEOUT_SECONDS for the actual fix) -- WoW's own
# SavedVariables flush writes ArchipelagoWoW.lua, a different file the bridge only ever
# reads, never ArchipelagoWoW_Bridge.lua, so the two processes were never actually
# contending for the same file in the first place.
MIN_BRIDGE_WRITE_INTERVAL_SECONDS = 5.0
# Absolute deadline for the entire close sequence in main() -- past this, the process is
# force-killed outright via the watchdog thread armed there, rather than kept waiting on
# whatever caused the hang. Short on purpose: everything this deadline covers (cancelling
# bridge_loop, one best-effort file write, a disconnect handshake) is normally sub-second, so
# this only ever actually elapses when something really is stuck -- at which point there's
# nothing more to gain by waiting longer.
SHUTDOWN_TIMEOUT_SECONDS = 3.0
MAX_INCOMING_LOG = 200

# Locations are declared "Level 01".."Level 90" (zero-padded to 2 digits -- see
# Locations.py's _RAW_LOCATIONS), never bare "Level 1"; _LEVEL_LOCATION_RE still matches either way
# when reading a location *name* back (int() doesn't care about leading zeros), but
# building a name to look *up* in _LOCATION_NAME_TO_ID (see _handle_addon_file_change)
# must zero-pad, or "Level 1" simply won't be a key in that table.
_LEVEL_LOCATION_RE = re.compile(r"^Level (\d+)$")

# ---------------------------------------------------------------------------
# Item -> bridge-bucket classification, and id<->name translation.
#
# This client ships inside the same apworld package as Items.py/Locations.py -- imported
# read-only here, so translating AP's numeric item/location ids to/from names, and
# classifying an item name into 'zone'/'level_item', can both be done directly from this
# game's own local tables rather than round-tripping through the network DataPackage --
# simpler and available immediately (no "hasn't arrived yet" race). item_name_groups
# (Zones/Dungeons/Classes) exists on Items.py but is a
# World-authoring/generation-time concept never sent over the wire -- data.category
# tuples (also local, also authoritative) serve the same purpose here.
# ---------------------------------------------------------------------------

_ITEM_ID_TO_NAME: typing.Dict[int, str] = {data.code: name for name, data in _item_table.items()}
_LOCATION_NAME_TO_ID: typing.Dict[str, int] = {name: data.id for name, data in _location_table.items()}
_LOCATION_ID_TO_NAME: typing.Dict[int, str] = {v: k for k, v in _LOCATION_NAME_TO_ID.items()}
# Statistics milestone locations (include_achievements) by ID, for _stat_checks/_acked_stats.
_STAT_LOCATIONS: typing.Dict[int, typing.Tuple[str, _LocationData]] = {
    data.id: (name, data) for name, data in _location_table.items() if data.stat_id is not None
}


def _choice_option_id_to_name(choice_cls: type) -> typing.Dict[int, str]:
    """{0: 'leveling', 1: 'gold_hunt', ...} derived straight from a Options.Choice
    subclass's own `option_<name> = <id>` class attributes -- kept in sync with
    Options.py automatically rather than duplicating those id<->name pairs by hand."""
    return {
        value: key[len("option_"):]
        for key, value in vars(choice_cls).items()
        if key.startswith("option_") and isinstance(value, int) and not isinstance(value, bool)
    }


_GOAL_ID_TO_NAME = _choice_option_id_to_name(_GoalOption)
_FACTION_ID_TO_NAME = _choice_option_id_to_name(_FactionOption)


def _classify_item(item_name: str) -> typing.Optional[str]:
    """Returns 'zone', 'level_item', 'gold', or None (unrecognized/filler/class/faction/
    etc.), using Items.py's own per-item category tuples -- see module note above. Class
    and faction items are deliberately NOT tracked here: both are always a single, fixed
    choice known from the moment you connect (faction items are always precollected,
    never placed in the pool; a class item is precollected too whenever randomize_class
    is on), never something that progressively "unlocks" -- so there's nothing worth
    showing progress for in the addon's Zones/Progress panel."""
    if item_name == _GOLD_ITEM_NAME:
        return "gold"
    if item_name == _PROGRESSIVE_LEVELS_ITEM_NAME or item_name in _SEQUENTIAL_LEVEL_ITEMS:
        return "level_item"
    data = _item_table.get(item_name)
    if data is None:
        return None
    if "Zones" in data.category:
        return "zone"
    return None


def _current_level_cap(level_item_counts: typing.Dict[str, int]) -> int:
    """Highest character level currently reachable purely from level-cap items received so
    far -- ignoring whether a zone item is also available for that bracket, which the
    addon already shows separately under "Zones Unlocked". Baseline is
    BRACKET_MAX_LEVEL[0] (10): "Levels 01-10" needs no item at all (see Rules.py), so
    that's always reachable regardless of what's been received.

    The level-bracket regions are a strict chain (see create_regions' entrance rules) --
    reaching bracket N requires having already reached bracket N-1 -- so in Sequential
    Levels mode, the first missing "Maximum Level" item anywhere in the chain caps the
    player there, regardless of which LATER "Maximum Level" items they've also received:
    a multiworld can deliver items in any order (only location CHECKS respect logic, not
    what you're randomly sent), so holding "Maximum Level 80" without "Maximum Level 50"
    yet is completely normal and must not read as an 80 cap -- confirmed live: a player
    with 20/30/40/70/80 but no 50/60 was shown a level 80 cap while unable to level past 40."""
    if any(level_item_counts.get(name) for name in _SEQUENTIAL_LEVEL_ITEMS):
        cap = _BRACKET_MAX_LEVEL[0]
        for name, level in zip(_SEQUENTIAL_LEVEL_ITEMS, _BRACKET_MAX_LEVEL[1:]):
            if not level_item_counts.get(name):
                break
            cap = level
        return cap

    progressive_count = level_item_counts.get(_PROGRESSIVE_LEVELS_ITEM_NAME, 0)
    index = max(0, min(progressive_count, len(_BRACKET_MAX_LEVEL) - 1))
    return _BRACKET_MAX_LEVEL[index]


def _translate_slot_data(slot_data: dict, seed_name: typing.Optional[str]) -> dict:
    """slot_data's goal/faction are raw Choice-option ints (see
    WoWLevelingWorld.fill_slot_data in __init__.py) -- translated here into the
    human-readable strings the addon actually wants to display (see the bridge DB shape
    in the file contract). Falls back to nil (None) for anything out of range/unknown
    rather than guessing, per the contract's "nil-safe" requirement."""
    max_level = slot_data.get("max_level")
    return {
        "maxLevel": max_level if isinstance(max_level, int) else None,
        "goal": _GOAL_ID_TO_NAME.get(slot_data.get("goal")),
        "faction": _FACTION_ID_TO_NAME.get(slot_data.get("faction")),
        # Only meaningful when goal is Gold Hunt, but harmless to always include -- see
        # WoWLevelingWorld.fill_slot_data.
        "goldHuntAmount": slot_data.get("gold_hunt_amount"),
        # Mirrored for display only (see addon/ArchipelagoWoW/Core.lua's Reconcile, which
        # copies this into its own session.seedName) -- not part of the literal slotData
        # shape in the original spec text, but the addon's own real code reads it.
        "seedName": seed_name,
    }


# ---------------------------------------------------------------------------
# Local config (per-machine WoW install path): a small JSON file under the real
# Windows "Saved Games" folder (survives a WoW reinstall/relocation, unlike anything
# stored inside the WoW install itself), resolved once via SHGetKnownFolderPath so a
# redirected Saved Games folder (another drive, etc.) is still found correctly.
# ---------------------------------------------------------------------------

def _known_folder_path(guid_str: str, fallback: str) -> str:
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_byte * 8),
            ]

        guid = GUID()
        if ctypes.windll.ole32.IIDFromString(ctypes.c_wchar_p(f"{{{guid_str}}}"), ctypes.byref(guid)) != 0:
            return fallback

        path_ptr = ctypes.c_wchar_p()
        result = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, 0, ctypes.byref(path_ptr))
        if result != 0 or not path_ptr.value:
            return fallback
        path = path_ptr.value
        ctypes.windll.ole32.CoTaskMemFree(path_ptr)
        return path
    except Exception:
        return fallback


_FOLDERID_SAVED_GAMES = "4C5C32FF-BB9D-43b0-B5B4-2D72E54EAAA4"

_CONFIG_DIR = os.path.join(
    _known_folder_path(_FOLDERID_SAVED_GAMES, os.path.join(os.path.expanduser("~"), "Saved Games")),
    "Archipelago", "WoW Leveling",
)
_CONFIG_FILE = os.path.join(_CONFIG_DIR, "client_config.json")


def _load_config() -> dict:
    try:
        with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
            config = json.load(f)
        return config if isinstance(config, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_config(config: dict) -> None:
    try:
        os.makedirs(_CONFIG_DIR, exist_ok=True)
        with open(_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    except OSError:
        logger.warning(f"[WoW Leveling] Couldn't persist client config to {_CONFIG_FILE}")


def _update_config(**updates) -> None:
    """Load-mutate-save in one step, the repeated pattern for every persisted config
    change that isn't the per-room character pins below (those go through _save_pin
    instead, since they nest under a "pins" key rather than replacing a top-level one)."""
    config = _load_config()
    config.update(updates)
    _save_config(config)


def _room_key(ctx: "WoWLevelingContext") -> typing.Optional[str]:
    """A stable identifier for 'this slot in this Archipelago room', so the pinned WoW
    character can be kept separate per slot. seed_name, a unique id the server sends once
    per generated multiworld (RoomInfo packet), stays correct even if the same room gets
    rehosted on a different address/port, but on its own it can't tell apart two WoW
    slots in the same seed, which would then share one pin. The team and slot numbers are
    fixed in the generated multiworld too, so they're added.

    None until the server's "Connected" packet has assigned a slot. There's deliberately
    no fallback (e.g. to the server address): nothing is pinned or synced before that.

    seed_name is a base CommonContext field (not something this client invented) that
    also drives CommonContext's own "are you sure you're reconnecting to the same
    multiworld" check in process_server_cmd's RoomInfo handling: if it's set and doesn't
    match the incoming RoomInfo's seed, that check logs an error and skips calling
    server_auth() entirely for that connection. The version of Archipelago this project
    targets (0.6.7; checked directly against its actual CommonClient.py, not just the
    latest source on GitHub, after an earlier fix here was written against a newer
    server_seed_name field that doesn't exist in 0.6.7 and crashed with an
    AttributeError) never clears seed_name itself between connections, and provides no
    separate field that always holds "the current room's seed" the way a later
    Archipelago version's server_seed_name does. So WoWLevelingContext.connect (below)
    clears seed_name itself right before starting a new connection, which is what
    actually keeps this safe across a manual switch to a different room; on_package's
    RoomInfo handling is what (re)populates it once the new room's RoomInfo arrives."""
    if ctx.seed_name and ctx.slot is not None:
        return f"seed:{ctx.seed_name}|team:{ctx.team}|slot:{ctx.slot}"
    return None


def _load_pins() -> typing.Dict[str, str]:
    pins = _load_config().get("pins", {})
    return pins if isinstance(pins, dict) else {}


def _save_pin(room_key: str, character_identity: str) -> None:
    config = _load_config()
    pins = config.get("pins", {})
    if not isinstance(pins, dict):
        pins = {}
    pins[room_key] = character_identity
    config["pins"] = pins
    _save_config(config)


def _resolve_wtf_containing_dir(path: typing.Optional[str]) -> typing.Optional[str]:
    """Returns the actual folder that directly contains WTF/Interface/Data: either
    `path` itself or, if not found there, whichever of its immediate subfolders has one
    instead. None if neither.

    A Battle.net install keeps each game version in its own subfolder (`_classic_era_`,
    `_anniversary_`, `_classic_`, `_forever_`, ...), so picking the install's root folder finds the
    client there. If more than one subfolder has a WTF folder, whichever `os.listdir`
    happens to return first wins; /wowdir with the exact subfolder picks another."""
    if not path:
        return None
    if os.path.isdir(os.path.join(path, "WTF")):
        return path
    try:
        entries = os.listdir(path)
    except OSError:
        return None
    for name in entries:
        candidate = os.path.join(path, name)
        if os.path.isdir(candidate) and os.path.isdir(os.path.join(candidate, "WTF")):
            return candidate
    return None


def _candidate_wow_install_dirs() -> typing.List[str]:
    """Best-effort scan of common install locations: every top-level folder under Program
    Files/Program Files (x86)/each drive root/each drive's "Games" folder whose name
    contains "world of warcraft", rather than assuming one fixed path. The install's actual
    WTF-containing subfolder is then resolved by _resolve_wtf_containing_dir, not assumed
    to be this path directly."""
    search_bases = set()
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        val = os.environ.get(env_var)
        if val:
            search_bases.add(val)

    for letter in "CDEFGH":
        drive = f"{letter}:\\"
        if os.path.isdir(drive):
            search_bases.add(drive)
            search_bases.add(os.path.join(drive, "Games"))

    candidates = []
    for base in search_bases:
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        for name in entries:
            if "world of warcraft" in name.lower():
                candidates.append(os.path.join(base, name))
    return candidates


def _detect_wow_install_dir() -> typing.Optional[str]:
    for candidate in _candidate_wow_install_dirs():
        resolved = _resolve_wtf_containing_dir(candidate)
        if resolved:
            return resolved
    return None


def _resolve_wow_install_dir() -> str:
    config = _load_config()
    configured = _resolve_wtf_containing_dir(config.get("wow_install_dir"))
    if configured:
        return configured

    detected = _detect_wow_install_dir()
    if detected:
        logger.info(f"[WoW Leveling] Auto-detected WoW install folder: {detected}")
        _update_config(wow_install_dir=detected)
        return detected

    logger.info(
        "[WoW Leveling] Couldn't auto-detect your WoW install, so opening a folder picker "
        "(pick the WoW folder that directly contains WTF/Interface/Data, e.g. "
        "'...\\World of Warcraft\\_classic_era_' or '..._forever_', or the World of Warcraft folder above it)."
    )
    try:
        picked = Utils.open_directory("Select your World of Warcraft install folder")
    except Exception:
        logger.exception("[WoW Leveling] Folder picker failed")
        picked = None

    resolved_picked = _resolve_wtf_containing_dir(picked)
    if resolved_picked:
        _update_config(wow_install_dir=resolved_picked)
        logger.info(f"[WoW Leveling] Using {resolved_picked}. Change it later with /wowdir <path>.")
        return resolved_picked

    logger.warning(
        "[WoW Leveling] No WoW install folder configured -- checks/items can't sync until you "
        "set one. Use /wowdir <path to your WoW install folder>."
    )
    return ""


# ---------------------------------------------------------------------------
# SavedVariables file discovery
# ---------------------------------------------------------------------------

def _find_addon_sv_files(wow_install_dir: str) -> typing.List[str]:
    if not wow_install_dir:
        return []
    pattern = os.path.join(wow_install_dir, "WTF", "Account", "*", "*", "*", "SavedVariables", ADDON_SV_FILENAME)
    return glob.glob(pattern)


def _find_all_ap_sv_files(wow_install_dir: str) -> typing.List[str]:
    """Every file either addon keeps under any character (both SavedVariables files and
    the .bak copies WoW keeps of each), for /wowclear. Unlike _find_addon_sv_files this
    also catches a character that only has a leftover bridge file."""
    if not wow_install_dir:
        return []
    files = []
    for name in (ADDON_SV_FILENAME, BRIDGE_SV_FILENAME):
        for suffix in ("", ".bak"):
            pattern = os.path.join(wow_install_dir, "WTF", "Account", "*", "*", "*", "SavedVariables", name + suffix)
            files.extend(glob.glob(pattern))
    return sorted(files)


def _character_identity(addon_sv_path: str) -> str:
    """"<Account>/<Realm>/<Character>", read straight from the SavedVariables path itself
    (.../WTF/Account/<Account>/<Realm>/<Character>/SavedVariables/ArchipelagoWoW.lua) --
    that layout already encodes identity, so this never has to ask the addon for it."""
    sv_dir = os.path.dirname(addon_sv_path)
    character_dir = os.path.dirname(sv_dir)
    realm_dir = os.path.dirname(character_dir)
    account_dir = os.path.dirname(realm_dir)
    return f"{os.path.basename(account_dir)}/{os.path.basename(realm_dir)}/{os.path.basename(character_dir)}"


def _resolve_active_addon_sv(ctx: "WoWLevelingContext") -> typing.Optional[str]:
    """Picks which ArchipelagoWoW.lua this bridge session reads/writes for; see the
    module docstring's "WHICH CHARACTER" section. Only ever this slot's pinned character
    (ctx.pinned_character, set by _apply_room_pin or /wow), never a guess: with no pin, or
    a pin whose file no longer exists, returns None so nothing is read, sent or written.
    A missing pinned file is warned about once per pin, not every poll tick."""
    if not ctx.pinned_character:
        return None
    for path in _find_addon_sv_files(ctx.wow_install_dir):
        if _character_identity(path) == ctx.pinned_character:
            return path
    if ctx._warned_missing_pin != ctx.pinned_character:
        ctx._warned_missing_pin = ctx.pinned_character
        logger.warning(
            f"[WoW Leveling] Pinned character {ctx.pinned_character!r} has no ArchipelagoWoW "
            f"data under the configured WoW install. Nothing is synced until it does, or "
            f"until you pick another one with /wow."
        )
    return None


def _bridge_sv_path_for(addon_sv_path: str) -> str:
    """The sidecar bridge file lives in the exact same <Character>/SavedVariables folder
    as the addon file we just read -- SavedVariables are strictly per-character, so
    writing anywhere else would mean the addon that logged out/reloaded can never read it
    back on its next login."""
    return os.path.join(os.path.dirname(addon_sv_path), BRIDGE_SV_FILENAME)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class WoWLevelingCommandProcessor(ClientCommandProcessor):
    def _cmd_wowdir(self, path: str = "") -> bool:
        """Show or set this machine's WoW install folder. No argument opens a folder
        picker (or shows the current path); /wowdir <path> sets it directly. Accepts the
        folder containing WTF/Interface/Data, or its parent. This is a per-machine
        setting, set once."""
        ctx: WoWLevelingContext = self.ctx
        path = path.strip().strip('"')

        if not path:
            logger.info(f"[WoW Leveling] Current WoW install folder: {ctx.wow_install_dir or '(not set)'}")
            try:
                picked = Utils.open_directory("Select your World of Warcraft install folder", suggest=ctx.wow_install_dir)
            except Exception:
                logger.exception("[WoW Leveling] Folder picker failed")
                return False
            if not picked:
                return False
            path = picked

        resolved = _resolve_wtf_containing_dir(path)
        if not resolved:
            logger.info(f"[WoW Leveling] Not a WoW install folder (no WTF subfolder found there, directly or under a version-named subfolder): {path}")
            return False

        ctx.wow_install_dir = resolved
        _update_config(wow_install_dir=resolved)
        logger.info(f"[WoW Leveling] WoW install folder set to {resolved}")
        return True

    def _cmd_wow(self, selector: str = "") -> bool:
        """List WoW characters with Archipelago data, or pin which one this room syncs.
        No argument shows the candidates, the current pin, and what's actively syncing;
        /wow <number> or /wow <matching Account/Realm/Character text> pins that one.
        Pins are remembered per slot in each room. Always required, even with only one
        candidate: nothing is synced for a slot until a character is pinned."""
        ctx: WoWLevelingContext = self.ctx
        files = _find_addon_sv_files(ctx.wow_install_dir)
        if not files:
            logger.info(
                f"[WoW Leveling] No {ADDON_SV_FILENAME} found yet under the configured WoW "
                f"install. Log into WoW with the ArchipelagoWoW addon enabled at least once."
            )
            return True

        identities = [_character_identity(p) for p in files]
        selector = selector.strip()
        room_key = _room_key(ctx)

        if not selector:
            room_desc = f"{ctx.player_names.get(ctx.slot)} on {ctx.server_address}" if room_key else "not connected yet"
            logger.info(f"[WoW Leveling] This slot: {room_desc}")
            for i, identity in enumerate(identities, start=1):
                marker = "  <- pinned for this slot" if identity == ctx.pinned_character else ""
                logger.info(f"  [{i}] {identity}{marker}")
            if not ctx.pinned_character:
                logger.info("[WoW Leveling] No character pinned for this slot yet. Use /wow <number> to pick one.")
            logger.info(f"[WoW Leveling] Currently syncing: {ctx.active_addon_sv_path or '(nothing)'}")
            return True

        if room_key is None:
            logger.info("[WoW Leveling] Not connected to a slot yet, and pins are saved per slot. Connect first.")
            return False

        chosen: typing.Optional[str] = None
        if selector.isdigit():
            index = int(selector) - 1
            if 0 <= index < len(identities):
                chosen = identities[index]
        else:
            matches = [identity for identity in identities if selector.lower() in identity.lower()]
            if len(matches) == 1:
                chosen = matches[0]
            elif len(matches) > 1:
                logger.info(f"[WoW Leveling] {selector!r} matches more than one candidate. Be more specific, or use a number.")
                return False

        if chosen is None:
            logger.info(f"[WoW Leveling] No candidate matched {selector!r}. Run /wow with no argument to list them.")
            return False

        ctx.pinned_character = chosen
        _save_pin(room_key, chosen)
        logger.info(f"[WoW Leveling] Pinned character set to {chosen} for this slot.")
        return True

    def _cmd_wowclear(self, confirm: str = "") -> bool:
        """Delete the Archipelago addon data of every WoW character under the configured
        install. No argument lists what would be deleted; /wowclear confirm deletes it.
        Close WoW first: a character still logged in writes its data back at logout.
        Each character starts fresh at its next login. Character pins are kept."""
        ctx: WoWLevelingContext = self.ctx
        files = _find_all_ap_sv_files(ctx.wow_install_dir)
        if not files:
            logger.info("[WoW Leveling] No Archipelago addon data found under the configured WoW install.")
            return True

        identities = sorted({_character_identity(p) for p in files})
        if confirm.strip().lower() != "confirm":
            logger.info(f"[WoW Leveling] Archipelago addon data found for {len(identities)} character(s):")
            for identity in identities:
                logger.info(f"  {identity}")
            logger.info(
                "[WoW Leveling] Close WoW first (a logged-in character writes its data back at "
                "logout), then run /wowclear confirm to delete all of it."
            )
            return True

        failed = []
        for path in files:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                failed.append(path)

        # Nothing read from the deleted files applies anymore, and the shutdown write must
        # not recreate a bridge file for a character that was just cleared.
        ctx.forget_addon_reads()
        ctx.active_addon_sv_path = None
        ctx._last_bridge_fingerprint = None

        logger.info(f"[WoW Leveling] Cleared Archipelago addon data for {len(identities)} character(s).")
        for path in failed:
            logger.warning(f"[WoW Leveling] Couldn't delete {path}")
        return not failed


class WoWLevelingContext(SuperContext):
    game = GAME_NAME
    items_handling = 0b111  # full remote item tracking -- the AP server is the source of truth
    command_processor = WoWLevelingCommandProcessor
    # When Universal Tracker is installed, SuperContext is its TrackerGameContext, which sets
    # `tags = CommonContext.tags | {"Tracker"}` -- meant for a separate, passive tracker-only
    # connection running alongside a real client. This client IS the real, playing connection
    # (it sends genuine LocationChecks/StatusUpdate), just with UT's tab along for the ride, so
    # it must never identify itself as a Tracker to the server: doing so makes the server
    # silently reject those checks and the goal completion ("Trackers can't register new
    # Location Checks" / "...Goal Complete"). Explicitly pinned back to CommonContext's own tags
    # (harmless no-op when UT isn't installed, since SuperContext is already CommonContext there)
    # rather than e.g. `SuperContext.tags - {"Tracker"}`, so it can't silently re-inherit
    # "Tracker" (or any other UT-specific tag) if a future UT version adds more.
    tags = CommonContext.tags

    def __init__(self, server_address, password):
        super().__init__(server_address, password)
        self.wow_install_dir: str = ""
        self.active_addon_sv_path: typing.Optional[str] = None
        self._last_addon_sv_mtime: float = 0.0

        # This slot's "<Account>/<Realm>/<Character>" pin, resolved by _apply_room_pin
        # from client_config.json's per-slot "pins" once the slot is known (see
        # on_package's Connected handling), or None if this slot has never been pinned,
        # in which case nothing is synced (see _resolve_active_addon_sv). Deliberately
        # starts unset here and is never carried over from another slot or room: a new
        # one always begins with nothing pre-selected. Set via /wow.
        self.pinned_character: typing.Optional[str] = None
        # room_key (see _room_key) that pinned_character was last resolved for, so
        # _apply_room_pin only re-resolves when the room or slot actually changes.
        self._known_room_key: typing.Optional[str] = None
        # A message queued by _apply_room_pin to be logged on bridge_loop's next tick,
        # comfortably after the connection's own noise (join messages, etc.) has settled,
        # rather than immediately during Connected handling where it would get buried.
        self._pending_pin_message: typing.Optional[str] = None
        # Suppresses re-logging the same "pinned character has no data" warning every
        # poll tick; only warns again for a different pin.
        self._warned_missing_pin: typing.Optional[str] = None
        # (addon file, its seedName) last warned about as belonging to another seed (see
        # _handle_addon_file_change), so that warning is logged once, not every poll tick.
        self._warned_other_seed: typing.Optional[tuple] = None

        self.slot_data: dict = {}

        self.unlocked_zones: typing.Set[str] = set()
        # Counts, not a set: unlike zones (owned or not), a Progressive Levels count of 3
        # is meaningfully different from 1 -- see _classify_item's docstring for why class/
        # faction items aren't tracked here at all.
        self.level_item_counts: typing.Dict[str, int] = {}
        # Gold Hunt goal progress -- how many "Gold" items received so far, out of
        # slot_data's gold_hunt_amount (see _translate_slot_data/_build_bridge_db).
        self.gold_count: int = 0
        self.incoming_log: typing.List[dict] = []
        # Set once _maybe_send_goal has sent StatusUpdate(CLIENT_GOAL) -- guards against
        # resending it every poll tick.
        self.goal_sent: bool = False
        # How many entries of self.items_received (the base CommonContext's own complete,
        # already-deduplicated received-items list) have already been folded into
        # incoming_log -- since ReceivedItems can legitimately redeliver the full list from
        # index 0 on every reconnect, unlocked_zones/level_item_counts are recomputed from
        # scratch off the full list every time (see on_package), but incoming_log should
        # only grow by the genuinely-new tail, not replay the same history again.
        self._incoming_log_processed_count: int = 0

        # Used to skip redundant bridge-file writes -- see MIN_BRIDGE_WRITE_INTERVAL_SECONDS.
        self._last_bridge_fingerprint: typing.Optional[tuple] = None
        self._last_bridge_write_time: float = 0.0
        # The bridge file's mtime right after our own last write, to notice the game
        # overwriting it -- see _bridge_file_was_replaced.
        self._last_bridge_file_mtime: typing.Optional[float] = None
        # Whether the last bridge write failed: it's retried every poll tick (the game may
        # only have the file locked for a moment), but the warning is logged once.
        self._bridge_write_failing: bool = False

        # Level numbers most recently read from the addon's pendingChecks -- cached here
        # (rather than only acted on inside _handle_addon_file_change) so a poll tick that
        # ISN'T a file-change tick still retries sending these until the server acks them.
        # This matters because a send attempt can race the connection itself: connecting
        # (via /connect, or the GUI) doesn't happen synchronously, so a send attempted
        # before ctx.server is actually set would otherwise silently do nothing and never
        # be retried -- confirmed live (see bridge_loop's comment below).
        self._cached_pending_levels: typing.List[int] = []
        # Same, for the addon's pendingStatChecks (Statistics milestone location names).
        self._cached_pending_stats: typing.List[str] = []

    def make_gui(self):
        ui = super().make_gui()
        ui.base_title = "Archipelago WoW Leveling Client"
        return ui

    async def server_auth(self, password_requested: bool = False):
        if password_requested and not self.password:
            await super().server_auth(password_requested)
        await self.get_username()
        await self.send_connect()

    async def connect(self, address: typing.Optional[str] = None) -> None:
        # Cleared here, before the new connection's RoomInfo can arrive, not after: once
        # it does, CommonContext's own process_server_cmd compares self.seed_name against
        # the new room's seed and, if a stale value from a *previous* room in this same
        # process still doesn't match, skips calling server_auth() for the new room
        # entirely. See _room_key's docstring for the full explanation and why this is
        # the actual fix rather than trying to use a different field.
        self.seed_name = None
        await super().connect(address)

    def forget_addon_reads(self) -> None:
        """Drops the not-yet-acked levels/stats cached from the addon file and forces it to
        be re-read on the next bridge_loop tick, for when what was read no longer applies
        (another room, slot or character)."""
        self._last_addon_sv_mtime = 0.0
        self._cached_pending_levels = []
        self._cached_pending_stats = []

    def _apply_room_pin(self) -> None:
        """Called once this connection's room_key becomes known (see Connected handling
        below). Looks up whether a WoW character has been pinned for this specific slot
        before and, if so, resumes it; otherwise leaves pinned_character unset (a slot
        this client has never seen always starts with nothing pre-selected, and nothing
        syncs until /wow pins one). Also covers reconnecting to a *different* room or slot
        mid-session, since room_key changing re-triggers this. Old seed-only pins from
        earlier versions are deliberately not carried over: with two slots in one seed,
        the wrong one could claim it, so each slot re-pins once instead."""
        room_key = _room_key(self)
        if room_key is None or room_key == self._known_room_key:
            return
        self._known_room_key = room_key
        # Whatever was read from the addon file was judged against the previous room's
        # seed (see _handle_addon_file_change), so drop it and re-read for this one.
        self.forget_addon_reads()
        self.pinned_character = _load_pins().get(room_key)
        if self.pinned_character:
            self._pending_pin_message = (
                f"[WoW Leveling] Resuming this slot's pinned character: {self.pinned_character}. "
                f"Use /wow to change it."
            )
        else:
            self._pending_pin_message = (
                "[WoW Leveling] No WoW character pinned yet for this slot. "
                "Run /wow to see candidates, then /wow <number> to pick one."
            )

    def on_package(self, cmd: str, args: dict):
        # Required for Universal Tracker (see SuperContext above): when it's installed,
        # its own TrackerGameContext.on_package is what actually reruns generation and
        # derives reachable locations on RoomInfo/Connected/RoomUpdate. A no-op when it
        # isn't (plain CommonContext.on_package does nothing).
        super().on_package(cmd, args)
        if cmd == "RoomInfo":
            # self.seed_name is also read by CommonContext's own process_server_cmd for
            # its "same multiworld?" check before this callback ever runs. See
            # WoWLevelingContext.connect (which is what actually keeps that check safe
            # across a switch to a different room) and _room_key's docstring.
            self.seed_name = args.get("seed_name")
        elif cmd == "Connected":
            # Resolved here rather than on RoomInfo: the pin is per slot (see _room_key),
            # and CommonContext only sets self.team/self.slot from this packet.
            self._apply_room_pin()
            self.slot_data = args.get("slot_data", {}) or {}
            # Reset on every (re)connect, not just at ctx construction: reconnecting the
            # same running client to a DIFFERENT slot/room reuses this same context
            # object, so without this, a goal already sent for a previous slot this
            # session would permanently block _maybe_send_goal from ever re-checking the
            # new slot's own goal -- confirmed live (this is exactly what happened testing
            # a 2-slot room from one client: goaled slot 1, reconnected as slot 2, slot
            # 2's Gold Hunt was fully met but never sent because goal_sent was still True
            # from slot 1). incoming_log/_incoming_log_processed_count get the same
            # treatment for the same reason -- otherwise the previous slot's activity-feed
            # entries would stay mixed into the new slot's "incoming" list sent to the addon.
            self.goal_sent = False
            self.incoming_log = []
            self._incoming_log_processed_count = 0
        elif cmd == "ConnectionRefused":
            logger.warning(f"[WoW Leveling] Server refused the connection: {args.get('errors')}")
        elif cmd == "ReceivedItems":
            # entry is a NetUtils.NetworkItem (NamedTuple) -- attribute access, not .get().
            # self.items_received is the base CommonContext's own complete, already-deduplicated list (it can
            # legitimately be resent in full from index 0 on every reconnect) -- unlocked_zones
            # /level_item_counts are recomputed from that full list every time rather than
            # incrementally mutated off args["items"], since level_item_counts is a running
            # count, not a set: incrementing it off a possible full resend would double-count.
            self.unlocked_zones = set()
            self.level_item_counts = {}
            self.gold_count = 0
            for entry in self.items_received:
                name = _ITEM_ID_TO_NAME.get(entry.item, f"Item #{entry.item}")
                bucket = _classify_item(name)
                if bucket == "zone":
                    self.unlocked_zones.add(name)
                elif bucket == "level_item":
                    self.level_item_counts[name] = self.level_item_counts.get(name, 0) + 1
                elif bucket == "gold":
                    self.gold_count += 1

            # incoming_log is a plain activity feed though -- only append the genuinely new
            # tail of self.items_received, not the whole list again, using
            # _incoming_log_processed_count to remember how far it's already caught up to.
            # Guarded against a shorter list than last time (e.g. reconnecting to a
            # different room reset self.items_received) -- without this, a stale, too-large
            # processed_count would silently skip that new room's entire history forever.
            if len(self.items_received) < self._incoming_log_processed_count:
                self._incoming_log_processed_count = 0
            for entry in self.items_received[self._incoming_log_processed_count:]:
                name = _ITEM_ID_TO_NAME.get(entry.item, f"Item #{entry.item}")
                player_name = self.player_names.get(entry.player, f"Player {entry.player}")
                self.incoming_log.append({"ts": int(time.time()), "itemName": name, "fromPlayer": player_name})
            self._incoming_log_processed_count = len(self.items_received)
            if len(self.incoming_log) > MAX_INCOMING_LOG:
                self.incoming_log = self.incoming_log[-MAX_INCOMING_LOG:]


async def _handle_addon_file_change(ctx: WoWLevelingContext, addon_path: str) -> None:
    try:
        with open(addon_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        db = parse_saved_variables(text, ADDON_DB_VAR)
    except (OSError, LuaParseError) as e:
        logger.warning(f"[WoW Leveling] Couldn't parse {addon_path}: {e}")
        return
    if not isinstance(db, dict):
        logger.warning(f"[WoW Leveling] {addon_path} didn't contain a table for {ADDON_DB_VAR}")
        return

    # Only trust checks the addon queued for THIS seed. The file can still hold another
    # seed's unsent levels: a character that last synced with a different room, or a
    # deleted and recreated one (WoW keeps the old character's SavedVariables folder, so
    # the new one inherits its file). The addon clears those itself once it sees this
    # seed in the bridge file (Core.Reconcile, at its next login or Sync Now), and only
    # then does its seedName match here. Before the room is known there's nothing to
    # compare against, so re-read on every tick until it is.
    if ctx.seed_name is None:
        ctx._last_addon_sv_mtime = 0.0
        return
    session = db.get("session")
    addon_seed = session.get("seedName") if isinstance(session, dict) else None
    if addon_seed is not None and addon_seed != ctx.seed_name:
        ctx._cached_pending_levels = []  # not forget_addon_reads(): this read is current, just not ours
        ctx._cached_pending_stats = []
        if ctx._warned_other_seed != (addon_path, addon_seed):
            ctx._warned_other_seed = (addon_path, addon_seed)
            logger.info(
                f"[WoW Leveling] {_character_identity(addon_path)} still has addon data from another "
                f"seed. Click Sync Now in game to start syncing it with this one."
            )
        return

    # Cache pendingChecks; actually sending is done unconditionally every poll tick by
    # _flush_pending_checks (called from bridge_loop), not here -- see its docstring for why.
    pending_levels: typing.List[int] = []
    for level in lua_table_to_list(db.get("pendingChecks")):
        try:
            pending_levels.append(int(level))
        except (TypeError, ValueError):
            continue
    ctx._cached_pending_levels = pending_levels
    ctx._cached_pending_stats = [
        name for name in lua_table_to_list(db.get("pendingStatChecks")) if isinstance(name, str)
    ]

    await _flush_pending_checks(ctx)


async def _flush_pending_checks(ctx: WoWLevelingContext) -> None:
    """Sends LocationChecks for every level in ctx._cached_pending_levels not yet in
    ctx.checked_locations. Called every bridge_loop tick (not just on a file-change tick)
    specifically so a send attempt that loses the race against an in-progress connect (see
    _cached_pending_levels' field comment) gets retried on the next tick instead of being
    silently dropped for the rest of the session -- confirmed live: without this, the very
    first sync after connecting could send zero checks even though pendingChecks was
    non-empty, because ctx.connect() had not finished establishing ctx.server yet."""
    if not (ctx._cached_pending_levels or ctx._cached_pending_stats) or ctx.server is None:
        return

    location_ids: typing.List[int] = []
    for level_int in ctx._cached_pending_levels:
        # Location names are zero-padded ("Level 01".."Level 90", see Locations.py's
        # _RAW_LOCATIONS) -- must match exactly, or a real pending level would silently
        # never be found.
        loc_id = _LOCATION_NAME_TO_ID.get(f"Level {level_int:02d}")
        if loc_id is None:
            continue  # not a recognized location name for this game -- skip rather than guess
        if loc_id in ctx.checked_locations:
            continue  # already acked by the server -- resending is safe but pointless
        location_ids.append(loc_id)

    for name in ctx._cached_pending_stats:
        # Only milestones that actually exist in this slot (include_achievements, and a
        # bracket its max_level reaches). See _stat_checks.
        loc_id = _LOCATION_NAME_TO_ID.get(name)
        if loc_id is not None and loc_id in ctx.missing_locations:
            location_ids.append(loc_id)

    if location_ids:
        await ctx.send_msgs([{"cmd": "LocationChecks", "locations": location_ids}])


def _acked_levels(ctx: WoWLevelingContext) -> typing.Dict[int, bool]:
    """Every level the AP server currently reports as checked for this slot, translated
    from location ids back to level numbers via Locations.py's own table -- this is the
    authoritative truth the addon is meant to trust over its own pendingChecks bookkeeping
    (see addon/ArchipelagoWoW/Core.lua's Reconcile, which does exactly that)."""
    acked: typing.Dict[int, bool] = {}
    for loc_id in ctx.checked_locations:
        name = _LOCATION_ID_TO_NAME.get(loc_id)
        if not name:
            continue
        m = _LEVEL_LOCATION_RE.match(name)
        if m:
            acked[int(m.group(1))] = True
    return acked


def _stat_checks(ctx: WoWLevelingContext) -> typing.List[dict]:
    """The Statistics milestones present in this slot, for the addon to watch: it checks
    each one whose GetStatistic(stat) reaches threshold. Read off the server's own location
    list, so seeds without include_achievements (or a milestone past max_level) send none."""
    return [
        {"name": name, "stat": data.stat_id, "threshold": data.threshold}
        for name, data in (_STAT_LOCATIONS[loc_id] for loc_id in sorted(ctx.server_locations) if loc_id in _STAT_LOCATIONS)
    ]


def _acked_stats(ctx: WoWLevelingContext) -> typing.Dict[str, bool]:
    """Statistics milestone names the AP server reports as checked. This is the
    stat-check equivalent of _acked_levels."""
    return {_STAT_LOCATIONS[loc_id][0]: True for loc_id in ctx.checked_locations if loc_id in _STAT_LOCATIONS}


async def _maybe_send_goal(ctx: WoWLevelingContext) -> None:
    """Detects whether the chosen goal has actually been met in-game and, the first time it
    has, sends StatusUpdate(CLIENT_GOAL). There is no "Leveling"/"Gold Hunt" location to
    check here (the World deliberately doesn't declare either -- see
    Locations.py): the addon has no way to report a check for either condition, so goal
    completion is inferred entirely from addon-reported level/gold state and reported
    directly, independent of any location. Without this function that report never happens,
    and the world could never actually be "won" in a live game even after truly reaching max
    level or collecting enough Gold -- confirmed missing entirely until this was added."""
    if ctx.goal_sent or ctx.server is None:
        return

    slot_data = ctx.slot_data or {}
    goal = slot_data.get("goal")

    goal_met = False
    if goal == _GoalOption.option_leveling:
        max_level = slot_data.get("max_level")
        goal_met = isinstance(max_level, int) and bool(_acked_levels(ctx).get(max_level))
    elif goal == _GoalOption.option_gold_hunt:
        amount = slot_data.get("gold_hunt_amount")
        goal_met = isinstance(amount, int) and amount > 0 and ctx.gold_count >= amount

    if not goal_met:
        return  # goal not met yet

    ctx.goal_sent = True
    await ctx.send_msgs([{"cmd": "StatusUpdate", "status": ClientStatus.CLIENT_GOAL}])


def _build_bridge_db(ctx: WoWLevelingContext) -> dict:
    return {
        "connected": ctx.server is not None,
        "lastSyncEpoch": int(time.time()),
        "slotData": _translate_slot_data(ctx.slot_data or {}, ctx.seed_name),
        "ackedLevels": _acked_levels(ctx),
        "statChecks": _stat_checks(ctx),
        "ackedStats": _acked_stats(ctx),
        "unlockedZones": {name: True for name in sorted(ctx.unlocked_zones)},
        "levelItems": dict(sorted(ctx.level_item_counts.items())),
        "currentLevelCap": _current_level_cap(ctx.level_item_counts),
        "goldCount": ctx.gold_count,
        "incoming": list(ctx.incoming_log[-MAX_INCOMING_LOG:]),
    }


def _write_bridge_file(ctx: WoWLevelingContext, addon_path: str) -> None:
    bridge_path = _bridge_sv_path_for(addon_path)
    text = dumps_lua_assignment(BRIDGE_DB_VAR, _build_bridge_db(ctx))
    tmp_path = bridge_path + ".tmp"
    try:
        os.makedirs(os.path.dirname(bridge_path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp_path, bridge_path)  # atomic on Windows for same-volume renames
        ctx._last_bridge_file_mtime = os.path.getmtime(bridge_path)
        ctx._bridge_write_failing = False
    except OSError as e:
        ctx._last_bridge_file_mtime = None
        if not ctx._bridge_write_failing:
            ctx._bridge_write_failing = True
            logger.warning(f"[WoW Leveling] Couldn't write {bridge_path}, will keep retrying: {e}")
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _bridge_db_fingerprint(ctx: WoWLevelingContext) -> tuple:
    """Everything in _build_bridge_db that the addon actually displays, EXCLUDING
    lastSyncEpoch (which is always "different" by definition) -- used by bridge_loop to
    decide whether a write would actually change anything on disk. See
    MIN_BRIDGE_WRITE_INTERVAL_SECONDS for why avoiding a no-op write matters.

    slotData/seedName are included so reconnecting to a different slot (which can change
    goal/faction/max_level/gold_hunt_amount while the other tracked fields still happen to
    match the previous slot's values) doesn't get skipped by the debounce -- without this
    the addon could keep displaying the previous slot's data for up to
    MIN_BRIDGE_WRITE_INTERVAL_SECONDS after switching."""
    return (
        ctx.server is not None,
        tuple(sorted(_translate_slot_data(ctx.slot_data or {}, ctx.seed_name).items())),
        tuple(sorted(_acked_levels(ctx).items())),
        tuple(sorted(_acked_stats(ctx))),
        frozenset(ctx.server_locations),
        tuple(sorted(ctx.unlocked_zones)),
        tuple(sorted(ctx.level_item_counts.items())),
        ctx.gold_count,
        len(ctx.incoming_log),
    )


def _bridge_file_was_replaced(ctx: WoWLevelingContext, addon_path: str) -> bool:
    """Whether the bridge file on disk is no longer the one we last wrote. On every
    ReloadUI/logout the game saves all addons' SavedVariables, including its own in-memory
    copy of ArchipelagoWoW_BridgeDB from the previous load. That puts older data over
    anything written here since, and the reload then reads the file straight back. Our
    fingerprint can't see that (nothing changed on our side), so the file has to be
    rewritten as soon as it happens, while the game is still on its loading screen."""
    try:
        return os.path.getmtime(_bridge_sv_path_for(addon_path)) != ctx._last_bridge_file_mtime
    except OSError:
        return True


def _maybe_write_bridge_file(ctx: WoWLevelingContext, addon_path: str) -> None:
    """Writes the bridge file only when its content actually changed since the last
    write, the game overwrote it (see _bridge_file_was_replaced), or
    MIN_BRIDGE_WRITE_INTERVAL_SECONDS has passed regardless (so lastSyncEpoch
    doesn't go stale during an idle period) -- rather than unconditionally on every single
    poll tick, which was pure disk-write overhead for no benefit (see
    MIN_BRIDGE_WRITE_INTERVAL_SECONDS -- this is unrelated to the client-close hang, which
    was a missing timeout on shutdown itself; see SHUTDOWN_TIMEOUT_SECONDS)."""
    fingerprint = _bridge_db_fingerprint(ctx)
    now = time.time()
    if (
        fingerprint == ctx._last_bridge_fingerprint
        and (now - ctx._last_bridge_write_time) < MIN_BRIDGE_WRITE_INTERVAL_SECONDS
        and not _bridge_file_was_replaced(ctx, addon_path)
    ):
        return
    ctx._last_bridge_fingerprint = fingerprint
    ctx._last_bridge_write_time = now
    _write_bridge_file(ctx, addon_path)


async def bridge_loop(ctx: WoWLevelingContext) -> None:
    while not ctx.exit_event.is_set():
        try:
            if ctx._pending_pin_message is not None:
                logger.info(ctx._pending_pin_message)
                ctx._pending_pin_message = None

            if ctx.wow_install_dir:
                addon_path = _resolve_active_addon_sv(ctx)
                if addon_path != ctx.active_addon_sv_path:
                    # Switched character (re-pinned, a different slot, or the pin was
                    # cleared): forget everything read from the previous one, so its
                    # not-yet-acked levels/stats are never retried under this one, and
                    # force a fresh read and bridge write for the new one.
                    ctx.forget_addon_reads()
                    ctx._last_bridge_fingerprint = None
                if addon_path is None:
                    # No pin, or the pinned character's folder disappeared/renamed, so
                    # don't leave a stale path behind (checked by /wow and by the final
                    # shutdown write, which would otherwise happily recreate a deleted
                    # character's SavedVariables directory).
                    ctx.active_addon_sv_path = None
                else:
                    ctx.active_addon_sv_path = addon_path
                    try:
                        mtime = os.path.getmtime(addon_path)
                    except OSError:
                        mtime = ctx._last_addon_sv_mtime
                    if mtime != ctx._last_addon_sv_mtime:
                        ctx._last_addon_sv_mtime = mtime
                        await _handle_addon_file_change(ctx, addon_path)
                    else:
                        # Not a file-change tick, but still retry any not-yet-acked cached
                        # pending levels -- see _flush_pending_checks' docstring.
                        await _flush_pending_checks(ctx)
                    # Every tick, not just file-change ticks: the goal can become met purely
                    # from server-side activity (a Gold item landing pushes gold_count over
                    # the Gold Hunt amount) with no addon-side file change involved at all.
                    await _maybe_send_goal(ctx)
                    # Checked every tick (cheap), but only actually writes to disk when
                    # something changed or MIN_BRIDGE_WRITE_INTERVAL_SECONDS has passed --
                    # see _maybe_write_bridge_file's docstring for why unconditional writes
                    # here were a real problem.
                    _maybe_write_bridge_file(ctx, addon_path)
        except Exception:
            logger.exception("[WoW Leveling] bridge_loop iteration failed")

        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def main(args) -> None:
    ctx = WoWLevelingContext(args.connect, args.password)
    ctx.wow_install_dir = _resolve_wow_install_dir()
    # pinned_character is deliberately left unset here: it's resolved per slot by
    # _apply_room_pin once Connected arrives, not loaded as a single global value.
    ctx.server_task = asyncio.create_task(server_loop(ctx), name="server loop")
    # Per Universal Tracker's client integration guidelines: reruns this world's own
    # generation logic standalone, off the connected slot's options, so the tracker tab can
    # derive reachable locations without a separate poptracker pack. No-op (tracker_loaded
    # is False) when Universal Tracker isn't installed.
    if tracker_loaded and hasattr(ctx, "run_generator"):
        try:
            ctx.run_generator()
        except Exception:
            logger.exception("[WoW Leveling] Universal Tracker run_generator failed")
    if gui_enabled:
        ctx.run_gui()
    ctx.run_cli()

    watcher_task = asyncio.create_task(bridge_loop(ctx), name="WoWLevelingBridgeWatcher")

    await ctx.exit_event.wait()
    ctx.server_address = None

    # Absolute backstop, armed the instant the window is asked to close: if this process is
    # still alive after SHUTDOWN_TIMEOUT_SECONDS, kill it immediately, full stop. This has to
    # be a real OS thread, not an asyncio-level timeout (asyncio.wait_for/wait were tried
    # first and confirmed live to still take the *entire* bounded duration, ~15s, and leave
    # the window "Not Responding" throughout) -- asyncio's own timers run on the very same
    # thread as the code they're timing out, so a genuinely blocking synchronous call (a
    # stuck file open(), a socket call with no async cancellation point) starves the timeout
    # callback exactly as much as it starves everything else. A watchdog on its own thread
    # keeps running regardless (blocking C calls release the GIL while they wait), so it's
    # the only way to guarantee the window actually disappears on schedule no matter what
    # kind of hang caused this. os._exit(), not sys.exit(): skips atexit/thread-join/asyncio
    # finalization entirely, which is the point -- any of those could be the very thing
    # that's stuck.
    watchdog = threading.Timer(SHUTDOWN_TIMEOUT_SECONDS, os._exit, args=(1,))
    watchdog.daemon = True
    watchdog.start()

    # Everything below is best-effort now that the watchdog guarantees an upper bound --
    # cancel() is fired and NOT awaited (awaiting it would just reintroduce the same
    # thread-starvation problem the watchdog exists to route around), and the final write and
    # disconnect are wrapped so an exception in either still lets the other run.
    watcher_task.cancel()

    # One last write on a clean shutdown so the addon shows "Not connected" on its next
    # login/reload, rather than being stuck showing whatever "connected" was true as of
    # the last poll tick before this process closed -- SavedVariables only reflect whatever
    # was last written, and nothing else will ever correct it once this process exits.
    # Explicitly force ctx.server to None (rather than assume the base client already cleared
    # it by this point) so _build_bridge_db's "connected" is unambiguously False here. NOTE:
    # this can't help on a forceful kill/crash (including the watchdog firing) -- only a
    # clean shutdown that finishes before the deadline runs this.
    if ctx.active_addon_sv_path:
        ctx.server = None
        try:
            _write_bridge_file(ctx, ctx.active_addon_sv_path)
        except Exception:
            logger.exception("[WoW Leveling] Final bridge write on shutdown failed")

    try:
        await ctx.shutdown()
    except Exception:
        logger.exception("[WoW Leveling] ctx.shutdown() failed")

    watchdog.cancel()


def launch() -> None:
    import colorama

    parser = get_base_parser(description="WoW Leveling Client")
    cli_args = sys.argv[1:]
    # The Launcher's "Component -- args" invocation prepends the component's own display
    # name and a literal "--" separator ahead of any real args (e.g. `ArchipelagoLauncher.exe
    # "WoW Leveling Client" -- --nogui host:port`); left in place, argparse would treat
    # everything after "--" as forced-positional-only and silently swallow flags like
    # --nogui, so both are stripped here first.
    # The exact string below was confirmed against __init__.py's actual
    # Component("WoW Leveling Client", ...) registration, not guessed.
    if "WoW Leveling Client" in cli_args:
        cli_args.remove("WoW Leveling Client")
    if "--" in cli_args:
        cli_args.remove("--")
    parsed_args, _ = parser.parse_known_args(args=cli_args)

    colorama.init()
    asyncio.run(main(parsed_args))
    colorama.deinit()


if __name__ == "__main__":
    launch()
