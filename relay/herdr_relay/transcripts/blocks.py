"""Which store a pane's transcript comes from, and whether it may be streamed.

Only Claude supports a working-directory fallback. OpenCode can start in a
directory with historical sessions before assigning the new pane a session ID.
"""
import hashlib
import json
import os
import re
import secrets
from typing import NamedTuple

from .. import config, state
from . import claude, codex, opencode, refs

def _transcript(pane_id, block_limit=config.TRANSCRIPT_BLOCK_LIMIT, max_bytes=None, host_id=None, split_result=None):
    """Resolve and parse one pane transcript, keeping the security checks in one place."""
    key, info, ref = state.transcript_route(host_id, pane_id)
    if info is None:
        return None, None, None
    blocks, signature, meta = _read_transcript(info, ref, block_limit, max_bytes, split_result)
    if not state.route_current(key, info):
        return None, None, None
    return blocks, signature, meta


def _read_transcript(info, ref, block_limit, max_bytes, split_result=None):
    cwd, agent, remote, ambiguous = info
    usable_ref = refs.validated(agent, ref)
    if agent == "claude":
        if not usable_ref and (ref is not state.NO_REF or not cwd or ambiguous):
            return None, None, None
        try:
            transcript_kwargs = {"max_bytes": max_bytes}
            if usable_ref and usable_ref["kind"] == "path":
                path, body = claude.read_transcript(
                    cwd, remote, path=usable_ref["value"], **transcript_kwargs
                )
            elif usable_ref:
                transcript_path = os.path.join(
                    config.CLAUDE_PROJECTS, claude.claude_project_dir(cwd), usable_ref["value"] + ".jsonl"
                ) if cwd else None
                path, body = claude.read_transcript(
                    cwd, remote, path=transcript_path, **transcript_kwargs
                )
            else:
                path, body = claude.read_transcript(cwd, remote, **transcript_kwargs)
        except Exception:
            return None, None, None
        if not body:
            return None, None, None
        blocks = (claude.transcript_to_blocks(body, limit=block_limit, split_result=split_result)
                  if split_result else claude.cached_transcript_to_blocks(path, body, limit=block_limit))
        return blocks, hash((path, len(body), hash(body))), {"source": path, "truncated": len(body) >= int(max_bytes or config.TRANSCRIPT_MAX_BYTES)}
    if agent == "opencode" and not usable_ref:
        # Omitting output_blocks leaves the client's previous transcript intact.
        # Give an empty window a stable signature so it is only pushed once.
        return [], "opencode-unbound", None
    if not usable_ref or agent not in ("codex", "opencode"):
        return None, None, None
    if agent == "codex":
        path, body = codex.read_rollout(usable_ref["value"], remote, max_bytes=max_bytes)
        if not body:
            return None, None, None
        blocks = (codex.rollout_to_blocks(body, limit=block_limit, split_result=split_result)
                  if split_result else claude.cached_transcript_to_blocks(
                      path, body, limit=block_limit, parse=codex.rollout_to_blocks
                  ))
        return blocks, hash((path, len(body), hash(body))), {"source": path, "truncated": len(body) >= int(max_bytes or config.TRANSCRIPT_MAX_BYTES)}
    document = opencode.read_opencode(usable_ref["value"], remote)
    if not document:
        return None, None, None
    blocks = opencode.opencode_to_blocks(document, limit=block_limit)
    return blocks, hash(json.dumps(document, sort_keys=True)), {"source": document.get("session_id"), "truncated": False}


def pane_blocks(pane_id, host_id=None):
    """(blocks, signature) for a pane's transcript, else (None, None)."""
    blocks, signature, meta = _transcript(pane_id, host_id=host_id)
    if blocks and meta and meta.get("source"):
        signature = TailSignature(signature, generation(host_id, pane_id, meta["source"], blocks[0]))
    return blocks, signature


# Opaque per-process fingerprints avoid exposing a local transcript path on the wire.
# Binding the cursor block as well as the source detects a rewritten positional ID.
_GENERATION_KEY = secrets.token_bytes(32)


class TailSignature(NamedTuple):
    signature: object
    generation: str


def generation(host_id, pane_id, source, anchor):
    def fingerprint(value):
        data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.blake2s(data, key=_GENERATION_KEY, digest_size=16).hexdigest()

    # A wider JSONL read can see a call that the tail missed. Preserve the
    # standalone result boundary for that request rather than folding it away.
    split = anchor.get("kind") == "tool" and anchor.get("label") == "Tool result"
    if anchor.get("kind") in ("tool", "diff") and not split:
        # Appending a result or evicting an old preview must not change the
        # identity of the call. Claude and Codex append previews to text too.
        dynamic = {"result", "result_truncated", "error"}
        if not anchor["id"].startswith("o:"):
            dynamic.add("text")
        anchor = {k: v for k, v in anchor.items() if k not in dynamic}
    clean = {k: re.sub(r"[\ud800-\udfff]", "�", v) if isinstance(v, str) else v
             for k, v in anchor.items()}
    return fingerprint([host_id, pane_id, source]) + "." + fingerprint(clean) + (".result" if split else "")


def add_history_cursor(frame, signature):
    if isinstance(signature, TailSignature):
        frame["source_generation"] = signature.generation


def history_response(msg):
    """Read history without touching terminal content, dialogs or live delivery signatures."""
    from .. import protocol

    request_id = msg["request_id"]
    host, pane, before = msg.get("host_id"), msg.get("pane_id"), msg.get("before")
    token = msg.get("source_generation")
    if not all(isinstance(value, str) and value for value in (host, pane, before, token)):
        return protocol.command_error(request_id, "INVALID_REQUEST", "Missing history cursor or pane")
    limit = msg.get("block_limit", config.TRANSCRIPT_BLOCK_LIMIT)
    budget = msg.get("max_bytes", config.TRANSCRIPT_PAGE_MAX_BYTES)
    if not all(type(value) is int and value > 0 for value in (limit, budget)):
        return protocol.command_error(request_id, "INVALID_REQUEST", "Invalid page limits")
    budget = min(budget, config.TRANSCRIPT_PAGE_MAX_BYTES)
    blocks, _, meta = _transcript(
        pane, block_limit=config.TRANSCRIPT_HISTORY_BLOCK_LIMIT,
        max_bytes=config.TRANSCRIPT_HISTORY_MAX_BYTES, host_id=host,
        split_result=before if token.endswith(".result") else None,
    )
    if not blocks or not meta or not meta.get("source"):
        return protocol.command_error(request_id, "HISTORY_UNAVAILABLE", "Transcript unavailable")
    anchors = [b for b in blocks if b.get("id") == before]
    if len(anchors) != 1 or generation(host, pane, meta["source"], anchors[0]) != token:
        return protocol.command_error(request_id, "INVALID_CURSOR", "Transcript changed. Refresh the pane.")
    page, total, more, cursor = paginate_blocks(blocks, limit, before, budget)
    # Legacy pages allow a single oversized item. The negotiated path has a strict
    # compact UTF-8 array budget, including commas and brackets.
    while len(json.dumps(page, separators=(",", ":"), ensure_ascii=False).encode()) > budget:
        if len(page) <= 1:
            return protocol.command_error(request_id, "HISTORY_TOO_LARGE", "History block exceeds page limit")
        page.pop(0)
        more, cursor = True, page[0]["id"]
    response = {
        "type": "pane_history", "request_id": request_id, "host_id": host, "pane_id": pane,
        "before": before, "source_generation": token, "output_blocks": page,
        "output_total": total, "output_has_more": more,
    }
    if more:
        response["output_next_cursor"] = cursor
        response["next_source_generation"] = generation(host, pane, meta["source"], page[0])
    if meta.get("truncated"):
        response["output_truncated"] = True
    return response


def paginate_blocks(blocks, limit=config.TRANSCRIPT_BLOCK_LIMIT,
                    before=None, max_bytes=config.TRANSCRIPT_PAGE_MAX_BYTES):
    """Return an oldest-first page walking backwards from ``before``.

    Cursors are block IDs, so append-only transcript growth does not invalidate a caller's
    position. The byte budget is measured on UTF-8 JSON and always yields one block when the
    newest block itself exceeds the configured budget.
    """
    if not isinstance(blocks, list):
        return [], 0, False, None
    try:
        limit = max(1, min(int(limit), config.TRANSCRIPT_HISTORY_BLOCK_LIMIT))
    except (TypeError, ValueError):
        limit = config.TRANSCRIPT_BLOCK_LIMIT
    try:
        max_bytes = max(1, min(int(max_bytes), config.TRANSCRIPT_PAGE_MAX_BYTES))
    except (TypeError, ValueError):
        max_bytes = config.TRANSCRIPT_PAGE_MAX_BYTES
    end = len(blocks)
    if isinstance(before, str) and before:
        found = False
        for index, block in enumerate(blocks):
            if isinstance(block, dict) and block.get("id") == before:
                end = index
                found = True
                break
        if not found:
            # A cursor from another session or a rewritten transcript must not
            # silently restart at the newest page, or a client can loop forever.
            return [], len(blocks), False, None
    start = end
    repaired = {}
    used = 0
    while start > 0 and end - start < limit:
        block = blocks[start - 1]
        encoded = json.dumps(block, ensure_ascii=False, separators=(",", ":"))
        try:
            cost = len(encoded.encode("utf-8"))
        except UnicodeEncodeError:
            # JSON stores may contain escaped lone surrogates. Never mutate
            # a cached transcript or lose the rest of the page to one part.
            encoded = re.sub(r"[\ud800-\udfff]", "�", encoded)
            repaired[start - 1] = json.loads(encoded)
            cost = len(encoded.encode("utf-8"))
        if start < end and used + cost > max_bytes:
            break
        used += cost
        start -= 1
    page = blocks[start:end]
    for index, replacement in repaired.items():
        if index >= start:
            page[index - start] = replacement
    has_more = start > 0
    return page, len(blocks), has_more, (page[0].get("id") if has_more and page else None)


def pane_block_page(pane_id, limit=config.TRANSCRIPT_BLOCK_LIMIT, before=None,
                    max_bytes=config.TRANSCRIPT_PAGE_MAX_BYTES, host_id=None):
    """Return a bounded transcript page and pagination metadata for native history clients."""
    blocks, signature, meta = _transcript(
        pane_id,
        block_limit=config.TRANSCRIPT_HISTORY_BLOCK_LIMIT,
        max_bytes=config.TRANSCRIPT_HISTORY_MAX_BYTES,
        host_id=host_id,
        split_result=before if isinstance(before, str) and (":result:" in before or before.startswith("c:")) else None,
    )
    if blocks is None:
        return None, signature, {"total": 0, "has_more": False, "next_cursor": None, **(meta or {})}
    page, total, has_more, next_cursor = paginate_blocks(blocks, limit, before, max_bytes)
    return page, signature, {
        "total": total,
        "has_more": has_more,
        "next_cursor": next_cursor,
        **(meta or {}),
    }
