"""
Unit tests for the text-processing steps. No network or browser needed.

    python test_analysis.py
"""

import unittest

from elpais_scraper import analyze_repeated_words, strip_paywall_boilerplate

HEADERS = [
    "Spain debates the housing crisis",
    "The housing crisis deepens in Spain",
    "Housing policy and the crisis of trust",
    "A crisis of leadership",
    "Spain and Europe",
]


def as_articles(titles):
    return [{"index": i, "translated_title": t} for i, t in enumerate(titles, start=1)]


class RepeatedWordAnalysisTests(unittest.TestCase):
    def test_counts_words_appearing_more_than_twice(self):
        result = analyze_repeated_words(as_articles(HEADERS))
        self.assertEqual(result, {"crisis": 4, "housing": 3, "spain": 3, "the": 3})

    def test_excludes_words_appearing_exactly_twice(self):
        """'More than twice' means a 2x word must not be reported."""
        result = analyze_repeated_words(as_articles(HEADERS))
        self.assertNotIn("of", result)   # appears twice
        self.assertNotIn("and", result)  # appears twice

    def test_is_case_insensitive(self):
        result = analyze_repeated_words(as_articles(["Crisis crisis", "CRISIS", "cRiSiS"]))
        self.assertEqual(result["crisis"], 4)

    def test_strips_punctuation_and_quotes(self):
        result = analyze_repeated_words(
            as_articles(["'Priority', priority!", "Priority: again", "the priority."])
        )
        self.assertEqual(result["priority"], 4)

    def test_optional_stopword_filtering(self):
        result = analyze_repeated_words(as_articles(HEADERS), filter_stopwords=True)
        self.assertEqual(result, {"crisis": 4, "housing": 3, "spain": 3})
        self.assertNotIn("the", result)

    def test_no_repeats_returns_empty(self):
        result = analyze_repeated_words(as_articles(["Alpha beta", "Gamma delta"]))
        self.assertEqual(result, {})

    def test_ignores_untranslated_or_missing_titles(self):
        articles = [{"index": 1}, {"index": 2, "translated_title": ""}]
        self.assertEqual(analyze_repeated_words(articles), {})


class PaywallStrippingTests(unittest.TestCase):
    """The CTA appears intermittently and can't be triggered on demand, so
    these run against captured shapes."""

    def test_clean_article_is_untouched(self):
        blocks = ["First paragraph.", "Second paragraph."]
        cleaned, paywalled = strip_paywall_boilerplate(blocks)
        self.assertEqual(cleaned, blocks)
        self.assertFalse(paywalled)

    def test_drops_standalone_cta_block_and_flags_it(self):
        blocks = [
            "Los precios del mercado inmobiliario amenazan la equidad.",
            "O suscríbete para leer sin límites",
            "gios mayores se han convertido en un elemento distorsionador.",
        ]
        cleaned, paywalled = strip_paywall_boilerplate(blocks)
        self.assertTrue(paywalled)
        self.assertEqual(len(cleaned), 2)
        self.assertNotIn("suscríbete", " ".join(cleaned).lower())

    def test_keeps_real_paragraph_that_contains_the_phrase(self):
        """A long block is article text: cut the CTA, keep the prose."""
        long_text = (
            "La incorporación a las aulas universitarias españolas vivió su gran "
            "eclosión a finales del siglo pasado y la población estudiantil se "
            "duplicó en apenas dos décadas hasta superar el millón y medio. "
            "Sigue leyendo y la realidad de los estudiantes matriculados en una "
            "provincia distinta a la del domicilio familiar sigue empeorando."
        )
        cleaned, paywalled = strip_paywall_boilerplate([long_text])
        self.assertTrue(paywalled)
        self.assertEqual(len(cleaned), 1)
        self.assertNotIn("sigue leyendo", cleaned[0].lower())
        self.assertIn("aulas universitarias", cleaned[0])
        self.assertIn("domicilio familiar", cleaned[0])

    def test_is_case_insensitive(self):
        _, paywalled = strip_paywall_boilerplate(["SUSCRÍBETE PARA SEGUIR LEYENDO"])
        self.assertTrue(paywalled)

    def test_empty_input(self):
        self.assertEqual(strip_paywall_boilerplate([]), ([], False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
