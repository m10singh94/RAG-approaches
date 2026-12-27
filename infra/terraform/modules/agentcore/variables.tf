variable "name" {
  description = "Resource name prefix (project name + random suffix)."
  type        = string
}

variable "project_name" {
  type = string
}

variable "region" {
  type = string
}

variable "account_id" {
  type = string
}

variable "agent_package_path" {
  description = "Zip built by scripts/build_agent_package.py."
  type        = string
}

variable "kb_arn" {
  description = "Knowledge Base the agent's search tool retrieves from."
  type        = string
}

variable "diy_index_arn" {
  description = "DIY S3 Vectors index (used when AGENT_RETRIEVER=diy)."
  type        = string
}

variable "environment" {
  description = "Environment variables for the runtime; the agent reads its settings from these."
  type        = map(string)
}
