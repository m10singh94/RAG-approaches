# Optional: the agentic agent hosted on Amazon Bedrock AgentCore Runtime (see modules/agentcore).
# It's a hosting choice, not a RAG approach, so it sits outside the comparison. Skipped when
# enable_agentcore = false or build/agent_package.zip doesn't exist.

module "agentcore" {
  source = "./modules/agentcore"
  count  = var.enable_agentcore && local.build_agent ? 1 : 0

  name               = local.name
  project_name       = var.project_name
  region             = var.region
  account_id         = local.account_id
  agent_package_path = var.agent_package_path
  kb_arn             = aws_bedrockagent_knowledge_base.this.arn
  diy_index_arn      = aws_s3vectors_index.diy.index_arn

  environment = {
    RAG_REGION           = var.region
    GENERATION_MODEL_ID  = var.generation_model_id
    EMBEDDING_MODEL_ID   = var.embedding_model_id
    EMBEDDING_DIMENSIONS = tostring(var.embedding_dimensions)
    KB_ID                = aws_bedrockagent_knowledge_base.this.id
    VECTOR_BUCKET        = aws_s3vectors_vector_bucket.this.vector_bucket_name
    DIY_INDEX_NAME       = aws_s3vectors_index.diy.index_name
    AGENT_RETRIEVER      = var.agent_retriever
  }
}

# The resources used to live in this file; these blocks move them into the module without recreating them.
moved {
  from = aws_s3_bucket.artifacts
  to   = module.agentcore[0].aws_s3_bucket.artifacts
}
moved {
  from = aws_s3_bucket_public_access_block.artifacts
  to   = module.agentcore[0].aws_s3_bucket_public_access_block.artifacts
}
moved {
  from = aws_s3_bucket_versioning.artifacts
  to   = module.agentcore[0].aws_s3_bucket_versioning.artifacts
}
moved {
  from = aws_s3_object.agent_package[0]
  to   = module.agentcore[0].aws_s3_object.agent_package
}
moved {
  from = aws_iam_role.agent
  to   = module.agentcore[0].aws_iam_role.agent
}
moved {
  from = aws_iam_role_policy.agent
  to   = module.agentcore[0].aws_iam_role_policy.agent
}
moved {
  from = time_sleep.agent_iam
  to   = module.agentcore[0].time_sleep.agent_iam
}
moved {
  from = aws_bedrockagentcore_agent_runtime.rag_agent[0]
  to   = module.agentcore[0].aws_bedrockagentcore_agent_runtime.rag_agent
}
