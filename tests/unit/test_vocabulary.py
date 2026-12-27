"""Keep the vocabulary hook useful for project prose and Python identifiers."""

from scripts.vocab_check import check_file


def test_vocabulary_distinguishes_domain_synonyms_from_technical_terms(tmp_path) -> None:
    path = tmp_path / "example.py"
    path.write_text(
        '"""Record the Razorpay order through a SQLite transaction."""\n'
        "from src.api.routes import checkout\n"
        "rows.order_by(row.order_id)  # Never reorder these rows\n",
        encoding="utf-8",
    )
    assert check_file(str(path)) == []
    path.write_text('"""Treat a Mandate as a consent blob."""\n', encoding="utf-8")
    assert any("consent blob" in finding for finding in check_file(str(path)))
