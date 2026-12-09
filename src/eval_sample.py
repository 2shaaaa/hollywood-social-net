"""Precision check of the text-extracted edges: draw a stratified sample to label by hand, then
score the labels with Wilson 95% intervals.

Two sets of edges are checked:
  * LLM edges (qwen3:8b, data/processed/llm_relations.csv, rows whose two ends are graph nodes),
    one edge per (type, head, tail, article) as load_llm_relations merges them. Sampled by
    relation type (the strata): every type gets min(its size, --min-per-type) edges, the rest of
    --n is shared out in proportion to what is left of each type.
  * Rule-based (spaCy) edges from run3, all of them: the 10 REPLACED_IN_ROLE edges and the
    REPRESENTED_BY edges read from Wikipedia text (the Wikidata P1875 ones are not text edges).
An edge in both sets is listed once, with in_llm = 1 and in_rule = 1, and counts for both.

Step 1, sample (seeded, so the same sample comes back):
    python -m src.eval_sample sample            # writes data/eval/edge_sample.csv + edge_sample_meta.json
Step 2, open edge_sample.csv and fill the `correct` column, reading the evidence sentence:
    1 = the text says this relation, between these two ends, in this direction
    0 = it does not (wrong type, wrong person, wrong direction, or the sentence says something else)
    ? or empty = cannot tell (left out of the scores)
  The question is whether the edge is true by the text, not whether its type is the most precise
  one possible: the types are fixed, and a stronger fact supports a weaker type.
  What each type means (head -> tail):
    REPLACED_IN_ROLE     new person -> the person they replaced (same role or job)
    DECLINED_ROLE        person -> film: the person was offered a part or job and said no
    CONSIDERED_FOR_ROLE  person -> film: the person was a candidate for a part or job at some point
    LEFT_PROJECT         person -> film: the person was attached, then left or was fired
    CONFLICT_WITH        person -> person or studio: a stated quarrel, dispute, clash or lawsuit
    REPRESENTED_BY       person -> agency: the agency represents the person
  Labelling rules (fixed while labelling the sample; apply them the same way to every row):
    Reading the text
      R1  Pronoun or surname only ("He left...", "Dano"): look up the previous sentence in the
          article (data/raw/wiki_corpus.jsonl.gz); if it names the person, label as usual.
          ? only if the article still does not say who it is.
      R2  Evidence is the wrong sentence (it does not name the person, the next or previous
          sentence states the relation): label the relation (1 if that sentence states it), note
          "wrong evidence sentence". The edge is judged, not the pointer to its sentence.
      R3  Evidence cut short by the sentence splitter ("Mr.", "James L.", "M. Night") or starting
          with a section heading ("== ... =="): read the full sentence in the article and label it.
      R4  Role field wrong or not needed (e.g. "singing", a role on CONFLICT_WITH): does not
          change the label; note it.
    CONSIDERED_FOR_ROLE
      R5  1 for any candidate: considered, first choice, offered, approached, recommended,
          auditioned, screen tested, wanted, in talks, met about the part, attached.
      R6  1 also for the person who got the part in the end, when the text shows them as a
          candidate in the casting ("...also considered for the role, which went to X").
      R7  "Attached" / "in talks" with no word that the person left: CONSIDERED_FOR_ROLE (1),
          not LEFT_PROJECT.
    DECLINED_ROLE
      R8  The person must say no. Unavailable, busy, rejected after an audition, refused by the
          studio, or turned down by someone else (an agent, a manager, parents): 0.
      R9  Declined at first and accepted later ("initially turned down"): 1, note it.
      R10 A conditional refusal ("refused to make the film if X distributed") is not declining
          the part: 0.
    LEFT_PROJECT
      R11 Dropped out, withdrew, left, or was fired: 1, also if rehired later (note it).
      R12 Negation ("rather than withdraw") or leaving something else (a stage show): 0.
    REPLACED_IN_ROLE
      R13 head must be the person who took over. The one who decided the change ("Miller
          recast...", "LeRoy had Thorpe replaced"), two people both replaced, a mere offer to
          recast, or replacing a thing (a shot, a prop): 0.
    CONFLICT_WITH
      R14 A person -> studio edge is 1 when the conflict is with the studio's head acting for the
          studio (contract, pay, studio decisions) or is a lawsuit against the studio; 0 for a
          private quarrel with someone who merely works there. No direction.
    REPRESENTED_BY
      R15 "Clients" of the agency, or of its founder, president or an agent while at it: 1, note
          "indirect" when it goes through a person. A past client ("early clients") is 1.
          A merged or renamed agency (APA -> Independent Artist Group) is the same agency.
  Write anything worth keeping (e.g. "right type, wrong direction") in `note`, in English.
Step 3, score:
    python -m src.eval_sample score             # prints the table, writes data/eval/edge_precision.csv

Scores: precision per type with a Wilson 95% interval, using the finite population correction
when a type is sampled in large part; overall LLM precision as the stratified estimate
sum(N_h / N * p_h) with a normal 95% interval; rule-based precision over all its edges.
"""
import argparse
import csv
import json
import math
import random
from collections import defaultdict
from pathlib import Path

from . import config

EVAL_DIR = config.ROOT_DIR / "data" / "eval"
RUN_DIR = config.DATA_OUTPUT_DIR / "run3"
Z = 1.959964
COLUMNS = ["sample_id", "type", "head", "tail", "role", "film", "evidence", "correct", "note",
           "in_llm", "llm_source", "in_rule", "head_qid", "tail_qid", "context"]


def load_names(run_dir: Path) -> dict:
    names = {}
    for f, col in [("nodes_actors", "name"), ("nodes_directors", "name"), ("nodes_films", "title"),
                   ("nodes_studios", "name"), ("nodes_agencies", "name")]:
        with (run_dir / f"{f}.csv").open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                names.setdefault(r["qid"], r[col])
    return names


def edge_key(typ: str, head: str, tail: str, context: str) -> tuple:
    return (typ, head, tail, "" if typ == "REPRESENTED_BY" else context)


def load_llm_edges(path: Path) -> dict:
    """key -> edge, rows of the same edge merged (as load_llm_relations does)."""
    edges = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if not (r["head_qid"] and r["tail_qid"]):
                continue
            key = edge_key(r["type"], r["head_qid"], r["tail_qid"], r["article_qid"])
            e = edges.setdefault(key, {"type": r["type"], "head": r["head"], "tail": r["tail"], "head_qid": r["head_qid"],
                                       "tail_qid": r["tail_qid"], "context": key[3], "roles": [], "films": [],
                                       "evidence": [], "sources": set()})
            for field, value in (("roles", r["role"]), ("films", r["article_title"]), ("evidence", r["evidence"])):
                if value and value not in e[field]:
                    e[field].append(value)
            e["sources"].add(r["source"])
    return edges


def load_rule_edges(run_dir: Path, names: dict) -> dict:
    edges = {}
    with (run_dir / "replaced_in_role_edges_evidence.csv").open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            key = edge_key("REPLACED_IN_ROLE", r["new_actor_qid"], r["old_actor_qid"], r["film_qid"])
            e = edges.setdefault(key, {"type": "REPLACED_IN_ROLE", "head": names.get(r["new_actor_qid"], ""),
                                       "tail": names.get(r["old_actor_qid"], ""), "head_qid": r["new_actor_qid"],
                                       "tail_qid": r["old_actor_qid"], "context": r["film_qid"], "roles": [],
                                       "films": [names.get(r["film_qid"], "")], "evidence": []})
            if r["sentence"] not in e["evidence"]:
                e["evidence"].append(r["sentence"])
    with (run_dir / "represented_by_evidence.csv").open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if "wikipedia_text" not in r["sources"]:
                continue
            key = edge_key("REPRESENTED_BY", r["person_qid"], r["agency_qid"], "")
            e = edges.setdefault(key, {"type": "REPRESENTED_BY", "head": names.get(r["person_qid"], ""),
                                       "tail": r["agency_name"], "head_qid": r["person_qid"], "tail_qid": r["agency_qid"],
                                       "context": "", "roles": [], "films": [], "evidence": []})
            if r["sentence"] and r["sentence"] not in e["evidence"]:
                e["evidence"].append(r["sentence"])
    return edges


def allocate(sizes: dict, n: int, floor: int) -> dict:
    """min(size, floor) per stratum, then the rest of n in proportion to what each has left
    (largest remainder), never more than a stratum holds."""
    alloc = {h: min(s, floor) for h, s in sizes.items()}
    rest = min(n, sum(sizes.values())) - sum(alloc.values())
    while rest > 0:
        left = {h: sizes[h] - alloc[h] for h in sizes if sizes[h] > alloc[h]}
        total = sum(left.values())
        shares = {h: rest * v / total for h, v in left.items()}
        add = {h: min(int(s), left[h]) for h, s in shares.items()}
        for h in sorted(shares, key=lambda h: shares[h] - int(shares[h]), reverse=True)[:rest - sum(add.values())]:
            add[h] = min(add[h] + 1, left[h])
        if not any(add.values()):
            break
        for h, a in add.items():
            alloc[h] += a
        rest -= sum(add.values())
    return alloc


def cmd_sample(args):
    out = Path(args.out)
    if out.exists() and not args.force:
        with out.open(newline="", encoding="utf-8-sig") as fh:
            if any(r.get("correct", "").strip() for r in csv.DictReader(fh)):
                raise SystemExit(f"{out} already has labels; pass --force to overwrite it.")
    names = load_names(Path(args.run))
    llm = load_llm_edges(Path(args.relations))
    rule = load_rule_edges(Path(args.run), names)

    by_type = defaultdict(list)
    for key in sorted(llm):
        by_type[key[0]].append(key)
    sizes = {t: len(v) for t, v in by_type.items()}
    alloc = allocate(sizes, args.n, args.min_per_type)
    rng = random.Random(args.seed)
    drawn = set()
    for t in sorted(by_type):
        drawn.update(rng.sample(by_type[t], alloc[t]))

    rows = []
    for key in sorted(drawn | set(rule)):
        e = llm.get(key) or rule[key]
        evidence = list(e["evidence"])
        if key in rule:  # an edge both made: show the rule's sentence too
            evidence += [s for s in rule[key]["evidence"] if s not in evidence]
        rows.append({"type": e["type"], "head": e["head"], "tail": e["tail"] or names.get(e["tail_qid"], ""),
                     "role": "; ".join(e["roles"]), "film": "; ".join(e["films"]),
                     "evidence": " || ".join(evidence), "correct": "", "note": "",
                     # in_llm = drawn in the LLM sample (an LLM edge only kept for the rule census is 0 here,
                     # so the LLM scores stay a random sample); llm_source shows any LLM edge
                     "in_llm": int(key in drawn), "in_rule": int(key in rule),
                     "llm_source": ("model" if "model" in llm[key]["sources"] else "wider cue") if key in llm else "",
                     "head_qid": e["head_qid"], "tail_qid": e["tail_qid"], "context": e["context"]})
    rng.shuffle(rows)
    for i, r in enumerate(rows, 1):
        r["sample_id"] = i

    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8-sig") as fh:  # BOM so Excel reads the accents
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    rule_sizes = defaultdict(int)
    for key in rule:
        rule_sizes[key[0]] += 1
    meta = {"seed": args.seed, "n": args.n, "min_per_type": args.min_per_type, "relations": args.relations,
            "llm_population": sizes, "llm_sample": alloc, "rule_population": dict(rule_sizes),
            "overlap_llm_rule": sum(1 for k in rule if k in llm)}
    Path(args.meta).write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(f"{len(rows)} edges to label -> {out}")
    print(f"{'type':<22}{'LLM edges':>10}{'sampled':>9}{'rule edges':>12}")
    for t in sorted(set(sizes) | set(rule_sizes)):
        print(f"{t:<22}{sizes.get(t, 0):>10}{alloc.get(t, 0):>9}{rule_sizes.get(t, 0):>12}")
    print(f"LLM edges also made by the rules: {meta['overlap_llm_rule']}; meta -> {args.meta}")


def label(value: str):
    v = value.strip().lower()
    if v in ("1", "y", "yes", "true", "đúng", "d"):
        return 1
    if v in ("0", "n", "no", "false", "sai", "s"):
        return 0
    return None


def wilson(k: int, n: int, population: int | None = None) -> tuple[float, float]:
    """Wilson 95% interval; with a population size, the variance is shrunk by the finite
    population correction (n_eff = n / fpc)."""
    if n == 0:
        return (float("nan"), float("nan"))
    if population and population > 1 and n >= population:
        return (k / n, k / n)
    fpc = (population - n) / (population - 1) if population and population > 1 else 1.0
    n_eff = n / fpc
    p = k / n
    z2 = Z * Z
    centre = (p + z2 / (2 * n_eff)) / (1 + z2 / n_eff)
    half = Z * math.sqrt(p * (1 - p) / n_eff + z2 / (4 * n_eff * n_eff)) / (1 + z2 / n_eff)
    return (max(0.0, centre - half), min(1.0, centre + half))


def cmd_score(args):
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    with Path(args.out).open(newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    unlabeled = sum(1 for r in rows if label(r["correct"]) is None)

    groups = defaultdict(lambda: [0, 0])  # (set, type) -> [correct, labeled]
    for r in rows:
        y = label(r["correct"])
        if y is None:
            continue
        for which, flag in (("llm", r["in_llm"]), ("rule", r["in_rule"])):
            if flag == "1":
                for t in (r["type"], "ALL"):
                    groups[(which, t)][0] += y
                    groups[(which, t)][1] += 1
        if r["in_llm"] == "1":
            groups[("llm " + r["llm_source"], "ALL")][0] += y
            groups[("llm " + r["llm_source"], "ALL")][1] += 1

    out_rows = []
    pops = {"llm": meta["llm_population"], "rule": meta["rule_population"]}
    for which in ("llm", "rule"):
        for t in sorted(pops[which]):
            k, n = groups[(which, t)]
            N = pops[which][t]
            lo, hi = wilson(k, n, N)
            out_rows.append({"edges": which, "type": t, "population": N, "labeled": n, "correct": k,
                             "precision": k / n if n else float("nan"), "ci_low": lo, "ci_high": hi})
        # overall
        N_all = sum(pops[which].values())
        if which == "llm":
            est, var = 0.0, 0.0
            for t, N in pops[which].items():
                k, n = groups[(which, t)]
                if n == 0:
                    continue
                p, w = k / n, N / N_all
                est += w * p
                fpc = (N - n) / (N - 1) if N > 1 else 0.0
                var += w * w * p * (1 - p) / n * fpc if n > 0 else 0.0
            covered = sum(N for t, N in pops[which].items() if groups[(which, t)][1])
            est = est * N_all / covered if covered else float("nan")
            half = Z * math.sqrt(var) * N_all / covered if covered else float("nan")
            k, n = groups[(which, "ALL")]
            out_rows.append({"edges": which, "type": "ALL (stratified)", "population": N_all, "labeled": n, "correct": k,
                             "precision": est, "ci_low": max(0.0, est - half), "ci_high": min(1.0, est + half)})
            for src in ("model", "wider cue"):
                k, n = groups[("llm " + src, "ALL")]
                lo, hi = wilson(k, n)
                out_rows.append({"edges": f"llm ({src})", "type": "ALL (sample, unweighted)", "population": "",
                                 "labeled": n, "correct": k, "precision": k / n if n else float("nan"),
                                 "ci_low": lo, "ci_high": hi})
        else:
            k, n = groups[(which, "ALL")]
            lo, hi = wilson(k, n, N_all)
            out_rows.append({"edges": which, "type": "ALL", "population": N_all, "labeled": n, "correct": k,
                             "precision": k / n if n else float("nan"), "ci_low": lo, "ci_high": hi})

    print(f"{len(rows)} rows, {len(rows) - unlabeled} labeled, {unlabeled} not labeled (left out)")
    print(f"{'edges':<16}{'type':<26}{'N':>6}{'labeled':>9}{'correct':>9}{'precision':>11}   95% CI")
    for r in out_rows:
        fmt = lambda x: f"{x:.3f}" if isinstance(x, float) and not math.isnan(x) else "  -  "
        print(f"{r['edges']:<16}{r['type']:<26}{str(r['population']):>6}{r['labeled']:>9}{r['correct']:>9}"
              f"{fmt(r['precision']):>11}   [{fmt(r['ci_low'])}, {fmt(r['ci_high'])}]")
    with Path(args.scores).open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out_rows[0]))
        w.writeheader()
        w.writerows(out_rows)
    print(f"-> {args.scores}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["sample", "score"])
    p.add_argument("--relations", default=str(config.DATA_PROCESSED_DIR / "llm_relations.csv"))
    p.add_argument("--run", default=str(RUN_DIR))
    p.add_argument("--out", default=str(EVAL_DIR / "edge_sample.csv"), help="the file to label")
    p.add_argument("--meta", default=str(EVAL_DIR / "edge_sample_meta.json"))
    p.add_argument("--scores", default=str(EVAL_DIR / "edge_precision.csv"))
    p.add_argument("--n", type=int, default=180, help="LLM edges to sample")
    p.add_argument("--min-per-type", type=int, default=20)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--force", action="store_true", help="overwrite a sample file that already has labels")
    args = p.parse_args()
    cmd_sample(args) if args.command == "sample" else cmd_score(args)


if __name__ == "__main__":
    main()
