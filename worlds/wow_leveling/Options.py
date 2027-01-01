from dataclasses import dataclass

from Options import Choice, PerGameCommonOptions, Range, Removed, Toggle


class Goal(Choice):
    """Choose how you win.
    Leveling: reach your maximum level (see 'max_level').
    Gold Hunt: find enough Gold items to win (see 'gold_hunt_amount')."""
    display_name = "Selected Goal"
    option_leveling = 0
    option_gold_hunt = 1
    default = 0


class MaxLevel(Range):
    """The level you want to reach. Every level up to this one is a check, and only zones
    and dungeons that start at or below this level are included.
    You can stop anywhere below your game's own level cap. Anything higher is lowered to
    that cap (see 'game_version')."""
    display_name = "Maximum Level"
    range_start = 10
    range_end = 90
    default = 80


class Faction(Choice):
    """Choose your character faction. Affects which zones are available for you to quest in."""
    display_name = "Character Faction"
    option_alliance = 0
    option_horde = 1
    default = "random"


class RandomizeClass(Toggle):
    """If enabled, you'll be given one random class to play instead of choosing it yourself.
    The client shows which class you got."""
    display_name = "Randomize Starting Class"
    default = False


class LevelItems(Choice):
    """How your level cap goes up.
    Sequential: each "Maximum Level X" item unlocks one specific level cap.
    Progressive: each "Progressive Levels" item raises your level cap to the next step,
    in order."""
    display_name = "Progressive or Sequential Level Items"
    option_sequential = 0
    option_progressive = 1
    default = 1


class EasierTransitions(Choice):
    """If enabled, you need 2 zones for each level range instead of 1 before you can level
    into it, plus the first zone of a new expansion before entering it. You get more zones
    to choose from, but need more items to progress."""
    display_name = "Easier Transitions"
    option_false = 0
    option_true = 1
    default = 0


class GameVersion(Choice):
    """The version of World of Warcraft you're playing. Decides which zones and dungeons
    you can get, and the highest 'max_level' you can use:
    Classic Era: Vanilla 60, The Burning Crusade 70, Wrath of the Lich King 80, Cataclysm 85, Mists of Pandaria 90.
    Forever: 60.
    Retail isn't technically supported, but you should be able to use the Mists of Pandaria option to get as many zones as possible."""
    display_name = "Game Version"
    option_vanilla = 0
    option_the_burning_crusade = 1
    option_wrath_of_the_lich_king = 2
    option_cataclysm = 3
    option_mists_of_pandaria = 4
    option_forever = 5
    alias_classic_era = 0
    alias_tbc = 1
    alias_wotlk = 2
    alias_cata = 3
    alias_mop = 4
    default = 2


@dataclass(frozen=True)
class GameVersionData:
    # Matches the "<name> Only" tags in Items.py.
    name: str
    # The game's own level cap. max_level is lowered to this.
    level_cap: int
    # Which state of the old world it has: Cataclysm reshaped the original zones, and Forever
    # adds its own. Matches the "Pre-Cataclysm"/"Post-Cataclysm"/"Forever" tags in Items.py.
    world: str
    # Every expansion it includes, as tagged in Items.py.
    expansions: frozenset[str]
    # Whether it has achievements and the Statistics tab.
    has_achievements: bool = True


_EXPANSIONS = ["Vanilla", "The Burning Crusade", "Wrath of the Lich King", "Cataclysm", "Mists of Pandaria"]

GAME_VERSIONS: dict[int, GameVersionData] = {
    GameVersion.option_vanilla: GameVersionData("Vanilla", 60, "Pre-Cataclysm", frozenset(_EXPANSIONS[:1]), False),
    GameVersion.option_the_burning_crusade: GameVersionData("The Burning Crusade", 70, "Pre-Cataclysm", frozenset(_EXPANSIONS[:2]), False),
    GameVersion.option_wrath_of_the_lich_king: GameVersionData("Wrath of the Lich King", 80, "Pre-Cataclysm", frozenset(_EXPANSIONS[:3])),
    GameVersion.option_cataclysm: GameVersionData("Cataclysm", 85, "Post-Cataclysm", frozenset(_EXPANSIONS[:4])),
    GameVersion.option_mists_of_pandaria: GameVersionData("Mists of Pandaria", 90, "Post-Cataclysm", frozenset(_EXPANSIONS)),
    GameVersion.option_forever: GameVersionData("Forever", 60, "Forever", frozenset(_EXPANSIONS[:1])),
}
ALL_EXPANSIONS = frozenset(_EXPANSIONS)


class PreOrPostCataclysm(Removed):
    """Replaced by 'game_version'."""

    def __init__(self, value: str):
        if value:
            raise Exception("pre_or_post_cataclysm was replaced by game_version: set it to the version of "
                            "World of Warcraft you're playing, and remove pre_or_post_cataclysm.")
        super().__init__(value)


class GoldHuntAmount(Range):
    """If your goal is Gold Hunt, how much Gold you need to find in the pool to win."""
    display_name = "Gold Amount"
    range_start = 1
    range_end = 10
    default = 10


class ExtraGoldPercent(Range):
    """If your goal is Gold Hunt, adds this percentage of extra Gold to the pool, on top of the Gold you
    need, so you don't have to find every single one."""
    display_name = "Extra Gold (%)"
    range_start = 0
    range_end = 100
    default = 20


class IncludeDungeons(Toggle):
    """If enabled, adds the leveling dungeons as extra items. They're never required to
    progress."""
    display_name = "Include Dungeons"
    default = False


class IncludeAchievements(Toggle):
    """Adds extra checks from your character's Statistics tab. They get a bit harder as
    you level, up to level 60.
    Turned off automatically for Vanilla and The Burning Crusade, which don't have it."""
    display_name = "Include Achievements"
    default = False


@dataclass
class WoWLevelingOptions(PerGameCommonOptions):
    # Which game you're playing.
    game_version: GameVersion
    # How you win.
    goal: Goal
    gold_hunt_amount: GoldHuntAmount
    extra_gold_percent: ExtraGoldPercent
    # How leveling unlocks.
    max_level: MaxLevel
    level_items: LevelItems
    easier_transitions: EasierTransitions
    # Your character.
    faction: Faction
    randomize_class: RandomizeClass
    # Optional extras.
    include_dungeons: IncludeDungeons
    include_achievements: IncludeAchievements
    # Replaced by game_version.
    pre_or_post_cataclysm: PreOrPostCataclysm
