output "bucket_name" {
  description = "The private bucket received mail lands in, under inbox/."
  value       = aws_s3_bucket.mailbox.bucket
}

output "mail_domain" {
  description = "Mail to any address at this domain lands in the bucket."
  value       = local.mail_domain
}
