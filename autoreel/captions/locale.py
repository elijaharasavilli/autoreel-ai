"""The few fixed lines AutoReel writes itself, in English, Telugu and Hindi.

The story text comes from the local AI; these are the call-to-action lines,
the "Part N is out" comment and the extra hashtags for each language.
"""

LANGUAGE_NAMES = {
    "en": "English",
    "te": "Telugu (Telugu script)",
    "hi": "Hindi (Devanagari script)",
}

FOLLOW_NEXT = {
    "en": "Follow for Part {n} \U0001f514",
    "te": "Part {n} కోసం ఫాలో అవ్వండి \U0001f514",
    "hi": "Part {n} के लिए फ़ॉलो करें \U0001f514",
}

THE_END = {
    "en": "The end! Follow for the next story \U0001f514",
    "te": "కథ అయిపోయింది! తర్వాతి కథ కోసం ఫాలో అవ్వండి \U0001f514",
    "hi": "कहानी ख़त्म! अगली कहानी के लिए फ़ॉलो करें \U0001f514",
}

PART_OUT = {
    "en": "{name}Part {n} is out now! \U0001f449 Watch it on our profile{handle}{tag}",
    "te": "{name}Part {n} వచ్చేసింది! \U0001f449 మా ప్రొఫైల్‌లో చూడండి{handle}{tag}",
    "hi": "{name}Part {n} आ गया है! \U0001f449 हमारी प्रोफ़ाइल पर देखें{handle}{tag}",
}

# Hashtags people search for in each language (always allowed, used to top up)
LANGUAGE_TAGS = {
    "en": [],
    "te": ["telugu", "telugustories", "telugureels"],
    "hi": ["hindi", "hindistory", "hindikahani"],
}


def _lang(language: str) -> str:
    return language if language in FOLLOW_NEXT else "en"


def follow_next(language: str, part: int) -> str:
    return FOLLOW_NEXT[_lang(language)].format(n=part)


def the_end(language: str) -> str:
    return THE_END[_lang(language)]


def part_out(language: str, name: str, part: int, handle: str = "", tag: str = "") -> str:
    return PART_OUT[_lang(language)].format(name=name, n=part, handle=handle, tag=tag)


def language_instruction(language: str) -> str:
    if _lang(language) == "en":
        return "Write in English."
    return (
        f"Write hook_line, caption, question, description and thumbnail_text in "
        f"{LANGUAGE_NAMES[language]}, the way people talk on Instagram. "
        "Hashtags may be in English letters."
    )
