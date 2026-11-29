"""Role pairs from supported Kokoro voice IDs."""

from arenamcp.kokoro_voices import KOKORO_VOICES


class VoicePairUnavailable(ValueError):
    pass


def pair_options(settings):
    labels = dict(KOKORO_VOICES)
    lead = settings.get("voice", "am_adam")
    if lead not in labels:
        lead = "am_adam"
    partner = "af_heart" if lead != "af_heart" else "am_adam"
    default = (lead, partner)
    choices = [default, (partner, lead)]
    label = f"Automatic · {labels[lead]} + {labels[partner]}"
    return [("", label, default)] + [("|".join(p), " + ".join(labels[v] for v in p), p) for p in choices]


def voice_pair(settings):
    selected = settings.get("commentary_kokoro_pair") or ""
    if selected:
        labels = dict(KOKORO_VOICES)
        if isinstance(selected, str):
            pair = tuple(selected.split("|"))
            if len(pair) == 2 and pair[0] != pair[1] and all(v in labels for v in pair):
                return pair
    choices = pair_options(settings)
    for value, _label, pair in choices:
        if value == selected:
            return pair
    raise VoicePairUnavailable(
        "That announcer pair is unavailable. Choose an available pair in Speech & voices."
    )
