"""Bounded literal evidence from a regular Markdown document in an app's shared directory."""

import re
import unicodedata

# These documents and folders are outside overnight discovery, including their titles.
_SENSITIVE = re.compile(
    r'bitwarden|onepassword|lastpass|dashlane|keepersecurity|duosecurity|authy|nordpass|protonpass|enpass|okta|pass(?:word|phrase|key)s?|credential|authenticator|keychain|private[\s_-]*keys?|'
    r'(?:api|access|secret|signing|encryption)[\s_-]*(?:key|token)|(?:session|bearer)[\s_-]*token|'
    r'(?:seed|recovery|mnemonic|backup)[\s_-]*(?:phrase|code|key|words)|'
    r'\b(?:vault|secret|secrets|private|hidden|trash|trashed|keyring|pin[\s_-]*code)\b|'
    r'-----BEGIN [A-Z ]+-----|\beyJ[A-Za-z0-9_-]{12,}\.|\b(?:sk-|gh[pousr]_|AKIA)[a-zA-Z0-9_-]{12,}|'
    r'\b\d{3}-\d{2}-\d{4}\b|(?<!\d)(?:\d[ -]?){13,19}(?!\d)', re.IGNORECASE)
_BOX = re.compile(r'^ {0,3}[-*+] +\[([ xX])\] +(.+?)\s*$')
_NON_LITERAL = re.compile(r'[\x00-\x1f\x7f<>\[\]`{}|\\/@=]|www\.|\b[A-Za-z0-9_-]{24,}\b|\d{6,}|[\w-]+\.(?:com|net|org)\b', re.I)


def protected_text(value):
    return bool(_SENSITIVE.search(value) or ('_' in value and _SENSITIVE.search(value.replace('_', ' '))))


def checklist(title, data):
    """Return only observable checkbox labels and counts. Ordinary paragraphs never leave the charger."""
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return None
    if '\x00' in text or protected_text(text):
        return None
    done = open_items = 0
    labels = []
    fenced = None
    frontmatter = text.startswith(('---\n', '---\r\n'))
    comment = False
    for index, line in enumerate(text.splitlines()):
        if frontmatter:
            if index and line.strip() in {'...', '---'}:
                frontmatter = False
            continue
        if '<!--' in line or comment:
            comment = '-->' not in line
            continue
        stripped = line.lstrip(' ')
        if stripped.startswith(('```', '~~~')):
            mark = stripped[0]
            length = len(stripped) - len(stripped.lstrip(mark))
            if fenced is None:
                fenced = (mark, length)
            elif mark == fenced[0] and length >= fenced[1] and not stripped[length:].strip():
                fenced = None
            continue
        if fenced or not (match := _BOX.fullmatch(line)):
            continue
        label = match[2].strip()
        if (not 3 <= len(label) <= 100 or not any(ch.isalpha() for ch in label) or _NON_LITERAL.search(label)
                or any(unicodedata.category(ch).startswith('C') for ch in label)):
            continue
        if match[1] != ' ':
            done += 1
        else:
            open_items += 1
            if len(labels) < 4:
                labels.append(label)
    # A completely parsed file may now have zero boxes; that withdraws its previous evidence.
    return {'title': title, 'unchecked': labels, 'open': open_items, 'done': done}
