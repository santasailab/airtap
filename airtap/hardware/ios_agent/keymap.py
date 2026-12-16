"""US-layout key mapping: text -> HID usages, and 'cmd+shift+4' style combos."""

MOD_CTRL, MOD_SHIFT, MOD_ALT, MOD_GUI = 0x01, 0x02, 0x04, 0x08
WAKE_COMBO = "shift"  # Nonprinting press/release; never inject a space into a focused field.

MODIFIERS = {
    "ctrl": MOD_CTRL, "control": MOD_CTRL,
    "shift": MOD_SHIFT,
    "alt": MOD_ALT, "option": MOD_ALT, "opt": MOD_ALT,
    "cmd": MOD_GUI, "command": MOD_GUI, "meta": MOD_GUI, "gui": MOD_GUI,
    "win": MOD_GUI, "super": MOD_GUI,
}

_NAMED = {
    "enter": 0x28, "return": 0x28, "esc": 0x29, "escape": 0x29,
    "backspace": 0x2A, "tab": 0x2B, "space": 0x2C, "capslock": 0x39,
    "insert": 0x49, "home": 0x4A, "pageup": 0x4B, "delete": 0x4C, "del": 0x4C,
    "end": 0x4D, "pagedown": 0x4E,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
    "minus": 0x2D, "equal": 0x2E, "comma": 0x36, "period": 0x37, "slash": 0x38,
}
for _i in range(12):
    _NAMED[f"f{_i + 1}"] = 0x3A + _i

_UNSHIFTED = {}
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _UNSHIFTED[_c] = 0x04 + _i
for _i, _c in enumerate("123456789"):
    _UNSHIFTED[_c] = 0x1E + _i
_UNSHIFTED["0"] = 0x27
_UNSHIFTED.update({
    "-": 0x2D, "=": 0x2E, "[": 0x2F, "]": 0x30, "\\": 0x31, ";": 0x33,
    "'": 0x34, "`": 0x35, ",": 0x36, ".": 0x37, "/": 0x38, " ": 0x2C,
})

_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]",
    "|": "\\", ":": ";", '"': "'", "~": "`", "<": ",", ">": ".", "?": "/",
}


def char_to_key(ch: str):
    """Return (modifier_bits, usage) for one character. KeyError if unsupported."""
    if ch == "\n":
        return 0, 0x28
    if ch == "\t":
        return 0, 0x2B
    if ch in _UNSHIFTED:
        return 0, _UNSHIFTED[ch]
    if ch.isascii() and ch.isalpha() and ch.isupper():
        return MOD_SHIFT, _UNSHIFTED[ch.lower()]
    if ch in _SHIFTED:
        return MOD_SHIFT, _UNSHIFTED[_SHIFTED[ch]]
    raise KeyError(ch)


# Punctuation a writer's software or a model puts in place of what a US keyboard has. Each is typed as the key it
# stands for, so a message is not refused whole for a mark nobody chose (four messages were once refused
# for a curly apostrophe or a long dash). Only marks with a plain equivalent are here. A letter with an accent, an
# emoji or another script has none, and text holding one is still refused, never changed: "José" is not typed as
# "Jose" behind the person's back.
_TYPING_PUNCTUATION = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'", "\u2039": "'", "\u203a": "'",   # single quotes, prime
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"', "\u00ab": '"', "\u00bb": '"',   # double quotes
    "\u2014": "-", "\u2013": "-", "\u2212": "-", "\u2010": "-", "\u2011": "-",                   # dashes, minus, hyphens
    "\u2026": "...",                                                                              # ellipsis
    "\u00a0": " ", "\u202f": " ", "\u2009": " ", "\u200a": " ", "\u2007": " ",                   # spaces that do not break
    "\u200b": None, "\u200c": None, "\u200d": None, "\ufeff": None,                              # marks with no width
    "\u2022": "*", "\u00d7": "x",
})
_SUBST = {"\t": "    "}


def normalize_typing_punctuation(text: str) -> str:
    """Replace typographic punctuation with the US keyboard keys it stands for; change nothing else."""
    return text.translate(_TYPING_PUNCTUATION)


def normalize(text: str) -> tuple:
    """Make text typeable on a US keyboard: smart quotes/dashes -> ASCII, accents stripped
    (é -> e), anything still untypeable dropped. Returns (clean_text, dropped_chars)."""
    import unicodedata
    out, dropped = [], []
    for ch in normalize_typing_punctuation(text):
        ch = _SUBST.get(ch, ch)
        if len(ch) > 1 or not unsupported_chars(ch):
            out.append(ch)
            continue
        base = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        if base and not unsupported_chars(base):
            out.append(base)
        else:
            dropped.append(ch)
    return "".join(out), dropped


def unsupported_chars(text: str) -> list:
    bad = []
    for ch in text:
        try:
            char_to_key(ch)
        except KeyError:
            if ch not in bad:
                bad.append(ch)
    return bad


def parse_combo(combo: str):
    """'cmd+shift+4' -> (mods, [usages]). Modifier-only combos are allowed."""
    mods, keys = 0, []
    parts = [p.strip() for p in combo.strip().lower().split("+")] if combo.strip() != "+" else ["+"]
    # allow a literal '+' key written as 'cmd++' (empty last token)
    if combo.strip().endswith("++"):
        parts = [p.strip() for p in combo.strip().lower()[:-2].split("+")] + ["+"]
    for p in parts:
        if not p:
            raise ValueError(f"empty key in combo {combo!r}")
        if p in MODIFIERS:
            mods |= MODIFIERS[p]
        elif p in _NAMED:
            keys.append(_NAMED[p])
        elif len(p) == 1:
            try:
                m, u = char_to_key(p)
            except KeyError:
                raise ValueError(f"unknown key {p!r} in combo {combo!r}") from None
            mods |= m
            keys.append(u)
        else:
            raise ValueError(f"unknown key {p!r} in combo {combo!r}")
    if len(keys) > 6:
        raise ValueError("at most 6 non-modifier keys per combo")
    return mods, keys
