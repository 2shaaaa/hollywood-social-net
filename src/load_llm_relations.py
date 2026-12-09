"""Load the LLM relations (data/processed/llm_relations.csv, from llm_postprocess) into the Neo4j
graph that load_neo4j built, as extra edges between nodes already there.

Only rows whose head and tail both link to a graph node (head_qid and tail_qid set) are loaded.
Edge types are the relation names: REPLACED_IN_ROLE, REPRESENTED_BY, DECLINED_ROLE,
CONSIDERED_FOR_ROLE, LEFT_PROJECT, CONFLICT_WITH. An edge is keyed by its two ends and the article
it was read in (`context`, the article's qid, as the spaCy REPLACED_IN_ROLE edges are), except
REPRESENTED_BY, keyed by its two ends only. So an edge spaCy or Wikidata already made is reused
and only gets the LLM properties; a new one is marked created_by = "llm".

Edge properties: llm = true, llm_source ("model", or "wider cue" for the less sure ones),
evidence (list of sentences), role, article_qids, weight (1 on new edges).

Rerunning is safe: LLM-made edges are deleted and LLM properties removed first.
These edge types are not in the GDS projection (gds_stats uses COLLABORATED_WITH / CO_STARRED_WITH),
so the run3 network statistics do not change.

Usage:
    python -m src.load_llm_relations                     # asks for the password
    python -m src.load_llm_relations --model-only        # skip the "wider cue" rows
    NEO4J_PASSWORD=... python -m src.load_llm_relations
"""
import argparse
import csv
import getpass
import os
from collections import defaultdict
from pathlib import Path

from neo4j import GraphDatabase

from . import config

RELATIONS = ("REPLACED_IN_ROLE", "REPRESENTED_BY", "DECLINED_ROLE", "CONSIDERED_FOR_ROLE", "LEFT_PROJECT", "CONFLICT_WITH")
BATCH_SIZE = 500


def read_edges(path: Path, model_only: bool) -> tuple[dict, dict]:
    """type -> list of edge rows (rows for the same edge merged), and counts of skipped rows."""
    edges, skipped = defaultdict(dict), defaultdict(int)
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if not (r["head_qid"] and r["tail_qid"]):
                skipped["an end not in the graph"] += 1
                continue
            if model_only and r["source"] != "model":
                skipped["wider cue"] += 1
                continue
            context = "" if r["type"] == "REPRESENTED_BY" else r["article_qid"]
            key = (r["head_qid"], r["tail_qid"], context)
            e = edges[r["type"]].setdefault(key, {"src": r["head_qid"], "tgt": r["tail_qid"], "context": context,
                                                   "evidence": [], "roles": [], "articles": [], "sources": set()})
            e["evidence"].append(r["evidence"])
            if r["role"] and r["role"] not in e["roles"]:
                e["roles"].append(r["role"])
            if r["article_qid"] not in e["articles"]:
                e["articles"].append(r["article_qid"])
            e["sources"].add(r["source"])
    out = {}
    for t, by_key in edges.items():
        out[t] = [{"src": e["src"], "tgt": e["tgt"], "context": e["context"], "evidence": e["evidence"],
                   "articles": e["articles"], "role": "; ".join(e["roles"]),
                   "source": "model" if "model" in e["sources"] else "wider cue"} for e in by_key.values()]
    return out, skipped


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--relations", default=str(config.DATA_PROCESSED_DIR / "llm_relations.csv"))
    p.add_argument("--uri", default="bolt://localhost:7687")
    p.add_argument("--user", default="neo4j")
    p.add_argument("--password", default=os.environ.get("NEO4J_PASSWORD"))
    p.add_argument("--model-only", action="store_true", help='leave out the "wider cue" rows')
    args = p.parse_args()

    edges, skipped = read_edges(Path(args.relations), args.model_only)
    print(f"{sum(len(v) for v in edges.values())} edges to load; skipped rows: {dict(skipped)}")
    password = args.password or getpass.getpass(f"Neo4j password for {args.user}: ")

    driver = GraphDatabase.driver(args.uri, auth=(args.user, password))
    with driver.session() as s:
        types = "|".join(RELATIONS)
        n = s.run(f"MATCH ()-[r:{types}]->() WHERE r.created_by = 'llm' DELETE r RETURN count(r) AS n").single()["n"]
        m = s.run(f"MATCH ()-[r:{types}]->() WHERE r.llm REMOVE r.llm, r.llm_source, r.evidence, r.role, r.article_qids "
                  "RETURN count(r) AS n").single()["n"]
        print(f"reset: deleted {n} LLM edges, cleared LLM properties on {m} others")

        for t in RELATIONS:
            rows = edges.get(t, [])
            key = "" if t == "REPRESENTED_BY" else " {context: row.context}"
            query = ("UNWIND $rows AS row "
                     "MATCH (a:Entity {id: row.src}), (b:Entity {id: row.tgt}) "
                     f"MERGE (a)-[r:{t}{key}]->(b) "
                     "ON CREATE SET r.created_by = 'llm', r.weight = 1.0 "
                     "SET r.llm = true, r.llm_source = row.source, r.evidence = row.evidence, "
                     "r.role = row.role, r.article_qids = row.articles "
                     "RETURN count(r) AS n")
            done = 0
            for i in range(0, len(rows), BATCH_SIZE):
                done += s.run(query, rows=rows[i:i + BATCH_SIZE]).single()["n"]
            new = s.run(f"MATCH ()-[r:{t}]->() WHERE r.created_by = 'llm' RETURN count(r) AS n").single()["n"]
            print(f"  {t}: {done}/{len(rows)} written ({new} new, {done - new} already in the graph)")

        total = s.run("MATCH ()-[r]->() WHERE r.llm RETURN count(r) AS n").single()["n"]
        print(f"Done. {total} relationships carry LLM evidence.")
    driver.close()


if __name__ == "__main__":
    main()
