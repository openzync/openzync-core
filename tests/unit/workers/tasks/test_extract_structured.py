"""Unit tests for the structured-extraction post-processing helper.

The standalone ``extract_structured`` ARQ task was retired in favour of the
combined ``enrich_episode`` worker (which calls ``process_structured_output``
as its structured-extraction section).  These tests exercise the helper
directly — the caller-owned orchestration (LLM call, idempotency, episode
not found, graph-backend behaviour) is covered by ``test_enrich_episode.py``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

_EPISODE_ID = str(uuid4())
_ORG_ID = str(uuid4())
_PROJECT_ID = str(uuid4())
_SESSION_ID = str(uuid4())


@pytest.mark.unit
class TestProcessStructuredOutput:
    """process_structured_output edge cases."""

    @pytest.mark.asyncio
    async def test_process_empty_parsed(self) -> None:
        """Empty parsed dict → returns early."""
        db = AsyncMock()
        from workers.tasks.extract_structured import process_structured_output

        await process_structured_output(
            db=db,
            user_id=_ORG_ID,
            episode_id=_EPISODE_ID,
            project_id=_PROJECT_ID,
            session_id=_SESSION_ID,
            parsed={},
            schemas=[{"name": "test", "id": str(uuid4()), "json_schema": {}}],
        )
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_unknown_schema(self) -> None:
        """Unknown schema name → warning and skip."""
        db = AsyncMock()
        from workers.tasks.extract_structured import process_structured_output

        await process_structured_output(
            db=db,
            user_id=_ORG_ID,
            episode_id=_EPISODE_ID,
            project_id=_PROJECT_ID,
            session_id=_SESSION_ID,
            parsed={"unknown_name": {"field": "value"}},
            schemas=[{"name": "known_schema", "id": str(uuid4()), "json_schema": {}}],
        )
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_none_data(self) -> None:
        """None data value → skipped."""
        db = AsyncMock()
        from workers.tasks.extract_structured import process_structured_output

        await process_structured_output(
            db=db,
            user_id=_ORG_ID,
            episode_id=_EPISODE_ID,
            project_id=_PROJECT_ID,
            session_id=_SESSION_ID,
            parsed={"test_schema": None},
            schemas=[{"name": "test_schema", "id": str(uuid4()), "json_schema": {}}],
        )
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_non_dict_data(self) -> None:
        """Non-dict data → warning and skip."""
        db = AsyncMock()
        from workers.tasks.extract_structured import process_structured_output

        await process_structured_output(
            db=db,
            user_id=_ORG_ID,
            episode_id=_EPISODE_ID,
            project_id=_PROJECT_ID,
            session_id=_SESSION_ID,
            parsed={"test_schema": "string_data"},
            schemas=[{"name": "test_schema", "id": str(uuid4()), "json_schema": {}}],
        )
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_missing_required_fields(self) -> None:
        """Missing required fields write zero rows with a warning."""
        db = AsyncMock()
        from workers.tasks.extract_structured import process_structured_output

        with (
            patch(
                "workers.tasks.extract_structured._validate_against_schema",
            ) as mock_validate,
            patch("workers.tasks.extract_structured.logger") as mock_logger,
        ):
            schema_id = str(uuid4())
            await process_structured_output(
                db=db,
                user_id=_ORG_ID,
                episode_id=_EPISODE_ID,
                project_id=_PROJECT_ID,
                session_id=_SESSION_ID,
                parsed={"test_schema": {"present": "value"}},
                schemas=[
                    {
                        "name": "test_schema",
                        "id": schema_id,
                        "json_schema": {
                            "type": "object",
                            "required": ["required_field"],
                            "properties": {
                                "required_field": {"type": "string"},
                                "present": {"type": "string"},
                            },
                        },
                    }
                ],
            )
            # Fabricating defaults ("unknown") is gone — the row is skipped.
            mock_validate.assert_not_called()
            db.execute.assert_not_called()
            mock_logger.warning.assert_called_once()
            assert (
                mock_logger.warning.call_args.args[0]
                == "structured_extraction.missing_required_fields"
            )

    @pytest.mark.asyncio
    async def test_process_validation_failure(self) -> None:
        """Schema validation failure → warning and continue."""
        db = AsyncMock()
        from workers.tasks.extract_structured import process_structured_output

        with patch(
            "workers.tasks.extract_structured._validate_against_schema",
            side_effect=Exception("invalid data"),
        ):
            schema_id = str(uuid4())
            await process_structured_output(
                db=db,
                user_id=_ORG_ID,
                episode_id=_EPISODE_ID,
                project_id=_PROJECT_ID,
                session_id=_SESSION_ID,
                parsed={"test_schema": {"field": "value"}},
                schemas=[{"name": "test_schema", "id": schema_id, "json_schema": {}}],
            )
            db.execute.assert_not_called()


@pytest.mark.unit
class TestBuildExtractionPrompt:
    """build_extraction_prompt sandboxed rendering of user prompt templates.

    Assertions are probe-locked against ``ImmutableSandboxedEnvironment``
    in the project venv (2026-12-07): dunder/global/mutation payloads raise
    ``SecurityError`` (surfaced here as ``ValidationError``), the ``|attr``
    filter payload renders inert-empty, and ``str.format`` dunder access
    raises ``SecurityError`` rather than rendering inert — contrary to an
    earlier spot-probe claim, so it is asserted as raising below.
    """

    @pytest.mark.parametrize(
        ("template_text", "marker"),
        [
            pytest.param(
                "{{ ''.__class__.__name__ }}",
                "__name__",
                id="dunder-class-name",
            ),
            pytest.param(
                "{{ ''.__class__.__mro__[1].__subclasses__() }}",
                "__subclasses__",
                id="dunder-mro-subclasses",
            ),
            pytest.param(
                "{{ lipsum.__globals__.os.popen('id').read() }}",
                "popen",
                id="lipsum-globals-popen",
            ),
            pytest.param(
                "{{ cycler.__init__.__globals__.os.popen('id').read() }}",
                "__init__",
                id="cycler-init-globals-popen",
            ),
            # Probe result: list mutation raises SecurityError in the
            # immutable sandbox (attribute 'append' is unsafe), so this is
            # grouped with the raising corpus, not the inert renders.
            pytest.param(
                "{{ schemas.append({}) }}",
                "append",
                id="list-append-mutation",
            ),
        ],
    )
    def test_adversarial_payloads_raise_validation_error(
        self, template_text: str, marker: str
    ) -> None:
        """Unsafe template expressions → ValidationError, marker not leaked."""
        from core.exceptions import ValidationError
        from workers.tasks.extract_structured import build_extraction_prompt

        with pytest.raises(
            ValidationError, match="unsafe template expressions"
        ) as exc_info:
            build_extraction_prompt(
                {"total": {"type": "number"}},
                "sample text",
                template_text=template_text,
            )
        assert marker in template_text
        assert marker not in str(exc_info.value)

    def test_str_format_dunder_raises_validation_error(self) -> None:
        """``str.format`` dunder access raises (probe-locked, not inert).

        The sandbox intercepts format-field attribute access, so
        ``"{0.__class__.__mro__}".format("")`` raises ``SecurityError``
        → ``ValidationError`` instead of rendering an empty string.
        """
        from core.exceptions import ValidationError
        from workers.tasks.extract_structured import build_extraction_prompt

        with pytest.raises(
            ValidationError, match="unsafe template expressions"
        ) as exc_info:
            build_extraction_prompt(
                {},
                "sample text",
                template_text='{{ "{0.__class__.__mro__}".format("") }}',
            )
        assert "format" not in str(exc_info.value)

    def test_attr_filter_dunder_renders_inert_empty(self) -> None:
        """``|attr('__class__')`` renders inert-empty (probe-locked)."""
        from workers.tasks.extract_structured import build_extraction_prompt

        result = build_extraction_prompt(
            {},
            "sample text",
            template_text="{{ ''|attr('__class__') }}",
        )
        assert result == ""

    def test_arithmetic_expression_evaluates_safely(self) -> None:
        """Benign arithmetic evaluates — accepted evaluate-safely semantics."""
        from workers.tasks.extract_structured import build_extraction_prompt

        result = build_extraction_prompt({}, "sample text", template_text="{{ 7*7 }}")
        assert result == "49"

    def test_legit_loop_and_tojson_renders_exactly(self) -> None:
        """Loop + ``| tojson`` over schemas renders the exact expected text."""
        from workers.tasks.extract_structured import build_extraction_prompt

        result = build_extraction_prompt(
            {"total": {"type": "number"}},
            "hello conv",
            template_text=(
                "{% for s in schemas %}{{ s.name }}:"
                "{{ s.json_schema | tojson }}{% endfor %}{{ conversation }}"
            ),
        )
        assert result == 'preview:{"total": {"type": "number"}}hello conv'

    def test_default_template_renders_without_template_text(self) -> None:
        """Default parity: cached disk ``enrich_episode`` renders both inputs."""
        from workers.tasks.extract_structured import build_extraction_prompt

        result = build_extraction_prompt(
            {"total": {"type": "number"}},
            "unique conversation marker",
        )
        assert "total" in result
        assert "unique conversation marker" in result

    def test_malformed_template_raises_syntax_error(self) -> None:
        """Malformed template → TemplateSyntaxError propagates (500 path)."""
        from jinja2.exceptions import TemplateSyntaxError

        from workers.tasks.extract_structured import build_extraction_prompt

        with pytest.raises(TemplateSyntaxError):
            build_extraction_prompt({}, "sample text", template_text="{{ ")
