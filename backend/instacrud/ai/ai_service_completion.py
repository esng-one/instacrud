from typing import Union, List, AsyncIterator, Dict, Any, Optional
from langchain_openai import ChatOpenAI
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, AIMessage
from instacrud.model.system_model import AiModel, AiServiceProvider
from instacrud.config import settings
from openai import AsyncOpenAI

# Output cap sent to OpenAI-compatible third-party providers. The catalogue's max_tokens is the
# model's window, and several DeepInfra-proxied models reject an output cap above their own limit
# (Qwen3-Max 32768, Seed 2.0 Pro 131072) with a 400. 32k of output is ample for chat.
PROXIED_OUTPUT_TOKEN_CAP = 32768


def output_token_cap(ai_model: AiModel, default: int = 16000) -> int:
    """The output-token cap to send for this model, clamped for proxied providers."""
    cap = ai_model.max_tokens or default
    if ai_model.service in (AiServiceProvider.DEEP_INFRA, AiServiceProvider.OLLAMA):
        cap = min(cap, PROXIED_OUTPUT_TOKEN_CAP)
    return cap


class CompletionMixin:
    """Mixin providing completion-related methods for AiServiceClient."""

    ai_model: AiModel
    model: Any
    user_id: Any
    track_usage: bool

    @staticmethod
    def _content_to_text(content: Any) -> str:
        """Flatten LangChain message content to plain text.

        Claude 5.x streams interleaved reasoning as structured content blocks
        (a list of dicts) with the visible answer in the 'text' blocks. Keep the
        text, drop 'thinking'/'reasoning' blocks, and pass plain strings through.
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    if block.get("type") in ("thinking", "reasoning", "signature_delta", "redacted_thinking"):
                        continue
                    text = block.get("text")
                    if text:
                        parts.append(text)
            return "".join(parts)
        return "" if content is None else str(content)

    async def _check_tier_access(self) -> None:
        """To be implemented by the main class."""
        raise NotImplementedError

    async def _track_completion_usage(self, response: Any) -> None:
        """To be implemented by the main class."""
        raise NotImplementedError

    def _convert_to_anthropic_format(self, content: Any) -> Any:
        """To be implemented by the main class."""
        raise NotImplementedError

    async def get_completion(self, messages: Union[str, List[BaseMessage]]) -> str:
        await self._check_tier_access()

        if isinstance(messages, str):
            messages = [HumanMessage(content=messages)]

        response = await self.model.ainvoke(messages)

        if self.track_usage and self.user_id:
            await self._track_completion_usage(response)

        return self._content_to_text(response.content)

    async def get_completion_streaming(
        self, messages: Union[str, List[BaseMessage]], reasoning: bool = False
    ) -> AsyncIterator[str]:
        await self._check_tier_access()

        if isinstance(messages, str):
            messages = [HumanMessage(content=messages)]

        if reasoning and self.ai_model.reasoning:
            async for chunk in self._stream_with_reasoning(messages):
                yield chunk
            return

        async for chunk in self.model.astream(messages):
            text = self._content_to_text(getattr(chunk, 'content', None))
            if text:
                yield text

    async def _stream_with_reasoning(self, messages: List[BaseMessage]) -> AsyncIterator[str]:
        """Stream completion with reasoning/chain-of-thought support."""
        if self.ai_model.service == AiServiceProvider.CLAUDE:
            async for chunk in self._stream_with_claude_thinking(messages):
                yield chunk

        elif self.ai_model.service in [
            AiServiceProvider.OPEN_AI,
            AiServiceProvider.DEEP_INFRA,
            AiServiceProvider.OLLAMA
        ]:
            client, max_tokens_key = self._get_openai_client_for_reasoning()
            openai_messages = self._convert_messages_to_openai_format(messages)

            stream_kwargs = {
                "model": self.ai_model.model_identifier,
                "stream": True,
                max_tokens_key: output_token_cap(self.ai_model),
            }

            async for chunk in self._stream_and_parse_thinking_tags(openai_messages, stream_kwargs, client):
                yield chunk
        else:
            async for chunk in self.model.astream(messages):
                if hasattr(chunk, 'content') and chunk.content:
                    yield chunk.content

    def _get_openai_client_for_reasoning(self) -> tuple[AsyncOpenAI, str]:
        """Get the appropriate OpenAI client and max_tokens key for reasoning."""
        if self.ai_model.service == AiServiceProvider.OPEN_AI:
            client = AsyncOpenAI()
            # Reasoning models (GPT-5/GPT-6 series, o-series) reject max_tokens;
            # every current OpenAI chat model accepts max_completion_tokens.
            max_tokens_key = "max_completion_tokens"

        elif self.ai_model.service == AiServiceProvider.DEEP_INFRA:
            api_key = getattr(settings, "DEEP_INFRA_KEY", None)
            client = AsyncOpenAI(api_key=api_key, base_url="https://api.deepinfra.com/v1/openai")
            max_tokens_key = "max_tokens"

        elif self.ai_model.service == AiServiceProvider.OLLAMA:
            base_url = getattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434/v1")
            client = AsyncOpenAI(api_key="ollama", base_url=base_url)
            max_tokens_key = "max_tokens"
        else:
            raise ValueError(f"Unsupported service for reasoning: {self.ai_model.service}")

        return client, max_tokens_key

    def _convert_messages_to_openai_format(self, messages: List[BaseMessage]) -> List[Dict[str, Any]]:
        """Convert LangChain messages to OpenAI format."""
        openai_messages = []
        for msg in messages:
            role = "user"
            if isinstance(msg, AIMessage):
                role = "assistant"
            elif isinstance(msg, SystemMessage):
                role = "system"
            openai_messages.append({"role": role, "content": msg.content})
        return openai_messages

    async def _stream_with_claude_thinking(self, messages: List[BaseMessage]) -> AsyncIterator[str]:
        """Handles streaming with native Claude thinking feature."""
        from anthropic import AsyncAnthropic, BadRequestError
        client = AsyncAnthropic()

        anthropic_messages = []
        system_content = None
        for msg in messages:
            if isinstance(msg, HumanMessage):
                content = self._convert_to_anthropic_format(msg.content)
                anthropic_messages.append({"role": "user", "content": content})
            elif isinstance(msg, AIMessage):
                anthropic_messages.append({"role": "assistant", "content": msg.content})
            elif isinstance(msg, SystemMessage):
                system_content = msg.content

        # Claude Opus 4.5 max_tokens limit is 64000
        # budget_tokens must be < max_tokens
        # Higher thinking budget enables deeper multi-step reasoning
        # 10k is minimal (single step), 32k+ enables iterative thinking
        MODEL_MAX_TOKENS = 64000
        thinking_budget = min(
            32000,  # good balance for iterative thinking
            max(10000, (self.ai_model.max_tokens or 16000))
        )
        # Ensure max_tokens > budget_tokens but doesn't exceed model limit
        max_tokens = min(MODEL_MAX_TOKENS, thinking_budget + 16000)

        base_kwargs = {
            "model": self.ai_model.model_identifier,
            "max_tokens": max_tokens,
            "messages": anthropic_messages,
        }
        if system_content:
            base_kwargs["system"] = system_content

        # Newer Claude models (5.x, Opus 4.6+) use adaptive thinking + an effort
        # setting; older ones (e.g. Haiku 4.5) use the enabled+budget form. Try
        # adaptive first and fall back to enabled on the "not supported" 400.
        # On Claude 5.x the thinking text is omitted unless display is "summarized".
        configs = [
            {**base_kwargs, "thinking": {"type": "adaptive", "display": "summarized"},
             "output_config": {"effort": "high"}},
            {**base_kwargs, "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}},
            {**base_kwargs, "thinking": {"type": "enabled", "budget_tokens": thinking_budget}},
        ]
        for i, stream_kwargs in enumerate(configs):
            yielded = False
            try:
                async with client.messages.stream(**stream_kwargs) as stream:
                    # A reasoning section is opened only once a thinking block has text,
                    # so a block the model leaves empty never shows up as an empty section.
                    in_thinking = False
                    opened = False
                    async for event in stream:
                        if event.type == 'content_block_start' and event.content_block.type == 'thinking':
                            in_thinking = True
                        elif event.type == 'content_block_delta' and hasattr(event.delta, 'thinking'):
                            if event.delta.thinking:
                                if not opened:
                                    yield "[REASONING]"; opened = True
                                yield event.delta.thinking; yielded = True
                        elif event.type == 'content_block_delta' and hasattr(event.delta, 'text'):
                            yield event.delta.text; yielded = True
                        elif event.type == 'content_block_stop' and in_thinking:
                            if opened:
                                yield "[/REASONING]"
                            in_thinking = False; opened = False
                return
            except BadRequestError:
                if not yielded and i < len(configs) - 1:
                    continue
                raise

    async def _stream_and_parse_thinking_tags(
        self,
        messages: List[Dict[str, Any]],
        stream_kwargs: Dict[str, Any],
        client: AsyncOpenAI
    ) -> AsyncIterator[str]:
        """Injects a thinking prompt, streams the response, and parses <think> tags."""
        is_text_only = all(isinstance(msg.get("content"), str) for msg in messages)

        if is_text_only:
            thinking_prompt = (
                "When responding, first think step-by-step inside <think></think> tags. "
                "Analyze the user's request, outline your plan, and then generate the final response outside the tags."
            )
            has_system_message = any(msg.get("role") == "system" for msg in messages)
            if has_system_message:
                for msg in messages:
                    if msg.get("role") == "system":
                        msg["content"] = thinking_prompt + "\n\n" + msg.get("content", "")
                        break
            else:
                messages.insert(0, {"role": "system", "content": thinking_prompt})

        stream_kwargs["messages"] = messages
        stream = await client.chat.completions.create(**stream_kwargs)

        buffer = ""
        in_think_tag = False
        think_tag = "<think>"
        end_think_tag = "</think>"

        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                buffer += chunk.choices[0].delta.content

                while True:
                    if not in_think_tag:
                        start_index = buffer.find(think_tag)
                        if start_index != -1:
                            yield buffer[:start_index]
                            buffer = buffer[start_index + len(think_tag):]
                            yield "[REASONING]"
                            in_think_tag = True
                            continue
                        else:
                            if len(buffer) >= len(think_tag):
                                yield_up_to = len(buffer) - (len(think_tag) - 1)
                                yield buffer[:yield_up_to]
                                buffer = buffer[yield_up_to:]
                            break
                    else:
                        end_index = buffer.find(end_think_tag)
                        if end_index != -1:
                            yield buffer[:end_index]
                            buffer = buffer[end_index + len(end_think_tag):]
                            yield "[/REASONING]"
                            in_think_tag = False
                            continue
                        else:
                            if len(buffer) >= len(end_think_tag):
                                yield_up_to = len(buffer) - (len(end_think_tag) - 1)
                                yield buffer[:yield_up_to]
                                buffer = buffer[yield_up_to:]
                            break

        if buffer:
            if in_think_tag:
                yield buffer
                yield "[/REASONING]"
            else:
                yield buffer
