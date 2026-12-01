"""Call the Order Analyzer connector directly (for tools added after this Claude session started). Usage: python3 tools/mcp-call.py <tool> '<json args>'  or  --init. A string value "@base64:/path" sends that file, base64-encoded. Reads the key via mcp-headers.sh; never prints it."""
import json, subprocess, sys, urllib.request, os
URL = "http://100.72.86.71:30230/mcp"
helper = os.path.expanduser("~/AI-Sandbox/3D Mountables/order-analyzer/tools/mcp-headers.sh")
headers = json.loads(subprocess.run(["sh", helper], capture_output=True, text=True, check=True).stdout)
headers.update({"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
def rpc(method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params is not None else {})}
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers=headers, method="POST")
    return json.load(urllib.request.urlopen(req, timeout=120))
if sys.argv[1] == "--init":
    r = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "cli", "version": "1"}})
    print(r["result"]["serverInfo"])
    print(sorted(t["name"] for t in rpc("tools/list")["result"]["tools"]))
else:
    import base64
    args = json.loads(sys.argv[2] if len(sys.argv) > 2 else "{}")
    for k, v in list(args.items()):          # "@base64:/path/to/file" sends that file's bytes, base64-encoded
        if isinstance(v, str) and v.startswith("@base64:"):
            args[k] = base64.b64encode(open(os.path.expanduser(v[8:]), "rb").read()).decode()
    r = rpc("tools/call", {"name": sys.argv[1], "arguments": args})["result"]
    print(("ERROR: " if r.get("isError") else "") + r["content"][0]["text"])
