terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.36"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.0"
    }
    newrelic = {
      source  = "newrelic/newrelic"
      version = ">= 3.102.2, < 4.0.0"
    }
  }
}

provider "aws" {
  region = "us-west-2" # Supported: us-west-2, ap-south-1
}

provider "newrelic" {
  account_id = 0 # Replace with your NR account ID.
  region     = "US"
}
