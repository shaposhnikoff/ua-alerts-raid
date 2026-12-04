"""Static oblast directory, slug generation and name matching."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Oblast:
    slug: str
    name_uk: str
    name_en: str
    lat: float
    lon: float


# 24 oblasts + Kyiv city (+ Crimea / Sevastopol, which providers occasionally report).
# Oblast slugs follow tryvoha.online where known (kyivska, kirovogradska); coordinates are approximate centroids
# used only as a geocoding fallback for map markers.
OBLASTS: list[Oblast] = [
    Oblast("vinnytska", "Вінницька область", "Vinnytsia oblast", 49.10, 28.50),
    Oblast("volynska", "Волинська область", "Volyn oblast", 51.00, 25.00),
    Oblast("dnipropetrovska", "Дніпропетровська область", "Dnipropetrovsk oblast", 48.40, 35.10),
    Oblast("donetska", "Донецька область", "Donetsk oblast", 48.20, 37.70),
    Oblast("zhytomyrska", "Житомирська область", "Zhytomyr oblast", 50.50, 28.40),
    Oblast("zakarpatska", "Закарпатська область", "Zakarpattia oblast", 48.40, 23.30),
    Oblast("zaporizka", "Запорізька область", "Zaporizhzhia oblast", 47.40, 35.70),
    Oblast("ivano-frankivska", "Івано-Франківська область", "Ivano-Frankivsk oblast", 48.70, 24.60),
    Oblast("kyivska", "Київська область", "Kyiv oblast", 50.20, 30.60),
    Oblast("kirovogradska", "Кіровоградська область", "Kirovohrad oblast", 48.40, 32.00),
    Oblast("luhanska", "Луганська область", "Luhansk oblast", 48.80, 39.00),
    Oblast("lvivska", "Львівська область", "Lviv oblast", 49.70, 24.00),
    Oblast("mykolaivska", "Миколаївська область", "Mykolaiv oblast", 47.30, 31.90),
    Oblast("odeska", "Одеська область", "Odesa oblast", 46.80, 30.30),
    Oblast("poltavska", "Полтавська область", "Poltava oblast", 49.60, 34.00),
    Oblast("rivnenska", "Рівненська область", "Rivne oblast", 51.00, 26.30),
    Oblast("sumska", "Сумська область", "Sumy oblast", 51.00, 34.20),
    Oblast("ternopilska", "Тернопільська область", "Ternopil oblast", 49.40, 25.60),
    Oblast("kharkivska", "Харківська область", "Kharkiv oblast", 49.50, 36.50),
    Oblast("khersonska", "Херсонська область", "Kherson oblast", 46.70, 33.30),
    Oblast("khmelnytska", "Хмельницька область", "Khmelnytskyi oblast", 49.40, 27.00),
    Oblast("cherkaska", "Черкаська область", "Cherkasy oblast", 49.20, 31.40),
    Oblast("chernivetska", "Чернівецька область", "Chernivtsi oblast", 48.30, 25.90),
    Oblast("chernihivska", "Чернігівська область", "Chernihiv oblast", 51.30, 32.00),
    Oblast("kyiv", "м. Київ", "Kyiv city", 50.45, 30.52),
    Oblast("crimea", "Автономна Республіка Крим", "Crimea", 45.20, 34.20),
    Oblast("sevastopol", "м. Севастополь", "Sevastopol city", 44.60, 33.52),
]
OBLAST_BY_SLUG = {o.slug: o for o in OBLASTS}

# Extra slugs accepted on input (tryvoha style "-oblast" suffix is handled separately).
SLUG_ALIASES = {
    "m-kyiv": "kyiv", "kyiv-city": "kyiv", "kiev": "kyiv",
    "kirovohradska": "kirovogradska", "krym": "crimea", "ar-krym": "crimea",
}

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ж": "zh", "з": "z",
    "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "shch", "ь": "", "ю": "iu", "я": "ia", "ё": "e", "ы": "y", "э": "e", "ъ": "",
}
_WORD_START = {"є": "ye", "ї": "yi", "й": "y", "ю": "yu", "я": "ya"}


def translit(text: str) -> str:
    """Ukrainian → Latin (KMU-2010 style), lowercase."""
    out: list[str] = []
    prev_alpha = False
    text = text.lower().replace("’", "").replace("'", "").replace("ʼ", "").replace("зг", "zgh")
    for ch in text:
        if not prev_alpha and ch in _WORD_START:
            out.append(_WORD_START[ch])
        else:
            out.append(_TRANSLIT.get(ch, ch))
        prev_alpha = ch.isalpha()
    return "".join(out)


def slugify(name: str) -> str:
    s = translit(name)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def _norm(name: str) -> str:
    s = name.lower().replace("’", "").replace("'", "").replace("ʼ", "")
    s = re.sub(r"(^|\s)(область|обл\.?|м\.|місто)(?=\s|$)", " ", s)
    s = s.replace("автономна республіка", "")
    return re.sub(r"\s+", " ", s).strip(" .")


_OBLAST_BY_NORM: dict[str, str] = {}
for _o in OBLASTS:
    _OBLAST_BY_NORM[_norm(_o.name_uk)] = _o.slug
    _OBLAST_BY_NORM[_norm(_o.name_en)] = _o.slug
_OBLAST_BY_NORM.update({"київ": "kyiv", "kyiv": "kyiv", "крим": "crimea", "севастополь": "sevastopol"})


def oblast_slug_by_name(name: str | None) -> str | None:
    """Map a provider/LLM oblast name ('Київська область', 'м. Київ', 'Kyiv oblast') to its slug."""
    if not name:
        return None
    n = _norm(name)
    if n in _OBLAST_BY_NORM:
        return _OBLAST_BY_NORM[n]
    if n in OBLAST_BY_SLUG:
        return n
    # prefix match on the stem: 'дніпропетровська обл' / 'Dnipropetrovsk' (6 letters keeps Чернівецька ≠ Чернігівська)
    for key, slug in _OBLAST_BY_NORM.items():
        if len(n) >= 6 and len(key) >= 6 and key[:6] == n[:6]:
            return slug
    return None


def district_slug(name_uk: str) -> str:
    """'Броварський район' → 'brovarskyi-raion'."""
    s = slugify(name_uk)
    if not s.endswith("-raion") and "raion" not in s:
        s += "-raion"
    return s
