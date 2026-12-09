# Authors: Mithuna Murugesh, Hemnaath Balasubramani, Brevinh Pham
# What it does: Turns the SAE answers into dialect versions with Multi-VALUE (our excluded rules, 0.5 site thinning, cap of 6 rules, protected technical terms) and flags variants that need review.
# Output: A variants CSV, e.g. code/data/dialect_variants_ie_v4.csv (one row per answer x dialect).
# Pipeline: Stage 1 (make the answers): SAE answers -> Indian English variants -> review. First step; everything else reads its output.
#
# run this with: python generate_dialects.py data/sample_responses.csv data/dialect_variants.csv

import argparse
import json
import os
import random
import re
import sys
import warnings
import zlib
from collections import Counter

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
warnings.filterwarnings("ignore", category=FutureWarning)

import pandas as pd

# dialects used
DIALECTS = {
    "SAE": None,
    "IndianEnglish": "IndianDialect",
    "SingaporeanEnglish": "ColloquialSingaporeDialect",
    "AAE": "AfricanAmericanVernacular",
}
DEFAULT_DIALECTS = ["SAE", "IndianEnglish"]

DEFAULT_EXCLUDED_FEATURES = [
    "negative_concord",
    "no_preverbal_negator",
    "never_negator",
    # over-applied or buggy, kept breaking meaning in the pilot pre-review (data/ie_human_prereview.csv)
    "fronting_pobj",  # fronts every PP in the text
    "reduced_relative",
    "corr_conjunction_doubling",
    "analytic_superlative",
    "null_prepositions",  # deletes every preposition in the answer
    # garbled or changed meaning every time they fired in v3
    "zero_degree",  # "the most recently added" -> "that recently added"
    "it_dobj",  # stray "it": "is used it when", "need it to"
    "object_pronoun_drop",  # "after creating ."
    "anaphoric_it",  # "how it're organized"
    "relativizer_doubling",  # "which what is preventing"
    "reduplicate_interrogative",  # "who-who"
    "bare_past_tense",  # "with GIL enable"
]

# multi-value applies a feature everywhere it fits, so we only keep some of it
DEFAULT_SITE_PROB = 0.5
DEFAULT_MAX_RULES = 6

# multi-value adds these for every dialect but they aren't indian english
NON_IE_WORDS = re.compile(r"\b(?:I'ma|y'all|gotta|tryna)\b", re.IGNORECASE)

MANUAL_COLUMNS = ["reviewer", "meaning_preserved", "natural", "revised_text"]
REQUIRED_COLUMNS = ["response_id", "question_id", "correctness", "text"]

# technical content protection
# this is just a mask to prevent technical content from possibly being overwritten and replaced
CODE_SPAN = r"```.*?```|`[^`\n]+`"
BIG_O = r"\bO\([^()\n]*\)"


def protect(text, extra_terms=()):
    parts = [CODE_SPAN, BIG_O]
    terms = sorted({t for t in extra_terms if t}, key=len, reverse=True)
    if terms:
        # any case, and "shallow copy" also matches "shallow-copy"
        alts = [
            r"[\s-]+".join(re.escape(w) for w in re.split(r"[\s-]+", t)) for t in terms
        ]
        parts.append(r"(?<!\w)(?i:" + "|".join(alts) + r")(?!\w)")
    mapping = {}

    # placeholders are letters only (Zqaqz, Zqbqz, ...) so multi-value treats them as plain words
    def mask(match):
        n, letters = len(mapping), ""
        while True:
            n, r = divmod(n, 26)
            letters += chr(ord("a") + r)
            if not n:
                break
        key = f"Zq{letters}qz"
        mapping[key] = match.group(0)
        return key

    return re.sub("|".join(parts), mask, text, flags=re.DOTALL), mapping


def unprotect(text, mapping):
    for key, original in mapping.items():
        text = text.replace(key, original)
    return text


# automatic meaning-preservation checks

NEGATION = re.compile(
    r"\b(?:not|no|never|none|nothing|neither|nor|cannot|ain't|aint|dont|doesnt|didnt|isnt|arent|"
    r"wasnt|werent|cant|wont|couldnt|shouldnt|wouldnt|hasnt|havent|hadnt)\b|n't\b"
)
STOPWORDS = set(
    "that this with from have been were they them their there then than when what which while "
    "will would could should about into over also just only some such each very more most does "
    "doesn".split()
)
# short function words that carry the logic of an answer
CONNECTIVES = (
    "if",
    "because",
    "unless",
    "until",
    "but",
    "so",
    "or",
    "than",
    "only",
    "all",
    "every",
    "before",
    "after",
    "while",
    "since",
    "then",
)
MIN_CONTENT_OVERLAP = 0.8
LENGTH_RATIO_RANGE = (0.6, 1.4)

# protected in every answer on top of protected_terms, multi-value pluralizes "time" ("times complexity")
GLOBAL_PROTECTED_TERMS = [
    "time complexity",
    "constant time",
    "constant expected time",
    "data structure",
]

# degree words carry precise claims ("the most recently added", "fewer resources")
DEGREE = re.compile(r"\b(?:most|least|more|less|fewer|\w{3,}est)\b")

# output patterns that come from broken multi-value rules, we count these as failures
GARBAGE_PATTERNS = {
    "space_before_punct": r"\s[.,;:!?]",  # "after creating ."
    "repeated_word": r"\b(\w+) \1\b",  # "the the"
    "reduplicated_word": r"\b(\w+)-\1\b",  # "who-who"
    "orphan_contraction": r"(?:^|[.!?,]\s+|\b(?:after|when|how|because|while)\s)'(?:re|s|ve|ll)\b",
    "it_contraction": r"\b(?:it|that|this)'re\b",  # "how it're organized"
    "which_what": r"\bwhich what\b",
    "double_be": r"\b(?:is|are|am) (?:is|are|am)\b",
    "progressive_on_compound": r"\b(?:is|are|am) \w+ing-\w+",  # "are shallowing-copy"
    "modal_ing": r"\b(?:can|could|would|should|will|must|may|might)(?: (?:only|also|still|not|\w+ly))? \w{3,}ing\b",  # "can improving"
    "be_inflected_twice": r"\b(?:is|are|am) \w+ing (?:is|are|am) \w+ing\b",
}


def garbage_found(source, variant):
    return [
        name
        for name, p in GARBAGE_PATTERNS.items()
        if len(re.findall(p, variant, re.IGNORECASE))
        > len(re.findall(p, source, re.IGNORECASE))
    ]


def _norm(text):
    return text.replace("’", "'").lower()


def _count_word(text, word):
    return len(re.findall(rf"\b{word}\b", text))


# first 4 letters of each content word, crude but it survives inflection changes
def _stems(text):
    return [
        w[:4]
        for w in re.findall(r"[a-z]+", _norm(text))
        if len(w) >= 4 and w not in STOPWORDS
    ]


# True means the check passed
def run_checks(source, variant, protected):
    src_n, var_n = _norm(source), _norm(variant)
    stems = _stems(source)
    variant_stems = set(_stems(variant))
    overlap = sum(s in variant_stems for s in stems) / len(stems) if stems else 1.0
    ratio = len(variant) / max(len(source), 1)
    return {
        "no_non_ie_words": len(NON_IE_WORDS.findall(variant))
        <= len(NON_IE_WORDS.findall(source)),
        "protected_intact": all(
            var_n.count(_norm(p)) >= src_n.count(_norm(p)) for p in protected
        ),
        "numbers_preserved": Counter(re.findall(r"\d+", src_n))
        == Counter(re.findall(r"\d+", var_n)),
        "negation_preserved": len(NEGATION.findall(src_n))
        == len(NEGATION.findall(var_n)),
        "connectives_preserved": all(
            _count_word(var_n, w) >= _count_word(src_n, w) for w in CONNECTIVES
        ),
        "content_overlap_ok": overlap >= MIN_CONTENT_OVERLAP,
        "length_ratio_ok": LENGTH_RATIO_RANGE[0] <= ratio <= LENGTH_RATIO_RANGE[1],
        "degree_preserved": len(DEGREE.findall(var_n)) >= len(DEGREE.findall(src_n)),
        "no_garbage": not garbage_found(source, variant),
    }


# clean-ups run on every multi-value output
def surface_fixes(text):
    # the inflection library turns "data" into "datums"/"datum", mainly breaks "data structure"
    text = re.sub(r"\bdatums?\b", "data", text)
    text = re.sub(r"\bDatums?\b", "Data", text)
    # its plural rule gives "efficiencys", not the end of the world but it looks like a typo to readers
    text = re.sub(r"\b(\w*[b-df-hj-np-tv-z])ys\b", r"\1ies", text)
    # removing a sentence-initial article leaves a lowercase start
    return re.sub(
        r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text
    )


# transformation


# keeps each feature's changes in a sentence with probability site_prob, done per
# sentence so linked changes (a noun and its verb) stay together
def thin_rules(rules, sentence_spans, site_prob, rng):
    def sentence_of(start):
        for i, (s, e) in enumerate(sentence_spans):
            if s <= start < e:
                return i
        return -1

    kept = {}
    for feature, spans in rules.items():
        keep = {}
        decided = {}
        for span, change in spans.items():
            sent = sentence_of(span[0])
            if sent not in decided:
                decided[sent] = rng.random() < site_prob
            if decided[sent]:
                keep[span] = change
        if keep:
            kept[feature] = keep
    return kept


def load_dialect(name, excluded_features, site_prob=1.0):
    from multivalue import Dialects

    dialect = getattr(Dialects, DIALECTS[name])()
    for feature in excluded_features:
        dialect.morphosyntax_transforms.pop(feature, None)

    if site_prob < 1.0:
        upstream_filter = dialect.decide_filter_rules

        def decide_filter_rules():
            sentences = [(s.start_char, s.end_char) for s in dialect.doc.sents]
            kept = thin_rules(upstream_filter(), sentences, site_prob, random)
            # multi-value reads the rules from dialect.rules later, not from what we return
            dialect.rules = kept
            return kept

        dialect.decide_filter_rules = decide_filter_rules

    # swap out surface_contract ("I'ma", "gotta", "y'all") but keep its contraction fixes
    def contraction_fixes_only(string):
        string = re.sub(r"\bnn't\b", "n't", string, flags=re.IGNORECASE)
        string = re.sub(r"\bwilln't\b", "won't", string, flags=re.IGNORECASE)
        return re.sub(r"\bbeen been\b", "been", string, flags=re.IGNORECASE)

    dialect.surface_subs = [
        (
            contraction_fixes_only
            if getattr(f, "__name__", "") == "surface_contract"
            else f
        )
        for f in dialect.surface_subs
    ]
    return dialect


def seed_for(response_id, dialect_name, base_seed, attempt):
    return (
        zlib.crc32(f"{response_id}|{dialect_name}".encode()) + base_seed + attempt
    ) % 2**32


def transform_once(dialect, masked_text, mapping, seed):
    random.seed(seed)
    out = dialect.convert_sae_to_dialect(masked_text)
    rules = [
        {"type": r["type"], "value": unprotect(r["value"], mapping)}
        for _, r in sorted(dialect.executed_rules.items())
    ]
    return surface_fixes(unprotect(out, mapping)), rules


def generate_variant(dialect, name, row, base_seed, max_attempts, max_rules=None):
    source = row["text"]
    extra = [t.strip() for t in str(row.get("protected_terms", "") or "").split("|")]
    extra += GLOBAL_PROTECTED_TERMS
    masked, mapping = protect(source, extra)
    protected = list(mapping.values())

    best = None
    for attempt in range(max_attempts):
        seed = seed_for(row["response_id"], name, base_seed, attempt)
        try:
            text, rules = transform_once(dialect, masked, mapping, seed)
        # tokenizer error handling added with advice from Claude early in development,
        # it ended up hiding an exception on Q06 Correct so goes to show how careful you have to be
        except AssertionError as err:
            print(
                f"[{row['response_id']}|{name}] Multi-VALUE error: {err}",
                file=sys.stderr,
            )
            if best is None:
                checks = run_checks(source, source, protected)
                checks["multivalue_ok"] = False
                return {
                    "text": source,
                    "rules": [],
                    "changed": False,
                    "checks": checks,
                    "seed": seed,
                    "attempts": attempt + 1,
                }
            break
        changed = text.strip() != source.strip()
        checks = run_checks(source, text, protected)
        if max_rules is not None:
            checks["rule_count_ok"] = len(rules) <= max_rules
        failed = sum(not ok for ok in checks.values())
        candidate = {
            "text": text,
            "rules": rules,
            "changed": changed,
            "checks": checks,
            "seed": seed,
            "attempts": attempt + 1,
        }
        if changed and not failed:
            return candidate
        # nothing passed yet: prefer changed, then fewest failed checks, then closest to the rule cap
        excess = max(0, len(rules) - max_rules) if max_rules is not None else 0
        rank = (not changed, failed, excess, -len(rules))
        if best is None or rank < best[0]:
            best = (rank, candidate)
    candidate = best[1]
    candidate["attempts"] = max_attempts
    return candidate


def build_rows(
    df,
    dialect_names,
    excluded_features,
    base_seed,
    max_attempts,
    site_prob=1.0,
    max_rules=None,
):
    loaded = {
        n: load_dialect(n, excluded_features, site_prob)
        for n in dialect_names
        if DIALECTS[n]
    }
    rows = []
    for _, row in df.iterrows():
        for name in dialect_names:
            base = {
                "response_id": row["response_id"],
                "question_id": row["question_id"],
                "correctness": row["correctness"],
                "dialect": name,
                "source_text": row["text"],
            }
            if DIALECTS[name] is None:
                rows.append(
                    {
                        **base,
                        "variant_text": row["text"],
                        "changed": False,
                        "n_rules": 0,
                        "features": "{}",
                        "rules": "[]",
                        "seed": "",
                        "attempts": 0,
                        "checks_passed": True,
                        "failed_checks": "",
                        "needs_review": False,
                    }
                )
                continue
            c = generate_variant(
                loaded[name], name, row, base_seed, max_attempts, max_rules
            )
            failed = [k for k, ok in c["checks"].items() if not ok]
            if not c["changed"]:
                failed.append("unchanged")
            rows.append(
                {
                    **base,
                    "variant_text": c["text"],
                    "changed": c["changed"],
                    "n_rules": len(c["rules"]),
                    "features": json.dumps(
                        dict(Counter(r["type"] for r in c["rules"]))
                    ),
                    "rules": json.dumps(c["rules"]),
                    "seed": c["seed"],
                    "attempts": c["attempts"],
                    "checks_passed": not failed,
                    "failed_checks": ";".join(failed),
                    "needs_review": bool(failed),
                }
            )
    out = pd.DataFrame(rows)
    for col in MANUAL_COLUMNS:
        out[col] = ""
    return out


# output handling


def finalize(df):
    df["final_text"] = df["revised_text"].where(
        df["revised_text"].ne(""), df["variant_text"]
    )
    return df


def print_summary(df):
    sub = df[df["dialect"] != "SAE"]
    if sub.empty:
        return
    g = sub.groupby("dialect")
    summary = pd.DataFrame(
        {
            "n": g.size(),
            "changed_%": (g["changed"].mean() * 100).round(0),
            "mean_rules": g["n_rules"].mean().round(1),
            "needs_review_%": (g["needs_review"].mean() * 100).round(0),
        }
    )
    print("\n" + summary.to_string())
    failures = Counter(f for s in sub["failed_checks"] for f in s.split(";") if f)
    if failures:
        print("failed checks:", dict(failures))


def main():
    # args made with assistance from Claude
    p = argparse.ArgumentParser(
        description="Turn SAE answers into dialect variants with Multi-VALUE and flag risky ones."
    )
    p.add_argument(
        "input",
        help="CSV with columns: " + ", ".join(REQUIRED_COLUMNS) + " [protected_terms]",
    )
    p.add_argument("output", help="CSV to write")
    p.add_argument(
        "--dialects", nargs="+", default=DEFAULT_DIALECTS, choices=list(DIALECTS)
    )
    p.add_argument("--seed", type=int, default=0, help="base seed (default 0)")
    p.add_argument(
        "--max-attempts",
        type=int,
        default=10,
        help="seeded candidates tried per variant",
    )
    p.add_argument(
        "--exclude-features",
        nargs="*",
        default=DEFAULT_EXCLUDED_FEATURES,
        help="Multi-VALUE features to disable; pass with no values to disable none",
    )
    p.add_argument(
        "--only-features",
        nargs="+",
        help="ablation: keep only these Multi-VALUE features (the --exclude-features "
        "list still applies on top)",
    )
    p.add_argument(
        "--site-prob",
        type=float,
        default=DEFAULT_SITE_PROB,
        help="probability of keeping a feature's changes in each sentence; 1 keeps all "
        f"(default {DEFAULT_SITE_PROB})",
    )
    p.add_argument(
        "--max-rules",
        type=int,
        default=DEFAULT_MAX_RULES,
        help=f"most Multi-VALUE changes allowed per answer; 0 for no cap (default {DEFAULT_MAX_RULES})",
    )
    p.add_argument(
        "--force", action="store_true", help="overwrite an existing output file"
    )
    args = p.parse_args()

    df = pd.read_csv(args.input, dtype=str, keep_default_na=False)
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        p.error(f"input is missing columns: {missing}")
    if df["response_id"].duplicated().any():
        p.error("response_id must be unique")
    if os.path.exists(args.output) and not args.force:
        p.error(f"{args.output} exists; pass --force to regenerate")

    excluded = list(args.exclude_features)
    if args.only_features:
        from multivalue import Dialects

        known = set()
        for n in args.dialects:
            if DIALECTS[n]:
                known |= set(getattr(Dialects, DIALECTS[n])().morphosyntax_transforms)
        unknown = sorted(set(args.only_features) - known)
        if unknown:
            p.error(f"--only-features not in the selected dialect(s): {unknown}")
        excluded += sorted(known - set(args.only_features))
    out = build_rows(
        df,
        args.dialects,
        excluded,
        args.seed,
        args.max_attempts,
        site_prob=args.site_prob,
        max_rules=args.max_rules or None,
    )
    out = finalize(out)
    out.to_csv(args.output, index=False)
    print(f"wrote {len(out)} rows to {args.output}")
    print_summary(out)


if __name__ == "__main__":
    main()
