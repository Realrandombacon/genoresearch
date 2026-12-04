"""
Tests for orchestrator/parsing.py — tool call parsing from LLM responses.
"""

from orchestrator.parsing import parse_tool, _split_args, _cast


class TestParseTool:

    def test_parse_basic_tool_call(self):
        result = parse_tool("TOOL: ncbi_search('query')")
        assert result is not None
        name, args, kwargs = result
        assert name == "ncbi_search"
        assert args == ["query"]
        assert kwargs == {}

    def test_parse_kwargs(self):
        result = parse_tool("TOOL: ncbi_search('query', db='gene')")
        assert result is not None
        name, args, kwargs = result
        assert name == "ncbi_search"
        assert args == ["query"]
        assert kwargs == {"db": "gene"}

    def test_parse_no_tool(self):
        result = parse_tool("Just thinking here")
        assert result is None

    def test_parse_qwen_variant(self):
        result = parse_tool("**Tool Call:** func()")
        assert result is not None
        name, args, kwargs = result
        assert name == "func"
        assert args == []
        assert kwargs == {}

    def test_parse_nested_parens(self):
        # Should not crash; exact result depends on implementation
        result = parse_tool("TOOL: func(other('inner'))")
        assert result is not None
        name, _, _ = result
        assert name == "func"

    def test_parse_quoted_string_with_comma(self):
        result = parse_tool("TOOL: func('hello, world')")
        assert result is not None
        name, args, kwargs = result
        assert name == "func"
        assert args == ["hello, world"]
        assert kwargs == {}


class TestSplitArgs:

    def test_split_args_basic(self):
        parts = _split_args("'a', 'b', 'c'")
        assert len(parts) == 3
        assert parts[0].strip() == "'a'"
        assert parts[1].strip() == "'b'"
        assert parts[2].strip() == "'c'"


class TestCast:

    def test_cast_types(self):
        assert _cast("42") == 42
        assert _cast("3.14") == 3.14
        assert _cast("'hello'") == "hello"
        assert _cast('"world"') == "world"
        assert _cast("plain") == "plain"


class TestSaveFindingRobustness:
    """GLM (reasoning model) writes rich prose that must not be shredded."""

    @staticmethod
    def _fields(kwargs):
        return (kwargs.get("title", ""), kwargs.get("description", ""),
                kwargs.get("evidence", ""))

    def test_embedded_quotes_and_commas(self):
        text = (
            'TOOL: save_finding("ENSG00000268674 / FAM231A-like (P0DMU3) — DUF4741 Family Member", '
            '"ENSG00000268674 encodes a 169 aa protein annotated as "FAM231A/C-like protein", '
            'a member of the FAM231 family. HYPOTHESIS: likely a primate-specific, intrinsically '
            'disordered scaffold protein, priority dark-gene target.", '
            '"InterPro: IPR031773 (DUF4741, pos 1-169) | PF15897 | AlphaFold: pLDDT 40.1 | '
            'STRING: 0 interactions | ClinVar: 0 variants")'
        )
        name, args, kwargs = parse_tool(text)
        title, description, evidence = self._fields(kwargs)
        assert name == "save_finding"
        assert "FAM231A-like" in title
        assert "HYPOTHESIS" in description and "intrinsically" in description
        assert "IPR031773" in evidence and "PF15897" in evidence

    def test_json_list_evidence(self):
        text = (
            'TOOL: save_finding("POM121L1P: Putative Human-Specific Pseudogene", '
            '"POM121L1P is a very dark gene, human-specific, pseudogene-like.", '
            '["InterPro: domains (PF15229)", "AlphaFold: pLDDT 53.8", '
            '"STRING: GGTLC2 0.600, ZNF280B 0.581", "ClinVar: 0"])'
        )
        name, args, kwargs = parse_tool(text)
        title, description, evidence = self._fields(kwargs)
        assert name == "save_finding"
        assert "human-specific" in description
        assert "InterPro" in evidence and "GGTLC2" in evidence

    def test_clean_three_arg_call_unchanged(self):
        text = (
            "TOOL: save_finding('GENEX hypothesis', "
            "'A clean description with no tricky chars.', "
            "'InterPro: IPR000001 | STRING: PARTNER 0.9')"
        )
        name, args, kwargs = parse_tool(text)
        title, description, evidence = self._fields(kwargs)
        assert title == "GENEX hypothesis"
        assert description == "A clean description with no tricky chars."
        assert "IPR000001" in evidence


class TestFindingBlobContract:
    """New verbatim XML-tag contract for save_finding — the robust path."""

    @staticmethod
    def _fields(kwargs):
        return (kwargs.get("title", ""), kwargs.get("description", ""),
                kwargs.get("evidence", ""))

    def test_blob_with_commas_quotes_parens(self):
        text = (
            "Here is my finding.\n"
            "TOOL: save_finding(\n"
            "<title>NOL8 — Nucleolar RRM Protein Linking Ribosome Biogenesis, mTORC1, and Cancer</title>\n"
            "<description>\n"
            'NOL8 (UniProt: Q76FK4) is annotated as "Nop132", a 1167 aa protein.\n'
            "It couples ribosome biogenesis to mTORC1, with commas, quotes, and (parens) everywhere.\n"
            "</description>\n"
            "<evidence>\n"
            "InterPro: IPR000504 (RRM) | STRING: RRAGC(0.871), RRAGD(0.866) | ClinVar: 33 variants\n"
            "</evidence>\n"
            ")"
        )
        name, args, kwargs = parse_tool(text)
        title, description, evidence = self._fields(kwargs)
        assert name == "save_finding"
        # title kept whole despite its internal commas
        assert title.endswith("mTORC1, and Cancer")
        assert "Nop132" in description and "(parens)" in description
        assert "IPR000504" in evidence and "RRAGC(0.871)" in evidence

    def test_blob_missing_evidence_tag(self):
        text = ("TOOL: save_finding(<title>GENE X</title>"
                "<description>Some prose.</description>)")
        name, args, kwargs = parse_tool(text)
        title, description, evidence = self._fields(kwargs)
        assert title == "GENE X"
        assert description == "Some prose."
        assert evidence == ""

    def test_legacy_format_still_falls_back(self):
        # No XML tags -> legacy comma path must still work.
        text = "TOOL: save_finding('GENEY title', 'desc here', 'InterPro: IPR111')"
        name, args, kwargs = parse_tool(text)
        title, description, evidence = self._fields(kwargs)
        assert title == "GENEY title"
        assert "IPR111" in evidence


class TestFindingBlobOptionalFields:
    def test_alt_hypotheses_and_confidence_are_captured(self):
        text = (
            "TOOL: save_finding(\n<title>C1orf999 — putative kinase</title>\n"
            "<description>Domain suggests kinase activity.</description>\n"
            "<evidence>InterPro: IPR000719</evidence>\n"
            "<alt_hypotheses>Pseudokinase scaffold</alt_hypotheses>\n"
            "<confidence>LOW</confidence>\n)"
        )
        name, args, kwargs = parse_tool(text)
        assert name == "save_finding"
        assert kwargs["alt_hypotheses"] == "Pseudokinase scaffold"
        assert kwargs["confidence"] == "LOW"

    def test_optional_fields_absent_are_not_added(self):
        text = "TOOL: save_finding(<title>X</title><description>long enough text</description>)"
        _, _, kwargs = parse_tool(text)
        assert "alt_hypotheses" not in kwargs
        assert "confidence" not in kwargs


class TestXmlInvokeFormat:
    """Format emitted by some cloud reasoning models (e.g. deepseek-v4-pro)."""

    def test_single_invoke(self):
        text = (
            '<tool_calls><invoke name="uniprot_search">'
            '<parameter name="query">C1orf112</parameter>'
            '<parameter name="max_results">5</parameter>'
            "</invoke></tool_calls>"
        )
        name, args, kwargs = parse_tool(text)
        assert name == "uniprot_search"
        assert args == []
        assert kwargs["query"] == "C1orf112"
        assert kwargs["max_results"] == 5

    def test_only_first_invoke_is_used(self):
        text = (
            '<tool_calls><invoke name="next_gene"></invoke>'
            '<invoke name="queue_status"></invoke></tool_calls>'
        )
        name, _, _ = parse_tool(text)
        assert name == "next_gene"

    def test_tool_prefix_format_wins_over_xml(self):
        text = 'TOOL: next_gene()\n<invoke name="queue_status"></invoke>'
        name, _, _ = parse_tool(text)
        assert name == "next_gene"
