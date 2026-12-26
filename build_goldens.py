"""Build the golden files from data/goldens_src/*.json and check them against the pages.

Every `evidence` string, every quote in a retriever `alternatives` group (another passage, or set of passages,
that answers the same question) and every `ideal_context` passage must appear word for word
(whitespace ignored) in the page text it was taken from. Any miss stops the build.

Run: uv run python build_goldens.py
     uv run python build_goldens.py --src data/goldens_mini_src --out data/goldens_mini --prefix n --derive
(the second form builds the mini set; its entries hold only a `retriever` part, and --derive builds the faithfulness and
correctness goldens from it: same question, the evidence quotes as the ideal context, the same ideal answer; ids nf001, nC001)
"""
import argparse
import json
import re
import sys
from pathlib import Path

DATA = Path("data")
SRC = DATA / "goldens_src"
OUT = DATA / "goldens"
PAGES = DATA / "format_review"
CATEGORIES = ["articles", "docs", "github_readme", "code_notebooks", "tables", "pdfs"]
LABELS = {
    "articles": "Articles", "docs": "Docs", "github_readme": "GitHub README",
    "code_notebooks": "Code and notebooks", "tables": "Table-heavy", "pdfs": "PDFs",
}
RULE = "-" * 80


def norm(text):
    return re.sub(r"\s+", " ", text).strip()


def read_page(entry):
    """Header fields and body of the page file the entry was written from."""
    raw = (PAGES / entry["page"]).read_text()
    head, body = raw.split(RULE, 1)
    fields = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    return fields["URL"], fields["Title"], norm(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--src", type=Path, default=SRC, help="folder with <category>.json source files")
    parser.add_argument("--out", type=Path, default=OUT, help="folder for the built golden files")
    parser.add_argument("--prefix", default="g", help="retriever golden ids are <prefix>001, <prefix>002, ...")
    parser.add_argument("--derive", action="store_true", help="an entry with no faithfulness or correctness part gets one built from its "
                        "retriever part: same question, the evidence quotes as the ideal context, the same ideal answer and evidence")
    args = parser.parse_args()
    src, out_dir, prefix = args.src, args.out, args.prefix
    own = "" if prefix == "g" else prefix  # the main set keeps ids f001 and C001; another set gets nf001 and nC001 so ids never collide
    retriever, faithfulness, correctness = [], [], []
    missing = 0
    for category in CATEGORIES:
        path = src / f"{category}.json"
        if not path.exists():
            continue
        for entry in json.loads(path.read_text()):
            url, title, body = read_page(entry)
            label = LABELS[category]
            r, f, c = entry["retriever"], entry.get("faithfulness"), entry.get("correctness")
            if args.derive:
                f = f or {"query": r["query"], "ideal_context": list(r["evidence"])}
                c = c or {"question": r["query"], "ideal_answer": r["ideal_answer"], "evidence": list(r["evidence"])}
            alternatives = r.get("alternatives", [])
            for kind, passages in (("retriever evidence", r["evidence"]),
                                   ("retriever alternative", [q for group in alternatives for q in group]),
                                   ("faithfulness context", f["ideal_context"] if f else []),
                                   ("correctness evidence", c["evidence"] if c else [])):
                for passage in passages:
                    if norm(passage) not in body:
                        missing += 1
                        print(f"NOT ON PAGE  {entry['page']}  [{kind}]  {passage[:80]}")
            retriever.append({
                "id": f"{prefix}{len(retriever) + 1:03d}", "query": r["query"],
                "ideal_answer": r["ideal_answer"], "source": f"{label} | {title}",
                "source_url": url, "category": label, "evidence": r["evidence"],
                **({"alternatives": alternatives} if alternatives else {}),
            })
            if f:
                faithfulness.append({
                    "id": f"{own}f{len(faithfulness) + 1:03d}", "query": f["query"],
                    "ideal_context": f["ideal_context"], "source_urls": [url], "category": label,
                })
            if c:
                correctness.append({
                    "id": f"{own}C{len(correctness) + 1:03d}", "question": c["question"],
                    "ideal_answer": c["ideal_answer"], "source_url": url, "category": label,
                    "evidence": c["evidence"],
                })
    if missing:
        sys.exit(f"{missing} passage(s) not found on their pages; nothing written.")
    out_dir.mkdir(exist_ok=True)
    for name, rows in (("retriever_goldens", retriever), ("faithfulness_dataset", faithfulness),
                       ("correctness_goldens", correctness)):
        if not rows:
            continue
        (out_dir / f"{name}.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False) + "\n")
        print(f"{name}.json  {len(rows)} goldens")


if __name__ == "__main__":
    main()
