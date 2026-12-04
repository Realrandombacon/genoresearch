"""
Findings tool — log and retrieve research findings.
Writes to both memory and TSV file.
"""

import os
import csv
import re
import datetime
import logging

from config import FINDINGS_FILE, FINDINGS_DIR
from agent.memory import load_memory, save_memory, add_finding
from tools.scoring import _compute_score, _classify_clinvar

log = logging.getLogger("genoresearch.findings")

# Common gene name patterns: LOC\d+, C\d+orf\d+, BRCA1, TP53, etc.
_GENE_PATTERN = re.compile(
    r'\b(LOC\d+|C\d+orf\d+|[A-Z][A-Z0-9]{1,10}(?:_[A-Z0-9]+)?)\b'
)


def _extract_gene_from_title(title: str) -> str:
    """Extract the most likely gene name from a finding title.
    Returns empty string if no gene pattern found."""
    # Check common patterns
    m = _GENE_PATTERN.search(title)
    if m:
        return m.group(1).upper()
    # Fallback: first word if it looks gene-like (all caps, 2-15 chars)
    first_word = title.split()[0] if title.split() else ""
    if first_word.isupper() and 2 <= len(first_word) <= 15:
        return first_word
    return ""


SUPERSEDED_DIRNAME = "_superseded"


def _archive_finding(path: str) -> None:
    """Move a superseded finding into findings/_superseded/ (never delete it)."""
    if not os.path.exists(path):
        return
    archive_dir = os.path.join(FINDINGS_DIR, SUPERSEDED_DIRNAME)
    os.makedirs(archive_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = os.path.join(archive_dir, f"{stem}.{stamp}.md")
    try:
        os.replace(path, dest)
        log.info("Superseded finding archived: %s -> %s", path, dest)
    except OSError as e:
        log.warning("Could not archive old finding %s: %s", path, e)


def _unique_finding_path(safe_title: str) -> str:
    """Path for a new finding file that never overwrites an existing one.

    Titles are truncated to 60 chars, so two different genes can map to the same
    file name; add a numeric suffix instead of silently overwriting.
    """
    path = os.path.join(FINDINGS_DIR, f"{safe_title}.md")
    n = 2
    while os.path.exists(path):
        path = os.path.join(FINDINGS_DIR, f"{safe_title} ({n}).md")
        n += 1
    return path


def save_finding(*args, title: str = "", description: str = "",
                  evidence: str = "", alt_hypotheses: str = "",
                  confidence: str = "", **kwargs) -> str:
    """
    Log a research finding to memory and TSV.

    Args:
        title: Short title for the finding
        description: Detailed description
        evidence: Supporting evidence (tool output, accession IDs, etc.)
    """
    # Qwen sometimes passes: save_finding('filename.txt', title='...', description='...')
    # or save_finding('title', 'description', 'evidence') positionally.
    # Handle both gracefully.
    if args:
        if not title and len(args) >= 1:
            # First positional could be a filename (ignore) or the actual title
            candidate = str(args[0])
            if candidate.endswith(('.txt', '.md', '.json', '.csv')):
                # It's a filename — skip it, use kwargs
                pass
            else:
                title = candidate
        if not description and len(args) >= 2:
            description = str(args[1])
        if not evidence and len(args) >= 3:
            evidence = str(args[2])
    # Also absorb any unexpected kwargs Qwen invents (content=, query=, etc.)
    if not title:
        for key in ("query", "name", "finding", "topic", "subject", "text", "summary"):
            if key in kwargs:
                title = str(kwargs[key])
                break
    if not description:
        for key in ("content", "details", "result", "findings", "info", "data", "body"):
            if key in kwargs:
                description = str(kwargs[key])
                break
    if not evidence:
        for key in ("source", "reference", "ref", "pmid", "accession"):
            if key in kwargs:
                evidence = str(kwargs[key])
                break
    if not alt_hypotheses:
        for key in ("alt_hypotheses", "alternatives", "alternative_hypotheses", "other_hypotheses"):
            if key in kwargs:
                alt_hypotheses = str(kwargs[key])
                break
    if not title:
        title = "Untitled Finding"

    # --- Quality guards ---

    title_lower = title.lower()

    # 0. Block meta/status findings: these are NOT research discoveries
    meta_phrases = [
        "project complete", "project termination", "terminal state",
        "mission accomplished", "mission complete", "no remaining",
        "queue exhausted", "all dark genes", "verified completion",
        "workflow summary", "session acknowledgment", "termination notice",
        "dark genome complete", "dark genome project",
        "termination certificate", "completion certificate",
        "completion summary", "final summary", "final state",
    ]
    for phrase in meta_phrases:
        if phrase in title_lower:
            return (
                f"[REJECTED] '{title}' is a status/meta message, not a research finding. "
                "Findings must be about SPECIFIC GENES — not project status. "
                "The project is NOT complete. Call next_gene() to continue research."
            )

    # 1. Block error-as-finding: operational errors are not discoveries
    error_phrases = ["file not found", "timed out", "error", "not found"]
    for phrase in error_phrases:
        if phrase in title_lower:
            return (
                f"[REJECTED] '{title}' looks like an operational error, not a research finding. "
                "Do not log errors as findings — fix the issue and retry the tool."
            )

    # 2. Minimum content check
    if not description or len(description.strip()) < 20:
        return (
            "[REJECTED] Finding description is too short (minimum 20 characters). "
            "Please provide a meaningful description of the discovery."
        )

    # 3. Gene-level consolidation: ONE finding per gene.
    #    If findings for the same gene already exist, DELETE ALL of them
    #    and replace with the new (presumably richer) version.
    existing_files_to_remove = []
    if os.path.isdir(FINDINGS_DIR):
        title_gene = _extract_gene_from_title(title)
        if title_gene:
            for fname in os.listdir(FINDINGS_DIR):
                if fname.endswith(".md"):
                    existing_gene = _extract_gene_from_title(fname.replace(".md", ""))
                    if existing_gene and existing_gene == title_gene:
                        existing_files_to_remove.append(
                            os.path.join(FINDINGS_DIR, fname)
                        )
            if existing_files_to_remove:
                log.info("Consolidating %s: removing %d old file(s)",
                         title_gene, len(existing_files_to_remove))

    # 4. Plausibility warning for low-identity claims between gene variants
    warning_prefix = ""
    identity_match = re.search(
        r'(\d+(?:\.\d+)?)\s*%?\s*identity', description.lower()
    )
    if identity_match:
        pct = float(identity_match.group(1))
        # Normalize: if value looks like a fraction (0.XX) treat as percentage
        if pct < 1.0:
            pct = pct * 100
        if pct < 40 and re.search(r'variant|transcript|isoform', description.lower()):
            warning_prefix = (
                "WARNING: This finding reports <40% identity between variants of "
                "the same gene. This is near random chance for nucleotides and "
                "likely a tool artifact (unaligned comparison). Verify with proper "
                "alignment before trusting this result.\n\n"
            )
            description = warning_prefix + description

    ts = datetime.datetime.now().isoformat()

    # Save to memory
    memory = load_memory()
    add_finding(memory, title, description, evidence)
    save_memory(memory)

    # Append to TSV
    file_exists = os.path.exists(FINDINGS_FILE)
    with open(FINDINGS_FILE, "a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t")
        if not file_exists:
            writer.writerow(["timestamp", "title", "description", "evidence"])
        writer.writerow([ts, title, description[:500], evidence[:500]])

    # Supersede old finding files for the same gene (consolidation). They are
    # MOVED to findings/_superseded/, never deleted: findings are the product,
    # and the symbol-based gene match can conflate distinct genes (e.g. two
    # Ensembl IDs resolving to the same symbol), which used to lose data silently.
    for old_file in existing_files_to_remove:
        _archive_finding(old_file)

    # Save detailed finding as individual file
    safe_title = "".join(c if c.isalnum() or c in " -_" else "" for c in title)[:60].strip()
    detail_path = _unique_finding_path(safe_title or "finding")
    # Auto-score the finding based on evidence richness
    score = _compute_score(title, description, evidence)
    score_label = (
        "EXCELLENT" if score >= 8 else
        "GOOD" if score >= 5 else
        "MODERATE" if score >= 3 else
        "LOW"
    )

    # v2: Auto-compute confidence level based on score and evidence type
    if not confidence:
        text_lower = f"{title} {description} {evidence}".lower()
        clinvar_type = _classify_clinvar(text_lower)
        has_interpro = bool(re.search(r'IPR\d+|PF\d+|DUF\d+', f"{title} {description} {evidence}"))
        has_string = bool(re.search(r'string|interact', text_lower))
        has_hpa = bool(re.search(r'ntpm|enriched|specific', text_lower))

        if score >= 8 and clinvar_type == 'snv' and has_interpro and has_string:
            confidence = "HIGH"
        elif score >= 7 and (has_interpro or has_string):
            confidence = "MEDIUM-HIGH"
        elif score >= 5:
            confidence = "MEDIUM"
        elif score >= 3:
            confidence = "LOW-MEDIUM"
        else:
            confidence = "LOW"

        # Downgrade CNV-only findings one level
        if clinvar_type == 'cnv_only' and confidence in ('HIGH', 'MEDIUM-HIGH'):
            confidence = 'MEDIUM'

    tmp_path = detail_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(f"# {title}\n\n")
        f.write(f"**Date:** {ts}\n\n")
        f.write(f"**Quality Score:** {score}/10 ({score_label})\n\n")
        f.write(f"**Confidence:** {confidence}\n\n")
        f.write(f"## Description\n{description}\n\n")
        if alt_hypotheses:
            f.write(f"## Alternative Hypotheses\n{alt_hypotheses}\n\n")
        if evidence:
            f.write(f"## Evidence\n```\n{evidence}\n```\n")
    os.replace(tmp_path, detail_path)  # atomic: no half-written finding on crash

    log.info("Finding saved: %s [score=%d/%d]", title, score, 10)

    # Auto-complete the gene in the queue so dashboard stays in sync
    # Done IN-PLACE to avoid race condition: complete_gene() reloads the file
    # which can overwrite genes added by add_to_queue() in the same cycle.
    gene_name = _extract_gene_from_title(title)
    try:
        from tools.gene_queue import _load_queue, _save_queue
        import datetime as _dt
        if gene_name:
            q = _load_queue()
            if q.get("in_progress") and q["in_progress"]["gene"].upper() == gene_name.upper():
                # Current gene — move to completed
                gene_data = q["in_progress"]
                gene_data["finished"] = _dt.datetime.now().isoformat()
                q["completed"].append(gene_data)
                q["in_progress"] = None
            else:
                # Gene analyzed outside queue — register as completed
                already = {g["gene"].upper() for g in q.get("completed", [])}
                if gene_name.upper() not in already:
                    q["completed"].append({
                        "gene": gene_name,
                        "finished": _dt.datetime.now().isoformat(),
                        "steps_done": ["discover", "hypothesize"],
                        "source": "auto-registered from save_finding",
                    })
            q["stats"]["genes_completed"] = len(q["completed"])
            _save_queue(q)
            log.info("Auto-completed gene: %s", gene_name)
    except (FileNotFoundError, ValueError, OSError, KeyError) as e:
        log.warning("Failed to auto-complete gene: %s", e)

    # Auto-mark gene as DONE in dark_genes_reference.tsv
    if gene_name:
        try:
            import config as _config
            ref_file = os.path.join(_config.RUN_DIR, "dark_genes_reference.tsv")
            if os.path.exists(ref_file):
                import csv as _csv
                rows = []
                updated = False
                with open(ref_file, 'r', encoding='utf-8') as rf:
                    reader = _csv.DictReader(rf, delimiter='\t')
                    fieldnames = reader.fieldnames
                    for row in reader:
                        rg = row.get('gene_name', '').strip().upper()
                        if rg == gene_name.upper() and row.get('status') == 'TODO':
                            row['status'] = 'DONE'
                            updated = True
                        rows.append(row)
                if updated:
                    with open(ref_file, 'w', encoding='utf-8', newline='') as wf:
                        writer = _csv.DictWriter(wf, fieldnames=fieldnames, delimiter='\t')
                        writer.writeheader()
                        writer.writerows(rows)
                    log.info("Marked %s as DONE in dark_genes_reference.tsv", gene_name)
        except (FileNotFoundError, OSError, KeyError) as e:
            log.warning("Failed to update TSV for %s: %s", gene_name, e)

    consolidated = " (consolidated)" if existing_files_to_remove else ""
    return f"Finding logged{consolidated}: '{title}' [Score: {score}/10 {score_label}] — saved to {detail_path}"


def list_findings() -> str:
    """List all recorded findings with their index numbers.
    Use read_finding(number) to read the full content of a specific finding.
    """
    # List from actual finding files on disk (more reliable than memory)
    findings_from_files = []
    if os.path.isdir(FINDINGS_DIR):
        for fname in sorted(os.listdir(FINDINGS_DIR)):
            if fname.endswith(".md"):
                fpath = os.path.join(FINDINGS_DIR, fname)
                mtime = os.path.getmtime(fpath)
                findings_from_files.append({
                    "filename": fname,
                    "title": fname.replace(".md", ""),
                    "modified": datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
                })

    if not findings_from_files:
        return ("No findings recorded yet. Use save_finding with the verbatim "
                "<title>/<description>/<evidence> format to log discoveries.")

    # Sort by modification time (newest first)
    findings_from_files.sort(key=lambda x: x["modified"], reverse=True)

    lines = [f"Total findings: {len(findings_from_files)}",
             "  (Use read_finding(number) to read full content)"]
    for i, f in enumerate(findings_from_files, 1):
        lines.append(f"  {i}. [{f['modified']}] {f['title']}")

    return "\n".join(lines)


def read_finding(*args, **kwargs) -> str:
    """
    Read the full content of a specific finding by number or title.

    Args:
        finding_id: Finding number (from list_findings) or partial title match
    """
    # Extract the identifier
    finding_id = ""
    if args:
        finding_id = str(args[0])
    if not finding_id:
        for key in ("finding_id", "id", "number", "index", "title", "name", "query"):
            if key in kwargs:
                finding_id = str(kwargs[key])
                break
    if not finding_id:
        return "[ERROR] No finding specified. Usage: read_finding(1) or read_finding('BRCA1')"

    # Get list of finding files
    if not os.path.isdir(FINDINGS_DIR):
        return "No findings directory found."

    files = sorted([f for f in os.listdir(FINDINGS_DIR) if f.endswith(".md")])
    if not files:
        return "No findings recorded yet."

    # Sort by modification time (newest first) to match list_findings order
    files.sort(key=lambda f: os.path.getmtime(os.path.join(FINDINGS_DIR, f)), reverse=True)

    # Try numeric index first
    try:
        idx = int(finding_id) - 1  # 1-indexed
        if 0 <= idx < len(files):
            fpath = os.path.join(FINDINGS_DIR, files[idx])
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            return f"[Finding #{idx + 1}: {files[idx]}]\n\n{content[:3000]}"
    except ValueError:
        pass

    # Try partial title match
    query = finding_id.lower()
    for fname in files:
        if query in fname.lower():
            fpath = os.path.join(FINDINGS_DIR, fname)
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            return f"[Finding: {fname}]\n\n{content[:3000]}"

    return f"No finding matching '{finding_id}'. Use list_findings() to see available findings."


def review_findings(*args, **kwargs) -> str:
    """
    Read multiple findings at once. Supports ranges, keyword filtering, or both.

    Args:
        start: Start index (1-based), or keyword to filter by
        end: End index (optional, for range queries)
        focus: Keyword filter — only return findings matching this term
    """
    start = None
    end = None
    focus = ""

    # Parse positional args
    if args:
        first = args[0]
        if isinstance(first, (list, tuple)) and len(first) == 2:
            start, end = int(first[0]), int(first[1])
        elif isinstance(first, int) or (isinstance(first, str) and first.isdigit()):
            start = int(first)
        else:
            focus = str(first)
    if len(args) >= 2:
        second = args[1]
        if isinstance(second, int) or (isinstance(second, str) and second.isdigit()):
            end = int(second)
        else:
            focus = str(second)

    # Parse kwargs
    if "start" in kwargs:
        start = int(kwargs["start"])
    if "end" in kwargs:
        end = int(kwargs["end"])
    for key in ("focus", "filter", "keyword", "query", "search", "topic"):
        if key in kwargs:
            focus = str(kwargs[key])
            break
    if "findings_range" in kwargs:
        r = kwargs["findings_range"]
        if isinstance(r, (list, tuple)) and len(r) == 2:
            start, end = int(r[0]), int(r[1])

    # Get all findings
    if not os.path.isdir(FINDINGS_DIR):
        return "No findings directory."

    files = sorted(
        [f for f in os.listdir(FINDINGS_DIR) if f.endswith(".md")],
        key=lambda f: os.path.getmtime(os.path.join(FINDINGS_DIR, f)),
        reverse=True,
    )
    if not files:
        return "No findings yet."

    # Apply keyword filter
    if focus:
        focus_lower = focus.lower()
        filtered = []
        for fname in files:
            if focus_lower in fname.lower():
                filtered.append(fname)
                continue
            # Also check content
            try:
                fpath = os.path.join(FINDINGS_DIR, fname)
                with open(fpath, "r", encoding="utf-8") as f:
                    content = f.read(2000)
                if focus_lower in content.lower():
                    filtered.append(fname)
            except (FileNotFoundError, OSError):
                pass
        files = filtered

    # Apply range
    if start is not None:
        s = max(0, start - 1)  # 1-indexed
        e = end if end else s + 1
        files = files[s:e]

    if not files:
        return f"No findings matched (focus='{focus}', range={start}-{end})."

    # Build summary
    results = []
    total_chars = 0
    for fname in files[:25]:  # cap at 25
        fpath = os.path.join(FINDINGS_DIR, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read(500)  # first 500 chars each
            total_chars += len(content)
            results.append(f"--- {fname.replace('.md', '')} ---\n{content.strip()}")
        except (FileNotFoundError, OSError):
            results.append(f"--- {fname.replace('.md', '')} --- [read error]")
        if total_chars > 8000:
            results.append(f"... truncated ({len(files) - len(results)} more)")
            break

    header = f"Showing {len(results)} of {len(files)} findings"
    if focus:
        header += f" matching '{focus}'"
    return f"{header}\n\n" + "\n\n".join(results)


def list_sequences() -> str:
    """
    List all downloaded sequence files (.fasta) with their descriptions.
    Shows what's already been fetched so you don't re-download.
    """
    from config import SEQUENCES_DIR

    if not os.path.isdir(SEQUENCES_DIR):
        return "No sequences directory found."

    files = []
    for fname in os.listdir(SEQUENCES_DIR):
        if fname.lower().endswith((".fasta", ".fa", ".fna")):
            fpath = os.path.join(SEQUENCES_DIR, fname)
            size = os.path.getsize(fpath)
            # Read header line
            header = ""
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    first_line = f.readline().strip()
                    if first_line.startswith(">"):
                        header = first_line[1:].strip()[:120]
            except (FileNotFoundError, OSError):
                pass
            files.append({
                "filename": fname,
                "size": size,
                "header": header,
            })

    if not files:
        return "No sequence files downloaded yet. Use ncbi_fetch() or uniprot_fetch() to download sequences."

    files.sort(key=lambda x: x["filename"])

    lines = [f"Downloaded sequences: {len(files)} files"]
    for f in files:
        size_str = f"{f['size']:,} bytes"
        if f['size'] > 1_000_000:
            size_str = f"{f['size'] / 1_000_000:.1f} MB"
        elif f['size'] > 1000:
            size_str = f"{f['size'] / 1000:.1f} KB"
        lines.append(f"  • {f['filename']} ({size_str})")
        if f['header']:
            lines.append(f"    {f['header']}")

    return "\n".join(lines)
