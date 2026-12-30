"""Reusable field definitions shared across many AI model providers."""

from collections.abc import Iterable
from typing import Any

from app.config.ai_models.types import AIModelField, ModelCapability

# ---------------------------------------------------------------------------
# Authentication / credential fields
# ---------------------------------------------------------------------------

API_KEY = AIModelField(
    name="apiKey",
    display_name="API Key",
    field_type="PASSWORD",
    required=True,
    placeholder="Your API Key",
    is_secret=True,
)

API_KEY_OPTIONAL = AIModelField(
    name="apiKey",
    display_name="API Key",
    field_type="PASSWORD",
    required=False,
    placeholder="Your API Key (optional)",
    is_secret=True,
)

ENDPOINT = AIModelField(
    name="endpoint",
    display_name="Endpoint URL",
    field_type="URL",
    required=True,
    placeholder="https://api.example.com/v1",
)

ENDPOINT_OPTIONAL = AIModelField(
    name="endpoint",
    display_name="Endpoint URL",
    field_type="URL",
    required=False,
    placeholder="https://api.example.com/v1",
)

DEPLOYMENT_NAME = AIModelField(
    name="deploymentName",
    display_name="Deployment Name",
    field_type="TEXT",
    required=True,
    placeholder="Your deployment name",
    description=(
        "Usually the same as the model name. "
        "Change it if your deployment is named differently."
    ),
)

# ---------------------------------------------------------------------------
# Model identification fields
# ---------------------------------------------------------------------------

def model_field(placeholder: str = "Model name", required: bool = True) -> AIModelField:
    return AIModelField(
        name="model",
        display_name="Model Name",
        field_type="TEXT",
        required=required,
        placeholder=placeholder,
    )

FRIENDLY_NAME = AIModelField(
    name="modelFriendlyName",
    display_name="Model Friendly Name (Optional)",
    field_type="TEXT",
    required=False,
    placeholder="e.g., My Custom Model",
)

# ---------------------------------------------------------------------------
# LLM-specific flags
# ---------------------------------------------------------------------------

CONTEXT_LENGTH = AIModelField(
    name="contextLength",
    display_name="Context Length",
    field_type="NUMBER",
    required=False,
    placeholder="e.g. 128000",
    validation={"minLength": 1, "maxLength": 1000000},
)

IS_MULTIMODAL_LLM = AIModelField(
    name="isMultimodal",
    display_name="Multimodal",
    field_type="BOOLEAN",
    required=False,
    default_value=True,
    description="Supports text + image input",
)

IS_REASONING = AIModelField(
    name="isReasoning",
    display_name="Reasoning",
    field_type="BOOLEAN",
    required=False,
    default_value=True,
    description="Supports chain-of-thought reasoning",
)

DEFAULT_REASONING_EFFORT = AIModelField(
    name="defaultReasoningEffort",
    display_name="Default reasoning effort",
    field_type="SELECT",
    required=False,
    options=[
        {"value": "low", "label": "Low"},
        {"value": "medium", "label": "Medium"},
        {"value": "high", "label": "High"},
        {"value": "max", "label": "Max"},
    ],
    placeholder="Platform default",
    description="Used when a chat or agent does not choose one. Models without such a setting ignore it.",
    show_when={"field": "isReasoning", "equals": "true"},
)

CUSTOM_REASONING_EFFORT = AIModelField(
    name="customReasoningEffort",
    display_name="Custom reasoning effort",
    field_type="TEXT",
    required=False,
    placeholder="e.g. xhigh",
    description="Sent to the model exactly as typed, in place of a default level. Leave empty when a level is set.",
    show_when={"field": "isReasoning", "equals": "true"},
)

IS_MULTIMODAL_EMBEDDING = AIModelField(
    name="isMultimodal",
    display_name="Multimodal",
    field_type="BOOLEAN",
    required=False,
    default_value=False,
    description="Supports multimodal embeddings",
)

# For a server the admin runs; read by ``app.utils.aimodels.served_on_gpu``.
SERVED_ON_GPU = AIModelField(
    name="servedOnGpu",
    display_name="Runs on a GPU",
    field_type="BOOLEAN",
    required=False,
    default_value=False,
    description=(
        "Turn on if this server has a GPU. PipesHub then sends it larger batches, several at a time. "
        "When off, a server on a private address gets small batches, one at a time, to suit a CPU, "
        "unless the model has a rate limit."
    ),
)

DIMENSIONS = AIModelField(
    name="dimensions",
    display_name="Output Dimensions",
    field_type="NUMBER",
    required=False,
    placeholder="Leave empty for model default",
    description="Override the embedding output dimensions (only supported by some models)",
    validation={"minLength": 1, "maxLength": 65536},
)

TRUST_REMOTE_CODE = AIModelField(
    name="trustRemoteCode",
    display_name="Trust Remote Code",
    field_type="BOOLEAN",
    required=False,
    default_value=False,
    description=(
        "Allow loading custom model code from HuggingFace Hub "
        "(required for models like nomic-ai/nomic-embed-text-v2-moe). "
        "Only enable for models you trust."
    ),
)

# ---------------------------------------------------------------------------
# AWS Bedrock fields
# ---------------------------------------------------------------------------

AWS_ACCESS_KEY_ID = AIModelField(
    name="awsAccessKeyId",
    display_name="AWS Access Key ID",
    field_type="PASSWORD",
    required=False,
    placeholder="Leave empty to use EC2 IAM role",
    is_secret=True,
)

AWS_SECRET_KEY = AIModelField(
    name="awsAccessSecretKey",
    display_name="AWS Access Secret Key",
    field_type="PASSWORD",
    required=False,
    placeholder="Leave empty to use EC2 IAM role",
    is_secret=True,
)

REGION = AIModelField(
    name="region",
    display_name="Region",
    field_type="TEXT",
    required=True,
    placeholder="us-east-1",
)

BEDROCK_ENDPOINT_URL = AIModelField(
    name="endpoint_url",
    display_name="Endpoint URL",
    field_type="TEXT",
    required=False,
    placeholder="Leave empty to use the regional endpoint",
    description="Optional private endpoint for Bedrock runtime, for example an interface VPC endpoint.",
)

BEDROCK_PROVIDER = AIModelField(
    name="provider",
    display_name="Provider",
    field_type="SELECT",
    required=True,
    default_value="anthropic",
    options=[
        {"value": "anthropic", "label": "Anthropic (Claude)"},
        {"value": "openai", "label": "OpenAI"},
        {"value": "mistral", "label": "Mistral"},
        {"value": "meta", "label": "Meta (Llama)"},
        {"value": "qwen", "label": "Qwen"},
        {"value": "deepseek", "label": "DeepSeek"},
        {"value": "cohere", "label": "Cohere"},
        {"value": "amazon", "label": "Amazon (Nova / Titan)"},
        {"value": "ai21", "label": "AI21 Labs"},
        {"value": "other", "label": "Other (Custom)"},
    ],
)

BEDROCK_PROVIDER_EMBEDDING = AIModelField(
    name="provider",
    display_name="Provider",
    field_type="SELECT",
    required=True,
    default_value="cohere",
    options=[
        {"value": "cohere", "label": "Cohere"},
        {"value": "amazon", "label": "Amazon (Nova / Titan)"},
        {"value": "other", "label": "Other (Custom)"},
    ],
)

CUSTOM_PROVIDER = AIModelField(
    name="customProvider",
    display_name="Custom Provider Name",
    field_type="TEXT",
    required=False,
    placeholder="Only needed if you selected 'Other' as provider",
)


# ---------------------------------------------------------------------------
# Convenience bundles
# ---------------------------------------------------------------------------

LLM_COMMON_TAIL = [FRIENDLY_NAME, CONTEXT_LENGTH, IS_MULTIMODAL_LLM, IS_REASONING, DEFAULT_REASONING_EFFORT, CUSTOM_REASONING_EFFORT]
EMBEDDING_COMMON_TAIL = [FRIENDLY_NAME, DIMENSIONS, IS_MULTIMODAL_EMBEDDING]


# ---------------------------------------------------------------------------
# Identity forwarding (gateway providers)
#
# Flat keys, so the dialog renders them with the field types it already has.
# ``app.services.model_identity.transport.instrument.settings_from_config``
# reads them (or a nested ``identityForwarding`` object sent through the API).
# ---------------------------------------------------------------------------

# Every capability a gateway provider can serve takes its calls through the gateway.
GATEWAY_CAPABILITIES = [
    ModelCapability.TEXT_GENERATION,
    ModelCapability.EMBEDDING,
    ModelCapability.IMAGE_GENERATION,
    ModelCapability.TTS,
    ModelCapability.STT,
]

IDENTITY_FORWARDING_FIELDS = [
    AIModelField(
        name="identityForwardingEnabled",
        display_name="Forward user identity to the gateway",
        field_type="BOOLEAN",
        required=False,
        default_value=False,
        description=(
            "Send who is asking (and, if the organisation policy allows, their groups) with each "
            "request, so the gateway can apply per-user budgets, rate limits and model access. "
            "What is sent is set under Identity forwarding policy."
        ),
    ),
    AIModelField(
        name="identityForwardingMode",
        display_name="Identity forwarding format",
        field_type="SELECT",
        required=False,
        default_value="headers",
        options=[
            {"value": "headers", "label": "LiteLLM headers"},
            {"value": "template", "label": "Header template (Portkey, Helicone, Cloudflare, Azure APIM)"},
        ],
    ),
    AIModelField(
        name="identityForwardingPreset",
        display_name="Gateway preset",
        field_type="SELECT",
        required=False,
        default_value="litellm",
        options=[
            {"value": "litellm", "label": "LiteLLM"},
            {"value": "portkey", "label": "Portkey"},
            {"value": "helicone", "label": "Helicone"},
            {"value": "cloudflare", "label": "Cloudflare AI Gateway"},
            {"value": "apim", "label": "Azure API Management"},
            {"value": "custom", "label": "Custom headers"},
        ],
        description="Used with the header template format.",
    ),
    AIModelField(
        name="identityForwardingServiceApiKey",
        display_name="Service API key for background work (Optional)",
        field_type="PASSWORD",
        required=False,
        placeholder="A separate gateway key for indexing and extraction",
        description=(
            "Background work (indexing, extraction) has no signed-in user. Give it its own gateway "
            "key and team so its spend is budgeted apart from people's."
        ),
        is_secret=True,
    ),
]


def add_identity_forwarding(builder: Any, capabilities: Iterable[Any]) -> Any:  # noqa: ANN401 - the builder and capability types are defined by the registry that calls this
    """Add the identity forwarding fields to ``builder`` for each capability."""
    for capability in capabilities:
        for identity_field in IDENTITY_FORWARDING_FIELDS:
            builder.add_field(identity_field, capability)
    return builder
