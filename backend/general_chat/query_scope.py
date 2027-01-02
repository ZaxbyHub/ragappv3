"""Match screened suggestions to one user-attested subject, independently of routing."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime

from .public_regions import public_pair_heading
from .research import query_terms
from .temporal import without_leading_date

_WORD = re.compile(r"[^\W_]+(?:['’](?![sS]\b)[^\W_]+)*")
_REDACTED = re.compile(r"\[redacted\]", re.I)
_DURATION_COUNT = re.compile(
    r"\b(?:last|past|previous|últim[oa]s?)\s+\d{1,8}(?=\s+(?:days?|months?|weeks?|years?|mes(?:es)?|años?|días?)\b)",
    re.I,
)
_COURTESY_ONLY = re.compile(r"(?:thanks|thank you|gracias|merci)(?:\s+in\s+advance)?[.! ]*", re.I)
_DEPENDENCY_FIELD = re.compile(
    r"^\s*(?:requires?|requirements?|dependenc(?:y|ies))\s*[:=]\s*"
    r"(?:\[\s*)?[\"']?([\w@][\w@.+/-]{1,79})"
    r"(?=$|[\s\"',;\]}]|(?:==|!=|~=|[<>]=?)\s*\d)",
    re.I,
)
_IMPORT_LINE = re.compile(r"^[ \t]*(?:import\b|from[ \t]+[\w.]+[ \t]+import\b)", re.M)
_FROM_IMPORT = re.compile(r"from[ \t]+([\w.]+)[ \t]+import\b")
_MODULE_ALIAS = re.compile(r"([\w.]+)(?:[ \t]+as[ \t]+[^\W\d]\w*)?")
_NAMED_BINDINGS = r"(?:\*\s+as\s+[\w$]+|\{[^{};]*\})"
_QUOTED_IMPORT = re.compile(
    rf"(?:(?:type\s+)?(?:[\w$]+(?:\s*,\s*{_NAMED_BINDINGS})?|{_NAMED_BINDINGS})\s*\bfrom\s*)?"
    r"""(?P<quote>["'])(?P<module>[^"'\r\n]+)(?P=quote)""",
)
# Match comments and quoted strings as units before considering a line
# start. This keeps declaration-shaped text inside a block out of lookup.
_SOURCE_TOKEN = re.compile(
    r"(?P<comment>//[^\n]*|#[^\n]*|/\*.*?(?:\*/|\Z))"
    r"|(?P<prefixed>\b[A-Za-z_]\w*#*[\"'])"
    r"|(?P<quote>\"{3}|'{3}|[\"'`])(?:\\.|(?!(?P=quote))[^\\])*(?:(?P=quote)|\\?\Z)"
    r"|(?P<start>^[ \t]*(?=[A-Za-z]))",
    re.MULTILINE | re.DOTALL,
)
_JSON_DEPENDENCY_FIELDS = frozenset({
    "dependencies",
    "devdependencies",
    "peerdependencies",
    "optionaldependencies",
    "require",
    "require-dev",
    "requiredev",
    "requires",
    "requirements",
})
_PACKAGE_SCOPE = r"@[a-z0-9][a-z0-9._-]{0,38}/"
_PACKAGE_BASE = r"[a-z0-9][a-z0-9._-]{0,78}"
_DEPENDENCY_NAME = re.compile(rf"(?:{_PACKAGE_SCOPE})?{_PACKAGE_BASE}", re.ASCII | re.I)
_SCOPED_DEPENDENCY = re.compile(
    rf"(?<![\w@./-]){_PACKAGE_SCOPE}{_PACKAGE_BASE}(?![\w./-])", re.ASCII | re.I,
)
_SENSITIVE_DEPENDENCY_NAME = re.compile(
    r"(?:^|[.@/_-])(?:secrets?|tokens?|password|passwd|credentials?|"
    r"(?:api|access|private)[_-]?key)(?:$|[./_-])", re.I,
)
# Remove action and time modifiers, never substrings of topic words. In
# particular, "web" in "web standards" names a subject.
_SEARCH_ACTION = re.compile(
    r"\b(?:(?:do|run|perform)\s+(?:a\s+)?)?web\s+search\b|"
    r"\bsearch\s+(?:the\s+)?web\b|\b(?:on|en)\s+(?:the|la)\s+web\b|"
    r"\b(?:you\s+have\s+)?access\s+to\b|\blook\s+(?:it|this|that|them)\s+up\b",
    re.I,
)
_MODIFIERS = frozenset("""
    give tell me show find search research verify check cite online look up attached
    attachment file files document uploaded supplied available update updates status
    latest current currently today yesterday recent recently new news public official
    information documentation docs api release notes stable version effective date
    last past previous several few month months week weeks day days year years changed
    changes more again access now sources term terms since until period lately
    busca buscalo buscar en la el los las de del que ha ultimos ultimas meses mes
    anos se cambiado cambios por favor
""".split())
_GENERIC = frozenset("relations relationship relationships ties topic issue question subject situation".split())
_REFERS = re.compile(
    r"\b(it|its|that|this|they|their|those|them|these|previous|same|again|"
    r"what about|tell me more|look it up|buscalo|latest|current|as of|last|past|"
    r"(?:verify|check|confirm|describe|identify|explain|locate|find|name)\s+the)\b", re.I,
)
# Canonical spellings supplement initials derived from the actual user turn.
# They confer no permission to add a country or otherwise change the topic.
_ALIASES = (
    (re.compile(r"\b(?:united states(?: of america)?|u\.\s*s(?:\.\s*a)?\.?|usa)\b", re.I), "US"),
    (re.compile(r"\bunited kingdom\b", re.I), "UK"),
    (re.compile(r"\beuropean union\b", re.I), "EU"),
    (re.compile(r"\bunited nations\b", re.I), "UN"),
    (re.compile(r"\bworld health organization\b", re.I), "WHO"),
)
_RELATION = re.compile(r"\b(?:relations?|relationships?|ties|bilateral|diplomacy)\b", re.I)
_SPLIT = re.compile(r"\b(?:and|or|also|y|o)\b|[;\n]", re.I)
_NEW_TOPIC = re.compile(r"\b(?:change|switch|new|different|another)\s+topics?\b", re.I)
# A greeting that occupies its own clause is not the first named party in
# a comparison. Leave names such as "Hello Kitty" and literal queries intact.
_OPENING_COURTESY = re.compile(
    r"^\s*(?:hi|hey|hello|greetings|hola|bonjour|thanks|thank you|gracias|merci|"
    r"good (?:morning|afternoon|evening))(?: there)?[.!?,]+\s+(?=\S+\s+\S)", re.I,
)
_TASK_BREAK = re.compile(r"\b(?:and|also|then|y|también)\b|[;?!\n]|\.(?=\s)", re.I)


def _fold(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.replace("’", "'"))
    return "".join(c for c in normalized if not unicodedata.combining(c)).casefold()


def _canonical(value: str) -> str:
    for pattern, name in _ALIASES:
        value = pattern.sub(name, value)
    return value


def _terms(text: str) -> set[str]:
    # Bound repeated matching on large pasted text and collapse whitespace
    # before applying suffix rules. An omission marker is never a subject.
    canonical = _canonical(" ".join(_REDACTED.sub(" ", text[:50_000]).split()))
    canonical = _DURATION_COUNT.sub(" ", canonical)
    # A closing courtesy is not an additional named party. Keep a title
    # containing the same word when it is actually part of the subject.
    canonical = re.sub(
        r"(?<=[?!.])\s+(?:thank\s+you|thanks|gracias|merci)(?:\s+in\s+advance)?[.! ]*$",
        "", canonical, flags=re.I,
    )
    canonical = re.sub(
        r"\s+in\s+(?:simple|plain|lay(?:man['’]s)?)\s+(?:words|language|terms|english)[.!? ]*$",
        "", canonical, flags=re.I,
    )
    # WHO is often filtered as a question word. Preserve an attested acronym.
    terms = query_terms(_SEARCH_ACTION.sub(" ", _fold(canonical))) - _MODIFIERS
    if re.search(r"\bWHO\b", canonical):
        terms.add("who")
    return terms


def _anchors(text: str, terms: set[str], *, include_initial: bool = False) -> set[str]:
    """Names and parties are stronger evidence than common task words."""
    if _RELATION.search(text):
        return terms - _GENERIC - {
            "state", "political", "diplomatic", "diplomacy", "foreign", "bilateral", "trade",
            "situation", "development", "developments", "explain", "give", "overview",
        }
    words = _WORD.findall(_canonical(text))
    emphatic = {_fold(word) for word in words if any(c.isupper() for c in word[1:])} & terms
    start = 0 if include_initial else 1
    names = {_fold(word) for word in words[start:] if word.istitle()} & terms
    # A name written in capitals should not displace a second requested party.
    # Keep the first word of a bare list ("Tesla and NVIDIA") too.
    first_part = _TASK_BREAK.split(text, maxsplit=1)[0].strip()
    if first_part.istitle() and first_part in words:
        names.update({_fold(first_part)} & terms)
    return names | emphatic


_OUTPUT_INSTRUCTION = re.compile(
    r"^\s*(?:(?:please|then)\s+)?(?:draft|compose|make|write|give|produce|provide|generate|"
    r"format|reply|answer|return|respond|present|output)\s+"
    r"(?:[\w-]+\s+){0,7}(?:summary|translation|email|letter|chart|table|outline|bullet\s+points?|"
    r"presentation|slides?|brief|paragraph|poem|script|game|example|reply|response|"
    r"json|csv|yaml|xml|html|markdown|plain\s+text)"
    r"(?:\s+(?:of|about|for)\s+(?:it|that|them|this))?(?:\s+in\s+[\w-]+)?\s*[.,:]?\s*$",
    re.I,
)


_DETAIL_INSTRUCTION = re.compile(
    r"^\s*(?:please\s+)?(?:cite|name|list|identify|include|give|mention)\s+"
    r"(?:(?:a|an|one|two|three|some|several|\d+)\s+)?"
    r"(?:subjects?|examples?|sources?|details?|facts?|reasons?|instances?)\s*[.,:]?\s*$",
    re.I,
)


def _is_output_request(part: str) -> bool:
    part = " ".join(part[:50_000].split())
    return bool(_OUTPUT_INSTRUCTION.fullmatch(part) or _DETAIL_INSTRUCTION.fullmatch(part)
                or _COURTESY_ONLY.fullmatch(part))


def _only_output_terms(message: str) -> set[str]:
    """Separate a requested format from the subject shared by the other clauses."""
    parts = [part for part in _TASK_BREAK.split(message) if part.strip()]
    if len(parts) < 2:
        return set()
    outputs: set[str] = set()
    subjects: set[str] = set()
    for part in parts:
        target = outputs if _is_output_request(part) else subjects
        target.update(_terms(part))
    return outputs - subjects if subjects - _GENERIC else set()


def _subtasks(message: str, anchors: set[str]) -> list[tuple[set[str], set[str]]]:
    """Tokenize the requested parts once for all candidate queries."""
    if _RELATION.search(message):
        return []
    parts = [part for part in _TASK_BREAK.split(message) if part.strip()]
    if len(parts) < 2:
        return []
    result = []
    for index, part in enumerate(parts):
        if _is_output_request(part):
            continue
        words = _terms(part)
        names = _anchors(part, words, include_initial=index > 0 or len(words) == 1) & anchors
        result.append((names, words - _GENERIC))
    return result


def _matches_subtask(
    parts: list[tuple[set[str], set[str]]], anchors: set[str], terms: set[str],
) -> bool:
    """A named part needs its whole name. A descriptive part needs two shared terms."""
    return any(
        (bool(names) and names <= terms) or (not terms & anchors and len(terms & words) >= 2)
        for names, words in parts
    )


def separate_tasks(message: str, primary: str, candidate: str) -> bool:
    """Identify distinct requested subjects among already screened, ranked queries."""
    if _RELATION.search(message):
        return False
    first = _terms(primary) - _GENERIC
    second = _terms(candidate) - _GENERIC
    if not first or not second or first & second:
        return False
    saw_first = saw_second = False
    for part in _TASK_BREAK.split(message):
        if _is_output_request(part):
            continue
        terms = _terms(part)
        if terms & first and not terms & second:
            saw_first = True
        if terms & second and not terms & first:
            saw_second = True
        if saw_first and saw_second:
            return True
    return False


def has_multiple_tasks(message: str) -> bool:
    """Check for the same independent-task boundaries used by query screening."""
    if _RELATION.search(message):
        return False
    # A request to search/cite or a date refinement is not a second
    # question. Count substantive clauses, including dependent details
    # such as "and a subject", without treating them as new named topics.
    return sum(
        bool(_terms(part)) for part in _TASK_BREAK.split(message) if not _is_output_request(part)
    ) > 1


def _aliases(source: str, proposals: list[str]) -> set[str]:
    """Accept acronyms attested by contiguous initials and unspaced script terms."""
    words = _WORD.findall(source)
    initials = "".join(word[0] for word in words).casefold()
    significant = "".join(word[0] for word in words if word.casefold() not in {"of", "the", "and"}).casefold()
    results = set()
    folded = source.casefold()
    for word in _WORD.findall(" ".join(proposals)):
        key = word.casefold()
        if (2 <= len(word) <= 8 and word.isalpha() and word.isupper()
                and (key in initials or key in significant)) or (
            len(word) >= 2 and key in folded and any(unicodedata.east_asian_width(c) in "WF" for c in word)
        ):
            results.add(key)
    return results


def _refinement(text: str) -> bool:
    # Only an entire date/action correction can skip a history entry.
    # A leading date can also introduce a completely new subject.
    return not (_terms(without_leading_date(text)) - _GENERIC)


def subject_context(message: str, history: list[str]) -> list[str]:
    """Only the nearest subject and its subsequent date or action corrections."""
    message = _OPENING_COURTESY.sub("", message, count=1)
    if not history or _NEW_TOPIC.search(message):
        return []
    subject = without_leading_date(message)
    if not _refinement(message) and (
        _anchors(subject, _terms(subject)) or not _REFERS.search(_fold(subject))
    ):
        return []
    for index in range(len(history) - 1, -1, -1):
        if not _refinement(history[index]):
            return history[index:]
    return []


def _clauses(source: str) -> list[str]:
    # A bilateral relationship is one subject, including both parties. Do
    # not turn a list of unrelated names into a new composite search term.
    if _RELATION.search(source):
        return [source]
    return [part for part in _SPLIT.split(source) if part.strip()]


def _is_dependency_name(name: str) -> bool:
    return (
        len(name) <= 80
        and _DEPENDENCY_NAME.fullmatch(name) is not None
        and any(character.isalpha() for character in name)
        and not _SENSITIVE_DEPENDENCY_NAME.search(name)
    )


def _json_dependency_subjects(text: str) -> list[str] | None:
    """Return approved manifest names, or None for non-JSON source text."""
    # Parse a complete manifest, never a truncated prefix or a description
    # that happens to resemble a dependency declaration.
    if len(text) > 64_000:
        return []
    try:
        manifest = json.loads(text)
    except ValueError:
        return None
    except RecursionError:
        return []
    if not isinstance(manifest, dict):
        return []

    subjects = []
    for field, dependencies in manifest.items():
        if field.casefold() not in _JSON_DEPENDENCY_FIELDS:
            continue
        if not isinstance(dependencies, dict):
            continue
        for name, spec in dependencies.items():
            if not isinstance(spec, str) or not _is_dependency_name(name):
                continue
            subjects.append(name)
            if len(subjects) == 80:
                return subjects
    return subjects


def _imported_modules(statement: str, *, truncated: bool) -> list[str]:
    """Only a module specifier may supply a subject, never a local binding."""
    if match := _FROM_IMPORT.match(statement):
        return [match[1]]
    if not statement.startswith("import") or not statement[6:7].isspace():
        return []
    if match := _QUOTED_IMPORT.match(statement[6:].lstrip()):
        return [match["module"]]
    # Consume the entire list before trusting any name. This also rejects
    # incomplete named imports and unsupported aliases rather than guessing
    # that the first binding is a package.
    line, _, following = statement.partition("\n")
    if re.match(r"""\s*from\s*["']""", following) or (truncated and not following.strip()):
        return []
    names = []
    for part in line.split(";"):
        part = part.strip()
        if not part.startswith(("import ", "import\t")):
            break
        modules = []
        for item in part[6:].split(","):
            match = _MODULE_ALIAS.fullmatch(item.strip())
            if not match:
                return names
            modules.append(match[1])
        names.extend(modules)
    return names


def _source_block_dependencies(
    text: str, *, truncated: bool, include_notes: bool = False,
) -> list[str]:
    lines = text.splitlines()
    block = "\n".join(lines[:80])
    truncated = truncated or len(lines) > 80
    starts = []
    masked = list(block)
    for token in _SOURCE_TOKEN.finditer(block):
        # A prefixed literal may use a custom delimiter. Keep earlier
        # declarations, but do not guess where that literal ends.
        if token.lastgroup == "prefixed":
            del masked[token.start():]
            truncated = True
            break
        if token.lastgroup == "comment":
            masked[token.start():token.end()] = " " * len(token[0])
        elif token.lastgroup == "start":
            starts.append(token.end())
    block = "".join(masked)
    subjects: dict[str, None] = {}
    for start in starts:
        statement = block[start:]
        line = statement.partition("\n")[0]
        if "://" in line:
            continue
        if include_notes and not _IMPORT_LINE.match(line):
            candidates = _note_subjects([line], dependency_lookup=True)
        else:
            declaration = _DEPENDENCY_FIELD.match(line)
            names = [declaration[1]] if declaration else _imported_modules(statement, truncated=truncated)
            candidates = [name for name in names if _is_dependency_name(name)]
        for name in candidates:
            subjects[name] = None
            if len(subjects) == 80:
                return list(subjects)
    return list(subjects)


def _file_subjects(text: str, *, dependency_lookup: bool) -> list[str]:
    """Expose a referenced dependency or concept, not an arbitrary file vocabulary."""
    truncated = len(text) > 4_000
    prefix = text[:4_000].lstrip()
    if prefix.startswith("{"):
        if not dependency_lookup:
            return []
        json_subjects = _json_dependency_subjects(text)
        if json_subjects is not None:
            return json_subjects
        # A truncated object with a quoted key is still a manifest candidate.
        # Never scan its description or version strings as ordinary prose.
        text = prefix[1:]
        if text.lstrip().startswith(('"', "'")):
            return []
        return _source_block_dependencies(text, truncated=truncated)
    if dependency_lookup and _IMPORT_LINE.search(prefix):
        return _source_block_dependencies(prefix, truncated=truncated, include_notes=True)
    return _note_subjects(text[:4_000].splitlines()[:80], dependency_lookup=dependency_lookup)


def _note_subjects(lines: list[str], *, dependency_lookup: bool) -> list[str]:
    subjects = []
    for line in lines:
        # Relationship language alone can describe private people. Only a
        # complete public pair in a heading can supply a missing subject.
        if len(line) <= 128 and _RELATION.search(line):
            if public_pair_heading(_fold(_canonical(" ".join(line.split())))):
                subjects.append(line)
            continue
        if not dependency_lookup:
            continue
        dependency = _DEPENDENCY_FIELD.match(line)
        if dependency and _is_dependency_name(dependency[1]):
            subjects.append(dependency[1])
        for match in re.finditer(
            r"\b(?:uses?|using|library|package|framework|dependency)"
            r"[\s:=]+[\"']?([\w@][\w@.+/-]{1,79})(?=$|[\s\"',;:)\]}])", line, re.I,
        ):
            word = match[1].strip(".")
            if re.match(r"uses?\b|using\b", match[0], re.I) and not re.search(r"[.+/@-]", word):
                continue
            if _is_dependency_name(word) and word not in subjects:
                subjects.append(word)
    return subjects


def _source_match(
    subject: str, inherited: set[str], terms: set[str], query: str, *, whole: bool,
) -> bool:
    # A scope is part of the package identity. A match on just "node" or
    # "types" cannot turn @types/node into a different dependency.
    if _SCOPED_DEPENDENCY.fullmatch(subject) and subject.casefold() not in _scoped_packages(query):
        return False
    aliases = _aliases(subject, [query])
    subject = without_leading_date(subject)
    required = _anchors(subject, _terms(subject) - _only_output_terms(subject))
    if whole and required and not required <= terms and (
        _RELATION.search(subject) or not aliases.intersection(terms)
    ):
        return False
    for clause in _clauses(subject):
        present = _terms(clause) | _aliases(clause, [query])
        if inherited <= present and (not whole or terms.intersection(present - _GENERIC)):
            return True
    return False


def _scoped_packages(text: str) -> set[str]:
    return {name.rstrip(".").casefold() for name in _SCOPED_DEPENDENCY.findall(text)}


def rank_auto_queries(
    safe: list[str],
    message: str,
    context: list[str],
    *,
    local_texts: list[str],
    file_reference: bool,
    cutoff: datetime | None,
    file_context: list[str] | None = None,
) -> list[str]:
    """Accept reformulations of a supported subject without replaying private text."""
    if not safe:
        return []
    message = _OPENING_COURTESY.sub("", _REDACTED.sub(" ", message[:50_000]), count=1)
    dates = set()
    if cutoff:
        dates = query_terms(cutoff.strftime("%Y-%m-%d %B %b"))
        dates.update(f"{cutoff.day}{suffix}" for suffix in ("", "st", "nd", "rd", "th"))
    output_only = _only_output_terms(message)
    current = _terms(message) - dates - output_only
    aliases = _aliases(message, safe) - output_only
    anchors = _anchors(message, current)
    subtasks = _subtasks(message, anchors)
    topic = current | aliases
    # A correction can have no subject of its own. A referenced document
    # and user history are independent, never a single word pool.
    previous = subject_context(message, context)
    sources = previous[:1]
    authorized_packages = None
    if file_reference:
        # "Uses" in ordinary prose does not identify a software dependency.
        dependency_lookup = bool(re.search(
            r"\b(?:librar(?:y|ies)|framework|package|dependenc(?:y|ies)|"
            r"requires?|requirements?|SDK|module|import)\b",
            message, re.I,
        ))
        for text in file_context or []:
            sources.extend(_file_subjects(text, dependency_lookup=dependency_lookup))
        if dependency_lookup:
            authorized_packages = _scoped_packages(message)
            for subject in sources:
                authorized_packages.update(_scoped_packages(subject))
    query_words = [_terms(query) - dates for query in safe]
    proposed = set().union(*query_words) - topic
    local: set[str] = set()
    for part in local_texts:
        if local == proposed:
            break
        local.update(
            word for match in _WORD.finditer(part)
            if (word := _fold(match.group())) in proposed
        )
    ranked = []
    for index, query in enumerate(safe):
        if authorized_packages is not None and not _scoped_packages(query) <= authorized_packages:
            continue
        terms = query_words[index]
        if not terms - _GENERIC:
            continue
        if terms & output_only:
            continue
        # A named organization remains required when "web" also appears.
        # Accept "shared hosting plan" for "web hosting plan" while keeping
        # "web standards" distinct from "WebAssembly standards".
        if "web" in current and "web" not in terms and len((current & terms) - _GENERIC) < 2:
            continue
        if anchors and not anchors <= terms and (
            _RELATION.search(message) or not terms.intersection(aliases)
        ) and not _matches_subtask(subtasks, anchors, terms):
            continue
        extra = terms - topic
        inherited = extra & local
        whole = not (topic - _GENERIC)
        # Only proposed terms are inspected. An alias can be absent literally
        # from all private text and still be supported by one user turn.
        if not anchors:
            for source in sources:
                inherited |= extra & (_terms(source) | _aliases(source, [query]))
        if not terms.intersection(topic - _GENERIC) and not inherited:
            continue
        if inherited and (anchors or not any(
            _source_match(source, inherited, terms, query, whole=whole) for source in sources
        )):
            continue
        # A reformulation can add one public qualifier (e.g. an issuing
        # agency). A new name plus a different task is a different subject.
        unknown = extra - inherited
        if unknown and _RELATION.search(message) and any(
            word[0].isupper() and _fold(word) in unknown for word in _WORD.findall(_canonical(query))
        ):
            continue
        if len(unknown) > 1 or (whole and unknown):
            continue
        if not inherited and not terms.intersection(topic):
            continue
        score = len(terms & anchors), len(terms & current), -len(extra)
        ranked.append((score, index, query, frozenset(inherited)))
    resolutions = {entry[3] for entry in ranked if entry[3]}
    if len(resolutions) > 1:
        return []
    return [entry[2] for entry in sorted(ranked, key=lambda row: row[0], reverse=True)]
