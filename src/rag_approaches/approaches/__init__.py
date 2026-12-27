"""Approach registry. Imports are lazy so the AgentCore package only pulls in what it needs."""

from __future__ import annotations

APPROACHES = {
    "diy": "DIY: Titan embeddings + S3 Vectors + Converse",
    "diy-fanout": "DIY fan-out: one search per source, merged, one LLM call",
    "kb": "Knowledge Base: Retrieve API + same prompt as DIY",
    "kb-rag": "Knowledge Base: managed RetrieveAndGenerate",
    "agentic": "Agentic: LangGraph agent, run locally",
    "graph": "GraphRAG: DIY knowledge graph + community summaries",
    # Hosting, not a RAG approach: the same agent as `agentic`, run on AgentCore Runtime (README appendix).
    "agentcore": "Hosting: the agentic agent on AgentCore Runtime",
}


def get_approach(name: str):
    if name == "diy":
        from rag_approaches.approaches.diy import DiyRag

        return DiyRag()
    if name == "diy-fanout":
        from rag_approaches.approaches.diy import DiyFanoutRag

        return DiyFanoutRag()
    if name in ("kb", "kb-rag"):
        from rag_approaches.approaches.knowledge_base import KnowledgeBaseRag

        return KnowledgeBaseRag(managed_generation=name == "kb-rag")
    if name == "agentic":
        from rag_approaches.approaches.agentic import AgenticRag

        return AgenticRag()
    if name == "graph":
        from rag_approaches.approaches.graph import GraphRag

        return GraphRag()
    if name == "agentcore":
        from rag_approaches.approaches.agentcore_remote import AgentCoreRag

        return AgentCoreRag()
    raise ValueError(f"Unknown approach {name!r}; choose from {', '.join(APPROACHES)}")
