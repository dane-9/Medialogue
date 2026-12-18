"""Name-based movie and TV release parser.

The parser is deliberately conservative.  It identifies a technical release
boundary from the right-hand side of a name, keeps the title evidence on the
left, and preserves unclassified technical tokens for later grammar updates.
It never opens media files and it does not make filesystem decisions.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import PurePath
from typing import Iterable

from .quality import QUALITY_DEFINITIONS
from .types import (
    AudioInfo,
    HDRInfo,
    IdentityInfo,
    QualityInfo,
    ReleaseAttributes,
    ReleaseParseResult,
    VideoInfo,
)


# Full-disc markers win regardless of any resolution in the name. The rest of
# this public parser contract follows the generated catalog, so adding a
# supported combination cannot leave a stale parallel precedence list behind.
QUALITY_PRECEDENCE: tuple[str, ...] = (
    "full_disc_dvd5_dvd9",
    "full_disc_dvd9",
    "full_disc_dvd5",
) + tuple(
    re.sub(r"[^a-z0-9]+", "_", definition.name.casefold()).strip("_")
    for definition in QUALITY_DEFINITIONS
    if not definition.name.startswith("Full Disc")
)

# Matched longest alias first (see _edition below). "Super-Sized and Uncut" is
# deliberately absent: those are two separate editions, and a release naming
# both is filed under the longer of the two rather than a combined edition.
_EDITION_ALIASES: tuple[tuple[str, str], ...] = (
    ("super sized", "Super-Sized"),
    ("super-sized", "Super-Sized"),
    ("uncut", "Uncut"),
    ("special assembly cut", "Special Assembly Cut"),
    ("super duper cut", "Super Duper Cut"),
    ("ultimate edition", "Ultimate Edition"),
    ("special edition", "Special Edition"),
    ("director's cut", "Director's Cut"),
    ("directors cut", "Director's Cut"),
    ("producer's cut", "Producer's Cut"),
    ("producers cut", "Producer's Cut"),
    ("theatrical cut", "Theatrical Cut"),
    ("theatrical", "Theatrical Cut"),
    ("extended cut", "Extended Cut"),
    ("extended", "Extended Cut"),
    ("ultimate cut", "Ultimate Cut"),
    ("special assembly", "Special Assembly Cut"),
    ("unrated", "Unrated"),
    ("final cut", "Final Cut"),
    ("redux", "Redux"),
    ("open matte", "Open Matte"),
    ("imax enhanced", "IMAX"),
    ("imax", "IMAX"),
    ("recut", "Recut"),
    ("rogue cut", "Rogue Cut"),
    ("alternate cut", "Alternate Cut"),
    ("alternative cut", "Alternate Cut"),
    ("international cut", "International Cut"),
)

# Canonical choices exposed to edition pickers. Keep this derived from the
# parser grammar so the UI cannot drift from what automatic detection emits.
EDITION_OPTIONS: tuple[str, ...] = tuple(
    sorted(dict.fromkeys(canonical for _, canonical in _EDITION_ALIASES), key=str.casefold)
)

_PROVIDERS: dict[str, str] = {
    "amzn": "AMZN",
    "amazon": "AMZN",
    "dsnp": "DSNP",
    "disney+": "DSNP",
    "ma": "MA",
    "it": "iT",
    "nf": "NF",
    "netflix": "NF",
    "atvp": "ATVP",
    "bcore": "BCORE",
    "wowp": "WOWP",
    "hmax": "HMAX",
    "max": "MAX",
    "hulu": "HULU",
    "pmtp": "PMTP",
    "paramount+": "PMTP",
    "paramountplus": "PMTP",
    "pcok": "PCOK",
    "peacock": "PCOK",
    "hbomax": "HMAX",
    "disneyplus": "DSNP",
    "itunes": "iT",
    # Services that were missing entirely. Detection only considers tokens
    # between the resolution and the WEB-DL marker, so even short tags like CR
    # and iP cannot be confused with words elsewhere in a release name.
    "sho": "SHO",
    "showtime": "SHO",
    "stan": "STAN",
    "crav": "CRAV",
    "crave": "CRAV",
    "cr": "CR",
    "crunchyroll": "CR",
    "funi": "FUNI",
    "funimation": "FUNI",
    "hidive": "HIDIVE",
    "ip": "iP",
    "all4": "ALL4",
    "my5": "MY5",
    "uktv": "UKTV",
    "roku": "ROKU",
    "tubi": "TUBI",
    "pluto": "PLUTO",
    "skst": "SKST",
    "dcu": "DCU",
    "viu": "VIU",
}

_REGIONS = {
    "AU",
    "FIN",
    "BRA",
    "GBR",
    "USA",
    "US",
    "UK",
    "CAN",
    "AUS",
    "DEU",
    "FRA",
    "ESP",
    "ITA",
    "JPN",
    "KOR",
}

_LANGUAGES = {
    "ENGLISH",
    "FRENCH",
    "KOREAN",
    "GERMAN",
    "SPANISH",
    "ITALIAN",
    "JAPANESE",
    "DUTCH",
    "SWEDISH",
    "NORWEGIAN",
    "DANISH",
    "FINNISH",
    "POLISH",
    "RUSSIAN",
    "LATIN",
}

_ATTRIBUTE_CANONICAL = {
    "hybrid": "Hybrid",
    "real": "REAL",
    "internal": "INTERNAL",
    "limited": "LIMITED",
    "reencode": "RE-ENCODE",
    "remastered": "REMASTERED",
    "complete": "COMPLETE",
}

_KNOWN_NON_TITLE = {
    "2160p",
    "1080p",
    "720p",
    "576p",
    "480p",
    "576i",
    "480i",
    "4k",
    "8k",
    "2160",
    "1080",
    "720",
    "576",
    "480",
    "uhd",
    "uhd-bluray",
    "uhdbluray",
    "bluray",
    "blu-ray",
    "web-dl",
    "webdl",
    "webrip",
    "hdtv",
    "remux",
    "dvd",
    "dvd5",
    "dvd9",
    "dvdrip",
    "ntsc",
    "pal",
    "x264",
    "x265",
    "xvid",
    "avc",
    "hevc",
    "av1",
    "vc-1",
    "vc1",
    "mpeg-2",
    "mpeg2",
    "h",
    "264",
    "265",
    "hdr",
    "hdr10",
    "hdr10+",
    "hdr10plus",
    "dv",
    "dovi",
    "hlg",
    "dolby",
    "vision",
    "truehd",
    "dts-hd",
    "dts",
    "dts-es",
    "ma",
    "hra",
    "dd",
    "dd+",
    "ddpa",
    "flac",
    "aac",
    "pcm",
    "lpcm",
    "opus",
    "mp3",
    "atmos",
    "dts:x",
    "dtsx",
    "hybrid",
    "repack",
    "proper",
    "real",
    "internal",
    "limited",
    "complete",
    "dual-audio",
    "dualaudio",
    "multi",
    "multilang",
    "auro3d",
    "auro-3d",
    "3d",
    "nogroup",
    "nogrp",
    "aka",
}

_MEDIA_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".avi",
    ".m4v",
    ".mov",
    ".wmv",
    ".ts",
    ".m2ts",
    ".iso",
}


def _clean_raw_name(raw_name: str) -> str:
    # Input may be a media filename or a directory path.  Only the basename
    # is parsed; the caller retains the original path as separate evidence.
    value = str(raw_name).strip()
    if not value:
        return ""
    value = PurePath(value.replace("\\", "/")).name
    for ext in sorted(_MEDIA_EXTENSIONS, key=len, reverse=True):
        if value.casefold().endswith(ext):
            value = value[: -len(ext)]
            break
    return unicodedata.normalize("NFKC", value).strip()


def normalize_release_name(raw_name: str) -> str:
    """Normalize common release separators while retaining raw evidence.

    Dots and underscores are release-name separators.  Hyphens are retained
    long enough for release-group suffix detection and then represented as
    spaces in the normalized display value.
    """

    value = _clean_raw_name(raw_name)
    value = value.replace("’", "'").replace("`", "'")
    # Preserve decimal punctuation in a title when a later release year makes
    # the intent unambiguous (``Jackass.2.5.2007``). Dots between technical
    # numbers such as ``S01.1080p`` remain ordinary release separators.
    decimal_marker = "\u0000DECIMAL\u0000"
    value = re.sub(
        r"(?P<left>\d)\.(?P<right>\d)(?=.*(?<!\d)(?:19\d{2}|20\d{2})(?!\d))",
        rf"\g<left>{decimal_marker}\g<right>",
        value,
    )
    value = re.sub(r"[._]+", " ", value)
    value = value.replace(decimal_marker, ".")
    value = re.sub(r"\s+", " ", value)
    return value.strip(" -")


def _tokens(value: str) -> list[str]:
    return [token for token in re.split(r"\s+", value.strip()) if token]


def _normalize_punctuation_phrase(value: str) -> str:
    value = value.replace("’", "'").replace("`", "'")
    value = re.sub(r"[._-]+", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip().casefold()


#: "DC" is Director's Cut only after the year: before it, it is part of a title
#: (DC League of Super-Pets). Not the city, the comics or a "-DC" group either.
_DIRECTORS_CUT_TAG = re.compile(
    r"(?i)(?<!\d)(?:19|20)\d{2}(?!\d).*(?<![a-z0-9\-])(?<!washington )DC(?![a-z0-9'])(?!\s+(?:comics|universe)\b)"
)


def _edition_from_name(normalized: str) -> tuple[str | None, str | None]:
    folded = _normalize_punctuation_phrase(normalized)
    # Longest/specific phrase wins.  Word boundaries stop e.g. "unrated" from
    # being matched inside a future token.
    for alias, canonical in sorted(_EDITION_ALIASES, key=lambda item: len(item[0]), reverse=True):
        phrase = _normalize_punctuation_phrase(alias)
        # Words may also be run together: OpenMatte, DirectorsCut, ExtendedCut.
        words = r"\s*".join(re.escape(word) for word in phrase.split())
        if re.search(rf"(?<![a-z0-9]){words}(?![a-z0-9])", folded):
            return canonical, alias
    if _DIRECTORS_CUT_TAG.search(normalized):
        return "Director's Cut", "dc"
    return None, None


_SEASON_NUMBER = r"(?:\d{1,2}|(?:19|20)\d{2})"
# Some groups separate the two: ``S03.E15``, ``S03 E15``, ``S03 - E15``.
_BEFORE_EPISODE = r"[\s._-]{0,3}"


def _extract_season_numbers(normalized: str, primary_season: int | None) -> tuple[int, ...]:
    """Return every season explicitly covered by a release name.

    ``season`` is the first season, while ``seasons`` records the full range;
    a range such as S01-S04 is not semantically a Season 1 pack.
    """

    season_range = re.search(
        rf"(?<![A-Za-z0-9])(?:S|Seasons?[\s._-]*)(?P<start>{_SEASON_NUMBER})"
        rf"\s*(?:-|–|\bto\b|\bthrough\b)\s*"
        rf"(?:S|Seasons?[\s._-]*)?(?P<end>{_SEASON_NUMBER})(?![A-Za-z0-9])",
        normalized,
        re.IGNORECASE,
    )
    if season_range:
        start = int(season_range.group("start"))
        end = int(season_range.group("end"))
        # Reject reversed or implausibly broad ranges instead of manufacturing
        # hundreds of season identities from malformed release text.
        if start <= end and end - start <= 100:
            return tuple(range(start, end + 1))
    return (primary_season,) if primary_season is not None else ()


def _extract_tv_boundary(normalized: str) -> tuple[int | None, tuple[int, ...], int | None, int | None]:
    """Return season, episode numbers, and marker start/end.

    Supported forms include S01, S01E02, S01.E02, S01E01E02, S01E01-E03, 1x02,
    and the explicit ``Season 1 Episode 2`` form. A season pack marker is
    represented by a season and an empty episode tuple.
    """

    worded = re.search(
        rf"(?<![A-Za-z0-9])Season[\s._-]*(?P<s>{_SEASON_NUMBER})"
        r"[\s._-]+Episode[\s._-]*(?P<e>\d{1,3})(?!\d)",
        normalized,
        re.IGNORECASE,
    )
    if worded:
        return int(worded.group("s")), (int(worded.group("e")),), worded.start(), worded.end()

    # The compact range is deliberately handled before the repeated E form.
    range_match = re.search(
        rf"(?<![A-Za-z0-9])S(?P<s>{_SEASON_NUMBER}){_BEFORE_EPISODE}E(?P<start>\d{{1,3}})\s*[-–]\s*(?:E)?(?P<end>\d{{1,3}})(?!\d)",
        normalized,
        re.IGNORECASE,
    )
    if range_match:
        season = int(range_match.group("s"))
        start, end = int(range_match.group("start")), int(range_match.group("end"))
        episodes = tuple(range(start, end + 1)) if end >= start else (start, end)
        return season, episodes, range_match.start(), range_match.end()

    compact = re.search(
        rf"(?<![A-Za-z0-9])S(?P<s>{_SEASON_NUMBER}){_BEFORE_EPISODE}(?P<eps>(?:E\d{{1,3}})+)(?!\d)",
        normalized,
        re.IGNORECASE,
    )
    if compact:
        season = int(compact.group("s"))
        episodes = tuple(int(value) for value in re.findall(r"E(\d{1,3})", compact.group("eps"), re.I))
        return season, episodes, compact.start(), compact.end()

    single = re.search(
        rf"(?<![A-Za-z0-9])S(?P<s>{_SEASON_NUMBER}){_BEFORE_EPISODE}E(?P<e>\d{{1,3}})(?!\d)",
        normalized,
        re.IGNORECASE,
    )
    if single:
        return int(single.group("s")), (int(single.group("e")),), single.start(), single.end()

    one_x = re.search(
        r"(?<![A-Za-z0-9])(?P<s>\d{1,2})x(?P<e>\d{1,3})(?!\d)", normalized, re.I
    )
    if one_x:
        return int(one_x.group("s")), (int(one_x.group("e")),), one_x.start(), one_x.end()

    worded_season = re.search(
        rf"(?<![A-Za-z0-9])Season[\s._-]*(?P<s>{_SEASON_NUMBER})(?![A-Za-z0-9])",
        normalized,
        re.IGNORECASE,
    )
    if worded_season:
        return int(worded_season.group("s")), (), worded_season.start(), worded_season.end()

    season_only = re.search(rf"(?<![A-Za-z0-9])S(?P<s>{_SEASON_NUMBER})(?![A-Za-z0-9])", normalized, re.I)
    if season_only:
        return int(season_only.group("s")), (), season_only.start(), season_only.end()
    return None, (), None, None


def _identity_title_parts(value: str) -> tuple[str | None, tuple[str, ...], str | None]:
    """Separate tracker disambiguators from the title sent to metadata search."""

    title = value.strip(" -")
    geographic = None
    geographic_match = re.search(r"\s*[([](?P<code>[A-Za-z]{2,3})[)\]]\s*$", title)
    if geographic_match:
        geographic = geographic_match.group("code").upper()
        title = title[: geographic_match.start()].strip(" -")
    names = [item.strip(" -") for item in re.split(r"\s+AKA\s+", title, flags=re.IGNORECASE)]
    names = [item for item in names if item]
    return (names[0] if names else None), tuple(names[1:]), geographic


def parse_season_folder(name: str) -> int | None:
    """Return the season number a directory name denotes, if any.

    Recognises the layouts libraries actually use: ``Season 1``, ``Season.1``,
    ``Season_1``, ``Season 01``, ``S01``, ``S1``, the UK ``Series 2`` form, and
    year seasons such as ``Season 1940`` / ``S1940``. ``Specials`` and
    ``Season 0`` both mean season zero.
    """

    text = str(name).strip()
    if not text:
        return None
    if re.fullmatch(r"specials?", text, re.IGNORECASE):
        return 0
    worded = re.fullmatch(
        rf"(?:season|series|staffel|saison)[\s._-]*({_SEASON_NUMBER})",
        text,
        re.IGNORECASE,
    )
    if worded:
        return int(worded.group(1))
    compact = re.fullmatch(rf"s[\s._-]*({_SEASON_NUMBER})", text, re.IGNORECASE)
    if compact:
        return int(compact.group(1))
    return None


def episode_number_after_season(name: str, season: int) -> int | None:
    """The 20 of ``Show.S08.20.Title``: an episode number missing its E.

    Too weak on its own (``Show.S01.24.Hours.Later``): the caller checks that
    the folder's other files are numbered the same way.
    """

    match = re.search(
        rf"(?<![A-Za-z0-9])S0*{int(season)}[\s._-]{{1,3}}(\d{{2,3}})(?=[\s._-]|$)",
        normalize_release_name(_clean_raw_name(str(name))), re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def extract_episode_numbers(name: str) -> tuple[int, ...]:
    """Episode numbers from a filename whose season comes from its folder.

    Only used when a season folder has already established the season, because
    these patterns are far weaker than S01E01 and would misfire on titles that
    merely begin with a number.
    """

    text = normalize_release_name(_clean_raw_name(str(name)))

    ranged = re.match(r"\s*(\d{1,3})\s*[-–]\s*(\d{1,3})\s*[-–]\s+", text)
    if ranged:
        start, end = int(ranged.group(1)), int(ranged.group(2))
        if end >= start and end - start < 50:
            return tuple(range(start, end + 1))

    explicit = re.findall(r"(?<![A-Za-z0-9])E(\d{1,3})(?!\d)", text, re.IGNORECASE)
    if explicit:
        return tuple(dict.fromkeys(int(value) for value in explicit))

    worded = re.search(r"\bepisode[\s._-]*(\d{1,3})(?!\d)", text, re.IGNORECASE)
    if worded:
        return (int(worded.group(1)),)

    # ``01 - Title`` / ``01. Title`` / ``01 Title``: a leading number acting as
    # the episode index. A separator is required so a title like "1917" or
    # "300" is not mistaken for an episode.
    leading = re.match(r"\s*(\d{1,3})\s*(?:[-–.]\s*|\s+)(?=\S)", text)
    if leading:
        return (int(leading.group(1)),)
    return None or ()


def _year_match(normalized: str, *, before: int | None = None) -> re.Match[str] | None:
    text = normalized if before is None else normalized[:before]
    # Years are intentionally bounded to realistic release years.
    matches = list(re.finditer(r"(?<!\d)(?:19\d{2}|20\d{2})(?!\d)", text))
    return matches[-1] if matches else None


def _trailing_release_words() -> re.Pattern[str]:
    phrases = sorted({alias for alias, _ in _EDITION_ALIASES} | {"remastered"}, key=len, reverse=True)
    # Words may be separated by spaces, dots or hyphens, or run together.
    alternatives = "|".join(r"[\s.\-']*".join(re.escape(word) for word in re.split(r"[\s\-']+", phrase)) for phrase in phrases)
    return re.compile(rf"(?i)(?:^|[\s.\-]+)(?:{alternatives})\s*$")


_TRAILING_RELEASE_WORDS = _trailing_release_words()


def _without_technical_suffix(title: str) -> str:
    """Drop release tokens a name put before its year (``Title.1080p.2009``).

    Only a cut that leaves title text applies, so a title made of such a
    token alone is kept as it is.
    """

    boundary = _technical_boundary(title)
    cut = title if boundary is None or boundary == 0 else title[:boundary].strip(" -.([")
    if not re.search(r"[A-Za-z0-9]", cut):
        cut = title
    # An edition or "Remastered" right before the year describes the release,
    # not the film (Twilight.Eclipse.Extended.Cut.2010, Gangs.of.New.York.
    # Remastered.2002). Elsewhere in a title the same words may be real.
    trimmed = cut
    while True:
        match = _TRAILING_RELEASE_WORDS.search(trimmed)
        if match is None:
            break
        remainder = trimmed[: match.start()].strip(" -.([")
        # "The Final Cut" (2004) is a film: never cut a title down to articles.
        if not any(word.casefold() not in {"the", "a", "an"} for word in re.findall(r"[A-Za-z0-9']+", remainder)):
            break
        trimmed = remainder
    return trimmed


def _technical_boundary(normalized: str, *, start: int = 0) -> int | None:
    """Locate the earliest high-confidence release token after ``start``."""

    patterns = (
        r"\b\d{3,4}[pi]\b",
        r"\b(?:4K|8K)\b",
        r"\b\d+\s*[x×]\s*DVD\s*[59]\b",
        rf"\b(?:S{_SEASON_NUMBER}(?:E\d{{1,3}})?|\d{{1,2}}x\d{{1,3}})\b",
        r"\b(?:WEB[- ]?DL|WEB[- ]?Rip|HDTV|Blu[- ]?Ray|DVD(?:5|9)?|REMUX)\b",
        r"\b(?:x26[45]|AVC|HEVC|H\.26[45]|MPEG[- ]?2|VC[- ]?1|TrueHD|DTS[- ]?HD|DD\+?|FLAC|AAC)\b",
    )
    candidates: list[int] = []
    for pattern in patterns:
        match = re.search(pattern, normalized[start:], re.IGNORECASE)
        if match:
            candidates.append(start + match.start())
    return min(candidates) if candidates else None


def _release_group(raw: str, normalized: str) -> tuple[str, str, bool]:
    """Extract a terminal ``-Group`` suffix and return text without it."""

    # A suffix must be at the end and begin after a meaningful token.  This
    # accepts numeric groups (e.g. -126811) and preserves mixed case.
    # Release groups conventionally occupy the final hyphen-delimited token.
    # Do not let the hyphen in WEB-DL/Blu-Ray become part of that token.
    match = re.search(r"-(?P<group>[A-Za-z0-9][A-Za-z0-9+._]*)\s*$", raw)
    if not match:
        # Normalized names have separators converted but still allow a final
        # hyphen; this fallback handles names that entered already normalized.
        match = re.search(r"-(?P<group>[A-Za-z0-9][A-Za-z0-9+._]*)\s*$", normalized)
        if not match:
            return "NoGroup", normalized, False
    group = match.group("group")
    cut = match.start()
    prefix = raw[:cut]
    # Hyphens embedded in technical compounds are not release-group
    # separators (WEB-DL, Blu-Ray, DTS-HD).  A terminal token such as ``DL``
    # must therefore remain part of the source token.
    if group.split(".", 1)[0].casefold() in {"dl", "ray", "rip", "hd"} and re.search(
        r"(?:WEB|Blu|DTS)\s*$", prefix, re.IGNORECASE
    ):
        return "NoGroup", normalized, False
    if group.casefold() in {"nogroup", "nogrp"}:
        return "NoGroup", normalize_release_name(raw[:cut].rstrip(" -")), False
    # A plain library title may legitimately end in a hyphenated word, such
    # as ``The X-Files`` or ``The Fresh Prince of Bel-Air``. Only interpret
    # the final segment as a scene release group when the preceding text also
    # contains high-confidence release metadata (quality, codec, or TV marker).
    if _technical_boundary(normalize_release_name(prefix)) is None:
        return "NoGroup", normalized, False
    without = raw[:cut].rstrip(" -")
    return group, normalize_release_name(without), True


def _resolution(normalized: str) -> str | None:
    match = re.search(r"\b(\d{3,4})(p|i)\b", normalized, re.I)
    if match:
        return f"{match.group(1)}{match.group(2).lower()}"
    if re.search(r"\b8K\b", normalized, re.I):
        return "4320p"
    if re.search(r"\b4K\b", normalized, re.I):
        return "2160p"
    return None


def _dvd_disc_layout(normalized: str) -> tuple[bool, bool, str | None]:
    """Return DVD capacities and a count-aware evidence label.

    Disc count is evidence, not a separate quality definition: 3xDVD5 is still
    the Full Disc DVD5 quality. Prefix and suffix count spellings are accepted.
    """

    counts = {"5": 0, "9": 0}
    pattern = r"(?<![A-Za-z0-9])(?:(\d+)\s*[x×]\s*)?DVD\s*([59])(?:\s*[x×]\s*(\d+))?(?!\d)"
    for match in re.finditer(pattern, normalized, re.I):
        count = int(match.group(1) or match.group(3) or "1")
        counts[match.group(2)] += count
    has_dvd5 = counts["5"] > 0
    has_dvd9 = counts["9"] > 0
    if not has_dvd5 and not has_dvd9:
        return False, False, None
    if counts["5"] == 1 and counts["9"] == 1:
        return True, True, "DVD5/DVD9"
    parts = [
        f"{count}xDVD{kind}" if count > 1 else f"DVD{kind}"
        for kind, count in counts.items()
        if count
    ]
    return has_dvd5, has_dvd9, " + ".join(parts)


def _quality(normalized: str) -> QualityInfo:
    resolution = _resolution(normalized)
    raw_tokens = tuple(_tokens(normalized))

    has_dvd5, has_dvd9, disc_layout = _dvd_disc_layout(normalized)
    has_dvd = bool(re.search(r"\bDVD(?:\s*[59])?\b", normalized, re.I))
    has_dvdrip = bool(re.search(r"\bDVD[- ]?Rip\b", normalized, re.I))
    has_bluray = bool(re.search(r"\b(?:UHD\s+)?Blu[- ]?Ray\b", normalized, re.I))
    has_uhd_bluray = bool(re.search(r"\bUHD\s+Blu[- ]?Ray\b", normalized, re.I))
    has_remux = bool(re.search(r"\bREMUX\b", normalized, re.I))
    has_webdl = bool(re.search(r"\bWEB[- ]?DL\b|\bWEB-DL\b", normalized, re.I))
    has_webrip = bool(re.search(r"\bWEB[- ]?Rip\b|\bWEBRip\b", normalized, re.I))
    has_hdtv = bool(re.search(r"\bHDTV\b", normalized, re.I))
    has_dvd_remux = bool(re.search(r"\bDVD\s+REMUX\b", normalized, re.I))
    has_native_disc_video = bool(re.search(r"\b(?:AVC|HEVC|MPEG[- ]?2|VC[- ]?1)\b", normalized, re.I))
    has_encode_video = bool(re.search(r"\b(?:x26[45]|H[. -]?26[45]|AV1)\b", normalized, re.I))
    standard = None
    standard_match = re.search(r"\b(NTSC|PAL)\b", normalized, re.I)
    if standard_match:
        standard = standard_match.group(1).upper()

    # Full-disc precedence is explicit and independent of resolution.
    if has_dvd5 and has_dvd9:
        return QualityInfo("Full Disc DVD5/DVD9", resolution, "DVD", None, disc_layout, standard, raw_tokens)
    if has_dvd9 and not has_dvd_remux:
        return QualityInfo("Full Disc DVD9", resolution, "DVD", None, disc_layout, standard, raw_tokens)
    if has_dvd5 and not has_dvd_remux:
        return QualityInfo("Full Disc DVD5", resolution, "DVD", None, disc_layout, standard, raw_tokens)

    # Tracker full-disc names omit REMUX and identify the untouched disc by its
    # native authored codec. Encodes conventionally use x264/x265/H.264/H.265.
    if has_bluray and not has_remux and has_native_disc_video and not has_encode_video:
        canonical = "Full Disc UHD BluRay" if has_uhd_bluray else "Full Disc BluRay"
        return QualityInfo(canonical, resolution, "BluRay", "Full Disc", None, standard, raw_tokens)

    if has_dvd and not has_dvdrip and not has_dvd_remux and has_native_disc_video and not has_encode_video:
        return QualityInfo("Full Disc DVD", resolution, "DVD", "Full Disc", None, standard, raw_tokens)

    if has_remux and has_bluray and resolution:
        return QualityInfo(f"{resolution} BluRay REMUX", resolution, "BluRay", "REMUX", None, standard, raw_tokens)

    # The SD standard is evidence, not part of the quality: PAL and NTSC of the
    # same resolution rank identically, so the canonical value omits it.
    if has_dvd_remux:
        canonical = f"{resolution} DVD REMUX" if resolution else "DVD REMUX"
        return QualityInfo(canonical, resolution, "DVD", "REMUX", None, standard, raw_tokens)

    # Remux groups often omit the source (``Movie.1080p.DTS-HD.MA.AVC.REMUX``).
    # A remux at HD or UHD resolution that is not a DVD remux is a Blu-ray one.
    if has_remux and resolution in {"720p", "1080p", "2160p"}:
        return QualityInfo(f"{resolution} BluRay REMUX", resolution, "BluRay", "REMUX", None, standard, raw_tokens)

    # BluRay without REMUX is an encode in this application's taxonomy.  The
    # codec evidence is intentionally left untouched by this classification.
    if has_bluray and resolution:
        return QualityInfo(f"{resolution} Encode", resolution, "BluRay", "Encode", None, standard, raw_tokens)

    for source, marker, canonical_source in (
        ("WEB-DL", has_webdl, "WEB-DL"),
        ("WEBRip", has_webrip, "WEBRip"),
        ("HDTV", has_hdtv, "HDTV"),
    ):
        if marker and resolution:
            return QualityInfo(f"{resolution} {canonical_source}", resolution, source, None, None, standard, raw_tokens)

    # Plain DVD releases are encodes rather than full-disc images.
    if (has_dvd or has_dvdrip) and resolution:
        return QualityInfo(f"{resolution} DVD Encode", resolution, "DVD", "Encode", None, standard, raw_tokens)

    # A token-only DVD5/DVD9 name was already handled above; retain the
    # resolution/source even when the quality is not yet part of the taxonomy.
    return QualityInfo(None, resolution, None, None, None, standard, raw_tokens)


def _provider(normalized: str, quality: QualityInfo) -> str | None:
    tokens = _tokens(normalized)
    source_index = next(
        (idx for idx, token in enumerate(tokens) if re.fullmatch(r"WEB[- ]?DL|WEB[- ]?Rip|WEBRip", token, re.I)),
        -1,
    )
    resolution_index = next(
        (idx for idx, token in enumerate(tokens) if re.fullmatch(r"\d{3,4}[pi]|(?:4K|8K)", token, re.I)),
        -1,
    )
    for index, token in enumerate(tokens):
        key = token.casefold()
        if source_index >= 0 and key in _PROVIDERS and resolution_index <= index <= source_index:
            # MA after a DTS-HD token is audio, not a WEB provider.  Requiring
            # the token before WEB-DL avoids that common ambiguity.
            if key == "ma" and index >= source_index:
                continue
            return _PROVIDERS[key]
    return None


def _attributes(normalized: str) -> ReleaseAttributes:
    found: list[str] = []
    folded = _normalize_punctuation_phrase(normalized)
    for key, canonical in _ATTRIBUTE_CANONICAL.items():
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", folded):
            found.append(canonical)
    revisions: dict[str, int] = {}
    for marker in ("repack", "proper", "rerip"):
        matches = re.findall(rf"(?<![a-z0-9]){marker}(\d*)(?![a-z0-9])", folded)
        revision = max((int(value or "1") for value in matches), default=0)
        revisions[marker] = revision
        if revision:
            found.append(f"{marker.upper()}{revision if revision > 1 else ''}")
    three_d = bool(re.search(r"(?<![a-z0-9])3d(?![a-z0-9])", folded))
    if three_d:
        found.append("3D")
    # Stable order follows the canonical vocabulary, not source token order.
    return ReleaseAttributes(
        values=tuple(found),
        hybrid="Hybrid" in found,
        repack=revisions["repack"] > 0,
        proper=revisions["proper"] > 0,
        rerip=revisions["rerip"] > 0,
        real="REAL" in found,
        internal="INTERNAL" in found,
        limited="LIMITED" in found,
        complete="COMPLETE" in found,
        three_d=three_d,
        repack_revision=revisions["repack"],
        proper_revision=revisions["proper"],
        rerip_revision=revisions["rerip"],
    )


def _hdr(normalized: str) -> HDRInfo:
    folded = _normalize_punctuation_phrase(normalized)
    return HDRInfo(
        dolby_vision=bool(re.search(r"(?<![a-z0-9])(?:dv|dovi|dolby vision)(?![a-z0-9])", folded)),
        hdr=bool(re.search(r"(?<![a-z0-9])hdr(?![0-9a-z])", folded)),
        hdr10=bool(re.search(r"(?<![a-z0-9])hdr10(?!\+| ?plus(?![a-z0-9])|[a-z0-9])", folded)),
        # HDR10+ is also spelled out (HDR10Plus, HDR10.Plus) or shortened (HDR10P).
        hdr10_plus=bool(re.search(r"(?<![a-z0-9])hdr10(?:\+| ?plus|p)(?![a-z0-9])", folded)),
        hlg=bool(re.search(r"(?<![a-z0-9])hlg(?![a-z0-9])", folded)),
    )


def _video(raw: str, normalized: str) -> VideoInfo:
    patterns = (
        (r"(?<![A-Za-z0-9])MPEG[- .]?2(?![A-Za-z0-9])", "MPEG-2"),
        (r"(?<![A-Za-z0-9])VC[- .]?1(?![A-Za-z0-9])", "VC-1"),
        (r"(?<![A-Za-z0-9])x264(?![A-Za-z0-9])", "x264"),
        (r"(?<![A-Za-z0-9])x265(?![A-Za-z0-9])", "x265"),
        (r"(?<![A-Za-z0-9])H[. -]?264(?![A-Za-z0-9])", "H.264"),
        (r"(?<![A-Za-z0-9])H[. -]?265(?![A-Za-z0-9])", "H.265"),
        (r"(?<![A-Za-z0-9])AVC(?![A-Za-z0-9])", "AVC"),
        (r"(?<![A-Za-z0-9])HEVC(?![A-Za-z0-9])", "HEVC"),
        (r"(?<![A-Za-z0-9])AV1(?![A-Za-z0-9])", "AV1"),
    )
    for pattern, canonical in patterns:
        match = re.search(pattern, raw, re.I) or re.search(pattern, normalized, re.I)
        if match:
            return VideoInfo(canonical, match.group(0))
    return VideoInfo()


def _audio(raw: str, normalized: str, *, is_remux: bool) -> AudioInfo:
    # Longest/base-specific patterns precede DD, which is a substring of DD+.
    patterns = (
        (r"(?<![A-Za-z0-9])TrueHD(?=[0-9]|(?![A-Za-z0-9]))", "TrueHD"),
        (r"(?<![A-Za-z0-9])DTS[- .]?HD[- .]?MA(?=[0-9]|(?![A-Za-z0-9]))", "DTS-HD MA"),
        (r"(?<![A-Za-z0-9])DTS[- .]?HD[- .]?HRA(?=[0-9]|(?![A-Za-z0-9]))", "DTS-HD HRA"),
        (r"(?<![A-Za-z0-9])DTS[- .]?HD(?![A-Za-z0-9])", "DTS-HD"),
        (r"(?<![A-Za-z0-9])DTS[: -]?X(?![A-Za-z0-9])", "DTS:X"),
        (r"(?<![A-Za-z0-9])DTS[- .]?ES(?![A-Za-z0-9])", "DTS-ES"),
        (r"(?<![A-Za-z0-9])DTS(?=[0-9]|(?![A-Za-z0-9]))", "DTS"),
        # Dolby Digital Plus ships under four spellings; all mean the same codec.
        (r"(?<![A-Za-z0-9])E[- .]?AC[- .]?3(?![A-Za-z0-9])", "DD+"),
        (r"(?<![A-Za-z0-9])DDPA?(?=[0-9]|(?![A-Za-z0-9]))", "DD+"),
        (r"(?<![A-Za-z0-9])DD\+(?=[0-9]|(?![A-Za-z0-9]))", "DD+"),
        (r"(?<![A-Za-z0-9])AC[- .]?3(?![A-Za-z0-9])", "DD"),
        (r"(?<![A-Za-z0-9])DD(?=[0-9]|(?![A-Za-z0-9+]))", "DD"),
        (r"(?<![A-Za-z0-9])FLAC(?=[0-9]|(?![A-Za-z0-9]))", "FLAC"),
        (r"(?<![A-Za-z0-9])L?PCM(?![A-Za-z0-9])", "PCM"),
        (r"(?<![A-Za-z0-9])Opus(?![A-Za-z0-9])", "Opus"),
        (r"(?<![A-Za-z0-9])MP3(?![A-Za-z0-9])", "MP3"),
        (r"(?<![A-Za-z0-9])AAC(?=[0-9]|(?![A-Za-z0-9]))", "AAC"),
    )
    codec = None
    for pattern, canonical in patterns:
        match = re.search(pattern, raw, re.I) or re.search(pattern, normalized, re.I)
        if match:
            codec = canonical
            break
    # A bare "DTS-HD" names no variant. On a remux it is almost always Master
    # Audio; elsewhere lossless cannot be assumed, so it reads as the lossy one.
    if codec == "DTS-HD":
        codec = "DTS-HD MA" if is_remux else "DTS-HD HRA"
    # A channel layout attached directly to the codec (DDP5.1, DD+7.1) is read
    # first; only then the standalone forms.
    channels_match = re.search(
        r"(?:TrueHD|DTS(?:[- .]?HD)?(?:[- .]?MA)?|DDPA?|DD\+|DD|E?[- .]?AC[- .]?3|FLAC|AAC|Opus|PCM)"
        r"[- .]?([1-9](?:\.[0-9]){1,2})(?![A-Za-z0-9])",
        raw,
        re.IGNORECASE,
    )
    if channels_match is None:
        channels_match = re.search(r"(?<![A-Za-z0-9])([1-9](?:\.[0-9]){1,2})(?![A-Za-z0-9])", raw)
    if channels_match is None:
        channels_match = re.search(r"(?<![A-Za-z0-9])([1-9](?:\s+[0-9]){1,2})(?![A-Za-z0-9])", normalized)
    channels = channels_match.group(1) if channels_match else None
    if channels and " " in channels:
        channels = channels.replace(" ", ".")
    folded = _normalize_punctuation_phrase(raw)
    return AudioInfo(
        codec=codec,
        channels=channels,
        # DDPA is the scene shorthand for DD+ Atmos.
        atmos=bool(re.search(r"(?<![a-z0-9])(?:atmos(?![a-z0-9])|ddpa(?=[0-9]|(?![a-z0-9])))", folded)),
        dts_x=bool(re.search(r"(?<![a-z0-9])dts x(?![a-z0-9])", folded)),
        auro_3d=bool(re.search(r"(?<![a-z0-9])auro\s*3d(?![a-z0-9])", folded)),
        dual_audio=bool(re.search(r"(?<![a-z0-9])dual\s*audio(?![a-z0-9])", folded)),
        multi_audio=bool(re.search(r"(?<![a-z0-9])multi(?:lang|audio)?(?![a-z0-9])", folded)),
    )


# Language detection follows Radarr's LanguageParser: a set of names that may
# appear anywhere in the title, a set of abbreviations that must appear as whole
# tokens, and a small set of codes that only count in upper case because their
# lower-case forms collide with ordinary words ("es", "de", "pl").
_LANGUAGE_NAMES: tuple[tuple[str, str], ...] = (
    ("english", "English"), ("spanish", "Spanish"), ("danish", "Danish"),
    ("dutch", "Dutch"), ("japanese", "Japanese"), ("icelandic", "Icelandic"),
    ("mandarin", "Chinese"), ("cantonese", "Chinese"), ("chinese", "Chinese"),
    ("korean", "Korean"), ("russian", "Russian"), ("romanian", "Romanian"),
    ("hindi", "Hindi"), ("arabic", "Arabic"), ("thai", "Thai"),
    ("bulgarian", "Bulgarian"), ("polish", "Polish"), ("vietnamese", "Vietnamese"),
    ("swedish", "Swedish"), ("norwegian", "Norwegian"), ("finnish", "Finnish"),
    ("turkish", "Turkish"), ("portuguese", "Portuguese"), ("brazilian", "Portuguese (BR)"),
    ("hungarian", "Hungarian"), ("hebrew", "Hebrew"), ("ukrainian", "Ukrainian"),
    ("persian", "Persian"), ("bengali", "Bengali"), ("slovak", "Slovak"),
    ("latvian", "Latvian"), ("latino", "Spanish (Latino)"), ("tamil", "Tamil"),
    ("telugu", "Telugu"), ("malayalam", "Malayalam"), ("kannada", "Kannada"),
    ("albanian", "Albanian"), ("afrikaans", "Afrikaans"), ("marathi", "Marathi"),
    ("tagalog", "Tagalog"), ("italian", "Italian"), ("german", "German"),
    ("french", "French"), ("greek", "Greek"), ("flemish", "Flemish"),
    ("czech", "Czech"), ("lithuanian", "Lithuanian"), ("catalan", "Catalan"),
    ("castellano", "Spanish"), ("urdu", "Urdu"), ("mongolian", "Mongolian"),
    ("georgian", "Georgian"), ("romansh", "Romansh"), ("rumantsch", "Romansh"),
    ("romansch", "Romansh"),
)

#: Abbreviations recognised as whole tokens, case-insensitively.
_LANGUAGE_TOKENS: dict[str, str] = {
    "ENG": "English", "ITA": "Italian", "GER": "German", "VIDEOMANN": "German",
    "FRE": "French", "FRA": "French", "TRUEFRENCH": "French", "VF": "French",
    "VFF": "French", "VFQ": "French", "VFI": "French", "VF2": "French", "VO": "French",
    "RUS": "Russian", "HUN": "Hungarian", "HUNDUB": "Hungarian",
    "HEBDUB": "Hebrew", "HEBDUBBED": "Hebrew", "UKR": "Ukrainian",
    "LAV": "Latvian", "TEL": "Telugu", "VIE": "Vietnamese", "JAP": "Japanese",
    "KOR": "Korean", "KAT": "Georgian", "GEO": "Georgian", "KHALKHA": "Mongolian",
    "BGAUDIO": "Bulgarian", "RODUBBED": "Romanian", "DUBLADO": "Portuguese (BR)",
    "PT-BR": "Portuguese (BR)", "PLDUB": "Polish", "DUBPL": "Polish",
    "LEKPL": "Polish", "PLLEK": "Polish", "CHS": "Chinese", "CHT": "Chinese",
    "BIG5": "Chinese", "ORIG": "Original", "ORIGINAL": "Original",
}

#: Only counted when the token is upper case; lower-case forms are common words.
_LANGUAGE_CODES_UPPER: dict[str, str] = {
    "EN": "English", "LT": "Lithuanian", "CZ": "Czech", "PL": "Polish",
    "BG": "Bulgarian", "SK": "Slovak", "DE": "German", "ES": "Spanish",
}

#: Shown when a release name says nothing about its language.
UNKNOWN_LANGUAGE = "Unknown"


def _language_and_regions(normalized: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Detect spoken languages and regions in a release name.

    Mirrors Radarr's behaviour, including its fallback: a name that declares no
    language yields ``Unknown`` rather than an empty list, so the UI always has
    something honest to show instead of silently assuming English.
    """
    lowered = normalized.lower()
    languages: list[str] = []

    def add(name: str) -> None:
        if name not in languages:
            languages.append(name)

    for needle, name in _LANGUAGE_NAMES:
        if needle in lowered:
            add(name)

    tokens = _tokens(normalized)
    resolution_index = next(
        (index for index, token in enumerate(tokens) if re.fullmatch(r"\d{3,4}[pi]|4K|8K", token, re.I)),
        -1,
    )
    disc_source_index = next(
        (
            index
            for index, token in enumerate(tokens)
            if re.fullmatch(r"Blu-?Ray|DVD(?:5|9)?", token, re.I)
        ),
        -1,
    )
    regions: list[str] = []
    for index, token in enumerate(tokens):
        clean = token.strip("[](){}.,")
        upper = clean.upper()

        # "ES" is Spanish, but "DTS-ES" is an audio format.
        if upper in _LANGUAGE_CODES_UPPER and clean == upper:
            add(_LANGUAGE_CODES_UPPER[upper])
        if upper in _LANGUAGE_TOKENS:
            add(_LANGUAGE_TOKENS[upper])
        positional_disc_region = (
            clean == upper
            and re.fullmatch(r"[A-Z]{2,3}", clean) is not None
            and resolution_index < index < disc_source_index
            and upper not in {"PAL", "UHD"}
        )
        if (upper in _REGIONS or positional_disc_region) and upper not in regions:
            regions.append(upper)

    # A German release tagged DL carries the original audio too; ML adds English.
    if languages == ["German"]:
        if re.search(r"(?<![a-z])(?<!web[-_. ])dl(?![a-z])", lowered):
            add("Original")
        elif re.search(r"(?<![a-z])ml(?![a-z])", lowered):
            add("Original")
            add("English")

    if not languages:
        languages.append(UNKNOWN_LANGUAGE)
    return tuple(languages), tuple(regions)


def _unknown_tokens(
    technical_tail: str,
    *,
    release_group: str,
    edition: str | None,
    provider: str | None,
    quality: QualityInfo,
    attributes: ReleaseAttributes,
    hdr: HDRInfo,
    video: VideoInfo,
    audio: AudioInfo,
    languages: Iterable[str],
    regions: Iterable[str],
) -> tuple[str, ...]:
    """Preserve unknown technical tokens without treating title words as unknown."""

    known = set(_KNOWN_NON_TITLE)
    known.update(item.casefold() for item in languages)
    known.update(item.casefold() for item in regions)
    known.update(item.casefold() for item in attributes.values)
    known.update({item.casefold() for item in hdr.values})
    if edition:
        known.update(_normalize_punctuation_phrase(edition).split())
        if edition == "Director's Cut":
            known.add("dc")
    if provider:
        known.add(provider.casefold())
    if quality.canonical:
        known.update(_normalize_punctuation_phrase(quality.canonical).split())
    if quality.source:
        known.update(_normalize_punctuation_phrase(quality.source).split())
    if quality.modifier:
        known.add(quality.modifier.casefold())
    if quality.disc_type:
        known.add(quality.disc_type.casefold())
        known.update(re.findall(r"(?:\d+x)?dvd[59]", quality.disc_type.casefold()))
    if quality.tv_standard:
        known.add(quality.tv_standard.casefold())
    if video.codec:
        known.update(_normalize_punctuation_phrase(video.codec).split())
        if video.raw_codec_token:
            known.update(_normalize_punctuation_phrase(video.raw_codec_token).split())
    if audio.codec:
        known.update(_normalize_punctuation_phrase(audio.codec).split())
    if audio.channels:
        known.add(audio.channels.casefold())
    if audio.atmos:
        known.add("atmos")
    if audio.dts_x:
        known.update({"dts", "x"})
    if release_group != "NoGroup":
        known.add(release_group.casefold())

    result: list[str] = []
    for token in _tokens(technical_tail):
        stripped = token.strip("[](){}")
        if not stripped:
            continue
        folded = stripped.casefold()
        if folded in known:
            continue
        if audio.codec and re.fullmatch(
            r"(?:truehd|dts(?:-?hd)?(?:-?ma|-?hra)?|ddpa?|dd\+?|e-?ac-?3|flac|aac|opus|l?pcm)"
            r"[1-9](?:[._][0-9]){0,2}",
            stripped,
            re.IGNORECASE,
        ):
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", stripped):
            # Channel numbers are known; standalone year/resolution numbers
            # in the technical tail are not useful unknown evidence.
            continue
        if folded in {"e", "s"}:
            continue
        if stripped not in result:
            result.append(stripped)
    return tuple(result)


def parse_release(raw_name: str) -> ReleaseParseResult:
    """Parse a release/folder/filename into a structured result.

    The function is deterministic and side-effect free.  ``raw_name`` is
    retained exactly (apart from the caller's string conversion) and is safe
    to use as parser evidence.

    Results are cached: the same names are parsed over and over (scoring every
    release, building every list), and a result is immutable, so one parse
    each is enough.
    """

    return _parse_release_cached(str(raw_name))


@lru_cache(maxsize=16384)
def _parse_release_cached(raw: str) -> ReleaseParseResult:
    cleaned = _clean_raw_name(raw)
    normalized_full = normalize_release_name(cleaned)
    normalized = normalized_full
    release_group, no_group_name, had_group = _release_group(cleaned, normalized)
    normalized = no_group_name

    season, episodes, marker_start, marker_end = _extract_tv_boundary(normalized)
    year_match = _year_match(normalized, before=marker_start)
    year = int(year_match.group(0)) if year_match else None

    if season is not None and marker_start is not None and marker_end is not None:
        title_end = marker_start
        title_part = normalized[:title_end].strip(" -")
        # Complete-series releases commonly put COMPLETE immediately before
        # their season range (``Show.COMPLETE.S01-S04``). It describes the
        # release scope and must not become part of the show identity.
        title_part = re.sub(
            r"(?i)(?<![a-z0-9])complete\s*$", "", title_part
        ).strip(" -")
        # A year before an Sxx marker is usually metadata, not part of a show
        # title.  Keep the title text before that year for consistency with
        # movie identity parsing.
        if year_match:
            title_part = _without_technical_suffix(normalized[: year_match.start()].strip(" -([."))
            identity_year = year
        else:
            identity_year = None
        tech_start = _technical_boundary(normalized, start=marker_end)
        episode_title = normalized[marker_end:tech_start].strip(" -") if tech_start is not None else normalized[marker_end:].strip(" -")
        if not episodes:
            # S04/S01 identifies a season pack; text after the marker belongs
            # to the release evidence, not to an episode title.
            episode_title = ""
        if episode_title:
            # Technical suffixes are sometimes separated only by a provider
            # token; remove a trailing release-group artefact if present.
            episode_title = episode_title.strip(" ._-([") or None
        primary_title, alternate_titles, geographic = _identity_title_parts(title_part)
        identity = IdentityInfo(
            title_candidate=primary_title,
            year=identity_year,
            season=season,
            episodes=episodes,
            episode_title=episode_title or None,
            seasons=_extract_season_numbers(normalized, season),
            alternate_titles=alternate_titles,
            geographic=geographic,
        )
        boundary_for_technical = marker_end
    else:
        boundary_for_technical = 0
        if year_match:
            # Some libraries are organized as ``YEAR Title`` rather than
            # ``Title YEAR``.  A leading four-digit year used to produce an
            # empty title candidate (e.g. ``2000 The Emperor's New Groove``).
            # Treat it as metadata only when meaningful title text follows it
            # before the technical release suffix. Numeric movie titles such
            # as ``1917 2019 ...`` still use the later release year because
            # ``_year_match`` deliberately selects the final year token.
            if year_match.start() == 0:
                leading_tech = _technical_boundary(normalized, start=year_match.end())
                title_end = leading_tech if leading_tech is not None else len(normalized)
                leading_title = normalized[year_match.end() : title_end].strip(" -")
            else:
                leading_tech = None
                leading_title = ""
            if leading_title and re.search(r"[A-Za-z]", leading_title):
                primary_title, alternate_titles, geographic = _identity_title_parts(leading_title)
                identity = IdentityInfo(
                    title_candidate=primary_title,
                    year=year,
                    alternate_titles=alternate_titles,
                    geographic=geographic,
                )
                boundary_for_technical = leading_tech if leading_tech is not None else len(normalized)
            else:
                title_part = _without_technical_suffix(normalized[: year_match.start()].strip(" -"))
                primary_title, alternate_titles, geographic = _identity_title_parts(title_part)
                identity = IdentityInfo(
                    title_candidate=primary_title,
                    year=year,
                    alternate_titles=alternate_titles,
                    geographic=geographic,
                )
                boundary_for_technical = year_match.end()
        else:
            technical_start = _technical_boundary(normalized)
            title_part = normalized[:technical_start].strip(" -") if technical_start is not None else normalized
            primary_title, alternate_titles, geographic = _identity_title_parts(title_part)
            identity = IdentityInfo(
                title_candidate=primary_title,
                alternate_titles=alternate_titles,
                geographic=geographic,
            )
            boundary_for_technical = technical_start or 0

    quality = _quality(normalized)
    edition, _edition_alias = _edition_from_name(normalized)
    provider = _provider(normalized, quality)
    attributes = _attributes(normalized)
    hdr = _hdr(normalized)
    video = _video(cleaned, normalized)
    audio = _audio(cleaned, normalized, is_remux=quality.modifier == "REMUX")
    languages, regions = _language_and_regions(normalized)
    if identity.geographic and identity.geographic not in regions:
        regions = (*regions, identity.geographic)

    technical_start = _technical_boundary(normalized, start=boundary_for_technical)
    # If no explicit quality was found, the suffix after the identity boundary
    # is still valuable unknown evidence.  Avoid marking the title as unknown.
    technical_tail = normalized[technical_start if technical_start is not None else boundary_for_technical :]
    unknown = _unknown_tokens(
        technical_tail,
        release_group=release_group,
        edition=edition,
        provider=provider,
        quality=quality,
        attributes=attributes,
        hdr=hdr,
        video=video,
        audio=audio,
        languages=languages,
        regions=regions,
    )

    warnings: list[str] = []
    if season is None and re.search(rf"\bS{_SEASON_NUMBER}(?:E\d{{1,3}})?\b", normalized, re.I):
        warnings.append("season_episode_boundary_ambiguous")
    if quality.canonical is None:
        warnings.append("quality_not_detected")
    if not had_group:
        warnings.append("release_group_inferred_nogroup")

    return ReleaseParseResult(
        raw_name=raw,
        normalized_name=normalized_full,
        identity=identity,
        quality=quality,
        edition=edition,
        provider=provider,
        release_group=release_group,
        attributes=attributes,
        hdr=hdr,
        video=video,
        audio=audio,
        languages=languages,
        regions=regions,
        unknown_tokens=unknown,
        warnings=tuple(warnings),
    )


def parse_quality(name: str) -> QualityInfo:
    """Return only the canonical quality portion of a release name."""

    normalized = normalize_release_name(name)
    return _quality(normalized)


def detect_edition(name: str) -> str | None:
    """Return the normalized built-in edition, if one is explicit."""

    return _edition_from_name(normalize_release_name(name))[0]


def detect_release_group(name: str) -> str:
    """Return the terminal group or the explicit ``NoGroup`` fallback."""

    normalized = normalize_release_name(name)
    return _release_group(_clean_raw_name(name), normalized)[0]


__all__ = [
    "QUALITY_PRECEDENCE",
    "normalize_release_name",
    "parse_release",
    "parse_quality",
    "detect_edition",
    "detect_release_group",
]
