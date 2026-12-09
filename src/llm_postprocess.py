"""Clean the relations written by llm_extract and link their names to the run3 graph nodes.

Reads data/processed/llm_extract.jsonl (one line per chunk) and, for each relation:
  1. re-checks those dropped only for "no cue word" against a wider cue list (EXTRA_CUES), so the
     model's call is not lost to a missing phrase ("entered talks", "was removed"); these must also
     name their head person in the evidence sentence, and are marked source = "wider cue";
  2. drops generic names ("agent", "the same agency", "military officers") and fictional
     characters ("Sofia (character)"), and CONFLICT_WITH tails that are not a PERSON or STUDIO;
  3. replaces a surname or a misspelled name ("Riskin", "Julie Roberts") with the full name used
     in the article, when exactly one full name there ends with that surname;
  4. links head and tail to the qid of a run3 node (actors, directors, films, studios, agencies);
     the article's own film (or agency) gets the article's qid;
  5. splits "Affleck and Damon" into one relation each, and keeps one row per (type, head, tail, article).
Works on a file still being written (a half-written last line is skipped).

Output: data/processed/llm_relations.csv (kept) and llm_relations_dropped.csv (with a reason).

Usage:
    python -m src.llm_postprocess
"""
import argparse
import csv
import gzip
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from . import config
from .llm_extract import RELATION_TYPES, _norm, check_relation

# Cue phrases added to RELATION_TYPES' own, for the re-check of "no cue word" drops only.
EXTRA_CUES = {
    "REPLACED_IN_ROLE": "instead of, succeeded, substitute, took the role, took the part",
    "REPRESENTED_BY": "represented, representing, agency",
    "DECLINED_ROLE": "said no, not interested, uninterested, unavailable, pass on, passing on, refusal",
    "CONSIDERED_FOR_ROLE": "talks, candidate, suggested, wanted, eyed, pursued, lobbied, shortlist, attached, interested, "
                           "tested, read for, met with, contacted, campaigned, sounded out",
    "LEFT_PROJECT": "removed, pulled out, backed out, walked off, let go, dismissed, resigned, abandoned, left",
    "CONFLICT_WITH": "unhappy, fell out, quarrel, hostil, animosit, friction, at odds, objected, battle, rift, "
                     "displeas, furious, angered, resent",
}
WIDE_CUE_RE = {
    t: re.compile(r"\b(" + "|".join(re.escape(c.strip()) for c in (cues + ", " + EXTRA_CUES[t]).split(",")) + r")", re.I)
    for t, (_, cues) in RELATION_TYPES.items()
}

_GENERIC_START = re.compile(r"^(the|a|an|his|her|their|its|this|that|other|another|several|some|many|both|various)\b|.*'s (family|agent|agency|estate|team)$", re.I)
_GENERIC_WORDS = {"agent", "agents", "agency", "agencies", "studio", "studios", "producer", "producers", "director",
                  "directors", "actor", "actors", "actress", "cast", "crew", "executives", "officers", "writer", "writers"}
# Words that start a capitalised run of words but are not part of a name ("Director Robert Riskin").
_NOT_FIRST_NAME = {"the", "a", "an", "in", "on", "at", "after", "before", "when", "while", "although", "though", "but",
                   "and", "however", "director", "actor", "actress", "producer", "writer", "screenwriter", "composer",
                   "cinematographer", "editor", "studio", "star", "co", "mr", "mrs", "miss", "ms", "sir", "dame",
                   "if", "as", "by", "dr", "himself", "herself", "producers", "directors", "for", "with", "from", "to", "of", "then", "during", "since", "until", "both"}
_JOB_TITLES = {"ceo", "president", "chairman", "chairwoman", "chief", "executive", "head", "founder", "agent", "producer"}
_NAME_RUN = re.compile(r"\b(?:[A-Z][\w'’.\-]*\s+){1,3}[A-Z][\w'’\-]+")


def generic_reason(name: str, typ: str) -> str | None:
    if "(character)" in name.lower():
        return "fictional character"
    if typ in ("PERSON", "AGENCY", "STUDIO"):
        if name[:1].islower() or _GENERIC_START.match(name) or set(_norm(name).split()) <= _GENERIC_WORDS:
            return f"generic name {name!r}"
    return None


def load_chunks(path: Path) -> list[dict]:
    """Rows of llm_extract.jsonl, the last one kept for a chunk written twice; a broken line is skipped."""
    rows = {}
    with path.open() as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            rows[(r["qid"], r["revid"], r["chunk"])] = r
    return list(rows.values())


def load_nodes(out_dir: Path) -> tuple[dict, dict, dict]:
    """norm name -> set of qids for persons (actors + directors) and for films/studios/agencies, and
    film qid -> names of the persons who acted in or directed it (edges.csv)."""
    person, other, name_of, film_people = defaultdict(set), defaultdict(set), {}, defaultdict(set)
    for f in ("nodes_actors", "nodes_directors"):
        for r in csv.DictReader((out_dir / f"{f}.csv").open()):
            person[_norm(r["name"])].add(r["qid"])
            name_of[r["qid"]] = r["name"]
    for r in csv.DictReader((out_dir / "edges.csv").open()):
        if r["relation"] in ("ACTED_IN", "DIRECTED") and r["source"] in name_of:
            film_people[r["target"]].add(name_of[r["source"]])
    for f, col in (("nodes_films", "title"), ("nodes_studios", "name"), ("nodes_agencies", "name")):
        for r in csv.DictReader((out_dir / f"{f}.csv").open()):
            other[_norm(r[col])].add(r["qid"])
            caps = [w[0] for w in r[col].split() if w[:1].isupper()]
            if f == "nodes_agencies" and len(caps) >= 3:  # "CAA" for Creative Artists Agency
                other["".join(caps).lower()].add(r["qid"])
    return person, other, film_people


def _strip_paren(title: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", title)


def full_names(article: str) -> dict:
    """surname (norm) -> Counter of full names (2-4 capitalised words on one line, not across a
    sentence end) in the article."""
    out = defaultdict(Counter)
    for line in article.splitlines():
        for m in _NAME_RUN.finditer(line):
            words = []
            for w in m.group(0).split():
                words.append(w)
                if w.endswith(".") and len(w.strip(".")) > 1:  # "Rocky. Stallone": a sentence end, not an initial
                    words = []
            for i, w in enumerate(words):
                if w.lower() in _JOB_TITLES:
                    words = words[i + 1:]
                    break
            while words and words[0].lower().strip(".") in _NOT_FIRST_NAME:
                words = words[1:]
            if len(words) >= 2:
                out[_norm(words[-1])][" ".join(words)] += 1
    return out


def resolve_person(name: str, evidence: str, article_norm: str, names: dict, person_index: dict,
                   cast: set = frozenset()) -> tuple[str, str]:
    """(name to use, how). A full name found in the article is kept. Otherwise each word of the name,
    those in the evidence sentence first, is looked up as a surname: the full names in the article
    ending with it (graph persons preferred) are taken if there is one, or one named at least twice
    as often as any other ("Howard" -> "Ron Howard" in Apollo 13). So "Riskin" -> "Robert Riskin",
    and a misnamed "Ridley Scott" for "Ridley" in the evidence -> "John Ridley". A surname with no
    full name in the article is looked up in `cast`, the graph persons who acted in or directed the
    film ("Malick" -> "Terrence Malick")."""
    n = _norm(name)
    if len(n.split()) >= 2 and f" {n} " in f" {article_norm} ":
        return name, "as given"
    ev_words = set(_norm(evidence).split())
    words = sorted(dict.fromkeys(reversed(n.split())), key=lambda w: w not in ev_words)
    for w in words:
        if len(w) <= 2:
            continue
        cands = names.get(w, Counter())
        in_graph = Counter({c: k for c, k in cands.items() if _norm(c) in person_index})
        ranked = (in_graph or cands).most_common(2)
        if ranked and (len(ranked) == 1 or ranked[0][1] >= 2 * ranked[1][1]):
            full = ranked[0][0]
            return full, "as given" if _norm(full) == n else "resolved"
        if ranked:
            return name, "ambiguous"
        in_cast = [c for c in cast if _norm(c).split()[-1:] == [w]]
        if len(in_cast) == 1:
            return in_cast[0], "resolved"
    return name, "unresolved"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--extract", default=str(config.DATA_PROCESSED_DIR / "llm_extract.jsonl"))
    p.add_argument("--corpus", default=str(config.DATA_RAW_DIR / "wiki_corpus.jsonl.gz"))
    p.add_argument("--nodes", default=str(config.DATA_OUTPUT_DIR / "run3"))
    p.add_argument("--out", default=str(config.DATA_PROCESSED_DIR / "llm_relations.csv"))
    args = p.parse_args()

    articles = {}
    with gzip.open(args.corpus, "rt") as f:
        for line in f:
            d = json.loads(line)
            articles[d["qid"]] = d.get("scanned_text") or ""
    person_index, other_index, film_people = load_nodes(Path(args.nodes))
    chunks = load_chunks(Path(args.extract))
    names_cache, article_norm_cache = {}, {}

    kept, dropped, seen, how_count = [], [], set(), Counter()
    for c in chunks:
        article_qid, title = c["qid"], c["title"]
        if article_qid not in names_cache:
            names_cache[article_qid] = full_names(articles.get(article_qid, ""))
            article_norm_cache[article_qid] = _norm(articles.get(article_qid, ""))
        title_type = "AGENCY" if c["kind"] == "agency" else "FILM"
        cands = [(r, "model") for r in c["relations"]]
        cands += [(r, "wider cue") for r in c["dropped"] if r.get("drop_reason") == "no cue word"]
        # llm_extract once took every article's title for a FILM, so agency articles lost their REPRESENTED_BY
        cands += [(r, "agency title") for r in c["dropped"] if title_type == "AGENCY" and " is FILM, not " in r.get("drop_reason", "")]
        split = []  # "Affleck and Damon" -> one relation each
        for r, source in cands:
            for side in ("head", "tail"):
                if r[f"{side}_type"] == "PERSON" and re.search(r" (and|&) ", r[side]):
                    split += [({**r, side: part.strip()}, source) for part in re.split(r",| and | & ", r[side]) if part.strip()]
                    break
            else:
                split.append((r, source))
        for r, source in split:
            r = {k: v for k, v in r.items() if k != "drop_reason"}
            base = {"type": r["type"], "head": r["head"], "tail": r["tail"], "role": r.get("role", ""),
                    "article_qid": article_qid, "article_title": title, "evidence": r["evidence"], "source": source,
                    "revid": c["revid"], "chunk": c["chunk"]}
            reason = None
            if source == "agency title":
                source = "wider cue" if check_relation(r, c["text"], title, title_type=title_type) else "model"
            if source == "wider cue":
                reason = check_relation(r, c["text"], title, cues=WIDE_CUE_RE, title_type=title_type)
                ev_words = set(_norm(r["evidence"]).split())
                if not reason and not any(len(w) > 2 and w in ev_words for w in _norm(r["head"]).split()):
                    reason = "head not in the evidence sentence"  # these looser ones must name their person there
            base["source"] = source
            for name, typ in ((r["head"], r["head_type"]), (r["tail"], r["tail_type"])):
                reason = reason or generic_reason(name, title_type if _norm(name) == _norm(title) else typ)
            tail_type = title_type if _norm(r["tail"]) == _norm(title) else r["tail_type"]
            if not reason and r["type"] == "CONFLICT_WITH" and tail_type not in ("PERSON", "STUDIO", "AGENCY"):
                reason = f"tail is {tail_type}, not PERSON, STUDIO or AGENCY"
            if reason:
                dropped.append({**base, "reason": reason})
                continue

            row = dict(base)
            for side in ("head", "tail"):
                name, typ = r[side], r[f"{side}_type"]
                if _norm(name) == _norm(title) or _norm(name) == _norm(_strip_paren(title)):
                    row[side], row[f"{side}_qid"], row[f"{side}_how"] = title, article_qid, "article"
                    continue
                if typ == "PERSON":
                    name, how = resolve_person(name, r["evidence"], article_norm_cache[article_qid], names_cache[article_qid], person_index,
                                               film_people.get(article_qid, set()))
                    qids = person_index.get(_norm(name), set())
                else:
                    how = "as given"
                    qids = other_index.get(_norm(name), set()) or other_index.get(_norm(_strip_paren(name)), set())
                row[side], row[f"{side}_how"] = name, how if how != "resolved" else f"resolved from {r[side]!r}"
                row[f"{side}_qid"] = next(iter(qids)) if len(qids) == 1 else ""
                how_count[how] += 1  # noqa
            key = (row["type"], _norm(row["head"]), _norm(row["tail"]), article_qid)
            if _norm(row["head"]) == _norm(row["tail"]):
                dropped.append({**base, "reason": "head == tail after name resolution"})
            elif key in seen:
                dropped.append({**base, "reason": "duplicate"})
            else:
                seen.add(key)
                kept.append(row)

    cols = ["type", "head", "head_qid", "head_how", "tail", "tail_qid", "tail_how", "role", "article_qid", "article_title",
            "evidence", "source", "revid", "chunk"]
    out = Path(args.out)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(kept)
    drop_path = out.with_name(out.stem + "_dropped.csv")
    with drop_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["reason"] + [c for c in cols if c in dropped[0]] if dropped else ["reason"])
        w.writeheader()
        w.writerows(dropped)

    both = sum(1 for r in kept if r["head_qid"] and r["tail_qid"])
    print(f"{len(chunks)} chunks, {len(articles)} articles in corpus")
    print(f"kept {len(kept)} relations ({sum(r['source'] == 'wider cue' for r in kept)} from the wider cue list), "
          f"{both} with both ends linked to a graph node")
    print("  by type:", dict(Counter(r["type"] for r in kept).most_common()))
    print("  names:", dict(how_count.most_common()))
    print(f"dropped {len(dropped)}:", dict(Counter(re.sub(r" ['\"].*", "", d["reason"]) for d in dropped).most_common(8)))
    print(f"wrote {out} and {drop_path}")


if __name__ == "__main__":
    main()
