#!/usr/bin/env python3
"""
Food price scraper for Norway vs Sweden dashboard.

Uses Playwright for headless browser scraping to handle JavaScript-rendered sites.

Scrapes prices from:
- kassal.app (Norwegian grocery comparison)
- rema.no (Norwegian grocery store)
- nordby.se (Swedish grocery store)
- ica.se (Swedish grocery store)

Run via: cd src && python -m scrapers.main
"""

import json
import argparse
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


class PriceScraper:
    """Base scraper class with Playwright utilities."""

    def __init__(self, headless: bool = True):
        self.headless = headless

    def fetch_page(self, url: str) -> BeautifulSoup | None:
        """Fetch a URL using Playwright and return BeautifulSoup, or None on error."""
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=self.headless)
                context = browser.new_context()
                page = context.new_page()
                page.goto(url, wait_until="networkidle")
                html = page.content()
                browser.close()
                return BeautifulSoup(html, 'html.parser')
        except Exception as e:
            print(f"Error fetching {url} with Playwright: {e}")
            return None

    def clean_text(self, text: str) -> str:
        """Clean scraped text."""
        return text.strip().replace('\n', ' ').replace('\t', '').strip()


class NordbyDealsScraper(PriceScraper):
    """Scrape weekly deals from nordbysupermarket.se (Nordby/Grensemat, Strömstad).

    The deals page at /ukens-tilbud shows article-based deal cards with two
    price formats:
      1. <p class="text-red-700">2 for 50</p>  → bundle: 2 items for 50 SEK
      2. <div class="text-red-700">             → split: <span>139</span><span>95</span>
           …                                        = 139.95 SEK + unit
    """

    DEALS_URL = "https://www.nordbysupermarket.se/ukens-tilbud"
    STORE_NAME = "Nordby Supermarket"
    MARKET = "nordby-sweden"

    def scrape_deals(self) -> List[Dict[str, Any]]:
        soup = self.fetch_page(self.DEALS_URL)
        if not soup:
            return []

        products: List[Dict[str, Any]] = []
        articles = soup.find_all("article")
        print(f"  {len(articles)} deal articles found on nordbysupermarket.se")

        for article in articles:
            try:
                name_el = article.select_one("h3")
                name = self.clean_text(name_el.get_text(strip=True)) if name_el else ""
                if not _name_is_plausible(name):
                    continue

                desc_el = article.select_one("div.px-4 p:not(.text-red-700)")
                desc = self.clean_text(desc_el.get_text(strip=True)) if desc_el else ""

                price_el = article.select_one(".text-red-700")
                if not price_el:
                    continue

                price, unit = self._parse_price(price_el)
                if price is None or not _price_is_plausible(price):
                    continue

                entry: Dict[str, Any] = {
                    "name": name,
                    "category": "supermarket",
                    "stores": [self.STORE_NAME, "Grensemat"],
                    "price": price,
                    "currency": "SEK",
                    "unit": unit,
                    "market": self.MARKET,
                }
                if desc:
                    entry["description"] = desc
                products.append(entry)

            except Exception as e:
                print(f"Warning: Failed to parse Nordby deal article: {e}")

        return products

    @staticmethod
    def _parse_price(price_el) -> tuple:
        """Return (price, unit) from a .text-red-700 element.

        Format 1 – <p>2 for 50</p>        → per-piece price = 25.00, unit "per piece"
        Format 2 – <div><span>139</span><span>95</span>…</div>
                                              → price = 139.95, unit from last span
        """
        # Format 1: bundle deal rendered in a <p>
        if price_el.name == "p":
            m = re.search(r"(\d+)\s*(?:for|för)\s*(\d+(?:\.\d+)?)", price_el.get_text())
            if m:
                count, total = int(m.group(1)), float(m.group(2))
                if count > 0 and _price_is_plausible(total):
                    return round(total / count, 2), "per piece"
            return None, "per item"

        # Format 2: split price in a <div> with spans
        spans = price_el.find_all("span")
        if len(spans) < 2:
            return None, "per item"
        try:
            int_part = int(spans[0].get_text(strip=True))
            dec_part = int(spans[1].get_text(strip=True))
        except (ValueError, IndexError):
            return None, "per item"
        price = int_part + dec_part / 100.0
        if not _price_is_plausible(price):
            return None, "per item"

        unit = "per item"
        for s in spans[2:]:
            text = s.get_text(strip=True).upper()
            if "KG" in text or "PR KG" in text:
                unit = "per kg"
            elif "LIT" in text or "LIT." in text:
                unit = "per liter"
            elif "HG" in text or "PR HG" in text:
                unit = "per 100 g"
            elif "STK" in text:
                unit = "per piece"
            elif "PANT" in text:
                unit = "per item (+deposit)"
            elif "P " in text or "STK" in text:
                unit = "per pack"
            if unit != "per item":
                break
        return price, unit


class CoopDealsScraper(PriceScraper):
    """Scrape active deals from coop.se/handla/ (Coop, Sweden).

    Product cards use data-testid="product-card".  All price/brand info is
    in the aria-label of the product <a> tag, e.g.:
      "Kryddmix Taco Mild 3-pack, Santa Maria, 3 p,
       Erbjudande 20 kronor styck,
       Erbjudande jämförpris 238 kronor och 09 öre per kilo"
    """

    DEALS_URL = "https://www.coop.se/handla/"
    STORE_NAME = "Coop"
    MARKET = "coop-sweden"

    # Matches "XX kronor YY öre" (YY optional) or "XX kronor YY"
    _PRICE_RE = re.compile(
        r"(\d+)\s+kronor(?:\s+och\s+(\d+)\s+öre)?\s*(kronor|kr|öre|per\s+\w+)*"
    )

    def scrape_deals(self) -> List[Dict[str, Any]]:
        soup = self.fetch_page(self.DEALS_URL)
        if not soup:
            return []

        products: List[Dict[str, Any]] = []
        cards = soup.select('div[data-testid="product-card"]')
        print(f"  {len(cards)} product cards found on coop.se")

        for card in cards:
            try:
                link = card.select_one("a[aria-label]")
                if not link:
                    continue
                aria = link.get("aria-label", "")
                parsed = self._parse_aria(aria)
                if not parsed:
                    continue

                price = parsed.get("price")
                unit = parsed.get("unit", "per item")
                if price is None or not _price_is_plausible(price):
                    continue

                entry: Dict[str, Any] = {
                    "name": parsed["name"],
                    "category": "supermarket",
                    "stores": [self.STORE_NAME],
                    "price": price,
                    "currency": "SEK",
                    "unit": unit,
                    "market": self.MARKET,
                }
                # Append size to name for normalization (e.g. "500g" -> unit_size=500)
                if parsed.get("size"):
                    size_tokens = re.findall(
                        r'\d+(?:[.,]\d+)?\s*(?:cl|dl|ml|l|kg|g)\b|\b\d+\s*p\b',
                        parsed["size"], re.I
                    )
                    if size_tokens:
                        entry["name"] = f"{entry['name']} {' '.join(size_tokens)}"
                # Direct product link (e.g. /handla/varor/skafferi/tex-mex/...)
                href = str(link.get("href") or "")
                if href.startswith("/"):
                    entry["url"] = "https://www.coop.se" + href
                elif href.startswith("http"):
                    entry["url"] = href
                products.append(entry)

            except Exception as e:
                print(f"Warning: Failed to parse Coop card: {e}")

        return products

    def scrape_product_page(self, url: str) -> List[Dict[str, Any]]:
        """Fetch a specific Coop product page and extract JSON-LD price data.

        Coop product pages carry schema.org Product JSON-LD with name,
        offers.price, offers.priceCurrency and (in the description or URL
        slug) the package size.  Returns a single-entry list or [].
        """
        import json as _json
        soup = self.fetch_page(url)
        if not soup:
            return []

        for script in soup.find_all('script', type='application/ld+json'):
            raw = script.string
            if not raw:
                continue
            try:
                data = _json.loads(raw)
            except Exception:
                continue
            items = data.get('@graph', [data]) if isinstance(data, dict) else data
            for item in (items if isinstance(items, list) else [items]):
                if not isinstance(item, dict) or item.get('@type') != 'Product':
                    continue
                offers = item.get('offers') or {}
                # offers may be a list
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                price = offers.get('price')
                currency = offers.get('priceCurrency', 'SEK')
                name = item.get('name', '')
                desc = item.get('description', '')
                # Size is often in the URL slug (e.g. "jarlsberg-27-500g") or description
                import re
                size_m = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:g|kg|ml|l)\b', url + ' ' + desc, re.I)
                entry = {
                    'name': name,
                    'category': 'supermarket',
                    'stores': [self.STORE_NAME],
                    'price': float(price) if price else None,
                    'currency': currency,
                    'url': url,
                    'market': self.MARKET,
                }
                if size_m:
                    entry['size_text'] = size_m.group(0)
                print(f"  Coop product page: {name}  price={price} {currency}")
                return [entry]
        return []

    def _parse_aria(self, aria: str) -> Dict[str, Any] | None:
        """Parse a Coop product-card aria-label string.

        Example:
          "Kryddmix Taco Mild 3-pack, Santa Maria, 3 p,
           Erbjudande 20 kronor styck,
           Erbjudande jämförpris 238 kronor och 09 öre per kilo"

        Segments after name/brand/size are price descriptors.  We want the
        deal price (first "Erbjudande XX kronor …" or "Medlemspris XX kronor …").
        """
        if not aria:
            return None
        parts = [p.strip() for p in aria.split(",")]
        if len(parts) < 3:
            return None

        name = parts[0]
        if not _name_is_plausible(name):
            return None
        size = parts[2] if len(parts) > 2 else ""
        brand = parts[1] if len(parts) > 1 else ""

        price = None
        unit = "per item"

        # Look for the deal price: "Erbjudande/Medlemspris/Ord. pris XX kronor [YY öre] [unit]"
        # Use re.search within each segment (segments start with a prefix word).
        for seg in parts[3:]:
            m = re.search(
                r"(\d+)\s+kronor(?:\s+och\s+(\d+)\s+öre)?"
                r"(?:\s+(?:per\s+kilo|per\s+liter|per\s+100g|per\s+gram|per\s+styck|styck|/kg|/l|/st|/100g))?",
                seg,
                re.IGNORECASE,
            )
            if not m:
                continue
            int_p = int(m.group(1))
            dec_p = int(m.group(2)) if m.group(2) else 0
            price = round(int_p + dec_p / 100.0, 2)

            # Extract unit
            tail = m.group(0)
            if "per kilo" in tail or "/kg" in tail:
                unit = "per kg"
            elif "per liter" in tail or "/l" in tail:
                unit = "per liter"
            elif "per 100g" in tail or "/100g" in tail:
                unit = "per 100 g"
            elif "per gram" in tail:
                unit = "per gram"
            elif "styck" in tail or "/st" in tail:
                unit = "per piece"
            break  # first matching segment wins

        if price is None or not _price_is_plausible(price):
            return None

        return {
            "name": name,
            "brand": brand,
            "size": size,
            "price": price,
            "unit": unit,
        }


class HemkopScraper(PriceScraper):
    """Scrape stable-price products from hemkop.se "Alltid bra pris" section.

    ~331 products at stable national prices (Axfood chain, same group as Willys).
    Uses URL slug for reliable product names; parses prices from link text.
    """

    LIST_URL = "https://www.hemkop.se/artikel/alltid-bra-pris"
    STORE_NAME = "Hemköp"
    MARKET = "hemkop-sweden"

    # Brand words that signal the end of a product name
    _BRAND_STOP = re.compile(
        r'\b(Garant|GARANT|Konsument|ICA|Fresca|Felix|Zoegas|Pauluns|Kungsörnen|Loka)'
    )

    def scrape_deals(self) -> List[Dict[str, Any]]:
        soup = self.fetch_page(self.LIST_URL)
        if not soup:
            return []

        products: List[Dict[str, Any]] = []
        seen_hrefs: set = set()

        links = soup.select('a[href*="/produkt/"]')
        print(f"  {len(links)} product links found on hemkop.se")

        for link in links:
            href = link.get("href", "") or ""
            if href in seen_hrefs:
                continue
            seen_hrefs.add(href)

            text = self.clean_text(link.get_text())
            result = self._parse_listing_link(href, text)
            if result is None:
                continue

            name, price, unit = result
            if not _name_is_plausible(name) or not _price_is_plausible(price):
                continue

            # Extract size tokens (e.g. "500g", "25cl") from the link text
            size_tokens = re.findall(
                r'\d+(?:[.,]\d+)?\s*(?:cl|dl|ml|l|kg|g)\b|\b\d+\s*p\b',
                text, re.I
            )
            if size_tokens:
                name = f"{name} {' '.join(size_tokens)}"

            # Full product URL, e.g.
            # https://www.hemkop.se/produkt/Smor-Normalsaltat-82procent-101017249_ST
            href = str(href)
            if href.startswith("/"):
                url = "https://www.hemkop.se" + href
            elif href.startswith("http"):
                url = href
            else:
                url = None

            entry: Dict[str, Any] = {
                "name": name,
                "category": "supermarket",
                "stores": [self.STORE_NAME],
                "price": price,
                "currency": "SEK",
                "unit": unit,
                "market": self.MARKET,
            }
            if url:
                entry["url"] = url
            products.append(entry)

        return products

    def _parse_listing_link(self, href: str, text: str):
        """Extract (name, price, unit) from a Hemköp listing link.

        Uses URL slug for the product name (reliable), link text for price.
        """
        # Extract name from URL slug: /produkt/Tomater-Krossade-101285406_ST
        # → "Tomater Krossade"
        m = re.search(r'/produkt/([A-Za-zÅÄÖäöå\-]+)\d+_?\w*$', href)
        if not m:
            # Try to get name from text after "Alltid bra pris!" marker
            m2 = re.search(r"Alltid bra pris!([A-ZÅÄÖ\w][\w\s]+?)(?=\d+\s*(?:g|ml|dl)\b|Garant|GARANT|Konsument|,)", text)
            if not m2:
                return None
            name = m2.group(1).strip()
        else:
            name = m.group(1).replace("-", " ")

        # Parse price from first part of text
        # Bundle: "3 för 31,00" → 31.00/3 = 10.33 per piece
        m_bundle = re.match(r"^(\d+)\s*för\s*(\d+[,.]\d+)", text)
        if m_bundle:
            count = int(m_bundle.group(1))
            total = float(m_bundle.group(2).replace(",", "."))
            if count > 0 and _price_is_plausible(total):
                return name, round(total / count, 2), "per piece"

        # Single: "8,00 /st" or "125,00 /kg"
        m_single = re.match(r"^(\d+[,.]\d+)\s*/(\w+)", text)
        if m_single:
            price = float(m_single.group(1).replace(",", "."))
            unit_code = m_single.group(2)
            unit_map = {"st": "per piece", "kg": "per kg",
                       "l": "per liter", "100g": "per 100 g",
                       "liter": "per liter", "gram": "per gram"}
            if _price_is_plausible(price):
                return name, price, unit_map.get(unit_code, "per item")

        return None

    @staticmethod
    def _parse_hemkop_price(price_line: str) -> tuple:
        """Legacy helper — kept for reference."""
        m_bundle = re.match(r"(\d+)\s*för\s*(\d+[,.]\d*)\s*(?:/(\w+))?", price_line)
        if m_bundle:
            count = int(m_bundle.group(1))
            total = float(m_bundle.group(2).replace(",", "."))
            if count > 0 and _price_is_plausible(total):
                return round(total / count, 2), "per piece"
        m_single = re.match(r"(\d+[,.]\d*)\s*/(\w+)", price_line)
        if m_single:
            price = float(m_single.group(1).replace(",", "."))
            if _price_is_plausible(price):
                return price, "per item"
        return None, "per item"


class RemaScraper(PriceScraper):
    """Scrape prices from rema.no using Playwright."""

    BASE_URL = "https://www.rema.no"

    def scrape_category(self, category_url: str) -> List[Dict[str, Any]]:
        """Scrape products from a rema category page."""
        soup = self.fetch_page(category_url)
        if not soup:
            return []

        products = []

        # rema.no: price elements have class 'font-price' with absolute positioning
        # Format: "399039,90 kr" (price in øre, followed by "kr")
        price_elements = soup.select('[class*="font-price"]')

        for el in price_elements:
            try:
                price_text = el.get_text(strip=True)
                # Format: "399039,90 kr" - extract the number
                match = re.search(r'(\d+[\d,]*,\d{2})\s*kr', price_text)
                if match:
                    price_str = match.group(1).replace(',', '.')
                    price = recover_price(float(price_str))
                    if price is None:
                        continue
                    # Parse product info from the parent context
                    parent = el.parent
                    name = "Unknown"
                    url = None
                    if parent:
                        for _ in range(3):
                            if parent.name:
                                name_candidate = parent.select_one('a, [class*="product-name"], h3')
                                if name_candidate and name_candidate.get_text(strip=True):
                                    name = self.clean_text(name_candidate.get_text(strip=True))
                                    if not url:
                                        link = parent.select_one('a[href]')
                                        if link is not None:
                                            href = str(link.get('href') or '')
                                            url = self.BASE_URL + href if href.startswith('/') else (href if href.startswith('http') else None)
                                    break
                                parent = parent.parent
                            else:
                                break

                    prod: Dict[str, Any] = {
                        'name': name,
                        'category': 'supermarket',
                        'stores': ['Rema 1000'],
                        'price': price,
                        'currency': 'NOK',
                        'unit': 'per item',
                        'market': 'rema-norway'
                    }
                    if url:
                        prod['url'] = url
                    products.append(prod)
            except Exception as e:
                print(f"Warning: Failed to parse rema price element: {e}")

        return products


class NordbyScraper(PriceScraper):
    """Scrape prices from nordby.se using Playwright."""

    BASE_URL = "https://nordby.se"

    def scrape_category(self, category_url: str) -> List[Dict[str, Any]]:
        soup = self.fetch_page(category_url)
        if not soup:
            return []

        products = []

        price_elements = soup.select('[class*="be-offer-price"]')

        for el in price_elements:
            try:
                price_text = el.get_text(strip=True)

                price = None
                unit = 'per kg'

                if re.match(r'^\d+$', price_text):
                    price = float(price_text)
                    unit = self._get_nordby_unit(el)
                elif ':' in price_text and '/ST' in price_text:
                    parts = price_text.split('/')
                    price = float(parts[0].replace(':', '.'))
                    unit = 'per st'
                elif 'kg' in price_text.lower():
                    parts = price_text.split('/')
                    price = float(parts[0].replace(':', '.'))
                    unit = 'per kg'
                elif price_text.endswith(' kr'):
                    p = price_text.replace(' kr', '').replace(',', '.')
                    price = float(p)
                    unit = 'per item'
                else:
                    match = re.search(r'(\d[\d,]*)', price_text.replace(' ', ''))
                    if match:
                        price = float(match.group(1).replace(',', '.'))

                if price is not None:
                    name = self._get_nordby_name(el)
                    products.append({
                        'name': name,
                        'category': 'supermarket',
                        'stores': ['Nordby'],
                        'price': price,
                        'currency': 'SEK',
                        'unit': unit,
                        'market': 'nordby-sweden'
                    })
            except Exception as e:
                print(f"Warning: Failed to parse nordby price element: {e}")

        return products

    def _get_nordby_unit(self, el) -> str:
        parent = el.parent
        for _ in range(3):
            if not parent or not parent.name:
                break
            siblings = parent.find_next_siblings()
            for sib in siblings[:3]:
                sib_text = sib.get_text(strip=True)
                if sib_text and 'kg' in sib_text.lower():
                    return 'per kg'
                if sib_text and 'st' in sib_text.lower():
                    return 'per st'
            parent = parent.parent
        return 'per kg'

    def _get_nordby_name(self, el) -> str:
        parent = el.parent
        for _ in range(4):
            if not parent or not parent.name:
                break
            name_candidate = parent.select_one('a, h3, [class*="product"]')
            if name_candidate:
                text = self.clean_text(name_candidate.get_text(strip=True))
                if text and len(text) > 3:
                    return text
                parent = parent.parent

        parent_text = el.parent.get_text(strip=True)
        cleaned = re.sub(r'[\d:,/.]+', '', parent_text).strip()
        if cleaned:
            return cleaned[:50]
        return "Unknown"


class KassalScraper(PriceScraper):
    BASE_URL = "https://kassal.app"

    def scrape_category(self, category_url: str) -> List[Dict[str, Any]]:
        soup = self.fetch_page(category_url)
        if not soup:
            return []

        products = []
        product_lis = soup.select('li')

        for li in product_lis:
            try:
                li_text = li.get_text(strip=True)
                if not li_text:
                    continue

                price_match = re.match(r'(-?\d+\.?\d*)', li_text)
                if not price_match:
                    continue

                price = float(price_match.group(1))
                # Plausibility: grocery items cost between 0.50 and 9999.99 NOK.
                # Rejects negatives (misparsed discounts), concatenated text
                # like "249024.9" and other scraping artifacts.
                if not (0.0 < price <= 9999.99):
                    continue
                name_raw = li_text[price_match.end():].strip()
                store_tags = ['Oda', 'SPAR', 'Meny', 'Kiwi', 'Joker', 'Reitan']
                name = name_raw
                for tag in store_tags:
                    if tag in name:
                        idx = name.index(tag)
                        name = name[:idx].strip()

                if len(name) < 3:
                    continue

                unit = 'per item'
                products.append({
                    'name': name,
                    'category': 'unknown',
                    'stores': ['Kassal'],
                    'price': price,
                    'currency': 'NOK',
                    'unit': unit,
                    'market': 'kassal'
                })
            except Exception as e:
                print(f"Warning: Failed to parse kassal product: {e}")

        return products



class KassalProductFetcher(PriceScraper):
    """Fetch the common product list from kassal.app/varer.
    
    Kassal maintains a unified product database for Norway.  The page at
    /varer lists every product with its name, supplier, and links to
    price comparisons.  We extract the name so that Norway and Sweden
    products can be matched by exact equality (like svenskegrensen.no does).
    """

    BASE_URL = "https://kassal.app"

    def fetch_product_names(self) -> List[str]:
        """Fetch all product names from the Kassal product list."""
        soup = self.fetch_page("https://kassal.app/varer")
        if not soup:
            return []

        product_names = []
        for link in soup.select('a[href*="/vare/"]'):
            href = link.get('href', '')
            if href.startswith('https://'):
                path = href.split('/vare/')[-1]
            else:
                path = href
            m = re.match(r'(\d+)-(.+)$', path)
            if m:
                name = m.group(2).replace('-', ' ').strip()
                if name and len(name) > 3 and len(name) < 80:
                    name = name[0].upper() + name[1:]
                    product_names.append(name)

        seen = set()
        unique = []
        for n in product_names:
            if n not in seen:
                seen.add(n)
                unique.append(n)

        print(f"  {len(unique)} products fetched from Kassal product list")
        return unique


class IcaScraper(PriceScraper):
    """Scrape prices from ica.se using Playwright."""

    BASE_URL = "https://www.ica.se"

    def scrape_category(self, category_url: str) -> List[Dict[str, Any]]:
        soup = self.fetch_page(category_url)
        if not soup:
            return []

        products = []

        # ICA product cards - adjust selectors as needed
        product_cards = soup.select('[class*="product-card"], [class*="ProductCard"]')
        for card in product_cards:
            try:
                # Product name
                name_el = card.select_one('[class*="product-name"], h3, a')
                name = self.clean_text(name_el.get_text(strip=True)) if name_el else "Unknown"

                # Price
                price_el = card.select_one('[class*="price"], [class*="Price"]')
                price = None
                if price_el:
                    price_text = price_el.get_text(strip=True)
                    match = re.search(r'(\d+[,\d]*)\s*kr', price_text.replace(' ', ''))
                    if match:
                        price = float(match.group(1).replace(',', '.'))

                # Unit
                unit_el = card.select_one('[class*="unit"], [class*="Unit"]')
                unit = self.clean_text(unit_el.get_text(strip=True)) if unit_el else 'per item'

                if price is not None:
                    products.append({
                        'name': name,
                        'category': 'supermarket',
                        'stores': ['ICA'],
                        'price': price,
                        'currency': 'SEK',
                        'unit': unit,
                        'market': 'ica-sweden'
                    })
            except Exception as e:
                print(f"Warning: Failed to parse ICA product: {e}")

        return products



class WillyScraper(PriceScraper):
    """Scrape prices from willys.se using Playwright.

    Each product card carries data-testid="product" + itemscope.  The name is
    in itemprop="name"; the per-unit comparison price is inline text
    "Jmf-pris XX,XX kr/unit" (e.g. "Jmf-pris 43,75 kr/kg").
    """

    BASE_URL = "https://willys.se"

    def scrape_category(self, category_url: str) -> List[Dict[str, Any]]:
        soup = self.fetch_page(category_url)
        if not soup:
            return []

        products = []
        prod_cards = soup.select('[data-testid="product"][itemscope]')
        print(f"  {len(prod_cards)} product cards found on willys.se")

        for card in prod_cards:
            try:
                name_el = card.select_one('[itemprop="name"]')
                name = self.clean_text(name_el.get_text(strip=True)) if name_el else ""
                if not _name_is_plausible(name):
                    continue

                # Direct product link (e.g. /produkt/Falukorv-101190071_ST)
                link = card.select_one('a[href]')
                url = None
                if link:
                    href = str(link.get('href') or '')
                    url = self.BASE_URL + href if href.startswith('/') else href

                # Size / quantity lives in the card detail (itemprop="brand",
                # e.g. "Red Bull 25cl" / "Red Bull 4p/25cl").  Append it to the
                # name so normalize_product converts cl/dl -> ml (25cl = 250ml)
                # and computes a comparable per-100ml price.
                detail_el = card.select_one('[itemprop="brand"]')
                detail = self.clean_text(detail_el.get_text(strip=True)) if detail_el else ""
                size_tokens = re.findall(
                    r'\d+(?:[.,]\d+)?\s*(?:cl|dl|ml|l|kg|g)\b|\b\d+\s*p\b',
                    detail, re.I,
                ) or re.findall(
                    r'\d+(?:[.,]\d+)?\s*(?:cl|dl|ml|l|kg|g)\b|\b\d+\s*p\b',
                    card.get_text(), re.I,
                )
                if size_tokens:
                    name = f"{name} {' '.join(size_tokens)}"

                # Item price: prefer meta[itemprop="price"] (the real per-item
                # price, e.g. "12,90").  Fall back to the Jmf-pris reference.
                price_meta = card.select_one('meta[itemprop="price"]')
                price = None
                unit = 'per item'
                if price_meta is not None:
                    content = price_meta.get('content')
                    if isinstance(content, str) and content:
                        raw = content.replace(',', '.').strip()
                        if raw:
                            price = float(raw)
                if price is None:
                    jmf_match = re.search(
                        r'Jmf-pris\s+(\d+[\d,]*)\s*kr/?\s*([a-z]+)', card.get_text()
                    )
                    if not jmf_match:
                        continue
                    price = float(jmf_match.group(1).replace(',', '.'))
                    unit = f'kr/{jmf_match.group(2).strip() or "item"}'

                if price is None or not _price_is_plausible(price):
                    continue

                prod: Dict[str, Any] = {
                    'name': name,
                    'category': 'supermarket',
                    'stores': ['Willys'],
                    'price': price,
                    'currency': 'SEK',
                    'unit': unit,
                    'market': 'willys-sweden'
                }
                if url:
                    prod['url'] = url
                products.append(prod)
            except Exception as e:
                print(f"  Warning: Failed to parse Willy's product: {e}")

        return products


class MenyScraper(PriceScraper):
    """Scrape prices from meny.no (Norwegian grocery).

    Product cards are <div class="ws-product-vertical" itemscope
    itemtype="http://schema.org/Product">.  The name lives in an h3 with
    itemprop="name" plus an optional p.subtitle; the price is an
    aria-label of the form "Tilbud, nå 10,00 kroner." on
    .ws-price__main (with "Før 15,90 kroner" as the compare price).
    """

    BASE_URL = "https://www.meny.no"

    def scrape_category(self, category_url: str) -> List[Dict[str, Any]]:
        soup = self.fetch_page(category_url)
        if not soup:
            return []

        products = []
        cards = soup.select('.ws-product-vertical')
        print(f"  {len(cards)} product cards found on {category_url.split('/')[-2] if len(category_url.split('/')) > 2 else 'meny.no'}")

        for card in cards:
            try:
                title_el = card.select_one('h3.ws-product-vertical__title')
                sub_el = card.select_one('p.ws-product-vertical__subtitle')
                title = self.clean_text(title_el.get_text(strip=True)) if title_el else ""
                sub = self.clean_text(sub_el.get_text(strip=True)) if sub_el else ""
                name = (title + " " + sub).strip()
                if not _name_is_plausible(name):
                    continue

                price = None
                unit = 'per st'

                # Preferred: aria-label "Tilbud, nå 10,00 kroner."
                main_el = card.select_one('strong[class*="ws-price__main"]')
                if main_el is not None:
                    aria = main_el.get('aria-label') or ''
                    m = re.search(r'nå\s+([\d,.]+)\s+kroner', aria)
                    if m:
                        price = float(m.group(1).replace('.', '').replace(',', '.'))
                    else:
                        # Fall back to the rendered text: "10,00 kr"
                        text = main_el.get_text(strip=True).replace('kr', '').replace('\xa0', ' ').strip()
                        m2 = re.search(r'([\d,.]+)', text)
                        if m2:
                            price = float(m2.group(1).replace('.', '').replace(',', '.'))

                if price is None or not _price_is_plausible(price):
                    continue

                # Direct product page (e.g. /varer/kjott/.../svinekoteletter-<EAN>)
                link_el = card.select_one('h3 a[href]') or card.select_one('a[href*="/varer/"]')
                url = None
                if link_el is not None:
                    href = str(link_el.get('href') or '')
                    url = self.BASE_URL + href if href.startswith('/') else href

                entry = {
                    'name': name,
                    'category': 'supermarket',
                    'stores': ['Meny'],
                    'price': price,
                    'currency': 'NOK',
                    'unit': unit,
                    'market': 'meny-norway'
                }
                if url:
                    entry['url'] = url
                products.append(entry)
            except Exception as e:
                print(f"  Warning: Failed to parse Meny product: {e}")

        return products


class KassalApiScraper:
    """Fetch Norwegian prices from the Kassalapp REST API.

    Uses the KASSALAPP_TOKEN GitHub secret (Authorization: Bearer).  The API
    gives the shared product catalog every chain lists under one EAN, so one
    search + one bulk call yields the same product priced in every Norwegian
    chain (Kiwi, Meny, Rema, Oda, ...) — exactly the shared-catalogue method
    svenskegrensen.no uses to compare Norway vs Sweden.

    Hobby plan: 60 requests/minute.  We pace requests at >= 1.1s and retry
    429s with backoff.  The token is never printed or written anywhere.
    """

    BASE = "https://kassal.app/api/v1"
    MAX_EANS = 100          # prices-bulk limit
    PAUSE = 1.1             # seconds between requests
    # Basket terms covering the comparable items (bacon, cola, chocolate...)
    BASKET = [
        'bacon', 'cola', 'melkesjokolade', 'chips', 'energidrikk',
        'smågodt', 'egg', 'smør', 'gullmelk', 'grovbrød', 'kaffe',
        'kjøttdeig', 'lettmelk', 'appelsinjuice', 'salami', 'kjeks',
        'ost', 'jarlsberg',
    ]

    def __init__(self, token: str | None = None):
        # Read from env; the workflow injects the GitHub secret as env.
        self.token = token if token is not None else os.environ.get('KASSALAPP_TOKEN', '')

    def _request(self, method: str, path: str, payload=None, timeout=30):
        """One authenticated request.  Returns parsed JSON or None."""
        url = f"{self.BASE}/{path}"
        data = json.dumps(payload).encode('utf-8') if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header('Authorization', f'Bearer {self.token}')
        req.add_header('Accept', 'application/json')
        if data is not None:
            req.add_header('Content-Type', 'application/json')

        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read().decode('utf-8', errors='replace')
                    return json.loads(body) if body else {}
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = 15 * (attempt + 1)
                    print(f"  Rate limited (429), sleeping {wait}s...")
                    time.sleep(wait)
                    continue
                detail = ''
                if 400 <= e.code < 500:
                    try:
                        body = e.read().decode('utf-8', errors='replace')
                        # Validation message only; never headers or the token.
                        detail = ' ' + body[:300].replace('\n', ' ')
                    except Exception:
                        pass
                print(f"  Kassal API {method} {path} -> HTTP {e.code} (skipping){detail}")
                return None
            except Exception as e:
                print(f"  Kassal API {method} {path} failed: {type(e).__name__}")
                if attempt < 2:
                    time.sleep(5)
                    continue
                return None
        return None

    def _collect_eans(self) -> List[Dict[str, Any]]:
        """Run basket searches and collect unique EAN'd products."""
        picks = []
        seen = set()
        for term in self.BASKET:
            if len(picks) >= self.MAX_EANS:
                break
            # Documented plain params only: optional boolean flags (422 risk)
            # are handled client-side instead.
            qs = urllib.parse.urlencode({'search': term, 'size': 10})
            resp = self._request('GET', f'products?{qs}')
            time.sleep(self.PAUSE)
            if not resp:
                continue
            for item in (resp.get('data') or []):
                ean = item.get('ean')
                price = item.get('current_price')
                if not ean or ean in seen:
                    continue
                if not _price_is_plausible(price):
                    continue
                seen.add(ean)
                picks.append({
                    'ean': ean,
                    'name': item.get('name'),
                    'weight': item.get('weight'),
                    'weight_unit': item.get('weight_unit'),
                    'term': term,
                })
                if len(picks) >= self.MAX_EANS:
                    break
        print(f"  {len(picks)} EANs collected from {len(self.BASKET)} searches")
        return picks

    def _fetch(self) -> List[Dict[str, Any]]:
        picks = self._collect_eans()
        if not picks:
            return []

        # One bulk call gives current prices for every chain stocking them.
        resp = self._request(
            'POST', 'products/prices-bulk',
            payload={'eans': [p['ean'] for p in picks], 'days': 7},
            timeout=60,
        )
        time.sleep(self.PAUSE)
        if not resp:
            print("  Kassal bulk price call failed - no Kassal API products")
            return []

        ean_info = {p['ean']: p for p in picks}
        products = []
        items = resp.get('data', resp if isinstance(resp, list) else [])
        for item in items:
            info = ean_info.get(item.get('ean'), {})
            name = (info.get('name') or item.get('name') or '').strip()
            if not _name_is_plausible(name):
                continue
            # current_price is the package price (kilopris arrives separately
            # as current_unit_price in the API), so label rows "per item" —
            # the package size is already part of the product name.
            unit = 'per item'
            rows = []
            for store in (item.get('stores') or []):
                if _price_is_plausible(store.get('current_price')):
                    rows.append((store.get('store'), store.get('name'),
                                 float(store['current_price'])))

            if not rows:
                # Most bulk responses carry chain prices only in price_history
                # entries {price, date, store}: keep the newest observation
                # per chain code.
                latest_by_store = {}
                for point in (item.get('price_history') or []):
                    code = point.get('store')
                    if not code or not _price_is_plausible(point.get('price')):
                        continue
                    prev = latest_by_store.get(code)
                    if prev is None or (point.get('date') or '') >= prev[1]:
                        latest_by_store[code] = (float(point['price']), point.get('date') or '')
                rows = [(code, None, price) for code, (price, _) in latest_by_store.items()]

            for code, store_name, price in rows:
                store_name = (store_name or code or '').strip()
                code = (code or 'unknown').lower()
                products.append({
                    'name': name,
                    'category': info.get('term', 'supermarket'),
                    'stores': [store_name] if store_name else ['Kassal'],
                    'price': float(price),
                    'currency': 'NOK',
                    'unit': unit,
                    'market': f'kassal-{code}',
                })
        if not products:
            # Diagnostic (product data only, never headers/token):
            sample = items[0] if items else {}
            st = (sample.get('stores') or [])
            ph = (sample.get('price_history') or [])
            with_stores = sum(1 for it in items if it.get('stores'))
            print(f"  debug: items={len(items)} with_stores={with_stores} "
                  f"item_keys={sorted(sample.keys())} stores={len(st)} "
                  f"history_sample={ph[:2]} sample_name={sample.get('name')}")
        print(f"  {len(products)} chain prices from Kassal API ({len(items)} EANs compared)")
        return products

    def scrape(self) -> List[Dict[str, Any]]:
        """Returns [] quietly when the token is absent (local runs)."""
        if not self.token:
            print("KASSALAPP_TOKEN not set - skipping Kassal API")
            return []
        return self._fetch()

class CoopScraper(PriceScraper):
    """Scrape Swedish grocery prices from coop.se/handla/ (second SW source).

    Listing pages carry product cards:
        [data-testid="product-card"] > a[href='/handla/varor/.../<EAN>']
        aria-label: "Krossade tomater, Coop, 390 g, Ordinarie pris 9 kronor..."
        card text:  "Krossade tomater Coop. 390 g. LÄGRE PRIS 9,50 kr/st
                     Jfr pris 24,36 kr/kg."
    EAN lives in the href tail -> usable for exact cross-country matching.
    Pagination: ?page=N (48 cards per page) over grocery sections only.

    Emits: price = current per-st price (SEK), unit "st",
    unit_price/unit_price_unit = "jfr pris" per kg/l/st when present,
    market = "coop-sweden", stores = ["Coop"].
    """

    BASE = "https://www.coop.se"
    LIST_URL = "https://www.coop.se/handla/varor"
    SECTIONS = [
        'brod-bageri', 'delikatesser', 'dryck', 'fardigmat-mellanmal',
        'fisk-skaldjur', 'frukt-gronsaker', 'frys', 'godis-glass-snacks',
        'kott-fagel-chark', 'kryddor-smaksattare', 'mejeri-agg', 'ost',
        'skafferi', 'vegetariskt',
    ]
    PAGES = 2

    RE_ST = re.compile(r'(\d+[ \u00a0]?[.,]\d{1,2})\s*kr/st', re.I)
    RE_UNIT = re.compile(r'(\d+[ \u00a0]?[.,]\d{1,2})\s*kr/(kg|g|l|liter|stk|cl|dl)', re.I)
    RE_EAN = re.compile(r'-(\d{10,14})/?$')

    def scrape(self) -> List[Dict[str, Any]]:
        products: List[Dict[str, Any]] = []
        seen_eans = set()
        urls = [f"{self.LIST_URL}/{s}?page={page}"
                for s in self.SECTIONS for page in range(1, self.PAGES + 1)]
        for url in urls:
            soup = self.fetch_page(url)
            if not soup:
                continue
            cards = soup.select('[data-testid="product-card"]')
            for card in cards:
                a = card.select_one('a[href]')
                if not a:
                    continue
                href = (a.get('href') or '').rstrip('/')
                m = self.RE_EAN.search(href)
                if not m:
                    continue
                ean = m.group(1)
                if ean in seen_eans:
                    continue

                name = self.clean_text((a.get('aria-label') or '').split(',')[0])
                if not _name_is_plausible(name):
                    continue

                text = card.get_text(' ', strip=True)
                st = self.RE_ST.search(text)
                if not st:
                    continue
                try:
                    price = float(st.group(1).replace(' ', '').replace(',', '.'))
                except ValueError:
                    continue
                if not _price_is_plausible(price):
                    continue

                item = {
                    'name': name,
                    'category': 'supermarket',
                    'stores': ['Coop'],
                    'price': price,
                    'currency': 'SEK',
                    'unit': 'st',
                    'market': 'coop-sweden',
                    'ean': ean,
                }
                up = self.RE_UNIT.search(text)
                if up:
                    try:
                        unit_price = float(up.group(1).replace(' ', '').replace(',', '.'))
                        unit = (up.group(2) or '').lower()
                        unit = {'g': 'kg', 'cl': 'l', 'dl': 'l', 'liter': 'l'}.get(unit, unit)
                        if _price_is_plausible(unit_price) and unit in ('kg', 'l', 'st'):
                            item['unit_price'] = unit_price
                            item['unit_price_unit'] = unit
                    except ValueError:
                        pass
                seen_eans.add(ean)
                products.append(item)
        gates = len(seen_eans)
        print(f"  Coop: {len(products)} grocery prices parsed (unique)")
        return products



class KundeavisTilbudScraper(PriceScraper):
    """Scrape a store's weekly offer page on kundeavisogtilbud.no.

    The store has no online shop; its public catalog is the weekly offer list.
    The page is JS-rendered; each offer link carries data-offer-id /
    data-offer-name and old/current prices (NOK).  Two pages cover the offers.
    If the headless browser is blocked by the site's consent/bot wall, fall
    back to a cached snapshot in data/<cache_name>.
    """

    BASE = "https://www.kundeavisogtilbud.no"

    def __init__(self, headless: bool = True, slug: str = "", store_name: str = "",
                 market: str = "", cache_name: str = ""):
        super().__init__(headless=headless)
        self.slug = slug
        self.store_name = store_name
        self.market = market
        self.cache_path = Path(__file__).resolve().parent.parent.parent / "data" / cache_name

    @property
    def page_url(self) -> str:
        return f"{self.BASE}/butikker/{self.slug}/tilbud"

    def _fetch(self, url: str):
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            page = browser.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            ok = False
            for _ in range(3):
                try:
                    page.wait_for_selector("a.js-offer-link-item", timeout=20000)
                    ok = True
                    break
                except Exception:
                    # Cookie/consent walls often sit in front of the offer grid.
                    for sel in (
                        "button:has-text('Godta')",
                        "button:has-text('Accept')",
                        "button:has-text('Jeg godtar')",
                        "[aria-label*='Godta']",
                    ):
                        try:
                            el = page.locator(sel).first
                            if el.count() and el.is_visible():
                                el.click()
                                page.wait_for_timeout(2000)
                                break
                        except Exception:
                            pass
            if not ok:
                print(f"  Warning: no offer links loaded for {url}")
            html = page.content()
            browser.close()
            return BeautifulSoup(html, "html.parser")

    def scrape(self) -> List[Dict[str, Any]]:
        products: List[Dict[str, Any]] = []
        seen: set = set()
        for page_no in (1, 2):
            url = self.page_url if page_no == 1 else f"{self.page_url}?page=2"
            soup = self._fetch(url)
            if not soup:
                continue
            for a in soup.select("a.js-offer-link-item"):
                try:
                    oid = (a.get("data-offer-id") or "").strip()
                    name = (a.get("data-offer-name") or "").strip()
                    text = a.get_text(" ", strip=True)
                    prices = [
                        float(x.replace(",", "."))
                        for x in re.findall(r"(\d+[.,]\d{2})\s*kr", text, re.I)
                    ]
                    if not prices:
                        continue
                    price = prices[-1]
                    old = prices[-2] if len(prices) >= 2 else None
                    key = oid or (name, price)
                    if key in seen:
                        continue
                    seen.add(key)
                    item: Dict[str, Any] = {
                        "name": name or f"Offer {oid}".strip(),
                        "category": "kampanje",
                        "stores": [self.store_name],
                        "price": price,
                        "currency": "NOK",
                        "unit": "per item",
                        "market": self.market,
                        "url": a.get("href") or "",
                    }
                    if old is not None:
                        item["original_price"] = old
                    if oid:
                        item["offer_id"] = oid
                    products.append(item)
                except Exception as e:
                    print(f"Warning: Failed to parse {self.store_name} offer: {e}")
        if not products and self.cache_path.exists():
            cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
            for o in cached:
                item: Dict[str, Any] = {
                    "name": o.get("name") or f"Offer {o.get('id', '')}",
                    "category": "kampanje",
                    "stores": [self.store_name],
                    "price": o["price"],
                    "currency": "NOK",
                    "unit": "per item",
                    "market": self.market,
                    "url": o.get("url") or "",
                }
                if o.get("original_price") is not None:
                    item["original_price"] = o["original_price"]
                if o.get("id"):
                    item["offer_id"] = o["id"]
                products.append(item)
            print(f"  Playwright returned 0; using {len(products)} cached {self.store_name} offers")
        print(f"  {len(products)} {self.store_name} offers parsed")
        return products


def load_existing_data(output_path: Path) -> Dict[str, Any]:
    """Load existing price data from file."""
    if output_path.exists():
        try:
            with open(output_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Strip junk entries left by earlier scrapes (e.g. "%", "kr",
            # "för -" promotion fragments that got saved as product names).
            for country in ('norway', 'sweden'):
                kept = [p for p in data.get(country, [])
                        if _name_is_plausible(p.get('name'))]
                data[country] = kept
            return data
        except Exception as e:
            print(f"Warning: Could not load existing data: {e}")
    return {'norway': [], 'sweden': []}


def normalize_name(name: str) -> str:
    """Normalize product name for matching."""
    return re.sub(r'\s+', ' ', name.lower()).strip()

def _price_is_plausible(price) -> bool:
    """Reject null, negative, zero and absurd prices from any source."""
    return isinstance(price, (int, float)) and 0.0 < float(price) <= 9999.99


_JUNK_NAME_FRAGMENTS = (
    '% vid köp', 'för -', 'populära varor', 'se våra', 'massor av',
    'börja firandet', 'bus eller', 'blir det', 'köp fler', 'läskigt',
    'veckans erbjudanden', 'hoppa till', 'hoppa över', 'visa fler sorter',
    'gjelder til', 'reklamblad',
)


def _name_is_plausible(name) -> bool:
    """Reject promotion text, headings and price fragments as product names.

    Fallback name extraction can emit "%", "kr", "pk" or "för -" — none of
    which are products.  Require a real word and block known page chrome.
    """
    if not isinstance(name, str):
        return False
    cleaned = name.strip()
    if len(cleaned) < 3 or len(cleaned) > 120:
        return False
    if cleaned.lower() in ('unknown', 'none', 'null', '-'):
        return False
    lowered = cleaned.lower()
    if any(frag in lowered for frag in _JUNK_NAME_FRAGMENTS):
        return False
    # Require at least two consecutive letters (a real word).
    return bool(re.search(r'[A-Za-zÀ-ÿ]{2,}', cleaned))


def recover_price(price):
    """Fix rema.no øre-concatenated prices like 399039.9 (ore + '39,90 kr').

    The composite is str(round(kr*100)) + kr-text, e.g. 39.90 kr renders as
    "3990" + "39,90" = 399039,90 -> parsed float 399039.9.  The real value is
    recoverable because the prefix must equal round(real*100).  Returns the
    recovered float, or None if the value is already fine / un-recoverable.
    """
    if _price_is_plausible(price):
        return float(price)
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    s = repr(float(price))
    if '.' not in s:
        return None
    # Try every split: suffix = real price text (e.g. '39.9'), prefix = øre part
    for i in range(1, len(s) - 2 + 1):
        prefix, suffix = s[:i], s[i:]
        if not prefix or not suffix[0].isdigit():
            continue
        if '.' not in suffix or suffix.startswith('.'):
            continue
        try:
            cand = float(suffix)
        except ValueError:
            continue
        if cand <= 0 or cand > 9999.99:
            continue
        if str(int(round(cand * 100))) == prefix:
            return cand
    return None


def _extract_quantity(name: str) -> int:
    """Extract pack quantity from a product name.

    Patterns: '3stk', '4-pack', '12p', '6p', '20stk', '4 p'
    Default: 1
    """
    # "Nstk" / "N stk" / "N st"
    m = re.search(r'(\d+)\s*(?:stk|st)\b', name, re.I)
    if m:
        q = int(m.group(1))
        if q > 1:
            return q
    # "Np" / "N-pack" / "N p"  (packs, eggs)
    m = re.search(r'(\d+)\s*(?:pack|-p)\b', name, re.I)
    if m:
        q = int(m.group(1))
        if q > 1:
            return q
    # "N p" as in "4 p", "12p"  (Swedish style)
    m = re.search(r'\b(\d+)\s*p\b', name, re.I)
    if m:
        q = int(m.group(1))
        if q > 1 and q <= 50:
            return q
    return 1


def _extract_size_ml_or_g(name: str):
    """Extract unit size from a product name.

    Returns (size, unit) where unit is 'ml', 'g', or None.
    Handles Norwegian decimal comma: "0,5l" → 500 ml, "1,5kg" → 1500 g
    """
    # Liquid: ml, l, cl  ("0,5l" = 500 ml, "1l" = 1000 ml, "250ml" = 250 ml)
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(ml|l|cl)\b', name, re.I)
    if m:
        val = float(m.group(1).replace(',', '.'))
        unit = m.group(2).lower()
        if unit == 'cl':
            return val * 10, 'ml'
        elif unit == 'l':
            return val * 1000, 'ml'
        return val, 'ml'
    # Solid: g, kg  ("800g" = 800 g, "1,5kg" = 1500 g)
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(g|kg)\b', name, re.I)
    if m:
        val = float(m.group(1).replace(',', '.'))
        unit = m.group(2).lower()
        return val * 1000 if unit == 'kg' else val, 'g'
    return None, None


def normalize_product(product: Dict[str, Any]) -> Dict[str, Any]:
    """Add quantity, unit_size, and normalized per-unit price to a product.

    Adds:
      quantity         – number of items in the pack (default 1)
      unit_size        – size of one item (in ml or g)
      price_per_100ml  – for liquids: (price / quantity / total_ml) * 100
      price_per_kg     – for solids:   (price / quantity / total_g) * 1000
      price_per_piece  – for count:    price / quantity
    """
    name  = product.get('name', '')
    price = product.get('price')
    if not price:
        return product

    qty = _extract_quantity(name)
    size, size_unit = _extract_size_ml_or_g(name)

    product['quantity'] = qty
    if size and size_unit:
        product['unit_size'] = size
        product['size_unit'] = size_unit

    total_val = (size or 1) * qty
    if size_unit == 'ml' and total_val > 0:
        product['price_per_100ml'] = round((price / total_val) * 100, 2)
    elif size_unit == 'g' and total_val > 0:
        product['price_per_kg'] = round((price / total_val) * 1000, 2)

    if qty > 1:
        product['price_per_piece'] = round(price / qty, 2)

    return product


def merge_products(existing: List[Dict], new_products: List[Dict], country: str) -> List[Dict]:
    """Merge new products into existing list, preserving history."""
    kept = []
    for p in new_products:
        if not _name_is_plausible(p.get('name')):
            continue
        if _price_is_plausible(p.get('price')):
            kept.append(p)
            continue
        fixed = recover_price(p.get('price'))
        if fixed is not None:
            p['price'] = fixed
            kept.append(p)
    new_products = kept

    # Build lookup by normalized name + market
    existing_map = {}
    for p in existing:
        key = (normalize_name(p['name']), p.get('market', ''))
        existing_map[key] = p

    for new_p in new_products:
        key = (normalize_name(new_p['name']), new_p.get('market', ''))
        now = datetime.utcnow().isoformat()
        price_point = {'date': datetime.utcnow().isoformat(), 'price': new_p['price']}

        if key in existing_map:
            # Update existing product
            existing_p = existing_map[key]
            # Update current price and other fields
            existing_p['price'] = new_p['price']
            existing_p['currency'] = new_p['currency']
            existing_p['unit'] = new_p.get('unit', existing_p.get('unit', 'per item'))
            existing_p['stores'] = new_p.get('stores', existing_p.get('stores', []))
            existing_p['category'] = new_p.get('category', existing_p.get('category', 'supermarket'))
            # Keep the richer/newer scraped name when it carries size tokens.
            # This prevents losing "500g" / "25cl" / "1kg" details during merges.
            if len(str(new_p.get('name', ''))) > len(str(existing_p.get('name', ''))):
                existing_p['name'] = new_p['name']
            elif re.search(r'\d+(?:[.,]\d+)?\s*(?:cl|dl|ml|l|kg|g)\b|\b\d+\s*p\b', new_p.get('name', ''), re.I) and not re.search(r'\d+(?:[.,]\d+)?\s*(?:cl|dl|ml|l|kg|g)\b|\b\d+\s*p\b', existing_p.get('name', ''), re.I):
                existing_p['name'] = new_p['name']
            if new_p.get('url'):
                existing_p['url'] = new_p['url']
            if new_p.get('size'):
                existing_p['size'] = new_p['size']
            # Append to history
            history = existing_p.get('history', [])
            # Avoid duplicate price on same day
            if not any(h['price'] == new_p['price'] and h['date'].startswith(datetime.utcnow().date().isoformat()) for h in history):
                history.append(price_point)
            existing_p['history'] = history
            existing_p['last_seen'] = now
        else:
            # New product
            new_p['history'] = [{'date': datetime.utcnow().isoformat(), 'price': new_p['price']}]
            new_p['first_seen'] = datetime.utcnow().isoformat()
            new_p['last_seen'] = datetime.utcnow().isoformat()
            existing_map[key] = new_p

    return list(existing_map.values())




class RemaCatalogScraper(PriceScraper):
    """Scrape REMA 1000 kampanje sub-pages (structured HTML catalog pages).

    These pages contain <article> elements with product name (<h3>),
    campaign price and unit (<p>), and regular price info.
    """

    CAMPAIGN_URL = "https://www.rema.no/kampanjer/crazy-juletider/"
    STORE_NAME = "Rema 1000"
    MARKET = "rema-catalog-norway"

    def scrape(self) -> List[Dict[str, Any]]:
        soup = self.fetch_page(self.CAMPAIGN_URL)
        if not soup:
            return []

        products: List[Dict[str, Any]] = []
        # NOTE: REMA uses Tailwind arbitrary-value classes like `gap-(--section-gap-xxs)`
        # whose class attribute contains literal '(' / ')'. Those are INVALID as CSS
        # selectors (soupsieve raises SelectorSyntaxError), so we select plain
        # <article> elements and filter by structure instead of the fragile class string.
        articles = [a for a in soup.select('article') if a.select_one('h3')]
        print(f"  Found {len(articles)} artikler på {self.CAMPAIGN_URL}")

        for article in articles:
            try:
                # Name from <h3> heading (simple, robust selector)
                name_el = article.select_one('h3')
                name = self.clean_text(name_el.get_text(strip=True)) if name_el else ""
                if not name or not _name_is_plausible(name):
                    continue

                # Price info from the font-price element (class* avoids special chars)
                price_el = article.select_one('[class*="font-price"]')

                if not price_el:
                    continue

                # Extract price text. REMA's price badge concatenates, for a
                # discounted item, the old ("Før...") price, the öre-integer
                # (= round(price*100)) and the current price, e.g.
                #   "Før149,00" + "8900" + "89,00 kr"  ->  "Før149,00890089,00 kr"
                #   "990" + "9,90 kr"                ->  "9909,90 kr"
                #   "50"  + "5,00 kr"                ->  "505,00 kr"
                # The current price is the "<int>,<ore>" run immediately before
                # " kr"; its integer part is glued to the öre-integer, so we
                # recover the true value with recover_price() (which knows the
                # prefix must equal round(price*100)).
                price_text = price_el.get_text(strip=True).replace("\n", " ").replace("  ", " ")
                # Drop the strikethrough "Før..." was-price so its digits don't
                # bleed into the current-price run.  ("ø" is U+00F8, not "ö".)
                price_text = re.sub(r'F[\u00f8o]r?\s*\d{1,4},\d{2}', '', price_text, flags=re.I)

                # Grab the "<digits>,<ore> kr" run(s); the last one is the current price.
                price_runs = re.findall(r'(\d+),(\d{2})\s*kr', price_text)
                price = None
                if not price_runs:
                    # Fall back to the unit line ONLY if it carries a current
                    # price ("... kr") and not just a "Før..." was-price.
                    unit_p = article.select_one('p')
                    ptext = unit_p.get_text(strip=True) if unit_p else ""
                    if ptext and "kr" in ptext and not ptext.lower().startswith(("f\u00f8r", "för", "for")):
                        price_runs = re.findall(r'(\d+),(\d{2})\s*kr', ptext)
                price = None
                for int_part, ore in reversed(price_runs):
                    price = self._rema_parse_price(int_part, ore)
                    if price is not None and 1 <= price <= 99999:
                        break
                    price = None
                if price is None:
                    continue

                # Try to determine unit from text after 'kr'
                unit_match = re.search(
                    r'kr\s*\.?\s*(kg|st|l|piece|stk|liter)?', price_text
                )
                unit = unit_match.group(1) if unit_match else "per item"

                # Get URL if available
                link = article.select_one('a[href]')
                url = None
                if link and link.get('href'):
                    href = str(link.get('href'))
                    base = "https://www.rema.no"
                    url = base + href if href.startswith("/") else (href if href.startswith("http") else None)

                prod: Dict[str, Any] = {
                    "name": name,
                    "category": "kampanje",
                    "stores": [self.STORE_NAME],
                    "price": price,
                    "currency": "NOK",
                    "unit": unit,
                    "market": self.MARKET,
                }
                if url:
                    prod["url"] = url
                products.append(prod)

            except Exception as e:
                print(f"Warning: feilet på REMA-kampanje-artikkel: {e}")

        return products

    def _rema_parse_price(self, int_part: str, ore: str):
        """Recover a REMA campaign price from its concatenated display.

        REMA renders the campaign price as ``<öre-int><int-part>,<ore> kr``
        where ``öre-int = round(price * 100)``.  E.g. 89,00 kr shows as
        "8900" + "89,00" -> the DOM text is "890089,00 kr".  We recover the true
        value P such that ``str(round(P*100)) + str(int(P)) == int_part``.
        Clean (short) values are returned as-is.
        """
        try:
            ore_i = int(ore)
        except ValueError:
            return None
        # Clean value: short integer part, no öre-int glued on.
        if len(int_part) <= 3:
            v = int(int_part) + ore_i / 100.0
            return v if 0 < v <= 9999.99 else None
        # Concatenated: try each plausible integer-part length (1-3 digits).
        for k in range(1, 4):
            if len(int_part) < k + 1:
                continue
            ip_str = int_part[len(int_part) - k:]
            try:
                ip = int(ip_str)
            except ValueError:
                continue
            p = ip + ore_i / 100.0
            if p <= 0:
                continue
            # The leading digits must be the öre-integer = round(p * 100).
            if str(round(p * 100)) + str(ip) == int_part and p < 1000:
                return round(p, 2)
        return None


class CoopExtraCatalogScraper(PriceScraper):
    """Scrape Coop Extra kundeavis (image flipbook) via OCR.

    The kundeavis (https://kundeavis.coop.no/aviser/app/?id=2080) is a Swiper.js
    carousel of low-res JPEG page images with no structured HTML.  We download each
    page image and run OCR to recover product names + prices.

    OCR engine: RapidOCR (rapidocr-onnxruntime, pure-pip so it installs in CI with
    no system package / sudo).  Tesseract is used as a fallback if RapidOCR is not
    available.  The 350px source images make OCR noisy, so we use a spatial
    parser: price tokens (direct "39,90" or split "39"+"90") are paired with the
    nearest name block above them.
    """

    BASE_URL = "https://kundeavis.coop.no/aviser/app/"
    STORE_NAME = "Coop Extra"
    MARKET = "coop-extra-norway"
    # Image tiers under aviser/extra/<region>/<tier>/ost-<week>_NN.jpg
    IMAGE_BASE = "https://kundeavis.coop.no/aviser/extra/ost/350/ost-52_{}.jpg"

    # OCR / parsing tuning
    _SCALE = 3.2            # upscale low-res page images to aid OCR
    _PRICE_MIN = 1.0       # NOK
    _PRICE_MAX = 450.0     # grocery cap
    _NAME_CONF = 0.52
    _NAME_ABOVE = 190      # px (post-scale) window above a price for its name

    # Discount / unit / chrome tokens that are not product names.
    _JUNK_NAMES = set(
        """for før spar bonus gjelde gjeld tilbud pris kr ut med pr %
        stk gram l kg godjul juleuker juleuke 2026 2025 ko-mad lom 20-34 barmstr
        valgte coop extra coopextra super gjordt billig gjordet billigt
        prkg prstk prk pr stk sparkr forpris for forpris
        """.split()
    )

    def scrape(self, catalog_id: str = "2080", max_pages: int = 31) -> List[Dict[str, Any]]:
        url = f"{self.BASE_URL}?id={catalog_id}&grid=1&p=1"
        soup = self.fetch_page(url)

        # Discover page images (Swiper slides), fall back to the known 35-page
        # flipbook pattern if the app page yields none.
        img_urls: List[str] = []
        seen = set()
        if soup is not None:
            for img in soup.select("img[src]"):
                src = str(img.get("src") or "")
                if "aviser" in src and src.endswith((".jpg", ".jpeg")):
                    if src not in seen:
                        seen.add(src)
                        img_urls.append(src.split("?")[0])
        if not img_urls:
            print(f"  (app page gave no images; using flipbook pattern, id={catalog_id})")
            for n in range(1, max_pages + 1):
                img_urls.append(self.IMAGE_BASE.format(n))

        img_urls = img_urls[:max_pages]
        print(f"  OCR-ing {len(img_urls)} Coop Extra kundeavis pages ...")

        products: List[Dict[str, Any]] = []
        for idx, img_url in enumerate(img_urls):
            page_num = idx + 1
            print(f"  OCR page {page_num}/{len(img_urls)}: {img_url.split('/')[-1]}")
            page_products = self._ocr_catalog_page(img_url, page_num)
            products.extend(page_products)

        print(f"  Extracted {len(products)} products from Coop Extra kundeavis")
        return products

    # -- OCR ---------------------------------------------------------------
    def _ocr_catalog_page(self, img_url: str, page_num: int) -> List[Dict[str, Any]]:
        image = self._download_image(img_url)
        if image is None:
            return []
        blocks = self._ocr_blocks(image)
        if not blocks:
            return []
        return self._parse_ocr_blocks(blocks, page_num, img_url)

    def _download_image(self, url: str) -> Any:
        """Download an image and return a PIL Image (RGB), or None on error."""
        try:
            import urllib.request
            from PIL import Image as PILImage
            import io
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            return PILImage.open(io.BytesIO(data)).convert("RGB")
        except Exception as e:
            print(f"    Warning: failed to download {url}: {e}")
            return None

    def _ocr_blocks(self, image: Any) -> List[Dict[str, Any]]:
        """Run OCR and return a list of blocks {x,y,w,h,txt,conf,cx}.

        Prefers RapidOCR (no system deps); falls back to Tesseract with data.
        Returns [] if no engine is available.
        """
        arr = self._preprocess_image(image)
        if arr is None:
            return []
        blocks = self._ocr_with_rapid(arr)
        if blocks is not None:
            return blocks
        return self._ocr_with_tesseract(arr, image)

    def _preprocess_image(self, image: Any) -> Any:
        """Grayscale + upscale a PIL image to a numpy array for OCR."""
        try:
            import numpy as np
            from PIL import Image, ImageOps
            g = ImageOps.grayscale(image.convert("RGB"))
            g = g.resize((int(g.width * self._SCALE), int(g.height * self._SCALE)), Image.LANCZOS)
            return np.array(g)
        except Exception:
            return None

    def _ocr_with_rapid(self, arr: Any) -> Any:
        try:
            from rapidocr_onnxruntime import RapidOCR
            import numpy as np
        except Exception:
            return None
        if not hasattr(self, "_rapid_ocr"):
            try:
                self._rapid_ocr = RapidOCR()
            except Exception as e:
                print(f"    Warning: RapidOCR init failed: {e}")
                return None
        res, _ = self._rapid_ocr(np.array(arr))
        blocks = []
        for it in (res or []):
            if not (isinstance(it, (list, tuple)) and len(it) >= 3):
                continue
            box, txt, conf = it[0], str(it[1]), float(it[2])
            txt = txt.strip()
            if not txt:
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            blocks.append({
                "x": min(xs), "y": min(ys),
                "w": max(xs) - min(xs), "h": max(ys) - min(ys),
                "txt": txt, "conf": conf,
                "cx": (min(xs) + max(xs)) / 2,
            })
        return blocks

    def _ocr_with_tesseract(self, arr: Any, image: Any) -> List[Dict[str, Any]]:
        """Tesseract fallback: use image_to_data for bounding-box text lines."""
        try:
            import pytesseract
            from PIL import Image
        except Exception:
            print("    Warning: neither RapidOCR nor Tesseract available; skipping page.")
            return []
        pil = image if isinstance(image, Image.Image) else Image.fromarray(arr)
        data = pytesseract.image_to_data(pil, lang="nor", config="--oem 1 --psm 3")
        blocks = []
        rows = data.split("\n")
        header = rows[0].split("\t")
        for row in rows[1:]:
            cols = row.split("\t")
            if len(cols) < 12:
                continue
            txt = cols[11].strip()
            try:
                conf = float(cols[10])
            except Exception:
                continue
            if not txt or conf < 0.5:
                continue
            x, y, w, h = (int(cols[i]) for i in range(4))
            blocks.append({"x": x, "y": y, "w": w, "h": h, "txt": txt,
                           "conf": conf, "cx": x + w / 2})
        return blocks

    # -- Parsing -----------------------------------------------------------
    _PRICE_INT = re.compile(r"^\s*(\d{1,4})\s*$")
    _PRICE_DEC = re.compile(r"^\s*(\d{1,4})[.,](\d{1,2})\s*$")
    _HAS_WORD = re.compile(r"[A-Za-zÀ-ÿ]{2,}")

    def _is_name(self, b: Dict[str, Any]) -> bool:
        """Heuristic: is this OCR block a product name (not a price/label)?"""
        if b.get("conf", 0) < self._NAME_CONF:
            return False
        t = b["txt"]
        low = t.lower().strip()
        if not self._HAS_WORD.search(t) or len(low) < 3:
            return False
        # pure numbers / units / prices
        if re.fullmatch(r"[\d\s.,%/kr:()-]+", t):
            return False
        # multi-buy labels "3 for" / "3 for 2"
        if re.fullmatch(r"\d+\s*for(\s*\d+)?", low) or re.fullmatch(r"for\s*\d+", low):
            return False
        # slogans
        if "!" in low or low.startswith(("alt til", "alt til jul")):
            return False
        # discount / kr-labels glued to a word: "sparkr10.00", "forpris39.90", "prfr..."
        if re.search(r"spara?fr|kr\d+\b|\d+kr|forpris|foepr", low):
            return False
        # OCR garbage: long all-caps run with no spaces (e.g. "FERLETRIYAYORYCRACOTNAGS")
        core = low.replace(" ", "")
        if len(core) >= 14 and not core.isupper() and t == t.upper() and " " not in t:
            return False
        if low in self._JUNK_NAMES:
            return False
        return True

    def _parse_ocr_blocks(self, blocks: List[Dict[str, Any]], page_num: int,
                          source_url: str) -> List[Dict[str, Any]]:
        """Pair price tokens with the nearest name block above them."""
        # 1) detect prices
        prices: List[tuple] = []
        ints = [b for b in blocks if self._PRICE_INT.fullmatch(b["txt"])]

        for b in blocks:
            if self._PRICE_DEC.fullmatch(b["txt"]):
                v = float(b["txt"].replace(",", "."))
                if self._PRICE_MIN <= v <= self._PRICE_MAX:
                    prices.append((round(v, 2), b["cx"], b["y"] + b["h"] / 2, b["txt"]))

        # split integer + øre blocks: "39" + "90" -> 39,90
        for ib in ints:
            base = int(ib["txt"])
            if base < 1 or base > 449:
                continue
            best = None
            for ob in ints:
                if ob is ib:
                    continue
                ore = int(ob["txt"])
                if not (0 <= ore < 100):
                    continue
                dx = ob["x"] - (ib["x"] + ib["w"])
                if -50 <= dx <= ib["w"] * 1.6 and abs(ob["y"] - ib["y"]) <= max(30, ib["h"]):
                    if best is None or dx > best[0]:
                        best = (dx, ore)
            if best:
                p = round(base + best[1] / 100, 2)
                if self._PRICE_MIN <= p <= self._PRICE_MAX:
                    prices.append((p, ib["cx"], ib["y"] + ib["h"] / 2, f"{base},{best[1]:02d}"))

        # 2) candidate names
        names = [b for b in blocks if self._is_name(b)]
        products: List[Dict[str, Any]] = []
        seen = set()
        for price, px, py, label in prices:
            cands = []
            for n in names:
                gap = py - (n["y"] + n["h"])
                if -40 <= gap <= self._NAME_ABOVE:
                    cands.append((gap / 100 + abs(n["cx"] - px) / 300, n["txt"]))
            if not cands:
                continue
            cands.sort(key=lambda t: t[0])
            name = re.sub(r"[\d\s.,kr/%-]+$", "", cands[0][1]).strip()
            # drop OCR garbage that starts with stray punctuation
            name = re.sub(r"^[^A-Za-zÀ-ÿ]+", "", name).strip()
            low_name = name.lower()
            if low_name in ("parti", "partivare", ""):
                continue
            if not name or len(name) < 3:
                continue
            key = (name.lower(), price)
            if key in seen:
                continue
            seen.add(key)
            products.append({
                "name": name,
                "category": "kampanje",
                "stores": [self.STORE_NAME],
                "price": price,
                "currency": "NOK",
                "unit": "per item",
                "market": self.MARKET,
                "url": source_url,
            })
        return products


def main():
    parser = argparse.ArgumentParser(description='Scrape food prices and save to JSON')
    parser.add_argument('--output', default='data/prices.json', help='Output JSON file path')
    args = parser.parse_args()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Load existing data
    existing_data = load_existing_data(output_path)
    existing_norway = existing_data.get('norway', [])
    existing_sweden = existing_data.get('sweden', [])

    scraper = PriceScraper(headless=True)

    # Fetch Kassal product list for name matching (like svenskegrensen.no)
    print("Fetching Kassal product list for name matching...")
    kassal_fetcher = KassalProductFetcher()
    kassalProductNames = kassal_fetcher.fetch_product_names()

    all_products = {
        'last_updated': datetime.utcnow().isoformat(),
        'norway': [],
        'sweden': []
    }

    # Scrape from all sources
    print("Scraping rema.no (Norwegian grocery)...")
    rema_products = RemaScraper().scrape_category("https://www.rema.no/inspirasjon/sesong-og-matlyst/nyhetsvindu/")
    all_products['norway'].extend(rema_products)
    print(f"  Found {len(rema_products)} products from rema.no")

    # REMA 1000 kampanje sub-page (structured HTML catalog)
    print("Scraping Rema 1000 kampanje catalog...")
    rema_catalog = RemaCatalogScraper().scrape()
    all_products["norway"].extend(rema_catalog)
    print(f"  Found {len(rema_catalog)} products from REMA 1000 kampanja")

    print("Scraping meny.no (Norwegian grocery promotions)...")
    meny_products = MenyScraper().scrape_category("https://www.meny.no/kampanjer/")
    all_products['norway'].extend(meny_products)
    print(f"  Found {len(meny_products)} products from meny.no")

    # nordby.se's homepage lists DEALS across all categories (knitwear,
    # pharmacy, etc.) with promotion text that can't be parsed as prices and
    # yields junk product names.  Disabled until a real grocery category page
    # is found; curated Swedish entries in data/prices.json are preserved.
    # Kassal API chain prices: one shared catalog across Norwegian chains
    # (set KASSALAPP_TOKEN in repo secrets to enable).
    # Coop Extra kundeavis (image-based catalog - OCR required)
    print("Scraping Coop Extra kundeavis (OCR)...")
    coop_extra_scraper = CoopExtraCatalogScraper(headless=True)
    coop_extra_products = coop_extra_scraper.scrape(catalog_id="2080")
    all_products["norway"].extend(coop_extra_products)
    print(f"  Found {len(coop_extra_products)} products from Coop Extra kundeavis")

    print("Scraping kundeavisogtilbud.no weekly offers...")
    offer_sources = [
        ("naerbutikken", "Nærbutikken", "narbutikken-no", "narbutikken-offers.json"),
        ("coop-prix", "Coop Prix", "coop-prix-no", "coop-prix-offers.json"),
        ("coop-mega", "Coop Mega", "coop-mega-no", "coop-mega-offers.json"),
        ("matkroken", "Matkroken", "matkroken-no", "matkroken-offers.json"),
        ("coop-obs", "Coop Obs", "coop-obs-no", "coop-obs-offers.json"),
    ]
    for slug, store_name, market, cache_name in offer_sources:
        offer_products = KundeavisTilbudScraper(
            headless=True, slug=slug, store_name=store_name,
            market=market, cache_name=cache_name,
        ).scrape()
        all_products["norway"].extend(offer_products)
        print(f"  Found {len(offer_products)} products from {store_name} tilbud")

    print("Scraping Kassal API (chain prices)...")
    kassal_products = KassalApiScraper().scrape()
    all_products['norway'].extend(kassal_products)
    print(f"  Found {len(kassal_products)} products from Kassal API")

    print("Scraping nordbysupermarket.se (Nordby/Grensemat, Strömstad, Sweden)...")
    nordby_deals = NordbyDealsScraper().scrape_deals()
    all_products['sweden'].extend(nordby_deals)
    print(f"  Found {len(nordby_deals)} products from nordbysupermarket.se")

    # Coop SE: second Swedish source (per-st price + EAN + unit price).
    print("Scraping coop.se/handla/ (second Swedish source)...")
    coop_products = CoopScraper().scrape()
    all_products['sweden'].extend(coop_products)
    print(f"  Found {len(coop_products)} products from Coop")

    print("Skipping nordby.se (homepage is deals, not groceries)")

    print("Scraping coop.se (Coop active deals, Sweden)...")
    coop_deals = CoopDealsScraper().scrape_deals()
    all_products['sweden'].extend(coop_deals)
    print(f"  Found {len(coop_deals)} products from coop.se")

    # Targeted Coop product pages (JSON-LD) — stable per-product source
    coop = CoopDealsScraper()
    coop_jarlsberg = coop.scrape_product_page(
        "https://www.coop.se/handla/varor/ost/palaggsost/ovriga-ostar/jarlsberg-27-7331494124617/"
    )
    all_products['sweden'].extend(coop_jarlsberg)
    print(f"  Found {len(coop_jarlsberg)} products from coop.se Jarlsberg page")

    print("Scraping willys.se (Willys Swedish grocery)...")
    willy_products = WillyScraper().scrape_category("https://willys.se/")
    all_products['sweden'].extend(willy_products)
    print(f"  Found {len(willy_products)} products from willys.se homepage")

    # Targeted searches for key products not always on homepage
    willy_smor = WillyScraper().scrape_category("https://www.willys.se/sok?q=sm%C3%B6r")
    all_products['sweden'].extend(willy_smor)
    print(f"  Found {len(willy_smor)} products from willys.se 'smör' search")

    willy_energy = WillyScraper().scrape_category("https://www.willys.se/sok?q=energidryck")
    all_products['sweden'].extend(willy_energy)
    print(f"  Found {len(willy_energy)} products from willys.se 'energidryck' search")

    willy_redbull = WillyScraper().scrape_category("https://www.willys.se/sok?q=red+burn")
    all_products['sweden'].extend(willy_redbull)
    print(f"  Found {len(willy_redbull)} products from willys.se 'red bull' search")

    willy_ost = WillyScraper().scrape_category("https://www.willys.se/sok?q=ost")
    all_products['sweden'].extend(willy_ost)
    print(f"  Found {len(willy_ost)} products from willys.se 'ost' search")

    willy_jarlsberg = WillyScraper().scrape_category("https://www.willys.se/sok?q=jarlsberg")
    all_products['sweden'].extend(willy_jarlsberg)
    print(f"  Found {len(willy_jarlsberg)} products from willys.se 'jarlsberg' search")

    print("Scraping hemkop.se (Hemköp 'Alltid bra pris', Sweden)...")
    hemkop_products = HemkopScraper().scrape_deals()
    all_products['sweden'].extend(hemkop_products)
    print(f"  Found {len(hemkop_products)} products from hemkop.se")

    # Merge with existing data preserving history
    all_products['norway'] = merge_products(existing_norway, all_products['norway'], 'norway')
    all_products['sweden'] = merge_products(existing_sweden, all_products['sweden'], 'sweden')

    # Normalize all products: add quantity, unit_size, price_per_100ml/kg
    for country in ['norway', 'sweden']:
        for p in all_products[country]:
            normalize_product(p)

    # Curated product URLs override (keeps direct product pages instead of search fallbacks)
    CURATED_URLS = {
        'BRØDPOSE 6L': 'https://oda.com/no/products/5308-prima-lavpris-brodpose-6l/',
    }
    for country in ['norway', 'sweden']:
        for p in all_products[country]:
            if p.get('name') in CURATED_URLS:
                p['url'] = CURATED_URLS[p['name']]

    # Sort by price (lowest first)
    for country in ['norway', 'sweden']:
        all_products[country].sort(key=lambda x: (x.get('price') or float('inf'), x['name']))

    # Write output
    all_products['last_updated'] = datetime.utcnow().isoformat()
    print(f"Saving {len(all_products['norway'])} Norway products, {len(all_products['sweden'])} Sweden products...")
    with open(args.output, 'w', encoding='utf-8') as f:
        json.dump(all_products, f, indent=2, ensure_ascii=False)

    print(f"Saved to {args.output}")


if __name__ == '__main__':
    main()