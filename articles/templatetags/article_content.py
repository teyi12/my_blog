"""Safe rendering of plain-text article content.

Article bodies are stored as plain text: paragraphs separated by blank
lines, section titles prefixed with ``##``/``###`` and links written
either as Markdown ``[label](/shop/...)`` or as bare URLs.  The detail
template used to print that text with ``linebreaks`` only, so titles
showed literal ``##`` and URLs were not clickable.

This filter escapes everything first, then re-introduces a small,
controlled subset of markup: ``h2``/``h3`` headings, paragraphs,
``<br>`` line breaks, ``<strong>`` for ``**bold**`` and links whose
target is an internal path or an http(s) URL.  Raw HTML in the stored
text therefore stays inert (no XSS), and external links get
``rel="noopener noreferrer"``.
"""

import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
# Markdown link [label](target), bare http(s) URL, bare internal path,
# or **bold**.  Everything else is escaped as plain text.
_INLINE_RE = re.compile(
    r"\[(?P<label>[^\]]+)\]\((?P<md_url>[^)\s]+)\)"
    r"|(?P<bare_url>https?://[^\s<]+|/[A-Za-z0-9][^\s<]*)"
    r"|\*\*(?P<bold>[^*]+)\*\*"
)
_TRAILING_PUNCTUATION = ".,;:!?)»"


def _is_safe_url(url):
    if url.startswith("/") and not url.startswith("//"):
        return True
    return url.startswith(("https://", "http://"))


def _link(url, label):
    if not _is_safe_url(url):
        return escape(label)
    rel = "" if url.startswith("/") else ' rel="noopener noreferrer"'
    return f'<a href="{escape(url)}"{rel}>{escape(label)}</a>'


def _render_inline(text):
    parts = []
    position = 0
    for match in _INLINE_RE.finditer(text):
        parts.append(escape(text[position:match.start()]))
        if match.group("md_url") is not None:
            parts.append(_link(match.group("md_url"), match.group("label")))
        elif match.group("bare_url") is not None:
            url = match.group("bare_url")
            trailing = ""
            while url and url[-1] in _TRAILING_PUNCTUATION:
                trailing = url[-1] + trailing
                url = url[:-1]
            parts.append(_link(url, url) if url else "")
            parts.append(escape(trailing))
        else:
            parts.append(f"<strong>{_render_inline(match.group('bold'))}</strong>")
        position = match.end()
    parts.append(escape(text[position:]))
    return "".join(parts)


@register.filter
def render_article_content(value):
    """Render stored article text as safe HTML (headings, links, paragraphs)."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = []
    paragraph_lines = []

    def flush_paragraph():
        if paragraph_lines:
            rendered = "<br>".join(_render_inline(line) for line in paragraph_lines)
            blocks.append(f"<p>{rendered}</p>")
            paragraph_lines.clear()

    for line in text.split("\n"):
        stripped = line.strip()
        heading = _HEADING_RE.match(stripped)
        if heading:
            flush_paragraph()
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{_render_inline(heading.group(2))}</h{level}>")
        elif stripped:
            paragraph_lines.append(stripped)
        else:
            flush_paragraph()
    flush_paragraph()
    return mark_safe("\n".join(blocks))
