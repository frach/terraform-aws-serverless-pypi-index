output "cloudfront_pypi_index_url" {
  value       = module.cloudfront.cloudfront_distribution_domain_name
  description = "The domain name of the CloudFront distribution"
}

output "index_url" {
  value       = "https://${length(var.cloudfront_aliases) > 0 ? var.cloudfront_aliases[0] : module.cloudfront.cloudfront_distribution_domain_name}/simple/"
  description = "The URL of the PEP 503 simple index, to pass to pip/uv as --index-url (uses the first custom domain when set)"
}

output "cloudfront_distribution_id" {
  value       = module.cloudfront.cloudfront_distribution_id
  description = "The ID of the CloudFront distribution (e.g. for /simple/* invalidations after uploads)"
}

output "cloudfront_distribution_arn" {
  value       = module.cloudfront.cloudfront_distribution_arn
  description = "The ARN of the CloudFront distribution"
}

output "uploader_policy_json" {
  value = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "UploadPackages"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:ListBucket"]
        Resource = [local.s3_bucket_arn, "${local.s3_bucket_arn}/*"]
      },
      {
        Sid      = "InvalidateIndex"
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation"]
        Resource = module.cloudfront.cloudfront_distribution_arn
      }
    ]
  })
  description = "IAM policy JSON for a CI identity that uploads packages and invalidates /simple/* (attach it to e.g. a GitHub Actions OIDC role)"
}

output "policy_writer_policy_json" {
  value = var.policy_s3_bucket == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteIndexPolicy"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "arn:${data.aws_partition.current.partition}:s3:::${var.policy_s3_bucket}/${var.policy_s3_key}"
      },
      {
        Sid      = "InvalidateIndex"
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation"]
        Resource = module.cloudfront.cloudfront_distribution_arn
      }
    ]
  })
  description = "IAM policy JSON for whatever writes the index policy file: put the file, then invalidate /simple/* (null without policy_s3_bucket)"
}

output "s3_bucket_id" {
  value       = local.s3_bucket_id
  description = "The name of the S3 bucket"
}

output "s3_bucket_arn" {
  value       = local.s3_bucket_arn
  description = "The ARN of the S3 bucket"
}

output "s3_bucket_domain_name" {
  value       = local.s3_bucket_regional_domain_name
  description = "The regional domain name of the S3 bucket"
}

output "s3_bucket_policy" {
  value       = var.s3_create_bucket ? module.s3_bucket.s3_bucket_policy : aws_s3_bucket_policy.s3_bucket_policy[0].policy
  description = "The bucket policy JSON attached by this module (merged with the optional deny policies for a created bucket)"
}

output "auth_secret_arn" {
  value       = try(aws_secretsmanager_secret.auth[0].arn, null)
  description = "The ARN of the Secrets Manager secret holding Basic Auth credentials (null when auth is disabled)"
}

output "auth_secret_name" {
  value       = try(aws_secretsmanager_secret.auth[0].name, null)
  description = "The name of the Secrets Manager secret holding Basic Auth credentials (null when auth is disabled)"
}

output "upload_url" {
  value       = var.upload_enabled ? "https://${length(var.cloudfront_aliases) > 0 ? var.cloudfront_aliases[0] : module.cloudfront.cloudfront_distribution_domain_name}/upload/" : null
  description = "The upload URL for twine (--repository-url), uv publish (--publish-url) and poetry (repositories.<name>.url); null when uploads are disabled"
}

output "upload_secret_arn" {
  value       = try(aws_secretsmanager_secret.upload[0].arn, null)
  description = "The ARN of the Secrets Manager secret holding upload credentials (null when uploads are disabled)"
}

output "upload_secret_name" {
  value       = try(aws_secretsmanager_secret.upload[0].name, null)
  description = "The name of the Secrets Manager secret holding upload credentials (null when uploads are disabled)"
}
