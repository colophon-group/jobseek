from __future__ import annotations

import re
from uuid import uuid4

from selectolax.lexbor import LexborHTMLParser, LexborNode, SelectolaxError

# Support the anchored literal form of Cascadia's :matchesOwn used by
# native DOM options. Both parsers match the element's direct text only.
_SELECTOR_PART = re.compile(
    r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\\.)|"""
    r":matchesOwn\(\^\\s\*(?P<label>[A-Za-z0-9_-](?:[A-Za-z0-9 _-]{0,78}[A-Za-z0-9_-])?)"
    r"\\s\*\$\)",
    re.IGNORECASE | re.ASCII,
)
_GO_REGEX_SPACE = " \t\n\f\r"


def select_css(tree: LexborHTMLParser, selector: str) -> list[LexborNode]:
    """Select with Lexbor and the bounded native exact-own-text predicate."""
    try:
        return tree.css(selector)
    except SelectolaxError:
        if ":matchesown(" not in selector.lower():
            raise

    markers: dict[str, str] = {}
    prefix = f"data-jobseek-{uuid4().hex}"

    def rewrite(match: re.Match[str]) -> str:
        label = match["label"]
        if label is None:
            return match[0]
        marker = markers.setdefault(label, f"{prefix}-{len(markers)}")
        return f"[{marker}]"

    rewritten = _SELECTOR_PART.sub(rewrite, selector)
    if not markers:
        raise SelectolaxError("Unsupported :matchesOwn selector")
    # Unique temporary attributes preserve CSS combinator semantics and
    # prevent the publisher from injecting a match. Remove them before HTML
    # from any selected container is used by downstream extraction.
    marked: list[tuple[LexborNode, str]] = []
    try:
        for node in tree.css("*"):
            own_text = node.text(deep=False).strip(_GO_REGEX_SPACE)
            if marker := markers.get(own_text):
                node.attrs[marker] = ""
                marked.append((node, marker))
        return tree.css(rewritten)
    finally:
        for node, marker in marked:
            del node.attrs[marker]
