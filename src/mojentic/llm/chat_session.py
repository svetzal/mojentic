from collections.abc import Generator, Iterable, Iterator
from contextlib import ExitStack

from mojentic.llm.completion_config import CompletionConfig
from mojentic.llm.gateways.models import LLMGatewayResponse, LLMMessage, MessageRole
from mojentic.llm.gateways.tokenizer_gateway import TokenizerGateway
from mojentic.llm.llm_broker import LLMBroker
from mojentic.llm.stream_timing import ClientTiming
from mojentic.llm.tools.llm_tool import LLMTool


class SizedLLMMessage(LLMMessage):
    token_length: int


class ChatSession:
    """
    This class is responsible for managing the state of a conversation with the LLM.
    """

    messages: list[SizedLLMMessage]

    def __init__(
        self,
        llm: LLMBroker,
        system_prompt: str = "You are a helpful assistant.",
        tools: list[LLMTool] | None = None,
        max_context: int = 32768,
        tokenizer_gateway: TokenizerGateway = None,
        config: CompletionConfig | None = None,
        temperature: float | None = None,
    ):
        """
        Create an instance of the ChatSession.

        Parameters
        ----------
        llm : LLMBroker
            The broker to use for generating responses.
        system_prompt : str, optional
            The prompt to use for the system messages. Defaults to "You are a helpful assistant."
        tools : List[LLMTool], optional
            The tools you want to make available to the LLM. Defaults to None.
        max_context : int, optional
            The maximum number of tokens to keep in the context. Defaults to 32768.
        tokenizer_gateway : TokenizerGateway, optional
            The gateway to use for tokenization. If None, `mxbai-embed-large` is used on a local Ollama server.
        config : Optional[CompletionConfig], optional
            Configuration object for LLM completion. If None, one is created from temperature.
            With ``retain_reasoning``, the session also keeps the native items of each
            reply, so that the OpenAI Responses API gets its reasoning back.
            max_context is only a local trimming budget.
        temperature : float, optional
            The temperature to use for the response. Unspecified by default. Deprecated: use config.
        """

        self.llm = llm
        self.system_prompt = system_prompt
        self.tools = tools
        self.max_context = max_context

        # Use config if provided, otherwise build from individual kwargs
        if config is not None:
            self.config = config
        else:
            self.config = CompletionConfig(temperature=temperature)

        if tokenizer_gateway is None:
            self.tokenizer_gateway = TokenizerGateway()
        else:
            self.tokenizer_gateway = tokenizer_gateway

        self.messages: list[SizedLLMMessage] = []
        self.insert_message(
            LLMMessage(role=MessageRole.System, content=self.system_prompt)
        )

    def send(self, query):
        """
        Send a query to the LLM and return the response. Also records the query and response in the ongoing chat
        session.

        Parameters
        ----------
        query : str
            The query to send to the LLM.

        Returns
        -------
        str
            The response from the LLM.
        """
        self.insert_message(LLMMessage(role=MessageRole.User, content=query))
        arguments = {"tools": self.tools, "config": self.config}
        final = None
        try:
            if self.config.retain_reasoning:
                final = self.llm.generate_turn(self.messages, **arguments)
                response = final.content
            else:
                response = self.llm.generate(self.messages, **arguments)
        finally:
            self._adopt_new_messages()
        self._insert_reply(response, final)
        return response

    @property
    def last_stream_metrics(self) -> ClientTiming | None:
        """Timing evidence for the latest completion in this session's broker."""
        return self.llm.last_stream_metrics

    def send_stream(self, query) -> Iterator[str]:
        """
        Send a query to the LLM and yield response chunks as they arrive. Records the query and
        the full assembled response in the ongoing chat session after the stream is consumed.

        Parameters
        ----------
        query : str
            The query to send to the LLM.

        Yields
        ------
        str
            Content chunks from the LLM response as they arrive.
        """
        self.insert_message(LLMMessage(role=MessageRole.User, content=query))
        accumulated = []
        stream = self.llm.generate_stream(
            self.messages, tools=self.tools, config=self.config
        )
        with ExitStack() as resources:
            resources.callback(self._adopt_new_messages)
            close = getattr(stream, "close", None)
            if close is not None:
                resources.callback(close)
            final = yield from _collected(stream, accumulated)
        self._insert_reply("".join(accumulated), final)

    def insert_message(self, message: LLMMessage):
        """
        Add a message onto the end of the chat session. If the total token count exceeds the max context, the oldest
        messages are removed. A tool result is removed together with its call.

        Parameters
        ----------
        message : LLMMessage
            The message to add to the chat session.
        """
        self.messages.append(self._build_sized_message(message))
        total_length = sum([msg.token_length for msg in self.messages])
        while total_length > self.max_context or self._starts_with_tool_result():
            total_length -= self.messages.pop(1).token_length

    def _starts_with_tool_result(self) -> bool:
        return len(self.messages) > 1 and self.messages[1].role == MessageRole.Tool

    def _insert_reply(
        self, content: str | None, final: LLMGatewayResponse | None
    ) -> None:
        """Record the reply, with its native items when reasoning is retained.

        Calls that no tool answered are not kept, because the API rejects a call
        without its result.
        """
        keeps_items = (
            self.config.retain_reasoning and final is not None and not final.tool_calls
        )
        self.insert_message(
            LLMMessage(
                role=MessageRole.Assistant,
                content=content,
                native_items=final.native_items if keeps_items else None,
            )
        )

    def _build_sized_message(self, message):
        if message.content is None:
            return SizedLLMMessage(**message.model_dump(), token_length=0)
        else:
            new_message_length = len(self.tokenizer_gateway.encode(message.content))
            new_message = SizedLLMMessage(
                **message.model_dump(), token_length=new_message_length
            )
            return new_message

    def _adopt_new_messages(self) -> None:
        """Size the messages that the tool loop added, and keep or drop their native items."""
        for i, message in enumerate(self.messages):
            if not isinstance(message, SizedLLMMessage):
                if not self.config.retain_reasoning:
                    message = message.model_copy(update={"native_items": None})
                self.messages[i] = self._build_sized_message(message)


def _collected(
    stream: Iterable[str], accumulated: list[str]
) -> Generator[str, None, LLMGatewayResponse | None]:
    """Pass each chunk on, and return the response that a broker stream ends with."""
    chunks = iter(stream)
    while True:
        try:
            chunk = next(chunks)
        except StopIteration as finished:
            return finished.value
        accumulated.append(chunk)
        yield chunk
