"""Save the enrichment corpus: the Wikipedia text the two NLP steps read, which they otherwise fetch
and discard. Each article is stored with its revision id, so the exact text can be fetched again.

- film: full article plaintext, plus `scanned_text`, the part nlp_role_replacement reads
  (filmmaking sections only, first 30,000 characters);
- agency: full article plaintext, plus `scanned_text`, its sentences mentioning "client(s)",
  which nlp_agency_representation reads.

Writes wiki_corpus.jsonl.gz (one JSON object per article) and wiki_corpus_stats.csv (articles,
sentences and words per kind, before and after the scan filter).

Usage:
    python -m src.build_corpus --films data/output/run3/nodes_films.csv --out data/raw
"""
import argparse
import csv
import gzip
import json
import re
from pathlib import Path

import spacy

from . import nlp_agency_representation as ar
from . import wiki_api_client as wapi
from . import wikidata_client as wd
from .http_utils import get_json, get_session
from .nlp_role_replacement import API_URL, _filmmaking_text

CLIENT_RE = re.compile(r"\bclients?\b", re.I)


def fetch_article(session, title: str) -> dict:
    data = get_json(
        session,
        API_URL,
        params={
            "action": "query",
            "prop": "extracts|revisions",
            "explaintext": 1,
            "rvprop": "ids|timestamp",
            "redirects": 1,
            "titles": title,
            "format": "json",
            "formatversion": 2,
        },
    )
    page = data.get("query", {}).get("pages", [{}])[0]
    rev = (page.get("revisions") or [{}])[0]
    return {"title": page.get("title", title), "revid": rev.get("revid"), "timestamp": rev.get("timestamp"), "text": page.get("extract", "")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--films", required=True, help="nodes_films.csv of a pipeline run")
    parser.add_argument("--out", default="data/raw", help="directory for wiki_corpus.jsonl.gz and wiki_corpus_stats.csv")
    args = parser.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    with open(args.films, newline="", encoding="utf-8") as f:
        film_qids = [r["qid"] for r in csv.DictReader(f)]
    session = get_session()
    film_titles = wd.fetch_enwiki_titles(session, film_qids)
    seeds = [s for s in ar.AGENCY_SEEDS if s["key"] != "innovative_artists"]  # same agencies as run_agency_representation
    agency_qids = wapi.resolve_qids_for_titles(session, [s["title"] for s in seeds])
    jobs = [("film", q, film_titles[q]) for q in film_qids if q in film_titles]
    jobs += [("agency", agency_qids.get(s["title"], ""), s["title"]) for s in seeds]
    print(f"{len(film_titles)}/{len(film_qids)} films have an English Wikipedia article, plus {len(seeds)} agency articles")

    rows = []
    for i, (kind, qid, title) in enumerate(jobs, 1):
        rows.append({"qid": qid, "kind": kind, **fetch_article(session, title)})
        if i % 100 == 0:
            print(f"  fetched {i}/{len(jobs)} articles")

    # Rule-based sentence splitting only: enough to count, and fast on ~700 full articles.
    nlp = spacy.blank("en")
    nlp.add_pipe("sentencizer")
    nlp.max_length = 5_000_000

    def count(doc):
        return sum(1 for _ in doc.sents), sum(1 for t in doc if not (t.is_space or t.is_punct))

    stats = {}
    for row in rows:
        doc = nlp(row["text"])
        if row["kind"] == "film":
            row["scanned_text"] = _filmmaking_text(row["text"])
            scanned = count(nlp(row["scanned_text"]))
        else:
            client_sents = [s.text.strip() for s in doc.sents if CLIENT_RE.search(s.text)]
            row["scanned_text"] = "\n".join(client_sents)
            scanned = (len(client_sents), sum(1 for s in client_sents for t in nlp(s) if not (t.is_space or t.is_punct)))
        s = stats.setdefault(row["kind"], {"articles": 0, "empty_articles": 0, "sentences": 0, "words": 0, "scanned_sentences": 0, "scanned_words": 0})
        full = count(doc)
        s["articles"] += 1
        s["empty_articles"] += not row["text"]
        s["sentences"] += full[0]
        s["words"] += full[1]
        s["scanned_sentences"] += scanned[0]
        s["scanned_words"] += scanned[1]

    with gzip.open(out_dir / "wiki_corpus.jsonl.gz", "wt", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    fields = ["articles", "empty_articles", "sentences", "words", "scanned_sentences", "scanned_words"]
    stats["total"] = {k: sum(s[k] for s in stats.values()) for k in fields}
    with open(out_dir / "wiki_corpus_stats.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["kind", *fields, "scanned_share_words"])
        for kind, s in stats.items():
            share = round(s["scanned_words"] / s["words"], 4) if s["words"] else 0
            w.writerow([kind, *(s[k] for k in fields), share])
            print(f"{kind:>6}: {s['articles']} articles ({s['empty_articles']} empty), {s['sentences']:,} sentences, {s['words']:,} words"
                  f" -> scanned {s['scanned_sentences']:,} sentences, {s['scanned_words']:,} words ({100 * share:.1f}%)")
    print(f"Wrote {out_dir / 'wiki_corpus.jsonl.gz'} and {out_dir / 'wiki_corpus_stats.csv'}")


if __name__ == "__main__":
    main()
