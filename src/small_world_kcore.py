"""Small-world test and k-core ("hạt nhân") on the person-person projection — the same graph
src/gds_stats.py analyses in Neo4j (Actor/Director joined by COLLABORATED_WITH / CO_STARRED_WITH,
one undirected edge per pair), rebuilt here from edges.csv so it runs without Neo4j.

Small world: compare the largest component's average shortest path L and average clustering C
against random graphs with the same node and edge count (Erdős–Rényi G(n, m)):
sigma = (C / C_rand) / (L / L_rand) > 1 means small world.

Usage:
    python -m src.small_world_kcore --dir data/output/run3
"""
import argparse
import csv
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

import networkx as nx

PERSON_RELATIONS = {"COLLABORATED_WITH", "CO_STARRED_WITH"}
RANDOM_GRAPHS = 5


def load_people_graph(data_dir: Path) -> nx.Graph:
    g = nx.Graph()
    with open(data_dir / "edges.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["relation"] in PERSON_RELATIONS and row["source"] != row["target"]:
                g.add_edge(row["source"], row["target"])
    return g


def load_names(data_dir: Path) -> dict[str, str]:
    names = {}
    for fn in ("nodes_directors.csv", "nodes_actors.csv"):
        with open(data_dir / fn, newline="", encoding="utf-8") as f:
            names.update({r["qid"]: r["name"] for r in csv.DictReader(f)})
    return names


def load_communities(data_dir: Path) -> dict[str, int]:
    path = data_dir / "gds_communities.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {r["id"]: int(r["community_rank"]) for r in csv.DictReader(f)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True)
    data_dir = Path(parser.parse_args().dir)

    g = load_people_graph(data_dir)
    names, community = load_names(data_dir), load_communities(data_dir)
    lcc = g.subgraph(max(nx.connected_components(g), key=len)).copy()
    n, m = lcc.number_of_nodes(), lcc.number_of_edges()
    avg_degree = 2 * m / n
    print(f"Projection: {g.number_of_nodes()} people, {g.number_of_edges()} edges | largest component: {n} people, {m} edges, mean degree {avg_degree:.1f}")

    print("\n=== SMALL WORLD (largest component) ===")
    dist = Counter()  # ordered pairs at each distance, from one BFS per node
    for _, lengths in nx.all_pairs_shortest_path_length(lcc):
        dist.update(lengths.values())
    dist.pop(0, None)
    pairs = sum(dist.values())
    L = sum(d * c for d, c in dist.items()) / pairs
    diameter = max(dist)
    within_6 = sum(c for d, c in dist.items() if d <= 6) / pairs
    C = nx.average_clustering(lcc)

    rand_L, rand_C = [], []
    for seed in range(RANDOM_GRAPHS):
        r = nx.gnm_random_graph(n, m, seed=seed)
        r = r.subgraph(max(nx.connected_components(r), key=len))
        rand_L.append(nx.average_shortest_path_length(r))
        rand_C.append(nx.average_clustering(r))
    L_r, C_r = mean(rand_L), mean(rand_C)
    sigma = (C / C_r) / (L / L_r)
    print(f"Average shortest path L = {L:.3f} (random {L_r:.3f}) | diameter {diameter}")
    print(f"Average clustering    C = {C:.3f} (random {C_r:.4f}, x{C / C_r:.0f})")
    print(f"sigma = (C/C_rand)/(L/L_rand) = {sigma:.1f}  -> {'small world' if sigma > 1 else 'not small world'}")
    print(f"Pairs within 6 steps: {100 * within_6:.1f}% | path-length distribution: {dict(sorted(dist.items()))}")

    print("\n=== K-CORE ===")
    core = nx.core_number(lcc)
    k_max = max(core.values())
    innermost = sorted((q for q, k in core.items() if k == k_max), key=lambda q: names.get(q, q))
    shells = Counter(core.values())
    print(f"Max k = {k_max}: {len(innermost)} people in the innermost core")
    print(f"  communities of the innermost core: {dict(Counter(community.get(q, -1) for q in innermost))}")
    print(f"  members: {', '.join(names.get(q, q) for q in innermost)}")

    # A community's own core: k-core of the subgraph induced by its members, so the core is held
    # together by ties inside the community, not by ties to the rest of the network.
    by_comm = defaultdict(list)
    for q, c in community.items():
        if q in g:
            by_comm[c].append(q)
    community_core = {}
    print("  core of each Louvain community (k-core inside the community; rank, size, k, core size, top 5 by degree):")
    for c in sorted(by_comm):
        sub_core = nx.core_number(g.subgraph(by_comm[c]))
        top_k = max(sub_core.values())
        hub = sorted((q for q, k in sub_core.items() if k == top_k), key=lambda q: -g.degree(q))
        community_core.update({q: int(q in hub) for q in by_comm[c]})
        print(f"    #{c} ({len(by_comm[c])}): k={top_k}, {len(hub)} people — {', '.join(names.get(q, q) for q in hub[:5])}")

    with open(data_dir / "sna_small_world.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["metric", "value"])
        for k, v in (
            ("lcc_nodes", n), ("lcc_edges", m), ("mean_degree", round(avg_degree, 3)),
            ("avg_shortest_path", round(L, 4)), ("avg_shortest_path_random", round(L_r, 4)),
            ("diameter", diameter), ("avg_clustering", round(C, 4)), ("avg_clustering_random", round(C_r, 5)),
            ("sigma", round(sigma, 3)), ("share_pairs_within_6", round(within_6, 4)),
        ):
            w.writerow([k, v])
        for d, c in sorted(dist.items()):
            w.writerow([f"pairs_at_distance_{d}", c // 2])
    with open(data_dir / "sna_kcore.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["id", "name", "core_number", "degree", "community_rank", "in_innermost_core", "in_community_core"])
        for q in sorted(core, key=lambda q: (-core[q], -lcc.degree(q))):
            w.writerow([q, names.get(q, ""), core[q], lcc.degree(q), community.get(q, ""), int(core[q] == k_max), community_core.get(q, "")])
    print(f"\nk-shell sizes (k: people): {dict(sorted(shells.items(), reverse=True)[:10])} ...")
    print(f"Wrote {data_dir / 'sna_small_world.csv'} and {data_dir / 'sna_kcore.csv'}")


if __name__ == "__main__":
    main()
