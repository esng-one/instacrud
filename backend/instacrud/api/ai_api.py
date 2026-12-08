# api/ai_api.py

from typing import Annotated, AsyncIterator, List, Optional
import base64
import anthropic
import openai
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from loguru import logger
from instacrud.api.api_utils import role_required
from instacrud.api.rate_limiter import limiter, AI_RATE_LIMIT, get_user_identifier
from instacrud.api.ai_dto import (
    ChatRequest,
    CompletionRequest,
    CompletionResponse,
    CompletionWithImageRequest,
    EmbeddingRequest,
    EmbeddingResponse,
    ImageGenerationRequest,
    ImageGenerationResponse,
    McpCompletionRequest,
    McpResourceRequest,
    McpToolsResponse,
    McpResourcesResponse,
    McpResourceContentResponse,
    McpToolInfo,
    McpResourceInfo,
)
from instacrud.ai.ai_service import AiServiceClient
from instacrud.ai.mcp_client import McpServerAccessError, validate_mcp_server_url
from instacrud.ai.usage_tracker import UsageLimitExceeded, TierAccessDenied
from instacrud.model.system_model import AiModel, Role
from instacrud.context import current_user_context

router = APIRouter()


def provider_error(action: str, exc: Exception) -> HTTPException:
    """Translate an AI provider failure into an honest status without leaking provider details.

    The provider's own message can carry account identifiers, so it is logged, not returned.
    """
    if isinstance(exc, (openai.APITimeoutError, anthropic.APITimeoutError)):
        status, reason = 504, "the AI provider timed out"
    elif isinstance(exc, (openai.APIConnectionError, anthropic.APIConnectionError)):
        status, reason = 502, "the AI provider could not be reached"
    elif isinstance(exc, (openai.APIStatusError, anthropic.APIStatusError)):
        upstream = exc.status_code
        if upstream in (400, 413, 422):
            status, reason = 400, "the AI provider rejected the request"
        elif upstream in (401, 403):
            status, reason = 502, "the AI provider rejected the configured credentials"
        elif upstream == 404:
            status, reason = 502, "the AI provider no longer serves this model"
        elif upstream == 429:
            status, reason = 503, "the AI provider is rate limiting requests; try again shortly"
        else:
            status, reason = 502, "the AI provider returned an error"
    elif isinstance(exc, (openai.OpenAIError, anthropic.AnthropicError)):
        # Raised before any request is sent, e.g. when the provider API key is not set.
        status, reason = 503, "the AI provider is not configured"
    else:
        status, reason = 500, "an internal error occurred"
    logger.error(f"{action} failed ({status}): {type(exc).__name__}: {exc}")
    return HTTPException(status_code=status, detail=f"{action} failed: {reason}")


STREAM_INTERRUPTED = "\n\n[The AI provider stopped responding before the answer was complete.]"


async def prime_stream(chunks: AsyncIterator[str]) -> tuple[Optional[str], AsyncIterator[str]]:
    """Pull the first chunk before the response starts.

    Provider failures (bad parameters, retired model, missing key) almost always happen before the
    first token; raising here lets the endpoint answer with a real status instead of an empty 200.
    """
    iterator = chunks.__aiter__()
    try:
        return await iterator.__anext__(), iterator
    except StopAsyncIteration:
        return None, iterator


async def relay_stream(first: Optional[str], rest: AsyncIterator[str], action: str) -> AsyncIterator[str]:
    """Yield a primed stream; a failure after output has started is marked in the text, not dropped."""
    if first is not None:
        yield first
    try:
        async for chunk in rest:
            yield chunk
    except Exception as exc:  # the status line is already sent, so say so in the body
        logger.error(f"{action} stream interrupted: {type(exc).__name__}: {exc}")
        yield STREAM_INTERRUPTED


# ------------------------------
# COMPLETION ENDPOINTS
# ------------------------------

@router.post("/completion", response_model=CompletionResponse, tags=["ai"])
@limiter.limit(AI_RATE_LIMIT, key_func=get_user_identifier)
async def create_completion(
    request: Request,
    data: CompletionRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Generate text completion.

    Requires a model with `completion=True`.
    """
    try:
        # Get current user context
        user_ctx = current_user_context.get()

        # Get AI model
        ai_model = await AiModel.find_one(AiModel.model_identifier == data.model_id)
        if not ai_model:
            raise HTTPException(status_code=404, detail=f"Model {data.model_id} not found")

        if not ai_model.completion:
            raise HTTPException(status_code=400, detail=f"Model {data.model_id} does not support completion")

        # Create client with usage tracking
        client = AiServiceClient(ai_model=ai_model, user_id=user_ctx.user_id)

        # Check tier access before streaming to ensure proper error handling
        # (exceptions in streaming generators don't propagate properly)
        await client._check_tier_access()

        if data.stream:
            first, rest = await prime_stream(client.get_completion_streaming(data.prompt, reasoning=data.reasoning))

            async def generate():
                total_content = ""
                try:
                    async for chunk in relay_stream(first, rest, "Completion"):
                        total_content += chunk
                        yield chunk
                finally:
                    # Track usage after streaming completes
                    if total_content and user_ctx.user_id:
                        from instacrud.ai.usage_tracker import UsageTracker
                        # Rough estimate: 1 token per 4 characters
                        estimated_tokens = len(total_content) // 4
                        if estimated_tokens > 0:
                            # Calculate cost in credits: (tokens * cost_per_1M) / 1,000,000
                            cost = 0.0
                            if ai_model.output_tokens_cost:
                                cost = (estimated_tokens * ai_model.output_tokens_cost) / 1_000_000
                            else:
                                # Fallback: assume 0.000001 credits per token if no pricing
                                cost = estimated_tokens * 0.000001

                            try:
                                await UsageTracker.check_and_increment_usage(
                                    user_id=user_ctx.user_id,
                                    cost=cost
                                )
                            except Exception as e:
                                # Don't fail the stream if usage tracking fails
                                print(f"Warning: Failed to track streaming usage: {e}")

            return StreamingResponse(generate(), media_type="text/plain")
        else:
            content = await client.get_completion(data.prompt)
            return CompletionResponse(content=content, model_id=data.model_id)

    except TierAccessDenied as e:
        raise HTTPException(status_code=403, detail=e.message)
    except UsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise provider_error("Completion", e)


@router.post("/chat", response_model=CompletionResponse, tags=["ai"])
@limiter.limit(AI_RATE_LIMIT, key_func=get_user_identifier)
async def create_chat(
    request: Request,
    data: ChatRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Chat completion with optional system prompt and function calling.

    **System prompt variable bindings** (applied when `system_prompt` is set):
    - `$PATH` is replaced with the value of `path` if provided
    - `$CONTEXT` is replaced with the value of `context` if provided
    Both substitutions are skipped when the corresponding field is absent.

    **Tool calling** (`tools` field):
    - `null` (default) — no tools bound; behaves like `/completion` with an optional system message
    - `"*"` — all registered tools are bound (ALL_TOOLS: generic CRUD, Conversations, find_entities).
      The model runs a tool-calling loop (up to 10 iterations) and returns the final text response.
      New tool groups added to ALL_TOOLS are automatically included.
      When tools are used, `stream` is ignored and the full response is returned once the loop completes.
    """
    try:
        user_ctx = current_user_context.get()

        # --- Injection guard: validate all user-controlled string fields before any LLM call ---
        from instacrud.ai.functions.crud import _check_prompt_injection as _pi_check
        _pi_fields = [("prompt", data.prompt)]
        if data.system_prompt is not None:
            _pi_fields.append(("system_prompt", data.system_prompt))
        if data.path is not None:
            _pi_fields.append(("path", data.path))
        if data.context is not None:
            _pi_fields.append(("context", data.context))
        for _field, _value in _pi_fields:
            try:
                _pi_check(_value, _field)
            except ValueError as _exc:
                raise HTTPException(status_code=400, detail=str(_exc))

        ai_model = await AiModel.find_one(AiModel.model_identifier == data.model_id)
        if not ai_model:
            raise HTTPException(status_code=404, detail=f"Model {data.model_id} not found")

        if not ai_model.completion:
            raise HTTPException(status_code=400, detail=f"Model {data.model_id} does not support completion")

        client = AiServiceClient(ai_model=ai_model, user_id=user_ctx.user_id)
        await client._check_tier_access()

        from langchain_core.messages import HumanMessage, SystemMessage

        # Build message list, injecting system prompt with variable substitution.
        # Both variables are resolved in a single pass over the original template so that
        # a value injected for $PATH can never itself contain $CONTEXT and trigger a second
        # substitution (chained / double-substitution injection).
        messages = []
        if data.system_prompt:
            import re
            subs = {}
            if data.path is not None:
                subs["$PATH"] = data.path
            if data.context is not None:
                subs["$CONTEXT"] = data.context
            if subs:
                pattern = re.compile("|".join(re.escape(k) for k in subs))
                sp = pattern.sub(lambda m: subs[m.group(0)], data.system_prompt)
            else:
                sp = data.system_prompt
            messages.append(SystemMessage(content=sp))
        messages.append(HumanMessage(content=data.prompt))

        # Tool-calling agentic loop
        if data.tools == "*":
            import json
            from langchain_core.messages import AIMessage, ToolMessage
            from instacrud.ai.functions.crud import ALL_TOOLS
            from instacrud.ai.tools import to_langchain_tool
            from instacrud.ai.usage_tracker import UsageTracker

            _TOOL_DIRECTIVE = (
                "\n\nYou have access to CRUD tools that can fetch, create, update, and delete records. "
                "When answering a question that requires data not already present in the context "
                "(for example, resolving an ID to its full record, looking up a related entity, "
                "or verifying a field value), call the appropriate tool immediately — "
                "do NOT ask the user to look it up or navigate elsewhere. "
                "Always retrieve the information yourself before answering."
                "\n\nBefore performing any write operation (create, update, or delete), "
                "you MUST describe the exact change you are about to make and ask the user for explicit confirmation. "
                "Only proceed with the write after the user has confirmed."
            )
            # Inject the directive into the existing system message, or prepend a new one.
            if messages and isinstance(messages[0], SystemMessage):
                messages[0] = SystemMessage(content=messages[0].content + _TOOL_DIRECTIVE)
            else:
                messages.insert(0, SystemMessage(content=_TOOL_DIRECTIVE.strip()))

            lc_tools = [to_langchain_tool(t) for t in ALL_TOOLS]
            bound = client.model.bind_tools(lc_tools)
            final_content = ""
            total_output_chars = 0

            for _ in range(10):
                response = await bound.ainvoke(messages)
                messages.append(response)

                # GPT-6 (Responses API) and Claude 5.x return content blocks; keep only the visible text
                response_text = client._content_to_text(response.content)
                total_output_chars += len(response_text)

                if not getattr(response, "tool_calls", None):
                    final_content = response_text
                    break

                for tc in response.tool_calls:
                    tdef = next((t for t in ALL_TOOLS if t.name == tc["name"]), None)
                    if tdef is None:
                        content_str = f"Error: unknown tool {tc['name']}"
                    else:
                        try:
                            result = await tdef.fn(**tc["args"])
                            content_str = json.dumps(result, default=str)
                        except Exception as exc:
                            content_str = f"Error: {exc}"
                    messages.append(ToolMessage(content=content_str, tool_call_id=tc["id"]))

            # Track usage for the entire agentic loop (all LLM roundtrips combined)
            if user_ctx.user_id and total_output_chars > 0:
                estimated_tokens = total_output_chars // 4
                if estimated_tokens > 0:
                    if ai_model.output_tokens_cost:
                        cost = (estimated_tokens * ai_model.output_tokens_cost) / 1_000_000
                    else:
                        cost = estimated_tokens * 0.000001
                    try:
                        await UsageTracker.check_and_increment_usage(
                            user_id=user_ctx.user_id,
                            cost=cost
                        )
                    except Exception as e:
                        print(f"Warning: Failed to track agentic loop usage: {e}")

            if data.stream:
                async def generate_tool():
                    yield final_content
                return StreamingResponse(generate_tool(), media_type="text/plain")

            return CompletionResponse(content=final_content, model_id=data.model_id)

        # No tools — regular streaming/non-streaming completion with optional system message
        if data.stream:
            first, rest = await prime_stream(client.get_completion_streaming(messages, reasoning=data.reasoning))

            async def generate():
                total_content = ""
                try:
                    async for chunk in relay_stream(first, rest, "Chat"):
                        total_content += chunk
                        yield chunk
                finally:
                    if total_content and user_ctx.user_id:
                        from instacrud.ai.usage_tracker import UsageTracker
                        estimated_tokens = len(total_content) // 4
                        if estimated_tokens > 0:
                            cost = 0.0
                            if ai_model.output_tokens_cost:
                                cost = (estimated_tokens * ai_model.output_tokens_cost) / 1_000_000
                            else:
                                cost = estimated_tokens * 0.000001
                            try:
                                await UsageTracker.check_and_increment_usage(
                                    user_id=user_ctx.user_id,
                                    cost=cost
                                )
                            except Exception as e:
                                print(f"Warning: Failed to track streaming usage: {e}")

            return StreamingResponse(generate(), media_type="text/plain")
        else:
            content = await client.get_completion(messages)
            return CompletionResponse(content=content, model_id=data.model_id)

    except TierAccessDenied as e:
        raise HTTPException(status_code=403, detail=e.message)
    except UsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise provider_error("Chat", e)


@router.post("/completion/image", response_model=CompletionResponse, tags=["ai"])
@limiter.limit(AI_RATE_LIMIT, key_func=get_user_identifier)
async def create_completion_with_image(
    request: Request,
    data: CompletionWithImageRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Generate completion with image input.

    Requires a model with `image_completion=True`.
    Provide either `image_url` or `image_data` (base64 encoded).
    """
    try:
        # Get current user context
        user_ctx = current_user_context.get()

        # Get AI model
        ai_model = await AiModel.find_one(AiModel.model_identifier == data.model_id)
        if not ai_model:
            raise HTTPException(status_code=404, detail=f"Model {data.model_id} not found")

        if not ai_model.image_completion:
            raise HTTPException(status_code=400, detail=f"Model {data.model_id} does not support image completion")

        # Create client with usage tracking
        client = AiServiceClient(ai_model=ai_model, user_id=user_ctx.user_id)

        # Check tier access before streaming to ensure proper error handling
        # (exceptions in streaming generators don't propagate properly)
        await client._check_tier_access()

        # Decode base64 image data if provided
        image_data_bytes = None
        if data.image_data:
            try:
                image_data_bytes = base64.b64decode(data.image_data)
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Invalid base64 image data: {str(e)}")

        if data.stream:
            first, rest = await prime_stream(client.get_completion_with_image_streaming(
                text=data.prompt,
                image_url=data.image_url,
                image_data=image_data_bytes,
                image_media_type=data.image_media_type,
                image_detail=data.image_detail,
                reasoning=data.reasoning
            ))
            return StreamingResponse(relay_stream(first, rest, "Image completion"), media_type="text/plain")
        else:
            content = await client.get_completion_with_image(
                text=data.prompt,
                image_url=data.image_url,
                image_data=image_data_bytes,
                image_media_type=data.image_media_type,
                image_detail=data.image_detail
            )
            return CompletionResponse(content=content, model_id=data.model_id)

    except TierAccessDenied as e:
        raise HTTPException(status_code=403, detail=e.message)
    except UsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise provider_error("Image completion", e)


# ------------------------------
# EMBEDDING ENDPOINTS
# ------------------------------

@router.post("/embeddings", response_model=EmbeddingResponse, tags=["ai"])
@limiter.limit(AI_RATE_LIMIT, key_func=get_user_identifier)
async def create_embeddings(
    request: Request,
    data: EmbeddingRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Generate embeddings for text.

    Requires a model with `embedding=True`.
    """
    try:
        # Get current user context
        user_ctx = current_user_context.get()

        # Get AI model
        ai_model = await AiModel.find_one(AiModel.model_identifier == data.model_id)
        if not ai_model:
            raise HTTPException(status_code=404, detail=f"Model {data.model_id} not found")

        if not ai_model.embedding:
            raise HTTPException(status_code=400, detail=f"Model {data.model_id} does not support embeddings")

        # Create client with usage tracking
        client = AiServiceClient(ai_model=ai_model, user_id=user_ctx.user_id)
        embeddings = await client.get_embedding(data.text)

        return EmbeddingResponse(embeddings=embeddings, model_id=data.model_id)

    except TierAccessDenied as e:
        raise HTTPException(status_code=403, detail=e.message)
    except UsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise provider_error("Embedding generation", e)


# ------------------------------
# IMAGE GENERATION ENDPOINTS
# ------------------------------

@router.post("/images/generate", response_model=ImageGenerationResponse, tags=["ai"])
@limiter.limit(AI_RATE_LIMIT, key_func=get_user_identifier)
async def generate_images(
    request: Request,
    data: ImageGenerationRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Generate images from text prompt.

    Requires a model with `image_generation=True`.
    Optionally accepts a reference image for image-to-image generation (if model supports vision).
    """
    try:
        # Get current user context
        user_ctx = current_user_context.get()

        # Get AI model
        ai_model = await AiModel.find_one(AiModel.model_identifier == data.model_id)
        if not ai_model:
            raise HTTPException(status_code=404, detail=f"Model {data.model_id} not found")

        if not ai_model.image_generation:
            raise HTTPException(status_code=400, detail=f"Model {data.model_id} does not support image generation")

        # Check if model supports image input when image_data is provided
        if data.image_data:
            if not ai_model.image_completion:
                raise HTTPException(
                    status_code=400,
                    detail=f"Model {data.model_id} does not support image input for generation"
                )

        # Decode base64 image data if provided
        image_data_bytes = None
        if data.image_data:
            try:
                image_data_bytes = base64.b64decode(data.image_data)
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Invalid base64 image data: {str(e)}")

        # Create client with usage tracking
        client = AiServiceClient(ai_model=ai_model, user_id=user_ctx.user_id)
        images = await client.generate_image(
            prompt=data.prompt,
            size=data.size,
            quality=data.quality,
            n=data.n,
            response_format=data.response_format,
            image_data=image_data_bytes
        )

        # Convert bytes to base64 if needed
        if data.response_format == "b64_json":
            images = [base64.b64encode(img).decode('utf-8') if isinstance(img, bytes) else img for img in images]

        return ImageGenerationResponse(
            images=images,
            model_id=data.model_id,
            format=data.response_format
        )

    except TierAccessDenied as e:
        raise HTTPException(status_code=403, detail=e.message)
    except UsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise provider_error("Image generation", e)


# ------------------------------
# MCP ENDPOINTS
# ------------------------------

@router.post("/mcp/completion", response_model=CompletionResponse, tags=["ai", "mcp"])
@limiter.limit(AI_RATE_LIMIT, key_func=get_user_identifier)
async def create_mcp_completion(
    request: Request,
    data: McpCompletionRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Generate completion with MCP tool support.

    The AI can use tools from the specified MCP server to help answer queries.
    """
    try:
        validate_mcp_server_url(data.mcp_server_url)
        # Get AI model
        ai_model = await AiModel.find_one(AiModel.model_identifier == data.model_id)
        if not ai_model:
            raise HTTPException(status_code=404, detail=f"Model {data.model_id} not found")

        if not ai_model.completion:
            raise HTTPException(status_code=400, detail=f"Model {data.model_id} does not support completion")

        # Create client with MCP
        client = AiServiceClient(
            ai_model=ai_model,
            mcp_server_url=data.mcp_server_url,
            mcp_api_key=data.mcp_api_key
        )

        try:
            # Initialize MCP tools
            await client.initialize_mcp_tools()

            # Get completion with tools
            content = await client.get_completion_with_mcp_tools(
                messages=data.prompt,
                auto_execute_tools=data.auto_execute_tools,
                max_iterations=data.max_iterations
            )

            return CompletionResponse(content=content, model_id=data.model_id)

        finally:
            await client.close()

    except McpServerAccessError:
        raise HTTPException(status_code=400, detail="MCP server is not approved")
    except TierAccessDenied as e:
        raise HTTPException(status_code=403, detail=e.message)
    except UsageLimitExceeded as e:
        raise HTTPException(status_code=429, detail=e.message)
    except HTTPException:
        raise
    except Exception as e:
        raise provider_error("MCP completion", e)


@router.post("/mcp/tools", response_model=McpToolsResponse, tags=["ai", "mcp"])
async def list_mcp_tools(
    request: McpResourceRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    List available tools from an MCP server.
    """
    try:
        validate_mcp_server_url(request.mcp_server_url)
        from instacrud.ai.mcp_client import McpClient

        async with McpClient(request.mcp_server_url, request.mcp_api_key) as mcp_client:
            tools = await mcp_client.list_tools()

            return McpToolsResponse(
                tools=[
                    McpToolInfo(
                        name=tool.name,
                        description=tool.description,
                        input_schema=tool.input_schema
                    )
                    for tool in tools
                ]
            )

    except McpServerAccessError:
        raise HTTPException(status_code=400, detail="MCP server is not approved")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list MCP tools: {str(e)}")


@router.post("/mcp/resources", response_model=McpResourcesResponse, tags=["ai", "mcp"])
async def list_mcp_resources(
    request: McpResourceRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    List available resources from an MCP server.
    """
    try:
        validate_mcp_server_url(request.mcp_server_url)
        from instacrud.ai.mcp_client import McpClient

        async with McpClient(request.mcp_server_url, request.mcp_api_key) as mcp_client:
            resources = await mcp_client.list_resources()

            return McpResourcesResponse(
                resources=[
                    McpResourceInfo(
                        uri=resource.uri,
                        name=resource.name,
                        description=resource.description,
                        mime_type=resource.mime_type
                    )
                    for resource in resources
                ]
            )

    except McpServerAccessError:
        raise HTTPException(status_code=400, detail="MCP server is not approved")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list MCP resources: {str(e)}")


@router.post("/mcp/resources/read", response_model=McpResourceContentResponse, tags=["ai", "mcp"])
async def read_mcp_resource(
    request: McpResourceRequest,
    _: Annotated[None, Depends(role_required(Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Read a resource from an MCP server.
    """
    if not request.uri:
        raise HTTPException(status_code=400, detail="Resource URI is required")

    try:
        validate_mcp_server_url(request.mcp_server_url)
        from instacrud.ai.mcp_client import McpClient

        async with McpClient(request.mcp_server_url, request.mcp_api_key) as mcp_client:
            content = await mcp_client.read_resource(request.uri)

            return McpResourceContentResponse(uri=request.uri, content=content)

    except McpServerAccessError:
        raise HTTPException(status_code=400, detail="MCP server is not approved")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read MCP resource: {str(e)}")


# ------------------------------
# USAGE TRACKING ENDPOINTS
# ------------------------------

@router.get("/usage/stats", tags=["ai", "usage"])
async def get_usage_stats(
    _: Annotated[None, Depends(role_required(Role.RO_USER, Role.USER, Role.ORG_ADMIN, Role.ADMIN))]
):
    """
    Get current usage statistics for the authenticated user.

    Returns usage for all AI service types (completions, embeddings, images, medias)
    along with tier limits and reset time.
    """
    try:
        from instacrud.ai.usage_tracker import UsageTracker

        # Get current user context
        user_ctx = current_user_context.get()

        # Get usage stats
        stats = await UsageTracker.get_usage_stats(user_ctx.user_id)

        return stats

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get usage stats: {str(e)}")


@router.get("/usage/stats/{organization_id}", tags=["ai", "usage"])
async def get_organization_usage_stats(
    organization_id: str,
    _: Annotated[None, Depends(role_required(Role.ADMIN, Role.ORG_ADMIN))]
):
    """
    Get usage statistics for an organization.

    ADMIN can query any organization by ID.
    ORG_ADMIN gets their own organization's stats (organization_id parameter is ignored).
    """
    try:
        from instacrud.ai.usage_tracker import UsageTracker
        from beanie import PydanticObjectId

        user_ctx = current_user_context.get()

        # ORG_ADMIN can only see their own organization
        if user_ctx.role == Role.ORG_ADMIN:
            org_id = PydanticObjectId(user_ctx.organization_id)
        else:
            org_id = PydanticObjectId(organization_id)

        stats = await UsageTracker.get_organization_usage_stats(org_id)

        if stats is None:
            raise HTTPException(status_code=404, detail="Organization not found")

        return stats

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get usage stats: {str(e)}")


@router.post("/usage/stats/bulk", tags=["ai", "usage"])
async def get_bulk_organization_usage_stats(
    organization_ids: List[str],
    _: Annotated[None, Depends(role_required(Role.ADMIN))]
) -> dict[str, float]:
    """
    Get usage values for multiple organizations (admin only).
    Returns a map of organization_id -> usage (number, 0 if none).
    """
    from instacrud.model.system_model import Usage, Organization
    from beanie import PydanticObjectId

    # If empty list, use aggregation to get usage for all orgs in one query
    if not organization_ids:
        pipeline = [
            {"$lookup": {
                "from": "usage",
                "localField": "_id",
                "foreignField": "organization_id",
                "as": "usage_doc"
            }},
            {"$project": {
                "_id": 1,
                "usage": {"$ifNull": [{"$arrayElemAt": ["$usage_doc.usage", 0]}, 0]}
            }}
        ]
        results = await Organization.aggregate(pipeline).to_list()
        return {str(r["_id"]): r["usage"] for r in results}

    # Specific org IDs requested
    org_ids = [PydanticObjectId(oid) for oid in organization_ids]
    usages = await Usage.find({"organization_id": {"$in": org_ids}}).to_list()
    usage_map = {str(u.organization_id): u.usage for u in usages}
    return {oid: usage_map.get(oid, 0) for oid in organization_ids}
