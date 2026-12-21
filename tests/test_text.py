from app.text import split_sentences, tokenize


def test_tokenize_cjk_bigrams_and_ascii_words():
    tokens = tokenize("年假有几天？VPN 连不上 v2.0")
    assert "年假" in tokens and "几天" in tokens
    assert "vpn" in tokens and "v2" in tokens and "0" in tokens
    assert "年" not in tokens  # single CJK chars are dropped for multi-char runs


def test_tokenize_single_cjk_char_and_empty():
    assert tokenize("假") == ["假"]
    assert tokenize("   ，。！？  ") == []


def test_split_sentences_keeps_punctuation():
    sentences = split_sentences("第一句。第二句！\nThird sentence? Last line")
    assert sentences == ["第一句。", "第二句！", "Third sentence?", "Last line"]
