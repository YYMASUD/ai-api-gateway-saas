variable "project_name" {
  description = "Deployment project slug."
  type        = string
  default     = "ai-api-gateway-saas"
}

variable "environment" {
  description = "Deployment environment name (staging or production)."
  type        = string
  default     = "staging"
}

variable "aws_region" {
  description = "AWS region for every resource."
  type        = string
  default     = "us-east-1"
}

variable "vpc_cidr" {
  description = "CIDR for the gateway VPC."
  type        = string
  default     = "10.40.0.0/16"
}

variable "public_subnet_cidrs" {
  description = "Two public subnet CIDRs (ALB only)."
  type        = list(string)
  default     = ["10.40.10.0/24", "10.40.11.0/24"]
}

variable "private_subnet_cidrs" {
  description = "Two private subnet CIDRs (ECS, RDS, Redis)."
  type        = list(string)
  default     = ["10.40.20.0/24", "10.40.21.0/24"]
}

variable "az_count" {
  description = "Number of availability zones to use."
  type        = number
  default     = 2
}

variable "db_instance_class" {
  description = "RDS instance class."
  type        = string
  default     = "db.t4g.medium"
}

variable "db_allocated_storage_gb" {
  description = "RDS allocated storage in GiB."
  type        = number
  default     = 50
}

variable "db_backup_retention_days" {
  description = "RDS automated backup retention (point-in-time recovery window)."
  type        = number
  default     = 14
}

variable "redis_node_type" {
  description = "ElastiCache node type."
  type        = string
  default     = "cache.t4g.small"
}

variable "api_image" {
  description = "API container image (immutable digest or tag)."
  type        = string
}

variable "worker_image" {
  description = "Worker container image."
  type        = string
}

variable "web_image" {
  description = "Web container image."
  type        = string
}

variable "litellm_image" {
  description = "LiteLLM proxy image."
  type        = string
  default     = "ghcr.io/berriai/litellm:main-stable"
}

variable "api_cpu" {
  description = "API task CPU units."
  type        = number
  default     = 1024
}

variable "api_memory" {
  description = "API task memory (MiB)."
  type        = number
  default     = 2048
}

variable "api_desired_count" {
  description = "API task count."
  type        = number
  default     = 2
}

variable "worker_desired_count" {
  description = "Worker task count."
  type        = number
  default     = 1
}

variable "web_desired_count" {
  description = "Web task count."
  type        = number
  default     = 2
}

variable "certificate_arn" {
  description = "ACM certificate ARN for the public HTTPS listener; empty uses HTTP only (staging)."
  type        = string
  default     = ""
}

variable "secrets" {
  description = "Application secrets stored in Secrets Manager. Supply via TF_VAR_secrets; never commit values."
  type        = map(string)
  sensitive   = true
  default     = {}
}

variable "alert_email" {
  description = "Email subscribed to operational alarms; empty disables the subscription."
  type        = string
  default     = ""
}

variable "tags" {
  description = "Common resource tags."
  type        = map(string)
  default     = {}
}
