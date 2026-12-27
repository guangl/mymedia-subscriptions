"""Read the identity and release fields only. Never execute page scripts."""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

_VOID = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_UNRELATED = frozenset(
    "related related-videos recommendation recommendations recommended suggestions".split()
)
_SCOPES = frozenset(
    "movie-list video-title movie-panel-info first-block info magnet-name "
    "magnet-links magnets-content magnet-table".split()
)
_BUS_ID = re.compile(r"(?:識別碼|识别码|番号|品番|ID)\s*[:：]\s*(.+)", re.I)
_JS_FIELD = re.compile(
    r"""(?:^|[;\s])(?:var|let|const)\s+(gid|uc|img)\s*=\s*['"]?([0-9]+|/pics/cover/[a-zA-Z0-9_.-]+)['"]?\s*(?=;|$)"""
)


@dataclass
class Element:
    tag: str
    scope: frozenset
    card: str = ""
    field_name: str = ""
    href: str = ""
    chunks: list[str] = field(default_factory=list)


class Page(HTMLParser):
    def __init__(self, html: str, *, bus=False):
        super().__init__()
        self.bus = bus
        self.cards = []
        self.card_dates = {}
        self._compact_cards = []
        self.empty = False
        self.has_detail_links = False
        self.ids = set()
        self.magnets = []
        self.params = {}
        self.catalogue = False
        self.stack = [Element("", frozenset())]
        self.feed(html)
        self.close()
        # Legacy search fragments omit the list and video-title wrappers.
        # A complete list always takes precedence over nearby links.
        if not self.catalogue and self._compact_cards:
            self.cards = self._compact_cards
            self.catalogue = True

    def _at_root(self):
        return all(frame.tag in {"", "html", "body", "main"} for frame in self.stack)

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 128:
            raise ValueError("页面层级过多")
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if identifier := attrs.get("id"):
            classes.add(identifier)
        if tag == "tr":
            classes.add("magnet-table")
        parent = self.stack[-1]
        scope = parent.scope | (_SCOPES & classes)
        node = Element(tag, scope, parent.card)
        if (
            parent.field_name == "ignore"
            or tag in {"footer", "template", "noscript"}
            or (tag == "aside" and not classes & {"movie-panel-info", "info"})
            or classes & _UNRELATED
        ):
            node.field_name = "ignore"
        else:
            if tag == "a":
                self._link(node, attrs.get("href") or "", classes)
            if self.bus:
                self._bus_field(node, attrs, classes)
            else:
                self._db_field(node, parent, attrs, classes)
        if tag not in _VOID:
            self.stack.append(node)

    def _link(self, node, href, classes):
        scope = node.scope
        if not self.bus and "movie-list" in scope and "box" in classes:
            self.has_detail_links = True
        if len(href) > 8192:
            return
        if self.bus and "movie-box" in classes:
            node.card = href
        elif not self.bus and href.startswith(("/v/", "https://javdb.com/v/")):
            self.has_detail_links = True
            if ("movie-list" in scope and "box" in classes) or (
                self._at_root() and (not classes or "box" in classes)
            ):
                node.card = href
        if href.lower().startswith("magnet:?") and (
            self.bus
            and "magnet-table" in scope
            or not self.bus
            and scope & {"magnet-name", "magnet-links", "magnets-content"}
        ):
            node.field_name, node.href = "magnet", href

    def _bus_field(self, node, attrs, classes):
        tag, scope = node.tag, node.scope
        if classes & {"movie-box", "waterfall", "alert-warning"}:
            self.catalogue = True
        if tag == "date" and node.card:
            node.field_name = "card"
        if tag == "p" and "info" in scope:
            node.field_name = "bus_number"
        if tag == "script" and not attrs.get("src"):
            node.field_name = "script"

    def _db_field(self, node, parent, attrs, classes):
        tag, scope = node.tag, node.scope
        if classes & {"movie-list", "empty-message"}:
            self.catalogue = True
        if "empty-message" in classes:
            self.empty = True
        # Only an unlabelled strong directly inside the main h2 can carry
        # the legacy ID. Nested titles, recommendations and cast are unrelated.
        if tag == "h2" and "title" in classes and self._at_root():
            node.field_name = "heading"
        elif (
            tag == "strong"
            and parent.field_name == "heading"
            and not attrs.get("class")
        ):
            node.field_name = "number"
        elif tag == "strong" and node.card:
            if "movie-list" in scope and ("video-title" in scope or parent.tag == "a"):
                node.field_name = "card"
            elif parent.tag == "a" and not attrs.get("class"):
                node.field_name = "compact_card"
        if node.card and "meta" in classes and tag in {"div", "span"}:
            node.field_name = "date"
        if {"movie-panel-info", "first-block"} <= scope:
            if identifier := attrs.get("data-clipboard-text"):
                self.ids.add(identifier.strip())
                node.field_name = "clipboard"
            if "value" in classes:
                node.field_name = "number"

    def handle_data(self, data):
        for node in reversed(self.stack):
            if node.field_name:
                if node.field_name not in {"ignore", "heading", "clipboard"}:
                    node.chunks.append(data)
                break

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                node = self.stack[i]
                del self.stack[i:]
                if node.field_name:
                    self._record(node)
                return

    def _record(self, node):
        text = " ".join(" ".join(node.chunks).split())
        if node.field_name == "date" or (self.bus and node.field_name == "card"):
            if day := re.match(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})(?:\s|$)", text):
                if self.card_dates.setdefault(node.card, day[1]) != day[1]:
                    self.card_dates[node.card] = ""
                return
        if node.field_name == "card" and len(self.cards) < 250:
            self.cards.append((text, node.card))
        elif node.field_name == "compact_card" and len(self._compact_cards) < 250:
            self._compact_cards.append((text, node.card))
        elif node.field_name == "number" and text:
            self.ids.add(text)
        elif node.field_name == "bus_number" and (m := _BUS_ID.fullmatch(text)):
            self.ids.add(m[1])
        elif node.field_name == "script":
            self.params.update(_JS_FIELD.findall(text))
        elif node.field_name == "magnet" and len(self.magnets) < 320:
            self.magnets.append((text, node.href))
