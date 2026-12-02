"""Phoenix(OpenInference) LangChain 계측이 실제로 span 을 남기는지.

배포 때 openinference-semantic-conventions 고정 버전(0.1.12)이 계측 패키지보다 오래돼
계측이 경고만 남기고 꺼진 적이 있다(응답은 정상이라 로그를 보기 전엔 모름). 메모리 exporter 로 확인한다.
"""

from __future__ import annotations

import pathlib


def test_langchain_instrumentation_emits_llm_span_with_tokens():
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langsmith.run_trees import RunTree
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    RunTree.model_rebuild(_types_namespace={"Path": pathlib.Path})  # observability.py 와 같은 처리
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    inst = LangChainInstrumentor()
    inst.instrument(tracer_provider=provider)
    try:
        model = GenericFakeChatModel(messages=iter([AIMessage(
            content="hi", usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5})]))
        model.with_config(run_name="llm.openai").invoke("hello")
    finally:
        inst.uninstrument()
    spans = {s.name: dict(s.attributes) for s in exporter.get_finished_spans()}
    attrs = spans["llm.openai"]
    assert attrs["openinference.span.kind"] == "LLM"
    assert attrs["llm.token_count.prompt"] == 3 and attrs["llm.token_count.completion"] == 2
