"""Compare named-entity recognition by Qwen3-8B (through llm_extract) and spaCy on a fixed sample
of corpus chunks, for the 5 entity types PERSON, FILM, STUDIO, AGENCY, AWARD.

Sample (fixed, --seed 42): every article of data/raw/wiki_corpus.jsonl.gz is cut into chunks as
llm_extract does (split_chunks, 300 words); chunk_id = "<qid>:<chunk index>", the same numbering as
llm_extract.jsonl. Three groups, drawn with random.Random(seed):
  - 55 film-article chunks with a relation cue word (has_cue), at most one per article;
  - 35 film-article chunks without one, at most one per article, none from an article above;
  - 10 agency-article chunks; the corpus has only 7 (7 short agency articles, one chunk each), so
    all 7 are taken and the 3 left over go to the first group (58 / 35 / 7).
--n scales the three groups (55/35/10 of --n); --limit runs only the first chunks of the sample.

Qwen: llm_extract.extract with the entity list on (the same prompt and JSON schema as the main
run, at most 30 entities a chunk). spaCy: en_core_web_sm, a leading "the"/"a"/number and a
trailing "'s" cut from each span (but "The" kept on a title), labels mapped to the 5 types:
  PERSON -> PERSON
  WORK_OF_ART, EVENT, ORG, PRODUCT, LAW whose text names an award (AWARD_RE: Award, Oscar, Golden
    Globe, BAFTA, Palme d'Or, Golden Lion/Bear, Emmy, Grammy, Tony Award, Prize...) -> AWARD
  WORK_OF_ART (other) -> FILM
  ORG that is a run3 agency node (by name or initials, "CAA") or has Agency / Talent / Artists in
    its name -> AGENCY
  ORG that is a run3 studio node, or has Pictures / Studios / Films / Productions / Entertainment /
    Animation / Releasing / Distribution in its name -> STUDIO
  other ORG -> ORG_OTHER, other labels -> dropped (both reported, not compared).

Comparison, per type: counts per model; overlap of the two (same chunk, same normalised name
without a trailing "(1965 film)", same type), exact and loose (one name's words all in the
other's, "Spielberg" ~ "Steven Spielberg"); "silver precision", the share of a model's
entities that name a run3 node of that type (persons: actors + directors; films: film titles or
the article's own title; awards: the award labels of nodes_events), a lower bound since run3
does not hold every real entity; and "silver recall", the share of run3 node names written in the
chunk (2+ words for persons, films and studios, to keep out "Up" or "Fox") that a model found.

Writes:
  data/processed/ner_sample_qwen.jsonl   one line per chunk (resumable)
  data/processed/ner_sample_spacy.jsonl
  data/processed/ner_compare_summary.csv
  data/processed/ner_label_sheet.csv     ~30 chunks for hand labelling: one row per distinct
      (chunk, entity, type), model = qwen / spacy / both, an empty `correct` column (1/0), and the
      chunk text on the first row of each chunk; add rows with model = missed for entities both missed.

Usage:
    python -m src.ner_compare --limit 5     # try 5 chunks, see the speed
    python -m src.ner_compare               # whole sample, then compare
    python -m src.ner_compare --compare-only
"""
import argparse
import csv
import gzip
import json
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import requests

from . import config
from .llm_extract import ENTITY_TYPES, _norm, extract, has_cue, split_chunks

AWARD_RE = re.compile(r"\b(awards?|oscars?|golden globes?|bafta|palme d|golden (lion|bear)|emmys?|grammys?|tony award|"
                      r"prize|academy award|screen actors guild|critics' choice|independent spirit)\b", re.I)
AGENCY_WORDS = re.compile(r"\b(agency|talent|artists)\b", re.I)
STUDIO_WORDS = re.compile(r"\b(pictures|studios?|films|productions|entertainment|animation|releasing|distribution)\b", re.I)
OUT_DIR = config.DATA_PROCESSED_DIR


def _strip_paren(title: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", title)


def load_nodes(run_dir: Path) -> dict:
    """type -> set of normalised node names in run3 (agencies also by their initials)."""
    names = defaultdict(set)
    for f, col, typ in (("nodes_actors", "name", "PERSON"), ("nodes_directors", "name", "PERSON"),
                        ("nodes_films", "title", "FILM"), ("nodes_studios", "name", "STUDIO"),
                        ("nodes_agencies", "name", "AGENCY"), ("nodes_events", "award_label", "AWARD")):
        for r in csv.DictReader((run_dir / f"{f}.csv").open(encoding="utf-8")):
            names[typ].add(_norm(_strip_paren(r[col])))
            if typ == "AGENCY":
                caps = [w[0] for w in r[col].split() if w[:1].isupper()]
                if len(caps) >= 3:
                    names[typ].add("".join(caps).lower())
    names["AWARD"] |= {_norm(a.replace("Academy Award", "Oscar")) for a in names["AWARD"]}
    return names


def draw_sample(corpus: Path, n: int, seed: int) -> list[dict]:
    with gzip.open(corpus, "rt", encoding="utf-8") as f:
        articles = [a for a in map(json.loads, f) if a.get("scanned_text")]
    chunks = [{"chunk_id": f"{a['qid']}:{i}", "qid": a["qid"], "kind": a["kind"], "title": a["title"], "revid": a["revid"],
               "chunk": i, "text": c, "cue": has_cue(c)}
              for a in articles for i, c in enumerate(split_chunks(a["scanned_text"], 300))]
    rng = random.Random(seed)
    n_agency = sum(c["kind"] == "agency" for c in chunks)
    want = {"no_cue": round(n * .35), "agency": min(n - round(n * .55) - round(n * .35), n_agency)}
    want["cue"] = n - want["no_cue"] - want["agency"]  # agency chunks too few: the rest go to "cue"
    sample, used = [], set()
    for group, pool in (("cue", [c for c in chunks if c["kind"] == "film" and c["cue"]]),
                        ("no_cue", [c for c in chunks if c["kind"] == "film" and not c["cue"]]),
                        ("agency", [c for c in chunks if c["kind"] == "agency"])):
        rng.shuffle(pool)
        picked = []
        for c in pool:
            if len(picked) == want[group]:
                break
            if group != "agency" and c["qid"] in used:
                continue
            used.add(c["qid"])
            picked.append({**c, "group": group})
        sample += picked
    rng.shuffle(sample)
    return sample


def spacy_entities(nlp, text: str, title: str, nodes: dict) -> tuple[list, Counter]:
    ents, other = [], Counter()
    seen = set()
    for e in nlp(text).ents:
        # spaCy spans keep "the", counts and a possessive: "the Academy Award", "Lakeshore Entertainment's"
        # (not cut from a title: "The Godfather")
        name, lab = e.text.strip(), e.label_
        if lab != "WORK_OF_ART" or AWARD_RE.search(name):
            name = re.sub(r"^(the|an?|\d+(st|nd|rd|th)?|two|three|four|five|six|seven|eight|nine|ten)\s+|['’]s$", "",
                          name, flags=re.I).strip()
        if not name:
            continue
        typ = None
        if lab in ("WORK_OF_ART", "EVENT", "ORG", "PRODUCT", "LAW") and AWARD_RE.search(name):
            typ = "AWARD"
        elif lab == "PERSON":
            typ = "PERSON"
        elif lab == "WORK_OF_ART":
            typ = "FILM"
        elif lab == "ORG":
            n = _norm(name)
            if n in nodes["AGENCY"] or AGENCY_WORDS.search(name):
                typ = "AGENCY"
            elif n in nodes["STUDIO"] or STUDIO_WORDS.search(name):
                typ = "STUDIO"
            else:
                other["ORG_OTHER"] += 1
                continue
        else:
            other[lab] += 1
            continue
        key = (_norm(name), typ)
        if key not in seen:
            seen.add(key)
            ents.append({"name": name, "type": typ, "spacy_label": lab})
    return ents, other


def silver_match(name: str, typ: str, title: str, nodes: dict) -> bool:
    n = _norm(_strip_paren(name))
    if typ == "FILM" and n in (_norm(title), _norm(_strip_paren(title))):
        return True
    return n in nodes.get(typ, ())


def nodes_in_text(text: str, title: str, nodes: dict) -> set:
    """(norm name, type) of run3 nodes written in the chunk; 2+ words except agencies and awards."""
    t = f" {_norm(text)} "
    found = set()
    for typ, names in nodes.items():
        for n in names:
            if (typ in ("AGENCY", "AWARD") or len(n.split()) >= 2) and len(n) > 3 and f" {n} " in t:
                found.add((n, typ))
    for v in {_norm(title), _norm(_strip_paren(title))}:
        if f" {v} " in t:
            found.add((v, "FILM"))
    return found


def _loose_in(x, others) -> bool:
    i, (name, typ) = x
    words = set(name.split())
    return any(j == i and t == typ and (words <= set(n.split()) or set(n.split()) <= words) for j, (n, t) in others)


def read_jsonl(path: Path) -> dict:
    rows = {}
    if path.exists():
        for line in path.open(encoding="utf-8"):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            rows[r["chunk_id"]] = r
    return rows


def run_qwen(sample, path: Path, model: str, host: str):
    done = {k for k, r in read_jsonl(path).items() if not (r.get("error") or "").startswith("request:")}
    todo = [c for c in sample if c["chunk_id"] not in done]
    print(f"Qwen: {len(sample) - len(todo)} chunks already done, {len(todo)} to go")
    session, t0 = requests.Session(), time.time()
    with path.open("a", encoding="utf-8") as out:
        for k, c in enumerate(todo, 1):
            t1 = time.time()
            try:
                res = extract(session, c["title"], c["kind"], c["text"], model, host, with_entities=True)
            except requests.RequestException as e:
                res = {"entities": [], "relations": [], "dropped": [], "error": f"request: {e}"}
            row = {**{k2: c[k2] for k2 in ("chunk_id", "qid", "kind", "title", "chunk", "group")}, "model": model,
                   "seconds": round(time.time() - t1, 1), **res}
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()
            gen = (res.get("eval_count") or 0) / max((res.get("eval_duration") or 1) / 1e9, 1e-9)
            eta = (time.time() - t0) / k * (len(todo) - k)
            print(f"  {k}/{len(todo)} {c['chunk_id']} [{c['group']}]: {len(res['entities'])} entities, "
                  f"{row['seconds']}s, {res.get('eval_count')} tokens at {gen:.1f} tok/s, ~{eta / 60:.0f} min left")


def run_spacy(sample, path: Path, nodes: dict):
    import spacy
    nlp = spacy.load("en_core_web_sm")
    with path.open("w", encoding="utf-8") as out:
        for c in sample:
            ents, other = spacy_entities(nlp, c["text"], c["title"], nodes)
            out.write(json.dumps({**{k: c[k] for k in ("chunk_id", "qid", "kind", "title", "chunk", "group")},
                                  "model": "en_core_web_sm", "entities": ents, "other_labels": dict(other)},
                                 ensure_ascii=False) + "\n")
    print(f"spaCy: wrote {path}")


def compare(sample, qwen: dict, spacy_rows: dict, nodes: dict, summary_path: Path, sheet_path: Path, n_label: int):
    ids = [c["chunk_id"] for c in sample if c["chunk_id"] in qwen and c["chunk_id"] in spacy_rows
           and not qwen[c["chunk_id"]].get("error")]
    by_id = {c["chunk_id"]: c for c in sample}
    sets = {"qwen": {}, "spacy": {}}
    for i in ids:
        for m, rows in (("qwen", qwen), ("spacy", spacy_rows)):
            sets[m][i] = {(_norm(_strip_paren(e["name"])), e["type"]): e["name"] for e in rows[i]["entities"]
                          if e["type"] in ENTITY_TYPES and _norm(e["name"])}
    stats = []
    for typ in ENTITY_TYPES + ["ALL"]:
        row = {"type": typ}
        sel = (lambda k: True) if typ == "ALL" else (lambda k, t=typ: k[1] == t)
        q = {(i, k) for i in ids for k in sets["qwen"][i] if sel(k)}
        s = {(i, k) for i in ids for k in sets["spacy"][i] if sel(k)}
        row.update(qwen=len(q), spacy=len(s), both=len(q & s), qwen_only=len(q - s), spacy_only=len(s - q),
                   jaccard=round(len(q & s) / max(len(q | s), 1), 3))
        # loose: same type, and one name's words all in the other's ("Spielberg" ~ "Steven Spielberg")
        row["qwen_found_by_spacy_loose"] = round(sum(_loose_in(x, s) for x in q) / max(len(q), 1), 3)
        row["spacy_found_by_qwen_loose"] = round(sum(_loose_in(x, q) for x in s) / max(len(s), 1), 3)
        # same name, any type: how often the two agree on the span but not the type
        qn = {(i, k[0]) for i, k in q}
        sn = {(i, k[0]) for i in ids for k in sets["spacy"][i]}
        row["qwen_name_also_in_spacy"] = round(len({x for x in qn if x in sn}) / max(len(qn), 1), 3)
        for m, es in (("qwen", q), ("spacy", s)):
            row[f"{m}_silver_precision"] = round(
                sum(silver_match(k[0], k[1], by_id[i]["title"], nodes) for i, k in es) / max(len(es), 1), 3)
        gold = {(i, g) for i in ids for g in nodes_in_text(by_id[i]["text"], by_id[i]["title"], nodes) if sel(g)}
        row["silver_gold"] = len(gold)
        for m, es in (("qwen", q), ("spacy", s)):
            got = {(i, (_norm(_strip_paren(k[0])), k[1])) for i, k in es}
            row[f"{m}_silver_recall"] = round(len(gold & got) / max(len(gold), 1), 3)
        stats.append(row)

    with summary_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(stats[0]))
        w.writeheader()
        w.writerows(stats)
    print(f"\n{len(ids)} chunks compared")
    cols = ["type", "qwen", "spacy", "both", "jaccard", "qwen_found_by_spacy_loose", "spacy_found_by_qwen_loose",
            "qwen_silver_precision", "spacy_silver_precision",
            "silver_gold", "qwen_silver_recall", "spacy_silver_recall"]
    print(" | ".join(cols))
    for r in stats:
        print(" | ".join(str(r[c]) for c in cols))
    capped = sum(1 for i in ids if len(qwen[i]["entities"]) >= 30)
    secs = [qwen[i].get("seconds", 0) for i in ids]
    print(f"Qwen: {capped} chunks hit the 30-entity cap; {sum(secs) / max(len(secs), 1):.0f} s per chunk on average")
    other = Counter()
    for i in ids:
        other.update(spacy_rows[i].get("other_labels", {}))
    print("spaCy entities outside the 5 types:", dict(other.most_common(6)))

    label_ids = ids[:n_label]
    with sheet_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["chunk_id", "text", "entity", "type", "model", "correct", "note"])
        n_rows = 0
        for i in label_ids:
            keys = sorted(set(sets["qwen"][i]) | set(sets["spacy"][i]), key=lambda k: (k[1], k[0]))
            for j, k in enumerate(keys):
                m = "both" if k in sets["qwen"][i] and k in sets["spacy"][i] else ("qwen" if k in sets["qwen"][i] else "spacy")
                name = sets["qwen"][i].get(k) or sets["spacy"][i][k]
                w.writerow([i, by_id[i]["text"] if j == 0 else "", name, k[1], m, "", ""])
                n_rows += 1
    print(f"Wrote {summary_path} and {sheet_path} ({len(label_ids)} chunks, {n_rows} rows to label)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--corpus", default=str(config.DATA_RAW_DIR / "wiki_corpus.jsonl.gz"))
    p.add_argument("--nodes", default=str(config.DATA_OUTPUT_DIR / "run3"))
    p.add_argument("--n", type=int, default=100, help="sample size")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--limit", type=int, default=0, help="run only the first chunks of the sample")
    p.add_argument("--label", type=int, default=30, help="chunks in the hand-labelling sheet")
    p.add_argument("--model", default="qwen3:8b")
    p.add_argument("--host", default="http://localhost:11434")
    p.add_argument("--compare-only", action="store_true")
    args = p.parse_args()

    nodes = load_nodes(Path(args.nodes))
    sample = draw_sample(Path(args.corpus), args.n, args.seed)
    print(f"sample: {len(sample)} chunks {dict(Counter(c['group'] for c in sample))}, seed {args.seed}")
    if args.limit:
        sample = sample[: args.limit]
    qwen_path, spacy_path = OUT_DIR / "ner_sample_qwen.jsonl", OUT_DIR / "ner_sample_spacy.jsonl"
    if not args.compare_only:
        run_qwen(sample, qwen_path, args.model, args.host)
    run_spacy(sample, spacy_path, nodes)
    compare(sample, read_jsonl(qwen_path), read_jsonl(spacy_path), nodes,
            OUT_DIR / "ner_compare_summary.csv", OUT_DIR / "ner_label_sheet.csv", args.label)


if __name__ == "__main__":
    main()
