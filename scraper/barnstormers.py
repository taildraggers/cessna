"""Scraper for classic Cessna taildragger listings on barnstormers.com.

Pulls directly from seven model-specific Barnstormers category pages (each one
a dedicated Cessna model page, not a broad manufacturer hub). Testing found a
small amount of off-brand contamination even on these dedicated pages (a
Bellanca Decathlon, a Piper Vagabond, a Helio Courier, a car trade ad mixed
in among the genuine Cessna listings/parts), so titles naming a different
manufacturer are dropped.

On top of that, only whole-aircraft-for-sale listings are published: each
ad's title must match one of the six target model numbers
(120/140/170/180/185/195) or a Bird Dog name (L-19/O-1/OE-1/305/"Bird Dog"),
and titles that look like parts/
accessories/services/raffles are dropped. Surviving titles are rewritten to
a canonical "YEAR Cessna MODEL" form so every listing follows the same
format.
"""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urljoin, urlparse

from bs4 import BeautifulSoup

from .common import (
    Listing,
    extract_date,
    extract_location,
    extract_price,
    fetch,
    format_aircraft_title,
)

SITE_NAME = "Barnstormers.com"
BASE = "https://www.barnstormers.com"
MAKE = "Cessna"

# Model-specific category pages.
CATEGORY_URLS = [
    f"{BASE}/category-17372-Cessna--C-120-Taildragger.html",
    f"{BASE}/category-17373-Cessna--C-140-Taildragger.html",
    f"{BASE}/category-17384-Cessna--C-170-Taildragger.html",
    f"{BASE}/category-17396-Cessna--C-180-Skywagon.html",
    f"{BASE}/category-17400-Cessna--C-185.html",
    f"{BASE}/category-17404-Cessna--C-195.html",
    f"{BASE}/category-17459-Cessna--L-19-305A-Bird-Dog.html",
]

MAX_PAGES = 10
LISTING_LINK_RE = re.compile(r"^/classified-(\d+)-(.+)\.html$")
GENERIC_SITE_TITLE_SNIPPET = "barnstormers.com find aircraft"

# Other manufacturers/off-topic items observed leaking into these Cessna
# category pages. A title naming one of these is dropped even though
# everything else found in these categories is published unfiltered.
OFF_BRAND_PHRASES = [
    "bellanca", "piper", "helio", "chevelle", "chevy", "aeronca", "luscombe",
    "stinson", "taylorcraft", "beechcraft", "beech", "waco", "champion",
    "citabria", "decathlon", "husky", "cubcrafters", "cub crafters",
    "carbon cub", "maule", "mooney", "cirrus", "grumman", "swift",
    "ercoupe", "pitts", "christen", "fairchild",
]


def _normalize(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[-_]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _is_off_brand(title: str) -> bool:
    normalized = " " + _normalize(title) + " "
    return any((" " + phrase + " ") in normalized for phrase in OFF_BRAND_PHRASES)


_MODEL_NUMBER_RE = re.compile(r"\bc?(120|140|170|180|185|195)([a-z])?\b", re.IGNORECASE)
_SKYWAGON_RE = re.compile(r"skywagon", re.IGNORECASE)


# The Cessna 305 / L-19 / O-1 / OE-1 are all the same airplane, the Bird Dog.
# Separators are optional spaces or hyphens because titles usually come from a
# URL slug, where "L-19E" has already become "L 19E". Ordered from most to
# least specific: the first one found is the designation published.
_BIRD_DOG_DESIGNATIONS = [
    # The OE lookahead covers run-together titles like "L19OE-1".
    ("L-19", re.compile(r"\bL[\s-]*19(?:([a-z])?\b|(?=OE))", re.IGNORECASE)),
    ("OE-1", re.compile(r"\bOE[\s-]*1([a-z])?\b", re.IGNORECASE)),
    ("O-1", re.compile(r"\bO[\s-]*1([a-z])?\b", re.IGNORECASE)),
    # A bare 305 can also be an hours or horsepower figure ("305 SMOH").
    ("305", re.compile(
        r"\bc?305([a-z])?\b(?!\s*(?:hp|hrs?|hours?|tt|ttaf|ttsn|smoh|stoh|sfoh|snew|since)\b)",
        re.IGNORECASE,
    )),
]
_BIRD_DOG_NAME_RE = re.compile(r"\bbird[\s-]*dogs?\b", re.IGNORECASE)


def _extract_bird_dog(title: str) -> tuple[int, str] | None:
    """Return (position of the first Bird Dog mention, canonical model)."""
    name_match = _BIRD_DOG_NAME_RE.search(title)
    positions = [name_match.start()] if name_match else []
    model = None
    for designation, pattern in _BIRD_DOG_DESIGNATIONS:
        match = pattern.search(title)
        if match:
            positions.append(match.start())
            model = model or f"{designation}{(match.group(1) or '').upper()} Bird Dog"
    if not positions:
        return None
    return min(positions), model or "Bird Dog"


def _extract_model(title: str) -> tuple[str, str] | None:
    match = _MODEL_NUMBER_RE.search(title)
    bird_dog = _extract_bird_dog(title)
    # If a title mentions both, whichever comes first is the airplane for sale.
    if bird_dog and (not match or bird_dog[0] < match.start()):
        return MAKE, bird_dog[1]
    if not match:
        return None
    model = match.group(1) + (match.group(2) or "").upper()
    if _SKYWAGON_RE.search(title):
        model += " Skywagon"
    return MAKE, model


def _title_from_url(url: str) -> str:
    """Listing pages share a generic <title>/<h1>, but the URL slug is the ad's own title."""
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    match = LISTING_LINK_RE.match("/" + slug)
    if not match:
        return unquote(slug)
    return unquote(match.group(2)).replace("-", " ").strip()


def _find_listing_links(html: str) -> set[str]:
    soup = BeautifulSoup(html, "lxml")
    links = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].split("?")[0]
        if LISTING_LINK_RE.match(href):
            links.add(urljoin(BASE, href))
    return links


def _page_url(category_url: str, page: int) -> str:
    """Build a category page's URL directly.

    Barnstormers' category pager renders as page-number buttons with no
    "Next" text or rel="next" attribute for a link-following heuristic to
    find (confirmed on the companion Van's RV, Stearman, Waco, Pitts,
    Taylorcraft, Swift, and Beech repos, where that approach silently
    stopped after page 1) - so each page's URL is built from the known
    ?seocategory=<url-encoded-path>&page=<n> pattern instead.
    """
    if page <= 1:
        return category_url
    path = urlparse(category_url).path
    return f"{category_url}?seocategory={quote(path, safe='')}&page={page}"


def _debug_dump_hrefs(html: str, limit: int = 25) -> None:
    soup = BeautifulSoup(html, "lxml")
    hrefs = [a["href"] for a in soup.find_all("a", href=True)]
    interesting = [h for h in hrefs if "classified" in h.lower() or "cessna" in h.lower()]
    sample = interesting[:limit] or hrefs[:limit]
    print(f"  [debug] {len(hrefs)} total <a href> on page; sample: {sample}")


def _parse_detail_page(url: str, html: str) -> Listing | None:
    soup = BeautifulSoup(html, "lxml")

    title_tag = soup.find("h1") or soup.find("title")
    title = title_tag.get_text(strip=True) if title_tag else None
    if title:
        title = re.sub(r"\s*[\|\-]\s*Barnstormers.*$", "", title, flags=re.IGNORECASE).strip()
    if not title or GENERIC_SITE_TITLE_SNIPPET in title.lower():
        title = _title_from_url(url)
    if not title:
        return None

    if _is_off_brand(title):
        return None

    text = soup.get_text(" ", strip=True)

    formatted_title = format_aircraft_title(title, text, _extract_model)
    if not formatted_title:
        return None
    title = formatted_title

    price = extract_price(text)
    location = extract_location(text)
    date_posted = extract_date(text)

    return Listing(
        title=title,
        price=price,
        location=location,
        date_posted=date_posted,
        site=SITE_NAME,
        url=url,
    )


def scrape() -> list[Listing]:
    print(f"[{SITE_NAME}] starting scrape")
    all_links: set[str] = set()

    for category_url in CATEGORY_URLS:
        seen_this_category: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            url = _page_url(category_url, page)
            html = fetch(url)
            if not html:
                break
            links = _find_listing_links(html)
            new_links = links - seen_this_category
            print(f"  [{category_url}] page {page}: {len(links)} links ({len(new_links)} new)")
            if page == 1 and not links:
                _debug_dump_hrefs(html)
            seen_this_category |= links
            if not new_links:
                break
        print(f"  [{category_url}] {len(seen_this_category)} listings total")
        all_links |= seen_this_category

    print(f"[{SITE_NAME}] {len(all_links)} unique listing URLs found across categories")

    candidate_links = {url for url in all_links if not _is_off_brand(_title_from_url(url))}
    dropped_prefetch = len(all_links) - len(candidate_links)
    if dropped_prefetch:
        print(f"[{SITE_NAME}] {dropped_prefetch} dropped pre-fetch as off-brand")

    listings: list[Listing] = []
    for url in sorted(candidate_links):
        html = fetch(url)
        if not html:
            continue
        listing = _parse_detail_page(url, html)
        if listing:
            listings.append(listing)

    print(f"[{SITE_NAME}] parsed {len(listings)} listings")
    return listings
