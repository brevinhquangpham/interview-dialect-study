# Dialect generation pipeline

This repo turns SAE interview answers into dialect versions with [Multi-VALUE](https://github.com/SALT-NLP/multi-value), flags risky rewrites, and leaves room for human review. The full study itself is in the study github. It has also been hand flagged with non helpful features that are ignored by default due to its negative effect on our data.

## Setup (Python 3.11+)

    pip install -r requirements.txt
    python -m spacy download en_core_web_sm
    python -c "import nltk; [nltk.download(p) for p in ('wordnet','omw-1.4','cmudict')]"

## Usage

    python generate_dialects.py data/sample_responses.csv data/dialect_variants.csv --dialects SAE IndianEnglish

- **Input:** a CSV with `response_id`, `question_id`, `correctness`, `text`, and optionally `protected_terms` (`|`-separated, kept verbatim).
- **Dialects:** `IndianEnglish`, `SingaporeanEnglish`, `AAE`.
- **Review:** check rows marked `needs_review` and fill in `reviewer`, `meaning_preserved`, `natural` and, if needed, `revised_text`. `final_text` is the text to use.
- `--force` overwrites the output, including any review work in it.

Each variant is checked automatically for changed code, numbers, negation, logic words or meaning, and for broken Multi-VALUE output. The script tries up to 10 variants and keeps the first that passes. The checks can't catch awkward wording, so a human still reviews every row.
