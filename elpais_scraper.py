"""
El Pais Opinion scraper.

Scrapes the first N articles from https://elpais.com/opinion/, translates the
headlines to English, counts repeated words across them, and can run the whole
thing on BrowserStack across 5 parallel desktop/mobile sessions.

    python elpais_scraper.py --mode local
    python elpais_scraper.py --mode browserstack
"""

import argparse
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests
from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.safari.options import Options as SafariOptions
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

# Windows consoles default to cp1252, which blows up on characters like the
# U+2011 non-breaking hyphen that show up in El Pais copy.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def load_env_file(path=ENV_FILE):
    """Load KEY=VALUE pairs from .env into os.environ.

    Real environment variables take precedence over the file.
    """
    if not os.path.isfile(path):
        return {}

    loaded = {}
    with open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and not os.environ.get(key):
                os.environ[key] = value
                loaded[key] = value
    return loaded


load_env_file()

# Treat unedited .env placeholders as unset, otherwise they reach the hub and
# fail with a confusing auth error.
PLACEHOLDER_MARKERS = ("your_", "_here", "changeme", "xxx")


def is_configured(value):
    if not value or not value.strip():
        return False
    lowered = value.strip().lower()
    return not any(marker in lowered for marker in PLACEHOLDER_MARKERS)


BROWSERSTACK_USERNAME = os.environ.get("BROWSERSTACK_USERNAME", "")
BROWSERSTACK_ACCESS_KEY = os.environ.get("BROWSERSTACK_ACCESS_KEY", "")
BROWSERSTACK_HUB = "https://{user}:{key}@hub-cloud.browserstack.com/wd/hub"

# RapidAPI when a key is set, otherwise Google's public endpoint (no key).
RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "")
RAPIDAPI_URL = "https://rapid-translate-multi-traduction.p.rapidapi.com/t"
RAPIDAPI_HOST = "rapid-translate-multi-traduction.p.rapidapi.com"
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"

OPINION_URL = "https://elpais.com/opinion/"
NUM_ARTICLES = 5
IMAGE_ROOT = "cover_images"
PAGE_TIMEOUT = 30
REMOTE_PAGE_TIMEOUT = 60  # real devices are slower to warm up than local Chrome

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Keeps output from 5 concurrent sessions from interleaving.
_print_lock = threading.Lock()


def log(message):
    with _print_lock:
        print(message, flush=True)


def build_local_driver():
    """Headless Chrome pinned to Spanish locale."""
    options = ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--lang=es-ES")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_experimental_option("prefs", {"intl.accept_languages": "es-ES,es"})
    return webdriver.Chrome(options=options)


def dismiss_cookie_banner(driver):
    """Close the Didomi consent modal, which blocks clicks in some regions."""
    selectors = [
        "#didomi-notice-agree-button",
        "button#didomi-notice-agree-button",
        ".didomi-continue-without-agreeing",
        "button[aria-label='Aceptar']",
    ]
    for selector in selectors:
        try:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                if element.is_displayed():
                    element.click()
                    return True
        except WebDriverException:
            continue
    return False


def verify_spanish(driver, label=""):
    """Check <html lang> to confirm we got the Spanish edition, not a
    geo-redirect to the English one."""
    lang = (driver.find_element(By.TAG_NAME, "html").get_attribute("lang") or "").lower()
    is_spanish = lang.startswith("es")
    prefix = f"[{label}] " if label else ""
    if is_spanish:
        log(f"{prefix}Language check PASSED - <html lang='{lang}'>, URL: {driver.current_url}")
    else:
        log(f"{prefix}Language check FAILED - expected 'es*', got '{lang}'")
    return is_spanish


def collect_article_links(driver, max_articles, timeout=PAGE_TIMEOUT, attempts=3):
    """Return the first N article URLs from the Opinion landing page.

    Targets the headline anchor rather than the card's first <a>, which is the
    section kicker (/opinion/editoriales/). Retried because the landing page is
    the first thing to get rate limited when sessions run in parallel.
    """
    for attempt in range(1, attempts + 1):
        try:
            driver.get(OPINION_URL)
            WebDriverWait(driver, timeout).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "article"))
            )
            break
        except (TimeoutException, WebDriverException):
            if attempt == attempts:
                raise
            log(f"  ! Opinion landing page attempt {attempt}/{attempts} not ready, retrying...")
            time.sleep(5 * attempt)

    dismiss_cookie_banner(driver)

    links, seen = [], set()
    anchors = driver.find_elements(By.CSS_SELECTOR, "article h2 a[href]")
    for anchor in anchors:
        href = anchor.get_attribute("href")
        # Real article URLs are dated: /opinion/2026-07-28/slug.html
        if not href or href in seen:
            continue
        if not re.search(r"/\d{4}-\d{2}-\d{2}/", href):
            continue
        seen.add(href)
        links.append(href)
        if len(links) == max_articles:
            break
    return links


# Standard articles use <p>. Photo galleries have none, and keep their text in
# the standfirst and figcaptions.
BODY_SELECTORS = ("article p", ".a_c p", ".a_st, article figcaption")


def _article_body_ready(driver):
    """Wait for the headline plus real body text.

    <h1> alone isn't enough: the body hydrates after load, so nodes sit in the
    DOM with empty text for a moment.
    """
    try:
        headings = driver.find_elements(By.TAG_NAME, "h1")
        if not headings or not (headings[0].get_attribute("textContent") or "").strip():
            return False
        for selector in BODY_SELECTORS:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                if (element.get_attribute("textContent") or "").strip():
                    return True
    except WebDriverException:
        return False
    return False


# Subscription boilerplate spliced into premium article bodies. Stripping it
# also tells us the body is truncated, which gets recorded on the article.
PAYWALL_MARKERS = (
    "suscríbete para leer sin límites",
    "suscríbete para seguir leyendo",
    "sigue leyendo",
    "lee sin límites",
    "regístrate gratis para seguir leyendo",
    "o suscríbete",
)
CTA_MAX_LENGTH = 120


def strip_paywall_boilerplate(blocks):
    """Remove subscription CTAs from body blocks, returning (blocks, paywalled).

    The CTA is sometimes spliced mid-word into a real paragraph, so short
    CTA-only blocks are dropped whole while longer ones keep their prose and
    lose just the phrase.
    """
    cleaned, paywalled = [], False
    for text in blocks:
        lowered = text.lower()
        marker = next((m for m in PAYWALL_MARKERS if m in lowered), None)
        if marker is None:
            cleaned.append(text)
            continue

        paywalled = True
        if len(text) <= CTA_MAX_LENGTH:
            continue  # the whole block is the CTA

        start = lowered.find(marker)
        remainder = (text[:start] + text[start + len(marker):]).strip()
        if remainder:
            cleaned.append(remainder)
    return cleaned, paywalled


def _element_text(element):
    """Rendered text, falling back to textContent for unpainted nodes."""
    text = (element.text or "").strip()
    if not text:
        text = (element.get_attribute("textContent") or "").strip()
    return text


def scrape_article(driver, url, index, image_dir, attempts=3, timeout=PAGE_TIMEOUT):
    """Pull title, body text and cover image from one article.

    Retried because rapid sequential requests sometimes get an anti-bot
    interstitial instead of the article (no <h1>, title just 'elpais.com').
    """
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            driver.get(url)
            WebDriverWait(driver, timeout).until(_article_body_ready)
            break
        except (TimeoutException, WebDriverException) as exc:
            last_error = exc
            if attempt == attempts:
                raise
            log(f"  ! Article {index} attempt {attempt}/{attempts} not ready, retrying...")
            time.sleep(3 * attempt)

    title = _element_text(driver.find_element(By.TAG_NAME, "h1"))

    content, paywalled = "", False
    for selector in BODY_SELECTORS:
        elements = driver.find_elements(By.CSS_SELECTOR, selector)
        blocks = [text for text in (_element_text(e) for e in elements) if text]
        if blocks:
            blocks, paywalled = strip_paywall_boilerplate(blocks)
            content = "\n".join(blocks)
            break

    image_url, image_path = None, None
    try:
        image_url = driver.find_element(
            By.CSS_SELECTOR, "article figure img"
        ).get_attribute("src")
    except NoSuchElementException:
        image_url = None
    if image_url:
        image_path = download_image(image_url, index, image_dir, referer=url)

    return {
        "index": index,
        "url": url,
        "title": title,
        "content": content,
        "paywalled": paywalled,
        "image_url": image_url,
        "image_path": image_path,
    }


def download_image(url, index, image_dir, referer=OPINION_URL):
    """Save an article cover image.

    Image URLs carry query strings and mixed-case extensions, so the type comes
    from the path first and the Content-Type header second.
    """
    os.makedirs(image_dir, exist_ok=True)
    headers = {"User-Agent": BROWSER_UA, "Referer": referer}
    try:
        response = requests.get(url, headers=headers, timeout=20)
        response.raise_for_status()

        extension = os.path.splitext(urlparse(url).path)[1].lower()
        if extension not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
            extension = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/webp": ".webp",
                "image/gif": ".gif",
            }.get(content_type, ".jpg")

        path = os.path.join(image_dir, f"article_{index}_cover{extension}")
        with open(path, "wb") as handle:
            handle.write(response.content)
        return path
    except requests.RequestException as exc:
        log(f"  ! Cover image download failed for article {index}: {exc}")
        return None


def scrape_opinion_section(driver, max_articles, image_dir, label="", timeout=PAGE_TIMEOUT):
    """Full scrape: verify Spanish, collect links, fetch each article."""
    articles = []
    links = collect_article_links(driver, max_articles, timeout)
    verify_spanish(driver, label)
    if not links:
        log(f"[{label}] No article links found on the Opinion page.")
        return articles

    for index, link in enumerate(links, start=1):
        try:
            articles.append(scrape_article(driver, link, index, image_dir, timeout=timeout))
            log(f"[{label}] Article {index}/{len(links)} scraped.")
        except (TimeoutException, WebDriverException) as exc:
            log(f"[{label}] Article {index} failed ({link}): {type(exc).__name__}")
        # Pacing: hammering the site triggers the anti-bot interstitial.
        if index < len(links):
            time.sleep(2)
    return articles


def print_articles_spanish(articles):
    print("\n" + "=" * 74)
    print("ARTICLES (SPANISH)")
    print("=" * 74)
    for article in articles:
        print(f"\n--- Article {article['index']} ---")
        print(f"URL     : {article['url']}")
        print(f"Title   : {article['title']}")
        print(f"Image   : {article['image_path'] or 'no cover image found'}")
        if article.get("paywalled"):
            print("Note    : premium article - body is partial (paywall CTA stripped)")
        print("Content :")
        print(article["content"] or "(no body text extracted)")


def translate_via_rapidapi(text, source, target):
    headers = {
        "content-type": "application/json",
        "X-RapidAPI-Key": RAPIDAPI_KEY,
        "X-RapidAPI-Host": RAPIDAPI_HOST,
    }
    payload = {"from": source, "to": target, "q": text}
    response = requests.post(RAPIDAPI_URL, json=payload, headers=headers, timeout=20)
    response.raise_for_status()
    data = response.json()
    if isinstance(data, list) and data:
        return str(data[0]).strip()
    if isinstance(data, dict):
        for key in ("translated_text", "translation", "text"):
            if key in data:
                return str(data[key]).strip()
    return str(data).strip()


def translate_via_google(text, source, target):
    """Google Translate's public endpoint, no API key needed."""
    params = {"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text}
    response = requests.get(
        GOOGLE_TRANSLATE_URL, params=params, headers={"User-Agent": BROWSER_UA}, timeout=20
    )
    response.raise_for_status()
    data = response.json()
    # Shape: [[["translated","original",...], ...], ...]
    return "".join(segment[0] for segment in data[0] if segment and segment[0]).strip()


def translate_text(text, source="es", target="en"):
    """RapidAPI when configured, otherwise Google.

    Returns the original string if every provider fails, so a third-party
    outage doesn't kill the run.
    """
    if not text:
        return ""

    providers = []
    if RAPIDAPI_KEY:
        providers.append(("RapidAPI", translate_via_rapidapi))
    providers.append(("Google", translate_via_google))

    for name, provider in providers:
        try:
            result = provider(text, source, target)
            if result:
                return result
        except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
            log(f"  ! {name} translation failed for {text[:40]!r}: {exc}")
    log(f"  ! All translation providers failed; keeping original: {text[:40]!r}")
    return text


def translate_headers(articles):
    print("\n" + "=" * 74)
    print("TRANSLATED HEADERS (ES -> EN)")
    print("=" * 74)
    provider = "RapidAPI Rapid Translate Multi Traduction" if RAPIDAPI_KEY else "Google Translate"
    print(f"Provider: {provider}\n")
    for article in articles:
        article["translated_title"] = translate_text(article["title"])
        print(f"[{article['index']}] ES: {article['title']}")
        print(f"    EN: {article['translated_title']}\n")
    return articles


STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "on", "and", "or", "is", "are", "for",
    "with", "at", "by", "from", "that", "this", "it", "as", "be", "s",
}


def analyze_repeated_words(articles, threshold=2, filter_stopwords=False):
    """Words occurring more than `threshold` times across the translated headers."""
    words = []
    for article in articles:
        found = re.findall(r"[a-zA-Z']+", article.get("translated_title", "").lower())
        words.extend(w.strip("'") for w in found if w.strip("'"))
    if filter_stopwords:
        words = [w for w in words if w not in STOPWORDS]

    counts = Counter(words)
    repeated = {w: c for w, c in counts.items() if c > threshold}

    print("\n" + "=" * 74)
    print(f"REPEATED WORDS ACROSS TRANSLATED HEADERS (occurring more than {threshold} times)")
    if filter_stopwords:
        print("(common English stopwords excluded)")
    print("=" * 74)
    if repeated:
        for word, count in sorted(repeated.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {word:<20} {count}")
    else:
        print("  No word appeared more than twice across the translated headers.")
    return repeated


BROWSERSTACK_CAPABILITIES = [
    {
        "name": "Chrome-Windows11",
        "browser": "chrome",
        "bstack:options": {"os": "Windows", "osVersion": "11"},
        "browserName": "Chrome",
        "browserVersion": "latest",
    },
    {
        "name": "Firefox-Windows10",
        "browser": "firefox",
        "bstack:options": {"os": "Windows", "osVersion": "10"},
        "browserName": "Firefox",
        "browserVersion": "latest",
    },
    {
        "name": "Safari-macOSSonoma",
        "browser": "safari",
        "bstack:options": {"os": "OS X", "osVersion": "Sonoma"},
        "browserName": "Safari",
        # Sonoma pairs with 17.3. Other versions fail with "Could not start
        # Browser / Emulator" - check api.browserstack.com/automate/browsers.json
        "browserVersion": "17.3",
    },
    {
        "name": "Chrome-GalaxyS23",
        "browser": "chrome",
        "bstack:options": {
            "deviceName": "Samsung Galaxy S23",
            "osVersion": "13.0",
            "realMobile": "true",
        },
        "browserName": "chrome",
    },
    {
        "name": "Safari-iPhone15",
        "browser": "safari",
        "bstack:options": {
            "deviceName": "iPhone 15",
            "osVersion": "17",
            "realMobile": "true",
        },
        "browserName": "safari",
    },
]

OPTIONS_BY_BROWSER = {
    "chrome": ChromeOptions,
    "firefox": FirefoxOptions,
    "safari": SafariOptions,
}


def build_remote_options(capability, build_name):
    """Build the Options object for a capability.

    Each browser needs its own class: ChromeOptions on a Firefox or Safari
    session injects goog:chromeOptions, which those sessions reject.
    """
    options_class = OPTIONS_BY_BROWSER.get(capability["browser"], ChromeOptions)
    options = options_class()

    bstack_options = dict(capability["bstack:options"])
    bstack_options.update(
        {
            "sessionName": f"ElPais-Opinion-{capability['name']}",
            "buildName": build_name,
            "projectName": "El Pais Opinion Scraper",
            "seleniumVersion": "4.20.0",
        }
    )
    options.set_capability("bstack:options", bstack_options)
    options.set_capability("browserName", capability["browserName"])
    if capability.get("browserVersion"):
        options.set_capability("browserVersion", capability["browserVersion"])
    return options


def mark_session_status(driver, status, reason):
    """Report pass/fail to the BrowserStack Automate dashboard."""
    payload = json.dumps(
        {"action": "setSessionStatus", "arguments": {"status": status, "reason": reason[:255]}}
    )
    try:
        driver.execute_script(f"browserstack_executor: {payload}")
    except WebDriverException:
        pass


def run_on_browserstack(capability, thread_id, max_articles, build_name):
    """Run the complete scrape pipeline inside a single BrowserStack session."""
    label = f"T{thread_id}:{capability['name']}"
    hub = BROWSERSTACK_HUB.format(
        user=BROWSERSTACK_USERNAME, key=BROWSERSTACK_ACCESS_KEY
    )
    image_dir = os.path.join(IMAGE_ROOT, capability["name"])

    # Stagger the starts. Five sessions hitting elpais.com from datacenter IPs
    # at the same instant trips its rate limiting; they still overlap.
    time.sleep((thread_id - 1) * 4)

    log(f"[{label}] Starting session...")
    driver = None
    try:
        driver = webdriver.Remote(
            command_executor=hub, options=build_remote_options(capability, build_name)
        )
        driver.set_page_load_timeout(120)

        articles = scrape_opinion_section(
            driver, max_articles, image_dir, label, timeout=REMOTE_PAGE_TIMEOUT
        )
        spanish_ok = verify_spanish(driver, label) if articles else False

        titles = [a["title"] for a in articles]
        log(f"[{label}] Scraped {len(articles)} articles: {titles}")

        passed = len(articles) == max_articles and all(a["title"] for a in articles)
        reason = (
            f"Scraped {len(articles)}/{max_articles} Opinion articles in Spanish"
            if passed
            else f"Only scraped {len(articles)}/{max_articles} articles"
        )
        mark_session_status(driver, "passed" if passed else "failed", reason)

        return {
            "thread": thread_id,
            "environment": capability["name"],
            "status": "passed" if passed else "failed",
            "articles_scraped": len(articles),
            "spanish_verified": spanish_ok,
            "titles": titles,
        }
    except Exception as exc:  # one bad session shouldn't take down the pool
        log(f"[{label}] ERROR: {type(exc).__name__}: {exc}")
        if driver:
            mark_session_status(driver, "failed", f"{type(exc).__name__}: {exc}")
        return {
            "thread": thread_id,
            "environment": capability["name"],
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if driver:
            try:
                driver.quit()
            except WebDriverException:
                pass


def run_cross_browser_tests(max_articles):
    build_name = f"ElPais-{os.getpid()}"
    results = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [
            pool.submit(run_on_browserstack, cap, i, max_articles, build_name)
            for i, cap in enumerate(BROWSERSTACK_CAPABILITIES, start=1)
        ]
        for future in as_completed(futures):
            results.append(future.result())

    results.sort(key=lambda r: r["thread"])
    print("\n" + "=" * 74)
    print("BROWSERSTACK RESULTS (5 PARALLEL SESSIONS)")
    print("=" * 74)
    for result in results:
        line = f"  [{result['status'].upper():<6}] {result['environment']:<22}"
        if result["status"] == "error":
            print(f"{line} {result['error']}")
        else:
            print(f"{line} articles={result['articles_scraped']} spanish={result['spanish_verified']}")
    return results


def run_local(max_articles, filter_stopwords):
    print("=" * 74)
    print("LOCAL RUN - El Pais Opinion section")
    print("=" * 74)

    driver = build_local_driver()
    try:
        articles = scrape_opinion_section(driver, max_articles, IMAGE_ROOT, "local")
    finally:
        driver.quit()

    if not articles:
        print("No articles scraped - aborting.")
        return 1

    print_articles_spanish(articles)
    translate_headers(articles)
    repeated = analyze_repeated_words(articles, filter_stopwords=filter_stopwords)

    with open("results.json", "w", encoding="utf-8") as handle:
        json.dump(
            {"articles": articles, "repeated_words": repeated},
            handle,
            ensure_ascii=False,
            indent=2,
        )
    print(f"\nSaved structured output to results.json and images to {IMAGE_ROOT}/")
    return 0


def main():
    parser = argparse.ArgumentParser(description="El Pais Opinion scraper")
    parser.add_argument(
        "--mode",
        choices=["local", "browserstack"],
        default="local",
        help="Run locally in headless Chrome, or across 5 parallel BrowserStack sessions.",
    )
    parser.add_argument("--articles", type=int, default=NUM_ARTICLES, help="Articles to scrape (default 5).")
    parser.add_argument(
        "--filter-stopwords",
        action="store_true",
        help="Exclude common English stopwords from the repeated-word analysis.",
    )
    args = parser.parse_args()

    if args.mode == "local":
        return run_local(args.articles, args.filter_stopwords)

    missing = [
        name
        for name, value in (
            ("BROWSERSTACK_USERNAME", BROWSERSTACK_USERNAME),
            ("BROWSERSTACK_ACCESS_KEY", BROWSERSTACK_ACCESS_KEY),
        )
        if not is_configured(value)
    ]
    if missing:
        print(
            f"Missing BrowserStack credentials: {', '.join(missing)}\n"
            "Set them in .env (copy .env.example to .env and fill it in), or export them:\n"
            "  PowerShell:  $env:BROWSERSTACK_USERNAME='...'; $env:BROWSERSTACK_ACCESS_KEY='...'\n"
            "  bash:        export BROWSERSTACK_USERNAME=... BROWSERSTACK_ACCESS_KEY=..."
        )
        return 2

    results = run_cross_browser_tests(args.articles)

    # Translate and analyse using titles from the first session that succeeded.
    successful = [r for r in results if r.get("titles")]
    if successful:
        articles = [
            {"index": i, "title": t, "translated_title": ""}
            for i, t in enumerate(successful[0]["titles"], start=1)
        ]
        translate_headers(articles)
        analyze_repeated_words(articles, filter_stopwords=args.filter_stopwords)

    with open("browserstack_results.json", "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=2)
    print("\nSaved BrowserStack summary to browserstack_results.json")

    return 0 if all(r["status"] == "passed" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
