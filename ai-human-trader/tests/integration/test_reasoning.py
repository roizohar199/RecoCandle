import json
from dataclasses import replace

import httpx
from openai import AsyncOpenAI

from aht.reasoning import OpenAIReasoner


async def test_openai_sdk_sends_images_and_a_strict_schema(settings, proposal):
    reasoner = OpenAIReasoner(replace(settings, openai_key="test-local-transport"))
    await reasoner.close()

    def respond(request):
        payload = json.loads(request.content)
        assert payload["store"] is False
        assert payload["text"]["format"]["strict"] is True
        assert payload["text"]["format"]["schema"]["additionalProperties"] is False
        assert payload["input"][0]["content"][1]["image_url"].startswith("data:image/png;base64,")
        return httpx.Response(200, json={
            "id": "resp_test", "object": "response", "created_at": 0,
            "model": settings.model, "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [],
            "output": [{"type": "message", "id": "msg_test", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "annotations": [],
                                     "text": proposal.model_dump_json()}]}],
            "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 100,
                      "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 200},
        })

    transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(transport=transport) as client:
        reasoner.client = AsyncOpenAI(api_key="test-local-transport", http_client=client)
        result = await reasoner.analyze({"instrument": "NQ"}, [b"test image"])
        assert result.proposal == proposal
        assert result.cost_usd == 0.0002
        await reasoner.close()
