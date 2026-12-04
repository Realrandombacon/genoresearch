"""
Tool call parsing — extract TOOL: name(args) from LLM responses.

Robust to "human-style" calls from reasoning models (GLM, etc.) that write
long prose arguments full of unescaped commas, embedded quotes, and even
JSON-ish lists. For fixed-signature content functions like
save_finding(title, description, evidence), arguments that get over-split are
reassembled so no content is lost.
"""

import re

# Pattern: TOOL: function_name(...)
# Also catches Qwen markdown variants like **Tool Call:** func(), **TOOL:** func(), etc.
TOOL_START_PATTERN = re.compile(
    r"(?:\*{0,2}Tool(?:\s*Call)?:?\*{0,2}|TOOL:)\s*(\w+)\(", re.IGNORECASE
)

# XML tool-call format emitted by some cloud reasoning models (e.g.
# deepseek-v4-pro:cloud): a <tool_calls> block with one or more <invoke> entries,
# each carrying named <parameter> children. The orchestrator runs one tool per
# turn, so only the FIRST <invoke> is returned; the model re-emits the rest in
# later turns (same rhythm as the TOOL: format).
_XML_INVOKE_RE = re.compile(r"<invoke\s+name\s*=\s*\"([^\"]+)\"\s*>(.*?)</invoke>", re.S | re.I)
_XML_PARAM_RE = re.compile(r"<parameter\s+name\s*=\s*\"([^\"]+)\"[^>]*>(.*?)</parameter>", re.S | re.I)

# A positional arg vs a kwarg: kwargs look like `name=...` (identifier then '=').
_KWARG_RE = re.compile(r"^[A-Za-z_]\w*\s*=")

# Labels that mark the start of a structured evidence block in a save_finding call.
_EVIDENCE_LABELS = (
    "interpro:", "uniprot:", "string:", "alphafold:", "clinvar:", "hpa:",
    "blast:", "literature:", "conservation:", "evidence:", "semantic scholar:",
    "pfam:", "go:", "sequence:", "structure:", "expression:",
)


def parse_tool(text: str):
    """Extract a tool call from an LLM response.

    Recognizes two formats:
      1. TOOL: name(args)  (and Qwen markdown variants) — the historical format.
      2. XML <tool_calls><invoke name="..."><parameter ...>...</parameter>
         </invoke></tool_calls> — emitted by cloud reasoning models such as
         deepseek-v4-pro:cloud. Only the first <invoke> is used (one tool/turn).

    Returns (name, args, kwargs) or None.
    """
    match = TOOL_START_PATTERN.search(text)
    if not match:
        return _parse_xml_tool_calls(text)

    name = match.group(1)

    # save_finding uses a verbatim XML-tagged blob contract: content between
    # <title>/<description>/<evidence> tags is captured as-is, so commas, quotes,
    # parentheses and newlines in the prose are never a problem. Try that first;
    # fall back to legacy comma-arg parsing if the tags are absent (older format).
    if name.lower() == "save_finding":
        blob = _extract_finding_blob(text[match.end():])
        if blob is not None:
            return name, [], blob

    # Find the matching closing paren, respecting quotes and nested brackets.
    start = match.end()  # position right after the opening '('
    raw_args = _extract_balanced_args(text, start)
    if raw_args is None:
        raw_args = ""

    raw_args = raw_args.strip()

    if not raw_args:
        return name, [], {}

    args = []
    kwargs = {}
    for part in _split_args(raw_args):
        part = part.strip()
        if not part:
            continue
        if _KWARG_RE.match(part) and not part.startswith(("'", '"', "[")):
            key, val = part.split("=", 1)
            kwargs[key.strip()] = _cast(val.strip())
        else:
            args.append(_cast(part))

    # Reassemble over-split content for fixed-signature content functions.
    if name.lower() == "save_finding":
        args, kwargs = _normalize_save_finding(args, kwargs)

    return name, args, kwargs


def _parse_xml_tool_calls(text: str):
    """Parse the first <invoke> from an XML <tool_calls> block.

    Returns (name, [], kwargs) with values cast via _cast (same rules as the
    TOOL: format), or None if no <invoke> is present. Positional args are not
    produced — the XML format names every parameter.
    """
    invoke = _XML_INVOKE_RE.search(text)
    if not invoke:
        return None

    name = invoke.group(1)
    body = invoke.group(2)
    kwargs = {}
    for pm in _XML_PARAM_RE.finditer(body):
        key = pm.group(1)
        val = pm.group(2).strip()
        kwargs[key] = _cast(val)
    return name, [], kwargs


def _extract_balanced_args(text: str, start: int) -> str:
    """Extract content between balanced parentheses, respecting quotes/brackets.

    `start` should point to the first char after the opening '('.
    Returns the content between parens, or everything remaining if no close found.
    """
    depth = 1
    in_quote = None
    esc = False
    i = start
    while i < len(text):
        ch = text[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\":
            esc = True
            i += 1
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch in ("(", "["):
                depth += 1
            elif ch in (")", "]"):
                depth -= 1
                if depth == 0:
                    return text[start:i]
        i += 1
    # No balanced close found — return everything we have
    return text[start:]


def _split_args(raw: str) -> list[str]:
    """Split comma-separated args, respecting quotes and nested brackets/parens.

    Commas inside quotes OR inside (...) / [...] are NOT split points, so JSON-ish
    list arguments stay intact. Embedded unescaped quotes can still desync — the
    signature-aware reassembly downstream recovers from that for save_finding.
    """
    parts = []
    current = ""
    depth = 0
    in_quote = None
    esc = False
    for ch in raw:
        if esc:
            current += ch
            esc = False
            continue
        if ch == "\\":
            current += ch
            esc = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch in ("(", "["):
                depth += 1
            elif ch in (")", "]"):
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                parts.append(current)
                current = ""
                continue
        current += ch
    if current.strip():
        parts.append(current)
    return parts


def _extract_finding_blob(text: str):
    """Extract a save_finding XML blob: <title>/<description>/<evidence>
    (+ optional <alt_hypotheses>/<confidence>).

    Content between tags is taken verbatim (DOTALL), so the model can write
    free prose with any commas/quotes/parens/newlines and nothing is mangled.
    Returns a kwargs dict, or None if no <title> tag is present (→ legacy parse).
    """
    def grab(tag):
        m = re.search(rf"<{tag}\s*>(.*?)</{tag}\s*>", text, re.S | re.I)
        return m.group(1).strip() if m else None

    title = grab("title")
    if title is None:
        return None
    blob = {
        "title": title,
        "description": grab("description") or "",
        "evidence": grab("evidence") or "",
    }
    # Optional honest-orientation fields accepted by save_finding.
    for optional in ("alt_hypotheses", "confidence"):
        val = grab(optional)
        if val:
            blob[optional] = val
    return blob


def _clean_field(s: str) -> str:
    """Strip wrapping JSON brackets, surrounding quotes and stray whitespace."""
    s = s.strip()
    if s.startswith("["):
        s = s[1:]
    if s.endswith("]"):
        s = s[:-1]
    s = s.strip().strip("'\"").strip()
    return s


def _starts_with_evidence_label(s: str) -> bool:
    t = s.lstrip("[\"' \n\t").lower()
    return t.startswith(_EVIDENCE_LABELS)


def _normalize_save_finding(args, kwargs):
    """Rebuild title/description/evidence from possibly over-split positional args.

    - If the model passed named fields, trust and clean them.
    - 3 or fewer positional args -> map positionally (clean Qwen-style calls).
    - More than 3 (over-split prose) -> title = first; locate the evidence block
      by its leading label and rejoin the prose before it as the description.
    Content is never dropped; the scorer reads title+description+evidence anyway.
    """
    if any(kwargs.get(k) for k in ("title", "description", "evidence")):
        if not kwargs.get("title") and args:
            kwargs["title"] = str(args[0])
        for k in ("title", "description", "evidence"):
            if k in kwargs:
                kwargs[k] = _clean_field(str(kwargs[k]))
        return [], kwargs

    parts = [str(a) for a in args]
    if not parts:
        return args, kwargs

    if len(parts) <= 3:
        title = _clean_field(parts[0])
        description = _clean_field(parts[1]) if len(parts) >= 2 else ""
        evidence = _clean_field(parts[2]) if len(parts) >= 3 else ""
        return [], {"title": title, "description": description, "evidence": evidence}

    # Over-split: reassemble.
    title = _clean_field(parts[0])
    rest = parts[1:]
    k = next((i for i, p in enumerate(rest) if _starts_with_evidence_label(p)), None)
    if k is not None and k >= 1:
        description = _clean_field(", ".join(rest[:k]))
        evidence = _clean_field(", ".join(rest[k:]))
    else:
        description = _clean_field(", ".join(rest))
        evidence = ""
    return [], {"title": title, "description": description, "evidence": evidence}


def _cast(val: str):
    """Try to cast a string argument to int, float, or stripped string."""
    val = val.strip().strip("'\"")
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        pass
    return val
