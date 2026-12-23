"""CRM rich text as plain text.

The CRM has its own plain version (description_plain), but it drops the line breaks:
"Feature List" + "Dashboard" becomes "Feature ListDashboard". And showing the HTML itself
would run another system's markup in our pages.
"""

import re
from html.parser import HTMLParser

MAX_LENGTH = 4000  # one task's description is 4 MB of pasted images around 200 characters

_BLOCKS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "blockquote", "pre", "figure"}
_HIDDEN = {"script", "style"}


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN:
            self.hidden += 1
        elif tag in _BLOCKS:
            self.parts.append("\n- " if tag == "li" else "\n")

    def handle_endtag(self, tag):
        if tag in _HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str | None) -> str | None:
    """Readable text, or None when there is none."""
    parser = _Text()
    parser.feed(html or "")
    parser.close()
    # <li><p>text</p></li> puts the text on the line after its dash: join them again.
    text = re.sub(r"\n- \s*", "\n- ", "".join(parser.parts))
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(line for line in lines if line and line != "-")
    if len(text) > MAX_LENGTH:
        text = text[:MAX_LENGTH].rstrip() + " …"
    return text or None
