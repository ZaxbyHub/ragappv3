"""Separate what to produce from whether current public information is needed."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

from .answer_text import MarkdownBlocks, without_inline_code

Goal = Literal["answer", "talk", "create", "rewrite", "review"]

# Cheap, high-confidence shortcuts only. The local planner handles ambiguous
# work in any language. These rules never authorize a public request.
_PERSONAL = re.compile(
    r"\b(?:just (?:need|want) to (?:talk|vent|share)|(?:can|could) (?:i|we) (?:talk|vent)|"
    r"(?:had|having|been) (?:such |a |an |really ){0,3}(?:rough|bad|hard|long|stressful|great|good) day|"
    r"i(?:['’]m| am| feel| felt) (?:feeling |so |really )?(?:sad|lonely|overwhelmed|anxious|"
    r"happy|frustrated|exhausted|stressed|upset|nervous|excited|tired)|"
    r"help me (?:get|make it) through (?:the day|today|tonight))\b"
)
_REQUEST = (
    r"(?:^|\b(?:and|then) |[.!?]\s+)"
    r"(?:(?:now|next|also|please|then|ok(?:ay)?|(?:can|could|would|will) you|"
    r"i(?:'d|’d| would) like (?:you )?to|i want (?:you )?to|help me)[, ]+){0,4}"
)
_CREATE = re.compile(
    _REQUEST + r"(?:write|build|implement|draft|compose|generate|design|create|"
    r"make(?! it through (?:the day|today|tonight)\b)|develop|"
    r"brainstorm|invent|sketch|put together|come up with)\b"
)
_CHANGE = re.compile(
    _REQUEST + r"(?:rewrite|rephrase|translate|proofread|shorten|polish|paraphrase|refactor|"
    r"repeat|reproduce|copy|transcribe|quote|echo|"
    r"revise|edit|rename|fix|format|adapt|convert|port|turn (?:this|it|that) into|"
    r"make (?:this|it|that)\b.{0,70}\b(?:warmer|friendlier|shorter|clearer|formal|concise))\b"
)
_REVIEW = re.compile(
    _REQUEST + r"(?:(?:do|perform) (?:a )?)?"
    r"(?:qa|quality assurance|debug|test|review|inspect|run|execute|lint|compile)\b"
)
_PUBLIC_CONTEXT = re.compile(
    r"\b(?:latest|recent(?:ly)?|current(?:ly)?|up[- ]to[- ]date|today['’]s|as of|"
    r"breaking|news|live (?:data|prices?|scores?)|weather|prices?|"
    r"new (?:version|release)|documentation|release notes|official docs?|"
    r"online|web search|sources?|citations?|research|look up|verify online|"
    r"what|when|where|which|who|why|how (?:do|can|much|many|is|are)|"
    r"find out|tell me about|explain|compare|recommend|fact[- ]?check)\b"
)
_CODE_PRODUCT = re.compile(
    r"\b(?:code|scripts?|program|function|game|app|algorithm|snippet|implementation|test suite)\b"
)
_WRITING = re.compile(r"\b(?:poem|story|haiku|joke|dialogue|email|letter|invitation|memo|short scene)\b")
_FILE_REFERENCE = re.compile(r"(?<![\w.-])[\w-]{1,120}\.[\w+-]{1,20}\b")
_FOLLOW_UP = re.compile(
    r"\b(?:this|that|it|these|those|earlier|above|previous|prior|same|again|another|"
    r"continue|based on|from (?:our|the)|as (?:discussed|before)|follow[ -]?up)\b"
)


def _new_assignment(text: str, last_user: str, literal: bool) -> bool:
    """Avoid carrying an unrelated public lookup into a self-contained creation request.

    Preserve implicit follow-ups, named shared subjects, and earlier program text.
    A local planner can make the more nuanced choice for ambiguous requests.
    """
    if (not last_user or literal or _FOLLOW_UP.search(text) or not _PUBLIC_CONTEXT.search(last_user)
            or not re.search(r"\b(?:a|an|new)\s+\w+", text)):
        return False

    def topics(value: str) -> set[str]:
        words = re.findall(r"\w{4,}", _PUBLIC_CONTEXT.sub(" ", value))
        return set(words) - {"please", "using", "with", "would", "could", "from", "into", "about"}

    return not topics(text).intersection(topics(last_user))


@dataclass(frozen=True, slots=True)
class TurnIntent:
    goal: Goal = "answer"
    direct: bool = False
    new_subject: bool = False
    code_review: bool = False

    @property
    def work_product(self) -> bool:
        return self.goal in {"create", "rewrite", "review"}

    def refined(self, plan: dict[str, Any]) -> TurnIntent:
        """Use the model's output choice independently of its search decision."""
        goal = plan.get("goal")
        # A negative search decision cannot erase the deliverable the user asked
        # for. An unrecognized value cannot relax the factual answer contract.
        if goal not in ("talk", "create", "rewrite", "review", "answer"):
            return self
        if self.work_product and goal in ("answer", "talk"):
            return self
        return TurnIntent(goal, self.direct, self.new_subject or plan.get("context") == "new", self.code_review)


def request_prose(message: str, *, keep_terms: bool = False) -> str:
    """Keep pasted program text out of the routing decision and search plan."""
    if "```" not in message and "~~~" not in message:
        return without_inline_code(message, keep_terms=keep_terms)
    return "".join(
        without_inline_code(part.text, keep_terms=keep_terms)
        if part.kind == "prose" else "[code omitted]\n"
        for part in MarkdownBlocks(require_closed=True).feed(message, final=True)
    )


def turn_intent(message: str, history: list[dict[str, Any]]) -> TurnIntent:
    message = request_prose(message)
    text = " ".join(unicodedata.normalize("NFKC", message).casefold().split())
    last_user = next((
        str(item.get("content", ""))[:2_000].casefold()
        for item in reversed(history) if item.get("role") == "user"
    ), "")
    literal = any(
        "```" in str(item.get("content", "")) or "~~~" in str(item.get("content", ""))
        for item in history[-4:]
    )
    make = _CREATE.search(text)
    change = _CHANGE.search(text)
    review = _REVIEW.search(text)
    consult = bool(_PUBLIC_CONTEXT.search(text))
    writing = bool(_WRITING.search(text))
    programming = bool(_CODE_PRODUCT.search(text))
    if review and (not make or review.start() < make.start()):
        code_review = programming or (not writing and (
            literal or bool(re.search(r"\b(?:qa|debug|compile|lint)\b", text))
        ))
        if code_review or writing:
            return TurnIntent("review", direct=not consult, code_review=code_review)
    if change and not (make and make.start() < change.start()):
        return TurnIntent("rewrite", direct=not consult)
    if make:
        # A request like "draft an email" can depend on the preceding
        # exchange even when it contains no explicit pronoun.
        return TurnIntent(
            "create", direct=(writing or programming) and not consult,
            new_subject=programming and _new_assignment(text, last_user, literal),
        )
    if re.search(r"\b(?:give me|suggest)\b.{0,60}\b(?:funny|creative|original|silly)\b", text) or (
        re.search(r"\btell me (?:a|an)\b", text) and writing
    ):
        return TurnIntent("create", direct=not consult)
    if (_PERSONAL.search(text) or re.fullmatch(r"(?:thanks?|thank you|how are you)[.!? ]*", text)
            or (_PERSONAL.search(last_user) and len(text) <= 320 and "?" not in text)):
        return TurnIntent("talk", direct=not consult)
    return TurnIntent()


def relevant_history(
    history: list[dict[str, Any]], intent: TurnIntent, *, limit: int, message: str = "",
    char_limit: int | None = None,
) -> list[dict[str, Any]]:
    if intent.new_subject:
        return []
    recent = history[-limit:]
    if not intent.work_product or limit < 2:
        return recent
    if len(history) <= limit and (char_limit is None or sum(
        len(str(item.get("content", ""))) for item in recent
    ) <= char_limit):
        return recent

    # Look up a named document or program only in this thread. Don't resurrect
    # an arbitrary old code sample when the user asks for an unrelated draft.
    prose = request_prose(message, keep_terms=True).casefold()
    names = set(_FILE_REFERENCE.findall(prose))
    if not names and not (_CODE_PRODUCT.search(prose) or re.search(r"\bfile\b", prose)
                          or intent.code_review):
        return recent
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        content = str(item.get("content", ""))
        if names:
            if not names.intersection(_FILE_REFERENCE.findall(content.casefold())):
                continue
        elif "```" not in content and "~~~" not in content:
            continue
        # Keep the instruction and response together, even if the file name
        # appeared only in the instruction. Reserve space before taking the
        # most recent corrections so a long detour can't displace the work.
        start = index
        if item.get("role") == "assistant" and index and history[index - 1].get("role") == "user":
            start -= 1
        stop = start + 1
        if stop < len(history) and history[stop].get("role") == "assistant":
            stop += 1
        chosen = set(range(start, stop))
        used = sum(len(str(history[i].get("content", ""))) for i in chosen)
        for i in range(len(history) - 1, -1, -1):
            if i in chosen:
                continue
            size = len(str(history[i].get("content", "")))
            if len(chosen) == limit or (char_limit is not None and used + size > char_limit):
                break
            chosen.add(i)
            used += size
        return [history[i] for i in sorted(chosen)]
    return recent
