"""Provider-neutral durable function-calling workflow for scoped evidence."""

import base64
import hashlib
import json

from .db import atomic_json
from .evidence import TOOL_RULES
from .models import response_schema
from .provider import ProviderError, wire_schema


def expanded_schema(schema):
    definitions = schema.get("$defs", {})

    def expand(node):
        if isinstance(node, list):
            return [expand(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return expand(definitions[node["$ref"].split("/")[-1]])
        result = {}
        for key, value in node.items():
            if key in ("properties", "patternProperties"):
                # Property names are data, even when they match schema keywords.
                result[key] = {name: expand(item) for name, item in value.items()}
            elif key not in ("$defs", "title", "default"):
                result[key] = expand(value)
        return result

    return wire_schema(expand(schema))


def run_agent(provider, review, key, system, payload, schema, evidence, validator):
    native = getattr(provider, "run_tool_agent", None)
    if native is not None:
        return native(
            review,
            key,
            system + "\n" + TOOL_RULES,
            payload,
            schema,
            evidence,
            validator,
        )
    backend = review["settings"]["backend"]
    signature = hashlib.sha256(
        json.dumps(
            {
                "system": system,
                "payload": payload,
                "schema": response_schema(schema),
                "model": review["model"],
                "reasoning": review["settings"]["reasoning"],
                "documents": sorted(evidence.documents),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    folder = (
        provider.store.folder(review["id"])
        / "agents"
        / hashlib.sha256(key.encode()).hexdigest()
    )
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "state.json"
    if path.exists():
        state = json.loads(path.read_text())
        if state["signature"] != signature or state["backend"] != backend:
            raise ProviderError(
                "Saved tool conversation differs from this engine/input configuration. Start a new review."
            )
        evidence.run_id = state["run_id"]
        evidence.calls = state["tool_calls"]
        evidence.replay()
    else:
        initial = json.dumps(payload, ensure_ascii=False)
        history = (
            [{"role": "user", "content": initial}]
            if backend == "openrouter"
            else [{"role": "user", "parts": [{"text": initial}]}]
        )
        state = {
            "signature": signature,
            "backend": backend,
            "run_id": evidence.run_id,
            "turn": 0,
            "tool_calls": 0,
            "history": history,
        }
        atomic_json(path, state)
    if "result" in state:
        result = schema.model_validate(state["result"])
        validator(result)
        return result
    declarations = [
        {
            "name": d["name"],
            "description": d["description"],
            "parameters": expanded_schema(d["inputSchema"]),
        }
        for d in evidence.declarations()
    ]
    declarations.append(
        {
            "name": "finish",
            "description": "Submit the complete structured review result when evidence gathering is finished.",
            "parameters": expanded_schema(response_schema(schema)),
        }
    )
    while state["turn"] <= evidence.budget + 1:
        provider.check_budget(review)
        finish_only = evidence.calls >= evidence.budget
        active = [d for d in declarations if not finish_only or d["name"] == "finish"]
        if backend == "openrouter":
            request = {
                "model": review["model"],
                "stream": False,
                "max_tokens": review["settings"]["max_output"],
                "reasoning": {"effort": review["settings"]["reasoning"]},
                "messages": [{"role": "system", "content": system + "\n" + TOOL_RULES}]
                + state["history"],
                "tools": [{"type": "function", "function": d} for d in active],
                "tool_choice": "required",
                "provider": {"require_parameters": True, "data_collection": "deny"},
                "usage": {"include": True},
            }
        else:
            from .gemini_config import thinking_config

            request = {
                "contents": state["history"],
                "config": {
                    "system_instruction": system + "\n" + TOOL_RULES,
                    "max_output_tokens": review["settings"]["max_output"],
                    "thinking_config": thinking_config(
                        review["model"],
                        review["settings"]["reasoning"],
                        review["settings"]["max_output"],
                    ),
                    "tools": [
                        {
                            "function_declarations": [
                                {
                                    "name": d["name"],
                                    "description": d["description"],
                                    "parameters_json_schema": d["parameters"],
                                }
                                for d in active
                            ]
                        }
                    ],
                    "tool_config": {"function_calling_config": {"mode": "ANY"}},
                },
            }

        def calls_from(reply):
            if backend == "openrouter":
                choice = reply["choices"][0]
                if choice.get("finish_reason") not in ("stop", "tool_calls"):
                    raise ValueError(
                        "Incomplete tool response: " + str(choice.get("finish_reason"))
                    )
                calls = choice["message"].get("tool_calls") or []
                return [
                    {
                        "id": c["id"],
                        "name": c["function"]["name"],
                        "arguments": json.loads(c["function"]["arguments"]),
                    }
                    for c in calls
                ]
            return [
                {
                    "id": p["function_call"].get("id"),
                    "name": p["function_call"]["name"],
                    "arguments": p["function_call"].get("args", {}),
                }
                for p in reply["content"].get("parts", [])
                if p.get("function_call")
            ]

        def validate_turn(reply):
            calls = calls_from(reply)
            if not calls:
                raise ValueError(
                    "Expected an evidence tool or finish call; no result was accepted."
                )
            finishes = [c for c in calls if c["name"] == "finish"]
            if finishes:
                if len(calls) != 1:
                    raise ValueError("Finish must be a single standalone call.")
                evidence.replay()
                validator(schema.model_validate(finishes[0]["arguments"]))

        reply = provider.step(
            review, key + ":turn:" + str(state["turn"]), request, validate_turn
        )
        calls = calls_from(reply)
        if calls[0]["name"] == "finish":
            result = schema.model_validate(calls[0]["arguments"])
            validator(result)
            state["result"] = result.model_dump()
            state.pop("history", None)
            atomic_json(path, state)
            return result
        # Keep complete assistant parts, including opaque reasoning signatures.
        state["history"].append(
            reply["choices"][0]["message"]
            if backend == "openrouter"
            else reply["content"]
        )
        responses, images = [], []
        for call in calls:
            try:
                result, image = evidence.query(call["name"], call["arguments"])
            except (ValueError, KeyError, TypeError) as exc:
                result, image = (
                    {
                        "error": str(exc),
                        "instruction": "Use only declared tools and valid source identifiers; finish with unknown checks if evidence is unavailable.",
                    },
                    None,
                )
            state["tool_calls"] = evidence.calls
            if backend == "openrouter":
                responses.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
                if image is not None:
                    images.append({"type": "text", "text": json.dumps(result)})
                    images.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(image).decode()
                            },
                        }
                    )
            else:
                part = {"name": call["name"], "response": result}
                if call["id"]:
                    part["id"] = call["id"]
                if image is not None:
                    part["parts"] = [
                        {
                            "inline_data": {
                                "mime_type": "image/png",
                                "data": base64.b64encode(image).decode(),
                            }
                        }
                    ]
                responses.append({"function_response": part})
        if backend == "openrouter":
            state["history"].extend(responses)
            if images:
                state["history"].append({"role": "user", "content": images})
        else:
            state["history"].append({"role": "user", "parts": responses})
        state["turn"] += 1
        atomic_json(path, state)
    raise ProviderError(
        "Tool conversation turn limit reached; completed evidence and paid turns are preserved."
    )
