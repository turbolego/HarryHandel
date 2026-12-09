"""Coop Extra Kundeavis catalog scraper.

Scrapes product prices from Coop Extra's weekly kundeavis (customer magazine),
which is an image-only Swiper.js flipbook. Requires OCR (Tesseract) to extract
text from page images.

Usage:
    CoopExtraCatalogScraper().scrape()
"""

import re
import io
from typing import List, Dict, Any
from PIL import Image
import pytesseract

from .main import PriceScraper, recover_price, _name_is_plausible


class CoopExtraCatalogScraper(PriceScraper):
    """Scrape Coop Extra kundeavis (image flipbook) via OCR."""

    BASE_URL = "https://kundeavis.coop.no/aviser/app/"
    STORE_NAME = "Coop Extra"
    MARKET = "coop-extra-norway"

    def scrape(self, catalog_id: str = "2165", max_pages: int = 35) -> List[Dict[str, Any]]:
        """Scrape Coop Extra kundeavis catalog.

        Args:
            catalog_id: The kundeavis id parameter (e.g. '2165' for uke 50).
            max_pages: Maximum number of pages to OCR.
        """
        url = f"{self.BASE_URL}?id={catalog_id}&grid=1&p=1"
        soup = self.fetch_page(url)
        if not soup:
            return []

        # Discover image URLs from swiper slides
        img_urls: List[str] = []
        seen = set()
        for img in soup.select("img[src]"):
            src = str(img.get("src") or "")
            if "aviser" in src and src.endswith((".jpg", ".jpeg")):
                if src not in seen:
                    seen.add(src)
                    img_urls.append(src)

        # Fallback: try to discover via data-src or style attributes
        if not img_urls:
            for el in soup.select("[data-src]"):
                src = str(el.get("data-src") or "")
                if "aviser" in src and src.endswith((".jpg", ".jpeg")):
                    if src not in seen:
                        seen.add(src)
                        img_urls.append(src)

        # Clean image URLs (remove query parameters)
        img_urls = [url.split('?')[0] for url in img_urls]
        
        print(f"  Found {len(img_urls)} kundeavis page images for id={catalog_id}")

        products: List[Dict[str, Any]] = []

        for idx, img_url in enumerate(img_urls[:max_pages]):
            try:
                page_num = idx + 1
                print(f"  OCR page {page_num}/{min(len(img_urls), max_pages)}: {img_url.split('/')[-1]}")

                # Download image
                image = self._download_image(img_url)
                if image is None:
                    continue

                # OCR the page
                text = pytesseract.image_to_string(image, lang="nor")
                if not text.strip():
                    # Fallback to English OCR
                    text = pytesseract.image_to_string(image, lang="eng")

                page_products = self._parse_ocr_page(text, page_num, img_url)
                products.extend(page_products)

            except Exception as e:
                print(f"Warning: OCR failed for page {idx + 1}: {e}")

        print(f"  Extracted {len(products)} products from Coop Extra kundeavis")
        return products

    def _download_image(self, url: str) -> Image.Image | None:
        """Download an image and return a PIL Image."""
        try:
            import urllib.request
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            return Image.open(io.BytesIO(data)).convert("RGB")
        except Exception as e:
            print(f"Warning: Failed to download {url}: {e}")
            return None

    def _parse_ocr_page(self, text: str, page_num: int, source_url: str) -> List[Dict[str, Any]]:
        """Parse OCR text to extract product name + price pairs."""
        products: List[Dict[str, Any]] = []

        # Normalize whitespace
        lines = [line.strip() for line in text.split("\n") if line.strip()]

        # Norwegian price pattern: "39,90 kr" or "39.90 kr" or just "39,90"
        price_pattern = re.compile(r"(\d[\d\s\.,]*)\s*(?:kr|NOK)?", re.IGNORECASE)

        for i, line in enumerate(lines):
            m = price_pattern.search(line)
            if not m:
                continue

            price_str = m.group(1).replace(" ", "").replace(".", "").replace(",", ".")
            try:
                price = float(price_str)
            except ValueError:
                continue

            price = recover_price(price)
            if price is None or price < 1 or price > 5000:
                continue

            # Product name: look at text around the price
            # Try the current line first, then previous/next lines
            name = ""
            search_range = range(max(0, i - 2), min(len(lines), i + 3))
            for j in search_range:
                candidate = lines[j]
                # Skip lines that are just prices or numbers
                if re.match(r"^[\d\s\.,kr\-]+$", candidate):
                    continue
                if len(candidate) < 2:
                    continue
                # Skip common non-product words
                skip_words = ["uten", "med", "pr", "kg", "stk", "liter", "før", "pris", "tilbud"]
                if candidate.lower().strip() in skip_words:
                    continue
                name = candidate
                break

            if not name:
                name = f"Produkt side {page_num}"

            # Clean up name
            name = re.sub(r"[\d\s\.,kr\-]+$", "", name).strip()
            if not name:
                name = f"Produkt side {page_num}"

            if not _name_is_plausible(name):
                continue

            prod: Dict[str, Any] = {
                "name": name,
                "category": "kampanje",
                "stores": [self.STORE_NAME],
                "price": price,
                "currency": "NOK",
                "unit": "per item",
                "market": self.MARKET,
                "url": source_url,
            }
            products.append(prod)

        return products
