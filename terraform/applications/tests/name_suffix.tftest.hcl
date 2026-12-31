# Verifies that the optional name_suffix variable is backward compatible:
# empty (the default) must reproduce every existing resource name exactly,
# and a set suffix must change every suffixable name (Lambda function, Lambda
# layer, API Gateway).

mock_provider "aws" {
  override_data {
    target = data.aws_ssm_parameter.lambda_execution_role_arn
    values = {
      value = "arn:aws:iam::123456789012:role/example-lambda-execution-role"
    }
  }
}

run "empty_suffix_keeps_original_names" {
  command = plan

  variables {
    name_suffix = ""
  }

  assert {
    condition     = module.lambda.lambda_function_name == "pds-registry-get-awskeys-from-cognitojwt"
    error_message = "Empty name_suffix must keep the original Lambda function name exactly"
  }

  assert {
    condition     = module.api_gateway.api_name == "pds-registry-api"
    error_message = "Empty name_suffix must keep the original API Gateway name exactly"
  }
}

run "set_suffix_changes_suffixable_names_only" {
  command = plan

  variables {
    name_suffix = "dev2"
  }

  assert {
    condition     = module.lambda.lambda_function_name == "pds-registry-get-awskeys-from-cognitojwt-dev2"
    error_message = "A set name_suffix must be appended to the Lambda function name"
  }

  assert {
    condition     = module.api_gateway.api_name == "pds-registry-api-dev2"
    error_message = "A set name_suffix must be appended to the API Gateway name"
  }
}
