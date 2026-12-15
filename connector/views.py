"""The MCP endpoint (Streamable HTTP, JSON responses, no server-sent events) and the Claude page."""
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from orderanalyzer.version import VERSION

from . import tools
from .models import AccessKey, Change

log = logging.getLogger("connector")

SERVER = {"name": "order-analyzer", "version": VERSION}
INSTRUCTIONS = (
    "Order Analyzer is the 3D Mountables profit tool: unit costs from supply purchases and per-size recipes, "
    "and real Etsy orders with fees. Start with `overview`. Money values are strings in dollars. "
    "Edit tools change the owner's live data and are logged on the app's Claude page; there are no deletes. "
    "Settings change through update_settings (change fee rates and the sale % only when the owner asks); "
    "the Etsy connection is read-only here."
)
LATEST = "2025-06-18"


def rpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def rpc_error(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle(msg, key):
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
    if "id" not in msg:                       # a notification (e.g. notifications/initialized): no reply
        return None
    mid, method, params = msg["id"], msg["method"], msg.get("params") or {}
    if method == "initialize":
        return rpc_result(mid, {"protocolVersion": params.get("protocolVersion") or LATEST,
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": SERVER, "instructions": INSTRUCTIONS})
    if method == "ping":
        return rpc_result(mid, {})
    if method == "tools/list":
        return rpc_result(mid, {"tools": [
            {"name": t.name, "description": t.description, "inputSchema": t.schema,
             "annotations": {"readOnlyHint": not t.write, "destructiveHint": False, "idempotentHint": not t.write}}
            for t in tools.TOOLS.values()]})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        try:
            data = tools.call(name, args, key)
            text, is_error = json.dumps(data, cls=DjangoJSONEncoder, indent=1), False
        except tools.ToolError as e:
            text, is_error = f"Error: {e}", True
        except Exception as e:             # report, don't crash the connection
            log.exception("connector tool %s failed", name)
            text, is_error = f"Error: unexpected failure in {name}: {e!r}", True
        return rpc_result(mid, {"content": [{"type": "text", "text": text}], "isError": is_error})
    return rpc_error(mid, -32601, f"Method not found: {method}")


@csrf_exempt
def mcp(request):
    if request.method != "POST":
        resp = HttpResponse("This MCP endpoint takes POST requests only.", status=405, content_type="text/plain")
        resp["Allow"] = "POST"
        return resp
    # Browsers send Origin; MCP clients like Claude Code don't. Refuse cross-site browser calls.
    origin = request.headers.get("Origin")
    if origin and origin not in settings.CSRF_TRUSTED_ORIGINS:
        return JsonResponse({"error": "origin not allowed"}, status=403)
    auth = request.headers.get("Authorization", "")
    raw = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("X-Api-Key", "")
    key = AccessKey.verify(raw)
    if key is None:
        # Deliberately no WWW-Authenticate header: that would send Claude Code looking for OAuth.
        return JsonResponse({"error": "Missing or invalid key. Create one on the app's Claude page."}, status=401)
    try:
        payload = json.loads(request.body or b"null")
    except ValueError:
        return JsonResponse(rpc_error(None, -32700, "Parse error"), status=400)
    if isinstance(payload, list):
        replies = [r for r in (handle(m, key) for m in payload) if r is not None]
        return JsonResponse(replies, safe=False) if replies else HttpResponse(status=202)
    reply = handle(payload, key)
    return JsonResponse(reply) if reply is not None else HttpResponse(status=202)


# ---------------------------------------------------------------- the Claude page
def claude_page(request, new_key=None):
    return render(request, "connector/claude.html", {
        "keys": AccessKey.objects.all(), "changes": Change.objects.select_related("key")[:150],
        "new_key": new_key, "tool_list": tools.TOOLS.values(),
        "mcp_path": request.build_absolute_uri("/mcp"),
    })


@require_POST
def key_new(request):
    key, raw = AccessKey.issue(request.POST.get("name", "").strip()[:60])
    # Shown once, in this response only (never in a cookie, a log or a redirect).
    return claude_page(request, new_key=raw)


@require_POST
def key_revoke(request, pk):
    key = get_object_or_404(AccessKey, pk=pk)
    key.revoked = True
    key.save(update_fields=["revoked"])
    messages.success(request, f"Key “{key.name}” ({key.prefix}…) revoked. Anything using it is cut off now.")
    return redirect("claude")
