
import json
import logging
import re
import time
import html
import math
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from telegram import send_message

ROOT = Path(__file__).resolve().parent
config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

LOG = logging.getLogger("radar")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

SEARCH_ERRORS = []

# PS5-zoekgebied: 25 km rond postcode 3370 (Boutersem).
PS5_CENTER_LAT = 50.8473461
PS5_CENTER_LON = 4.8336178052558
PS5_RADIUS_KM = 25


def norm(value):
    return re.sub(
        r"[^a-z0-9]+",
        " ",
        html.unescape(str(value or "")).lower()
    ).strip()


def model_match(text):
    text = norm(text)

    for model, terms in config["models"].items():
        for term in terms:
            term = norm(term)
            if term and term in text:
                return model

    return None


def get_listing_url(item):
    for key in ("vipUrl", "itemUrl", "url", "link"):
        value = item.get(key)

        if not isinstance(value, str):
            continue

        value = value.strip()

        if value.startswith("https://www.2dehands.be/v/"):
            return value

        if value.startswith("/v/"):
            return "https://www.2dehands.be" + value

    return None


def get_coordinates(value):
    """
    Zoekt latitude- en longitudevelden in de advertentiegegevens.
    Geeft None terug als er geen geldige coördinaten gevonden worden.
    """

    latitude = None
    longitude = None

    latitude_keys = {"latitude", "lat"}
    longitude_keys = {"longitude", "lon", "lng"}

    def scan(obj):
        nonlocal latitude, longitude

        if isinstance(obj, dict):
            for key, child in obj.items():
                key_normalized = str(key).lower()

                if key_normalized in latitude_keys:
                    try:
                        latitude = float(child)
                    except (TypeError, ValueError):
                        pass

                elif key_normalized in longitude_keys:
                    try:
                        longitude = float(child)
                    except (TypeError, ValueError):
                        pass

                if isinstance(child, (dict, list)):
                    scan(child)

        elif isinstance(obj, list):
            for child in obj:
                if isinstance(child, (dict, list)):
                    scan(child)

    scan(value)

    if latitude is None or longitude is None:
        return None

    if not (-90 <= latitude <= 90):
        return None

    if not (-180 <= longitude <= 180):
        return None

    if latitude == 0 and longitude == 0:
        return None

    return latitude, longitude


def distance_km(lat1, lon1, lat2, lon2):
    """Berekent de afstand tussen twee coördinaten met de haversine-formule."""

    earth_radius_km = 6371.0

    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad)
        * math.cos(lat2_rad)
        * math.sin(delta_lon / 2) ** 2
    )

    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return earth_radius_km * c


def search(term):
    params = [
        ("attributesByKey[]", "Language:nl-BE"),
        ("attributesByKey[]", "Language:fr-BE"),
        ("limit", "100"),
        ("offset", "0"),
        ("sortBy", "SORT_INDEX"),
        ("sortOrder", "DECREASING"),
        ("viewOptions", "list-view"),
        ("searchInTitleAndDescription", "true"),
        ("query", term)
    ]

    url = (
        "https://www.2dehands.be/lrp/api/search?"
        + urlencode(params)
    )

    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "nl-BE,nl;q=0.9,fr-BE;q=0.8",
            "Referer": "https://www.2dehands.be/"
        }
    )

    try:
        with urlopen(
            request,
            timeout=config.get("request_timeout_seconds", 20)
        ) as response:
            data = json.loads(
                response.read().decode("utf-8")
            )

        listings = data.get("listings")

        if not isinstance(listings, list):
            raise ValueError(
                "API-antwoord bevat geen geldige 'listings'-lijst"
            )

        results = []
        model_matches = 0
        missing_urls = 0
        invalid_items = 0
        unmatched = 0
        missing_url_examples = []
        ps5_outside_radius = 0
        ps5_missing_coordinates = 0

        for item in listings:
            if not isinstance(item, dict):
                invalid_items += 1
                continue

            title = (
                item.get("title")
                or item.get("name")
                or item.get("description")
                or ""
            )

            description = item.get("description", "")
            combined = f"{title} {description}"

            model = model_match(combined)

            if not model:
                unmatched += 1
                continue

            model_matches += 1
            listing_url = get_listing_url(item)

            if not listing_url:
                missing_urls += 1

                if len(missing_url_examples) < 3:
                    missing_url_examples.append({
                        "title": str(title)[:120],
                        "vipUrl": repr(item.get("vipUrl")),
                        "vipUrl_type": type(
                            item.get("vipUrl")
                        ).__name__,
                        "itemId": repr(item.get("itemId")),
                        "itemId_type": type(
                            item.get("itemId")
                        ).__name__
                    })

                continue

            # Sherpa: alleen advertenties uit zakelijke-goederen.
            # Alle andere modellen blijven ongewijzigd zoeken.
            if (
                model == "Sherpa"
                and not listing_url.startswith(
                    "https://www.2dehands.be/v/zakelijke-goederen/"
                )
            ):
                continue

            # PS5: alleen advertenties binnen 25 km van Boutersem.
            # Zonder coördinaten wordt de advertentie overgeslagen.
            if model == "PlayStation 5":
                coordinates = get_coordinates(item)

                if not coordinates:
                    ps5_missing_coordinates += 1
                    LOG.info(
                        "PS5 overgeslagen: geen coördinaten beschikbaar: %s",
                        str(title)[:120]
                    )
                    continue

                latitude, longitude = coordinates

                distance = distance_km(
                    PS5_CENTER_LAT,
                    PS5_CENTER_LON,
                    latitude,
                    longitude
                )

                if distance > PS5_RADIUS_KM:
                    ps5_outside_radius += 1
                    continue

                LOG.info(
                    "PS5 binnen straal: %.1f km - %s",
                    distance,
                    str(title)[:120]
                )

            results.append({
                "id": listing_url,
                "url": listing_url,
                "title": str(title)[:250],
                "site": "2dehands",
                "model": model
            })

        LOG.info(
            'Zoekterm "%s": API=%d, modelmatch=%d, zonder URL=%d, '
            'geen modelmatch=%d, ongeldige items=%d, bruikbaar=%d',
            term,
            len(listings),
            model_matches,
            missing_urls,
            unmatched,
            invalid_items,
            len(results)
        )

        if term in config["models"].get("PlayStation 5", []):
            LOG.info(
                "PS5-afstandsfilter: buiten straal=%d, "
                "zonder coördinaten=%d",
                ps5_outside_radius,
                ps5_missing_coordinates
            )

        for example in missing_url_examples:
            LOG.warning(
                "Modelmatch zonder advertentielink: %s",
                example
            )

        return results

    except Exception as error:
        message = f'2dehands / "{term}": {error}'
        SEARCH_ERRORS.append(message)
        LOG.warning("Zoekopdracht mislukt: %s", message)
        return []


def write_feed(items):
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")

    build_date = datetime.now(
        timezone.utc
    ).strftime("%a, %d %b %Y %H:%M:%S +0000")

    for tag, value in [
        ("title", config["feed_title"]),
        ("link", config["feed_link"]),
        ("description", config["feed_description"]),
        ("lastBuildDate", build_date)
    ]:
        ET.SubElement(channel, tag).text = value

    for item in items[:200]:
        node = ET.SubElement(channel, "item")

        ET.SubElement(node, "title").text = (
            f'[{item["model"]}] {item["title"]}'
        )

        ET.SubElement(node, "link").text = item["url"]

        ET.SubElement(
            node,
            "guid",
            isPermaLink="true"
        ).text = item["id"]

        ET.SubElement(node, "description").text = (
            f'{item["site"]} — {item["model"]}'
        )

        ET.SubElement(node, "pubDate").text = build_date

    ET.indent(rss, space="  ")

    feed_path = ROOT / config.get("feed_file", "feed.xml")

    ET.ElementTree(rss).write(
        feed_path,
        encoding="utf-8",
        xml_declaration=True
    )


def main():
    seen_path = ROOT / config.get("seen_file", "seen.json")

    try:
        seen_data = json.loads(
            seen_path.read_text(encoding="utf-8")
        )
        seen = set(seen_data.get("seen", []))

    except FileNotFoundError:
        seen = set()

    found = []

    terms = list(dict.fromkeys(
        term
        for model_terms in config["models"].values()
        for term in model_terms
    ))

    for term in terms:
        found.extend(search(term))

        time.sleep(
            config.get("delay_between_requests_seconds", 2)
        )

    # Veiligheidscontrole: bij een zoekfout blijven seen.json
    # en feed.xml ongewijzigd.
    if SEARCH_ERRORS:
        summary = (
            f"{len(SEARCH_ERRORS)} zoekopdracht(en) mislukt. "
            "seen.json en feed.xml blijven ongewijzigd."
        )

        LOG.error(summary)
        raise RuntimeError(summary)

    deduplicated = {
        item["url"]: item for item in found
    }

    items = list(deduplicated.values())

    new_items = [
        item for item in items
        if item["id"] not in seen
    ]

    if not seen:
        LOG.info(
            "Eerste run: %d links geregistreerd; "
            "geen meldingen verzonden.",
            len(items)
        )

    else:
        for item in new_items:
            send_message(
                "🔎 Nieuwe advertentie op 2dehands\n"
                f'Model: {item["model"]}\n'
                f'{item["title"]}\n'
                f'{item["url"]}'
            )

        LOG.info("%d nieuwe links", len(new_items))

    seen.update(item["id"] for item in items)

    seen_path.write_text(
        json.dumps(
            {"seen": sorted(seen)[-10000:]},
            indent=2
        ),
        encoding="utf-8"
    )

    write_feed(items)

    LOG.info(
        "Zoekronde klaar: %d advertenties gevonden.",
        len(items)
    )


if __name__ == "__main__":
    main()
