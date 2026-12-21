from app.chunking import chunk_text


def test_chunk_text_respects_bounds_and_metadata():
    text = "".join(f"第{i}条规则说明了一个具体流程。" for i in range(1, 31))
    chunks = chunk_text(text, page=3, section="规则", chunk_size=100, overlap=20)
    assert len(chunks) > 3
    for chunk in chunks:
        assert chunk.text
        assert len(chunk.text) <= 120  # chunk_size + overlap allowance
        assert chunk.page == 3 and chunk.section == "规则"
    assert any(chunk.text[0] in previous.text for previous, chunk in zip(chunks, chunks[1:]) if previous.text)


def test_chunk_text_handles_empty_and_long_sentence():
    assert chunk_text("   \n\n  ") == []
    long_sentence = "这是一句没有标点而且非常长的规则说明" * 12
    chunks = chunk_text(long_sentence, chunk_size=80, overlap=10)
    assert len(chunks) > 1
    assert all(0 < len(chunk.text) <= 80 for chunk in chunks)
    # consecutive pieces overlap by 10 characters
    assert chunks[0].text[-10:] == chunks[1].text[:10]


def test_chunk_text_does_not_cross_section():
    chunks = chunk_text("第一段。第二段。", section="A", chunk_size=50, overlap=10)
    assert len(chunks) == 1 and chunks[0].section == "A"
