# RAG-approaches

DIY RAG vs. Amazon Bedrock Knowledge Bases vs. agentic RAG vs. GraphRAG on AWS: which should you choose?

This repo builds the same question-answering system **four ways** on AWS. Every approach uses the same corpus,
chunking, generation model and eval set, and returns the same result shape, so differences in quality, latency
and cost come from the approach itself.

## The approaches

| Approach | Key (`-a`) | What it does | Searches | LLM calls | You own | AWS manages |
|---|---|---|---|---|---|---|
| **1. DIY RAG** | `diy` | Embed question → one S3 Vectors search → one model call | 1 | 1 | chunking, embedding calls, index, retrieval, prompt, retries and quotas | the model and the vector store |
| **2. Bedrock Knowledge Bases** | `kb-rag` | KB `RetrieveAndGenerate`: fully managed, one call | 1 | 1 | nothing | ingestion, chunking, embedding, sync, retrieval, the prompt |
| **3. Agentic RAG** | `agentic` | LangGraph agent; retrieval is a **tool** it calls as it sees fit (rewrite, filter per source, search again) | 1–4 | 2–3 | the agent graph and tools | the KB it searches |
| **4. GraphRAG** | `graph` | DIY search, then **expand through a knowledge graph** of entities and relations, plus **community summaries** for corpus-wide themes | 1 | 1 (+ one-off indexing) | entity extraction, graph, communities, retrieval, prompt | the models and the vector store |

The four answer different questions:

- **1 vs. 2** is about **retrieval**: build it or buy it.
- **3** is about **orchestration**: a fixed pipeline, or the model decides how to search. The agent searches
  *through* the Knowledge Base (`AGENT_RETRIEVER=diy` switches it to the DIY index).
- **4** is about **index structure**: a flat list of chunks, or chunks connected by the entities they mention.
  It's aimed at multi-hop and "global" questions ("what themes run through the whole corpus?") that a top-5
  vector search can't see.

### Controls (in the code and the eval, not competitors)

| Key | Why it exists |
|---|---|
| `kb` | KB `Retrieve` + **the same prompt as `diy`**. Only retrieval differs from `diy`, which `kb-rag` can't show (it changes the prompt too). The agent's search tool uses the same call. |
| `diy-fanout` | Embed once → **one filtered search per source** → merge → one model call. It borrows the agent's per-source searching without the agent loop, which separates "better search strategy" from "agency". |

```mermaid
flowchart LR
    Q([Question])
    subgraph DIY["1. DIY"]
        E1[Titan embed] --> V1[(S3 Vectors<br/>diy-index)] --> G1[Converse]
    end
    subgraph KB["2. Knowledge Base"]
        R2[RetrieveAndGenerate] --> V2[(S3 Vectors<br/>kb-index)]
    end
    subgraph AG["3. Agentic: LangGraph"]
        A3{{agent}} -- tool call --> T3[search_knowledge_base] --> A3
    end
    subgraph GR["4. GraphRAG"]
        S4[seed chunks<br/>from diy-index] --> X4[expand via<br/>entity graph] --> G4[Converse]
        C4[community<br/>summaries] --> G4
    end
    Q --> DIY & KB & AG & GR
    T3 -.-> V2
    S4 -.-> V1
```

**Current deployment:** `ap-southeast-2` (Sydney), Claude Sonnet 4.6 via the `au.` inference profile, Titan Text
Embeddings V2 (1,024 dims), and Claude Haiku 4.5 for GraphRAG entity extraction. The full eval hasn't been run
yet. See [`docs/PROGRESS.md`](docs/PROGRESS.md) for exact status and steps, and
[`docs/blog-outline.md`](docs/blog-outline.md) for findings so far (e.g. why the agent wins cross-source questions).

## GraphRAG in this repo

A deliberately small version of [Microsoft GraphRAG](https://microsoft.github.io/graphrag/) /
[LightRAG](https://github.com/HKUDS/LightRAG), built on the DIY chunks so the comparison stays fair:

1. **Extract** (`rag index-graph`, one-off): Claude Haiku 4.5 reads the same ~4,200 chunks as the DIY index,
   4 per call, and lists the entities and relations in each.
2. **Merge and cluster:** entities with the same normalised name become one node; Louvain community detection
   (networkx) groups related entities.
3. **Summarise:** Haiku writes a summary of each large community; Titan embeds it.
4. **Query:** the top-5 DIY chunks seed entities → their strongest neighbours pull in up to 5 more chunks and the
   key relations → the 3 closest community summaries add a corpus-wide view → one Converse call with the
   shared `llm.SYSTEM_PROMPT`.

The graph is a JSON file in the corpus bucket (`graph/graph.json`, outside the KB's `kb/` prefix). The managed
option, Bedrock Knowledge Bases GraphRAG, needs Amazon Neptune Analytics, which is only available on the paid plan
of the new AWS experience.

## Corpus (public documents only)

| Source | What | License note |
|--------|------|--------------|
| `wellarchitected` | [AWS Well-Architected Framework](https://docs.aws.amazon.com/wellarchitected/latest/framework/) | AWS documentation |
| `prescriptive-guidance` | 8 [AWS Prescriptive Guidance](https://docs.aws.amazon.com/prescriptive-guidance/) guides: 7 Rs, large migrations, DB migration, cloud design patterns, decomposing monoliths, Security Reference Architecture, RAG options, CloudWatch logging and monitoring | AWS documentation |
| `sre` | [Site Reliability Engineering](https://sre.google/sre-book/table-of-contents/) and [The Site Reliability Workbook](https://sre.google/workbook/table-of-contents/) | © Google, CC BY-NC-ND 4.0 |

79 documents, about 4,200–4,500 chunks per index. Documents are **downloaded at runtime and never committed** (see
[`corpus/manifest.yaml`](corpus/manifest.yaml)). *The Phoenix Project* and *TOGAF* are deliberately excluded
because they aren't openly licensed. The eval set asks about both, to check that each approach says "not found"
instead of answering from the model's memory.

## Repo layout

```
src/rag_approaches/
  approaches/diy.py               # 1. diy (+ diy-fanout control): embed -> S3 Vectors QueryVectors -> Converse
  approaches/knowledge_base.py    # 2. kb-rag (RetrieveAndGenerate) and the kb control (Retrieve + our prompt)
  approaches/agentic.py           # 3. agentic: LangGraph agent with a search tool
  approaches/graph.py             # 4. graph: entity graph + community summaries over the DIY chunks
  approaches/agentcore_remote.py  # hosting: the agentic agent, invoked on AgentCore Runtime
  llm.py  chunking.py  corpus.py  pricing.py  evaluation.py  cost_model.py  cli.py  types.py
agent/main.py                     # AgentCore Runtime entrypoint (wraps the same agent)
app/streamlit_app.py              # chat + side-by-side compare: retrieved chunks, trace, tokens, cost
scripts/build_agent_package.py    # builds the ARM64 code zip for AgentCore direct code deployment
infra/terraform/                  # S3, S3 Vectors (2 indexes), KB + data source, IAM
infra/terraform/modules/agentcore # optional AgentCore Runtime hosting (enable_agentcore)
eval/questions.jsonl              # 37 questions: single-hop, multi-hop, filtered, global, unanswerable
config/pricing.yaml               # unit prices (verify before publishing!)
docs/PROGRESS.md                  # step-by-step log of what's been done; start here when resuming
docs/blog-outline.md              # blog structure + findings so far
```

## Quick start

Prerequisites: [uv](https://docs.astral.sh/uv/), Terraform >= 1.10, AWS CLI v2 logged in
(`aws login`), and an account where Bedrock and S3 Vectors are available in your Region.

```powershell
uv sync
cp .env.example .env

# 1. Corpus
uv run rag download
uv run rag prepare

# 2. Infrastructure (optional: build the agent package first to also deploy the AgentCore hosting)
uv run python scripts/build_agent_package.py
cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars
terraform -chdir=infra/terraform init
terraform -chdir=infra/terraform plan -out=tfplan      # review before applying
terraform -chdir=infra/terraform apply tfplan
uv run rag tf-outputs

# 3. Load the indexes, one after the other: they share the embedding quota
uv run rag kb-upload
uv run rag kb-sync
uv run rag index-diy          # paced to 500 req/min; resumable
uv run rag index-graph        # after index-diy; ~25 min and ~$14 of Haiku tokens; resumable

# 4. Try it
uv run rag ask -a diy "What are the four golden signals?"
uv run rag ask -a agentic "How do the AWS Well-Architected Framework and the Google SRE book each recommend learning from incidents?"
uv run rag ask -a graph "What resilience and failure-handling patterns does the knowledge base describe across its sources?"
uv run streamlit run app/streamlit_app.py       # "Compare approaches" mode shows them side by side

# 5. Measure
uv run rag eval               # default: diy,diy-fanout,kb,kb-rag,agentic,graph
uv run rag cost-model --vectors 4500
```

### Tear down

Nothing here runs a cluster, so an idle deployment costs **under $0.01 a week** (S3 and S3 Vectors storage). The
Knowledge Base and the AgentCore runtime cost nothing when idle. Still, remove everything when you're done:

```powershell
terraform -chdir=infra/terraform destroy
```

## Fairness rules

- **Same input:** the DIY index and the KB both ingest the same processed `.txt` files with the same metadata.
  GraphRAG is built from the DIY index's chunks.
- **Same chunking:** fixed-size chunks of about 300 tokens with 20% overlap for all of them.
- **Same model and prompt:** `diy`, `diy-fanout`, `kb` and `graph` share `llm.SYSTEM_PROMPT`.
  `kb-rag` uses the managed prompt and `agentic` uses an agent prompt; those differences are part of what's being
  compared.
- **Extra models are disclosed:** GraphRAG uses Claude Haiku 4.5 at indexing time; `rag index-graph` reports that
  one-off cost separately from per-query cost.
- **Same vector store:** both indexes use S3 Vectors, so the KB's managed pipeline is measured rather than a
  different database. `rag cost-model` also shows what the KB would cost on OpenSearch Serverless.
- **Same output budget:** `max_tokens=2048` for every approach.
- **Context is reported, not hidden:** approaches read different amounts of retrieved text (5 to ~15 passages), so
  the eval reports average context chunks and tokens and multi-hop / global source coverage alongside correctness.
- **Measured, not guessed:** latency and tokens come from API responses. Where AWS doesn't report tokens
  (RetrieveAndGenerate), the result is flagged `estimated`.

## Appendix: hosting the agent on Amazon Bedrock AgentCore Runtime

AgentCore Runtime is a **hosting choice, not a RAG approach**, so it's kept out of the comparison above. The
`agentcore` key runs the *same* agent code as `agentic`, deployed with
[direct code deployment](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/) from
`infra/terraform/modules/agentcore`. Comparing the two isolates what managed hosting costs and buys you:
session isolation in microVMs, scaling and observability, for a ~5 s cold start per new session.

```powershell
uv run python scripts/build_agent_package.py           # then terraform plan/apply as above
uv run rag ask -a agentcore "What are the four golden signals of monitoring?"
uv run rag eval -a agentic,agentcore                   # same agent, local vs. hosted
```

Set `enable_agentcore = false` in `terraform.tfvars` to remove it. The chat app reuses one AgentCore session per
conversation, so only the first message pays the cold start.
