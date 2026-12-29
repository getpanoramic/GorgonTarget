"""Sprint 6 resource builders for the Sonarr v3 config routes.

Keeps ``routes/config.py`` focused on routing and auth while the payload
builders stay schema-compliant projections of Medusa data:

* Quality definitions reuse :func:`routes.library.values` so quality
  definition ids always match the Medusa quality ids exposed through
  ``/qualityprofile``.  Medusa defines no size policies, so ``minSize``,
  ``maxSize`` and ``preferredSize`` are always ``null`` and the size
  ``limits`` endpoint only reports the Sonarr adapter's default bounds.
* Naming examples render a fixed, deterministic local sample against the
  translated naming config as the eight string-valued ``*Example`` keys of
  Sonarr's NamingConfigController.GetExamples contract (multi-episode
  examples render the episode 2-3 range).  They are pure string previews:
  no files, series or library data are ever read, and unknown tokens are
  left untouched rather than guessed.
* The indexer config singleton reports truthful zero defaults except for
  ``retention``, which mirrors Medusa's ``search.general.usenetRetention``
  with a safe integer fallback of 0; the real per-provider listing stays
  available at ``/api/v3/indexer``.
"""

import re

from .library import values as medusa_quality_values

# Sonarr's default weight for a quality definition; Medusa tracks no weights.
QUALITY_DEFINITION_WEIGHT = 1

# Bounds reported by Sonarr's QualityDefinitionLimits.cs constants
# (min = 0, max = 1000).  They are reported for schema compliance only:
# GorgonTarget never enforces size policies because Medusa defines none,
# and every definition reports null sizes.
QUALITY_DEFINITION_LIMITS = {"min": 0, "max": 1000}


def quality_definition_resource(quality_value, name):
    """Build one schema-compliant QualityDefinitionResource dict.

    The nested ``quality`` object carries only the id/name that Medusa
    actually provides; Sonarr's ``source``/``resolution`` sub-fields would be
    invented, so they are omitted.
    """
    ident = int(quality_value)
    return {
        "id": ident,
        "quality": {"id": ident, "name": name},
        "title": name,
        "weight": QUALITY_DEFINITION_WEIGHT,
        # Never invent Medusa size policies.
        "minSize": None,
        "maxSize": None,
        "preferredSize": None,
    }


def quality_definitions(config):
    """List quality definitions for every Medusa quality id in use.

    Uses the same ``routes.library.values`` filter as the quality profiles,
    so ids match ``/qualityprofile`` exactly (zero and combined values are
    excluded).
    """
    return [
        quality_definition_resource(quality["value"], quality["name"])
        for quality in medusa_quality_values(config)
    ]


def find_quality_definition(config, ident):
    """Return the definition whose id equals ``ident``, or None."""
    for item in quality_definitions(config):
        if item["id"] == ident:
            return item
    return None


def quality_definition_limits():
    """QualityDefinitionLimitsResource with the adapter's default bounds."""
    return dict(QUALITY_DEFINITION_LIMITS)


def indexer_config_data(config=None):
    """Sonarr IndexerConfigResource singleton (id 1) with truthful defaults.

    ``retention`` mirrors Medusa's ``search.general.usenetRetention`` (the
    only retention setting Medusa exposes); a missing or non-numeric value
    falls back to 0.  Medusa exposes no global indexer age, maximum size or
    RSS-sync settings, so those fields report 0 (Sonarr's unset defaults).
    The real per-provider listing stays at ``/api/v3/indexer``; this
    singleton never carries provider entries, fields or credentials.
    """
    config = config if isinstance(config, dict) else {}
    search = config.get("search") or {}
    general = search.get("general") or {}
    try:
        retention = int(general.get("usenetRetention"))
    except (TypeError, ValueError):
        retention = 0
    return {
        "id": 1,
        "minimumAge": 0,
        "retention": retention,
        "maximumSize": 0,
        "rssSyncInterval": 0,
    }


# Fixed, deterministic local sample used only to render naming example
# previews.  Examples are string previews of the configured formats: no
# files, series or library data are ever read or written.
NAMING_EXAMPLE_SAMPLE = {
    "seriesTitle": "Gorgon Sample",
    "year": "2021",
    "month": "03",
    "day": "04",
    "season": 1,
    "episode": 2,
    "episodeTitle": "Sample Episode",
    "airDate": "2021-03-04",
    "quality": "HDTV-1080p",
}

# Specials are conventionally season 0.
_NAMING_EXAMPLE_SPECIALS_SAMPLE = dict(NAMING_EXAMPLE_SAMPLE, season=0, episode=1)

# Sonarr naming token (lowercased) -> deterministic sample value key.
_TOKEN_KEYS = {
    "series title": "seriesTitle",
    "season": "season",
    "episode": "episode",
    "episode title": "episodeTitle",
    "air-date": "airDate",
    "year": "year",
    "month": "month",
    "day": "day",
    "quality": "quality",
}

_TOKEN_PATTERN = re.compile(r"\{([^{}]+?)\}")


# Multi-episode examples render a consecutive episode range (episodes 2 and
# 3, e.g. S01E02-03) so they stay distinct from single-episode examples.
_NAMING_EXAMPLE_MULTI_EPISODES = (2, 3)


def _render_naming_format(pattern, sample, multi_episode=False):
    """Render a Sonarr naming format against the deterministic sample.

    Tokens are matched case-insensitively; a ``:spec`` suffix (as in
    ``{season:00}``) zero-pads integer values to the spec width, mirroring
    Sonarr's .NET-style formatting.  With ``multi_episode`` the ``{episode}``
    token renders as the consecutive range from
    ``_NAMING_EXAMPLE_MULTI_EPISODES`` (e.g. ``02-03``).  Unknown tokens are
    left untouched rather than guessed.
    """
    if not pattern:
        return ""

    def _replace(match):
        token = match.group(1)
        name, _, spec = token.partition(":")
        key = _TOKEN_KEYS.get(name.strip().lower())
        if key is None:
            return match.group(0)
        if multi_episode and key == "episode":
            start, end = _NAMING_EXAMPLE_MULTI_EPISODES
            if spec:
                width = max(1, len(spec))
                return "{}-{}".format(str(start).zfill(width), str(end).zfill(width))
            return "{}-{}".format(start, end)
        value = sample[key]
        if isinstance(value, int) and spec:
            return str(value).zfill(max(1, len(spec)))
        return str(value)

    return _TOKEN_PATTERN.sub(_replace, pattern)


# (example key, naming config field, uses specials sample, multi-episode)
# in Sonarr NamingConfigController.GetExamples order.
_NAMING_EXAMPLE_FIELDS = (
    ("singleEpisodeExample", "standardEpisodeFormat", False, False),
    ("multiEpisodeExample", "standardEpisodeFormat", False, True),
    ("dailyEpisodeExample", "dailyEpisodeFormat", False, False),
    ("animeEpisodeExample", "animeEpisodeFormat", False, False),
    ("animeMultiEpisodeExample", "animeEpisodeFormat", False, True),
    ("seriesFolderExample", "seriesFolderFormat", False, False),
    ("seasonFolderExample", "seasonFolderFormat", False, False),
    ("specialsFolderExample", "specialsFolderFormat", True, False),
)


def naming_examples(base, overrides=None):
    """Render naming examples from the translated naming config.

    ``base`` is the translated naming data (as returned by ``/config/naming``).
    ``overrides`` holds request-provided format strings already translated to
    Sonarr tokens; non-empty overrides win over the configured formats.  The
    response mirrors Sonarr's NamingConfigController.GetExamples: one JSON
    object whose values are exactly the eight ``*Example`` string previews
    rendered against the fixed deterministic sample
    (NAMING_EXAMPLE_SAMPLE); multi-episode examples render the episode range
    from ``_NAMING_EXAMPLE_MULTI_EPISODES``.  Every value is a string: no
    files, series or library data are ever read.
    """
    overrides = overrides or {}
    examples = {}
    for key, field, specials, multi in _NAMING_EXAMPLE_FIELDS:
        pattern = overrides.get(field) or base.get(field) or ""
        sample = _NAMING_EXAMPLE_SPECIALS_SAMPLE if specials else NAMING_EXAMPLE_SAMPLE
        examples[key] = _render_naming_format(pattern, sample, multi_episode=multi)
    return examples