from incanta.voice.chunker import SentenceChunker, chunk_text, clean_for_speech


def test_sentences_split_across_deltas():
    parts = ["Hel", "lo there. How ", "are you? I'm fi", "ne!"]
    assert chunk_text(parts) == ["Hello there.", "How are you?", "I'm fine!"]


def test_abbreviations_and_decimals_do_not_split():
    out = chunk_text(["Dr. Smith measured 3.5 metres. Done."])
    assert out == ["Dr. Smith measured 3.5 metres.", "Done."]


def test_first_chunk_breaks_early_at_clause():
    c = SentenceChunker(first_min_chars=30)
    out = c.push("Okay, I found three files in your downloads folder, and the newest one is ")
    assert out and out[0].endswith(",")
    assert len(out[0]) < 60


def test_long_text_without_punctuation_is_forced_out():
    out = chunk_text(["word " * 100])
    assert len(out) >= 2 and all(len(s) <= 220 for s in out)


def test_markdown_is_cleaned():
    assert clean_for_speech("**Done.** See [the docs](http://x.y) or https://a.b/c") == "Done. See the docs or a link"
    assert chunk_text(["```bash\nrm -rf x\n```"]) == []


def test_newline_ends_sentence():
    assert chunk_text(["- first item\n- second item"]) == ["first item", "second item"]
