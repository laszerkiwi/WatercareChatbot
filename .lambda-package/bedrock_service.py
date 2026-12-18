import json
import os

import boto3
from botocore.config import Config


class BedrockConfigurationError(ValueError):
    pass


class BedrockService:
    def __init__(self, client=None):
        self.model_id = os.getenv("BEDROCK_MODEL_ID", "").strip()
        if not self.model_id:
            raise BedrockConfigurationError("BEDROCK_MODEL_ID must be configured.")

        try:
            self.max_tokens = int(os.getenv("AI_MAX_TOKENS", "800"))
            self.temperature = float(os.getenv("AI_TEMPERATURE", "0"))
        except ValueError as error:
            raise BedrockConfigurationError(
                "AI_MAX_TOKENS and AI_TEMPERATURE must be numeric."
            ) from error

        if not 1 <= self.max_tokens <= 8192:
            raise BedrockConfigurationError(
                "AI_MAX_TOKENS must be between 1 and 8192."
            )
        if not 0 <= self.temperature <= 1:
            raise BedrockConfigurationError(
                "AI_TEMPERATURE must be between 0 and 1."
            )

        region_name = os.getenv("AI_REGION") or os.getenv("AWS_REGION")
        if client is None:
            client_config = Config(
                connect_timeout=3,
                read_timeout=120,
                retries={"total_max_attempts": 2, "mode": "standard"},
            )
            client = boto3.client(
                "bedrock-runtime",
                region_name=region_name,
                config=client_config,
            )
        self.client = client

    def generate_json(self, system_prompt, user_payload, output_schema):
        result = self.client.converse(
            modelId=self.model_id,
            system=[{"text": system_prompt}],
            messages=[{
                "role": "user",
                "content": [{"text": json.dumps(user_payload)}],
            }],
            inferenceConfig={
                "temperature": self.temperature,
                "maxTokens": self.max_tokens,
            },
            outputConfig={
                "textFormat": {
                    "type": "json_schema",
                    "structure": {
                        "jsonSchema": {
                            "name": "watercare_assistant_response",
                            "description": (
                                "Extract explicit report values into the "
                                "Watercare assistant response structure."
                            ),
                            "schema": json.dumps(output_schema),
                        },
                    },
                },
            },
        )
        if result.get("stopReason") == "max_tokens":
            raise ValueError("The Bedrock response exceeded the configured token limit.")

        content = result.get("output", {}).get("message", {}).get("content", [])
        response_text = "".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
        if not response_text:
            raise ValueError("Bedrock returned an empty response.")

        try:
            parsed = json.loads(response_text)
        except json.JSONDecodeError as error:
            raise ValueError("Bedrock returned invalid JSON.") from error
        if not isinstance(parsed, dict):
            raise ValueError("Bedrock returned an invalid JSON object.")
        return parsed
