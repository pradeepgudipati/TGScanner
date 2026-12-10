"""Unit tests for magazine AI JSON parsing helpers."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import MagicMock, patch

from find_magazine import (
    MAX_COMPLETION_TOKENS_CAP,
    MagazineSearcher,
    _is_context_overflow_error,
    completion_token_budget,
    fetch_duckduckgo_publication_info,
    fetch_wikipedia_publication_info,
    publication_lookup_name,
    publication_name_candidates,
    publication_type,
)


class ParseLlmJsonTests(unittest.TestCase):
    def test_strips_markdown_and_trailing_commas(self) -> None:
        raw = """```json
{
  "0": {"decision": "RELEVANT", "confidence": 0.9,},
  "1": {"decision": "NOT_RELEVANT", "confidence": 0.1,},
}
```"""
        data = MagazineSearcher._parse_llm_json(raw)
        self.assertEqual(data["0"]["decision"], "RELEVANT")
        self.assertEqual(data["1"]["decision"], "NOT_RELEVANT")

    def test_extracts_object_from_prose(self) -> None:
        raw = 'Here you go:\n{"0": {"decision": "UNCERTAIN", "confidence": 0.5}}\nThanks'
        data = MagazineSearcher._parse_llm_json(raw)
        self.assertEqual(data["0"]["decision"], "UNCERTAIN")

    def test_normalize_string_and_alias_decisions(self) -> None:
        raw = {
            "0": "RELEVANT",
            "1": {"decision": "R", "confidence": "0.8"},
            "2": {"decision": "maybe", "confidence": 0.4},
        }
        out = MagazineSearcher._normalize_decisions(raw)
        self.assertEqual(out["0"]["decision"], "RELEVANT")
        self.assertEqual(out["1"]["decision"], "RELEVANT")
        self.assertEqual(out["1"]["confidence"], 0.8)
        self.assertEqual(out["2"]["decision"], "UNCERTAIN")


class CompletionTokenBudgetTests(unittest.TestCase):
    def test_scales_with_batch_size_but_caps(self) -> None:
        small = completion_token_budget(10)
        large = completion_token_budget(500)
        self.assertGreaterEqual(small, 512)
        self.assertLessEqual(large, MAX_COMPLETION_TOKENS_CAP)
        self.assertEqual(completion_token_budget(50), min(4096, 50 * 48 + 256))


class ContextOverflowDetectionTests(unittest.TestCase):
    def test_detects_context_exceeded_message(self) -> None:
        err = Exception(
            'Error code: 502 - Context size has been exceeded.'
        )
        self.assertTrue(_is_context_overflow_error(err))


class PublicationVerificationTests(unittest.TestCase):
    def test_strips_issue_suffix_from_publication_name(self) -> None:
        self.assertEqual(
            publication_lookup_name(
                "The_Week_Junior_Science_Nature_UK_Issue_108,_Christmas_2026.pdf"
            ),
            "The Week Junior Science Nature UK",
        )
        self.assertEqual(
            publication_lookup_name("HT ● Uttrakhand ● 05‹12‹2026 Tr.pdf"),
            "HT ● Uttrakhand",
        )

    def test_keeps_publication_names_that_merely_start_with_issue_words(self) -> None:
        # "No"/"Issue" style words are part of real titles and must survive.
        self.assertEqual(publication_lookup_name("Nova Magazine.pdf"), "Nova Magazine")
        self.assertEqual(publication_lookup_name("No Limits.pdf"), "No Limits")
        self.assertEqual(publication_lookup_name("PC Pro Issue 45 2026.pdf"), "PC Pro")
        self.assertEqual(
            publication_lookup_name("Forbes India Vol 3 2026.pdf"), "Forbes India"
        )

    def test_name_candidates_strip_edition_qualifiers(self) -> None:
        self.assertEqual(
            publication_name_candidates(
                "Electronics For You Express - November 2026.pdf"
            ),
            [
                "Electronics For You Express",
                "Electronics For You",
                "Electronics For",
            ],
        )

    def test_detects_newspaper_and_magazine_evidence(self) -> None:
        self.assertEqual(
            publication_type(
                {
                    "entity": "newspaper",
                    "abstract": "An Indian daily newspaper.",
                    "details": ["Type: Daily newspaper"],
                }
            ),
            "newspaper",
        )
        self.assertEqual(
            publication_type(
                {
                    "entity": "magazine",
                    "abstract": "A monthly technology magazine.",
                    "details": ["Categories: Technology magazine"],
                }
            ),
            "magazine",
        )
        self.assertEqual(
            publication_type(
                {
                    "entity": "company",
                    "abstract": "A publisher that produces many magazines.",
                    "details": ["Type: Publishing company"],
                }
            ),
            "unknown",
        )
        self.assertEqual(publication_type({"entity": "", "abstract": ""}), "unknown")

    def test_detects_magazine_from_wikipedia_shortdesc_and_categories(self) -> None:
        self.assertEqual(
            publication_type(
                {
                    "entity": "",
                    "abstract": "Nova was a Brazilian women's magazine.",
                    "shortdesc": "Brazilian women's magazine",
                    "categories": ["Cosmopolitan (magazine)"],
                }
            ),
            "magazine",
        )
        self.assertEqual(
            publication_type(
                {
                    "entity": "",
                    "abstract": "",
                    "shortdesc": "Indian daily newspaper",
                    "categories": [],
                }
            ),
            "newspaper",
        )

    def test_wikipedia_metadata_is_reduced_to_publication_evidence(self) -> None:
        payload = json.dumps(
            {
                "query": {
                    "pages": {
                        "12476263": {
                            "pageid": 12476263,
                            "title": "Electronics For You",
                            "extract": (
                                "Electronics For You magazine is India's first "
                                "monthly publication."
                            ),
                            "pageprops": {
                                "wikibase-shortdesc": "Indian technology magazine"
                            },
                            "categories": [
                                {
                                    "ns": 14,
                                    "title": "Category:Magazines published in India stubs",
                                }
                            ],
                        }
                    }
                }
            }
        ).encode("utf-8")
        with patch(
            "find_magazine.urllib.request.urlopen", return_value=MagicMock()
        ) as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = payload
            info = fetch_wikipedia_publication_info("Electronics For You")

        self.assertEqual(info["heading"], "Electronics For You")
        self.assertEqual(info["source"], "Wikipedia")
        self.assertEqual(info["shortdesc"], "Indian technology magazine")
        self.assertEqual(info["categories"], ["Magazines published in India stubs"])
        self.assertEqual(publication_type(info), "magazine")

    def test_duckduckgo_metadata_is_reduced_to_publication_evidence(self) -> None:
        payload = (
            b'{"Heading":"Electronics For You","Entity":"magazine",'
            b'"AbstractText":"A monthly magazine.",'
            b'"AbstractSource":"Wikipedia",'
            b'"Infobox":{"content":[{"label":"Categories",'
            b'"value":"Technology magazine"}]}}'
        )
        with patch(
            "find_magazine.urllib.request.urlopen", return_value=MagicMock()
        ) as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = payload
            info = fetch_duckduckgo_publication_info("Electronics For You")

        self.assertEqual(info["heading"], "Electronics For You")
        self.assertEqual(info["source"], "Wikipedia")
        self.assertEqual(info["details"], ["Categories: Technology magazine"])
        self.assertEqual(publication_type(info), "magazine")

    def test_lookup_falls_back_to_shorter_names_and_wikipedia(self) -> None:
        """An edition name must still resolve to its parent publication."""
        searcher = object.__new__(MagazineSearcher)
        searcher._publication_cache = {}

        ddg_calls = []
        wiki_calls = []

        def fake_ddg(title):
            ddg_calls.append(title)
            # Only the exact "Express" name is unknown online.
            return {"entity": "", "abstract": "", "details": []}

        def fake_wiki(title):
            wiki_calls.append(title)
            if title == "Electronics For You":
                return {
                    "heading": "Electronics For You",
                    "entity": "",
                    "abstract": "India's first monthly publication.",
                    "source": "Wikipedia",
                    "details": [],
                    "shortdesc": "Indian technology magazine",
                    "categories": [],
                }
            return {
                "heading": "",
                "entity": "",
                "abstract": "",
                "source": "",
                "details": [],
                "shortdesc": "",
                "categories": [],
            }

        with (
            patch("find_magazine.fetch_duckduckgo_publication_info", fake_ddg),
            patch("find_magazine.fetch_wikipedia_publication_info", fake_wiki),
        ):
            info = asyncio.run(
                searcher._lookup_publication(
                    publication_name_candidates(
                        "Electronics For You Express - November 2026.pdf"
                    )
                )
            )

        self.assertEqual(publication_type(info), "magazine")
        self.assertEqual(info["matched_name"], "Electronics For You")
        self.assertIn("Electronics For You Express", ddg_calls)
        self.assertIn("Electronics For You", wiki_calls)

    def test_keyword_only_filter_uses_only_selected_field_and_all_terms(self) -> None:
        searcher = object.__new__(MagazineSearcher)
        searcher.keyword_only = True
        searcher.search_field = "name"
        searcher._log_match = MagicMock()
        candidates = [
            {"filename": "Electronics_for_you_2026.pdf", "caption": ""},
            {"filename": "PC_Pro.pdf", "caption": "Electronics for you"},
            {"filename": "Electronics_Weekly.pdf", "caption": ""},
        ]

        matches = searcher._keyword_only_filter(candidates, "Electronics for you")

        self.assertEqual(
            [item["filename"] for item in matches], ["Electronics_for_you_2026.pdf"]
        )

        searcher.search_field = "content"
        matches = searcher._keyword_only_filter(candidates, "Electronics for you")
        self.assertEqual([item["filename"] for item in matches], ["PC_Pro.pdf"])

    def test_ai_shortlist_requires_online_magazine_verification(self) -> None:
        searcher = object.__new__(MagazineSearcher)
        searcher.keyword_only = False
        searcher.search_field = "name"
        searcher.cache_enabled = False
        searcher.batch_size = 50
        searcher.batch_delay = 0
        searcher._log_match = MagicMock()
        llm_calls = []
        publication_info_data = {"entity": "", "abstract": "", "details": []}

        async def call_llm(
            items, keywords, search_field="name", *, verify_publication=False
        ):
            llm_calls.append(verify_publication)
            if verify_publication:
                return {
                    "0": {
                        "decision": "RELEVANT",
                        "confidence": 0.9,
                        "reasons": ["Online description matches"],
                    }
                }
            return {"0": {"decision": "RELEVANT", "confidence": 0.9, "reasons": []}}

        searcher._call_llm_batch = call_llm

        async def publication_info(_filename):
            return publication_info_data

        searcher._get_publication_info = publication_info
        candidate = {
            "filename": "Electronics_For_You_Issue_4.pdf",
            "size": 1024,
            "caption": "",
        }

        unknown_results = asyncio.run(
            searcher.evaluate_candidates([candidate], "Electronics for you")
        )
        self.assertEqual(unknown_results, [])
        self.assertEqual(llm_calls, [False])

        publication_info_data.update(
            entity="magazine",
            abstract="A technology magazine for electronics engineers.",
            details=["Categories: Technology magazine"],
        )
        llm_calls.clear()
        results = asyncio.run(
            searcher.evaluate_candidates([candidate], "Electronics for you")
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["publication_type"], "magazine")
        self.assertEqual(llm_calls, [False, True])


if __name__ == "__main__":
    unittest.main()
