# El País Opinion Scraper

A Selenium script that scrapes the Opinion section of
[El País](https://elpais.com/opinion/), translates the headlines to English,
runs a word-frequency count over them, and executes the whole thing on
BrowserStack across five parallel desktop and mobile sessions.

## What it does

1. Opens El País with Chrome pinned to `es-ES` and confirms the Spanish edition
   was actually served, by checking `<html lang>`.
2. Scrapes the first 5 Opinion articles — title, body text and cover image
   (saved to `cover_images/`).
3. Translates each headline from Spanish to English.
4. Prints any word appearing more than twice across the 5 translated headlines.
5. Repeats the whole pipeline on BrowserStack in 5 parallel threads.

## Setup

```bash
python -m venv venv
venv\Scripts\activate          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
```

Chrome is needed for local runs. Selenium Manager resolves ChromeDriver
automatically, so there's no separate driver install.

### Credentials

Copy the template and fill it in:

```bash
cp .env.example .env           # PowerShell: Copy-Item .env.example .env
```

```ini
BROWSERSTACK_USERNAME=your_username
BROWSERSTACK_ACCESS_KEY=your_access_key
RAPIDAPI_KEY=
```

`.env` is git-ignored. Environment variables take precedence over it if you'd
rather export them, which is what makes CI overrides work. Your access key is
under Account & Profile → Settings → Authentication & Security on BrowserStack.

`RAPIDAPI_KEY` is optional. With it, translation goes through the RapidAPI
*Rapid Translate Multi Traduction* endpoint; without it, it falls back to
Google's public endpoint, which needs no key.

## Usage

```bash
python elpais_scraper.py --mode local
python elpais_scraper.py --mode browserstack
python elpais_scraper.py --mode local --articles 5 --filter-stopwords
```

| Flag | Default | Purpose |
|---|---|---|
| `--mode` | `local` | `local` or `browserstack` |
| `--articles` | `5` | How many articles to scrape |
| `--filter-stopwords` | off | Drop common English stopwords from the word count |

Results land in `results.json` (local) and `browserstack_results.json`, with
images under `cover_images/`. Exit codes: `0` all passed, `1` something failed,
`2` credentials missing.

## BrowserStack matrix

Five sessions run at once through `ThreadPoolExecutor(max_workers=5)`, each
running the full scrape independently and reporting its verdict to the Automate
dashboard via `browserstack_executor: setSessionStatus`.

| # | Browser | Platform |
|---|---------|----------|
| 1 | Chrome `latest` | Windows 11 |
| 2 | Firefox `latest` | Windows 10 |
| 3 | Safari 17.3 | macOS Sonoma |
| 4 | Chrome | Samsung Galaxy S23 (real device) |
| 5 | Safari | iPhone 15 (real device) |

```
  [PASSED] Chrome-Windows11       articles=5 spanish=True
  [PASSED] Firefox-Windows10      articles=5 spanish=True
  [PASSED] Safari-macOSSonoma     articles=5 spanish=True
  [PASSED] Chrome-GalaxyS23       articles=5 spanish=True
  [PASSED] Safari-iPhone15        articles=5 spanish=True
```

Two things to know if you edit the matrix. Capability values have to match
BrowserStack's catalog exactly — `Safari 17.0` on Sonoma isn't a real pairing
and fails with the unhelpful `Could not start Browser / Emulator`; check
`api.browserstack.com/automate/browsers.json` rather than guessing a version.
And parallel load trips El País's rate limiting, so session starts are
staggered and the landing page load is retried.

## Tests

```bash
python test_analysis.py
```

Twelve unit tests over the word counting and paywall stripping. Both are worth
pinning offline: the headlines change daily and often share no repeated word,
and the paywall appears intermittently, so a live run doesn't reliably exercise
either path.

## Notes

Things the live site forces, which aren't obvious from the code alone:

- Each Opinion card's first `<a>` is the section kicker, not the article, so
  links come from the headline anchor and are filtered on a dated URL path.
- The article body hydrates after load. Waiting on `<h1>` isn't enough —
  paragraphs sit in the DOM with empty text, so the wait polls for real body
  text and extraction falls back to `textContent`.
- Photo-gallery pieces have no `<p>` tags at all; their text is in the
  standfirst and figcaptions, hence the selector chain.
- Loading articles back to back gets you an anti-bot interstitial, so requests
  are paced and retried.
- Cover image URLs carry query strings and mixed-case extensions
  (`.JPG?auth=...`), so the type comes from the path and Content-Type rather
  than a substring check.

## Limitations

- Premium articles are served truncated to anonymous readers, with a
  subscription CTA spliced into the text, sometimes mid-word. That boilerplate
  is stripped and the article is marked `"paywalled": true` so a partial body
  isn't mistaken for a complete one. The rest isn't retrievable without a
  subscription.
- Selectors track El País's current markup and would need updating after a
  redesign.
- Standard articles and photo galleries are handled; other formats such as
  video posts or live blogs aren't specifically covered and would be skipped
  after retries rather than failing silently.
- The keyless translation fallback is an unofficial endpoint. If it rate
  limits, translation degrades to returning the original Spanish and logs a
  warning. Set `RAPIDAPI_KEY` to avoid that.
