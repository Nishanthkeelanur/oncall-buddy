"""Takes passwords, keys and personal details out of text before it goes anywhere.

ask() runs every prompt through redact(), so no agent can skip it. When in doubt
it removes too much: losing a harmless word is better than leaking a password.

It can't know every secret. One that doesn't look like a secret, isn't named like
one, and isn't in .env will get through.
"""
import os
import re
from pathlib import Path
from urllib.parse import quote

ENV_FILE = Path(__file__).parent.parent / ".env"
HIDDEN = "[REDACTED]"

# Anything shorter, such as "airflow", is also an ordinary word that logs are full of.
SHORTEST_SECRET = 8

SECRET_WORD = r"(?:password|passwd|pwd|secret|token(?!s)|credential(?!s)|(?:api|access|private|fernet)[_-]?key)"
NAME = rf"{SECRET_WORD}[\w-]{{0,40}}"
# Code that looks a secret up, such as conn.password, doesn't give it away.
NOT_A_SECRET = r"(?:(?:conn|connection|os|self|settings|config)\.|[{$\[]|(?:str|bytes|None|null|True|False)\b)"

# Repeats have an upper limit where they could overlap. Without one, a long log can
# take minutes to check.
PATTERNS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", HIDDEN, re.DOTALL),
    # postgresql://user:password@host
    (r"(\b[a-z][\w+.-]{0,20}://[^\s:/@]{0,100}:)\S{1,300}@", rf"\1{HIDDEN}@", re.IGNORECASE),
    # Authorization: Bearer abc
    (r"""(authorization["']?[ \t]*[:=][ \t]*(?:[rbfu]{0,2}["'])?)(?![rbfu]{0,2}["']|(?:(?:bearer|basic|token)[ \t]+)?[{$])(?:(?:bearer|basic|token)[ \t]+)?[^\s"',{]+""", rf"\1{HIDDEN}", re.IGNORECASE),
    # Needs a digit, "=" or capital inside it, so "basic authentication" is left alone
    (r"\b((?i:bearer|basic))[ \t]+(?=\w[\w.~+/=-]*[\dA-Z=])[\w.~+/=-]{8,}", rf"\1 {HIDDEN}", 0),
    # password = "abc", "api_key": "abc"
    (rf"""({NAME}["']?[ \t]*[:=]=?[ \t]*[rbfu]{{0,2}})(["'])(?:\\.|(?!\2).)+(?:\2|$)""", rf"\1\2{HIDDEN}\2", re.IGNORECASE | re.MULTILINE),
    # password=abc, api_key: abc
    (rf"""({NAME}["']?[ \t]*[:=]=?[ \t]*)(?!{NOT_A_SECRET}|[rbfu]{{0,2}}["'])(?!\[REDACTED\])[^\s"'&]+""", rf"\1{HIDDEN}", re.IGNORECASE),
    # ALTER USER bob PASSWORD 'abc'
    (r"""\b(password|identified by)([ \t]+)(["']).+?(?:\3|$)""", rf"\1\2\3{HIDDEN}\3", re.IGNORECASE | re.MULTILINE),
    # Keys that are easy to recognise: Anthropic and OpenAI, GitHub, AWS, Slack, Google, login tokens, Fernet
    (r"\bsk-[\w-]{16,}", HIDDEN, 0),
    (r"\b(?:gh[pousr]_|github_pat_)\w{20,}", HIDDEN, 0),
    (r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", HIDDEN, 0),
    (r"\bxox[a-z]-[\w-]{10,}", HIDDEN, 0),
    (r"\bAIza[\w-]{30,}", HIDDEN, 0),
    (r"\beyJ[\w-]{8,2000}\.[\w-]{8,}(?:\.[\w-]+)?", HIDDEN, 0),
    (r"(?<![\w-])[\w-]{43}=(?!=)", HIDDEN, 0),
    # Personal details
    (r"\b[\w.+-]{1,64}@[\w-]{1,63}\.[\w.-]{0,190}\w", "[EMAIL]", 0),
    (r"(?<![\w.])\+[1-9](?:[ ()-]?\d){8,13}(?!\d)", "[PHONE]", 0),
    (r"(?<![\w.:+-])0\d{2,4} ?\d{3,4} ?\d{3,4}(?![\w.:-])", "[PHONE]", 0),
]
RULES = [(re.compile(pattern, flags), replacement) for pattern, replacement, flags in PATTERNS]


def redact(text: str) -> str:
    for secret in known_secrets():
        text = text.replace(secret, HIDDEN)
    for pattern, replacement in RULES:
        text = pattern.sub(replacement, text)
    return text


def known_secrets() -> list[str]:
    """Our own secrets, from .env and the environment. Longest first."""
    values = dict(os.environ)
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            name, found, value = line.partition("=")
            if found and not name.lstrip().startswith("#"):
                values[name.strip()] = value.strip().strip("\"'")
    secrets = {
        value for name, value in values.items()
        if re.search(rf"{SECRET_WORD}|_key$", name, re.IGNORECASE) and len(value) >= SHORTEST_SECRET
    }
    # In a web address, characters such as "/" are written differently
    return sorted(secrets | {quote(value, safe="") for value in secrets}, key=len, reverse=True)
