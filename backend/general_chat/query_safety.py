"""Context-free checks shared by the local planner and isolated public worker.

The worker never receives chat history, file data or configured private labels.
Only the caller can enforce those additional restrictions.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from datetime import datetime

_EMAIL_RE = re.compile(
    r"\b[\w.+-]{1,1024}@"
    r"(?:[\w](?:[\w-]{0,61}[\w])?\.)+"
    r"[\w-]{2,63}\b"
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d .()/-]{6,}\d)(?!\w)")
_LONG_NUMBER_RE = re.compile(r"(?<!\w)\d(?:[\d-]{5,}\d)(?!\w)")
_PRIVATE_IP_RE = re.compile(
    r"(?<![\w:.])(?P<ipv4>(?:\d{1,3}\.){3}\d{1,3})(?::\d+)?(?![\w:.])"
    r"|(?<![\w:])\[(?P<bracketed_ipv6>[0-9A-Fa-f:.]+)\](?::\d+)?(?![\w])"
    r"|(?<![\w:])(?P<ipv6>[0-9A-Fa-f]{0,4}"
    r"(?:(?::[0-9A-Fa-f]{0,4}){1,6}:(?:\d{1,3}\.){3}\d{1,3}"
    r"|(?::[0-9A-Fa-f]{0,4}){2,7}))(?![\w:]|\.\d)"
)
_PRIVATE_HOST_RE = re.compile(
    r"(?i)(?<![\w.-])(?:localhost(?:\.localdomain)?|"
    r"(?:[a-z0-9-]+\.)+(?:localhost|local|internal|intranet|corp|lan|home|test))"
    r"(?![\w.-])"
)
_PRIVATE_PATH_RE = re.compile(
    r"(?i)(?:\\\\[^\s<>\"'`|]+(?:\\[^\s<>\"'`|]*)*|"
    r"(?<![\w])[a-z]:[\\/][^\s<>\"'`|,;]+|"
    r"(?<![\w])/[^\s<>\"'`|,;]+)"
)
_MONEY_SYMBOL = r"(?:US\$|[$€£¥₹₱₩₽₺₫₪₦])"
_MONEY_CODE = (
    r"(?<![^\W\d_])(?:USD|EUR|GBP|CAD|AUD|JPY|CNY|INR|CHF|MXN|BRL|KRW|RUB|NZD|HKD|SGD|ZAR)(?![^\W\d_])"
)
_CURRENCY = (
    rf"(?:{_MONEY_SYMBOL}|{_MONEY_CODE}|"
    r"(?<![^\W\d_])(?:dollars?|d[oó]lar(?:es)?|euros?|pounds?|libras?|pesos?|yen(?:es)?|yuan(?:es)?|"
    r"rupees?|rupias?|francs?|reais|rublos?)(?![^\W\d_]))"
)
# NFKC folds non-breaking spaces into ordinary grouping separators.
_AMOUNT = r"(?:\d{1,3}(?:[ '’]\d{3}){1,5}(?:[.,]\d{1,2})?|\d[\d,.]*)"
# A year before the name of the football competition is not a price.
# Match the whole sports query so a payment or additional amount cannot
# borrow the exception from an unrelated fixture mentioned in the turn.
_EUROS_FIXTURE = re.compile(
    r"(?:uefa\s+)?(?:19|20)\d{2}\s+euros\s+"
    r"(?:finals?|semi[- ]?finals?|quarter[- ]?finals?|matches|fixtures|standings|winners?)"
    r"(?:\s+(?:score|results?|highlights|winners?))?[?!.]?",
    re.I,
)
_PRIVATE_PRICE_RE = re.compile(
    r"\b(?:price|cost|quote|bid|rate|precio|cost[eo]|importe|tarifa|presupuesto|"
    r"prix|co[uû]t|montant|preis|kosten|pre[cç]o|valor)(?=\b|\d)"
    rf"(?!\s+(?:19|20)\d{{2}}\b(?![.,]\d|\s*{_CURRENCY}))"
    rf"\s*(?:is|of|es|de|est|von|:|=)?\s*(?:{_CURRENCY})?\s*{_AMOUNT}(?:\s*{_CURRENCY})?"
    rf"|(?:{_MONEY_SYMBOL}|{_MONEY_CODE})\s*{_AMOUNT}"
    rf"|(?<!\w){_AMOUNT}\s*{_CURRENCY}",
    re.I,
)
_PRIVATE_ID_RE = re.compile(
    r"\b(?:account|acct|customer|client|quote|invoice|purchase\s+order|po|"
    r"contract|ticket|case)\s*(?:id|number|no\.?|#)?\s*[:#-]?\s*"
    r"(?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{3,}\b",
    re.IGNORECASE,
)
_PRIVATE_POLICY_ID_RE = re.compile(
    r"\bpolicy\s*(?:id|number|no\.?|#)\s*[:#-]?\s*"
    r"(?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{3,}\b",
    re.IGNORECASE,
)
_CREDENTIAL_RE = re.compile(
    r"(?:\b(?:password\s+managers?|secret\s+rotation)\s*[:=-]\s*[A-Za-z0-9._~+/_-]+|"
    r"\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
    r"secret(?!\s+rotation\b|\s+service\b)|password(?!\s+managers?\b)|authorization)"
    r"(?:\s*(?:is\s+|[:=]\s*)(?:bearer\s+)?\S+|"
    r"\s+(?:bearer\s+)?[A-Za-z0-9._~+/_-]+|[A-Za-z0-9._~+/_-]{4,})|"
    r"\bbearer\s+[A-Za-z0-9._~+/-]{16,}|"
    r"\b(?:sk|pk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{6,})",
    re.IGNORECASE,
)
_PRIVATE_LABEL_RE = re.compile(
    r"\b(?:customer|client|contact|account|supplier|company)\s*(?:name\s*)?"
    r"(?:is\s+|[:=]\s*)[A-Z][\w&'.-]*(?:\s+[A-Z][\w&'.-]*){0,3}",
    re.IGNORECASE,
)
_ADDRESS_RE = re.compile(
    r"\b(?!(?:19|20)\d{2}\s+(?:US\s+)?Supreme\s+Court\b)"
    r"\d{1,5}\s+[\w.'-]+(?:\s+[\w.'-]+){0,3}\s+"
    r"(?:street|st\.?|road|rd\.?|avenue|ave\.?|boulevard|blvd\.?|lane|ln\.?|"
    r"drive|dr\.?|court|ct\.?|way)\b[^,;\n]*",
    re.IGNORECASE,
)


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if not address.is_global:
        return False
    if not isinstance(address, ipaddress.IPv6Address):
        return True

    embedded = address.ipv4_mapped or address.sixtofour
    if embedded is None and address.teredo is not None:
        embedded = address.teredo[1]
    if embedded is None and address.packed[:12] == b"\0" * 12:
        embedded_value = int(address) & 0xFFFF_FFFF
        if embedded_value not in {0, 1}:
            embedded = ipaddress.IPv4Address(embedded_value)
    if embedded is None and address in ipaddress.ip_network("64:ff9b::/96"):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF)
    return embedded is None or embedded.is_global


def _strip_private_ip(match: re.Match[str]) -> str:
    value = match.group(0)
    address_text = (
        match.group("ipv4")
        or match.group("bracketed_ipv6")
        or match.group("ipv6")
    )
    try:
        address = ipaddress.ip_address(address_text)
    except ValueError:
        return value
    return " " if not _is_public_address(address) else value


def _remove_number(match: re.Match[str]) -> str:
    """Keep valid public ISO days. Labelled identifiers are still screened."""
    raw = match.group()
    # A public IPv4 address, including the dotted tail of IPv6, can look
    # like a phone number. Private addresses were screened as a unit above.
    if raw.count(".") == 3:
        try:
            if _is_public_address(ipaddress.IPv4Address(raw)):
                return raw
        except ValueError:
            return " "
    if re.fullmatch(r"(?:19|20)\d\d-\d\d-\d\d", raw):
        try:
            datetime.fromisoformat(raw)
        except ValueError:
            return " "
        return raw
    return " "


def strip_sensitive_terms(query: str) -> str:
    """Screen one bounded public proposal using only the proposal itself."""
    query = unicodedata.normalize("NFKC", query)
    query = _CREDENTIAL_RE.sub(" ", query)
    query = _URL_RE.sub(" ", query)
    query = _EMAIL_RE.sub(" ", query)
    query = _PRIVATE_IP_RE.sub(_strip_private_ip, query)
    query = _PRIVATE_HOST_RE.sub(" ", query)
    query = _PRIVATE_PATH_RE.sub(" ", query)
    query = _PHONE_RE.sub(_remove_number, query)
    query = _LONG_NUMBER_RE.sub(_remove_number, query)
    if not _EUROS_FIXTURE.fullmatch(query.strip()):
        query = _PRIVATE_PRICE_RE.sub(" ", query)
    query = _PRIVATE_ID_RE.sub(
        lambda m: m.group() if re.fullmatch(r"contract\s+(?:19|20)\d{2}", m.group(), re.I) else " ",
        query,
    )
    query = _PRIVATE_POLICY_ID_RE.sub(" ", query)
    query = _PRIVATE_LABEL_RE.sub(" ", query)
    query = _ADDRESS_RE.sub(" ", query)
    return re.sub(r"[\"'`]{1,3}[^\"'`\n]{40,}[\"'`]{1,3}", " ", query)


def contains_credential(query: str) -> bool:
    # Retain public spelling such as C++ while checking the syntax-free form.
    plain = re.sub(r"[\[\]#+]", " ", query)
    return bool(_CREDENTIAL_RE.search(query) or _CREDENTIAL_RE.search(plain))


def is_screened_query(query: str) -> bool:
    """Reject an unsafe or unnormalized proposal before looking up a destination."""
    return (
        0 < len(query) <= 256 and query == " ".join(query.split())
        and len(query.split()) <= 18 and "[redacted]" not in query.casefold()
        and strip_sensitive_terms(query) == query and not contains_credential(query)
    )
