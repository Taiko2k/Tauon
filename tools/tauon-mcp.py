#!/usr/bin/env python3
"""Tauon Music Box MCP server.

Exposes a running Tauon instance to MCP clients (LLM agents) over its loopback API
(127.0.0.1:7813, enabled in Tauon under Options → Connect → Enable MCP control).
Stdlib only; speaks raw
JSON-RPC 2.0 over stdio as per the Model Context Protocol.

Usage in an MCP client config:
    {"command": "python3", "args": ["/path/to/tools/tauon-mcp.py"]}
"""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7813"
PROTOCOL_VERSION = "2025-03-26"

TOOLS = [
	{
		"name": "tauon_state",
		"description": "What Tauon is playing right now: track, position, shuffle/repeat, queue length.",
		"inputSchema": {"type": "object", "properties": {}},
	},
	{
		"name": "tauon_playback",
		"description": "Control playback in the running Tauon instance.",
		"inputSchema": {
			"type": "object",
			"required": ["cmd"],
			"properties": {
				"cmd": {"type": "string", "enum": [
					"play", "pause", "playpause", "stop", "next", "previous", "shuffle", "repeat", "randomalbum",
				]},
			},
		},
	},
	{
		"name": "tauon_search_library",
		"description": (
			"Search the local music library. Returns tracks with id, title, artist, album, "
			"plays (estimated play count), playtime_seconds and rating (0-10, 10 = loved). "
			"Use min_rating=10 for loved tracks; sort by plays for most-played."
		),
		"inputSchema": {
			"type": "object",
			"properties": {
				"q": {"type": "string", "description": "Substring match on title/artist/album"},
				"min_rating": {"type": "integer", "minimum": 0, "maximum": 10},
				"sort": {"type": "string", "enum": ["plays", "rating", "title"], "default": "plays"},
				"limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
			},
		},
	},
	{
		"name": "tauon_create_playlist",
		"description": (
			"Create a playlist from track ids (ids come from tauon_search_library). If a playlist "
			"with the same name exists its contents are replaced, so this is safe to re-run. "
			"Set play=true to start playing it."
		),
		"inputSchema": {
			"type": "object",
			"required": ["name", "track_ids"],
			"properties": {
				"name": {"type": "string"},
				"track_ids": {"type": "array", "items": {"type": "integer"}},
				"play": {"type": "boolean", "default": False},
			},
		},
	},
	{
		"name": "tauon_smart_playlist",
		"description": (
			"Create or update a Tauon smart playlist (generator playlist) from a generator code. "
			"Unlike tauon_create_playlist, the contents are derived from rules and refresh automatically "
			"when the library changes. Re-sending the same name updates the existing playlist's rules. "
			"Code format: space-separated steps in order [source] add… filter… sort… limit… [auto].\n"
			"  source: s \"Playlist name\" (from playlist) | self (this playlist) | clr (clear first)\n"
			"  add:    a (all tracks — required when no source step) | a \"Artist Name\" (by artist) | g \"genre\" | f \"text\" (search match) | p \"folder path\" | lb \"label\" | ext \"flac\" (file type)\n"
			"  filter: l (loved) | rat>4 / rat=5 (rating, halves ok) | rata>3 (album rating) | pc>10 (played >10 times) "
			"| pt<600 (play time seconds) | d>4 (length minutes) | y>=2020 (year) | sk>5 (skips) | ly (has lyrics) "
			"| today (released on this day) | norat (unrated) | fx \"text\" (exclude match) | ax \"Artist\" (exclude artist) | px \"Playlist\" (not in playlist)\n"
			"  sort:   st (shuffle) | ra (shuffle albums) | rv (reverse) | ar> (artist A-Z) | aa> (album artist) "
			"| y> (newest first, y< oldest) | rat> (highest rating first) | pt> (most play time) | m> (recently modified) "
			"| tn (track number) | path (file path)\n"
			"  limit:  n50 (keep first 50 tracks) | t120 (stop at 120 minutes)\n"
			"  auto:   auto-update on library change (appended automatically if omitted)\n"
			"Examples: 'a l st' = all loved, shuffled. 'f techno rat>4 n50' = top 50 tracks matching techno rated above 4 stars. "
			"'a pc>20 d>5 ra' = well-played long tracks, albums shuffled. Invalid codes are rejected with an explanation."
		),
		"inputSchema": {
			"type": "object",
			"required": ["name", "code"],
			"properties": {
				"name": {"type": "string"},
				"code": {"type": "string", "description": "Generator code, see description"},
			},
		},
	},
	{
		"name": "tauon_list_smart_playlists",
		"description": "List the existing smart playlists with their generator code and current track count.",
		"inputSchema": {"type": "object", "properties": {}},
	},
	{
		"name": "tauon_set_rating",
		"description": "Rate a track 0-10 (10 = loved). Stored in Tauon's database; tag writing follows the user's rating settings.",
		"inputSchema": {
			"type": "object",
			"required": ["track_id", "rating"],
			"properties": {
				"track_id": {"type": "integer"},
				"rating": {"type": "integer", "minimum": 0, "maximum": 10},
			},
		},
	},
]


def api(path: str, payload: dict | None = None) -> object:
	data = json.dumps(payload).encode() if payload is not None else None
	req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
	with urllib.request.urlopen(req, timeout=10) as resp:
		return json.loads(resp.read())


def handle_call(name: str, args: dict) -> str:
	try:
		if name == "tauon_state":
			return json.dumps(api("/state"))
		if name == "tauon_playback":
			return json.dumps(api("/command", {"cmd": args.get("cmd", "")}))
		if name == "tauon_search_library":
			query = urllib.parse.urlencode({
				k: v for k, v in args.items() if v is not None and k in ("q", "min_rating", "sort", "limit")
			})
			return json.dumps(api(f"/library?{query}"))
		if name == "tauon_create_playlist":
			return json.dumps(api("/playlist", {
				"name": args.get("name", ""),
				"ids": args.get("track_ids", []),
				"play": bool(args.get("play", False)),
			}))
		if name == "tauon_smart_playlist":
			return json.dumps(api("/smart_playlist", {
				"name": args.get("name", ""),
				"code": args.get("code", ""),
			}))
		if name == "tauon_list_smart_playlists":
			return json.dumps(api("/smart"))
		if name == "tauon_set_rating":
			return json.dumps(api("/rating", {"id": args.get("track_id"), "rating": args.get("rating")}))
		return json.dumps({"error": f"unknown tool {name}"})
	except urllib.error.HTTPError as err:
		try:
			return err.read().decode()
		except Exception:  # noqa: BLE001
			return json.dumps({"error": f"HTTP {err.code}"})
	except urllib.error.URLError:
		return json.dumps({"error": "Tauon is not running (nothing listening on 127.0.0.1:7813)"})
	except Exception as exc:  # noqa: BLE001 - report anything back to the agent
		return json.dumps({"error": str(exc)})


def send(msg: dict) -> None:
	sys.stdout.write(json.dumps(msg) + "\n")
	sys.stdout.flush()


def main() -> None:
	for line in sys.stdin:
		line = line.strip()
		if not line:
			continue
		try:
			req = json.loads(line)
		except ValueError:
			continue

		method = req.get("method")
		req_id = req.get("id")
		params = req.get("params") or {}

		if method == "initialize":
			send({
				"jsonrpc": "2.0", "id": req_id,
				"result": {
					"protocolVersion": PROTOCOL_VERSION,
					"capabilities": {"tools": {}},
					"serverInfo": {"name": "tauon-mcp", "version": "1.0.0"},
				},
			})
		elif method == "ping":
			send({"jsonrpc": "2.0", "id": req_id, "result": {}})
		elif method == "tools/list":
			send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
		elif method == "tools/call" and req_id is not None:
			text = handle_call(params.get("name", ""), params.get("arguments") or {})
			send({
				"jsonrpc": "2.0", "id": req_id,
				"result": {"content": [{"type": "text", "text": text}]},
			})
		elif req_id is not None:
			send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"method not found: {method}"}})
		# notifications (no id): no response


if __name__ == "__main__":
	main()
