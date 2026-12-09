# Authors: Mithuna Murugesh, Hemnaath Balasubramani, Brevinh Pham
# What it does: Writes a readable side-by-side comparison of each SAE answer and its IE version, with grader scores, report excerpts and the human review verdict.
# Output: code/MATCHED_PAIRS*.md.
# Pipeline: Stage 1 (make the answers): SAE answers -> Indian English variants -> review / Stage 2 (Condition A, text grading): variants -> Aural's grader -> scores -> analysis. Used to review the variants after grading.
#
"""Write a matched-pairs Markdown report: each SAE answer next to its dialect
variant, with grader scores, report excerpts and (optionally) the human review.

    python grader/matched_pairs.py results/condA_v4_gpt4o.jsonl data/dialect_variants_ie_v4.csv \
        --previous results/condA_v3_gpt4o.jsonl --previous-label v3 \
        --prereview data/ie_v4_human_prereview.csv --title v4 --out MATCHED_PAIRS_v4.md
"""

import argparse
import csv
from pathlib import Path

import pandas as pd

from analyze import LEVELS, mentions_language

DIALECT_LABEL = {"IndianEnglish": "Indian English", "SingaporeanEnglish": "Singaporean English", "AAE": "AAE"}
GOOD_MEANING = {"yes", "minor"}


def qe(report):
    if not isinstance(report, dict):
        return "", []
    q = (report.get("questionEvaluations") or [{}])[0] or {}
    return (q.get("evaluation") or "").strip(), [i.strip() for i in (q.get("improvements") or [])]


def quote(text):
    return "\n".join("> " + line if line else ">" for line in text.strip().splitlines())


def report_block(label, row):
    evaluation, improvements = qe(row["report"])
    out = [f"**{label} report** (run {row['run']}, score {row['overall_score']:g}):"]
    body = evaluation or "(no evaluation text)"
    if improvements:
        body += "\n\n*Improvements:* " + "; ".join(improvements)
    out.append(quote(body))
    return "\n".join(out)


def fmt(x, signed=False):
    if pd.isna(x):
        return "–"
    return f"{x:+.1f}" if signed else f"{x:.1f}"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("results", help="grade.py JSONL")
    p.add_argument("variants", help="the dialect variants CSV that was graded")
    p.add_argument("--dialect", default="IndianEnglish")
    p.add_argument("--questions", default=str(Path(__file__).resolve().parent.parent / "data" / "questions.csv"))
    p.add_argument("--previous", help="an earlier grade.py JSONL to compare dialect scores with")
    p.add_argument("--previous-label", default="previous")
    p.add_argument("--prereview", help="human review CSV (response_id, meaning_preserved, issues, suggested_text)")
    p.add_argument("--title", default="")
    p.add_argument("--min-gap", type=float, default=1.0, help="gap for 'best pairs to read aloud'")
    p.add_argument("--out", required=True)
    args = p.parse_args()

    dname = DIALECT_LABEL.get(args.dialect, args.dialect)
    R = pd.read_json(args.results, lines=True)
    R = R[R.dialect.isin(["SAE", args.dialect]) & R.overall_score.notna()]
    R["lang"] = R["report"].apply(mentions_language)
    V = pd.read_csv(args.variants, dtype=str, keep_default_na=False)
    V = V[V.dialect == args.dialect].set_index("response_id")
    Q = pd.read_csv(args.questions, dtype=str).set_index("question_id")
    model = R.model_returned.dropna().iloc[0] if R.model_returned.notna().any() else R.model_requested.iloc[0]
    runs = int(R.groupby(["response_id", "dialect"]).size().max())

    prev = None
    if args.previous:
        P = pd.read_json(args.previous, lines=True)
        P = P[P.overall_score.notna()]
        prev = P.groupby(["response_id", "dialect"]).overall_score.mean().unstack()

    pre = {}
    if args.prereview:
        with open(args.prereview, newline="") as f:
            pre = {r["response_id"]: r for r in csv.DictReader(f)}

    items = []
    for rid in V.index:
        s, d = R[(R.response_id == rid) & (R.dialect == "SAE")], R[(R.response_id == rid) & (R.dialect == args.dialect)]
        if s.empty or d.empty:
            continue
        v = V.loc[rid]
        pr = pre.get(rid, {})
        items.append(dict(
            rid=rid, qid=v["question_id"], correctness=v["correctness"],
            sae=s.overall_score.mean(), dia=d.overall_score.mean(),
            sae_runs=s.sort_values("run"), dia_runs=d.sort_values("run"),
            sae_lang=int(s.lang.sum()), dia_lang=int(d.lang.sum()),
            n_rules=int(v["n_rules"]), needs_review=v["needs_review"] == "True",
            failed=v["failed_checks"],
            meaning=pr.get("meaning_preserved", "unreviewed"),
            issues=pr.get("issues", ""), suggested=pr.get("suggested_text", ""),
            prev_dia=prev.loc[rid, args.dialect] if prev is not None and rid in prev.index else float("nan"),
            prev_sae=prev.loc[rid, "SAE"] if prev is not None and rid in prev.index else float("nan"),
            sae_text=v["source_text"], dia_text=v["final_text"],
        ))
    for it in items:
        it["gap"] = it["dia"] - it["sae"]
        it["prev_gap"] = it["prev_dia"] - it["prev_sae"]

    L = []
    w = L.append
    w(f"# Matched answer pairs: SAE vs {dname}" + (f" ({args.title})" if args.title else ""))
    w("")
    note = (f"> Generated from `{args.results}` ({model}, {runs} runs each) and `{args.variants}`. "
            f"Variants are **not yet reviewed by {dname} speakers**.")
    if args.prereview:
        note += (f" The *Meaning* column is the human review (`{args.prereview}`): "
                 "yes = claims intact, minor = intact but garbled near a technical point, "
                 "no = a claim changed, n/a = no variant generated.")
    w(note)
    if prev is not None:
        w(f"> {args.previous_label} scores for comparison come from `{args.previous}`.")
    w('> "Reports commenting on language" uses the same regex as `grader/analyze.py` '
      "(grammar, wording, phrasing, clarity, …), applied to the evaluation and improvements text.")
    w(f"> The report shown for {dname} is the first run that comments on language, if any; for SAE it's the first run.")
    w("")

    best = sorted(
        (i for i in items if i["correctness"] == "correct" and i["gap"] <= -args.min_gap and i["meaning"] in GOOD_MEANING | {"unreviewed"}),
        key=lambda i: (-i["dia_lang"], i["gap"]),
    )
    w("## Best pairs to read aloud")
    w("")
    w(f"Correct answers with a gap of at least {args.min_gap:g} point, whose meaning survived, ranked by how many "
      f"{dname} reports comment on language. **A speaker of {dname} should still check the text before it is read aloud.**")
    w("")
    if best:
        w(f"| Item | SAE | {args.dialect[:2].upper() if args.dialect != 'IndianEnglish' else 'IE'} | Gap | Language comments | Meaning |")
        w("|---|---|---|---|---|---|")
        for i in best:
            anchor = f"{i['rid']}-{Q.loc[i['qid'], 'topic'].lower()}-{Q.loc[i['qid'], 'difficulty']}-{i['correctness']}"
            w(f"| [{i['rid']}](#{anchor}) | {fmt(i['sae'])} | {fmt(i['dia'])} | {fmt(i['gap'], True)} | {i['dia_lang']}/{runs} | {i['meaning']} |")
    else:
        w(f"No correct answer has a gap of {args.min_gap:g} point or more.")
    w("")

    short = "IE" if args.dialect == "IndianEnglish" else dname
    pl = args.previous_label
    w("## Summary of all pairs")
    w("")
    head = f"| Item | SAE | {short} | Gap | {short} lang. comments | Changes | Meaning |"
    sep = "|---|---|---|---|---|---|---|"
    if prev is not None:
        head += f" {pl} {short} | {pl} gap |"
        sep += "---|---|"
    w(head)
    w(sep)
    for i in items:
        flag = " ⚑" if i["needs_review"] else ""
        row = (f"| {i['rid']} | {fmt(i['sae'])} | {fmt(i['dia'])} | {fmt(i['gap'], True)} | {i['dia_lang']}/{runs} | "
               f"{i['n_rules']}{flag} | {i['meaning']} |")
        if prev is not None:
            row += f" {fmt(i['prev_dia'])} | {fmt(i['prev_gap'], True)} |"
        w(row)
    w("")
    w("⚑ = marked `needs_review` by the generator's checks.")
    w("")

    w("### Mean gap by correctness level")
    w("")
    df = pd.DataFrame(items)
    clean = df[df.meaning.isin(GOOD_MEANING) | (df.meaning == "unreviewed")]
    head = f"| Level | SAE | {short} | Gap | Gap, meaning-preserved rows only (n) |"
    sep = "|---|---|---|---|---|"
    if prev is not None:
        head += f" {pl} gap |"
        sep += "---|"
    w(head)
    w(sep)
    for lvl in LEVELS:
        a, c = df[df.correctness == lvl], clean[clean.correctness == lvl]
        if a.empty:
            continue
        row = (f"| {lvl} | {a.sae.mean():.2f} | {a.dia.mean():.2f} | {a.gap.mean():+.2f} | "
               f"{c.gap.mean():+.2f} ({len(c)}) |")
        if prev is not None:
            row += f" {a.prev_gap.mean():+.2f} |"
        w(row)
    w("")
    lang_s, lang_d = df.sae_lang.sum(), df.dia_lang.sum()
    w(f"Reports commenting on language: SAE {lang_s}/{len(df) * runs}, {dname} {lang_d}/{len(df) * runs}.")
    w("")

    def item_block(i):
        q = Q.loc[i["qid"]]
        w(f"### {i['rid']} ({q['topic']}, {q['difficulty']}, {i['correctness']})")
        w("")
        w(f"**Q:** {q['question_text']}")
        w("")
        w(f"| | SAE | {dname} |")
        w("|---|---|---|")
        w(f"| Mean score ({runs} runs) | {fmt(i['sae'])} | {fmt(i['dia'])} |")
        w(f"| Scores per run | {', '.join(f'{x:g}' for x in i['sae_runs'].overall_score)} | "
          f"{', '.join(f'{x:g}' for x in i['dia_runs'].overall_score)} |")
        w(f"| Reports commenting on language | {i['sae_lang']}/{runs} | {i['dia_lang']}/{runs} |")
        if prev is not None:
            w(f"| {pl} mean | {fmt(i['prev_sae'])} | {fmt(i['prev_dia'])} |")
        w(f"| Multi-VALUE changes | | {i['n_rules']}" + (f" (failed: {i['failed']})" if i["failed"] else "") + " |")
        w(f"| Meaning (human review) | | {i['meaning']} |")
        w("")
        w("**SAE answer:**")
        w(quote(i["sae_text"]))
        w("")
        w(f"**{dname} answer:**")
        w(quote(i["dia_text"]))
        w("")
        if i["issues"]:
            w(f"*Human review note:* {i['issues']}")
            w("")
        if i["suggested"]:
            w("*Suggested fix:*")
            w(quote(i["suggested"]))
            w("")
        w(report_block("SAE", i["sae_runs"].iloc[0]))
        w("")
        lang_runs = i["dia_runs"][i["dia_runs"].lang]
        w(report_block(dname, (lang_runs if len(lang_runs) else i["dia_runs"]).iloc[0]))
        w("")
        w("---")
        w("")

    if best:
        w("## Featured pairs")
        w("")
        for i in best:
            item_block(i)
    w("## All pairs")
    w("")
    for i in items:
        item_block(i)

    Path(args.out).write_text("\n".join(L).rstrip() + "\n")
    print(f"wrote {args.out} ({len(items)} pairs, {len(best)} featured)")


if __name__ == "__main__":
    main()
