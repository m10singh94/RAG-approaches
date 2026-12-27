"""Approach 4 - GraphRAG (DIY): a knowledge graph built from the same chunks as the DIY index.

Indexing (`rag index-graph`, one-off):
  1. extract    Claude Haiku reads the DIY chunks (a few per call) and lists the entities and relations in each.
  2. merge      entities with the same normalised name become one node; each node remembers its chunks.
  3. cluster    Louvain community detection groups related entities (networkx).
  4. summarise  Haiku writes a short summary of each large community; Titan embeds it.
  The graph is saved to data/graph/graph.json and uploaded to s3://<corpus_bucket>/graph/graph.json, outside
  the KB's kb/ prefix so the Knowledge Base never ingests it.

Querying:
  local   the question's top-k DIY chunks seed entities; their strongest neighbours pull in extra chunks and
          relation descriptions (links between passages that a vector search can't see).
  global  the community summaries closest to the question give a corpus-wide view.
  Then one Converse call with the shared SYSTEM_PROMPT, as in `diy`.

Microsoft GraphRAG and LightRAG do more (hierarchical communities, entity embeddings, map-reduce over
communities). This is the smallest version that shows both the local and the global idea.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from rag_approaches.approaches.diy import DiyRag
from rag_approaches.aws import client
from rag_approaches.chunking import chunk_text
from rag_approaches.config import DATA_DIR, get_settings, require
from rag_approaches.llm import RateLimiter, embed, embed_many, generate
from rag_approaches.types import Chunk, RagResult, Tracer, Usage

GRAPH_DIR = DATA_DIR / "graph"
EXTRACTIONS = GRAPH_DIR / "extractions.jsonl"  # one line per chunk; makes extraction resumable
SUMMARIES = GRAPH_DIR / "summaries.jsonl"  # cached by community membership, so a rebuild doesn't re-pay
GRAPH_FILE = GRAPH_DIR / "graph.json"
S3_KEY = "graph/graph.json"

# Haiku is ~3x cheaper than Sonnet, and extraction is a reading task. The account quota is 50 req/min.
EXTRACTION_MODEL = os.getenv("GRAPH_EXTRACTION_MODEL_ID", "au.anthropic.claude-haiku-4-5-20251001-v1:0")
# Batching keeps ~4,200 chunks to ~1,050 calls under the 50 req/min quota. Each call takes ~20 s, so
# extract() runs ~15 in parallel and lets the rate limiter set the pace.
CHUNKS_PER_CALL = 4
MIN_COMMUNITY = 5  # smaller communities aren't worth a summary
MAX_COMMUNITIES = 300
EXTRA_CHUNKS = 5  # chunks added by graph expansion, on top of the top-k seeds
TOP_RELATIONS = 15
TOP_COMMUNITIES = 3

_extract_limiter = RateLimiter(int(os.getenv("GRAPH_RPM", "45")))

EXTRACT_PROMPT = """Extract a knowledge graph from the numbered passages below. They come from \
documentation about cloud architecture, cloud migration and site reliability engineering.

For EACH passage, list the important entities in it (concepts, practices, design patterns, AWS services, \
metrics, roles, documents) and the relations between them that the passage states.
Rules:
- At most 8 entities and 8 relations per passage. Skip generic words such as "system", "data" or "team".
- Use a canonical, singular name: "Error budget", "Circuit breaker pattern", "Amazon CloudWatch".
- Each description is at most 15 words and uses only what the passage says.
- type is one of: concept, practice, pattern, service, metric, role, document, other.
- Relation source and target must be names from that passage's entity list.

Reply with JSON only, no prose:
{"passages": [{"id": 0, "entities": [{"name": "...", "type": "...", "description": "..."}], \
"relations": [{"source": "...", "target": "...", "description": "..."}]}]}

Passages:
<<PASSAGES>>"""

SUMMARY_PROMPT = """Below are entities and relations from one cluster of a knowledge graph built from \
documentation about cloud architecture, cloud migration and site reliability engineering.

Write a title (at most 8 words) and a summary (at most 150 words) of the theme this cluster covers: the key \
ideas, how they connect, and which documents discuss them. Use only the information below.
Reply with JSON only: {"title": "...", "summary": "..."}

Entities:
<<ENTITIES>>

Relations:
<<RELATIONS>>"""


def _norm(name: str) -> str:
    """Cheap entity resolution: 'The Error Budgets' and 'error budget' become the same node."""
    n = re.sub(r"[^a-z0-9+/&\- ]", " ", name.lower())
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r"^(the|a|an) ", "", n)
    return re.sub(r"(?<=[a-z]{3})s$", "", n)  # crude singular; keeps "aws", "sus"


def _text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _json_reply(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    return json.loads(match.group(0)) if match else {}


def _converse(prompt: str, usage: Usage, max_tokens: int) -> str:
    _extract_limiter.wait()
    resp = client("bedrock-runtime").converse(
        modelId=EXTRACTION_MODEL,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": max_tokens, "temperature": 0},
    )
    usage.input_tokens += resp["usage"]["inputTokens"]
    usage.output_tokens += resp["usage"]["outputTokens"]
    usage.llm_calls += 1
    return "".join(b.get("text", "") for b in resp["output"]["message"]["content"])


# ---- indexing -------------------------------------------------------------------------------------------
def _read_jsonl(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def extract(max_docs: int | None = None, workers: int = 15) -> Usage:
    """Step 1. Resumable: chunks already in extractions.jsonl are skipped."""
    from rag_approaches.corpus import iter_documents

    s = get_settings()
    GRAPH_DIR.mkdir(parents=True, exist_ok=True)
    done = {row["key"] for row in _read_jsonl(EXTRACTIONS)}
    batches = []
    for doc in list(iter_documents())[:max_docs]:
        pieces = chunk_text(doc.text, s.chunk_max_tokens, s.chunk_overlap_pct)
        todo = [
            (f"{doc.doc_id}#{i}", text) for i, text in enumerate(pieces) if f"{doc.doc_id}#{i}" not in done
        ]
        for start in range(0, len(todo), CHUNKS_PER_CALL):
            batches.append((doc, todo[start : start + CHUNKS_PER_CALL]))
    print(
        f"  {len(done)} chunks already extracted; {sum(len(b) for _, b in batches)} to go in {len(batches)} calls"
    )

    lock, usage, failed = threading.Lock(), Usage(), []

    def run(batch) -> None:
        doc, items = batch
        passages = "\n\n".join(f"[{i}]\n{text}" for i, (_, text) in enumerate(items))
        local, by_id = Usage(), None
        for _attempt in range(2):  # one retry for malformed JSON or a throttle that outlasted the SDK retries
            try:
                reply = _json_reply(_converse(EXTRACT_PROMPT.replace("<<PASSAGES>>", passages), local, 4096))
                by_id = {p.get("id"): p for p in reply.get("passages", [])}
                break
            except Exception as exc:  # noqa: BLE001 - record and move on; a rerun picks the batch up again
                print(f"  {items[0][0]}: {type(exc).__name__}: {str(exc)[:120]}")
        rows = (
            []
            if by_id is None
            else [
                {
                    "key": key,
                    "hash": _text_hash(text),
                    "doc_id": doc.doc_id,
                    "source": doc.source,
                    "title": doc.title,
                    "entities": by_id.get(i, {}).get("entities", []),
                    "relations": by_id.get(i, {}).get("relations", []),
                }
                for i, (key, text) in enumerate(items)
            ]
        )
        with lock:
            usage.input_tokens += local.input_tokens
            usage.output_tokens += local.output_tokens
            usage.llm_calls += local.llm_calls
            if by_id is None:
                failed.append(items[0][0])
                return
            with EXTRACTIONS.open("a", encoding="utf-8") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
            before = len(done)
            done.update(r["key"] for r in rows)
            if before // 200 != len(done) // 200:
                print(f"  extracted {len(done)} chunks ({usage.llm_calls} calls)")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(run, batches))
    if failed:
        print(f"  {len(failed)} batches failed (bad JSON); rerun to retry them: {failed[:5]}")
    return usage


def build(usage: Usage) -> dict:
    """Steps 2-4: merge, cluster, summarise, embed, save and upload."""
    import networkx as nx

    rows = _read_jsonl(EXTRACTIONS)
    entities: dict[str, dict] = {}
    edges: dict[tuple[str, str], dict] = {}
    chunk_entities: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        names = set()  # entities of this chunk; relations may only link these
        for e in row["entities"]:
            if not isinstance(e, dict) or not e.get("name"):
                continue
            n = _norm(e["name"])
            if not n:
                continue
            names.add(n)
            node = entities.setdefault(
                n,
                {
                    "names": Counter(),
                    "types": Counter(),
                    "descriptions": [],
                    "chunks": set(),
                    "sources": set(),
                },
            )
            node["names"][e["name"].strip()] += 1
            node["types"][e.get("type", "other")] += 1
            if (
                e.get("description")
                and len(node["descriptions"]) < 5
                and e["description"] not in node["descriptions"]
            ):
                node["descriptions"].append(e["description"])
            node["chunks"].add(row["key"])
            node["sources"].add(row["source"])
            chunk_entities[row["key"]].add(n)
        for r in row["relations"]:
            if not isinstance(r, dict):
                continue
            a, b = _norm(r.get("source") or ""), _norm(r.get("target") or "")
            if a not in names or b not in names or a == b:
                continue
            edge = edges.setdefault(tuple(sorted((a, b))), {"weight": 0, "descriptions": [], "chunks": set()})
            edge["weight"] += 1
            edge["chunks"].add(row["key"])
            if r.get("description") and len(edge["descriptions"]) < 3:
                edge["descriptions"].append(r["description"])

    g = nx.Graph()
    g.add_nodes_from(entities)
    g.add_weighted_edges_from((a, b, e["weight"]) for (a, b), e in edges.items())
    communities = sorted(nx.community.louvain_communities(g, weight="weight", seed=42), key=len, reverse=True)
    big = [c for c in communities if len(c) >= MIN_COMMUNITY][:MAX_COMMUNITIES]
    print(
        f"  {len(entities)} entities, {len(edges)} relations, {len(communities)} communities "
        f"({len(big)} with >= {MIN_COMMUNITY} entities get a summary)"
    )

    def display(n: str) -> str:
        return entities[n]["names"].most_common(1)[0][0]

    cached = {row["members"]: row for row in _read_jsonl(SUMMARIES)}
    summary_usage, lock = Usage(), threading.Lock()

    def summarise(members: set[str]) -> dict:
        member_hash = _text_hash("|".join(sorted(members)))
        if member_hash in cached:
            return cached[member_hash]
        top = sorted(members, key=lambda n: g.degree(n, weight="weight"), reverse=True)[:30]
        ent_lines = "\n".join(f"- {display(n)}: {'; '.join(entities[n]['descriptions'][:2])}" for n in top)
        sub = sorted(
            ((a, b, e) for (a, b), e in edges.items() if a in members and b in members),
            key=lambda t: t[2]["weight"],
            reverse=True,
        )[:30]
        rel_lines = "\n".join(
            f"- {display(a)} -- {display(b)}: {e['descriptions'][0] if e['descriptions'] else ''}"
            for a, b, e in sub
        )
        titles = Counter(t for n in members for t in _chunk_titles(entities[n]["chunks"], rows_by_key))
        prompt = (
            SUMMARY_PROMPT.replace("<<ENTITIES>>", ent_lines).replace("<<RELATIONS>>", rel_lines or "(none)")
            + "\n\nDocuments:\n"
            + "\n".join(f"- {t}" for t, _ in titles.most_common(5))
        )
        local = Usage()
        reply = _json_reply(_converse(prompt, local, 600))
        row = {
            "members": member_hash,
            "title": reply.get("title", display(top[0])),
            "summary": reply.get("summary", ""),
        }
        with lock:
            summary_usage.input_tokens += local.input_tokens
            summary_usage.output_tokens += local.output_tokens
            summary_usage.llm_calls += local.llm_calls
            with SUMMARIES.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        return row

    rows_by_key = {row["key"]: row for row in rows}
    with ThreadPoolExecutor(max_workers=6) as pool:
        summaries = list(pool.map(summarise, big))
    usage.input_tokens += summary_usage.input_tokens
    usage.output_tokens += summary_usage.output_tokens
    usage.llm_calls += summary_usage.llm_calls
    vectors = embed_many([f"{s['title']}\n{s['summary']}" for s in summaries], usage)

    graph = {
        "meta": {
            "extraction_model": EXTRACTION_MODEL,
            "chunks": len(rows),
            "chunks_per_call": CHUNKS_PER_CALL,
        },
        "entities": {
            n: {
                "name": display(n),
                "type": e["types"].most_common(1)[0][0],
                "descriptions": e["descriptions"],
                "chunks": sorted(e["chunks"]),
                "sources": sorted(e["sources"]),
            }
            for n, e in entities.items()
        },
        "relations": [
            {"a": a, "b": b, "weight": e["weight"], "descriptions": e["descriptions"]}
            for (a, b), e in edges.items()
        ],
        "chunks": {
            row["key"]: {"hash": row["hash"], "entities": sorted(chunk_entities[row["key"]])} for row in rows
        },
        "communities": [
            {
                "title": s["title"],
                "summary": s["summary"],
                "size": len(members),
                "sources": sorted({src for n in members for src in entities[n]["sources"]}),
                "embedding": vec,
            }
            for s, members, vec in zip(summaries, big, vectors)
        ],
    }
    GRAPH_FILE.write_text(json.dumps(graph), encoding="utf-8")
    bucket = require(get_settings().corpus_bucket, "CORPUS_BUCKET")
    client("s3").upload_file(str(GRAPH_FILE), bucket, S3_KEY)
    print(f"  wrote {GRAPH_FILE.name} ({GRAPH_FILE.stat().st_size / 1e6:.1f} MB) and s3://{bucket}/{S3_KEY}")
    return graph


def _chunk_titles(keys, rows_by_key) -> set[str]:
    return {rows_by_key[k]["title"] for k in keys if k in rows_by_key}


# ---- querying -------------------------------------------------------------------------------------------
@lru_cache
def load_graph() -> dict:
    """Local copy if present, otherwise the one in S3 (so the approach works on any machine)."""
    import numpy as np

    if GRAPH_FILE.exists():
        graph = json.loads(GRAPH_FILE.read_text(encoding="utf-8"))
    else:
        bucket = require(get_settings().corpus_bucket, "CORPUS_BUCKET")
        graph = json.loads(client("s3").get_object(Bucket=bucket, Key=S3_KEY)["Body"].read())
    graph["by_hash"] = {c["hash"]: k for k, c in graph["chunks"].items()}
    graph["adjacency"] = defaultdict(list)
    for r in graph["relations"]:
        graph["adjacency"][r["a"]].append(r)
        graph["adjacency"][r["b"]].append(r)
    graph["community_matrix"] = np.array([c["embedding"] for c in graph["communities"]], dtype=np.float32)
    return graph


class GraphRag(DiyRag):
    name = "graph"

    def query(self, question: str, top_k: int | None = None, source: str | None = None) -> RagResult:
        import numpy as np

        top_k = top_k or get_settings().top_k
        tracer, usage = Tracer(), Usage()
        with tracer.step("load graph") as d:
            graph = load_graph()
            d["entities"], d["communities"] = len(graph["entities"]), len(graph["communities"])
        with tracer.step("embed + vector search (seeds)", top_k=top_k, source_filter=source) as d:
            vector = embed(question, usage)
            seeds = self._search(vector, usage, top_k, source)
            d["hits"] = [f"{c.title} ({c.score})" for c in seeds]

        with tracer.step("graph expansion (local)") as d:
            seed_keys = [graph["by_hash"].get(_text_hash(c.text)) for c in seeds]
            seed_entities = {n for k in seed_keys if k for n in graph["chunks"][k]["entities"]}
            neighbour_score: Counter[str] = Counter()
            for n in seed_entities:
                for r in graph["adjacency"].get(n, []):
                    other = r["b"] if r["a"] == n else r["a"]
                    if other not in seed_entities:
                        neighbour_score[other] += r["weight"]
            neighbours = [n for n, _ in neighbour_score.most_common(10)]
            focus = seed_entities | set(neighbours)
            relations = sorted(
                {
                    id(r): r
                    for n in focus
                    for r in graph["adjacency"].get(n, [])
                    if r["a"] in focus and r["b"] in focus
                }.values(),
                key=lambda r: r["weight"],
                reverse=True,
            )[:TOP_RELATIONS]
            # Extra chunks: the ones that mention the most of the focus entities, excluding the seeds.
            chunk_score: Counter[str] = Counter()
            for n in neighbours:
                for k in graph["entities"][n]["chunks"]:
                    if k not in seed_keys:
                        chunk_score[k] += len(focus & set(graph["chunks"][k]["entities"]))
            extra = self._get_chunks([k for k, _ in chunk_score.most_common(EXTRA_CHUNKS * 3)], source)[
                :EXTRA_CHUNKS
            ]
            d["seed_entities"] = len(seed_entities)
            d["neighbours"] = [graph["entities"][n]["name"] for n in neighbours]
            d["extra_chunks"] = [c.title for c in extra]

        with tracer.step("community summaries (global)") as d:
            communities = []
            if len(graph["communities"]) and not source:  # summaries span sources, so skip under a filter
                sims = graph["community_matrix"] @ np.array(
                    vector, dtype=np.float32
                )  # vectors are normalised
                for i in np.argsort(-sims)[:TOP_COMMUNITIES]:
                    c = graph["communities"][int(i)]
                    communities.append(
                        Chunk(
                            text=c["summary"],
                            source="graph",
                            title=f"Theme: {c['title']}",
                            score=round(float(sims[i]), 4),
                        )
                    )
            d["themes"] = [f"{c.title} ({c.score})" for c in communities]

        passages = list(seeds) + extra
        if relations:
            ents = graph["entities"]
            text = "\n".join(
                f"- {ents[r['a']]['name']} -- {ents[r['b']]['name']}: {'; '.join(r['descriptions'][:2])}"
                for r in relations
            )
            passages.append(Chunk(text=text, source="graph", title="Knowledge graph relations"))
        passages += communities

        with tracer.step(
            "generate (Converse)", model=get_settings().generation_model_id, passages=len(passages)
        ) as d:
            answer = generate(question, passages, usage)
            d["input_tokens"], d["output_tokens"] = usage.input_tokens, usage.output_tokens
        return RagResult(self.name, question, answer, passages, usage, tracer.events, tracer.total_ms())

    def _get_chunks(self, keys: list[str], source: str | None) -> list[Chunk]:
        """Fetch chunk text by key from the DIY index (the graph stores no text of its own)."""
        if not keys:
            return []
        resp = client("s3vectors").get_vectors(
            vectorBucketName=self.bucket, indexName=self.index, keys=keys, returnMetadata=True
        )
        by_key = {v["key"]: v["metadata"] for v in resp["vectors"]}
        return [
            Chunk(text=m["text"], source=m["source"], title=m["title"], doc_id=m["doc_id"])
            for k in keys
            if (m := by_key.get(k)) and (not source or m["source"] == source)
        ]
