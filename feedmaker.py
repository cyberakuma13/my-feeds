"""Feed maker: turns news sites without a working RSS feed into Atom feeds.

The sites are described in feeds.yaml. For each one this script reads the
site's news list, remembers what it has already seen in state/<id>.json, and
writes a feed to docs/<id>.xml.

    python feedmaker.py                  update every feed
    python feedmaker.py --test           show what each site gives, write nothing
    python feedmaker.py --only ID        do just one site (works with --test too)
    python feedmaker.py --needs-browser  print "yes" if any site needs a browser
"""

import argparse
import html
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "feeds.yaml"
STATE_DIR = ROOT / "state"
DOCS_DIR = ROOT / "docs"
REPORT_FILE = ROOT / "health-report.md"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
SECONDS_BETWEEN_REQUESTS = 1.5   # to the same site
MAX_ARTICLE_PAGES = 25           # per site, per run
MAX_ARTICLE_PAGES_IN_TEST = 3
MAX_PAGE_FAILURES = 3            # then publish the article without its page details
FEED_SIZE = 50
SUMMARY_LENGTH = 300
REMEMBER_AT_MOST = 2000          # articles kept in each state file

ATOM = "http://www.w3.org/2005/Atom"
MEDIA = "http://search.yahoo.com/mrss/"
ET.register_namespace("", ATOM)
ET.register_namespace("media", MEDIA)


# ---------------------------------------------------------------- fetching


class Fetcher:
    """Downloads pages politely: a pause between requests, and a few retries."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": USER_AGENT, "Accept-Language": "en-GB,en;q=0.9"}
        )
        self.last_request = {}
        self._playwright = None
        self._browser = None

    def _wait_turn(self, url):
        host = urlsplit(url).netloc
        wait = self.last_request.get(host, 0) + SECONDS_BETWEEN_REQUESTS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last_request[host] = time.monotonic()

    def request(self, method, url, **kwargs):
        for attempt in range(3):
            self._wait_turn(url)
            try:
                response = self.session.request(method, url, timeout=30, **kwargs)
                if response.status_code == 429 or response.status_code >= 500:
                    response.raise_for_status()
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(5 * (attempt + 1))
                continue
            response.raise_for_status()
            return response

    def html(self, url, browser=False):
        if browser:
            return self._html_with_browser(url)
        response = self.request("GET", url)
        if "charset" not in response.headers.get("content-type", "").lower():
            response.encoding = "utf-8"
        return response.text

    def _html_with_browser(self, url):
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch()
        self._wait_turn(url)
        page = self._browser.new_page(user_agent=USER_AGENT)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass  # some pages never go quiet; use what has loaded
            return page.content()
        finally:
            page.close()

    def close(self):
        if self._browser is not None:
            self._browser.close()
            self._playwright.stop()


# ---------------------------------------------------------------- small helpers


def clean_text(value, limit=None):
    """Plain text on one line, without HTML tags or characters XML forbids."""
    if not value:
        return ""
    text = str(value)
    if "<" in text or "&" in text:
        text = BeautifulSoup(text, "html.parser").get_text(" ")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]", "", text)
    text = " ".join(text.split())
    text = re.sub(r" ([.,;:!?])(?=\s|$)", r"\1", text)  # left behind by removed tags
    if limit and len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"
    return text


def normal_url(url):
    """The address without ?query or #fragment, so one article has one address."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def dig(data, path):
    """Follow a dotted path such as "topics.0.title". None if it isn't there."""
    for step in str(path).split("."):
        if isinstance(data, list) and step.isdigit() and int(step) < len(data):
            data = data[int(step)]
        elif isinstance(data, dict):
            data = data.get(step)
        else:
            return None
    return data


def to_iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def publish_time(raw, now, position):
    """When an article came out, in UTC.

    With an exact time, that time. With only a date: the moment we first saw it
    if that is the same day, otherwise noon UTC that day. One second is taken
    off per place in the list so that the site's own order is kept.
    """
    if not raw:
        return now - timedelta(seconds=position)
    try:
        parsed = dateparser.parse(str(raw))
    except (ValueError, OverflowError):
        print(f"    note: could not understand the date {raw!r}; using the time seen")
        return now - timedelta(seconds=position)
    if re.search(r"\d{1,2}:\d{2}", str(raw)):
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return min(parsed.astimezone(timezone.utc), now)
    if parsed.date() >= now.date():
        return now - timedelta(seconds=position)
    noon = datetime(parsed.year, parsed.month, parsed.day, 12, tzinfo=timezone.utc)
    return noon - timedelta(seconds=position)


# ---------------------------------------------------------------- reading a site


def read_json_api(method, source, fetcher):
    """A site whose own pages load their news from a JSON address."""
    verb = method.get("verb", "GET").upper()
    kwargs = {"json": method["body"]} if "body" in method else {}
    data = fetcher.request(verb, method["url"], **kwargs).json()
    rows = dig(data, method["items"])
    if not isinstance(rows, list):
        raise ValueError(f"the reply has no list called {method['items']!r}")

    fields = method["fields"]
    items = []
    for row in rows:
        link = dig(row, fields["link"])
        title = clean_text(dig(row, fields["title"]))
        if not link or not title:
            continue
        image = dig(row, fields["image"]) if "image" in fields else None
        if image:
            image = method.get("image_prefix", "") + image + method.get("image_suffix", "")
        items.append(
            {
                "url": normal_url(method.get("link_prefix", "") + link + method.get("link_suffix", "")),
                "title": title,
                "summary": clean_text(dig(row, fields.get("summary", "")), SUMMARY_LENGTH),
                "image": image or "",
                "category": clean_text(dig(row, fields.get("category", ""))),
                "date": dig(row, fields["date"]) if "date" in fields else None,
            }
        )
    return items


def read_page_links(method, source, fetcher):
    """A site where articles are found by the shape of their web address.

    Class names change whenever a site is restyled, so they are never used.
    """
    pattern = re.compile(method["link_pattern"])
    items = []
    for page_url in method["urls"]:
        soup = BeautifulSoup(fetcher.html(page_url, source.get("browser", False)), "html.parser")
        host = urlsplit(page_url).netloc

        def article_url(tag):
            absolute = urljoin(page_url, tag.get("href", "").strip())
            parts = urlsplit(absolute)
            if parts.netloc == host and pattern.search(parts.path):
                return normal_url(absolute)
            return None

        for link in soup.find_all("a", href=True):
            url = article_url(link)
            if not url:
                continue
            # The article's card is the largest box around the link that
            # doesn't also contain a link to a different article.
            card = link
            while card.parent is not None and card.parent.name not in ("body", "html", "[document]"):
                if {article_url(a) for a in card.parent.find_all("a", href=True)} - {None, url}:
                    break
                card = card.parent
            item = read_card(card, link, url, method, page_url)
            if item["title"] and (item["date"] or not method.get("require_date")):
                items.append(item)
    return items


def read_card(card, link, url, method, page_url):
    heading = card.find(["h1", "h2", "h3", "h4"])
    title = (
        clean_text(heading.get_text(" ") if heading else "")
        or clean_text(link.get("title"))
        or clean_text(link.get_text(" "))
    )
    summary = ""
    for paragraph in card.find_all("p"):
        text = clean_text(paragraph.get_text(" "), SUMMARY_LENGTH)
        if text and text != title:
            summary = text
            break
    when = card.find("time")
    date = (when.get("datetime") or when.get_text(" ", strip=True)) if when else None

    image = ""
    picture = card.find("img") if method.get("card_image", True) else None
    if picture:
        choices = [c.strip().split() for c in re.split(r",\s+", picture.get("srcset", "")) if c.strip()]
        sized = [
            (int(c[1][:-1]), c[0])
            for c in choices
            if len(c) == 2 and re.fullmatch(r"\d+w", c[1])
        ]
        # a medium size is plenty for a thumbnail
        wide_enough = sorted(s for s in sized if s[0] >= 900)
        address = wide_enough[0][1] if wide_enough else picture.get("src", "")
        if address and not address.startswith("data:"):
            image = urljoin(page_url, address)

    category = ""
    if method.get("category_pattern"):
        match = re.search(method["category_pattern"], urlsplit(url).path)
        if match:
            slug = match.group(1)
            names = method.get("category_names", {})
            category = names.get(slug, slug.replace("-", " ").title())

    return {
        "url": url,
        "title": title,
        "summary": summary,
        "image": image,
        "category": category,
        "date": date,
    }


METHODS = {"json_api": read_json_api, "page_links": read_page_links}


def merge_repeats(items):
    """A page may show the same article several times: keep one, with every detail."""
    merged = {}
    for item in items:
        known = merged.setdefault(item["url"], dict(item))
        for key, value in item.items():
            if value and not known.get(key):
                known[key] = value
    return list(merged.values())


def read_source(source, fetcher):
    """Try each method in turn until one finds articles."""
    errors = []
    for number, method in enumerate(source["methods"], start=1):
        label = f"method {number} ({method['type']})"
        try:
            items = merge_repeats(METHODS[method["type"]](method, source, fetcher))
        except Exception as error:
            errors.append(f"{label} failed: {type(error).__name__}: {error}")
            print(f"    {errors[-1]}")
            continue
        if items:
            if number > 1:
                print(f"    using the backup, {label}")
            return items, label, errors
        errors.append(f"{label} found 0 articles")
        print(f"    {errors[-1]}")
    return [], None, errors


def read_article_page(url, source, fetcher):
    """Details that only the article's own page has: exact time, image, summary."""
    settings = source["article_page"]
    page = fetcher.html(url, source.get("browser", False))
    soup = BeautifulSoup(page, "html.parser")

    def meta(name):
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        return (tag.get("content") or "").strip() if tag else ""

    date = meta("article:published_time")
    if settings.get("date_regex"):
        match = re.search(settings["date_regex"], page)
        if match:
            date = match.group(1)
    image = meta("og:image")
    return {
        "date": date or None,
        "image": urljoin(url, image) if image else "",
        "summary": clean_text(meta("og:description"), SUMMARY_LENGTH),
    }


# ---------------------------------------------------------------- remembering


def load_state(source_id):
    path = STATE_DIR / f"{source_id}.json"
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
    else:
        state = {}
    state.setdefault("items", {})
    state.setdefault("page_failures", {})
    return state


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def save_state(source_id, state, listed):
    items = state["items"]
    if len(items) > REMEMBER_AT_MOST:
        newest = sorted(items, key=lambda u: items[u]["first_seen"], reverse=True)
        keep = set(newest[:REMEMBER_AT_MOST]) | listed
        state["items"] = {u: v for u, v in items.items() if u in keep}
    state["page_failures"] = {u: n for u, n in state["page_failures"].items() if u in listed}
    # Not sorted: the saved order decides between articles with the same time.
    write_text(
        STATE_DIR / f"{source_id}.json",
        json.dumps(state, indent=1, ensure_ascii=False) + "\n",
    )


def is_reused(item, known, source):
    """Has the site put a different article at an address we already know?

    Only for sites with "reused_addresses: true". A headline this address had
    before doesn't count, so an out-of-date copy of the page causes no repeats.
    """
    return (
        source.get("reused_addresses", False)
        and item["title"] != known["title"]
        and item["title"] not in known.get("past_titles", [])
    )


def remember(items, source, state, fetcher, now, page_limit):
    """Add new articles to the state. Returns the addresses added."""
    added = []
    pages_read = 0
    for position, item in enumerate(items):
        url = item["url"]
        known = state["items"].get(url)
        reused = bool(known) and is_reused(item, known, source)
        if known and not reused:
            # Never touch the dates. Only fill in details that were missing.
            for key in ("summary", "image", "category"):
                if item[key] and not known.get(key):
                    known[key] = item[key]
            continue

        if source.get("article_page"):
            if pages_read >= page_limit:
                continue  # picked up on the next run
            pages_read += 1
            try:
                details = read_article_page(url, source, fetcher)
            except Exception as error:
                failures = state["page_failures"].get(url, 0) + 1
                state["page_failures"][url] = failures
                print(f"    could not open {url} (try {failures}): {error}")
                if failures < MAX_PAGE_FAILURES:
                    continue
                details = {}
            if details and not details["date"]:
                print(f"    note: no publish time on {url}; using the time seen")
            item = {**item, **{k: v for k, v in details.items() if v and (k != "summary" or not item["summary"])}}
            state["page_failures"].pop(url, None)

        published = publish_time(item["date"], now, position)
        extra = {}
        if reused:
            print(f"    new article at a reused address: {item['title']}")
            # The site may keep the old article's time; then use the time seen.
            if to_iso(published) <= known["published"]:
                published = publish_time(None, now, position)
            extra = {
                # Feed readers skip an id they already know, so it needs its own.
                "id": f"{url}#{to_iso(now)}",
                "past_titles": known.get("past_titles", []) + [known["title"]],
            }
            del state["items"][url]  # so that it is saved in a new article's place

        state["items"][url] = {
            "title": item["title"],
            "summary": item["summary"],
            "image": item["image"],
            "category": item["category"],
            "published": to_iso(published),
            "first_seen": to_iso(now),
            **extra,
        }
        added.append(url)
    return added


def newest_first(state):
    return sorted(
        state["items"].items(),
        key=lambda pair: (pair[1]["published"], pair[1]["first_seen"]),
        reverse=True,
    )


# ---------------------------------------------------------------- writing feeds


def build_atom(source, entries, base_url):
    def add(parent, name, text=None, **attributes):
        element = ET.SubElement(parent, f"{{{ATOM}}}{name}", attributes)
        element.text = text
        return element

    feed_url = f"{base_url}{source['id']}.xml"
    feed = ET.Element(f"{{{ATOM}}}feed")
    add(feed, "title", source["title"])
    add(feed, "id", feed_url)
    add(feed, "link", rel="self", type="application/atom+xml", href=feed_url)
    add(feed, "link", rel="alternate", type="text/html", href=source["homepage"])
    # Based on the articles, not the clock, so the file only changes with the news.
    add(feed, "updated", max((e["published"] for _, e in entries), default="1970-01-01T00:00:00Z"))
    add(add(feed, "author"), "name", source["title"])

    for url, article in entries:
        entry = add(feed, "entry")
        add(entry, "title", article["title"])
        add(entry, "id", article.get("id", url))
        add(entry, "link", rel="alternate", type="text/html", href=url)
        add(entry, "published", article["published"])
        add(entry, "updated", article["published"])
        if article.get("category"):
            add(entry, "category", term=article["category"])
        body = ""
        if article.get("image"):
            body += f'<p><img src="{html.escape(article["image"])}" alt=""></p>'
        if article.get("summary"):
            body += f"<p>{html.escape(article['summary'])}</p>"
        add(entry, "summary", body or html.escape(article["title"]), type="html")
        if article.get("image"):
            ET.SubElement(entry, f"{{{MEDIA}}}thumbnail", url=article["image"])

    ET.indent(feed)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(feed, encoding="unicode") + "\n"


def build_index(sources, base_url):
    rows = []
    for source in sources:
        if not (DOCS_DIR / f"{source['id']}.xml").exists():
            continue
        url = f"{base_url}{source['id']}.xml"
        rows.append(
            f"<li><h2>{html.escape(source['title'])}</h2>"
            f'<p><a href="{html.escape(url)}">{html.escape(url)}</a></p>'
            f'<p>Made from <a href="{html.escape(source["homepage"])}">'
            f"{html.escape(source['homepage'])}</a></p></li>"
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My feeds</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 17px/1.5 system-ui, sans-serif; max-width: 42rem; margin: 0 auto; padding: 2rem 1rem; }}
ul {{ list-style: none; padding: 0; }}
li {{ border-top: 1px solid #8886; padding: 1rem 0; }}
h2 {{ font-size: 1.15rem; margin: 0; }}
p {{ margin: .3rem 0; overflow-wrap: anywhere; }}
</style>
</head>
<body>
<h1>My feeds</h1>
<p>Copy a feed address below and paste it into Feedly.</p>
<ul>
{chr(10).join(rows)}
</ul>
</body>
</html>
"""


def build_report(problems):
    lines = ["These sites need attention:", ""]
    for source, errors in problems:
        lines.append(f"### {source['title']} (`{source['id']}`)")
        lines += [f"- {error}" for error in errors]
        lines += [f"- Site: {source['homepage']}", ""]
    lines.append(
        "The feeds keep the articles they already had, but nothing new is added "
        "for the sites above until this is fixed. Usually the site has changed "
        "its layout, and its block in `feeds.yaml` needs an update."
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- running


def show(items, label, state):
    print(f"    found {len(items)} articles with {label}")
    for item in items:
        known = state["items"].get(item["url"])
        when = known["published"] if known else (item["date"] or "time not on the list page")
        print(f"    - {item['title']}")
        print(f"        {when} | {item['category'] or 'no category'} | {item['url']}")
        details = known or item
        if details.get("summary"):
            print(f"        {details['summary'][:110]}")
        if details.get("image"):
            print(f"        image: {details['image'][:110]}")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")

    options = argparse.ArgumentParser(description="Make feeds from news sites.")
    options.add_argument("--test", action="store_true", help="show results, write nothing")
    options.add_argument("--only", metavar="ID", help="only this site")
    options.add_argument("--needs-browser", action="store_true", help="print yes or no")
    args = options.parse_args()

    config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    base_url = config["base_url"].rstrip("/") + "/"
    every_source = config["feeds"]

    if args.needs_browser:
        print("yes" if any(s.get("browser") for s in every_source) else "no")
        return 0

    sources = [s for s in every_source if not args.only or s["id"] == args.only]
    if not sources:
        print(f"There is no site called {args.only!r} in feeds.yaml.")
        return 1

    now = datetime.now(timezone.utc).replace(microsecond=0)
    fetcher = Fetcher()
    problems = []
    try:
        for source in sources:
            print(f"\n{source['title']} ({source['id']})")
            try:
                items, label, errors = read_source(source, fetcher)
                if not items:
                    problems.append((source, errors))
                    continue
                state = {"items": {}, "page_failures": {}} if args.test else load_state(source["id"])
                limit = MAX_ARTICLE_PAGES_IN_TEST if args.test else MAX_ARTICLE_PAGES
                added = remember(items, source, state, fetcher, now, limit)
                if args.test:
                    show(items, label, state)
                    if source.get("article_page"):
                        print(f"    (a test opens only the first {limit} article pages for exact times and images)")
                    continue
                save_state(source["id"], state, {item["url"] for item in items})
                entries = newest_first(state)[:FEED_SIZE]
                write_text(DOCS_DIR / f"{source['id']}.xml", build_atom(source, entries, base_url))
                print(f"    {len(items)} listed, {len(added)} new, {len(entries)} in the feed")
            except Exception as error:
                problems.append((source, [f"{type(error).__name__}: {error}"]))
                print(f"    failed: {type(error).__name__}: {error}")
    finally:
        fetcher.close()

    if not args.test:
        write_text(DOCS_DIR / "index.html", build_index(every_source, base_url))
        write_text(DOCS_DIR / ".nojekyll", "")

    if problems:
        print("\nPROBLEMS: " + ", ".join(source["id"] for source, _ in problems))
        if not args.test:
            write_text(REPORT_FILE, build_report(problems))
        return 1
    if not args.test:
        REPORT_FILE.unlink(missing_ok=True)
    print("\nAll sites are working.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
