"""LLM extraction of entities and text-only relations from the saved Wikipedia corpus, with a local
model served by Ollama (default qwen3:8b).

Reads data/raw/wiki_corpus.jsonl.gz (written by build_corpus), splits each article's
`scanned_text` into chunks of whole paragraphs, and asks the model for entities (PERSON, FILM,
STUDIO, AGENCY, AWARD) and relations, constrained to a JSON schema through Ollama's `format`
parameter. Chunks without any relation cue word ("replaced", "turned down", "client"...) are
skipped unless --all-chunks. Sentences are numbered and the model names its evidence sentence by
number; a relation is kept only if that sentence holds a cue word of its type, both names occur
in the chunk and their types fit the relation (rejected ones go to "dropped"). One output line
per chunk is appended and flushed, so an interrupted run resumes where it stopped (chunks
already in --out with the same revid are skipped).

Usage:
    ollama serve   # or: brew services start ollama
    python -m src.llm_extract --limit 5            # try on a few articles
    python -m src.llm_extract --kind agency
    python -m src.llm_extract                      # whole corpus
    python -m src.llm_extract --no-entities        # relations only, much faster
    OLLAMA_NUM_PARALLEL=2 ollama serve, then --workers 2   # 2 chunks at once (no gain on an M1)
"""
import argparse
import gzip
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from . import config

ENTITY_TYPES = ["PERSON", "FILM", "STUDIO", "AGENCY", "AWARD"]
# type: (definition, cue words). Cue words match as word starts ("replace" also matches "replaced").
# A relation needs one in its evidence sentence;
# paragraphs with no cue word at all are not sent to the model (see has_cue).
RELATION_TYPES = {
    "REPLACED_IN_ROLE": ("head (PERSON) took over a part or job on the film that tail (PERSON) had been cast in or hired for",
                         "replace, replacing, recast, took over, stepped in, in place of"),
    "REPRESENTED_BY": ("head (PERSON) is a client of tail (AGENCY), a talent or literary agency",
                       "client, represented by, signed with, agent"),
    "DECLINED_ROLE": ("head (PERSON) turned down an offered part or job; tail is the FILM",
                      "turned down, decline, passed on, reject, refuse"),
    "CONSIDERED_FOR_ROLE": ("head (PERSON) was considered, approached, offered, auditioned or in talks for a part or job; tail is the FILM",
                            "consider, approach, offer, audition, screen test, in talks, reached out, sought, first choice, courted"),
    "LEFT_PROJECT": ("head (PERSON) dropped out of, was fired from, or exited the FILM tail",
                     "dropped out, exit, left the, fired, quit, withdrew, withdraw, depart, no longer"),
    "CONFLICT_WITH": ("head (PERSON) had a dispute, feud or clash with tail (PERSON or STUDIO) over the film",
                      "clash, feud, dispute, conflict, argued, argument, tension, fought, disagree, lawsuit, sued"),
}
ARG_TYPES = {  # (head, tail) entity types; None = any
    "REPLACED_IN_ROLE": ("PERSON", "PERSON"),
    "REPRESENTED_BY": ("PERSON", "AGENCY"),
    "DECLINED_ROLE": ("PERSON", "FILM"),
    "CONSIDERED_FOR_ROLE": ("PERSON", "FILM"),
    "LEFT_PROJECT": ("PERSON", "FILM"),
    "CONFLICT_WITH": ("PERSON", None),
}
_TYPE_CUE_RE = {
    t: re.compile(r"\b(" + "|".join(re.escape(c.strip()) for c in cues.split(",")) + r")", re.I)
    for t, (_, cues) in RELATION_TYPES.items()
}
_CUE_RE = re.compile("|".join(r.pattern for r in _TYPE_CUE_RE.values()), re.I)

def make_schema(with_entities: bool = True) -> dict:
    relation = {
        "type": "object",
        "properties": {
            "sent": {"type": "integer"},
            "type": {"type": "string", "enum": list(RELATION_TYPES)},
            "head": {"type": "string"},
            "head_type": {"type": "string", "enum": ENTITY_TYPES},
            "tail": {"type": "string"},
            "tail_type": {"type": "string", "enum": ENTITY_TYPES},
            "role": {"type": "string"},
        },
        "required": ["sent", "type", "head", "head_type", "tail", "tail_type", "role"],
    }
    props = {"relations": {"type": "array", "maxItems": 20, "items": relation}}
    if with_entities:
        entity = {
            "type": "object",
            "properties": {"name": {"type": "string"}, "type": {"type": "string", "enum": ENTITY_TYPES}},
            "required": ["name", "type"],
        }
        props["entities"] = {"type": "array", "maxItems": 30, "items": entity}
    return {"type": "object", "properties": props, "required": list(props)}
# Relations come first so that an answer cut off at num_predict loses entities, not relations;
# the sentence number comes first in a relation so the model picks the sentence before naming head
# and tail. A number instead of a quoted sentence saves ~30 generated tokens per relation, and
# leaving out the entity list (--no-entities) most of the rest: chunks with no relation then cost
# little more than reading the prompt.

_FILM = "<film of the article>"
_EXAMPLES = [
    ("[1] Sound engineer Tod Maitland said the songs were recorded live at Sunset Sound.",
     [], [("Tod Maitland", "PERSON")]),
    ("[1] Nick Offerman joined the cast in March. [2] Offerman was later replaced by Norbert Leo Butz as Albert Grossman.",
     [(2, "REPLACED_IN_ROLE", "Norbert Leo Butz", "PERSON", "Nick Offerman", "PERSON", "Albert Grossman")],
     [("Nick Offerman", "PERSON"), ("Norbert Leo Butz", "PERSON")]),
    ("[1] Jessica Lange turned down the part, and Meryl Streep was then approached.",
     [(1, "DECLINED_ROLE", "Jessica Lange", "PERSON", _FILM, "FILM", ""),
      (1, "CONSIDERED_FOR_ROLE", "Meryl Streep", "PERSON", _FILM, "FILM", "")],
     [("Jessica Lange", "PERSON"), ("Meryl Streep", "PERSON")]),
]
_REL_KEYS = ["sent", "type", "head", "head_type", "tail", "tail_type", "role"]


def make_prompt(with_entities: bool = True) -> str:
    examples = []
    for text, rels, ents in _EXAMPLES:
        out = {"relations": [dict(zip(_REL_KEYS, r)) for r in rels]}
        if with_entities:
            out["entities"] = [{"name": n, "type": t} for n, t in ents]
        examples.append(f'Text: "{text}"\n-> {json.dumps(out)}')
    entity_rule = "\n- Each entity once, at most 30, in \"entities\"." if with_entities else ""
    return f"""You extract a knowledge graph about Hollywood films from Wikipedia text.

Entities, with these types only:
- PERSON: a real individual (actor, director, producer, writer, crew). Not a fictional character.
- FILM: a film title.
- STUDIO: a production or distribution company.
- AGENCY: a talent or literary agency (e.g. Creative Artists Agency, William Morris Endeavor).
- AWARD: a named award or festival prize (e.g. Academy Award for Best Actress).

Relations, with these types only (cue words in brackets):
{chr(10).join(f"- {k}: {d} [{c}]" for k, (d, c) in RELATION_TYPES.items())}

Rules:
- Most paragraphs state no relation: then return "relations": []. Never guess a relation.
- A relation needs a sentence that contains one of its cue words, or a close synonym, and says it directly.
  Joining the cast, being cast, starring, producing, directing, writing, recording or filming are not relations here.
- The text's sentences are numbered [1], [2]... sent: first give the number of that one sentence; then take head and tail from it.
- head and tail are two different entities, with their entity types. In "A replaced B" and "B was replaced by A", head is A and tail is B.
- Use the fullest form of a name found in the text or the article title; if only a surname appears, keep the surname.
- "it", "the film" and "the project" refer to the film named in the article title.
- role: the character or job (e.g. "Paula", "director"), or "" if not stated.
- Each relation once.{entity_rule}

Examples:
{chr(10).join(examples)}"""


DEFAULT_CORPUS = config.DATA_RAW_DIR / "wiki_corpus.jsonl.gz"
DEFAULT_OUT = config.DATA_PROCESSED_DIR / "llm_extract.jsonl"
_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"'(])")


def split_chunks(text: str, max_words: int = 300) -> list[str]:
    """Whole paragraphs packed up to max_words; a longer paragraph is split at sentence ends."""
    pieces = []
    for para in (p.strip() for p in text.split("\n")):
        if not para:
            continue
        if len(para.split()) <= max_words:
            pieces.append(para)
        else:
            pieces.extend(_SENT_RE.split(para))
    chunks, cur, n = [], [], 0
    for p in pieces:
        w = len(p.split())
        if cur and n + w > max_words:
            chunks.append("\n".join(cur))
            cur, n = [], 0
        cur.append(p)
        n += w
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def sentences(text: str) -> list[str]:
    return [x.strip() for para in text.split("\n") for x in _SENT_RE.split(para) if x.strip()]


def has_cue(text: str) -> bool:
    return bool(_CUE_RE.search(text))


def build_messages(title: str, kind: str, text: str, with_entities: bool = True) -> list[dict]:
    about = f"Wikipedia article about the {'film' if kind == 'film' else 'agency'} \"{title}\""
    numbered = "\n".join(f"[{i}] {x}" for i, x in enumerate(sentences(text), 1))
    return [{"role": "system", "content": make_prompt(with_entities)}, {"role": "user", "content": f"{about}.\n\nText:\n{numbered}"}]


def call_ollama(session, messages: list[dict], model: str, host: str, num_ctx: int = 8192, num_predict: int = 2048,
                with_entities: bool = True, timeout: int = 900) -> dict:
    resp = session.post(
        f"{host}/api/chat",
        json={
            "model": model,
            "messages": messages,
            "format": make_schema(with_entities),
            "think": False,
            "stream": False,
            "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": num_predict},
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def _norm(x: str) -> str:
    return re.sub(r"\W+", " ", x).lower().strip()


def check_relation(r: dict, text: str, title: str, cues: dict | None = None, title_type: str = "FILM") -> str | None:
    """Why a model relation is rejected, or None to keep it: the evidence sentence must be one of
    the text's and contain a cue word of its own type; head and tail must differ, each be named in the
    text (a word of the name) or be the article's own title, and have the entity types the
    relation takes (the article's title counts as title_type: FILM, or AGENCY for an agency article).
    cues: type -> regex, in place of _TYPE_CUE_RE."""
    ev, words = r.get("evidence", ""), set(_norm(text).split())
    if not ev or _norm(ev) not in _norm(text):
        return "evidence not in text"
    if not (cues or _TYPE_CUE_RE)[r["type"]].search(ev):
        return "no cue word"
    if _norm(r["head"]) == _norm(r["tail"]):
        return "head == tail"
    for name in (r["head"], r["tail"]):
        if _norm(name) != _norm(title) and not any(len(w) > 2 and w in words for w in _norm(name).split()):
            return f"{name!r} not in text"
    for name, got, want in zip((r["head"], r["tail"]), (r["head_type"], r["tail_type"]), ARG_TYPES[r["type"]]):
        got = title_type if _norm(name) == _norm(title) else got
        if want and got != want:
            return f"{name!r} is {got}, not {want}"
    return None


def extract(session, title: str, kind: str, text: str, model: str, host: str, num_ctx: int = 8192, num_predict: int = 2048,
            with_entities: bool = True) -> dict:
    data = call_ollama(session, build_messages(title, kind, text, with_entities), model, host, num_ctx, num_predict, with_entities)
    stats = {k: data.get(k) for k in ("done_reason", "prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration", "total_duration")}
    try:
        parsed = json.loads(data["message"]["content"])
    except (KeyError, json.JSONDecodeError) as e:
        return {"entities": [], "relations": [], "dropped": [], "error": f"bad JSON: {e}", "raw": data.get("message", {}).get("content"), **stats}
    kept, dropped, sents, seen = [], [], sentences(text), set()
    for r in parsed.get("relations", []):
        if r["tail"].startswith("<film"):  # the placeholder of the prompt's examples
            r["tail"], r["tail_type"] = title, "FILM"
        n = r.pop("sent", 0)
        r["evidence"] = sents[n - 1] if 1 <= n <= len(sents) else ""
        key = (r["type"], _norm(r["head"]), _norm(r["tail"]))
        reason = "duplicate" if key in seen else check_relation(r, text, title, title_type="AGENCY" if kind == "agency" else "FILM")
        seen.add(key)
        (dropped if reason else kept).append({**r, "drop_reason": reason} if reason else r)
    return {"entities": parsed.get("entities", []), "relations": kept, "dropped": dropped, "error": None, **stats}


def _done_chunks(out_path: Path) -> set[tuple]:
    done = set()
    if out_path.exists():
        with open(out_path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:  # a line cut off by a crash
                    continue
                if not (r.get("error") or "").startswith("request:"):  # retry only failed calls, not bad output
                    done.add((r["qid"], r["revid"], r["chunk"]))
    return done


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="jsonl, one line per chunk; appended to")
    parser.add_argument("--model", default="qwen3:8b")
    parser.add_argument("--host", default="http://localhost:11434")
    parser.add_argument("--kind", choices=["film", "agency", "all"], default="all")
    parser.add_argument("--limit", type=int, default=0, help="stop after this many articles (0 = all)")
    parser.add_argument("--max-words", type=int, default=300, help="chunk size in words")
    parser.add_argument("--num-ctx", type=int, default=8192)
    parser.add_argument("--num-predict", type=int, default=2048, help="cap on generated tokens per chunk")
    parser.add_argument("--all-chunks", action="store_true", help="also send chunks with no relation cue word")
    parser.add_argument("--no-entities", action="store_true",
                        help="relations only (with head/tail types), no full entity list: much faster")
    parser.add_argument("--workers", type=int, default=1, help="parallel requests; set OLLAMA_NUM_PARALLEL on the server to match")
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = _done_chunks(out_path)

    with gzip.open(args.corpus, "rt", encoding="utf-8") as f:
        articles = [r for r in map(json.loads, f) if args.kind in ("all", r["kind"]) and r.get("scanned_text")]
    if args.limit:
        articles = articles[: args.limit]
    chunks = [(a, i, c) for a in articles for i, c in enumerate(split_chunks(a["scanned_text"], args.max_words))]
    jobs = chunks if args.all_chunks else [j for j in chunks if has_cue(j[2])]
    todo = [j for j in jobs if (j[0]["qid"], j[0]["revid"], j[1]) not in done]
    print(f"{len(articles)} articles, {len(chunks)} chunks, {len(chunks) - len(jobs)} without a cue word skipped,"
          f" {len(jobs) - len(todo)} already done, {len(todo)} to go")

    local = threading.local()

    def run(job):
        a, i, chunk = job
        if not hasattr(local, "session"):
            local.session = requests.Session()
        try:
            res = extract(local.session, a["title"], a["kind"], chunk, args.model, args.host, args.num_ctx, args.num_predict,
                          not args.no_entities)
        except requests.RequestException as e:
            res = {"entities": [], "relations": [], "dropped": [], "error": f"request: {e}"}
        return {"qid": a["qid"], "kind": a["kind"], "title": a["title"], "revid": a["revid"], "chunk": i,
                "text": chunk, "model": args.model, **res}

    t0, n_rel = time.time(), 0
    with open(out_path, "a", encoding="utf-8") as out, ThreadPoolExecutor(args.workers) as pool:
        for k, row in enumerate(pool.map(run, todo), 1):
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()
            n_rel += len(row["relations"])
            if k % 20 == 0 or k == len(todo):
                eta = (time.time() - t0) / k * (len(todo) - k)
                print(f"  {k}/{len(todo)} chunks, {n_rel} relations, ~{eta / 60:.0f} min left")
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
