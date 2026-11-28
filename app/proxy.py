"""Proxy logic and model routing for Model Maestro"""

from typing import Dict, Any, Optional, List, Tuple, AsyncGenerator
import httpx

# orjson is optional — provides ~8x faster JSON serialization.
# Falls back to standard json if not installed.
try:
    import orjson as _json_lib
    _json_loads = _json_lib.loads
    _json_decode_error = _json_lib.JSONDecodeError

    def _json_dumps(obj: Any, indent: bool = False) -> bytes:
        if indent:
            return _json_lib.dumps(obj, option=_json_lib.OPT_INDENT_2)
        return _json_lib.dumps(obj)
except ImportError:
    import json as _json_lib
    _json_loads = _json_lib.loads
    _json_decode_error = _json_lib.JSONDecodeError

    def _json_dumps(obj: Any, indent: bool = False) -> bytes:
        if indent:
            return _json_lib.dumps(obj, ensure_ascii=False, indent=2).encode('utf-8')
        return _json_lib.dumps(obj, ensure_ascii=False).encode('utf-8')

import asyncio
import json
import logging
import re
from contextvars import ContextVar
from urllib.parse import urlparse
import time
import uuid
import xml.etree.ElementTree as ET
from fastapi import HTTPException, Depends
from fastapi.responses import JSONResponse, StreamingResponse

from app.config import get_settings, model_mapper, model_group_manager, get_context_length_for_model
from app.user_manager import user_manager
from app.auth import get_current_user
from app.google_proxy import proxy_antigravity_request
from app.services import attempt_trail, live_events, request_trace
from app import auto_model, flow_routing, internal_calls, request_facts, response_cache, routing_trace
from app.node_credentials import CredentialUnavailable, resolve_node_secrets, routing_node_dict
from app.ollama_openai_bridge import (
    OpenAIStreamToOllama,
    is_bridged,
    is_embed_endpoint,
    ollama_chat_to_openai,
    ollama_embed_to_openai,
    openai_completion_to_ollama,
    openai_embed_to_ollama,
)
from app.upstream_urls import (
    base_url_from_request_url,
    compose_upstream_url as _compose_upstream_url,
    is_openai_compatible,
    norm_base_for_match,
    same_base,
)


def _node_provider_label(node_type: Optional[str]) -> str:
    """Short provider name for log lines."""
    return {"vllm": "vLLM", "openai": "OpenAI"}.get(node_type or "", "Ollama")

logger = logging.getLogger(__name__)

# May this request fall back to another member of its model group? Only when
# it was addressed to the GROUP name. A client that asks for a model by name
# asked for that model; because the model happens to be a group member it must
# not be silently answered by another (often far more expensive) one. Node
# retry — the same model on another node — is always allowed. Defaults to True
# so paths that never set it keep the group behaviour.
_group_fallback_ok_ctx: ContextVar[bool] = ContextVar("maestro_group_fallback_ok", default=True)

# Prefixes this gateway puts in front of an upstream error. When a node points
# at another gateway they stack up ("Ollama error: Ollama error: ...").
_NESTED_ERROR_PREFIXES = ("Ollama error: ", "Upstream error: ")


def _upstream_error_message(text: Any) -> str:
    """The readable message inside an upstream error body.

    - OpenAI / Anthropic: ``{"error": {"message": ...}}`` or ``{"error": "..."}``
    - Another gateway / FastAPI app: ``{"detail": "Ollama error: ..."}``. Left
      as raw JSON the message nested into itself
      (``Ollama error: {"detail":"Ollama error: ..."}``); inner prefixes are
      stripped too.
    """
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8", errors="replace")
    msg = "" if text is None else str(text)
    try:
        err_json = json.loads(msg)
    except (json.JSONDecodeError, TypeError, ValueError):
        err_json = None
    if isinstance(err_json, dict):
        err = err_json.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            msg = err["message"]
        elif isinstance(err, str):
            msg = err
        elif isinstance(err_json.get("detail"), str):
            msg = err_json["detail"]
    changed = True
    while changed:
        changed = False
        for prefix in _NESTED_ERROR_PREFIXES:
            if msg.startswith(prefix):
                msg, changed = msg[len(prefix):], True
    return msg


# max_tokens injected for OpenAI-compatible nodes when the client sends none
# (vLLM fails with "0 output tokens" on long inputs otherwise). Anthropic's
# OpenAI-compatible endpoint needs more: thinking is ON by default there and
# is NOT returned in the response, so a 4096 budget is spent on invisible
# thinking and the answer ends empty with finish_reason "length". 16000 leaves
# room for thinking plus the answer while staying under the ~21k threshold
# above which Anthropic rejects long non-streaming requests.
DEFAULT_MAX_TOKENS = 4096
ANTHROPIC_DEFAULT_MAX_TOKENS = 16000


def _default_max_tokens(base_url: Optional[str]) -> int:
    """The max_tokens to inject when the client sets no limit (depends on the node)."""
    host = (urlparse(base_url).hostname or "").lower() if base_url else ""
    if host == "anthropic.com" or host.endswith(".anthropic.com"):
        return ANTHROPIC_DEFAULT_MAX_TOKENS
    return DEFAULT_MAX_TOKENS


def with_cache_headers(result: Any) -> Any:
    """A plain answer that came from the response cache, as a response that says so.

    ``proxy_request`` returns a plain answer as a dict, which cannot carry
    headers. An endpoint that hands the answer straight to the client passes
    it through here; anything else comes back untouched.
    """
    headers = request_facts.get("cache_headers")
    if headers and isinstance(result, dict):
        return JSONResponse(content=result, headers=headers)
    return result


# Native endpoints whose requests are model traffic (every /v1 POST is).
_LIVE_NATIVE_ENDPOINTS = ("/api/chat", "/api/generate", "/api/embed", "/api/embeddings")


def _strip_internal_for_wire(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Copy of the request body without proxy-internal keys (the ``_`` prefix convention).

    Routing stashes its own state on the body (``_preferred_node_ids`` ...).
    None of it may be serialized into the request sent to a provider.
    """
    if not isinstance(data, dict):
        return data
    return {key: value for key, value in data.items() if not (isinstance(key, str) and key.startswith("_"))}


def _strip_node_specific_params(
    data: Optional[Dict[str, Any]], node_type: str, base_url: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Copy of the request body without parameters the destination node type rejects.

    Applied per attempt, on the body about to be sent: the body kept for
    failover stays complete, so a later attempt on a different node type is
    adapted from the original, not from an already-stripped copy.
    """
    if not isinstance(data, dict):
        return data

    data = data.copy()
    if node_type in ('openai', 'vllm'):
        # Ollama-only parameters.
        data.pop('keep_alive', None)
        # Adaptive thinking is an Anthropic Messages API concept; OpenAI-compatible
        # endpoints (Anthropic's own included) reject it.
        thinking = data.get('thinking')
        if isinstance(thinking, dict) and thinking.get('type') == 'adaptive':
            data.pop('thinking', None)
        if isinstance(data.get('options'), dict):
            # New dict: the copy above is shallow.
            data['options'] = {k: v for k, v in data['options'].items() if k not in ('num_ctx', 'num_gpu', 'num_thread')}
            if not data['options']:
                data.pop('options', None)

        # NVIDIA NIM endpoints are very strict about params (Kilo-Org/kilocode#9652).
        is_nvidia = base_url and ('nvidia.com' in base_url or 'integrate.api.nvidia.com' in base_url)
        if is_nvidia:
            nvidia_unsupported = ('tools', 'tool_choice', 'stream_options', 'presence_penalty',
                                  'frequency_penalty', 'logit_bias', 'logprobs', 'top_logprobs',
                                  'response_format', 'parallel_tool_calls', 'store', 'metadata',
                                  'prediction', 'modalities', 'audio', 'service_tier', 'user')
            for k in nvidia_unsupported:
                data.pop(k, None)
            data.pop('options', None)

    return data


def _stream_error_frames(
    error_response: Dict[str, Any],
    is_openai_endpoint: bool,
    model: Optional[str] = None,
) -> List[bytes]:
    """Frame a terminal stream error for the protocol the client actually speaks.

    ``/v1/*`` clients read SSE (``data: {...}`` + ``[DONE]``). ``/api/*``
    clients read NDJSON and run ``json.loads`` on EVERY line — an SSE frame
    there fails to parse and is silently skipped, so the caller sees an empty
    answer and no error. Ollama's own shape puts the message in a top-level
    ``error`` key, which those clients raise on.

    Every terminal stream error must be framed here; the attempted path is
    appended to the message when there was more than one attempt.
    """
    error_response = attempt_trail.annotate_error_body(error_response)
    if is_openai_endpoint:
        return [
            b'data: ' + _json_dumps(error_response) + b'\n\n',
            b'data: [DONE]\n\n',
        ]

    from datetime import datetime, timezone

    err = error_response.get("error") or {}
    payload = {
        "model": model or "unknown",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "error": err.get("message") or "upstream error",
        "done": True,
    }
    return [_json_dumps(payload) + b'\n']

# A flow's self-loop may ask for a pause before a member is retried. The
# request is waiting on it, so the pause is capped however it was configured.
FLOW_MAX_RETRY_DELAY_SEC = 10.0

# Default maximum retries for failover (will try all fallback members in group).
# A model group can override this via ModelGroup.max_failover_retries; see
# model_group_manager.get_max_failover_retries().
DEFAULT_MAX_FAILOVER_RETRIES = 5

# Client → proxy headers that must not be forwarded to Ollama/vLLM. Upstream gateways
# often apply IP allowlists using X-Forwarded-For / CF-Connecting-Ip; forwarding the
# browser's IP causes 403 "Your IP address is not allowed" even though the TCP connection
# is from this proxy (same behavior as curl from an allowlisted server without these hops).
_CLIENT_HEADERS_BLOCKED_FOR_UPSTREAM = frozenset({
    "authorization",
    "user-agent",
    "postman-token",
    "cookie",
    "accept",
    "content-type",
    "x-forwarded-for",
    "x-forwarded-proto",
    "x-forwarded-host",
    "x-real-ip",
    "forwarded",
    "cf-connecting-ip",
    "cf-ray",
    "cf-visitor",
    "cf-ipcountry",
    "cf-worker",
    "cdn-loop",
    "true-client-ip",
    "x-client-ip",
    "x-cluster-client-ip",
    "x-original-forwarded-for",
    "fastly-client-ip",
    # Browser-only request context. Meaningless to an LLM upstream, and a
    # request that claims a browser Origin from a server IP trips upstream WAFs.
    "origin",
    "referer",
    "priority",
    "dnt",
    # The client's word to the gateway's own response cache.
    "x-maestro-cache",
})

# Header families blocked by prefix: browser fetch metadata / client hints,
# and agent-internal metadata (Kilo Code and similar) that must not leak upstream.
_CLIENT_HEADER_PREFIXES_BLOCKED_FOR_UPSTREAM = ("sec-fetch-", "sec-ch-", "x-kilo-", "x-agent-")


def _client_headers_for_upstream(client_headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """The subset of the client's request headers that may be forwarded to a node."""
    return {
        name: value
        for name, value in (client_headers or {}).items()
        if name.lower() not in _CLIENT_HEADERS_BLOCKED_FOR_UPSTREAM
        and not name.lower().startswith(_CLIENT_HEADER_PREFIXES_BLOCKED_FOR_UPSTREAM)
    }


# Streaming activity tracker — background tasks check this to avoid interrupting streams
import asyncio as _asyncio
_active_stream_count = 0
_active_stream_lock = _asyncio.Lock()


async def mark_stream_start():
    global _active_stream_count
    async with _active_stream_lock:
        _active_stream_count += 1


async def mark_stream_end():
    global _active_stream_count
    async with _active_stream_lock:
        _active_stream_count = max(0, _active_stream_count - 1)


def is_streaming_active() -> bool:
    return _active_stream_count > 0


# ============================================================================
# TOOL CALL VALIDATION (LiteLLM-inspired)
# ============================================================================
def _is_tool_call_valid(tool_call: Dict[str, Any]) -> bool:
    """
    Check if a tool call has valid and complete arguments.

    This is critical for Cursor compatibility - incomplete or invalid tool calls
    should not be buffered/yielded as they cause Cursor to hang.

    Args:
        tool_call: Tool call object with function.name and function.arguments

    Returns:
        True if tool call is complete and valid, False otherwise
    """
    if not isinstance(tool_call, dict):
        return False

    func = tool_call.get('function', {})
    if not isinstance(func, dict):
        return False

    args = func.get('arguments', '')

    # Empty arguments is valid (no-arg function)
    if not args:
        return True

    # Check if arguments is valid JSON
    try:
        _json_loads(args)
        return True
    except (_json_decode_error, TypeError):
        return False


# ============================================================================
# TOOL CALL ARGUMENT SANITIZATION (Cursor compatibility)
# ============================================================================
# LLMs (e.g. qwen3-coder) sometimes generate invalid tool arguments that cause
# "Unexpected non-whitespace character after JSON" or tool execution failures.
# Example: Read(path="x", offset=-100) - Cursor expects offset as positive line number.
# ============================================================================
def _sanitize_tool_call_arguments(tool_call: Dict[str, Any]) -> Dict[str, Any]:
    """
    Sanitize tool call arguments for Cursor IDE compatibility.
    Fixes common model mistakes (e.g. offset:-100 for "last N lines") that cause errors.

    Args:
        tool_call: Tool call dict with function.name and function.arguments

    Returns:
        Tool call with sanitized arguments (modified in-place, also returned)
    """
    func = tool_call.get('function', {})
    if not isinstance(func, dict):
        return tool_call

    args_str = func.get('arguments', '')
    if not args_str:
        return tool_call

    try:
        args = _json_loads(args_str)
    except (_json_decode_error, TypeError):
        return tool_call

    if not isinstance(args, dict):
        return tool_call

    changed = False
    tool_name = func.get('name', '')

    # Read tool: offset must be positive integer (line number, 1-based)
    # Models often use offset:-100 thinking "last 100 lines" - Cursor doesn't support that
    if tool_name == 'Read':
        if 'offset' in args:
            offset_val = args['offset']
            if isinstance(offset_val, (int, float)):
                if offset_val < 1:
                    args['offset'] = 1
                    changed = True
                    logger.info(f"[SANITIZE] Read tool: offset {offset_val} -> 1 (Cursor requires positive line number)")
            else:
                # Non-numeric offset, remove it
                del args['offset']
                changed = True
        if 'limit' in args:
            limit_val = args['limit']
            if isinstance(limit_val, (int, float)):
                if limit_val < 1:
                    args['limit'] = min(500, max(100, abs(int(limit_val))))  # e.g. -100 -> 100
                    changed = True
                    logger.info(f"[SANITIZE] Read tool: limit {limit_val} -> {args['limit']}")
            else:
                del args['limit']
                changed = True

    if changed:
        func['arguments'] = _json_dumps(args).decode()

    return tool_call


# ============================================================================
# KIMI TOOL CALL CONVERTER
# ============================================================================
# Kimi models use a custom tool call format that needs to be converted
# to OpenAI's standard tool_calls format for Cursor IDE compatibility.
#
# Kimi format:
#   <|tool_calls_section_begin|>
#   <|tool_call_begin|>functions.FunctionName:index<|tool_call_argument_begin|>
#   {"arg1": "value1", ...}
#   <|tool_call_end|>
#   <|tool_calls_section_end|>
#
# OpenAI format (in delta):
#   {"tool_calls": [{"index": 0, "id": "call_xxx", "type": "function", 
#     "function": {"name": "FunctionName", "arguments": "{...}"}}]}
# ============================================================================

# Regex patterns for Kimi tool call format
KIMI_TOOL_CALL_SECTION_START = r'<\|tool_calls_section_begin\|>'
KIMI_TOOL_CALL_SECTION_END = r'<\|tool_calls_section_end\|>'

# More flexible pattern that handles nested JSON objects
# Uses lazy matching to find content between markers
KIMI_TOOL_CALL_PATTERN = re.compile(
    r'<\|tool_call_begin\|>\s*'
    r'(?:functions\.)?(\w+)(?::\d+)?\s*'
    r'<\|tool_call_argument_begin\|>\s*'
    r'(\{.*?\})\s*'  # Lazy match for JSON - handles nested objects
    r'<\|tool_call_end\|>',
    re.DOTALL
)


def parse_kimi_tool_calls(content: str) -> Tuple[str, List[Dict[str, Any]], bool]:
    """
    Parse Kimi tool call format from content and convert to OpenAI format.
    
    Args:
        content: The content string that may contain Kimi tool calls
        
    Returns:
        Tuple of:
        - clean_content: Content with tool call markers removed
        - tool_calls: List of OpenAI-formatted tool call objects
        - has_tool_calls: Whether any tool calls were found
    """
    if not content:
        return content, [], False
    
    # Check if content contains Kimi tool call markers
    section_start = '<|tool_calls_section_begin|>'
    section_end = '<|tool_calls_section_end|>'
    
    if section_start not in content:
        return content, [], False
    
    tool_calls = []
    tool_call_index = 0
    
    # Find the section boundaries
    start_idx = content.find(section_start)
    end_idx = content.find(section_end)
    
    if start_idx == -1:
        return content, [], False
    
    # Extract content before and after the tool call section
    content_before = content[:start_idx].strip()
    content_after = content[end_idx + len(section_end):].strip() if end_idx != -1 else ""
    
    # Extract the tool call section
    if end_idx != -1:
        section_content = content[start_idx + len(section_start):end_idx]
    else:
        section_content = content[start_idx + len(section_start):]
    
    # Parse individual tool calls from the section
    tool_call_begin = '<|tool_call_begin|>'
    tool_call_end = '<|tool_call_end|>'
    arg_begin = '<|tool_call_argument_begin|>'
    
    current_pos = 0
    while True:
        # Find next tool call
        call_start = section_content.find(tool_call_begin, current_pos)
        if call_start == -1:
            break
        
        call_end = section_content.find(tool_call_end, call_start)
        if call_end == -1:
            break
        
        # Extract the tool call content
        call_content = section_content[call_start + len(tool_call_begin):call_end].strip()
        
        # Find the argument marker
        arg_start = call_content.find(arg_begin)
        if arg_start == -1:
            current_pos = call_end + len(tool_call_end)
            continue
        
        # Extract function name (everything before arg_begin)
        func_part = call_content[:arg_start].strip()
        # Remove "functions." prefix if present
        if func_part.startswith('functions.'):
            func_part = func_part[10:]
        # Remove trailing index like ":11"
        if ':' in func_part:
            func_part = func_part.split(':')[0]
        function_name = func_part.strip()
        
        # Extract arguments JSON (everything after arg_begin)
        args_str = call_content[arg_start + len(arg_begin):].strip()
        
        # Parse JSON arguments
        try:
            arguments = _json_loads(args_str)
            arguments_str = _json_dumps(arguments).decode()
        except _json_decode_error as e:
            logger.warning(f"Failed to parse Kimi tool call arguments: {args_str[:100]}... Error: {e}")
            current_pos = call_end + len(tool_call_end)
            continue
        
        tool_call = {
            "index": tool_call_index,
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {
                "name": function_name,
                "arguments": arguments_str
            }
        }
        _sanitize_tool_call_arguments(tool_call)
        tool_calls.append(tool_call)
        tool_call_index += 1
        logger.info(f"[KIMI] Parsed tool call: {function_name}({arguments_str[:50]}...)")
        
        current_pos = call_end + len(tool_call_end)
    
    # Combine clean content
    clean_content = f"{content_before} {content_after}".strip()
    
    return clean_content, tool_calls, len(tool_calls) > 0


def convert_kimi_content_to_openai_delta(content: str, model: str) -> List[Dict[str, Any]]:
    """
    Convert Kimi content with tool calls to OpenAI delta format chunks.
    
    Args:
        content: Content that may contain Kimi tool calls
        model: Model name for the response
        
    Returns:
        List of OpenAI-formatted delta chunks to send
    """
    clean_content, tool_calls, has_tool_calls = parse_kimi_tool_calls(content)
    
    chunks = []
    
    # If there's clean content before/after tool calls, send it as regular content
    if clean_content:
        chunks.append({
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {"content": clean_content},
                "finish_reason": None
            }]
        })
    
    # Send tool calls if present
    if has_tool_calls:
        # First chunk: tool call with function name and arguments
        chunks.append({
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {"tool_calls": tool_calls},
                "finish_reason": None
            }]
        })
        
        # Final chunk: finish_reason = tool_calls
        chunks.append({
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": "tool_calls"
            }]
        })
    
    return chunks


# ============================================================================
# DEEPSEEK TOOL CALL CONVERTER
# ============================================================================
# DeepSeek models use canonical XML format for tool calls that needs to be
# converted to OpenAI's standard tool_calls format for Cursor IDE compatibility.
#
# DeepSeek format:
#   <tool_calls>
#   <invoke name="FunctionName">
#   <parameter name="arg1">value1</parameter>
#   <parameter name="arg2">value2</parameter>
#   </invoke>
#   </tool_calls>
#
# Also supports DSML-prefixed variants:
#   <|DSML|tool_calls>
#   <|DSML|invoke name="FunctionName">
#   <|DSML|parameter name="arg1">value1</|DSML|parameter>
#   </|DSML|tool_calls>
#
# OpenAI format (in delta):
#   {"tool_calls": [{"index": 0, "id": "call_xxx", "type": "function",
#     "function": {"name": "FunctionName", "arguments": "{...}"}}]}
# ============================================================================

# Regex to strip markdown code fences (```...``` or ~~~...~~~)
_CODE_FENCE_RE = re.compile(r'(```[\s\S]*?```|~~~[\s\S]*?~~~)', re.MULTILINE)

# DSML tag normalization regexes
# DeepSeek uses both ASCII pipe | and Unicode fullwidth pipe ｜ (U+FF5C) in DSML tags
_DSML_PIPE = r'[\|｜]'  # matches | or ｜
_DSML_OPEN_RE = re.compile(r'<' + _DSML_PIPE + r'DSML' + _DSML_PIPE + r'(\w+)([^>]*)>')
_DSML_CLOSE_RE = re.compile(r'</' + _DSML_PIPE + r'DSML' + _DSML_PIPE + r'(\w+)>')
_CANONICAL_OPEN_RE = re.compile(r'<(tool_calls|invoke|parameter)([^>]*)>')
_CANONICAL_CLOSE_RE = re.compile(r'</(tool_calls|invoke|parameter)>')

# Pre-compiled regex patterns for parse_deepseek_tool_calls to avoid
# recompilation on every streaming chunk.
_STC_PATTERN = re.compile(
    r'<tool_call\s+name=["\x27]([^"\x27]+)["\x27][^>]*>(.*?)</tool_call>',
    re.DOTALL
)
_INVOKE_PATTERN = re.compile(
    r'<invoke\s+name=["\x27]([^"\x27]+)["\x27]>(.*?)</invoke>',
    re.DOTALL
)
_PARAM_PATTERN = re.compile(
    r'<parameter\s+name=["\x27]([^"\x27]+)["\x27][^>]*>(.*?)(?:</parameter>)',
    re.DOTALL
)
_TOOL_CALL_INVOKE_PATTERN = re.compile(
    r'<tool_call\s+name=["\x27]([^"\x27]+)["\x27][^>]*>(.*?)</invoke>',
    re.DOTALL
)
_TOOL_CALL_PATTERN = re.compile(r'<tool_call\s*>(.*?)</tool_call\s *>', re.DOTALL)
_TOOL_CALL_PATTERN2 = re.compile(r'<tool_call[^>]*>(.*?)</tool_call\s *>', re.DOTALL)
_ELEM_PATTERN = re.compile(
    r'<(\w+)(?:\s+name=["\x27]([^"\x27]+)["\x27])?[^>]*>(.*?)</\1\s*>',
    re.DOTALL
)
_MCP_PATTERN = re.compile(r'<CallMcpTool>(.*?)</CallMcpTool>', re.DOTALL)
_KV_PATTERN = re.compile(r'(\w+)=(?:"([^"]*)"|\'([^\']*)\'|(\S+))')

# Marker for suspicion buffering — partial tag prefixes
# Include both ASCII pipe and Unicode fullwidth pipe variants
_DEEPSEEK_TAG_PREFIXES = ['<tool_c', '<tool_ca', '<tool_cal', '<tool_call', '<tool_calls',
                           '<|DSML', '<|DSML|', '<|DSML|t', '<|DSML|to', '<|DSML|too',
                           '<|DSML|tool', '<|DSML|tool_',
                           '<｜DSML', '<｜DSML｜', '<｜DSML｜t', '<｜DSML｜to',
                           '<｜DSML｜tool', '<｜DSML｜tool_',
                           '<Call', '<CallM', '<CallMc', '<CallMcp', '<CallMcpT', '<CallMcpTo', '<CallMcpToo']


def _normalize_dsml_tags(text: str) -> str:
    """Convert DSML-prefixed tags to canonical XML form for unified parsing.

    <|DSML|tool_calls> → <tool_calls>
    </|DSML|tool_calls> → </tool_calls>
    <|DSML|invoke name="..."> → <invoke name="...">
    <|DSML|parameter name="..."> → <parameter name="...">
    """
    text = _DSML_OPEN_RE.sub(r'<\1\2>', text)
    text = _DSML_CLOSE_RE.sub(r'</\1>', text)
    return text


def _parse_xml_parameter_value(element: ET.Element) -> Any:
    """Parse a <parameter> element's value, handling CDATA, nested XML, and JSON literals.

    Handles:
    - CDATA sections: element.text returns inner content
    - Nested XML objects: <field>value</field> → {"field": "value"}
    - Arrays: <item>v1</item><item>v2</item> → ["v1", "v2"]
    - JSON literals: numbers, booleans, null
    - Plain text strings
    """
    # Check for child elements
    children = list(element)
    if children:
        # Has child elements — parse as structured data
        # Check if all children are <item> (array pattern)
        if all(c.tag == 'item' for c in children):
            return [_parse_xml_text_value(c.text) for c in children]
        # Otherwise parse as object
        result = {}
        for child in children:
            child_value = _parse_xml_parameter_value(child)
            key = child.tag
            if key in result:
                # Convert to array if duplicate keys
                existing = result[key]
                if isinstance(existing, list):
                    existing.append(child_value)
                else:
                    result[key] = [existing, child_value]
            else:
                result[key] = child_value
        return result

    # No children — parse text content
    raw_text = element.text
    # ElementTree may leave CDATA closing marker remnants
    if raw_text and raw_text.endswith(']]>'):
        raw_text = raw_text[:-3]
    return _parse_xml_text_value(raw_text)


def _parse_xml_text_value(text: Optional[str]) -> Any:
    """Parse text content as JSON literal if possible, otherwise return as string."""
    if text is None:
        return ""

    text = text.strip()

    if not text:
        return ""

    # Try JSON parse (primitives, arrays, objects)
    try:
        val = _json_loads(text)
        return val
    except (_json_decode_error, ValueError):
        pass

    return text


def parse_deepseek_tool_calls(content: str) -> Tuple[str, List[Dict[str, Any]], bool]:
    """Parse DeepSeek XML tool call format from content and convert to OpenAI format.

    Handles canonical XML (<tool_calls><invoke><parameter>), DSML-prefixed
    (<|DSML|tool_calls><|DSML|invoke>), and singular <tool_call name="...">
    (DeepSeek-v4-pro) formats.

    Code blocks (```...``` or ~~~...~~~) are stripped before parsing to prevent
    false positives from XML examples inside markdown.

    Args:
        content: The content string that may contain DeepSeek tool calls

    Returns:
        Tuple of:
        - clean_content: Content with tool call XML removed
        - tool_calls: List of OpenAI-formatted tool call objects
        - has_tool_calls: Whether any tool calls were found
    """
    if not content:
        return content, [], False

    # Quick check — if no tool_calls marker at all, skip
    if '<tool_calls>' not in content and '</tool_calls>' not in content \
            and '<|DSML|tool_calls>' not in content and '</|DSML|tool_calls>' not in content \
            and '<｜DSML｜tool_calls>' not in content and '</｜DSML｜tool_calls>' not in content \
            and '<CallMcpTool>' not in content and '</CallMcpTool>' not in content \
            and '<tool_call' not in content:
        # Also check partial matches at end (streaming suspicion)
        has_prefix = any(content.rstrip().endswith(p) for p in _DEEPSEEK_TAG_PREFIXES)
        if not has_prefix:
            return content, [], False

    # Strip markdown code fences to avoid parsing XML examples
    stripped = _CODE_FENCE_RE.sub('', content)

    # Normalize DSML tags to canonical XML
    normalized = _normalize_dsml_tags(stripped)

    # Determine wrapper format: <tool_calls>, <CallMcpTool>, or <tool_call name="..."> (singular)
    tc_open = '<tool_calls>'
    tc_close = '</tool_calls>'
    mcp_open = '<CallMcpTool>'
    mcp_close = '</CallMcpTool>'
    stc_open = '<tool_call'
    stc_close = '</tool_call>'

    has_tc_open = tc_open in normalized
    has_tc_close = tc_close in normalized
    has_mcp = mcp_open in normalized and mcp_close in normalized
    has_stc_open = stc_open in normalized
    has_stc_close = stc_close in normalized

    has_tc = has_tc_open and has_tc_close
    has_stc = has_stc_open and has_stc_close
    # Also match hybrid formats: e.g. <tool_call> opening with </tool_calls> closing
    has_hybrid = (has_stc_open and has_tc_close) or (has_tc_open and has_stc_close)

    if not has_tc and not has_mcp and not has_stc and not has_hybrid:
        return content, [], False

    # Prefer <tool_calls> wrapper if both exist
    if has_tc:
        start_idx = normalized.find(tc_open)
        end_idx = normalized.rfind(tc_close)
        content_before = normalized[:start_idx].strip()
        content_after = normalized[end_idx + len(tc_close):].strip()
        section_content = normalized[start_idx + len(tc_open):end_idx]

        # Remove nested <tool_calls> wrappers (DeepSeek sometimes wraps twice)
        while tc_open in section_content and tc_close in section_content:
            inner_start = section_content.find(tc_open)
            inner_end = section_content.rfind(tc_close)
            if inner_start != -1 and inner_end != -1:
                section_content = (section_content[:inner_start] +
                                  section_content[inner_start + len(tc_open):inner_end] +
                                  section_content[inner_end + len(tc_close):])
    elif has_mcp:
        # <CallMcpTool> format — extract each block individually
        start_idx = normalized.find(mcp_open)
        end_idx = normalized.rfind(mcp_close)
        content_before = normalized[:start_idx].strip()
        content_after = normalized[end_idx + len(mcp_close):].strip()
        section_content = normalized[start_idx:end_idx + len(mcp_close)]

    elif has_stc:
        # <tool_call name="..."> (singular) format — extract all such blocks
        stc_matches = list(_STC_PATTERN.finditer(normalized))
        first_start = stc_matches[0].start() if stc_matches else 0
        last_end = stc_matches[-1].end() if stc_matches else 0
        content_before = normalized[:first_start].strip()
        content_after = normalized[last_end:].strip()
        # Build section_content from all matched blocks so downstream parsers can handle it
        section_content = ''.join(m.group(0) for m in stc_matches)

    elif has_hybrid:
        # Hybrid format: e.g. <tool_call name="..."> opening with </tool_calls> closing
        # or <tool_call name="..."> opening with </invoke> closing (mixed DSML)
        # Extract from first tool_call tag to last closing tag
        start_idx = normalized.find(stc_open if has_stc_open else tc_open)
        end_close = tc_close if has_tc_close else stc_close
        end_idx = normalized.rfind(end_close)
        content_before = normalized[:start_idx].strip()
        content_after = normalized[end_idx + len(end_close):].strip()
        section_content = normalized[start_idx:end_idx]

    # Parse tool call blocks - supports formats:
    # 1. <invoke name="..."><parameter name="...">val</parameter></invoke> (canonical XML)
    # 2. Ollama native format (plain text with function name + args)
    # 3. Plain text between tags
    tool_calls = []
    tool_call_index = 0

    # Try <invoke> format first (canonical XML with name attributes)
    invoke_matches = list(_INVOKE_PATTERN.finditer(section_content))

    def _parse_invoke_body(name: str, body: str, tc_index: int) -> Optional[Dict[str, Any]]:
        arguments = {}
        for pm in _PARAM_PATTERN.finditer(body):
            p_name = pm.group(1)
            p_value = pm.group(2).strip()
            if p_value.startswith('<![CDATA[') and p_value.endswith(']]>'):
                p_value = p_value[9:-3]
            try:
                p_value = _json_loads(p_value)
            except (_json_decode_error, ValueError):
                if '<' in p_value and '>' in p_value:
                    try:
                        elem = ET.fromstring(f'<param>{p_value}</param>')
                        p_value = _parse_xml_parameter_value(elem)
                    except ET.ParseError:
                        pass
            arguments[p_name] = p_value
        if not arguments:
            arguments = _parse_plain_text_args(body.strip())
        arguments_str = _json_dumps(arguments).decode()
        tool_call = {
            "index": tc_index,
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": arguments_str
            }
        }
        _sanitize_tool_call_arguments(tool_call)
        return tool_call

    # Also match <tool_call name="...">...</invoke> (hybrid DSML format where
    # tool_call acts as invoke, closed by </invoke>)
    tc_invoke_matches = list(_TOOL_CALL_INVOKE_PATTERN.finditer(section_content))

    # Merge both match lists, sorted by start position, deduplicating overlaps
    all_invoke_matches: list = []
    for m in invoke_matches:
        all_invoke_matches.append(('invoke', m.start(), m))
    for m in tc_invoke_matches:
        # Skip if overlapping with an already-captured invoke match
        if any(abs(m.start() - inv.start()) < 3 for _, _, inv in all_invoke_matches):
            continue
        all_invoke_matches.append(('tc_invoke', m.start(), m))
    all_invoke_matches.sort(key=lambda x: x[1])

    for match_type, _, match in all_invoke_matches:
        func_name = match.group(1)
        body = match.group(2)
        tc = _parse_invoke_body(func_name, body, tool_call_index)
        if tc:
            tool_calls.append(tc)
            tool_call_index += 1
            label = "invoke" if match_type == 'invoke' else "tool_call-invoke"
            logger.info(f"[DEEPSEEK] Parsed {label}: {func_name}({tc['function']['arguments'][:80]}...)")

    if not tool_calls:
        # Try Ollama native tool_call tags
        # Content can be: "FunctionName\n{json_args}" or plain text
        tc_matches = list(_TOOL_CALL_PATTERN.finditer(section_content))

        if not tc_matches:
            tc_matches = list(_TOOL_CALL_PATTERN2.finditer(section_content))

        for tc_match in tc_matches:
            tc_content = tc_match.group(1).strip()

            # Try to split into name + JSON arguments
            # Format 1: "FunctionName\n{...}" (name on first line, JSON args below)
            # Format 2: "FunctionName(args)" (plain text)
            # Format 3: Just text like "ToolRun Command \"...\""
            func_name = ""
            arguments = {}

            newline_idx = tc_content.find('\n')
            if newline_idx != -1:
                func_name = tc_content[:newline_idx].strip()
                args_str = tc_content[newline_idx + 1:].strip()

                # Try JSON parse
                try:
                    arguments = _json_loads(args_str)
                except (_json_decode_error, ValueError):
                    # Not JSON - try plain text arg parsing
                    arguments = _parse_plain_text_args(args_str)
            else:
                # No newline - try to parse whole content
                parts = tc_content.split(None, 1)
                if parts:
                    func_name = parts[0].strip('"\'')

                    # If there is remaining text, try to parse as arguments
                    if len(parts) > 1:
                        args_str = parts[1].strip()
                        try:
                            arguments = _json_loads(args_str)
                        except (_json_decode_error, ValueError):
                            arguments = _parse_plain_text_args(args_str)

            if func_name:
                arguments_str = _json_dumps(arguments).decode()
                tool_call = {
                    "index": tool_call_index,
                    "id": f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": func_name,
                        "arguments": arguments_str
                    }
                }
                _sanitize_tool_call_arguments(tool_call)
                tool_calls.append(tool_call)
                tool_call_index += 1
                logger.info(f"[DEEPSEEK] Parsed tool_call: {func_name}({arguments_str[:80]}...)")

    if not tool_calls:
        # Last resort: try ElementTree for well-formed XML
        xml_text = f'<root>{section_content}</root>'
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return content, [], False

        for invoke_elem in root.findall('invoke'):
            func_name = invoke_elem.get('name', '')
            if not func_name:
                continue
            arguments = {}
            for param_elem in invoke_elem.findall('parameter'):
                param_name = param_elem.get('name', '')
                if not param_name:
                    continue
                param_value = _parse_xml_parameter_value(param_elem)
                arguments[param_name] = param_value

            arguments_str = _json_dumps(arguments).decode()
            tool_call = {
                "index": tool_call_index,
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": func_name,
                    "arguments": arguments_str
                }
            }
            _sanitize_tool_call_arguments(tool_call)
            tool_calls.append(tool_call)
            tool_call_index += 1
            logger.info(f"[DEEPSEEK] Parsed XML tool call: {func_name}({arguments_str[:80]}...)")

    # Try <tool_call name="..."> (singular with name attribute) format (DeepSeek-v4-pro)
    if not tool_calls:
        stc_pattern = re.compile(
            r'<tool_call\s+name=["\x27]([^"\x27]+)["\x27][^>]*>(.*?)</tool_call>',
            re.DOTALL
        )
        for stc_match in stc_pattern.finditer(section_content):
            func_name = stc_match.group(1).strip()
            stc_body = stc_match.group(2).strip()

            # Parse sub-elements: named elements + <parameter> children
            arguments = {}
            param_idx = 0
            # Match all XML sub-elements: <tagname>value</tagname>
            for elem_match in _ELEM_PATTERN.finditer(stc_body):
                tag_name = elem_match.group(1)
                name_attr = elem_match.group(2)
                elem_value = elem_match.group(3).strip()

                # Try JSON parse on the value
                try:
                    elem_value = _json_loads(elem_value)
                except (_json_decode_error, ValueError):
                    pass

                if tag_name == 'parameter' and name_attr:
                    # <parameter name="key">value</parameter> — named parameter
                    arguments[name_attr] = elem_value
                elif tag_name == 'parameter':
                    # <parameter>value</parameter> — unnamed positional parameter
                    arguments[str(param_idx)] = elem_value
                    param_idx += 1
                else:
                    # Named element like <path>val</path>, <line>42</line>
                    arguments[tag_name] = elem_value

            if not arguments:
                # No elements found, try plain text arg parsing
                arguments = _parse_plain_text_args(stc_body)

            if func_name:
                arguments_str = _json_dumps(arguments).decode()
                tool_call = {
                    "index": tool_call_index,
                    "id": f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": func_name,
                        "arguments": arguments_str
                    }
                }
                _sanitize_tool_call_arguments(tool_call)
                tool_calls.append(tool_call)
                tool_call_index += 1
                logger.info(f'[DEEPSEEK] Parsed singular tool_call: {func_name}({arguments_str[:80]}...)')


    # Try <CallMcpTool> format (DeepSeek-v4-pro MCP-style tool calls)
    if not tool_calls:
        for mcp_match in _MCP_PATTERN.finditer(section_content):
            mcp_body = mcp_match.group(1).strip()

            server_name = ""
            tool_name = ""
            arguments_raw = ""

            # Extract <serverName>
            sn_match = re.search(r'<serverName>(.*?)</serverName>', mcp_body, re.DOTALL)
            if sn_match:
                server_name = sn_match.group(1).strip()

            # Extract <toolName>
            tn_match = re.search(r'<toolName>(.*?)</toolName>', mcp_body, re.DOTALL)
            if tn_match:
                tool_name = tn_match.group(1).strip()

            # Extract <arguments>
            args_match = re.search(r'<arguments>(.*?)</arguments>', mcp_body, re.DOTALL)
            if args_match:
                arguments_raw = args_match.group(1).strip()

            if not tool_name:
                continue

            func_name = f"{server_name}_{tool_name}" if server_name else tool_name

            # Parse arguments — may be JSON or key=value text
            arguments = {}
            if arguments_raw:
                try:
                    arguments = _json_loads(arguments_raw)
                    if not isinstance(arguments, dict):
                        arguments = {"input": arguments}
                except (_json_decode_error, ValueError):
                    arguments = _parse_plain_text_args(arguments_raw)

            arguments_str = _json_dumps(arguments).decode()
            tool_call = {
                "index": tool_call_index,
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": func_name,
                    "arguments": arguments_str
                }
            }
            _sanitize_tool_call_arguments(tool_call)
            tool_calls.append(tool_call)
            tool_call_index += 1
            logger.info(f"[DEEPSEEK] Parsed CallMcpTool: {func_name}({arguments_str[:80]}...)")

    if not tool_calls:
        return content, [], False

    # Combine clean content
    clean_content = f"{content_before} {content_after}".strip()

    return clean_content, tool_calls, True


def _parse_plain_text_args(text: str) -> Dict[str, Any]:
    """Parse plain text arguments from Ollama native tool call format.

    Handles formats like:
    - ToolRun Command "find /path -type f"
    - command="find /path" description="list files"
    - Key-value pairs separated by spaces

    Args:
        text: Plain text content inside a tool call tag

    Returns:
        Dict of parsed arguments
    """
    if not text or not text.strip():
        return {}

    text = text.strip()
    arguments = {}

    # Try key="value" pairs first (most structured)
    matches = list(_KV_PATTERN.finditer(text))
    if matches:
        for match in matches:
            key = match.group(1)
            value = match.group(2) or match.group(3) or match.group(4) or ""
            arguments[key] = value
        if arguments:
            return arguments

    # Try quoted string arguments after command name
    # e.g. ToolRun Command "find /path -type f"
    # Split by spaces but respect quotes
    parts = []
    current = ""
    in_quotes = False
    quote_char = None
    for char in text:
        if char in '"\'':
            if in_quotes and char == quote_char:
                in_quotes = False
                quote_char = None
            elif not in_quotes:
                in_quotes = True
                quote_char = char
            else:
                current += char
        elif char == ' ' and not in_quotes:
            if current:
                parts.append(current)
                current = ""
        else:
            current += char
    if current:
        parts.append(current)

    # First part is usually the command name, rest are arguments
    if len(parts) >= 2:
        # Common pattern: "Command" followed by the actual command string
        # e.g. ["ToolRun", "Command", "find /path -type f"]
        # or ["Bash", "find /path -type f"]
        # Skip label-like words (Command, Run, Execute, etc.)
        label_words = {'command', 'run', 'execute', 'tool', 'toolrun', 'bash', 'shell'}
        arg_parts = []
        for part in parts:
            if part.lower() not in label_words or arg_parts:
                arg_parts.append(part)

        if arg_parts:
            # Join the remaining parts as the command
            arguments['command'] = ' '.join(arg_parts)

    return arguments


class OllamaProxy:
    """Proxy requests to Ollama with model name manipulation"""

    def __init__(self):
        self.settings = get_settings()
        self.base_url = self.settings.ollama_base_url
        self._mappings_loaded = False
        self._http_client: Optional[httpx.AsyncClient] = None
        self._use_load_balancing = False  # Will be enabled when nodes are configured
    
    # HTTP status codes that should trigger a retry on another node
    # (model might be available on a different node)
    NODE_RETRYABLE_STATUS_CODES = {400, 402, 404, 408, 413, 423, 429, 500, 502, 503, 504}
    # Upstream errors that trigger the next member in a model group (after node retry)
    MODEL_GROUP_FAILOVER_STATUS_CODES = frozenset({402, 404, 405, 408, 413, 429, 500, 502, 503, 504})

    _CHAT_COMPLETION_ENDPOINTS = (
        "/v1/chat/completions",
        "/cursor/chat/completions",
        "/v1/completions",
    )

    @staticmethod
    def _base_url_from_request_url(request_url: str, endpoint: str, fallback: str = "") -> str:
        """Recover the node's base from a composed upstream URL.

        May lack the base's trailing version segment — compare with
        ``same_base``, never ``==`` (see app/upstream_urls.py).
        """
        return base_url_from_request_url(request_url, endpoint, fallback)

    @staticmethod
    def _sse_error_code_from_chunk(chunk: bytes) -> Optional[int]:
        """Extract OpenAI-style ``error.code`` from an SSE chunk, if present."""
        try:
            text = chunk.decode("utf-8", errors="replace")
            for line in text.split("\n"):
                line = line.strip()
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                payload = _json_loads(line[6:])
                if not isinstance(payload, dict):
                    continue
                err = payload.get("error")
                if isinstance(err, dict):
                    code = err.get("code")
                    if isinstance(code, int):
                        return code
                    if isinstance(code, str) and code.isdigit():
                        return int(code)
        except (_json_decode_error, TypeError, ValueError):
            pass
        return None

    @staticmethod
    def _with_response_model(chunk: Any, response_model: str) -> Any:
        """An SSE chunk with the ``model`` of its JSON payload(s) replaced.

        Chunks that are not ``data: {...}`` frames carrying a ``model`` (the
        ``[DONE]`` marker, comments, anything unparsable) are returned as they are.
        """
        try:
            text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else chunk
            if not isinstance(text, str) or '"model"' not in text:
                return chunk
            frames = []
            changed = False
            for frame in text.split("\n\n"):
                stripped = frame.strip()
                if stripped.startswith("data: ") and stripped != "data: [DONE]":
                    payload = _json_loads(stripped[6:])
                    if isinstance(payload, dict) and "model" in payload:
                        payload["model"] = response_model
                        frame = "data: " + _json_dumps(payload).decode("utf-8")
                        changed = True
                frames.append(frame)
            if not changed:
                return chunk
            rewritten = "\n\n".join(frames)
            return rewritten.encode("utf-8") if isinstance(chunk, (bytes, bytearray)) else rewritten
        except Exception:  # noqa: BLE001 — never break a stream over a cosmetic field
            return chunk

    @staticmethod
    def _usage_from_sse_chunk(chunk: bytes) -> Optional[Dict[str, int]]:
        """Extract OpenAI-style token ``usage`` from an SSE chunk, if present.

        Specialized providers (Bedrock / Cursor / Antigravity) report token
        counts in a final ``usage`` chunk; reading it lets their streamed
        requests be logged with real totals, like the generic upstream path.
        """
        try:
            text = chunk.decode("utf-8", errors="replace")
            for line in text.split("\n"):
                line = line.strip()
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                payload = _json_loads(line[6:])
                if not isinstance(payload, dict):
                    continue
                usage = payload.get("usage")
                if isinstance(usage, dict) and (
                    usage.get("prompt_tokens") or usage.get("completion_tokens") or usage.get("total_tokens")
                ):
                    request_facts.note_usage(usage)
                    return {
                        "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                        "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
                    }
        except (_json_decode_error, TypeError, ValueError):
            pass
        return None

    def _should_model_group_failover(
        self,
        status_code: int,
        original_group: Optional[str],
        attempt: int,
    ) -> bool:
        max_retries = model_group_manager.get_max_failover_retries(original_group, DEFAULT_MAX_FAILOVER_RETRIES)
        if not (bool(original_group) and attempt < max_retries):
            return False
        if status_code in self.MODEL_GROUP_FAILOVER_STATUS_CODES:
            return True
        # A flow group also fails over on every status its status edges name
        # (an edge without codes names them all).
        if flow_routing.handles_status(model_group_manager.get_flow(original_group), status_code):
            return True
        # 400/401/403 that belongs to the ACCOUNT (out of credit, quota,
        # billing): the request is fine and another member / provider can
        # answer it. Anthropic, for one, answers 400 when credit runs out.
        if attempt_trail.last_failure_is_account_level():
            logger.info(
                f"[FAILOVER] {status_code} is an account-level failure (credit/quota/billing) "
                f"— treating it as failover-eligible for group '{original_group}'"
            )
            return True
        return False

    async def _enforce_auto_limits(
        self, username: Optional[str], model_name: Optional[str], data: Optional[Dict[str, Any]]
    ) -> None:
        """Apply the limits of a group on the auto strategy, before a node is chosen.

        Raises:
            HTTPException: 413 when the request's estimated input is over the
                group's ceiling, 429 when the user has used up the group's
                daily number of requests. An oversized request is refused
                first, so it does not use up the daily allowance.
        """
        limits = model_group_manager.get_auto_limits(model_name)
        if not limits:
            return
        ceiling = limits["max_input_tokens"]
        if ceiling:
            estimated = auto_model.estimate_input_tokens(data)
            if estimated > ceiling:
                raise HTTPException(
                    status_code=413,
                    detail=f"Input is too large for '{model_name}' (~{estimated} tokens, limit {ceiling}).",
                )
        cap = limits["daily_request_cap"]
        if cap and username and not await auto_model.within_daily_cap(username, model_name, cap):
            raise HTTPException(
                status_code=429,
                detail=f"Daily request limit reached for '{model_name}' ({cap}/day).",
            )

    async def _flow_next_member(
        self,
        original_group: Optional[str],
        current_data: Optional[Dict[str, Any]],
        status_code: int,
        failed_base_url: Optional[str],
    ) -> Tuple[Optional[str], bool]:
        """Ask the group's flow who is next after a failure.

        Returns ``(model, decided)``. ``decided`` is False when the request is
        not the flow's to fail over (the group has no flow, or the request was
        not picked through it): the caller then uses the group's ordinary
        fallback. When it is True the flow's answer is final — ``model`` is
        the member to try, or None when the flow gives up, in which case no
        other member is tried either.
        """
        flow = model_group_manager.get_flow(original_group)
        if flow is None or not isinstance(current_data, dict):
            return None, False
        failed_node_id = None
        if failed_base_url:
            try:
                failed_node_id = await self._resolve_node_id_by_url(failed_base_url)
            except Exception:  # noqa: BLE001 — node-scoped edges then simply do not match
                failed_node_id = None
        step = await flow_routing.next_step(
            original_group, flow, current_data, status_code,
            failed_node_id if isinstance(failed_node_id, int) else None, model_group_manager,
        )
        if not step.handled:
            return None, False
        if step.model and step.delay_sec > 0:
            await asyncio.sleep(min(step.delay_sec, FLOW_MAX_RETRY_DELAY_SEC))
        return step.model, True

    async def _apply_model_group_fallback(
        self,
        *,
        original_group: Optional[str],
        failed_for_group: str,
        tried_models: set,
        original_data: Optional[Dict[str, Any]],
        current_data: Dict[str, Any],
        rsnap: Dict[str, str],
        endpoint: str,
        exclude_scoped: bool,
        bypass_node_access: bool,
        username: Optional[str],
        tried_nodes: set,
        routing_catalog_names: Optional[List[str]],
        status_code: int,
        attempt: int,
        needs_vision: bool = False,
        failed_base_url: Optional[str] = None,
    ) -> Optional[Tuple[Dict[str, Any], str, Optional[str], Optional[Dict[str, Any]], str, Optional[List[int]]]]:
        """Try the next model group member. Returns updated routing state or None.

        For a request that was picked through the group's flow, the flow
        decides who is next (see ``_flow_next_member``); otherwise the group's
        fallback order does.
        """
        if not _group_fallback_ok_ctx.get():
            if original_group:
                logger.info(
                    f"[FAILOVER] '{failed_for_group}' was requested directly (not via group "
                    f"'{original_group}') — no fallback to other group members"
                )
            return None
        if not self._should_model_group_failover(status_code, original_group, attempt):
            return None

        fallback_model, flow_decided = await self._flow_next_member(
            original_group, current_data, status_code, failed_base_url,
        )
        if flow_decided:
            # The flow's answer is final. It may name the member that just
            # failed (a retry), so the tried-models guard does not apply.
            if not fallback_model:
                logger.warning(
                    f"[FAILOVER] Flow of group '{original_group}' has nowhere left to go "
                    f"after {failed_for_group} ({status_code})"
                )
                return None
        else:
            if status_code == 413:
                fallback_model = self._get_413_fallback_model(original_group, failed_for_group)
                if fallback_model and fallback_model not in tried_models:
                    logger.warning(
                        f"[FAILOVER-413] Using 413-specific fallback: {fallback_model}"
                    )

            if not fallback_model:
                fallback_model = self._get_fallback_model(original_group, failed_for_group, tried_models, needs_vision)

            if not fallback_model or fallback_model in tried_models:
                logger.warning(
                    f"[FAILOVER] No remaining members in group '{original_group}' "
                    f"(failed={failed_for_group}, tried={sorted(tried_models)})"
                )
                return None

        if status_code != 413:
            logger.warning(
                f"[FAILOVER] Error {status_code}, trying fallback model: {fallback_model}"
            )
        tried_models.add(fallback_model)
        await live_events.update_current(model=fallback_model)

        current_data = current_data.copy()
        current_data["model"] = fallback_model
        # Remove stale routing metadata from the previous model before re-resolving
        current_data.pop("_preferred_node_ids", None)
        current_data.pop("_mapping_restrict_ids", None)
        current_data = await self._resolve_model_groups(current_data)
        rsnap.clear()
        for snap_key in ("model", "name", "source", "destination"):
            v = current_data.get(snap_key)
            if isinstance(v, str):
                rsnap[snap_key] = v

        # fallback_model is a group MEMBER's real name, not a group name, so
        # _resolve_model_groups() above returns it unchanged with no preferred
        # nodes (see resolve_model_with_metadata's docstring). Without this, node
        # selection falls back to routing_catalog_names' whole-group union pool —
        # which can include nodes that only host a DIFFERENT member (e.g. an
        # Antigravity node hosting an unrelated Claude member), guaranteed to 404.
        # Fetch this specific member's own routing hints, same as the initial pick.
        # A member that is itself a group was resolved through the child group
        # above and already carries the child member's hints; the parent link's
        # own nodes must not replace them.
        fallback_member = model_group_manager.get_member_by_display_name(original_group, fallback_model)
        if fallback_member and not model_group_manager.is_group(fallback_model):
            member_pids = model_group_manager.preferred_node_ids_for_member(fallback_member)
            if member_pids:
                current_data["_preferred_node_ids"] = member_pids
            member_overrides = model_group_manager.node_priority_overrides_for_member(fallback_member)
            if member_overrides:
                current_data["_node_priority_overrides"] = member_overrides

        fb_display = current_data.get("model") or current_data.get("name")
        fb_allowed, fb_overrides = self._prepare_routing_allowed(current_data, fb_display)
        new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
            fb_display or fallback_model,
            exclude_scoped=exclude_scoped,
            allowed_node_ids=fb_allowed,
            routing_catalog_names=routing_catalog_names,
            strict_allowed_nodes=bool(fb_allowed),
            node_priority_overrides=fb_overrides,
        )
        if (
            not bypass_node_access
            and new_base_url
            and username
            and not await self._check_user_node_access(username, new_base_url)
        ):
            logger.warning(
                f"[FAILOVER] User '{username}' denied access to fallback node {new_base_url}, skipping"
            )
            tried_nodes.add(new_base_url)
            return None

        if not new_base_url:
            logger.warning(
                f"[FAILOVER] No healthy node hosts fallback model '{fb_display or fallback_model}'"
            )
            return None

        tried_nodes.clear()
        tried_nodes.add(new_base_url)
        # The new member's cooling nodes are excluded from the start, without
        # needing a first failure on each of them to find out.
        fallback_cooling = await self._cooling_nodes(original_group, fallback_model)
        if fallback_cooling:
            tried_nodes.update(fallback_cooling)
            logger.info(
                f"[FailCache] Fallback member '{fallback_model}' excluding "
                f"{len(fallback_cooling)} cooling node(s)"
            )
        current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
        current_data = await self._rebind_body_to_node(current_data, rsnap, new_base_url)
        logger.info(
            f"[FAILOVER] Retrying with fallback model {fallback_model} (attempt {attempt + 2})"
        )
        return current_data, current_url, new_api_key, new_headers, new_node_type, fb_allowed

    def _get_413_fallback_model(self, group_name: str, failed_model: str) -> Optional[str]:
        """Return the 413 fallback model for a group, if any member is flagged is_fallback_413."""
        return model_group_manager.get_fallback_413(group_name, failed_model)

    @staticmethod
    def _short_upstream_error(
        provider: str,
        status_code: int,
        host: str,
        model: str,
        detail: str,
        *,
        will_retry: bool = False,
    ) -> None:
        attempt_trail.record_upstream(model, host, status_code, detail)
        host_short = (host or "?").split("://", 1)[-1].rstrip("/")
        msg = (detail or "").replace("\n", " ")[:200]
        suffix = " → trying next node" if will_retry else ""
        logger.warning(
            f"[{provider}] {status_code} model={model} host={host_short}{suffix}: {msg}"
        )

    async def _get_active_node_by_base_url(self, base_url: str):
        if not base_url:
            return None
        try:
            from app.database import async_session_maker
            from app.repositories.node_repository import NodeRepository

            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                for node in await node_repo.list_active():
                    if same_base(node.base_url, base_url):
                        return node
        except Exception as e:
            logger.debug(f"[LB] Node lookup failed for {base_url}: {e}")
        return None

    async def _try_specialized_node_proxy(
        self,
        *,
        node_type: str,
        base_url: str,
        data: Dict[str, Any],
        stream: bool,
        endpoint: str,
        model_name: Optional[str],
        username: Optional[str],
        node_headers: Optional[Dict[str, Any]],
    ) -> Optional[Any]:
        """Antigravity/Bedrock routing. Returns None when generic HTTP upstream applies."""
        if endpoint not in self._CHAT_COMPLETION_ENDPOINTS or not isinstance(data, dict):
            return None

        if node_type not in ("antigravity", "bedrock", "cursor"):
            return None

        # Secrets come from the node's vault credential, or from its own row.
        node = await self._get_active_node_by_base_url(base_url)
        secrets = None
        if node:
            try:
                secrets = resolve_node_secrets(node)
            except CredentialUnavailable as exc:
                logger.error(f"[LB] node {base_url} cannot be used: {exc}")
                return None

        if node_type == "antigravity":
            if not node or not secrets.oauth_tokens:
                logger.warning(f"[Antigravity] Missing OAuth on node {base_url}")
                return None
            display_model = model_name or data.get("model", "unknown")
            logger.info(
                f"[Antigravity] Routing request to Google v1internal for model={display_model}"
            )
            return await proxy_antigravity_request(
                data=data,
                stream=stream,
                endpoint=endpoint,
                base_url=base_url,
                oauth_tokens=secrets.oauth_tokens,
                project_id=secrets.project_id,
                node_headers=node_headers,
                model_name=display_model,
                username=username,
                node_id=node.id,
            )

        if node_type == "bedrock":
            from app.bedrock_proxy import bedrock_credentials_configured, proxy_bedrock_request

            if not node or not bedrock_credentials_configured(
                api_key=secrets.api_key,
                secret_key=secrets.aws_secret_access_key,
                region=secrets.aws_region,
                bedrock_auth_mode=getattr(node, "bedrock_auth_mode", None),
            ):
                logger.warning(f"[Bedrock] Missing AWS credentials on node {base_url}")
                return None

            logger.info(f"[Bedrock] Routing request to AWS Bedrock for model={model_name}")
            return await proxy_bedrock_request(
                data=data,
                stream=stream,
                endpoint=endpoint,
                base_url=base_url,
                access_key=secrets.api_key,
                secret_key=secrets.aws_secret_access_key,
                region=secrets.aws_region,
                session_token=secrets.aws_session_token,
                model_name=model_name or data.get("model", "unknown"),
                username=username,
                bedrock_auth_mode=getattr(node, "bedrock_auth_mode", None),
            )

        if node_type == "cursor":
            from app.cursor_proxy import cursor_credentials_configured, proxy_cursor_request

            if not node or not cursor_credentials_configured(secrets.api_key):
                logger.warning(f"[Cursor] Missing or invalid API key on node {base_url}")
                return None
            logger.info(f"[Cursor] Routing request to Cursor AI for model={model_name}")
            return await proxy_cursor_request(
                data=data,
                stream=stream,
                endpoint=endpoint,
                base_url=base_url,
                api_key=secrets.api_key,
                model_name=model_name or data.get("model", "unknown"),
                username=username,
                node_id=getattr(node, "id", None),
            )

        return None

    async def _resolve_node_id_by_url(self, base_url: str) -> Optional[int]:
        """Look up node_id from base_url using an in-memory cache."""
        if not base_url:
            return None
        try:
            from app.database import async_session_maker
            from app.repositories.node_repository import NodeRepository
            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                nodes = await node_repo.list_active()
                for n in nodes:
                    if same_base(n.base_url, base_url):
                        return n.id
        except Exception:
            pass
        return None

    async def _check_user_node_access(self, username: Optional[str], base_url: str) -> bool:
        """Check if user has access to the node identified by base_url."""
        if not username:
            return True
        node_id = await self._resolve_node_id_by_url(base_url)
        if not node_id:
            return True
        from app.auth import check_node_access
        return await check_node_access(username, node_id)

    @staticmethod
    def _merge_allowed_node_ids(
        group_prefs: Optional[List[int]],
        mapping_restrict: Optional[List[int]],
    ) -> Optional[List[int]]:
        """
        Combine group-member preferred nodes with model-mapping node restrictions.
        None means no constraint from that side.
        """
        if not group_prefs and not mapping_restrict:
            return None
        if not group_prefs:
            return list(dict.fromkeys(mapping_restrict or []))
        if not mapping_restrict:
            return list(dict.fromkeys(group_prefs))
        inter = list(set(group_prefs) & set(mapping_restrict))
        if not inter:
            logger.warning(
                "[LB] Group preferred nodes %s and model-mapping nodes %s have empty intersection; "
                "using group preferred nodes only for routing (mapping real_name still applies only on mapping nodes)",
                group_prefs,
                mapping_restrict,
            )
            return list(dict.fromkeys(group_prefs))

        return list(dict.fromkeys(inter))

    @staticmethod
    def _node_dict_from_orm(node: Any) -> Dict[str, Any]:
        """Build load-balancer node dict from ``OllamaNode`` ORM row.

        Secrets are resolved through the vault bridge; raises
        ``CredentialUnavailable`` when the node's credential cannot be used.
        """
        return {
            **routing_node_dict(node),
            "auto_cookie_refresh": getattr(node, "auto_cookie_refresh", False),
        }

    async def _fetch_nodes_by_ids(self, node_ids: List[int]) -> List[Dict[str, Any]]:
        """Load active nodes by primary key (for ``node:code:model`` routing)."""
        if not node_ids:
            return []
        try:
            from app.database import async_session_maker
            from app.repositories.node_repository import NodeRepository

            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                out: List[Dict[str, Any]] = []
                for nid in dict.fromkeys(node_ids):
                    node = await node_repo.get_by_id(nid)
                    if node and node.is_active:
                        try:
                            out.append(self._node_dict_from_orm(node))
                        except CredentialUnavailable as exc:
                            logger.error(f"[LB] node {node.id} ({node.name}) skipped: {exc}")
                return out
        except Exception as e:
            logger.warning(f"[LB] Error loading nodes by id {node_ids}: {e}")
            return []

    def _prepare_routing_allowed(
        self,
        data: Optional[Dict[str, Any]],
        model_name: Optional[str],
    ) -> Tuple[Optional[List[int]], Optional[Dict[int, int]]]:
        """
        Strip internal preferred-node keys from request body and compute LB restriction.

        Returns (allowed_node_ids, node_priority_overrides). The overrides map
        (node_id -> per-member priority, higher = preferred) lets a group member
        override the node's global priority during selection.
        """
        if not isinstance(data, dict):
            mmap = model_mapper.get_restricted_node_ids(model_name) if model_name else None
            logger.debug(f"[LB][RoutingDebug] data is not dict, model={model_name}, mapping_restrict={mmap}")
            return mmap, None
        legacy = data.pop('_preferred_node_id', None)
        pids = data.pop('_preferred_node_ids', None)
        overrides = data.pop('_node_priority_overrides', None)
        if legacy is not None and not pids:
            pids = [legacy]

        # Only apply mapping restrictions if the model is actually mapped.
        # Unmapped models should not be restricted by phantom/stale mapping data.
        mmap = None
        if model_name and model_mapper._mapping_lookup_key(model_name) is not None:
            mmap = model_mapper.get_restricted_node_ids(model_name)

        merged = self._merge_allowed_node_ids(pids, mmap)
        logger.info(
            f"[LB][RoutingDebug] model={model_name} _preferred_node_ids={pids} "
            f"mapping_restrict={mmap} merged={merged} node_priority_overrides={overrides}"
        )
        return merged, overrides

    async def _gather_nodes_for_model_candidates(
        self,
        model_name: str,
        *,
        routing_catalog_names: Optional[List[str]] = None,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """
        Nodes that advertise this model under any of its mapped real names or the client/display name.

        Using only the first successful lookup misses nodes whose catalog uses the other spelling
        (e.g. display ``deepseek-v4-pro`` vs real ``deepseek-v4-pro:cloud``).

        ``routing_catalog_names`` adds extra spellings (e.g. other members of the same model group)
        so LB can find any node in the group's union pool that lists an alias.
        """
        from app.node_manager import node_manager

        ordered: List[str] = []
        for raw in [model_name, *(routing_catalog_names or [])]:
            if raw and raw not in ordered:
                ordered.append(raw)

        merged: Dict[int, Dict[str, Any]] = {}
        seen_strings: set[str] = set()
        primary_real = model_mapper.get_real_model_name(model_name)
        # Group routing may target catalog-unavailable members; include synced nodes.
        include_unavailable = bool(routing_catalog_names)

        own_count = 0
        for label in ordered:
            # The other names are a fallback for a member that no node lists
            # under its own name. Once the member has its own nodes, adding
            # the other members' nodes sends node retries to nodes that do
            # not serve the model: they answer 404 and bury the real error.
            if label != model_name and own_count:
                break
            # A display name may map to several real names (one per node, say):
            # ask for every one of them, not just the primary.
            for v in (label, *model_mapper.get_all_real_names(label)):
                if not v or v in seen_strings:
                    continue
                seen_strings.add(v)
                batch = await node_manager.get_nodes_for_model(
                    v,
                    include_unavailable=include_unavailable,
                )
                for n in batch:
                    nid = n.get("node_id")
                    if nid is None:
                        continue
                    merged.setdefault(nid, n)
            if label == model_name:
                own_count = len(merged)

        return list(merged.values()), primary_real

    async def _select_node_url(
        self,
        model_name: str,
        exclude_nodes: Optional[List[str]] = None,
        exclude_scoped: bool = False,
        allowed_node_ids: Optional[List[int]] = None,
        routing_catalog_names: Optional[List[str]] = None,
        strict_allowed_nodes: bool = False,
        node_priority_overrides: Optional[Dict[int, int]] = None,
        default_url_fallback: bool = True,
    ) -> Tuple[str, Optional[str], str, Optional[Dict[str, Any]], bool]:
        """
        Select the best node URL for a model using load balancing.
        Uses Redis cache first (zero DB hits per request).

        Args:
            model_name: The model name to route
            exclude_nodes: List of base_url strings to exclude (already tried nodes)
            exclude_scoped: If True, skip nodes with scoped_models=True (normal load balancing)
            default_url_fallback: If False, return no node (empty base_url) instead of the
                default URL when every candidate is in ``exclude_nodes``. For callers
                that treat the exclusion as a preference and will retry without it.

        Returns:
            Tuple of (base_url, api_key, node_type, headers). Falls back to self.base_url if load balancing is not configured or no nodes available.
        """
        try:
            from app.node_manager import node_manager
            from app.load_balancer import load_balancer

            nodes, real_model_name = await self._gather_nodes_for_model_candidates(
                model_name,
                routing_catalog_names=routing_catalog_names,
            )

            # Fallback for unmapped/ungrouped models: scan all active healthy nodes
            has_mapping = model_mapper._mapping_lookup_key(model_name) is not None if model_name else False
            is_grouped = model_group_manager.is_group(model_name) if model_name else False

            if not nodes and not has_mapping and not is_grouped:
                # Before falling back, check if model exists in DB but is deactivated
                try:
                    from app.database import async_session_maker
                    from app.repositories.node_repository import NodeModelRepository
                    async with async_session_maker() as session:
                        model_repo = NodeModelRepository(session)
                        if await model_repo.model_exists(model_name):
                            if not await model_repo.has_any_available(model_name):
                                logger.debug(f"[LB] Unmapped model '{model_name}' exists but is deactivated in DB — refusing fallback")
                                return "", None, 'ollama', None, False
                except Exception:
                    pass

                logger.debug(f"[LB] Model '{model_name}' is unmapped/ungrouped and not in any catalog. Falling back to all active nodes.")
                nodes = await node_manager.get_all_active_healthy_nodes()
                logger.debug(f"[LB] Fallback returned {len(nodes)} active healthy node(s) for unmapped model '{model_name}'")

            if not nodes:
                # No nodes have this model
                # For mapped/grouped models, don't fall back to default URL —
                # the model is genuinely unavailable (is_available=False or no healthy node)
                if has_mapping or is_grouped:
                    logger.debug(f"[LB] Mapped/grouped model '{model_name}' has no available nodes, refusing fallback")
                    return "", None, 'ollama', None, False

                # For unmapped models: if the model exists in DB but is marked unavailable,
                # do NOT fall back to the default URL
                try:
                    from app.database import async_session_maker
                    from app.repositories.node_repository import NodeModelRepository
                    async with async_session_maker() as session:
                        model_repo = NodeModelRepository(session)
                        if await model_repo.model_exists(model_name):
                            if not await model_repo.has_any_available(model_name):
                                logger.debug(f"[LB] Unmapped model '{model_name}' exists but is deactivated — refusing fallback")
                                return "", None, 'ollama', None, False
                except Exception:
                    pass

                if exclude_nodes and self.base_url in exclude_nodes:
                    logger.debug(f"[LB] No nodes found for model {model_name} and default URL excluded")
                    return "", None, 'ollama', None, False
                logger.debug(f"[LB] No nodes found for model {model_name}, using default URL")
                return self.base_url, None, 'ollama', None, False

            if allowed_node_ids:
                allow = set(allowed_node_ids)
                filtered_allow = [n for n in nodes if n.get('node_id') in allow]
                if filtered_allow:
                    nodes = filtered_allow
                    logger.debug(f"[LB] Restricted routing to {len(nodes)} allowed node(s) for model {model_name}")
                else:
                    # Pin preferred/scoped nodes even when catalog sync missed the model
                    # (model groups, node:code:model, mapping restrictions).
                    pinned = await self._fetch_nodes_by_ids(allowed_node_ids)
                    if pinned:
                        nodes = pinned
                        logger.info(
                            f"[LB] Using pinned node(s) {allowed_node_ids} for model "
                            f"'{model_name}' (not in catalog on those nodes)"
                        )
                    elif strict_allowed_nodes:
                        logger.error(
                            f"[LB] Pinned node(s) {allowed_node_ids} not found or inactive for model '{model_name}'"
                        )
                        raise HTTPException(
                            status_code=404,
                            detail=(
                                f"Requested node is not available (ids={allowed_node_ids}). "
                                "Check that the node exists, is active, and healthy."
                            ),
                        )
                    elif not has_mapping and not is_grouped:
                        # Legacy: unmapped models with stale restrict ids — widen pool
                        logger.warning(
                            f"[LB] allowed_node_ids={allowed_node_ids} produced no candidates for unmapped/ungrouped model "
                            f"'{model_name}' (mapped real '{real_model_name}'). Using all {len(nodes)} found node(s) instead."
                        )
                    else:
                        logger.error(
                            f"[LB] allowed_node_ids={allowed_node_ids} produced no candidates for model "
                            f"'{model_name}' (mapped real '{real_model_name}'); refusing to widen pool"
                        )
                        raise HTTPException(
                            status_code=503,
                            detail=(
                                "Routing is restricted to specific nodes for this model, but none of those nodes "
                                f"currently advertise '{model_name}' or mapped real name '{real_model_name}'. "
                                "Sync node catalogs so preferred nodes list the same spelling your mapping uses, "
                                "or adjust mapping / preferred nodes."
                            ),
                        )

            # Filter out scoped nodes when doing normal load balancing
            if exclude_scoped:
                before_count = len(nodes)
                nodes = [n for n in nodes if not n.get('scoped_models')]
                filtered_count = before_count - len(nodes)
                if filtered_count:
                    logger.debug(f"[LB] Filtered out {filtered_count} scoped nodes for model {model_name}")

            if not nodes:
                if exclude_nodes and self.base_url in exclude_nodes:
                    logger.debug(f"[LB] No non-scoped nodes found for model {model_name} and default URL excluded")
                    return "", None, 'ollama', None, False
                logger.debug(f"[LB] All nodes for model {model_name} are scoped, using default URL")
                return self.base_url, None, 'ollama', None, False

            # Filter out excluded nodes
            if exclude_nodes:
                # Tried nodes are named by an address recovered from the request
                # URL, which may lack the version segment the stored base has.
                excluded = {norm_base_for_match(u) for u in exclude_nodes}
                filtered_nodes = [
                    n for n in nodes
                    if norm_base_for_match(n.get('base_url')) not in excluded
                ]
                if filtered_nodes:
                    nodes = filtered_nodes
                    logger.info(
                        f"[LB] Filtered to {len(nodes)} nodes for model {model_name} "
                        f"(excluded {len(exclude_nodes)} tried nodes)"
                    )
                else:
                    # All known nodes excluded, try default if not excluded
                    if default_url_fallback and self.base_url not in exclude_nodes:
                        logger.debug(f"[LB] All nodes excluded for model {model_name}, trying default URL")
                        return self.base_url, None, 'ollama', None, False
                    logger.debug(f"[LB] All nodes excluded for model {model_name}, no alternatives")
                    return "", None, 'ollama', None, False

            # Per-member node priority override: a group member can reorder its own
            # preferred nodes, overriding each node's global priority for this request
            # only. Copy the node dicts so the shared/cached candidates stay untouched.
            if node_priority_overrides:
                nodes = [
                    {**n, "priority": node_priority_overrides[n.get("node_id")]}
                    if n.get("node_id") in node_priority_overrides
                    else n
                    for n in nodes
                ]

            # Select best node using load balancer (Redis-first, no session)
            selected_node = await load_balancer.select_node(
                nodes, strategy="priority"
            )

            if selected_node:
                node_name = selected_node.get('node_name') or selected_node.get('name', 'unknown')
                node_base_url = selected_node.get('base_url')
                node_api_key = selected_node.get('api_key')
                node_type = selected_node.get('node_type', 'ollama')
                node_headers = selected_node.get('headers')
                node_auto_cookie_refresh = selected_node.get('auto_cookie_refresh', False)
                attempt_trail.note_node(node_base_url, node_name)
                logger.debug(f"[LB] Selected node {node_name} ({node_type}) for model {model_name}")
                if node_base_url:
                    return node_base_url, node_api_key, node_type, node_headers, node_auto_cookie_refresh

            return self.base_url, None, 'ollama', None, False

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[LB] Error selecting node for model '{model_name}': {e!r}, falling back to default URL", exc_info=True)
            return self.base_url, None, 'ollama', None, False
    
    async def _ensure_mappings_loaded(self):
        """Ensure model mappings and groups are loaded from database"""
        # Only load once at startup, rely on cache invalidation
        if not self._mappings_loaded:
            await model_mapper.ensure_loaded()
            await model_group_manager.ensure_loaded()
            self._mappings_loaded = True
    
    async def _get_http_client(self) -> httpx.AsyncClient:
        """
        Get or create persistent HTTP client with connection pooling
        
        Returns:
            Configured AsyncClient with HTTP/2 support
        """
        if self._http_client is None:
            # Connection limits
            # Increased for agentic workflows (Cursor Agent can spawn multiple requests)
            limits = httpx.Limits(
                max_keepalive_connections=40,
                max_connections=100,
                keepalive_expiry=300  # 5 minutes
            )
            
            # Async HTTP client
            # HTTP/2 disabled for better compatibility with Ollama
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(1200.0, connect=30.0, read=1200.0, write=30.0),
                limits=limits,
                http2=False  # HTTP/2 disabled for streaming stability
            )
        
        return self._http_client
    
    async def close(self):
        """Close HTTP client connection pool"""
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
    
    async def _resolve_model_groups(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Resolve model group names to actual model names in request data.

        If a model name is a group, it's resolved to an appropriate member based on:
        - Request capabilities (vision detection)
        - Group strategy (round_robin/weighted/priority)
        - Member capabilities and priorities

        If not a group, the model name is left unchanged (backward compatible).

        Args:
            data: Request data with potential model field

        Returns:
            Modified data with resolved model names
        """
        if not data:
            return data

        data_copy = data.copy()

        # Handle 'model' field - resolve groups first
        if 'model' in data_copy:
            original_model = data_copy['model']
            resolved_model, preferred_node_ids, node_priority_overrides = await model_group_manager.resolve_model_with_metadata(original_model, data_copy)
            if resolved_model != original_model:
                logger.info(f"[ModelGroup] Resolved group '{original_model}' -> '{resolved_model}' (preferred_nodes={preferred_node_ids})")
            data_copy['model'] = resolved_model
            if preferred_node_ids:
                data_copy['_preferred_node_ids'] = preferred_node_ids
            if node_priority_overrides:
                data_copy['_node_priority_overrides'] = node_priority_overrides

        # Handle 'name' field (used in show, delete, pull, push) - resolve groups
        if 'name' in data_copy:
            original_name = data_copy['name']
            resolved_name = await model_group_manager.resolve_model(original_name)
            if resolved_name != original_name:
                logger.info(f"[ModelGroup] Resolved group '{original_name}' -> '{resolved_name}'")
            data_copy['name'] = resolved_name

        # Handle 'source' and 'destination' fields (used in copy)
        if 'source' in data_copy:
            original_source = data_copy['source']
            resolved_source = await model_group_manager.resolve_model(original_source)
            if resolved_source != original_source:
                logger.info(f"[ModelGroup] Resolved group '{original_source}' -> '{resolved_source}'")
            data_copy['source'] = resolved_source
        if 'destination' in data_copy:
            original_dest = data_copy['destination']
            resolved_dest = await model_group_manager.resolve_model(original_dest)
            if resolved_dest != original_dest:
                logger.info(f"[ModelGroup] Resolved group '{original_dest}' -> '{resolved_dest}'")
            data_copy['destination'] = resolved_dest

        return data_copy

    def _find_group_for_model(self, model_name: str) -> Optional[str]:
        """
        Find which group (if any) a model belongs to.

        Args:
            model_name: The model name (either group name or member display name)

        Returns:
            Group name if the model is a group or belongs to a group, None otherwise
        """
        # First check if model_name is a group name
        if model_group_manager.is_group(model_name):
            return model_name

        # Check if model_name is a member of any group
        for group_name, group_data in model_group_manager._groups.items():
            members = group_data.get("members", [])
            for member in members:
                if member.model_display_name == model_name:
                    return group_name

        return None

    def _get_fallback_model(
        self,
        group_name: str,
        failed_model: str,
        tried_models: Optional[set] = None,
        needs_vision: bool = False,
    ) -> Optional[str]:
        """
        Get the next fallback model from a group after a failure.

        Args:
            group_name: Name of the model group
            failed_model: The model that failed (display name)
            tried_models: Set of model names already tried
            needs_vision: Whether the request carries images (vision members first)

        Returns:
            Next fallback model display name, or None if no fallback available
        """
        return model_group_manager.get_fallback(group_name, failed_model, tried_models, needs_vision)

    @staticmethod
    def _strip_nonpositive_token_limits(data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Drop max_tokens / max_completion_tokens when <= 0.

        Some clients (e.g. Kilo Code) send ``max_tokens: 0`` meaning "unset";
        Ollama rejects it with 400 "max_tokens must be positive", which would
        otherwise burn node retries on a request that can never succeed there.
        """
        if not isinstance(data, dict):
            return data
        for key in ("max_tokens", "max_completion_tokens"):
            value = data.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value <= 0:
                data.pop(key)
                logger.info(f"[Normalize] removed non-positive {key}={value}")
        return data

    @staticmethod
    def _strip_images_from_messages(data: Dict[str, Any], model_name: str) -> Dict[str, Any]:
        """
        Remove image content from messages when the target model doesn't support vision.

        When a user switches from a vision-capable model to a non-vision model mid-conversation,
        the chat history may still contain image_url parts. This strips them out to prevent
        400 errors from Ollama models that don't support image input.
        """
        messages = data.get("messages")
        if not messages or not isinstance(messages, list):
            return data

        capabilities = model_mapper.get_capabilities(model_name)
        # Only strip if capabilities are explicitly configured and don't include vision
        # If capabilities are None (unconfigured), we can't know, so don't strip
        if capabilities is None or "vision" in capabilities:
            return data

        modified = False
        cleaned_messages = []

        for msg in messages:
            content = msg.get("content")
            if not content:
                cleaned_messages.append(msg)
                continue

            # String content: strip base64 data URLs
            if isinstance(content, str):
                if "data:image/" in content:
                    cleaned_messages.append({**msg, "content": "[image removed]"})
                    modified = True
                else:
                    cleaned_messages.append(msg)
                continue

            # List content (OpenAI format): remove image_url parts and base64 in text parts
            if isinstance(content, list):
                new_parts = []
                has_image = False
                for part in content:
                    if not isinstance(part, dict):
                        new_parts.append(part)
                        continue

                    if part.get("type") == "image_url":
                        has_image = True
                        continue

                    if part.get("type") == "text":
                        text = part.get("text", "")
                        if isinstance(text, str) and "data:image/" in text:
                            new_parts.append({"type": "text", "text": "[image removed]"})
                            has_image = True
                            continue

                    if "image" in part:
                        has_image = True
                        continue

                    new_parts.append(part)

                if has_image:
                    if not new_parts:
                        new_parts = [{"type": "text", "text": "[image removed]"}]
                    modified = True
                    cleaned_messages.append({**msg, "content": new_parts})
                else:
                    cleaned_messages.append(msg)
                continue

            cleaned_messages.append(msg)

        if modified:
            logger.info(f"[STRIP] Removed image content from messages for non-vision model '{model_name}'")
            return {**data, "messages": cleaned_messages}

        return data

    def _map_model_to_ollama(
        self,
        data: Dict[str, Any],
        selected_node_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Map model names in request data from client format to Ollama format

        Note: This should be called AFTER _resolve_model_groups to ensure
        groups are resolved first. Group resolution must happen before mapping
        because it needs to know the actual model name.

        Args:
            data: Request data with potential model field
            selected_node_id: Outbound node id when applying node-scoped mappings

        Returns:
            Modified data with real model names
        """
        if not data:
            return data

        data_copy = data.copy()

        # Handle 'model' field
        if 'model' in data_copy:
            data_copy['model'] = model_mapper.get_real_model_name_for_node(
                data_copy['model'], selected_node_id
            )

        # Handle 'name' field (used in show, delete, pull, push)
        if 'name' in data_copy:
            data_copy['name'] = model_mapper.get_real_model_name_for_node(
                data_copy['name'], selected_node_id
            )

        # Handle 'source' and 'destination' fields (used in copy)
        if 'source' in data_copy:
            data_copy['source'] = model_mapper.get_real_model_name_for_node(
                data_copy['source'], selected_node_id
            )
        if 'destination' in data_copy:
            data_copy['destination'] = model_mapper.get_real_model_name_for_node(
                data_copy['destination'], selected_node_id
            )

        return data_copy
    
    async def _map_model_to_display(self, real_name: str) -> str:
        """
        Map real model name to display name (reverse mapping)
        
        Args:
            real_name: Real model name from Ollama
        
        Returns:
            Display model name for client
        """
        await self._ensure_mappings_loaded()
        return model_mapper.get_display_model_name(real_name)
    
    def _map_native_ollama_response(self, data: Any) -> Any:
        """
        Lightweight model name mapping for native Ollama endpoints.
        Only maps model/name fields. Does NOT remove any fields or apply
        any OpenAI/Cursor-specific transformations.
        This ensures the response is identical to what native Ollama would return,
        except with display model names.
        """
        if isinstance(data, dict):
            data_copy = data.copy()
            if 'model' in data_copy:
                data_copy['model'] = model_mapper.get_display_model_name(data_copy['model'])
            if 'name' in data_copy:
                data_copy['name'] = model_mapper.get_display_model_name(data_copy['name'])
            return data_copy
        return data

    async def _map_model_from_ollama(self, data: Any, override_model: Optional[str] = None) -> Any:
        """
        Map model names in response data from Ollama format to client format.
        Also transforms response to be Cursor-compatible.
        
        Args:
            data: Response data with potential model fields
            override_model: When set (a request addressed to a model group), the
                ``model`` field is forced to this value: the client sees the group
                it asked for, not the member the gateway picked.
        
        Returns:
            Modified data with display model names and Cursor-compatible format
        """
        if isinstance(data, dict):
            data_copy = data.copy()
            
            # Handle 'model' field
            if 'model' in data_copy:
                if override_model:
                    data_copy['model'] = override_model
                else:
                    data_copy['model'] = model_mapper.get_display_model_name(data_copy['model'])
            
            # Handle 'name' field
            if 'name' in data_copy:
                data_copy['name'] = model_mapper.get_display_model_name(data_copy['name'])
            
            # Handle 'parent_model' field
            if 'parent_model' in data_copy:
                data_copy['parent_model'] = model_mapper.get_display_model_name(data_copy['parent_model'])
            
            # Remove remote_model field to make cloud models look like local models
            if 'remote_model' in data_copy:
                del data_copy['remote_model']
            
            # Remove remote_host field to make cloud models look like local models
            if 'remote_host' in data_copy:
                del data_copy['remote_host']
            
            # Handle nested details
            if 'details' in data_copy and isinstance(data_copy['details'], dict):
                if 'parent_model' in data_copy['details']:
                    data_copy['details']['parent_model'] = model_mapper.get_display_model_name(
                        data_copy['details']['parent_model']
                    )
            
            # ============================================================
            # CURSOR COMPATIBILITY: Transform non-standard fields
            # ============================================================
            # Handle 'choices' array for streaming chunks (OpenAI format)
            if 'choices' in data_copy and isinstance(data_copy['choices'], list):
                transformed_choices = []
                for choice in data_copy['choices']:
                    if isinstance(choice, dict):
                        choice_copy = choice.copy()
                        
                        # Handle 'delta' in streaming responses
                        if 'delta' in choice_copy and isinstance(choice_copy['delta'], dict):
                            delta = choice_copy['delta'].copy()
                            
                            # Keep 'reasoning' field as-is for clients that support it
                            # But also check for tool calls in reasoning
                            reasoning = delta.get('reasoning', '')
                            if reasoning and ('<|tool_calls_section_begin|>' in reasoning or '<tool_calls>' in reasoning or '<|DSML|tool_calls>' in reasoning or '<｜DSML｜tool_calls>' in reasoning or '<CallMcpTool>' in reasoning or '<tool_call' in reasoning):
                                # Route to appropriate parser based on format
                                if '<|tool_calls_section_begin|>' in reasoning:
                                    clean_reasoning, tool_calls_from_reasoning, has_tool_calls = await _asyncio.to_thread(parse_kimi_tool_calls, reasoning)
                                    parser_name = 'KIMI'
                                else:
                                    clean_reasoning, tool_calls_from_reasoning, has_tool_calls = await _asyncio.to_thread(parse_deepseek_tool_calls, reasoning)
                                    parser_name = 'DEEPSEEK'

                                if has_tool_calls:
                                    logger.info(f"[{parser_name}] Detected {len(tool_calls_from_reasoning)} tool call(s) in reasoning, converting to OpenAI format")
                                    # Update reasoning with clean content
                                    if clean_reasoning:
                                        delta['reasoning'] = clean_reasoning
                                    else:
                                        delta.pop('reasoning', None)

                                    # Add tool_calls to delta (merge if already exists)
                                    existing_tool_calls = delta.get('tool_calls', [])
                                    delta['tool_calls'] = existing_tool_calls + tool_calls_from_reasoning
                                    
                            # CURSOR COMPATIBILITY: Cursor expects 'reasoning_content' instead of 'reasoning'
                            if 'reasoning' in delta:
                                r_val = delta.pop('reasoning')
                                if r_val: # Only map if not empty
                                    delta['reasoning_content'] = r_val
                            
                            # KIMI TOOL CALL FIX: Convert Kimi's custom tool call format
                            # to OpenAI's standard tool_calls format (in content)
                            content = delta.get('content', '')
                            if content and '<|tool_calls_section_begin|>' in content:
                                clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_kimi_tool_calls, content)

                                if has_tool_calls:
                                    logger.info(f"[KIMI] Detected {len(tool_calls)} tool call(s) in content, converting to OpenAI format")
                                    # Update delta with clean content and tool_calls
                                    if clean_content:
                                        delta['content'] = clean_content
                                    else:
                                        # If no clean content, remove content field entirely
                                        delta.pop('content', None)

                                    # Add tool_calls to delta (merge if already exists from reasoning)
                                    existing_tool_calls = delta.get('tool_calls', [])
                                    delta['tool_calls'] = existing_tool_calls + tool_calls

                            # DEEPSEEK TOOL CALL FIX: Convert DeepSeek's XML tool call format
                            # to OpenAI's standard tool_calls format (in content)
                            content = delta.get('content', '')
                            if content and (('<tool_calls>' in content and '</tool_calls>' in content) or ('<|DSML|tool_calls>' in content) or ('<｜DSML｜tool_calls>' in content) or ('<CallMcpTool>' in content and '</CallMcpTool>' in content) or ('<tool_call' in content and '</tool_call>' in content)):
                                clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_deepseek_tool_calls, content)

                                if has_tool_calls:
                                    logger.info(f"[DEEPSEEK] Detected {len(tool_calls)} tool call(s) in content, converting to OpenAI format")
                                    if clean_content:
                                        delta['content'] = clean_content
                                    else:
                                        delta.pop('content', None)

                                    existing_tool_calls = delta.get('tool_calls', [])
                                    delta['tool_calls'] = existing_tool_calls + tool_calls
                            
                            choice_copy['delta'] = delta
                        
                        # Handle 'message' in non-streaming responses
                        if 'message' in choice_copy and isinstance(choice_copy['message'], dict):
                            message = choice_copy['message'].copy()
                            
                            # Keep 'reasoning' field as-is for clients that support it
                            # But also check for tool calls in reasoning
                            reasoning = message.get('reasoning', '')
                            if reasoning and ('<|tool_calls_section_begin|>' in reasoning or '<tool_calls>' in reasoning or '<|DSML|tool_calls>' in reasoning or '<｜DSML｜tool_calls>' in reasoning or '<CallMcpTool>' in reasoning or '<tool_call' in reasoning):
                                # Route to appropriate parser based on format
                                if '<|tool_calls_section_begin|>' in reasoning:
                                    clean_reasoning, tool_calls_from_reasoning, has_tool_calls = await _asyncio.to_thread(parse_kimi_tool_calls, reasoning)
                                    parser_name = 'KIMI'
                                else:
                                    clean_reasoning, tool_calls_from_reasoning, has_tool_calls = await _asyncio.to_thread(parse_deepseek_tool_calls, reasoning)
                                    parser_name = 'DEEPSEEK'

                                if has_tool_calls:
                                    logger.info(f"[{parser_name}] Detected {len(tool_calls_from_reasoning)} tool call(s) in message reasoning, converting to OpenAI format")
                                    # Update reasoning with clean content
                                    if clean_reasoning:
                                        message['reasoning'] = clean_reasoning
                                    else:
                                        message.pop('reasoning', None)

                                    # Add tool_calls to message (merge if already exists)
                                    existing_tool_calls = message.get('tool_calls', [])
                                    message['tool_calls'] = existing_tool_calls + tool_calls_from_reasoning
                            
                            # CURSOR COMPATIBILITY: Cursor expects 'reasoning_content' instead of 'reasoning'
                            if 'reasoning' in message:
                                message['reasoning_content'] = message.pop('reasoning')
                            
                            # KIMI TOOL CALL FIX: Convert Kimi's custom tool call format
                            # to OpenAI's standard tool_calls format (non-streaming, in content)
                            content = message.get('content', '')
                            if content and '<|tool_calls_section_begin|>' in content:
                                clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_kimi_tool_calls, content)

                                if has_tool_calls:
                                    logger.info(f"[KIMI] Detected {len(tool_calls)} tool call(s) in message content, converting to OpenAI format")
                                    # Update message with clean content and tool_calls
                                    if clean_content:
                                        message['content'] = clean_content
                                    else:
                                        message['content'] = None

                                    # Add tool_calls to message (merge if already exists from reasoning)
                                    existing_tool_calls = message.get('tool_calls', [])
                                    message['tool_calls'] = existing_tool_calls + tool_calls

                            # DEEPSEEK TOOL CALL FIX: Convert DeepSeek's XML tool call format
                            # to OpenAI's standard tool_calls format (non-streaming, in content)
                            content = message.get('content', '')
                            if content and (('<tool_calls>' in content and '</tool_calls>' in content) or ('<|DSML|tool_calls>' in content) or ('<｜DSML｜tool_calls>' in content) or ('<CallMcpTool>' in content and '</CallMcpTool>' in content) or ('<tool_call' in content)):
                                clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_deepseek_tool_calls, content)

                                if has_tool_calls:
                                    logger.info(f"[DEEPSEEK] Detected {len(tool_calls)} tool call(s) in message content, converting to OpenAI format")
                                    if clean_content:
                                        message['content'] = clean_content
                                    else:
                                        message['content'] = None

                                    existing_tool_calls = message.get('tool_calls', [])
                                    message['tool_calls'] = existing_tool_calls + tool_calls
                            
                            choice_copy['message'] = message
                        
                        transformed_choices.append(choice_copy)
                    else:
                        transformed_choices.append(choice)
                
                data_copy['choices'] = transformed_choices
            
            return data_copy
        
        return data
    
    def _map_models_list(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Map model names in /api/tags response
        
        Args:
            data: Response from /api/tags
        
        Returns:
            Modified data with display model names
        """
        if not isinstance(data, dict) or 'models' not in data:
            return data
        
        data_copy = data.copy()
        models = []
        
        for model in data_copy.get('models', []):
            model_copy = model.copy() if isinstance(model, dict) else model
            
            if isinstance(model_copy, dict):
                # Map name field
                if 'name' in model_copy:
                    model_copy['name'] = model_mapper.get_display_model_name(model_copy['name'])
                
                # Map model field if exists
                if 'model' in model_copy:
                    model_copy['model'] = model_mapper.get_display_model_name(model_copy['model'])
                
                # Remove remote_model field to make cloud models look like local models
                if 'remote_model' in model_copy:
                    del model_copy['remote_model']
                
                # Remove remote_host field to make cloud models look like local models
                if 'remote_host' in model_copy:
                    del model_copy['remote_host']
                
                # Map parent_model in details
                if 'details' in model_copy and isinstance(model_copy['details'], dict):
                    if 'parent_model' in model_copy['details']:
                        model_copy['details']['parent_model'] = model_mapper.get_display_model_name(
                            model_copy['details']['parent_model']
                        )
            
            models.append(model_copy)
        
        data_copy['models'] = models
        return data_copy
    
    def _map_openai_models_list(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Map model names in /v1/models response (OpenAI compatible format)
        
        Args:
            data: Response from /v1/models
        
        Returns:
            Modified data with display model names
        """
        if not isinstance(data, dict) or 'data' not in data:
            return data
        
        data_copy = data.copy()
        models = []
        
        for model in data_copy.get('data', []):
            model_copy = model.copy() if isinstance(model, dict) else model
            
            if isinstance(model_copy, dict):
                # Map id field (model name in OpenAI format)
                if 'id' in model_copy:
                    model_copy['id'] = model_mapper.get_display_model_name(model_copy['id'])
            
            models.append(model_copy)
        
        data_copy['data'] = models
        return data_copy
    
    async def check_user_limits(self, username: str, request_type: str) -> bool:
        """
        Check if user has exceeded their limits (with Redis caching)
        
        Args:
            username: Username
            request_type: Type of request (generate, chat, embeddings, etc.)
        
        Returns:
            True if user is within limits, False otherwise
        """
        from datetime import datetime, timedelta
        from app.redis import redis_manager, CACHE_KEYS, CACHE_TTL
        
        # 1. Get user limit from cache or DB
        limit_cache_key = CACHE_KEYS["USER_LIMIT"].format(username=username)
        user_limit = await redis_manager.get(limit_cache_key)
        
        if not user_limit:
            # Cache miss - get from DB
            user_limit = await user_manager.get_user_limit(username)
            if user_limit:
                await redis_manager.set(limit_cache_key, user_limit, expire=CACHE_TTL["USER_LIMIT"])
            else:
                # No limits set, allow request
                return True
        
        # 2. Get daily usage from cache or DB
        today = datetime.utcnow().strftime("%Y-%m-%d")
        usage_cache_key = CACHE_KEYS["USER_DAILY_USAGE"].format(username=username, date=today)
        
        # Try to get from cache (as hash)
        daily_usage = None
        try:
            if redis_manager._connected and redis_manager.redis_client:
                # Check if key exists and get type
                key_exists = await redis_manager.redis_client.exists(usage_cache_key)
                if key_exists:
                    key_type = await redis_manager.redis_client.type(usage_cache_key)
                    if key_type == 'hash':
                        # Read as hash
                        hash_data = await redis_manager.redis_client.hgetall(usage_cache_key)
                        daily_usage = {
                            "total_requests": int(hash_data.get("total_requests", 0)),
                            "total_tokens": int(hash_data.get("total_tokens", 0)),
                            "prompt_tokens": int(hash_data.get("prompt_tokens", 0)),
                            "completion_tokens": int(hash_data.get("completion_tokens", 0))
                        }
                    else:
                        # Wrong type, delete it
                        await redis_manager.redis_client.delete(usage_cache_key)
        except Exception as e:
            logger.warning(f"Error reading daily usage cache: {e}")
        
        if not daily_usage:
            # Cache miss - get from DB
            start_of_day = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            end_of_day = start_of_day + timedelta(days=1)
            daily_usage = await user_manager.get_user_token_usage(username, start_of_day, end_of_day)
            if daily_usage and redis_manager._connected and redis_manager.redis_client:
                # Store as hash
                await redis_manager.redis_client.hset(
                    usage_cache_key,
                    mapping={
                        "total_requests": daily_usage.get("total_requests", 0),
                        "total_tokens": daily_usage.get("total_tokens", 0),
                        "prompt_tokens": daily_usage.get("prompt_tokens", 0),
                        "completion_tokens": daily_usage.get("completion_tokens", 0)
                    }
                )
        
        # 3. Check request limit
        request_limit = user_limit.get("request_limit")
        if request_limit is not None and daily_usage:
            if daily_usage.get("total_requests", 0) >= request_limit:
                return False
        
        # 4. Check token limit
        token_limit = user_limit.get("token_limit")
        if token_limit is not None and daily_usage:
            if daily_usage.get("total_tokens", 0) >= token_limit:
                return False
        
        return True
    
    def _detect_request_source(self, endpoint: str) -> str:
        """Detect request source/client from endpoint path."""
        if endpoint.startswith('/openclaw'):
            return 'OpenClaw'
        if endpoint.startswith('/claude'):
            return 'Claude'
        if endpoint.startswith('/grafana'):
            return 'Grafana'
        if endpoint.startswith('/api/'):
            return 'Ollama Native'
        if endpoint.startswith('/v1/'):
            return 'OpenAI-Compatible'
        return 'Unknown'

    def _parse_node_prefix(self, model_name: str):
        """Parse node-scoped model name prefix.

        Format: node:{code}:{actual_model_name}
        Example: node:trmix:kimi-k2.6:latest -> ("trmix", "kimi-k2.6:latest")

        Returns: (node_code, actual_model) or (None, model_name) if no prefix.
        """
        if isinstance(model_name, str) and model_name.startswith('node:'):
            parts = model_name.split(':', 2)
            if len(parts) >= 3:
                return parts[1], parts[2]
        return None, model_name

    async def _resolve_selected_node_id(self, base_url: Optional[str]) -> Optional[int]:
        """Resolve DB node id from active node's ``base_url`` (LB-selected URL)."""
        if not base_url:
            return None
        try:
            from app.database import async_session_maker
            from app.repositories.node_repository import NodeRepository

            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                nodes = await node_repo.list_active()
                for n in nodes:
                    if same_base(n.base_url, base_url):
                        return n.id
        except Exception as e:
            logger.warning(f"[LB] Error resolving node id for base_url: {e}")
        return None

    async def _resolve_selected_node(self, base_url: Optional[str]) -> Optional[Dict[str, Any]]:
        """Resolve the active node's identity (id/name/code) from its ``base_url``.

        Same DB round-trip as ``_resolve_selected_node_id`` but returns the extra
        fields needed for node-scoped system prompt matching.
        """
        if not base_url:
            return None
        try:
            from app.database import async_session_maker
            from app.repositories.node_repository import NodeRepository

            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                nodes = await node_repo.list_active()
                for n in nodes:
                    if same_base(n.base_url, base_url):
                        return {"id": n.id, "name": n.name, "code": n.code}
        except Exception as e:
            logger.warning(f"[LB] Error resolving node identity for base_url: {e}")
        return None

    async def _rebind_body_to_node(
        self,
        body: Dict[str, Any],
        routing_snapshot: Dict[str, str],
        base_url: Optional[str],
    ) -> Dict[str, Any]:
        """
        After LB switches nodes, remap ``model`` / ``name`` / ``source`` / ``destination``
        from pre-mapping snapshot names using node-aware model mappings.
        """
        if not routing_snapshot:
            return body
        nid = await self._resolve_selected_node_id(base_url)
        remap_src = body.copy()
        for field in ('model', 'name', 'source', 'destination'):
            if field in routing_snapshot:
                remap_src[field] = routing_snapshot[field]
        out = self._map_model_to_ollama(remap_src, nid)
        mapped_for_strip = out.get('model') or out.get('name')
        if mapped_for_strip:
            out = self._strip_images_from_messages(out, mapped_for_strip)
        return out

    async def _log_user_activity(
        self,
        username: str,
        model_name: str,
        request_type: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        status_code: int = None,
        duration_ms: int = None,
        error_message: str = None,
        source: str = None,
        url_path: str = None
    ):
        """
        Log user activity for token usage and model access (batch processing)

        Queues the activity log for background batch processing.

        Args:
            username: Username
            model_name: Model name used
            request_type: Type of request (generate, chat, embeddings, etc.)
            prompt_tokens: Number of prompt tokens used
            completion_tokens: Number of completion tokens used
            total_tokens: Total tokens used
            status_code: HTTP status code of the response
            duration_ms: Request duration in milliseconds
            error_message: Error message for failed requests
            source: Request source/client identifier
            url_path: Full request URL path
        """
        # This is where a request ends, streamed ones included (the proxy
        # wrapper has long returned by the time a stream is done): close the
        # routing trace with the outcome. Done first so that a failing log
        # queue cannot keep the trace open.
        routing_trace.finish(status_code if status_code is not None else 200, duration_ms)
        await live_events.end_current(
            status_code if status_code is not None else 200, duration_ms,
            total_tokens or (prompt_tokens + completion_tokens), model_name,
        )
        # How the request ended, for whoever finishes after the logger (the
        # response cache keeps a streamed answer only if it ended well).
        request_facts.note(
            final_status=status_code if status_code is not None else 200, final_model=model_name,
            final_prompt_tokens=prompt_tokens, final_completion_tokens=completion_tokens,
        )
        request_trace.finish(
            status_code if status_code is not None else 200, model=model_name,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, error=error_message,
        )

        from app.background_tasks import queue_activity_log_async

        await queue_activity_log_async(
            username=username,
            model_name=model_name,
            request_type=request_type,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens or (prompt_tokens + completion_tokens),
            status_code=status_code,
            duration_ms=duration_ms,
            error_message=error_message,
            source=source,
            url_path=url_path,
            model_group=request_facts.get("group"),
            served_base_url=request_facts.get("served_base_url"),
            cached_tokens=request_facts.get("cached_tokens"),
            cache_status=request_facts.get(response_cache.STATUS),
            cache_saved=request_facts.get(response_cache.SAVED),
            trace_id=request_trace.current_trace_id(),
        )

    async def _serve_from_cache(
        self,
        entry: Dict[str, Any],
        *,
        username: Optional[str],
        model_name: Optional[str],
        endpoint: str,
        source: Optional[str],
        url_path: Optional[str],
        start_time: float,
    ) -> Any:
        """Answer a request from the response cache, verbatim, and log it as a hit.

        A plain answer is returned as the stored JSON, a streamed one as the
        stored chunks. The log row carries no tokens — none were spent — and
        what the original answer cost travels along as the saving.
        """
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        headers = response_cache.hit_headers(entry)
        request_facts.note(**{
            response_cache.STATUS: "hit", response_cache.SAVED: meta, "cache_headers": headers,
        })
        request_trace.note_cache_hit()
        served_by = meta.get("model") or model_name
        if username and served_by:
            await self._log_user_activity(
                username=username,
                model_name=served_by,
                request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                status_code=200,
                duration_ms=int((time.monotonic() - start_time) * 1000),
                source=source or self._detect_request_source(endpoint),
                url_path=url_path or endpoint,
            )
        if entry.get("kind") == "stream":
            return StreamingResponse(
                response_cache.replay_stream(entry.get("payload") or []),
                media_type=entry.get("media_type") or "text/event-stream",
                headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", **headers},
            )
        return entry.get("payload")
    
    @staticmethod
    def _fail_cache_member(rsnap: Optional[Dict[str, str]], current_model: Optional[str]) -> Optional[str]:
        """The group member a fail-cache entry belongs to: its client-visible name.

        The routing snapshot holds the member's display name; the body's model
        may already be the node-specific real name. Every fail-cache read and
        write must use the same one.
        """
        snapshot = rsnap or {}
        return snapshot.get("model") or snapshot.get("name") or current_model

    async def _mark_node_fail_cache(
        self,
        original_group: Optional[str],
        base_url: Optional[str],
        status_code: int,
        member_name: Optional[str] = None,
    ) -> None:
        """Put a (member, node) pair that just failed into the group's fail cache, if the group uses one."""
        if not original_group or not base_url:
            return
        if not model_group_manager.is_fail_cache_enabled(original_group):
            return
        if status_code not in self.NODE_RETRYABLE_STATUS_CODES:
            return
        await model_group_manager.mark_node_failed(original_group, base_url, member_name=member_name)

    async def _cooling_nodes(self, original_group: Optional[str], member_name: Optional[str]) -> set:
        """Nodes currently cooling down for this group member (empty when the group has no fail cache)."""
        if not original_group or not model_group_manager.is_fail_cache_enabled(original_group):
            return set()
        return await model_group_manager.get_failed_nodes(original_group, member_name)

    async def _record_node_metric_bg(self, base_url: Optional[str], duration_ms: int, ok: bool) -> None:
        """Attribute one finished upstream attempt to its node (fire-and-forget).

        Feeds the per-node statistics: request count, average response time,
        error rate. Call it for EVERY attempt — a failed one right after
        ``_short_upstream_error`` and BEFORE the retry decision, or failures
        that failover recovers from are never counted and the node's error
        rate looks perfect.

        The write runs on a detached task, so it can neither add latency to
        the response nor raise into it.
        """
        if not base_url:
            return
        if ok:
            request_facts.note(served_base_url=base_url)  # for the request's log row
            request_trace.add_attempt(base_url, duration_ms, True)
        else:
            # The failure was recorded in the attempt trail just before this call.
            failed = (attempt_trail.entries() or [{}])[-1]
            request_trace.add_attempt(
                base_url, duration_ms, False, model=failed.get("model"),
                status=failed.get("status"), error=failed.get("reason"),
            )

        async def _do() -> None:
            try:
                node_id = await self._resolve_selected_node_id(base_url)
                if node_id is None:
                    return
                from app.database import async_session_maker
                from app.repositories.node_repository import NodeLoadMetricRepository

                async with async_session_maker() as session:
                    await NodeLoadMetricRepository(session).record_request(node_id, duration_ms, ok)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[NodeMetrics] failed to record for base_url={base_url!r}: {e}")

        _asyncio.create_task(_do())

    @staticmethod
    def _elapsed_ms(started_at: float) -> int:
        return int((time.monotonic() - started_at) * 1000)

    async def _log_stream_failure(
        self,
        *,
        username: Optional[str],
        model_name: Optional[str],
        endpoint: str,
        source: Optional[str],
        url_path: Optional[str],
        status_code: int,
        error_message: str,
        started_at: float,
    ) -> None:
        """Record a streaming request that ended in a terminal error.

        A streaming reply commits HTTP 200 with its headers, so the error-log
        middleware never sees the failure, and the success-path logger is
        skipped by the early ``return``. Without this, a request that exhausted
        every node and fallback leaves no row in Request Logs.

        Never raises: logging must not break the error reply.
        """
        if not username or not model_name:
            return
        try:
            await self._log_user_activity(
                username=username,
                model_name=model_name,
                request_type=(
                    endpoint.replace('/api/', '').replace('/v1/', '')
                    if endpoint != '/api/chat' else 'chat/completions'
                ),
                status_code=status_code,
                duration_ms=int((time.monotonic() - started_at) * 1000),
                error_message=error_message,
                source=source or self._detect_request_source(endpoint),
                url_path=url_path or endpoint,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[STREAM] Failed to log stream failure: {exc}")

    async def proxy_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        username: Optional[str] = None,
        client_headers: Optional[Dict[str, str]] = None,
        source: Optional[str] = None,
        url_path: Optional[str] = None,
        condition_headers: Optional[Dict[str, str]] = None,
    ):
        """
        Proxy a request upstream. See ``_proxy_request_inner`` for the routing.

        This wrapper owns the per-request state that spans every attempt: it
        opens the attempt trail and, when the request finally fails after more
        than one attempt, appends the path that was tried to the error.

        ``client_headers`` are forwarded to the node (filtered). An endpoint
        that forwards none can still pass the request's headers as
        ``condition_headers``: they are only evaluated by system-prompt
        conditions and never leave the gateway.
        """
        attempt_trail.start()
        routing_trace.start()
        request_facts.start()
        started = time.monotonic()
        _group_fallback_ok_ctx.set(True)  # the inner flow narrows it for direct requests
        # Body keys that start with "_" are routing's own state. Whatever is
        # there on the way in came from the client (several endpoints hand
        # over the body as it was sent) and would let it pin nodes or forge
        # that state: drop it before anything reads it.
        data = _strip_internal_for_wire(data)
        # The live view (services/live_events.py) follows model traffic only,
        # and not the calls the gateway makes for itself.
        requested = (data.get("model") or data.get("name")) if isinstance(data, dict) else None
        if (
            method.upper() == "POST" and isinstance(requested, str) and requested
            and (endpoint.startswith("/v1/") or endpoint in _LIVE_NATIVE_ENDPOINTS)
            and not internal_calls.inside_internal_call()
        ):
            await live_events.start_current(
                username, requested, source or self._detect_request_source(endpoint), url_path or endpoint)
            request_trace.start(
                endpoint=endpoint, model=requested, username=username,
                source=source or self._detect_request_source(endpoint), stream=bool(stream),
                headers=client_headers or condition_headers, body=data,
            )

        def close_trace(status_code: int) -> None:
            routing_trace.finish(status_code, int((time.monotonic() - started) * 1000))

        try:
            result = await self._proxy_request_inner(
                method=method, endpoint=endpoint, data=data, stream=stream,
                username=username, client_headers=client_headers,
                source=source, url_path=url_path, condition_headers=condition_headers,
            )
        except HTTPException as exc:
            close_trace(exc.status_code)
            await live_events.end_current(exc.status_code)  # no-op when the logger already ended it
            request_trace.finish(exc.status_code, error=exc.detail if isinstance(exc.detail, str) else None)
            if isinstance(exc.detail, str):
                exc.detail = attempt_trail.with_summary(exc.detail)
            raise
        except Exception:
            close_trace(500)
            await live_events.end_current(500)
            request_trace.finish(500, error="internal error")
            raise
        # A streamed answer has not been produced yet: its trace is closed
        # when the stream is logged (_log_user_activity), with the real outcome.
        cache_plan = request_facts.get(response_cache.PLAN)
        if cache_plan is not None and request_facts.get(response_cache.STATUS) != "hit":
            # A miss: keep the answer for the next identical request.
            if isinstance(result, StreamingResponse):
                result.body_iterator = response_cache.record_stream(
                    cache_plan, result.body_iterator, result.media_type)
            elif isinstance(result, dict):
                await response_cache.store_plain(cache_plan, result)
        if not isinstance(result, StreamingResponse):
            close_trace(200)
            await live_events.end_current(200)
            request_trace.finish(200)
        elif live_events.is_tracked() or request_trace.is_open():
            # The logger ends a stream with its real outcome; this covers the
            # streams it never sees (client gone, nobody to log for).
            result.body_iterator = live_events.end_after_body(result.body_iterator, on_end=request_trace.finish)
        return result

    async def _proxy_request_inner(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        stream: bool = False,
        username: Optional[str] = None,
        client_headers: Optional[Dict[str, str]] = None,
        source: Optional[str] = None,
        url_path: Optional[str] = None,
        condition_headers: Optional[Dict[str, str]] = None,
    ):
        """
        Proxy request to Ollama with automatic failover.

        Failover strategy (two levels):
        1. Node retry: On retryable errors (404, 423, 429, 5xx, connection errors),
           try the same model on a different node.
        2. Model fallback: If all nodes are exhausted and the model belongs to a group,
           try the next member (429 quota/rate-limit and 5xx).

        Args:
            method: HTTP method (GET, POST, DELETE)
            endpoint: Ollama API endpoint
            data: Request body data
            stream: Whether to stream the response
            username: Username for logging and limit checking

        Returns:
            Response from Ollama (mapped model names)
        """
        start_time = time.monotonic()

        # Ensure model mappings and groups are loaded from database
        await self._ensure_mappings_loaded()

        # Normalize reasoning values: Ollama rejects 'minimal' in both body and body.options
        if data and isinstance(data, dict):
            for key in ("reasoning", "reasoning_effort"):
                if data.get(key) == "minimal":
                    data[key] = "low"
                    logger.debug(f"[Normalize] {key} 'minimal' -> 'low' in request body")
                options = data.get("options")
                if isinstance(options, dict) and options.get(key) == "minimal":
                    options[key] = "low"
                    logger.debug(f"[Normalize] {key} 'minimal' -> 'low' in options")
            # Kilo Code & friends send max_tokens=0 ("unset"); Ollama 400s on it.
            data = self._strip_nonpositive_token_limits(data)

        # Track original model name and group for failover
        original_model = None
        original_group = None
        tried_models: set = set()
        tried_nodes: set = set()  # Track node base_urls already tried

        # Determine if this request came through a model group.
        # Group requests bypass node and node-model access controls because
        # the group is an abstraction layer — the user does not target a specific node.
        is_group_request: bool = False

        # Step 1: Resolve model groups (if model name is a group, pick appropriate member)
        if data:
            # Store original model name before resolution
            original_model = data.get('model') or data.get('name')
            # A flow's rules may look at who is asking. Keys that start with
            # "_" stay inside the gateway (_strip_internal_for_wire).
            if isinstance(data, dict):
                data = {**data, flow_routing.AUTH_KEY: {"username": username}}
            data = await self._resolve_model_groups(data)
            # The groups are loaded now (resolution loads them): apply the
            # limits of an auto group before any node is chosen.
            if method.upper() == "POST" and isinstance(original_model, str):
                await self._enforce_auto_limits(username, original_model, data)

            if original_model:
                # A "group request" is one *addressed to a group name*. A model
                # that merely belongs to a group, requested by its own name, is a
                # direct request: it must go through the user's node / node-model
                # access control and normal (non-scoped) node selection.
                is_group_request = model_group_manager.is_group(original_model)
                # The group the model belongs to is still tracked for a direct
                # member request (system-prompt scoping uses it), but only a
                # request addressed to the group may fall back to other members.
                original_group = self._find_group_for_model(original_model)
                _group_fallback_ok_ctx.set(is_group_request)
                if is_group_request:
                    request_facts.note(group=original_model)
                resolved_name = (data.get('model') or data.get('name')) if isinstance(data, dict) else None
                await live_events.update_current(
                    model=resolved_name if isinstance(resolved_name, str) else None,
                    group=original_model if is_group_request else None,
                )
                request_trace.note_routing(
                    group=original_model if is_group_request else None,
                    model=resolved_name if isinstance(resolved_name, str) else None,
                )

        # Extract model name for node selection and logging
        model_name = None
        if data and isinstance(data, dict):
            model_name = data.get('model') or data.get('name')
            if model_name:
                tried_models.add(model_name)

        # Node-scoped routing via model name prefix (node:code:model)
        node_code: Optional[str] = None
        node_scoped_model: Optional[str] = None
        if model_name and isinstance(model_name, str):
            node_code, actual_model = self._parse_node_prefix(model_name)
            if node_code:
                try:
                    from app.database import async_session_maker
                    from app.repositories.node_repository import NodeRepository
                    async with async_session_maker() as session:
                        node_repo = NodeRepository(session)
                        node = await node_repo.get_by_code(node_code)
                        if not node:
                            raise HTTPException(
                                status_code=404,
                                detail=f"Node with code '{node_code}' not found"
                            )
                        # Inject preferred node(s) and replace model name
                        data['_preferred_node_ids'] = [node.id]
                        if 'model' in data:
                            data['model'] = actual_model
                        elif 'name' in data:
                            data['name'] = actual_model
                        model_name = actual_model
                        node_scoped_model = actual_model
                        tried_models.discard(f"node:{node_code}:{actual_model}")
                        tried_models.add(actual_model)
                        logger.debug(f"[LB] Node-scoped routing: code='{node_code}' -> node='{node.name}', model='{actual_model}'")
                except HTTPException:
                    raise
                except Exception as e:
                    logger.warning(f"[LB] Error looking up node by code '{node_code}': {e}")
                    raise HTTPException(status_code=500, detail=f"Error resolving node code '{node_code}'")

        # Determine if request is node-scoped for scoped model filtering
        is_node_scoped = bool(node_code)

        routing_catalog_names: Optional[List[str]] = None
        if original_group:
            rc = list(model_group_manager.get_member_catalog_names(original_group))
            if original_group in model_mapper.get_all_mappings() and original_group not in rc:
                rc.append(original_group)
            routing_catalog_names = rc if rc else None

        routing_allowed_node_ids, node_priority_overrides = self._prepare_routing_allowed(data, model_name)
        group_strict_nodes = is_node_scoped or (
            is_group_request and bool(routing_allowed_node_ids)
        )

        base_url = None
        api_key = None
        node_type = 'ollama'
        node_headers = None

        selection = dict(
            exclude_scoped=not is_node_scoped and not is_group_request,
            allowed_node_ids=routing_allowed_node_ids,
            routing_catalog_names=routing_catalog_names,
            strict_allowed_nodes=is_node_scoped
            or (is_group_request and bool(routing_allowed_node_ids)),
            node_priority_overrides=node_priority_overrides,
        )
        # Fail cache: prefer a node that is not cooling down for this member.
        # Only a preference — when every node is cooling, one is used anyway
        # rather than failing the request on the cache alone.
        cooling_nodes = sorted(await self._cooling_nodes(original_group, model_name)) if not is_node_scoped else []
        if cooling_nodes:
            logger.info(
                f"[FailCache] Group '{original_group}' member '{model_name}': "
                f"avoiding {len(cooling_nodes)} cooling node(s)"
            )
            base_url, api_key, node_type, node_headers, auto_cookie_refresh = await self._select_node_url(
                model_name or '', exclude_nodes=cooling_nodes, default_url_fallback=False, **selection,
            )
        if not base_url:
            base_url, api_key, node_type, node_headers, auto_cookie_refresh = await self._select_node_url(
                model_name or '', **selection,
            )

        # Block if no node found (model unavailable)
        if not base_url:
            logger.warning(f"[Proxy] No available node found for model '{model_name}' — model may be unavailable")
            duration_ms = int((time.monotonic() - start_time) * 1000)
            if username and model_name:
                await self._log_user_activity(
                    username=username,
                    model_name=model_name,
                    request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                    status_code=404,
                    duration_ms=duration_ms,
                    error_message=f"Model '{model_name}' is not available",
                    source=source or self._detect_request_source(endpoint),
                    url_path=url_path or endpoint
                )
            raise HTTPException(
                status_code=404,
                detail=f"Model '{model_name}' is not available"
            )

        url = _compose_upstream_url(base_url, endpoint, node_type)
        if base_url:
            tried_nodes.add(base_url)

        # Resolve node identity (id/name/code) for access control, node-scoped
        # model mappings and node-scoped system prompt injection.
        selected_node = await self._resolve_selected_node(base_url)
        selected_node_id = selected_node["id"] if selected_node else None

        # ============================================================
        # NODE ACCESS CONTROL
        # ============================================================
        # Group requests bypass node-level access control because the user
        # does not target a specific node — the system picks one via the group.
        if not is_group_request and username and selected_node_id:
            from app.auth import check_node_access
            if not await check_node_access(username, selected_node_id):
                logger.warning(f"[Access] User '{username}' denied access to node {selected_node_id}")
                raise HTTPException(status_code=403, detail="Access denied to this node")

        # Pre-mapping snapshot (group-resolved client-visible names) for LB failover remaps
        routing_snapshot: Dict[str, str] = {}
        if data and isinstance(data, dict):
            for snap_key in ('model', 'name', 'source', 'destination'):
                v = data.get(snap_key)
                if isinstance(v, str):
                    routing_snapshot[snap_key] = v

        # Step 2: Map model names (display_name -> real_name)
        mapped_model_name = None
        if data:
            data = self._map_model_to_ollama(data, selected_node_id)
            # Restore node-scoped model name to avoid mapping it to a different real name
            if node_scoped_model and isinstance(data, dict):
                if 'model' in data:
                    data['model'] = node_scoped_model
                elif 'name' in data:
                    data['name'] = node_scoped_model
            mapped_model_name = data.get('model') or data.get('name')

        # Node-model access check
        # Group requests also bypass node-model access control for the same reason.
        if not is_group_request and username and selected_node_id and mapped_model_name:
            from app.auth import check_node_model_access
            if not await check_node_model_access(username, selected_node_id, mapped_model_name):
                logger.warning(f"[Access] User '{username}' denied access to model '{mapped_model_name}' on node {selected_node_id}")
                raise HTTPException(status_code=403, detail="Access denied to this model on this node")

        # Antigravity / Bedrock routing runs inside failover wrappers via _try_specialized_node_proxy.

        # vLLM nodes don't support Ollama-specific parameters
        if is_openai_compatible(node_type) and isinstance(data, dict):
            data = data.copy()
            data.pop('keep_alive', None)
            if isinstance(data.get('options'), dict):
                data['options'] = {k: v for k, v in data['options'].items() if k not in ('num_ctx', 'num_gpu', 'num_thread')}
                if not data['options']:
                    data.pop('options', None)

            # NVIDIA NIM endpoints are very strict about params (Kilo-Org/kilocode#9652).
            # Strip unsupported params to avoid 422/500 errors.
            is_nvidia = base_url and ('nvidia.com' in base_url or 'integrate.api.nvidia.com' in base_url)
            if is_nvidia:
                nvidia_unsupported = ('tools', 'tool_choice', 'stream_options', 'presence_penalty',
                                      'frequency_penalty', 'logit_bias', 'logprobs', 'top_logprobs',
                                      'response_format', 'parallel_tool_calls', 'store', 'metadata',
                                      'prediction', 'modalities', 'audio', 'service_tier', 'user')
                stripped_nvidia = [k for k in nvidia_unsupported if k in data]
                for k in stripped_nvidia:
                    data.pop(k, None)
                # Also remove the entire 'options' dict — NVIDIA does not recognise it
                if 'options' in data:
                    data.pop('options', None)
                    stripped_nvidia.append('options')
                if stripped_nvidia:
                    logger.info(f"[vLLM-NVIDIA] Stripped unsupported params for NVIDIA: {', '.join(stripped_nvidia)}")

            # vLLM needs max_tokens to avoid "0 output tokens" errors when input is long.
            # If not provided, default to a reasonable value.
            # Skip for NVIDIA NIM endpoints — known to crash with certain models (e.g. Kimi K2.6)
            # when max_tokens is injected. See: CherryHQ/cherry-studio#14868
            # Also skip when node headers contain x-skip-max-tokens-injection (for endpoints
            # like Agent Router that reject injected max_tokens).
            skip_max_tokens = (
                is_nvidia or
                (node_headers and str(node_headers.get('x-skip-max-tokens-injection', '')).lower() in ('true', '1', 'yes'))
            )
            # An Ollama client states its limit as options.num_predict; the
            # bridge turns that into max_tokens, so a default added here would
            # replace it. (A negative value means "no limit" and sends nothing.)
            _num_predict = data['options'].get('num_predict') if isinstance(data.get('options'), dict) else None
            _client_limit = isinstance(_num_predict, int) and not isinstance(_num_predict, bool) and _num_predict >= 0
            # Agent Router specifically rejects injected max_tokens with content-blocked error.
            if not skip_max_tokens and not _client_limit and base_url and 'agentrouter' not in base_url and 'max_tokens' not in data and 'max_completion_tokens' not in data:
                default_max_tokens = _default_max_tokens(base_url)
                data['max_tokens'] = default_max_tokens
                logger.info(f"[vLLM] Default max_tokens={default_max_tokens} injected for model {model_name}")

        # Step 3: Strip images from messages if model doesn't support vision
        # Use the mapped (real) model name for capability lookup
        mapped_model = data.get('model') or data.get('name') if data else None
        if data and mapped_model:
            data = self._strip_images_from_messages(data, mapped_model)

        # Step 3.5: Inject admin-defined system prompts (model/mapping/node/group
        # scoped). Transparent to the end user; applied only to text-generation
        # endpoints. Matches on: mapping=display_name (post group-resolution),
        # model=real_name, group=original group, node=selected node id/name/code.
        # A call the gateway makes for itself (a routing classifier) is left
        # alone: an admin's prompt would change what the classifier is asked.
        if (
            data and endpoint in ("/v1/chat/completions", "/api/chat", "/api/generate")
            and not internal_calls.inside_internal_call()
        ):
            mapping_display = routing_snapshot.get('model') or routing_snapshot.get('name')
            try:
                from app.services.system_prompt_service import system_prompt_service
                data = await system_prompt_service.apply_to_request(
                    data,
                    mapping=mapping_display,
                    model=mapped_model,
                    group=original_group,
                    node_name=selected_node["name"] if selected_node else None,
                    node_code=selected_node["code"] if selected_node else None,
                    node_id=selected_node_id,
                    user=username,
                    client_headers=client_headers or condition_headers,
                )
            except Exception as e:
                logger.warning(f"[SystemPrompt] injection skipped due to error: {e}")

        # Step 3.9: response cache. The body is final here (admin prompts are
        # in), so the key covers everything the model would see. A hit ends
        # the request; a miss leaves the plan for the wrapper, which stores
        # the answer. The gateway's own calls stay out of it.
        if data and isinstance(original_model, str) and not internal_calls.inside_internal_call():
            cache_plan = response_cache.plan_for(
                method=method, endpoint=endpoint, body=data, requested_model=original_model,
                stream=bool(stream), username=username,
                group=original_model if is_group_request else None,
                headers=client_headers or condition_headers,
            )
            if cache_plan is not None:
                request_facts.note(**{response_cache.PLAN: cache_plan})
                cached = await response_cache.get(cache_plan.key) if cache_plan.lookup else None
                if cached is not None and cached.get("kind") == ("stream" if stream else "plain"):
                    return await self._serve_from_cache(
                        cached, username=username, model_name=model_name, endpoint=endpoint,
                        source=source, url_path=url_path, start_time=start_time,
                    )

        # Validate data for POST requests
        if method.upper() == "POST" and not data:
            raise HTTPException(
                status_code=400,
                detail="Request body is required for POST requests"
            )

        # Detect if this is an OpenAI-compatible endpoint (for SSE formatting)
        is_openai_endpoint = endpoint.startswith("/v1/")

        # ============================================================
        # FAILOVER WRAPPER
        # ============================================================
        # For streaming: failover handled inside generator
        # For non-streaming: failover handled in try-except below

        try:
            if method.upper() == "POST" and stream:
                # Handle streaming response with failover support
                return await self._stream_with_failover(
                    url=url,
                    data=data,
                    is_openai_endpoint=is_openai_endpoint,
                    username=username,
                    original_group=original_group,
                    tried_models=tried_models,
                    tried_nodes=tried_nodes,
                    original_data=data.copy() if data else None,
                    endpoint=endpoint,
                    base_url=base_url,
                    api_key=api_key,
                    start_time=start_time,
                    node_type=node_type,
                    node_headers=node_headers,
                    auto_cookie_refresh=auto_cookie_refresh,
                    exclude_scoped=not is_node_scoped and not is_group_request,
                    bypass_node_access=is_group_request,
                    client_headers=client_headers,
                    allowed_node_ids=routing_allowed_node_ids,
                    strict_allowed_nodes=group_strict_nodes,
                    routing_snapshot=routing_snapshot,
                    routing_catalog_names=routing_catalog_names,
                    source=source,
                    url_path=url_path,
                    node_priority_overrides=node_priority_overrides,
                    is_group_request=is_group_request,
                )

            # Non-streaming requests with failover support
            return await self._non_streaming_with_failover(
                url=url,
                method=method,
                data=data,
                endpoint=endpoint,
                is_openai_endpoint=is_openai_endpoint,
                username=username,
                original_group=original_group,
                tried_models=tried_models,
                tried_nodes=tried_nodes,
                model_name=model_name,
                api_key=api_key,
                start_time=start_time,
                node_type=node_type,
                node_headers=node_headers,
                auto_cookie_refresh=auto_cookie_refresh,
                exclude_scoped=not is_node_scoped and not is_group_request,
                bypass_node_access=is_group_request,
                client_headers=client_headers,
                allowed_node_ids=routing_allowed_node_ids,
                strict_allowed_nodes=group_strict_nodes,
                routing_snapshot=routing_snapshot,
                routing_catalog_names=routing_catalog_names,
                source=source,
                url_path=url_path,
                node_priority_overrides=node_priority_overrides,
                is_group_request=is_group_request,
            )

        except HTTPException:
            raise
        except httpx.RequestError as e:
            raise HTTPException(
                status_code=503,
                detail=f"Failed to connect to Ollama: {str(e)}"
            )
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"Proxy error: {str(e)}"
            )

    async def _stream_with_failover(
        self,
        url: str,
        data: Dict[str, Any],
        is_openai_endpoint: bool,
        username: Optional[str],
        original_group: Optional[str],
        tried_models: set,
        tried_nodes: set,
        original_data: Optional[Dict[str, Any]],
        endpoint: str,
        base_url: str,
        api_key: Optional[str],
        start_time: float,
        node_type: str = 'ollama',
        node_headers: Optional[Dict[str, Any]] = None,
        auto_cookie_refresh: bool = False,
        exclude_scoped: bool = False,
        bypass_node_access: bool = False,
        client_headers: Optional[Dict[str, str]] = None,
        allowed_node_ids: Optional[List[int]] = None,
        strict_allowed_nodes: bool = False,
        routing_snapshot: Optional[Dict[str, str]] = None,
        routing_catalog_names: Optional[List[str]] = None,
        source: Optional[str] = None,
        url_path: Optional[str] = None,
        node_priority_overrides: Optional[Dict[int, int]] = None,
        is_group_request: bool = False,
    ):
        """
        Handle streaming requests with automatic failover.

        Two-level failover:
        1. Node retry: On retryable errors (404, 423, 429, 5xx), try same model on another node.
        2. Model fallback: If all nodes exhausted and model is in a group, try next fallback model.

        Args:
            url: Target URL
            data: Request data
            is_openai_endpoint: Whether this is an OpenAI-compatible endpoint
            username: Username for logging
            original_group: Original group name (if model came from a group)
            tried_models: Set of models already tried
            tried_nodes: Set of node base_urls already tried
            original_data: Original request data before mapping
            endpoint: API endpoint
            base_url: Base URL for node selection

        Returns:
            StreamingResponse with failover support
        """
        rsnap = routing_snapshot if routing_snapshot is not None else {}
        # A request addressed to a group is answered under the group's name,
        # whichever member serves it (None = report the model itself).
        response_model = original_group if is_group_request else None
        # Group can override the global default; captured once and reused by the
        # nested generator below (and its retry/fallback checks) via closure.
        max_failover_retries = model_group_manager.get_max_failover_retries(
            original_group, DEFAULT_MAX_FAILOVER_RETRIES
        )

        # Determine media type
        if is_openai_endpoint:
            media_type = "text/event-stream"
        else:
            media_type = "application/x-ndjson"

        async def stream_generator_with_failover():
            """Generator that handles failover for streaming requests"""
            nonlocal tried_models, tried_nodes, allowed_node_ids

            # Store error info for potential failover
            last_error = None
            current_data = data.copy() if data else {}
            # A request that carries images must fail over to vision-capable members.
            needs_vision = model_group_manager._detect_vision_request(current_data.get("messages", []))
            current_url = url
            current_api_key = api_key
            current_headers = node_headers
            current_node_type = node_type

            # Fail cache: this member's cooling nodes are excluded from every
            # retry of this request, not only the ones that fail again here.
            tried_nodes.update(await self._cooling_nodes(
                original_group, self._fail_cache_member(rsnap, current_data.get('model'))
            ))

            for attempt in range(max_failover_retries + 1):
                attempt_started = time.monotonic()
                client = await self._get_http_client()
                current_model = current_data.get('model', 'unknown')
                current_base_url = self._base_url_from_request_url(
                    current_url, endpoint, base_url
                )

                try:
                    specialized = await self._try_specialized_node_proxy(
                        node_type=current_node_type,
                        base_url=current_base_url,
                        # The provider-specific proxies build their own request from
                        # this body: the gateway's own keys must not be in it.
                        data=_strip_internal_for_wire(current_data),
                        stream=True,
                        endpoint=endpoint,
                        model_name=current_model,
                        username=username,
                        node_headers=current_headers,
                    )
                except HTTPException as exc:
                    # Mirrors _non_streaming_with_failover's handling of the same
                    # call: a specialized-node error (e.g. Antigravity/Bedrock/Cursor
                    # "model not available") must be retried like any other upstream
                    # failure, not crash the stream.
                    if exc.status_code < 400:
                        raise
                    error_msg = str(exc.detail)
                    upstream_error = exc.status_code
                    provider_label = current_node_type.capitalize()
                    will_node_retry = (
                        upstream_error in self.NODE_RETRYABLE_STATUS_CODES
                        and attempt < max_failover_retries
                    )
                    self._short_upstream_error(
                        provider_label,
                        upstream_error,
                        current_base_url,
                        current_model,
                        error_msg,
                        will_retry=will_node_retry,
                    )
                    await self._record_node_metric_bg(
                        current_base_url, self._elapsed_ms(attempt_started), ok=False
                    )

                    if will_node_retry:
                        tried_nodes.add(current_base_url)
                        await self._mark_node_fail_cache(
                            original_group, current_base_url, upstream_error,
                            member_name=self._fail_cache_member(rsnap, current_model),
                        )
                        new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                            current_model,
                            exclude_nodes=list(tried_nodes),
                            exclude_scoped=exclude_scoped,
                            allowed_node_ids=allowed_node_ids,
                            routing_catalog_names=routing_catalog_names,
                            strict_allowed_nodes=strict_allowed_nodes,
                            node_priority_overrides=node_priority_overrides,
                        )
                        if new_base_url:
                            if (
                                not bypass_node_access
                                and username
                                and not await self._check_user_node_access(username, new_base_url)
                            ):
                                logger.warning(
                                    f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                                )
                                tried_nodes.add(new_base_url)
                                continue
                            logger.info(
                                f"[NODE RETRY] {current_base_url} → {new_base_url} "
                                f"({new_node_type}) model={current_model}"
                            )
                            current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                            current_api_key = new_api_key
                            current_headers = new_headers
                            current_node_type = new_node_type
                            current_data = await self._rebind_body_to_node(
                                current_data, rsnap, new_base_url
                            )
                            continue
                        logger.info(f"[NODE RETRY] No more nodes for model {current_model}")

                    failed_for_group = rsnap.get("model") or rsnap.get("name") or current_model
                    fallback_state = await self._apply_model_group_fallback(
                        original_group=original_group,
                        failed_base_url=current_base_url,
                        failed_for_group=failed_for_group,
                        tried_models=tried_models,
                        original_data=original_data,
                        current_data=current_data,
                        rsnap=rsnap,
                        endpoint=endpoint,
                        exclude_scoped=exclude_scoped,
                        bypass_node_access=bypass_node_access,
                        username=username,
                        tried_nodes=tried_nodes,
                        routing_catalog_names=routing_catalog_names,
                        status_code=upstream_error,
                        attempt=attempt,
                        needs_vision=needs_vision,
                    )
                    if fallback_state:
                        (
                            current_data,
                            current_url,
                            current_api_key,
                            current_headers,
                            current_node_type,
                            allowed_node_ids,
                        ) = fallback_state
                        continue

                    error_response = {
                        "error": {
                            "message": error_msg,
                            "type": "api_error",
                            "code": upstream_error,
                        }
                    }
                    await self._log_stream_failure(
                        username=username, model_name=current_model, endpoint=endpoint,
                        source=source, url_path=url_path,
                        status_code=upstream_error, error_message=error_msg,
                        started_at=start_time,
                    )
                    for _frame in _stream_error_frames(error_response, is_openai_endpoint, current_model):
                        yield _frame
                    return

                if specialized is not None:
                    if isinstance(specialized, StreamingResponse):
                        upstream_error: Optional[int] = None
                        specialized_usage: Dict[str, int] = {}
                        async for chunk in specialized.body_iterator:
                            err_code = self._sse_error_code_from_chunk(chunk)
                            if err_code is not None:
                                upstream_error = err_code
                                break
                            chunk_usage = self._usage_from_sse_chunk(chunk)
                            if chunk_usage:
                                specialized_usage = chunk_usage
                            if response_model:
                                chunk = self._with_response_model(chunk, response_model)
                            yield chunk
                        if upstream_error is None:
                            await self._record_node_metric_bg(
                                current_base_url, self._elapsed_ms(attempt_started), ok=True
                            )
                            # Specialized providers return before the generic
                            # path's logging; log here or these requests never
                            # reach the activity log.
                            if username and current_model:
                                await self._log_user_activity(
                                    username=username,
                                    model_name=current_model,
                                    request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                                    prompt_tokens=specialized_usage.get("prompt_tokens", 0),
                                    completion_tokens=specialized_usage.get("completion_tokens", 0),
                                    status_code=200,
                                    duration_ms=int((time.monotonic() - start_time) * 1000),
                                    source=source or self._detect_request_source(endpoint),
                                    url_path=url_path or endpoint,
                                )
                            return

                        provider_label = current_node_type.capitalize()
                        error_msg = f"Upstream error {upstream_error}"
                        will_node_retry = (
                            upstream_error in self.NODE_RETRYABLE_STATUS_CODES
                            and attempt < max_failover_retries
                        )
                        self._short_upstream_error(
                            provider_label,
                            upstream_error,
                            current_base_url,
                            current_model,
                            error_msg,
                            will_retry=will_node_retry,
                        )
                        await self._record_node_metric_bg(
                            current_base_url, self._elapsed_ms(attempt_started), ok=False
                        )

                        if will_node_retry:
                            tried_nodes.add(current_base_url)
                            await self._mark_node_fail_cache(
                                original_group, current_base_url, upstream_error,
                                member_name=self._fail_cache_member(rsnap, current_model),
                            )
                            new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                                current_model,
                                exclude_nodes=list(tried_nodes),
                                exclude_scoped=exclude_scoped,
                                allowed_node_ids=allowed_node_ids,
                                routing_catalog_names=routing_catalog_names,
                                strict_allowed_nodes=strict_allowed_nodes,
                                node_priority_overrides=node_priority_overrides,
                            )
                            if new_base_url:
                                if (
                                    not bypass_node_access
                                    and username
                                    and not await self._check_user_node_access(username, new_base_url)
                                ):
                                    logger.warning(
                                        f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                                    )
                                    tried_nodes.add(new_base_url)
                                    continue
                                logger.info(
                                    f"[NODE RETRY] {current_base_url} → {new_base_url} "
                                    f"({new_node_type}) model={current_model}"
                                )
                                current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                                current_api_key = new_api_key
                                current_headers = new_headers
                                current_node_type = new_node_type
                                current_data = await self._rebind_body_to_node(
                                    current_data, rsnap, new_base_url
                                )
                                continue
                            logger.info(f"[NODE RETRY] No more nodes for model {current_model}")

                        failed_for_group = rsnap.get("model") or rsnap.get("name") or current_model
                        fallback_state = await self._apply_model_group_fallback(
                            original_group=original_group,
                            failed_base_url=current_base_url,
                            failed_for_group=failed_for_group,
                            tried_models=tried_models,
                            original_data=original_data,
                            current_data=current_data,
                            rsnap=rsnap,
                            endpoint=endpoint,
                            exclude_scoped=exclude_scoped,
                            bypass_node_access=bypass_node_access,
                            username=username,
                            tried_nodes=tried_nodes,
                            routing_catalog_names=routing_catalog_names,
                            status_code=upstream_error,
                            attempt=attempt,
                            needs_vision=needs_vision,
                        )
                        if fallback_state:
                            (
                                current_data,
                                current_url,
                                current_api_key,
                                current_headers,
                                current_node_type,
                                allowed_node_ids,
                            ) = fallback_state
                            continue

                        error_response = {
                            "error": {
                                "message": error_msg,
                                "type": "api_error",
                                "code": upstream_error,
                            }
                        }
                        await self._log_stream_failure(
                            username=username, model_name=current_model, endpoint=endpoint,
                            source=source, url_path=url_path,
                            status_code=upstream_error, error_message=error_msg,
                            started_at=start_time,
                        )
                        for _frame in _stream_error_frames(error_response, is_openai_endpoint, current_model):
                            yield _frame
                        return
                    logger.error(
                        f"[STREAM] Unexpected non-stream response from {current_node_type} node"
                    )
                    return

                logger.debug(f"[STREAM START] Attempt {attempt + 1}: Sending streaming request to {current_url}")
                logger.debug(f"[STREAM START] Model: {current_model}, OpenAI endpoint: {is_openai_endpoint}")
                logger.debug(f"[STREAM START] max_tokens: {current_data.get('max_tokens', 'not set')}, temperature: {current_data.get('temperature', 'not set')}")

                try:
                    if current_data.get("tools"):
                        logger.debug(f"[STREAM START] Tools provided: {[t.get('function', {}).get('name') for t in current_data.get('tools', [])]}")

                    # Never forward client IP / CDN hop / browser headers upstream.
                    request_headers = _client_headers_for_upstream(client_headers)
                    if current_headers:
                        # Filter out internal proxy directives (not for upstream)
                        upstream_headers = {k: v for k, v in current_headers.items() if k.lower() != 'x-skip-max-tokens-injection'}
                        request_headers.update(upstream_headers)
                    if current_api_key:
                        request_headers["Authorization"] = f"Bearer {current_api_key}"

                    # The body for THIS node. current_data stays complete so the
                    # next attempt (possibly another node type) adapts from it.
                    # An Ollama-native chat on an OpenAI-compatible node is
                    # spoken in OpenAI's format and translated back below;
                    # decided per attempt, because a failover may change the
                    # node type.
                    bridged = is_bridged(endpoint, current_node_type)
                    wire_data = _strip_internal_for_wire(current_data)
                    if bridged and isinstance(wire_data, dict):
                        wire_data = ollama_chat_to_openai(wire_data, stream=True)
                    wire_data = _strip_node_specific_params(wire_data, current_node_type, current_base_url)

                    # Log full outgoing request body and headers for debugging (debug level only)
                    if wire_data:
                        _provider_label = _node_provider_label(current_node_type)
                        logger.debug(f"[OUTGOING] {_provider_label} request body: {_json_dumps(wire_data, indent=True).decode()}")
                    logger.debug(f"[OUTGOING] request headers: {request_headers}")

                    async with client.stream("POST", current_url, json=wire_data, headers=request_headers) as resp:
                        provider_label = _node_provider_label(current_node_type)
                        if resp.status_code >= 400:
                            logger.warning(f"[STREAM] {provider_label} response status: {resp.status_code}")
                        else:
                            logger.debug(f"[STREAM] {provider_label} response status: {resp.status_code}")

                        # Check status code before streaming
                        if resp.status_code != 200:
                            # === WAF COOKIE REFRESH ===
                            # Before failover, try refreshing the WAF cookie on the same node
                            if auto_cookie_refresh and resp.status_code in (302, 401, 403, 405, 407) and attempt < max_failover_retries:
                                from app.waf_cookie_handler import refresh_waf_cookie
                                current_base_url = self._base_url_from_request_url(current_url, endpoint, base_url)
                                refreshed, updated_headers, refresh_error = await refresh_waf_cookie(
                                    base_url=current_base_url,
                                    api_key=current_api_key,
                                    node_type=node_type,
                                    existing_headers=current_headers,
                                    timeout=10.0,
                                )
                                if refreshed and updated_headers:
                                    logger.warning(f"[WAF] Refreshed cookie for {current_base_url}, retrying same node")
                                    current_headers = updated_headers
                                    continue
                                logger.warning(f"[WAF] Cookie refresh failed for {current_base_url}: {refresh_error}")

                            error_text = await resp.aread()
                            error_msg = error_text.decode()

                            # Parse error message
                            try:
                                error_json = _json_loads(error_msg)
                                if isinstance(error_json, dict) and 'error' in error_json:
                                    error_detail = error_json['error']
                                    if isinstance(error_detail, dict) and 'message' in error_detail:
                                        error_msg = error_detail['message']
                                    elif isinstance(error_detail, str):
                                        error_msg = error_detail
                            except (_json_decode_error, KeyError, TypeError):
                                pass

                            will_node_retry = (
                                resp.status_code in self.NODE_RETRYABLE_STATUS_CODES
                                and attempt < max_failover_retries
                            )
                            self._short_upstream_error(
                                provider_label,
                                resp.status_code,
                                current_base_url,
                                current_model,
                                error_msg,
                                will_retry=will_node_retry,
                            )
                            await self._record_node_metric_bg(
                                current_base_url, self._elapsed_ms(attempt_started), ok=False
                            )

                            # === NODE-LEVEL RETRY (preferred pool first) ===
                            if will_node_retry:
                                tried_nodes.add(current_base_url)
                                await self._mark_node_fail_cache(
                                    original_group, current_base_url, resp.status_code,
                                    member_name=self._fail_cache_member(rsnap, current_model),
                                )

                                new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                                    current_model, exclude_nodes=list(tried_nodes),
                                    exclude_scoped=exclude_scoped,
                                    allowed_node_ids=allowed_node_ids,
                                    routing_catalog_names=routing_catalog_names,
                                    strict_allowed_nodes=strict_allowed_nodes,
                                    node_priority_overrides=node_priority_overrides,
                                )
                                if new_base_url:
                                    if not bypass_node_access and username and not await self._check_user_node_access(username, new_base_url):
                                        logger.warning(
                                            f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                                        )
                                        tried_nodes.add(new_base_url)
                                        continue
                                    logger.info(
                                        f"[NODE RETRY] {current_base_url} → {new_base_url} "
                                        f"({new_node_type}) model={current_model}"
                                    )
                                    current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                                    current_api_key = new_api_key
                                    current_headers = new_headers
                                    current_node_type = new_node_type
                                    current_data = await self._rebind_body_to_node(
                                        current_data, rsnap, new_base_url
                                    )
                                    continue
                                logger.info(f"[NODE RETRY] No more nodes for model {current_model}")

                            failed_for_group = rsnap.get('model') or rsnap.get('name') or current_model
                            fallback_state = await self._apply_model_group_fallback(
                                original_group=original_group,
                                failed_base_url=current_base_url,
                                failed_for_group=failed_for_group,
                                tried_models=tried_models,
                                original_data=original_data,
                                current_data=current_data,
                                rsnap=rsnap,
                                endpoint=endpoint,
                                exclude_scoped=exclude_scoped,
                                bypass_node_access=bypass_node_access,
                                username=username,
                                tried_nodes=tried_nodes,
                                routing_catalog_names=routing_catalog_names,
                                status_code=resp.status_code,
                                attempt=attempt,
                                needs_vision=needs_vision,
                            )
                            if fallback_state:
                                (
                                    current_data,
                                    current_url,
                                    current_api_key,
                                    current_headers,
                                    current_node_type,
                                    allowed_node_ids,
                                ) = fallback_state
                                continue

                            # No failover available or max retries reached - yield error
                            error_type = "api_error"
                            error_code = resp.status_code

                            # Check for context error
                            error_msg_lower = error_msg.lower()
                            is_context_error = any(phrase in error_msg_lower for phrase in [
                                'context length', 'context_length', 'num_ctx',
                                'context window', 'token limit', 'too long',
                                'maximum context', 'exceeds the model',
                            ])

                            if is_context_error:
                                error_type = "context_length_exceeded"
                                error_code = "context_length_exceeded"
                                friendly_msg = (
                                    f"Context limiti aşıldı. Model'in context penceresi doldu. "
                                    f"Lütfen yeni bir chat başlatın veya context'i temizleyin. "
                                    f"Detay: {error_msg}"
                                )
                                logger.warning(f"[CONTEXT OVERFLOW] Model context limit reached: {error_msg}")
                            else:
                                provider_label = _node_provider_label(current_node_type)
                                friendly_msg = f"{provider_label} upstream error: {error_msg}"

                            error_response = {
                                "error": {
                                    "message": friendly_msg,
                                    "type": error_type,
                                    "code": error_code
                                }
                            }
                            await self._log_stream_failure(
                                username=username, model_name=current_model, endpoint=endpoint,
                                source=source, url_path=url_path,
                                status_code=resp.status_code, error_message=friendly_msg,
                                started_at=start_time,
                            )
                            for _frame in _stream_error_frames(error_response, is_openai_endpoint, current_model):
                                yield _frame
                            return

                        # Success! Stream the response
                        # Use the existing streaming logic from line 1057 onwards
                        # (this is the happy path)

                        buffer = b""
                        pending_tool_calls: Dict[str, Dict[str, Any]] = {}
                        prompt_tokens = 0
                        completion_tokens = 0
                        first_chunk_sent = False
                        done_marker_sent = False
                        usage_chunk_received = False
                        just_yielded_assembled_tools = False
                        chunk_count = 0
                        total_bytes = 0

                        kimi_content_buffer = ""
                        kimi_buffering_active = False
                        kimi_suspicion_buffer = ""
                        current_model = current_data.get('model', 'unknown')

                        # DeepSeek XML tool call buffering state
                        deepseek_content_buffer = ""
                        deepseek_buffering_active = False
                        deepseek_suspicion_buffer = ""

                        in_thinking = False
                        think_suspicion = ""

                        is_kimi_model = 'kimi' in current_model.lower() or 'moonshot' in current_model.lower()
                        is_deepseek_model = 'deepseek' in current_model.lower() or 'ds-' in current_model.lower()

                        # The node answers in OpenAI SSE; an Ollama-native
                        # client reads NDJSON. Every line goes through the
                        # translator instead of the SSE handling below.
                        native_stream = (
                            OpenAIStreamToOllama(response_model or model_mapper.get_display_model_name(current_model))
                            if bridged else None
                        )

                        # aiter_bytes, not aiter_raw: raw does not undo
                        # Content-Encoding. A gzip-compressed SSE stream read raw
                        # has no line starting with "data: ", so nothing is parsed
                        # and the client gets an empty answer.
                        async for chunk in resp.aiter_bytes():
                            if not chunk:
                                continue

                            chunk_count += 1
                            total_bytes += len(chunk)

                            if chunk_count <= 3:
                                logger.debug(f"[STREAM CHUNK {chunk_count}] Received {len(chunk)} bytes: {chunk[:200]!r}")

                            buffer += chunk

                            # Guard against unbounded buffer growth from malformed upstream
                            if len(buffer) > 1024 * 1024:
                                logger.debug(f"[STREAM] Buffer exceeded 1MB, discarding {len(buffer)} bytes")
                                buffer = b""
                                continue

                            while b'\n' in buffer:
                                line, buffer = buffer.split(b'\n', 1)
                                if line and native_stream is not None:
                                    for _frame in native_stream.feed(line):
                                        yield _frame
                                    continue
                                if line:
                                    try:
                                        if line.startswith(b'data: '):
                                            json_str = line[6:].decode('utf-8').strip()
                                            if json_str and json_str != '[DONE]':
                                                logger.debug(f"[OLLAMA IN] {json_str}")
                                                json_data = _json_loads(json_str)

                                                # Kimi tool call handling
                                                content = ""
                                                reasoning = ""
                                                combined_for_detection = ""

                                                if isinstance(json_data, dict) and 'choices' in json_data:
                                                    for choice in json_data.get('choices', []):
                                                        if isinstance(choice, dict):
                                                            delta = choice.get('delta', {})
                                                            if isinstance(delta, dict):
                                                                content = delta.get('content', '') or ''
                                                                reasoning = delta.get('reasoning', '') or ''

                                                if is_kimi_model:
                                                    combined_for_detection = content + reasoning

                                                    if content:
                                                        logger.debug(f"[KIMI DEBUG] Received content chunk: {content[:100]!r}")
                                                    if reasoning:
                                                        logger.debug(f"[KIMI DEBUG] Received reasoning chunk: {reasoning[:100]!r}")

                                                    if kimi_suspicion_buffer:
                                                        logger.debug(f"[KIMI DEBUG] Appending suspicion buffer: {kimi_suspicion_buffer!r} to current combined")
                                                        combined_for_detection = kimi_suspicion_buffer + combined_for_detection
                                                        kimi_suspicion_buffer = ""

                                                if is_kimi_model and kimi_buffering_active:
                                                    kimi_content_buffer += combined_for_detection

                                                    if '<|tool_calls_section_end|>' in kimi_content_buffer:
                                                        logger.info(f"[KIMI] Tool call section complete, processing buffer")

                                                        clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_kimi_tool_calls, kimi_content_buffer)

                                                        if has_tool_calls:
                                                            logger.info(f"[KIMI] Converted {len(tool_calls)} tool call(s) to OpenAI format")

                                                            if clean_content:
                                                                if '<|tool_calls_' in clean_content:
                                                                    clean_content = re.sub(r'<\|tool_calls_[^>]+>', '', clean_content)

                                                                content_chunk = {
                                                                    "id": json_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                                    "object": "chat.completion.chunk",
                                                                    "model": response_model or model_mapper.get_display_model_name(current_model),
                                                                    "choices": [{
                                                                        "index": 0,
                                                                        "delta": {"content": clean_content},
                                                                        "finish_reason": None
                                                                    }]
                                                                }
                                                                yield b'data: ' + _json_dumps(content_chunk) + b'\n\n'

                                                            tool_calls_chunk = {
                                                                "id": json_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                                "object": "chat.completion.chunk",
                                                                "model": response_model or model_mapper.get_display_model_name(current_model),
                                                                "choices": [{
                                                                    "index": 0,
                                                                    "delta": {"tool_calls": tool_calls},
                                                                    "finish_reason": None
                                                                }]
                                                            }
                                                            yield b'data: ' + _json_dumps(tool_calls_chunk) + b'\n\n'

                                                            finish_chunk = {
                                                                "id": json_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                                "object": "chat.completion.chunk",
                                                                "model": response_model or model_mapper.get_display_model_name(current_model),
                                                                "choices": [{
                                                                    "index": 0,
                                                                    "delta": {},
                                                                    "finish_reason": "tool_calls"
                                                                }]
                                                            }
                                                            yield b'data: ' + _json_dumps(finish_chunk) + b'\n\n'
                                                            first_chunk_sent = True
                                                        else:
                                                            mapped_data = await self._map_model_from_ollama(_json_loads(json_str), override_model=response_model)
                                                            if isinstance(mapped_data, dict) and 'choices' in mapped_data:
                                                                choices = mapped_data.get('choices', [])
                                                                if choices and len(choices) > 0:
                                                                    choices[0]['delta']['content'] = kimi_content_buffer
                                                            yield b'data: ' + _json_dumps(mapped_data) + b'\n\n'
                                                            first_chunk_sent = True

                                                        kimi_content_buffer = ""
                                                        kimi_buffering_active = False
                                                        continue
                                                    else:
                                                        continue

                                                if is_kimi_model and '<|tool_calls_section_begin|>' in combined_for_detection:
                                                    kimi_buffering_active = True
                                                    kimi_content_buffer = combined_for_detection
                                                    logger.info(f"[KIMI] Tool call section started, buffering")
                                                    continue

                                                if is_kimi_model:
                                                    marker_start = "<|tool_calls_section_begin|>"
                                                    is_suspicious = False

                                                    if combined_for_detection:
                                                        for i in range(1, len(marker_start)):
                                                            if i > len(combined_for_detection):
                                                                break
                                                            suffix = combined_for_detection[-i:]
                                                            if marker_start.startswith(suffix):
                                                                is_suspicious = True
                                                                break

                                                    if is_suspicious:
                                                        logger.debug(f"[KIMI DEBUG] Combined content is suspicious, buffering: {combined_for_detection!r}")
                                                        kimi_suspicion_buffer = combined_for_detection
                                                        continue

                                                # ============================================================
                                                # DEEPSEEK XML TOOL CALL HANDLING
                                                # ============================================================
                                                # DeepSeek models output tool calls as canonical XML:
                                                #   <tool_calls><invoke name="..."><parameter name="...">val</parameter></invoke></tool_calls>
                                                # We buffer these during streaming and convert to OpenAI tool_calls format.
                                                if is_deepseek_model and deepseek_buffering_active:
                                                    deepseek_content_buffer += content + reasoning

                                                    # Check if the tool call section is complete (any format)
                                                    if '</tool_calls>' in deepseek_content_buffer or '</|DSML|tool_calls>' in deepseek_content_buffer or '</｜DSML｜tool_calls>' in deepseek_content_buffer or '</CallMcpTool>' in deepseek_content_buffer or '</tool_call>' in deepseek_content_buffer:
                                                        logger.info(f"[DEEPSEEK] Tool call section complete, processing buffer ({len(deepseek_content_buffer)} chars)")

                                                        clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_deepseek_tool_calls, deepseek_content_buffer)

                                                        if has_tool_calls:
                                                            logger.info(f"[DEEPSEEK] Converted {len(tool_calls)} tool call(s) to OpenAI format")

                                                            if clean_content:
                                                                if '<tool_calls>' in clean_content or '</tool_calls>' in clean_content or '<CallMcpTool>' in clean_content or '</CallMcpTool>' in clean_content or '｜DSML｜' in clean_content or '|DSML|' in clean_content:
                                                                    # First normalize DSML tags to canonical form, then strip all tool call tags
                                                                    clean_content = _normalize_dsml_tags(clean_content)
                                                                    clean_content = re.sub(r'</?(?:tool_calls|CallMcpTool|tool_call)[^>]*>', '', clean_content).strip()
                                                                content_chunk = {
                                                                    "id": json_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                                    "object": "chat.completion.chunk",
                                                                    "model": response_model or model_mapper.get_display_model_name(current_model),
                                                                    "choices": [{
                                                                        "index": 0,
                                                                        "delta": {"content": clean_content},
                                                                        "finish_reason": None
                                                                    }]
                                                                }
                                                                yield b'data: ' + _json_dumps(content_chunk) + b'\n\n'

                                                            tool_calls_chunk = {
                                                                "id": json_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                                "object": "chat.completion.chunk",
                                                                "model": response_model or model_mapper.get_display_model_name(current_model),
                                                                "choices": [{
                                                                    "index": 0,
                                                                    "delta": {"tool_calls": tool_calls},
                                                                    "finish_reason": None
                                                                }]
                                                            }
                                                            yield b'data: ' + _json_dumps(tool_calls_chunk) + b'\n\n'

                                                            finish_chunk = {
                                                                "id": json_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                                "object": "chat.completion.chunk",
                                                                "model": response_model or model_mapper.get_display_model_name(current_model),
                                                                "choices": [{
                                                                    "index": 0,
                                                                    "delta": {},
                                                                    "finish_reason": "tool_calls"
                                                                }]
                                                            }
                                                            yield b'data: ' + _json_dumps(finish_chunk) + b'\n\n'
                                                            first_chunk_sent = True
                                                        else:
                                                            # Parsing failed — emit buffered content as plain text
                                                            mapped_data = await self._map_model_from_ollama(_json_loads(json_str), override_model=response_model)
                                                            if isinstance(mapped_data, dict) and 'choices' in mapped_data:
                                                                choices = mapped_data.get('choices', [])
                                                                if choices and len(choices) > 0:
                                                                    choices[0]['delta']['content'] = deepseek_content_buffer
                                                            yield b'data: ' + _json_dumps(mapped_data) + b'\n\n'
                                                            first_chunk_sent = True

                                                        deepseek_content_buffer = ""
                                                        deepseek_buffering_active = False
                                                        continue
                                                    else:
                                                        # Still buffering — wait for more chunks
                                                        continue

                                                # DeepSeek: detect start of tool call section (<tool_calls>, <CallMcpTool>, <tool_call singular>, or DSML variants)
                                                if is_deepseek_model and ('<tool_calls>' in (content + reasoning) or '<|DSML|tool_calls>' in (content + reasoning) or '<｜DSML｜tool_calls>' in (content + reasoning) or '<CallMcpTool>' in (content + reasoning) or '<tool_call' in (content + reasoning)):
                                                    deepseek_buffering_active = True
                                                    deepseek_content_buffer = content + reasoning
                                                    logger.info(f"[DEEPSEEK] Tool call section started, buffering")
                                                    continue

                                                # DeepSeek: suspicion buffering for partial <tool_calls tag
                                                if is_deepseek_model:
                                                    ds_combined = content + reasoning
                                                    is_ds_suspicious = False
                                                    if ds_combined and deepseek_suspicion_buffer:
                                                        ds_combined = deepseek_suspicion_buffer + ds_combined
                                                        deepseek_suspicion_buffer = ""

                                                    # After combining suspicion buffer, check if we now have a complete tag
                                                    if ds_combined and ('<tool_calls>' in ds_combined or '<|DSML|tool_calls>' in ds_combined or '<｜DSML｜tool_calls>' in ds_combined or '<CallMcpTool>' in ds_combined or '<tool_call' in ds_combined):
                                                        deepseek_buffering_active = True
                                                        deepseek_content_buffer = ds_combined
                                                        logger.info(f"[DEEPSEEK] Tool call detected after suspicion merge, buffering")
                                                        continue

                                                    if ds_combined:
                                                        for prefix in _DEEPSEEK_TAG_PREFIXES:
                                                            if len(ds_combined) >= len(prefix) and ds_combined.rstrip().endswith(prefix):
                                                                is_ds_suspicious = True
                                                                break
                                                            # Partial match at end of string
                                                            if len(ds_combined) < len(prefix) and prefix.startswith(ds_combined):
                                                                is_ds_suspicious = True
                                                                break

                                                    if is_ds_suspicious:
                                                        logger.info(f"[DEEPSEEK] Suspicious content, buffering: {ds_combined!r}")
                                                        deepseek_suspicion_buffer = ds_combined
                                                        continue
                                                    elif deepseek_suspicion_buffer:
                                                        # Previous suspicion resolved as non-tool content
                                                        # Yield the buffered suspicion as content
                                                        deepseek_suspicion_buffer = ""

                                                # Normal processing
                                                mapped_data = await self._map_model_from_ollama(json_data, override_model=response_model)

                                                # Extract delta for usage tracking
                                                delta_obj = {}
                                                if isinstance(mapped_data, dict) and 'choices' in mapped_data:
                                                    choices = mapped_data.get('choices', [])
                                                    if choices and len(choices) > 0:
                                                        delta_obj = choices[0].get('delta', {})

                                                if content != (delta_obj.get('content', '') or ''):
                                                    if isinstance(mapped_data, dict) and 'choices' in mapped_data:
                                                        choices = mapped_data.get('choices', [])
                                                        if choices and len(choices) > 0:
                                                            if isinstance(choices[0], dict) and 'delta' in choices[0]:
                                                                choices[0]['delta']['content'] = content

                                                if isinstance(mapped_data, dict) and 'usage' in mapped_data:
                                                    usage = mapped_data['usage']
                                                    if usage:
                                                        prompt_tokens += usage.get('prompt_tokens', 0)
                                                        completion_tokens += usage.get('completion_tokens', 0)

                                                should_skip = False

                                                if isinstance(mapped_data, dict) and 'usage' in mapped_data:
                                                    usage_data = mapped_data['usage']
                                                    if isinstance(usage_data, dict):
                                                        request_facts.note_usage(usage_data)
                                                        prompt_tokens = usage_data.get('prompt_tokens', prompt_tokens)
                                                        completion_tokens = usage_data.get('completion_tokens', completion_tokens)

                                                    choices_list = mapped_data.get('choices', [])
                                                    if not choices_list or len(choices_list) == 0:
                                                        logger.info(f"[PROXY YIELD USAGE] prompt={prompt_tokens}, completion={completion_tokens}, total={prompt_tokens + completion_tokens}")
                                                        yield b'data: ' + _json_dumps(mapped_data) + b'\n\n'
                                                        usage_chunk_received = True
                                                        first_chunk_sent = True
                                                        continue

                                                # Tool call buffering and other processing (simplified for brevity)
                                                if isinstance(mapped_data, dict) and 'choices' in mapped_data and len(mapped_data['choices']) > 0:
                                                    choice = mapped_data['choices'][0]
                                                    delta_obj = choice.get('delta', {})
                                                    content_str = delta_obj.get('content')
                                                    fr = choice.get('finish_reason')

                                                    reasoning_str = delta_obj.get('reasoning_content', "") or ""
                                                    has_reasoning = bool(reasoning_str)

                                                    # Thinking tag handling (simplified)
                                                    if content_str is not None:
                                                        _temp_text = think_suspicion + content_str
                                                        think_suspicion = ""
                                                        content_str = ""

                                                        _proc_text = _temp_text
                                                        while _proc_text:
                                                            if not in_thinking:
                                                                idx_start = _proc_text.find("<tool_call>")
                                                                if idx_start != -1:
                                                                    content_str += _proc_text[:idx_start]
                                                                    in_thinking = True
                                                                    _proc_text = _proc_text[idx_start+7:]
                                                                    continue

                                                                idx_end = _proc_text.find("...")
                                                                if idx_end != -1:
                                                                    reasoning_str += _proc_text[:idx_end]
                                                                    has_reasoning = True
                                                                    _proc_text = _proc_text[idx_end+8:]
                                                                    continue

                                                                found_partial = False
                                                                for tag in ["<tool_call>", "..."]:
                                                                    for i in range(len(tag)-1, 0, -1):
                                                                        if _proc_text.endswith(tag[:i]):
                                                                            think_suspicion = _proc_text[-i:]
                                                                            content_str += _proc_text[:-i]
                                                                            _proc_text = ""
                                                                            found_partial = True
                                                                            break
                                                                    if found_partial: break

                                                                if not found_partial:
                                                                    content_str += _proc_text
                                                                    _proc_text = ""
                                                            else:
                                                                idx_end = _proc_text.find("...")
                                                                if idx_end != -1:
                                                                    reasoning_str += _proc_text[:idx_end]
                                                                    has_reasoning = True
                                                                    in_thinking = False
                                                                    _proc_text = _proc_text[idx_end+8:]
                                                                    continue

                                                                idx_start = _proc_text.find("<tool_call>")
                                                                if idx_start != -1:
                                                                    reasoning_str += _proc_text[:idx_start]
                                                                    has_reasoning = True
                                                                    in_thinking = True
                                                                    _proc_text = _proc_text[idx_start+7:]
                                                                    continue

                                                                found_partial = False
                                                                for tag in ["...", "<tool_call>"]:
                                                                    for i in range(len(tag)-1, 0, -1):
                                                                        if _proc_text.endswith(tag[:i]):
                                                                            think_suspicion = _proc_text[-i:]
                                                                            reasoning_str += _proc_text[:-i]
                                                                            has_reasoning = True
                                                                            _proc_text = ""
                                                                            found_partial = True
                                                                            break
                                                                    if found_partial: break

                                                                if not found_partial:
                                                                    reasoning_str += _proc_text
                                                                    _proc_text = ""

                                                    # Build output delta
                                                    out_delta = {}
                                                    if content_str:
                                                        out_delta['content'] = content_str
                                                    if reasoning_str:
                                                        out_delta['reasoning_content'] = reasoning_str
                                                    if delta_obj.get('tool_calls'):
                                                        out_delta['tool_calls'] = delta_obj['tool_calls']

                                                    # Construct output chunk
                                                    out_chunk = {
                                                        "id": mapped_data.get('id', f"chatcmpl-{uuid.uuid4().hex[:12]}"),
                                                        "object": mapped_data.get('object', 'chat.completion.chunk'),
                                                        "model": response_model or model_mapper.get_display_model_name(current_model),
                                                        "choices": [{
                                                            "index": 0,
                                                            "delta": out_delta,
                                                            "finish_reason": fr
                                                        }]
                                                    }

                                                    # Check for usage in final chunk
                                                    if 'usage' in mapped_data:
                                                        out_chunk['usage'] = mapped_data['usage']

                                                    yield b'data: ' + _json_dumps(out_chunk) + b'\n\n'
                                                    first_chunk_sent = True

                                            elif line == b'data: [DONE]':
                                                logger.debug(f"[STREAM] Received [DONE] marker")
                                                yield b'data: [DONE]\n\n'
                                                done_marker_sent = True
                                        else:
                                            # Non-SSE format (native Ollama NDJSON: one JSON object per line).
                                            # NOTE: this else pairs with the OUTER `if line.startswith(b'data: ')`
                                            # so native /api/chat lines (which lack the SSE `data: ` prefix) are
                                            # streamed through incrementally instead of being dropped.
                                            logger.info(f"[OLLAMA IN NATIVE] {line.decode('utf-8', errors='replace')[:200]}")
                                            json_str = line.decode('utf-8', errors='replace').strip()
                                            if json_str:
                                                try:
                                                    json_data = _json_loads(json_str)
                                                    # Ollama reports token counts on its final
                                                    # (done=true) line; without reading them the
                                                    # activity row is logged with 0 tokens.
                                                    if isinstance(json_data, dict) and json_data.get("done"):
                                                        prompt_tokens = int(json_data.get("prompt_eval_count") or prompt_tokens or 0)
                                                        completion_tokens = int(json_data.get("eval_count") or completion_tokens or 0)
                                                    mapped_data = await self._map_model_from_ollama(json_data, override_model=response_model)
                                                    yield _json_dumps(mapped_data) + b'\n'
                                                except (_json_decode_error, UnicodeDecodeError) as e:
                                                    logger.warning(f"[STREAM] JSON parse error: {e}, line: {line[:100]!r}")
                                                    yield line + b'\n'

                                    except (_json_decode_error, UnicodeDecodeError) as e:
                                        logger.warning(f"[STREAM] Buffer parse error: {e}, buffer: {line[:100]!r}")
                                        yield line + b'\n'

                        if native_stream is not None:
                            # A last line without a newline, then the closing
                            # frame for providers that never send [DONE].
                            for _frame in native_stream.feed(buffer) + native_stream.finish():
                                yield _frame
                            prompt_tokens = native_stream.prompt_tokens or prompt_tokens
                            completion_tokens = native_stream.completion_tokens or completion_tokens
                            if native_stream.error:
                                # The node reported a failure inside a stream
                                # that had already answered 200: the client got
                                # the error frame, and nothing else records it.
                                await self._record_node_metric_bg(
                                    current_base_url, self._elapsed_ms(attempt_started), ok=False
                                )
                                await self._log_stream_failure(
                                    username=username, model_name=current_model, endpoint=endpoint,
                                    source=source, url_path=url_path, status_code=502,
                                    error_message=native_stream.error, started_at=start_time,
                                )
                                return

                        await self._record_node_metric_bg(
                            current_base_url, self._elapsed_ms(attempt_started), ok=True
                        )

                        # Log user activity after streaming
                        if username and current_model:
                            duration_ms = int((time.monotonic() - start_time) * 1000)
                            await self._log_user_activity(
                                username=username,
                                model_name=current_model,
                                request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                                total_tokens=prompt_tokens + completion_tokens,
                                status_code=200,
                                duration_ms=duration_ms,
                                source=source or self._detect_request_source(endpoint),
                                url_path=url_path or endpoint
                            )

                        # Send [DONE] if not already sent
                        if not done_marker_sent and is_openai_endpoint:
                            # DeepSeek flush: if still buffering tool calls at stream end, try to parse
                            if deepseek_buffering_active and deepseek_content_buffer:
                                logger.info(f"[DEEPSEEK] Stream ended while buffering, attempting flush ({len(deepseek_content_buffer)} chars)")
                                clean_content, tool_calls, has_tool_calls = await _asyncio.to_thread(parse_deepseek_tool_calls, deepseek_content_buffer)

                                if has_tool_calls:
                                    logger.info(f"[DEEPSEEK] Flushed {len(tool_calls)} tool call(s)")
                                    if clean_content:
                                        content_chunk = {
                                            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                            "object": "chat.completion.chunk",
                                            "model": response_model or model_mapper.get_display_model_name(current_model),
                                            "choices": [{"index": 0, "delta": {"content": clean_content}, "finish_reason": None}]
                                        }
                                        yield b'data: ' + _json_dumps(content_chunk) + b'\n\n'

                                    tool_calls_chunk = {
                                        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                        "object": "chat.completion.chunk",
                                        "model": response_model or model_mapper.get_display_model_name(current_model),
                                        "choices": [{"index": 0, "delta": {"tool_calls": tool_calls}, "finish_reason": None}]
                                    }
                                    yield b'data: ' + _json_dumps(tool_calls_chunk) + b'\n\n'

                                    finish_chunk = {
                                        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                        "object": "chat.completion.chunk",
                                        "model": response_model or model_mapper.get_display_model_name(current_model),
                                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
                                    }
                                    yield b'data: ' + _json_dumps(finish_chunk) + b'\n\n'
                                else:
                                    # Emit as plain text
                                    text_chunk = {
                                        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                        "object": "chat.completion.chunk",
                                        "model": response_model or model_mapper.get_display_model_name(current_model),
                                        "choices": [{"index": 0, "delta": {"content": deepseek_content_buffer}, "finish_reason": None}]
                                    }
                                    yield b'data: ' + _json_dumps(text_chunk) + b'\n\n'

                                deepseek_content_buffer = ""
                                deepseek_buffering_active = False

                            # DeepSeek: emit any remaining suspicion buffer
                            if deepseek_suspicion_buffer:
                                text_chunk = {
                                    "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
                                    "object": "chat.completion.chunk",
                                    "model": response_model or model_mapper.get_display_model_name(current_model),
                                    "choices": [{"index": 0, "delta": {"content": deepseek_suspicion_buffer}, "finish_reason": None}]
                                }
                                yield b'data: ' + _json_dumps(text_chunk) + b'\n\n'
                                deepseek_suspicion_buffer = ""

                            logger.debug(f"[STREAM END] Sending [DONE] marker (not received from upstream)")
                            yield b'data: [DONE]\n\n'

                        logger.debug(f"[STREAM END] Stream complete. Total chunks: {chunk_count}, bytes: {total_bytes}")
                        return  # Successfully completed

                except httpx.RequestError as e:
                    logger.error(f"Network error while streaming to Ollama: {str(e)}")
                    await self._record_node_metric_bg(
                        current_base_url, self._elapsed_ms(attempt_started), ok=False
                    )
                    current_model = current_data.get('model', 'unknown')

                    # === NODE-LEVEL RETRY ===
                    # Try the same model on a different node first
                    if attempt < max_failover_retries:
                        current_base_url = self._base_url_from_request_url(current_url, endpoint, base_url)
                        tried_nodes.add(current_base_url)
                        await self._mark_node_fail_cache(
                            original_group, current_base_url, 503,
                            member_name=self._fail_cache_member(rsnap, current_model),
                        )

                        new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                            current_model, exclude_nodes=list(tried_nodes),
                            exclude_scoped=exclude_scoped,
                            allowed_node_ids=allowed_node_ids,
                            routing_catalog_names=routing_catalog_names,
                            strict_allowed_nodes=strict_allowed_nodes,
                            node_priority_overrides=node_priority_overrides,
                        )
                        if new_base_url:
                            if not bypass_node_access and username and not await self._check_user_node_access(username, new_base_url):
                                logger.warning(
                                    f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                                )
                                tried_nodes.add(new_base_url)
                                continue
                            logger.info(
                                f"[NODE RETRY] {current_base_url} → {new_base_url} "
                                f"({new_node_type}) model={current_model}"
                            )
                            current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                            current_api_key = new_api_key
                            current_headers = new_headers
                            current_node_type = new_node_type
                            current_data = await self._rebind_body_to_node(
                                current_data, rsnap, new_base_url
                            )
                            last_error = e
                            continue
                        logger.info(f"[NODE RETRY] No more nodes for model {current_model}")

                    # === MODEL-LEVEL FALLBACK ===
                    if original_group and attempt < max_failover_retries and _group_fallback_ok_ctx.get():
                        failed_for_group = rsnap.get('model') or rsnap.get('name') or current_model
                        # A node that cannot be reached counts as a 503 to the
                        # group's flow, which then decides who is next.
                        fallback_model, flow_decided = await self._flow_next_member(
                            original_group, current_data, 503, current_base_url,
                        )
                        if not flow_decided:
                            fallback_model = self._get_fallback_model(
                                original_group, failed_for_group, tried_models, needs_vision
                            )

                        if fallback_model and (flow_decided or fallback_model not in tried_models):
                            logger.warning(f"[FAILOVER] Connection error, trying fallback model: {fallback_model}")
                            tried_models.add(fallback_model)
                            await live_events.update_current(model=fallback_model)

                            current_data = original_data.copy() if original_data else {}
                            current_data['model'] = fallback_model
                            current_data = await self._resolve_model_groups(current_data)
                            rsnap.clear()
                            for snap_key in ('model', 'name', 'source', 'destination'):
                                v = current_data.get(snap_key)
                                if isinstance(v, str):
                                    rsnap[snap_key] = v

                            # See _apply_model_group_fallback for why this lookup is needed:
                            # a member's own real name isn't a group, so re-resolving it
                            # yields no preferred nodes without this explicit fetch.
                            fallback_member = model_group_manager.get_member_by_display_name(original_group, fallback_model)
                            if fallback_member:
                                member_pids = model_group_manager.preferred_node_ids_for_member(fallback_member)
                                if member_pids:
                                    current_data['_preferred_node_ids'] = member_pids
                                member_overrides = model_group_manager.node_priority_overrides_for_member(fallback_member)
                                if member_overrides:
                                    current_data['_node_priority_overrides'] = member_overrides

                            fb_display = current_data.get('model') or current_data.get('name')
                            fb_allowed, fb_overrides = self._prepare_routing_allowed(current_data, fb_display)
                            new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                                fb_display or fallback_model,
                                exclude_scoped=exclude_scoped,
                                allowed_node_ids=fb_allowed,
                                routing_catalog_names=routing_catalog_names,
                                node_priority_overrides=fb_overrides,
                            )
                            if not bypass_node_access and new_base_url and username and not await self._check_user_node_access(username, new_base_url):
                                logger.warning(f"[FAILOVER] User '{username}' denied access to fallback node {new_base_url}, skipping")
                                tried_nodes.add(new_base_url)
                                new_base_url = None
                            current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type) if new_base_url else ""
                            if new_base_url:
                                tried_nodes.add(new_base_url)
                                current_api_key = new_api_key
                                current_headers = new_headers
                                current_node_type = new_node_type
                                allowed_node_ids = fb_allowed
                                current_data = await self._rebind_body_to_node(
                                    current_data, rsnap, new_base_url
                                )

                            last_error = e
                            continue

                    # No failover available - yield error
                    error_response = {
                        "error": {
                            "message": f"Connection error: {str(e)}",
                            "type": "connection_error",
                            "code": 503
                        }
                    }
                    await self._log_stream_failure(
                        username=username, model_name=current_model, endpoint=endpoint,
                        source=source, url_path=url_path,
                        status_code=503, error_message=f"Connection error: {str(e)}",
                        started_at=start_time,
                    )
                    for _frame in _stream_error_frames(error_response, is_openai_endpoint, current_model):
                        yield _frame
                    return

                except Exception as e:
                    logger.error(f"Unexpected error while streaming: {str(e)}", exc_info=True)
                    await self._record_node_metric_bg(
                        current_base_url, self._elapsed_ms(attempt_started), ok=False
                    )
                    error_response = {
                        "error": {
                            "message": f"Unexpected error: {str(e)}",
                            "type": "internal_error",
                            "code": 500
                        }
                    }
                    await self._log_stream_failure(
                        username=username, model_name=current_model, endpoint=endpoint,
                        source=source, url_path=url_path,
                        status_code=500, error_message=f"Unexpected error: {str(e)}",
                        started_at=start_time,
                    )
                    for _frame in _stream_error_frames(error_response, is_openai_endpoint, current_model):
                        yield _frame
                    return

        async def _tracked_stream():
            """Wraps stream generator with streaming activity tracking."""
            await mark_stream_start()
            try:
                async for chunk in stream_generator_with_failover():
                    yield chunk
            finally:
                await mark_stream_end()

        return StreamingResponse(
            _tracked_stream(),
            media_type=f"{media_type}; charset=utf-8" if media_type == "text/event-stream" else media_type,
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            }
        )

    async def _non_streaming_with_failover(
        self,
        url: str,
        method: str,
        data: Optional[Dict[str, Any]],
        endpoint: str,
        is_openai_endpoint: bool,
        username: Optional[str],
        original_group: Optional[str],
        tried_models: set,
        tried_nodes: set,
        model_name: Optional[str],
        api_key: Optional[str],
        start_time: float,
        node_type: str = 'ollama',
        node_headers: Optional[Dict[str, Any]] = None,
        auto_cookie_refresh: bool = False,
        exclude_scoped: bool = False,
        bypass_node_access: bool = False,
        client_headers: Optional[Dict[str, str]] = None,
        allowed_node_ids: Optional[List[int]] = None,
        strict_allowed_nodes: bool = False,
        routing_snapshot: Optional[Dict[str, str]] = None,
        routing_catalog_names: Optional[List[str]] = None,
        source: Optional[str] = None,
        url_path: Optional[str] = None,
        node_priority_overrides: Optional[Dict[int, int]] = None,
        is_group_request: bool = False,
    ):
        """
        Handle non-streaming requests with automatic failover.

        Two-level failover:
        1. Node retry: On retryable errors (404, 423, 429, 5xx), try same model on another node.
        2. Model fallback: If all nodes exhausted and model is in a group, try next fallback model.

        Args:
            url: Target URL
            method: HTTP method
            data: Request data
            endpoint: API endpoint
            is_openai_endpoint: Whether this is an OpenAI-compatible endpoint
            username: Username for logging
            original_group: Original group name (if model came from a group)
            tried_models: Set of models already tried
            tried_nodes: Set of node base_urls already tried
            model_name: Model name for logging

        Returns:
            Response from Ollama
        """
        rsnap = routing_snapshot if routing_snapshot is not None else {}
        # A request addressed to a group is answered under the group's name,
        # whichever member serves it (None = report the model itself).
        response_model = original_group if is_group_request else None
        # Group can override the global default; see _stream_with_failover's twin.
        max_failover_retries = model_group_manager.get_max_failover_retries(
            original_group, DEFAULT_MAX_FAILOVER_RETRIES
        )
        last_error = None
        current_url = url
        current_data = data.copy() if data else {}
        # A request that carries images must fail over to vision-capable members.
        needs_vision = model_group_manager._detect_vision_request(current_data.get("messages", []))
        current_api_key = api_key
        current_headers = node_headers
        current_node_type = node_type

        # Fail cache: this member's cooling nodes are excluded from every
        # retry of this request, not only the ones that fail again here.
        tried_nodes.update(await self._cooling_nodes(
            original_group, self._fail_cache_member(rsnap, current_data.get('model'))
        ))

        for attempt in range(max_failover_retries + 1):
            attempt_started = time.monotonic()
            client = await self._get_http_client()
            current_model = current_data.get('model') or model_name or 'unknown'
            current_base_url = self._base_url_from_request_url(
                current_url, endpoint, self._base_url_from_request_url(url, endpoint, "")
            )

            try:
                specialized = await self._try_specialized_node_proxy(
                    node_type=current_node_type,
                    base_url=current_base_url,
                    # The provider-specific proxies build their own request from
                    # this body: the gateway's own keys must not be in it.
                    data=_strip_internal_for_wire(current_data),
                    stream=False,
                    endpoint=endpoint,
                    model_name=current_model,
                    username=username,
                    node_headers=current_headers,
                )
                if specialized is not None:
                    await self._record_node_metric_bg(
                        current_base_url, self._elapsed_ms(attempt_started), ok=True
                    )
                    # Specialized providers return before the generic path's
                    # logging; log here or these requests never reach the
                    # activity log.
                    if username and current_model:
                        usage = (specialized.get("usage") if isinstance(specialized, dict) else None) or {}
                        request_facts.note_usage(usage)
                        await self._log_user_activity(
                            username=username,
                            model_name=current_model,
                            request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
                            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
                            status_code=200,
                            duration_ms=int((time.monotonic() - start_time) * 1000),
                            source=source or self._detect_request_source(endpoint),
                            url_path=url_path or endpoint,
                        )
                    if response_model and isinstance(specialized, dict) and 'model' in specialized:
                        specialized = {**specialized, 'model': response_model}
                    return specialized
            except HTTPException as exc:
                if exc.status_code < 400:
                    raise
                error_text = str(exc.detail)
                response_status = exc.status_code
                provider_label = current_node_type.capitalize()
                will_node_retry = (
                    response_status in self.NODE_RETRYABLE_STATUS_CODES
                    and attempt < max_failover_retries
                )
                self._short_upstream_error(
                    provider_label,
                    response_status,
                    current_base_url,
                    current_model,
                    error_text,
                    will_retry=will_node_retry,
                )
                await self._record_node_metric_bg(
                    current_base_url, self._elapsed_ms(attempt_started), ok=False
                )

                if will_node_retry:
                    tried_nodes.add(current_base_url)
                    await self._mark_node_fail_cache(
                        original_group, current_base_url, response_status,
                        member_name=self._fail_cache_member(rsnap, current_model),
                    )
                    new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                        current_model,
                        exclude_nodes=list(tried_nodes),
                        exclude_scoped=exclude_scoped,
                        allowed_node_ids=allowed_node_ids,
                        routing_catalog_names=routing_catalog_names,
                        strict_allowed_nodes=strict_allowed_nodes,
                        node_priority_overrides=node_priority_overrides,
                    )
                    if new_base_url:
                        if (
                            not bypass_node_access
                            and username
                            and not await self._check_user_node_access(username, new_base_url)
                        ):
                            logger.warning(
                                f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                            )
                            tried_nodes.add(new_base_url)
                            continue
                        logger.info(
                            f"[NODE RETRY] {current_base_url} → {new_base_url} "
                            f"({new_node_type}) model={current_model}"
                        )
                        current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                        current_api_key = new_api_key
                        current_headers = new_headers
                        current_node_type = new_node_type
                        current_data = await self._rebind_body_to_node(
                            current_data, rsnap, new_base_url
                        )
                        last_error = exc
                        continue
                    logger.info(f"[NODE RETRY] No more nodes for model {current_model}")

                failed_for_group = rsnap.get("model") or rsnap.get("name") or current_model
                fallback_state = await self._apply_model_group_fallback(
                    original_group=original_group,
                    failed_base_url=current_base_url,
                    failed_for_group=failed_for_group,
                    tried_models=tried_models,
                    original_data=data,
                    current_data=current_data,
                    rsnap=rsnap,
                    endpoint=endpoint,
                    exclude_scoped=exclude_scoped,
                    bypass_node_access=bypass_node_access,
                    username=username,
                    tried_nodes=tried_nodes,
                    routing_catalog_names=routing_catalog_names,
                    status_code=response_status,
                    attempt=attempt,
                    needs_vision=needs_vision,
                )
                if fallback_state:
                    (
                        current_data,
                        current_url,
                        current_api_key,
                        current_headers,
                        current_node_type,
                        allowed_node_ids,
                    ) = fallback_state
                    last_error = exc
                    continue

                raise

            try:
                provider_label = _node_provider_label(current_node_type)
                logger.info(
                    f"Sending request to {provider_label}: {current_url} (attempt {attempt + 1})"
                )

                # Never forward client IP / CDN hop / browser headers upstream.
                request_headers = _client_headers_for_upstream(client_headers)
                if current_headers:
                    # Filter out internal proxy directives (not for upstream)
                    upstream_headers = {k: v for k, v in current_headers.items() if k.lower() != 'x-skip-max-tokens-injection'}
                    request_headers.update(upstream_headers)
                if current_api_key:
                    request_headers["Authorization"] = f"Bearer {current_api_key}"

                # The body for THIS node. current_data stays complete so the
                # next attempt (possibly another node type) adapts from it.
                # An Ollama-native chat or embedding on an OpenAI-compatible
                # node is spoken in OpenAI's format and translated back below;
                # decided per attempt, because a failover may change the node type.
                bridged = method.upper() == "POST" and is_bridged(endpoint, current_node_type)
                wire_data = _strip_internal_for_wire(current_data)
                if bridged and isinstance(wire_data, dict):
                    wire_data = (
                        ollama_embed_to_openai(wire_data) if is_embed_endpoint(endpoint)
                        else ollama_chat_to_openai(wire_data, stream=False)
                    )
                wire_data = _strip_node_specific_params(wire_data, current_node_type, current_base_url)

                # Log full outgoing request body and headers for debugging (debug level only)
                if wire_data:
                    _provider_label = _node_provider_label(current_node_type)
                    logger.debug(f"[OUTGOING] {_provider_label} request body: {_json_dumps(wire_data, indent=True).decode()}")
                logger.debug(f"[OUTGOING] request headers: {request_headers}")

                if method.upper() == "GET":
                    response = await client.get(current_url, headers=request_headers)
                elif method.upper() == "POST":
                    response = await client.post(current_url, json=wire_data, headers=request_headers)
                elif method.upper() == "DELETE":
                    response = await client.delete(current_url, json=wire_data, headers=request_headers)
                else:
                    raise HTTPException(status_code=405, detail="Method not allowed")

                # Check response status
                if response.status_code >= 400:
                    # === WAF COOKIE REFRESH ===
                    # Before failover, try refreshing the WAF cookie on the same node
                    if auto_cookie_refresh and response.status_code in (302, 401, 403, 405, 407) and attempt < max_failover_retries:
                        from app.waf_cookie_handler import refresh_waf_cookie
                        current_base_url = self._base_url_from_request_url(
                            current_url, endpoint, self._base_url_from_request_url(url, endpoint, "")
                        )
                        refreshed, updated_headers, refresh_error = await refresh_waf_cookie(
                            base_url=current_base_url,
                            api_key=current_api_key,
                            node_type=node_type,
                            existing_headers=current_headers,
                            timeout=10.0,
                        )
                        if refreshed and updated_headers:
                            logger.warning(f"[WAF] Refreshed cookie for {current_base_url}, retrying same node")
                            current_headers = updated_headers
                            continue
                        logger.warning(f"[WAF] Cookie refresh failed for {current_base_url}: {refresh_error}")

                    error_text = _upstream_error_message(response.text)

                    will_node_retry = (
                        response.status_code in self.NODE_RETRYABLE_STATUS_CODES
                        and attempt < max_failover_retries
                    )
                    self._short_upstream_error(
                        provider_label,
                        response.status_code,
                        current_base_url,
                        current_model,
                        error_text,
                        will_retry=will_node_retry,
                    )
                    await self._record_node_metric_bg(
                        current_base_url, self._elapsed_ms(attempt_started), ok=False
                    )

                    # === NODE-LEVEL RETRY (preferred pool first) ===
                    if will_node_retry:
                        tried_nodes.add(current_base_url)
                        await self._mark_node_fail_cache(
                            original_group, current_base_url, response.status_code,
                            member_name=self._fail_cache_member(rsnap, current_model),
                        )

                        new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                            current_model, exclude_nodes=list(tried_nodes),
                            exclude_scoped=exclude_scoped,
                            allowed_node_ids=allowed_node_ids,
                            routing_catalog_names=routing_catalog_names,
                            strict_allowed_nodes=strict_allowed_nodes,
                            node_priority_overrides=node_priority_overrides,
                        )
                        if new_base_url:
                            if not bypass_node_access and username and not await self._check_user_node_access(username, new_base_url):
                                logger.warning(
                                    f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                                )
                                tried_nodes.add(new_base_url)
                                continue
                            logger.info(
                                f"[NODE RETRY] {current_base_url} → {new_base_url} "
                                f"({new_node_type}) model={current_model}"
                            )
                            current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                            current_api_key = new_api_key
                            current_headers = new_headers
                            current_node_type = new_node_type
                            current_data = await self._rebind_body_to_node(
                                current_data, rsnap, new_base_url
                            )
                            last_error = HTTPException(
                                status_code=response.status_code,
                                detail=f"Upstream error: {error_text}"
                            )
                            continue
                        logger.info(f"[NODE RETRY] No more nodes for model {current_model}")

                    failed_for_group = rsnap.get('model') or rsnap.get('name') or current_model
                    fallback_state = await self._apply_model_group_fallback(
                        original_group=original_group,
                        failed_base_url=current_base_url,
                        failed_for_group=failed_for_group,
                        tried_models=tried_models,
                        original_data=data,
                        current_data=current_data,
                        rsnap=rsnap,
                        endpoint=endpoint,
                        exclude_scoped=exclude_scoped,
                        bypass_node_access=bypass_node_access,
                        username=username,
                        tried_nodes=tried_nodes,
                        routing_catalog_names=routing_catalog_names,
                        status_code=response.status_code,
                        attempt=attempt,
                        needs_vision=needs_vision,
                    )
                    if fallback_state:
                        (
                            current_data,
                            current_url,
                            current_api_key,
                            current_headers,
                            current_node_type,
                            allowed_node_ids,
                        ) = fallback_state
                        last_error = HTTPException(
                            status_code=response.status_code,
                            detail=f"Upstream error: {error_text}",
                        )
                        continue

                    # No failover - raise error
                    raise HTTPException(
                        status_code=response.status_code,
                        detail=f"Ollama error: {error_text}"
                    )

                # Success! Process response
                await self._record_node_metric_bg(
                    current_base_url, self._elapsed_ms(attempt_started), ok=True
                )
                try:
                    response_data = response.json()
                except:
                    if username and model_name:
                        await self._log_user_activity(
                            username=username,
                            model_name=model_name,
                            request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                            prompt_tokens=0,
                            completion_tokens=0,
                            total_tokens=0,
                            source=source or self._detect_request_source(endpoint),
                            url_path=url_path or endpoint
                        )
                    return response.text

                # Map model names in response
                if endpoint == "/api/tags":
                    response_data = self._map_models_list(response_data)
                elif endpoint == "/v1/models":
                    response_data = self._map_openai_models_list(response_data)
                elif is_openai_endpoint:
                    response_data = await self._map_model_from_ollama(response_data, override_model=response_model)
                elif bridged and is_embed_endpoint(endpoint):
                    response_data = openai_embed_to_ollama(
                        response_data, endpoint, response_model or model_mapper.get_display_model_name(current_model),
                    )
                elif bridged and isinstance(response_data, dict) and "choices" in response_data:
                    response_data = openai_completion_to_ollama(
                        response_data, response_model or model_mapper.get_display_model_name(current_model),
                    )
                else:
                    response_data = self._map_native_ollama_response(response_data)
                    # Native Ollama bodies name the model in `model` (chat /
                    # generate) or `name` (show).
                    if response_model and isinstance(response_data, dict):
                        for key in ('model', 'name'):
                            if key in response_data:
                                response_data[key] = response_model

                # Extract token usage for logging
                prompt_tokens = 0
                completion_tokens = 0
                total_tokens = 0

                if isinstance(response_data, dict):
                    if 'prompt_eval_count' in response_data:
                        prompt_tokens = response_data.get('prompt_eval_count', 0)
                    if 'eval_count' in response_data:
                        completion_tokens = response_data.get('eval_count', 0)
                    if 'total_duration' in response_data and 'load_duration' in response_data:
                        total_tokens = prompt_tokens + completion_tokens

                    if 'usage' in response_data:
                        usage = response_data['usage']
                        request_facts.note_usage(usage)
                        prompt_tokens = usage.get('prompt_tokens', 0)
                        completion_tokens = usage.get('completion_tokens', 0)
                        total_tokens = usage.get('total_tokens', 0)

                # Log user activity
                if username and model_name:
                    duration_ms = int((time.monotonic() - start_time) * 1000)
                    await self._log_user_activity(
                        username=username,
                        model_name=model_name,
                        request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        total_tokens=total_tokens or (prompt_tokens + completion_tokens),
                        status_code=200,
                        duration_ms=duration_ms,
                        source=source or self._detect_request_source(endpoint),
                        url_path=url_path or endpoint
                    )

                return response_data

            except httpx.RequestError as e:
                logger.warning(
                    f"[{provider_label}] connection failed model={current_model} "
                    f"host={current_base_url}: {e}"
                )
                await self._record_node_metric_bg(
                    current_base_url, self._elapsed_ms(attempt_started), ok=False
                )

                # === NODE-LEVEL RETRY ===
                if attempt < max_failover_retries:
                    tried_nodes.add(current_base_url)
                    await self._mark_node_fail_cache(
                        original_group, current_base_url, 503,
                        member_name=self._fail_cache_member(rsnap, current_model),
                    )

                    new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                        current_model, exclude_nodes=list(tried_nodes),
                        exclude_scoped=exclude_scoped,
                        allowed_node_ids=allowed_node_ids,
                        routing_catalog_names=routing_catalog_names,
                        strict_allowed_nodes=strict_allowed_nodes,
                        node_priority_overrides=node_priority_overrides,
                    )
                    if new_base_url:
                        if not bypass_node_access and username and not await self._check_user_node_access(username, new_base_url):
                            logger.warning(
                                f"[NODE RETRY] User '{username}' denied failover node {new_base_url}"
                            )
                            tried_nodes.add(new_base_url)
                            continue
                        logger.info(
                            f"[NODE RETRY] {current_base_url} → {new_base_url} "
                            f"({new_node_type}) model={current_model}"
                        )
                        current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type)
                        current_api_key = new_api_key
                        current_headers = new_headers
                        current_node_type = new_node_type
                        current_data = await self._rebind_body_to_node(
                            current_data, rsnap, new_base_url
                        )
                        last_error = HTTPException(
                            status_code=503,
                            detail=f"Failed to connect to Ollama: {str(e)}"
                        )
                        continue
                    logger.info(f"[NODE RETRY] No more nodes available for model {current_model}")

                # === MODEL-LEVEL FALLBACK ===
                if original_group and attempt < max_failover_retries and _group_fallback_ok_ctx.get():
                    failed_for_group = rsnap.get('model') or rsnap.get('name') or current_model
                    # A node that cannot be reached counts as a 503 to the
                    # group's flow, which then decides who is next.
                    fallback_model, flow_decided = await self._flow_next_member(
                        original_group, current_data, 503, current_base_url,
                    )
                    if not flow_decided:
                        fallback_model = self._get_fallback_model(
                            original_group, failed_for_group, tried_models, needs_vision
                        )

                    if fallback_model and (flow_decided or fallback_model not in tried_models):
                        logger.warning(f"[FAILOVER] Connection error, trying fallback model: {fallback_model}")
                        tried_models.add(fallback_model)
                        await live_events.update_current(model=fallback_model)

                        current_data = data.copy() if data else {}
                        current_data['model'] = fallback_model
                        current_data = await self._resolve_model_groups(current_data)
                        rsnap.clear()
                        for snap_key in ('model', 'name', 'source', 'destination'):
                            v = current_data.get(snap_key)
                            if isinstance(v, str):
                                rsnap[snap_key] = v

                        # See _apply_model_group_fallback for why this lookup is needed:
                        # a member's own real name isn't a group, so re-resolving it
                        # yields no preferred nodes without this explicit fetch.
                        fallback_member = model_group_manager.get_member_by_display_name(original_group, fallback_model)
                        if fallback_member:
                            member_pids = model_group_manager.preferred_node_ids_for_member(fallback_member)
                            if member_pids:
                                current_data['_preferred_node_ids'] = member_pids
                            member_overrides = model_group_manager.node_priority_overrides_for_member(fallback_member)
                            if member_overrides:
                                current_data['_node_priority_overrides'] = member_overrides

                        fb_display = current_data.get('model') or current_data.get('name')
                        fb_allowed, fb_overrides = self._prepare_routing_allowed(current_data, fb_display)
                        new_base_url, new_api_key, new_node_type, new_headers, _ = await self._select_node_url(
                            fb_display or fallback_model,
                            exclude_scoped=exclude_scoped,
                            allowed_node_ids=fb_allowed,
                            routing_catalog_names=routing_catalog_names,
                            node_priority_overrides=fb_overrides,
                        )
                        if not bypass_node_access and new_base_url and username and not await self._check_user_node_access(username, new_base_url):
                            logger.warning(f"[FAILOVER] User '{username}' denied access to fallback node {new_base_url}, skipping")
                            tried_nodes.add(new_base_url)
                            new_base_url = None
                        current_url = _compose_upstream_url(new_base_url, endpoint, new_node_type) if new_base_url else ""
                        if new_base_url:
                            tried_nodes.add(new_base_url)
                            current_api_key = new_api_key
                            current_headers = new_headers
                            current_node_type = new_node_type
                            allowed_node_ids = fb_allowed
                            current_data = await self._rebind_body_to_node(
                                current_data, rsnap, new_base_url
                            )

                        last_error = HTTPException(
                            status_code=503,
                            detail=f"Failed to connect to Ollama: {str(e)}"
                        )
                        continue

                raise HTTPException(
                    status_code=503,
                    detail=f"Failed to connect to Ollama: {str(e)}"
                )

            except HTTPException:
                raise

            except Exception as e:
                await self._record_node_metric_bg(
                    current_base_url, self._elapsed_ms(attempt_started), ok=False
                )
                raise HTTPException(
                    status_code=500,
                    detail=f"Proxy error: {str(e)}"
                )

        # All retries exhausted
        duration_ms = int((time.monotonic() - start_time) * 1000)
        error_msg = str(last_error.detail) if last_error else "All fallback attempts failed"
        error_status = last_error.status_code if last_error else 500
        if username and model_name:
            await self._log_user_activity(
                username=username,
                model_name=model_name,
                request_type=endpoint.replace('/api/', '').replace('/v1/', '') if endpoint != '/api/chat' else 'chat/completions',
                status_code=error_status,
                duration_ms=duration_ms,
                error_message=error_msg[:500],
                source=source or self._detect_request_source(endpoint),
                url_path=url_path or endpoint
            )
        if last_error:
            raise last_error
        raise HTTPException(
            status_code=500,
            detail="All fallback attempts failed"
        )


    async def get_node_url(self, model_name: str = "") -> str:
        """Public helper: get the best node URL for a given model (using load balancer)."""
        await self._ensure_mappings_loaded()
        try:
            base_url, _, _, _, _ = await self._select_node_url(model_name, exclude_scoped=True)
            return base_url
        except Exception:
            return self.base_url

    async def stream_ollama(self, data: Dict[str, Any], model_name: str = "", username: Optional[str] = None) -> AsyncGenerator[bytes, None]:
        """Public helper: return raw SSE bytes stream for a chat completion.
        Caller must wrap in StreamingResponse."""
        from fastapi.responses import StreamingResponse  # type: ignore
        # Delegate to proxy_request for full failover and logging logic,
        # but unwrap the StreamingResponse by consuming its internal iterator.
        resp = await self.proxy_request(
            method="POST",
            endpoint="/v1/chat/completions",
            data=data,
            stream=True,
            username=username,
        )
        # FastAPI StreamingResponse stores body_iterator internally
        # (it may be a starlette Response or our own StreamingResponse)
        if hasattr(resp, "body_iterator"):
            async for chunk in resp.body_iterator:  # type: ignore
                yield chunk  # type: ignore
        elif hasattr(resp, "__aiter__"):
            async for chunk in resp:
                yield chunk
        else:
            raise RuntimeError("Unexpected response type from proxy_request")


# Global proxy instance
ollama_proxy = OllamaProxy()
