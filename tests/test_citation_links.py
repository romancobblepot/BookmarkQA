"""Page numbers in the answer become links (11.266): the model writes "[2]", the server makes "[2](https://...)". It never sees or writes an address."""

from indexer import rag
from indexer.generate import LABELLED_PROMPT, chunk_labels, clean_title, distinct_pages, labelled_context, link_citations

PAGES = [{"url": "https://a.example/one", "title": "One"}, {"url": "https://b.example/two?x=1&y=(2)", "title": "Two"}, {"url": "ftp://c.example/three", "title": "Three"}]


def test_a_page_number_becomes_a_link_to_that_page():
    text = link_citations("It gives a 2x speedup [1]. Another point [2].", PAGES)
    assert text == "It gives a 2x speedup [1](https://a.example/one). Another point [2](https://b.example/two?x=1&y=%282%29)."  # brackets in an address are escaped


def test_several_numbers_in_a_row_in_a_list_or_repeated_each_get_their_link_once():
    assert link_citations("Yes [1][2].", PAGES) == "Yes [1](https://a.example/one) [2](https://b.example/two?x=1&y=%282%29)."
    assert link_citations("Yes [1, 2, 1].", PAGES) == "Yes [1](https://a.example/one) [2](https://b.example/two?x=1&y=%282%29)."


def test_a_number_that_is_not_a_page_of_this_answer_is_removed_and_a_page_without_a_usable_address_stays_a_plain_number():
    assert link_citations("A [7] and B [0].", PAGES) == "A and B."
    assert link_citations("Only [9]", PAGES) == "Only"
    assert link_citations("Odd address [3].", PAGES) == "Odd address [3]."  # ftp is not a web address


def test_code_existing_links_and_array_indexes_are_left_alone():
    assert link_citations("Use `items[1]` here [1].", PAGES) == "Use `items[1]` here [1](https://a.example/one)."
    assert link_citations("```\nx = a[1]\n[2]\n```\nthen [2]", PAGES).startswith("```\nx = a[1]\n[2]\n```\nthen [2](")
    assert link_citations("see [1](https://other.example) and a[1] and (b)[1]", PAGES) == "see [1](https://other.example) and a[1] and (b)[1]"
    assert link_citations("No pages here [1].", []) == "No pages here."


def test_the_headers_carry_number_and_title_but_never_an_address():
    hits = [{"url": "https://a.example/one", "title": 'A "quoted" [title]\nwith a break', "chunk_index": 0},
            {"url": "https://b.example/two", "title": "", "chunk_index": 2},
            {"url": "https://a.example/one", "title": "later title", "chunk_index": 3}]
    labels = chunk_labels([h["url"] for h in hits], [h["chunk_index"] for h in hits], [h["title"] for h in hits])
    assert labels == [{"page": 1, "part": 1, "title": "A 'quoted' (title) with a break"}, {"page": 2, "part": 3}, {"page": 1, "part": 4, "title": "A 'quoted' (title) with a break"}]
    headed = labelled_context(["t1", "t2", "t3"], labels)
    assert headed[0] == "[Chunk 1 of 3 | page 1 \"A 'quoted' (title) with a break\", part 1]\nt1" and headed[1] == "[Chunk 2 of 3 | page 2, part 3]\nt2"
    assert not any("example" in text for text in headed)
    assert [p["url"] for p in distinct_pages(hits)] == ["https://a.example/one", "https://b.example/two"]  # the order the numbers use
    assert clean_title("x" * 300) == "x" * 100 and clean_title(None) == ""


def test_the_prompt_tells_the_model_to_name_pages_by_title_cite_with_numbers_and_never_write_an_address():
    assert "name the page by its title" in LABELLED_PROMPT and 'Never call a page "page 2"' in LABELLED_PROMPT
    assert "[2]" in LABELLED_PROMPT and "Do not write web addresses" in LABELLED_PROMPT
    assert "page letter" not in LABELLED_PROMPT and "http" not in LABELLED_PROMPT.replace("web addresses", "")
    assert "chunk numbers" in LABELLED_PROMPT


def test_the_pipeline_links_the_numbers_of_an_answer_that_used_pages_but_leaves_an_abstention_alone(monkeypatch):
    hits = [{"text": "first", "url": "https://a.example/one", "title": "One", "chunk_index": 0, "rerank_score": 0.9},
            {"text": "second", "url": "https://b.example/two", "title": "Two", "chunk_index": 1, "rerank_score": 0.5}]
    monkeypatch.setattr(rag.rerank, "search", lambda query, strategy, k, pool, embedder=None, reranker=None: hits[:k])

    class Generator:
        reply = "Both agree [1][2], and a third claim [5]."

        def generate(self, query, context, labels=None, **extra):
            return self.reply

    pipeline = rag.RagPipeline(k=2, generator=Generator())
    result = pipeline.invoke("q?")
    assert result["answer"] == "Both agree [1](https://a.example/one) [2](https://b.example/two), and a third claim."
    assert [s["url"] for s in result["sources"]] == ["https://a.example/one", "https://b.example/two"]  # the Sources list: number n is the n-th distinct url
    Generator.reply = rag.ABSTAIN
    assert pipeline.invoke("q?")["answer"] == rag.ABSTAIN
