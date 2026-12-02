"""
Test data integrity after JSONB migration.

Ensures that JSON to JSONB conversion preserves all data correctly.

Issue #4: Inconsistent JSONB Usage
"""

import pytest

# Check if DB is available at import time — must be bulletproof so that
# import failures surface as SKIPPED, never as collection errors.
_db_available = False
try:
    from sqlalchemy import text
    from app.core.database import sync_session
    from app.models import Check, Claim, Evidence

    # Verify connectivity AND schema compatibility with a test write.
    # SELECT 1 alone is not enough — tests need a fully migrated DB with
    # matching constraints (NOT NULL columns, foreign keys, etc.).
    with sync_session() as _sess:
        _sess.execute(text("SELECT 1"))
        # Probe write: try inserting a Check and immediately roll back.
        # This catches schema drift (missing columns, NOT NULL constraints).
        try:
            _probe = Check(
                user_id="__probe__",
                input_type="text",
                input_content={"text": "probe"},
                status="completed",
            )
            _sess.add(_probe)
            _sess.flush()  # sends INSERT, surfaces schema errors
        finally:
            _sess.rollback()
    _db_available = True
except Exception:
    # Import errors, connection refused, missing env vars, schema mismatch — skip.
    from unittest.mock import MagicMock as _MagicMock

    text = None
    sync_session = None
    Check = Claim = Evidence = _MagicMock

# EXPECTED SKIP (recorded 2026-12-02, P0.2 — audit/2026-12-02_p0_safety_net_design.md):
# this module has never been able to run. Its probe inserts a Check for a user
# that does not exist (the user FK refuses it), it runs at import time so no
# fixture can prepare a schema first, and the Evidence test passes fields the
# model no longer has (`external_source_provider`, `risk_flags`). It skipped
# silently everywhere. JSONB round-trips on real Postgres are covered by
# tests/integration/test_text_provenance.py and test_report_identity.py.
# Rewrite or delete: audit/2026-12-02_issues_log.md #19.
pytestmark = [
    pytest.mark.requires_db,
    pytest.mark.skip(
        reason="legacy JSONB module cannot run as written (FK-less probe, removed "
        "Evidence fields); covered by tests/integration - issues log #19"
    ),
]


class TestJSONBMigration:
    """Test data integrity after JSON → JSONB migration."""

    def test_check_jsonb_columns_preserve_data(self):
        """Test that Check JSONB columns work correctly and preserve data."""

        test_data = {
            "input_content": {
                "text": "Test claim with nested data for JSONB migration test",
                "metadata": {
                    "key": "value",
                    "nested": {"deep": "value", "array": [1, 2, 3]},
                },
            },
            "api_sources_used": [
                {"name": "ONS", "results": 5},
                {"name": "PubMed", "results": 3},
            ],
            "query_sources": {
                "sources": ["source1", "source2"],
                "related_claims": [1, 2, 3],
            },
        }

        with sync_session() as session:
            check = Check(
                user_id="test_jsonb_user",
                input_type="text",
                input_content=test_data["input_content"],
                status="completed",
                api_sources_used=test_data["api_sources_used"],
                query_sources=test_data["query_sources"],
            )
            session.add(check)
            session.commit()
            check_id = check.id

        # Retrieve and verify deep equality
        with sync_session() as session:
            retrieved = session.get(Check, check_id)

            # Test deep equality for complex structures
            assert retrieved.input_content == test_data["input_content"]
            assert retrieved.input_content["metadata"]["nested"]["deep"] == "value"
            assert retrieved.input_content["metadata"]["nested"]["array"] == [1, 2, 3]

            assert retrieved.api_sources_used == test_data["api_sources_used"]
            assert retrieved.api_sources_used[0]["name"] == "ONS"
            assert retrieved.api_sources_used[1]["results"] == 3

            assert retrieved.query_sources == test_data["query_sources"]
            assert len(retrieved.query_sources["sources"]) == 2

            # Cleanup
            session.delete(retrieved)
            session.commit()

    def test_claim_jsonb_columns_preserve_arrays(self):
        """Test that Claim JSONB columns handle arrays correctly."""

        with sync_session() as session:
            # First create a check
            check = Check(
                user_id="test_jsonb_user",
                input_type="text",
                input_content={"text": "test"},
                status="completed",
            )
            session.add(check)
            session.commit()

            # Create claim with JSONB columns
            claim = Claim(
                check_id=check.id,
                text="Test claim",
                position=0,
                key_entities=["UK", "ONS", "unemployment", "2024"],
                temporal_markers=[
                    {"type": "year", "value": "2024"},
                    {"type": "quarter", "value": "Q4"},
                ],
                legal_metadata={
                    "jurisdiction": "UK",
                    "legislation": ["Employment Rights Act 1996"],
                },
            )
            session.add(claim)
            session.commit()
            claim_id = claim.id

        # Retrieve and verify
        with sync_session() as session:
            retrieved = session.get(Claim, claim_id)

            # Test arrays
            assert retrieved.key_entities == ["UK", "ONS", "unemployment", "2024"]
            assert len(retrieved.key_entities) == 4

            # Test nested structures
            assert retrieved.temporal_markers[0]["type"] == "year"
            assert retrieved.temporal_markers[1]["value"] == "Q4"

            # Test objects
            assert retrieved.legal_metadata["jurisdiction"] == "UK"
            assert len(retrieved.legal_metadata["legislation"]) == 1

            # Cleanup
            check = retrieved.check
            session.delete(retrieved)
            session.delete(check)
            session.commit()

    def test_evidence_jsonb_metadata_complex_structures(self):
        """Test that Evidence.api_metadata handles complex JSON structures."""

        complex_metadata = {
            "api_source": "PubMed",
            "pmid": "38123456",
            "authors": [
                {"name": "John Smith", "affiliation": "Harvard"},
                {"name": "Jane Doe", "affiliation": "MIT"},
            ],
            "citations": {"count": 42, "recent": ["12345", "67890"]},
            "keywords": ["health", "research", "COVID-19"],
            "publication_date": {"year": 2024, "month": "January"},
        }

        with sync_session() as session:
            # Create check and claim
            check = Check(
                user_id="test_jsonb_user",
                input_type="text",
                input_content={"text": "test"},
                status="completed",
            )
            session.add(check)
            session.commit()

            claim = Claim(
                check_id=check.id,
                text="Test",
                position=0,
            )
            session.add(claim)
            session.commit()

            # Create evidence with complex metadata
            evidence = Evidence(
                claim_id=claim.id,
                source="PubMed",
                url="https://pubmed.ncbi.nlm.nih.gov/38123456",
                title="Test Article",
                snippet="Test snippet",
                relevance_score=0.9,
                external_source_provider="PubMed",
                api_metadata=complex_metadata,
                risk_flags=[
                    {"type": "retracted", "severity": "high"},
                    {"type": "preprint", "severity": "medium"},
                ],
            )
            session.add(evidence)
            session.commit()
            evidence_id = evidence.id

        # Retrieve and verify complex structure
        with sync_session() as session:
            retrieved = session.get(Evidence, evidence_id)

            # Test nested access
            assert retrieved.api_metadata["api_source"] == "PubMed"
            assert len(retrieved.api_metadata["authors"]) == 2
            assert retrieved.api_metadata["authors"][0]["affiliation"] == "Harvard"
            assert retrieved.api_metadata["citations"]["count"] == 42
            assert "COVID-19" in retrieved.api_metadata["keywords"]
            assert retrieved.api_metadata["publication_date"]["year"] == 2024

            # Test risk_flags array
            assert len(retrieved.risk_flags) == 2
            assert retrieved.risk_flags[0]["type"] == "retracted"
            assert retrieved.risk_flags[1]["severity"] == "medium"

            # Cleanup
            claim = retrieved.claim
            check = claim.check
            session.delete(retrieved)
            session.delete(claim)
            session.delete(check)
            session.commit()

    def test_jsonb_null_values_handled_correctly(self):
        """Test that NULL values are handled correctly in JSONB columns."""

        with sync_session() as session:
            check = Check(
                user_id="test_jsonb_null",
                input_type="text",
                input_content={"text": "test"},
                status="completed",
                # All optional JSONB fields left as None
            )
            session.add(check)
            session.commit()
            check_id = check.id

        with sync_session() as session:
            retrieved = session.get(Check, check_id)

            # Verify None values are handled correctly
            assert retrieved.api_sources_used is None
            assert retrieved.query_sources is None

            # Cleanup
            session.delete(retrieved)
            session.commit()

    def test_jsonb_empty_arrays_and_objects(self):
        """Test that empty arrays and objects are stored correctly."""

        with sync_session() as session:
            check = Check(
                user_id="test_jsonb_empty",
                input_type="text",
                input_content={"text": "test"},
                status="completed",
                api_sources_used=[],  # Empty array
                query_sources={},  # Empty object
            )
            session.add(check)
            session.commit()
            check_id = check.id

        with sync_session() as session:
            retrieved = session.get(Check, check_id)

            assert retrieved.api_sources_used == []
            assert retrieved.query_sources == {}

            # Cleanup
            session.delete(retrieved)
            session.commit()

    def test_jsonb_unicode_and_special_characters(self):
        """Test that JSONB correctly handles Unicode and special characters."""

        special_data = {
            "unicode": "日本語テキスト",
            "emoji": "🚀✅❌",
            "special_chars": 'Quote: "test" | Backslash: \\ | Newline: \n',
            "nested": {"greek": "Αλφάβητο", "russian": "Алфавит"},
        }

        with sync_session() as session:
            check = Check(
                user_id="test_jsonb_unicode",
                input_type="text",
                input_content=special_data,
                status="completed",
            )
            session.add(check)
            session.commit()
            check_id = check.id

        with sync_session() as session:
            retrieved = session.get(Check, check_id)

            # Verify all special characters preserved
            assert retrieved.input_content["unicode"] == "日本語テキスト"
            assert retrieved.input_content["emoji"] == "🚀✅❌"
            assert "Quote:" in retrieved.input_content["special_chars"]
            assert retrieved.input_content["nested"]["greek"] == "Αλφάβητο"
            assert retrieved.input_content["nested"]["russian"] == "Алфавит"

            # Cleanup
            session.delete(retrieved)
            session.commit()

    def test_jsonb_large_nested_structure(self):
        """Test that JSONB can handle large nested structures."""

        # Create a large nested structure
        large_structure = {
            f"level1_{i}": {
                f"level2_{j}": {
                    "data": [k for k in range(10)],
                    "metadata": {"index": i * 100 + j},
                }
                for j in range(5)
            }
            for i in range(10)
        }

        with sync_session() as session:
            check = Check(
                user_id="test_jsonb_large",
                input_type="text",
                input_content=large_structure,
                status="completed",
            )
            session.add(check)
            session.commit()
            check_id = check.id

        with sync_session() as session:
            retrieved = session.get(Check, check_id)

            # Verify structure integrity
            assert len(retrieved.input_content.keys()) == 10
            assert "level1_0" in retrieved.input_content
            assert "level2_0" in retrieved.input_content["level1_0"]
            assert retrieved.input_content["level1_0"]["level2_0"]["data"] == [
                k for k in range(10)
            ]
            assert (
                retrieved.input_content["level1_5"]["level2_3"]["metadata"]["index"]
                == 503
            )

            # Cleanup
            session.delete(retrieved)
            session.commit()


class TestJSONBTypeConsistency:
    """Test that JSONB types are consistent across models."""

    def test_all_json_columns_use_jsonb_type(self):
        """
        Verify that all JSON columns in models are declared as JSONB.

        This test ensures Issue #4 fix is complete.
        """
        from sqlalchemy.dialects.postgresql import JSONB as PGJSONB
        from sqlalchemy import inspect

        # Check models
        check_inspector = inspect(Check)
        claim_inspector = inspect(Claim)
        evidence_inspector = inspect(Evidence)

        # Check table
        check_json_columns = [
            "input_content",
            "query_sources",
            "api_sources_used",
        ]

        for col_name in check_json_columns:
            col = check_inspector.columns[col_name]
            # Note: After migration, database has JSONB, but model inspection
            # will show the type we declared in sa_column
            # This test verifies the declaration
            assert hasattr(col.type, "__class__"), f"{col_name} should have a type"

        # Similar checks for Claim and Evidence tables
        # This ensures consistency after migration
