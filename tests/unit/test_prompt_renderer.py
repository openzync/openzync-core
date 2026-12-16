"""Unit tests for prompt_renderer — auto-injection, static registry, providers.

Tests cover:
- Basic rendering with explicit kwargs (eval-test path, no auto-injection).
- TYPE_DATA_SOURCES registry completeness and correctness.
- Auto-injection path with mocked DB session (each provider).
- Edge cases (missing template_text, unknown type, partial identifiers).
- return_context path.
- resolve_prompt_template_by_type (sync disk-cache lookup).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pytest import MonkeyPatch

from services.worker.prompt_renderer import (
    TYPE_DATA_SOURCES,
    DataSource,
    _fetch_classification_labels,
    _fetch_custom_instructions,
    _fetch_episode_content,
    _fetch_episode_metadata,
    _fetch_org_entity_types,
    _fetch_session_entities,
    _fetch_session_facts,
    _fetch_session_recent_history,
    _fetch_similar_episodes,
    _fetch_similar_facts,
    _fetch_structured_schemas,
    _fetch_user_classifications,
    _fetch_user_entities,
    _fetch_user_episodes,
    _fetch_user_facts,
    build_enrichment_prompt,
    render_prompt,
    resolve_prompt_template_by_type,
)

# ══════════════════════════════════════════════════════════════════════════════
# Fixtures
# ══════════════════════════════════════════════════════════════════════════════


@pytest.fixture
def session_id() -> UUID:
    return uuid4()


@pytest.fixture
def episode_id() -> UUID:
    return uuid4()


@pytest.fixture
def user_id() -> UUID:
    return uuid4()


@pytest.fixture
def project_id() -> UUID:
    return uuid4()


class MockResult:
    """Mimics ``CursorResult`` / ``ScalarResult`` for async session execute()."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> MockResult:
        return self

    def all(self) -> list[Any]:
        return self._rows

    def fetchall(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class FakeAsyncSession:
    """Minimal proxy that acts like an ``AsyncSession`` for ``async with``.

    The RLS tenant context is set and released through ``execute`` /
    ``rollback`` / ``commit``, so the fake records both the statements it
    ran and the order of the session operations — that is what lets the
    tests pin *when* the tenant was bound.
    """

    def __init__(self, execute_result: list[Any] | None = None) -> None:
        self._execute_result = execute_result or []
        self.executed: list[tuple[str, Any]] = []
        """``(sql, params)`` of every statement executed on this session."""
        self.operations: list[str] = []
        """Ordered log of session operations: execute / rollback / commit."""

    async def __aenter__(self) -> FakeAsyncSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    async def execute(self, query: Any, params: Any | None = None) -> MockResult:
        sql = str(query.text if hasattr(query, "text") else query)
        self.executed.append((sql, params))
        self.operations.append("execute")
        return MockResult(self._execute_result)

    async def rollback(self) -> None:
        """No-op — the RLS release sequence rolls back the transaction."""
        self.operations.append("rollback")

    async def commit(self) -> None:
        """No-op — recorded so a test can prove the release issues none."""
        self.operations.append("commit")

    def add(self, instance: Any) -> None:
        pass

    async def flush(self) -> None:
        pass

    async def refresh(self, instance: Any) -> None:
        pass


class _FakeSessionFactory:
    """Callable that mimics ``async_sessionmaker``.

    ``__call__`` is sync — ``async_sessionmaker()`` returns an ``AsyncSession``
    synchronously, then ``async with`` invokes the session's async context manager
    protocol (``__aenter__`` / ``__aexit__``).
    """

    def __init__(self, execute_result: list[Any] | None = None) -> None:
        self._execute_result = execute_result or []
        self.sessions: list[FakeAsyncSession] = []
        """Every session this factory handed out, in creation order."""

    def __call__(self) -> FakeAsyncSession:
        session = FakeAsyncSession(self._execute_result)
        self.sessions.append(session)
        return session


def make_fake_session_factory(
    execute_result: list[Any] | None = None,
) -> _FakeSessionFactory:
    """Return a callable that behaves like ``async_sessionmaker``."""
    return _FakeSessionFactory(execute_result)


@pytest.fixture
def mock_db_session_factory(user_id: UUID) -> Any:
    """Return a factory that behaves like ``async_sessionmaker``.

    Tests that need custom DB responses should instead monkeypatch
    individual provider functions in ``_PROVIDER_DISPATCH``.
    """
    return make_fake_session_factory()


# ══════════════════════════════════════════════════════════════════════════════
# TYPE_DATA_SOURCES registry tests
# ══════════════════════════════════════════════════════════════════════════════


class TestTypeDataSourceRegistry:
    """The static registry must cover the two live types and known variables."""

    def test_all_five_types_are_registered(self) -> None:
        assert set(TYPE_DATA_SOURCES.keys()) == {
            "enrich_episode",
            "user_summary",
        }

    def test_enrich_episode_sources(self) -> None:
        sources = TYPE_DATA_SOURCES["enrich_episode"]
        assert DataSource.EPISODE_CONTENT in sources
        assert DataSource.EPISODE_METADATA in sources
        assert DataSource.SESSION_ENTITIES in sources
        assert DataSource.SESSION_FACTS in sources
        assert DataSource.SESSION_RECENT_HISTORY in sources
        assert DataSource.SIMILAR_EPISODES in sources
        assert DataSource.SIMILAR_FACTS in sources
        assert DataSource.ORG_ENTITY_TYPES in sources
        assert DataSource.ORG_CLASSIFICATION_LABELS in sources
        assert DataSource.ORG_STRUCTURED_SCHEMAS in sources
        assert DataSource.CUSTOM_INSTRUCTIONS in sources
        assert len(sources) == 11

    def test_user_summary_sources(self) -> None:
        sources = TYPE_DATA_SOURCES["user_summary"]
        assert DataSource.USER_EPISODES in sources
        assert DataSource.USER_FACTS in sources
        assert DataSource.USER_ENTITIES in sources
        assert DataSource.USER_CLASSIFICATIONS in sources
        assert DataSource.CUSTOM_INSTRUCTIONS in sources
        assert len(sources) == 5

    def test_every_datasource_has_provider(self) -> None:
        """Every DataSource enum member must have a provider in _PROVIDER_DISPATCH."""
        from services.worker.prompt_renderer import _PROVIDER_DISPATCH

        defined_sources = set(DataSource)
        dispatched_sources = set(_PROVIDER_DISPATCH.keys())
        assert defined_sources == dispatched_sources, (
            f"Missing providers for: {defined_sources - dispatched_sources}"
        )


# ══════════════════════════════════════════════════════════════════════════════
# Basic rendering (eval-test path, no auto-injection)
# ══════════════════════════════════════════════════════════════════════════════


class TestBasicRender:
    """render_prompt with explicit kwargs and template_text — no DB needed."""

    @pytest.mark.asyncio
    async def test_simple_template_returns_as_is(self) -> None:
        """Template text is returned as plain text (no Jinja2 rendering).

        Context injection is handled by ``build_enrichment_prompt()``, not
        by the template renderer.
        """
        prompt = await render_prompt(
            "test_type",
            template_text="Hello {{ name }}!",
            name="World",
        )
        assert prompt == "Hello {{ name }}!"

    @pytest.mark.asyncio
    async def test_template_with_variables_returns_as_is(self) -> None:
        prompt = await render_prompt(
            "test_type",
            template_text="{{ a }} + {{ b }} = {{ c }}",
            a=1,
            b=2,
            c=3,
        )
        assert prompt == "{{ a }} + {{ b }} = {{ c }}"

    @pytest.mark.asyncio
    async def test_template_with_jinja_syntax_returns_as_is(self) -> None:
        prompt = await render_prompt(
            "test_type",
            template_text="{% if show %}VISIBLE{% else %}HIDDEN{% endif %}",
            show=True,
        )
        assert prompt == "{% if show %}VISIBLE{% else %}HIDDEN{% endif %}"

    @pytest.mark.asyncio
    async def test_template_with_loop_syntax_returns_as_is(self) -> None:
        prompt = await render_prompt(
            "test_type",
            template_text="{% for x in items %}{{ x }},{% endfor %}",
            items=["a", "b", "c"],
        )
        assert prompt == "{% for x in items %}{{ x }},{% endfor %}"

    @pytest.mark.asyncio
    async def test_resolves_disk_template_without_user_id(self) -> None:
        """Neither template_text nor user_id → startup disk cache, no auto-injection."""
        prompt, context = await render_prompt("enrich_episode", return_context=True)
        assert isinstance(prompt, str)
        assert prompt != ""
        assert context == {}

    @pytest.mark.asyncio
    async def test_extra_context_overrides_nothing_when_no_auto_inject(self) -> None:
        """When user_id is None, extra_context is the only context."""
        prompt = await render_prompt(
            "test_type",
            template_text="{{ key }}",
            key="explicit",
        )
        # Template text is returned as-is — no Jinja2 rendering.
        assert prompt == "{{ key }}"


# ══════════════════════════════════════════════════════════════════════════════
# Auto-injection path (mocked DB)
# ══════════════════════════════════════════════════════════════════════════════


class TestAutoInjection:
    """render_prompt with user_id + db_session_factory — uses providers."""

    @pytest.mark.asyncio
    async def test_unknown_prompt_type_raises_key_error(
        self,
        user_id: UUID,
        mock_db_session_factory: Any,
    ) -> None:
        with pytest.raises(KeyError, match="Unknown prompt type"):
            await render_prompt(
                "nonexistent_type",
                user_id=user_id,
                db_session_factory=mock_db_session_factory,
                template_text="ignored",
            )

    @staticmethod
    def _make_provider_side_effect(
        var_name: str,
        value: Any,
    ) -> Any:
        """Return a provider function that yields ``{var_name: value}``."""

        async def provider(**kwargs: Any) -> dict[str, Any]:
            return {var_name: value}

        return provider

    @pytest.mark.asyncio
    async def test_fact_extraction_injects_conversation(
        self,
        user_id: UUID,
        episode_id: UUID,
        session_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Override EPISODE_CONTENT provider to return known conversation."""
        from services.worker.prompt_renderer import (
            _PROVIDER_DISPATCH,
            DataSource,
        )

        async def mock_provider(**kwargs: Any) -> dict[str, Any]:
            return {"conversation": "Hello from mock"}

        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.EPISODE_CONTENT,
            mock_provider,
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_ENTITIES,
            self._make_provider_side_effect("known_entities", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_FACTS,
            self._make_provider_side_effect("existing_facts", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_RECENT_HISTORY,
            self._make_provider_side_effect("recent_history", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.EPISODE_METADATA,
            self._make_provider_side_effect("message_metadata", {}),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SIMILAR_EPISODES,
            self._make_provider_side_effect("similar_episodes", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SIMILAR_FACTS,
            self._make_provider_side_effect("related_facts", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_ENTITY_TYPES,
            self._make_provider_side_effect("entity_types", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_CLASSIFICATION_LABELS,
            self._make_provider_side_effect("intent_labels", ""),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_STRUCTURED_SCHEMAS,
            self._make_provider_side_effect("schemas", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.CUSTOM_INSTRUCTIONS,
            self._make_provider_side_effect("custom_instructions", ""),
        )

        prompt = await render_prompt(
            "enrich_episode",
            user_id=user_id,
            episode_id=episode_id,
            session_id=session_id,
            db_session_factory=make_fake_session_factory(),
            template_text="Extract: {{ conversation }}",
        )
        # Template text is returned as-is (no Jinja2).  Context is available
        # in the dict when return_context=True but the template is not rendered.
        assert prompt == "Extract: {{ conversation }}"

    @pytest.mark.asyncio
    async def test_extra_context_overrides_auto_injected(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Caller-provided extra_context takes precedence over injected values."""
        from services.worker.prompt_renderer import (
            _PROVIDER_DISPATCH,
            DataSource,
        )

        async def mock_content(**kwargs: Any) -> dict[str, Any]:
            return {"conversation": "from_db"}

        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.EPISODE_CONTENT,
            mock_content,
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_ENTITIES,
            self._make_provider_side_effect("known_entities", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_FACTS,
            self._make_provider_side_effect("existing_facts", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_RECENT_HISTORY,
            self._make_provider_side_effect("recent_history", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.EPISODE_METADATA,
            self._make_provider_side_effect("message_metadata", {}),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SIMILAR_EPISODES,
            self._make_provider_side_effect("similar_episodes", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SIMILAR_FACTS,
            self._make_provider_side_effect("related_facts", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_ENTITY_TYPES,
            self._make_provider_side_effect("entity_types", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_CLASSIFICATION_LABELS,
            self._make_provider_side_effect("intent_labels", ""),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_STRUCTURED_SCHEMAS,
            self._make_provider_side_effect("schemas", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.CUSTOM_INSTRUCTIONS,
            self._make_provider_side_effect("custom_instructions", ""),
        )

        prompt = await render_prompt(
            "enrich_episode",
            user_id=user_id,
            db_session_factory=make_fake_session_factory(),
            template_text="Data: {{ conversation }}",
            conversation="from_caller",
        )
        # Template text is returned as-is (no Jinja2).  Context is
        # injected by build_enrichment_prompt() downstream.
        assert prompt == "Data: {{ conversation }}"

    @pytest.mark.asyncio
    async def test_return_context_returns_tuple(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """When return_context=True, prompt string and context dict are returned."""
        from services.worker.prompt_renderer import (
            _PROVIDER_DISPATCH,
            DataSource,
        )

        async def mock_provider(**kwargs: Any) -> dict[str, Any]:
            return {"conversation": "ctx_data"}

        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.EPISODE_CONTENT,
            mock_provider,
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_ENTITIES,
            self._make_provider_side_effect("known_entities", ["e1", "e2"]),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_FACTS,
            self._make_provider_side_effect("existing_facts", [{"f1": 1}]),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SESSION_RECENT_HISTORY,
            self._make_provider_side_effect("recent_history", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.EPISODE_METADATA,
            self._make_provider_side_effect("message_metadata", {}),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SIMILAR_EPISODES,
            self._make_provider_side_effect("similar_episodes", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.SIMILAR_FACTS,
            self._make_provider_side_effect("related_facts", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_ENTITY_TYPES,
            self._make_provider_side_effect("entity_types", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_CLASSIFICATION_LABELS,
            self._make_provider_side_effect("intent_labels", ""),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.ORG_STRUCTURED_SCHEMAS,
            self._make_provider_side_effect("schemas", []),
        )
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.CUSTOM_INSTRUCTIONS,
            self._make_provider_side_effect("custom_instructions", ""),
        )

        result = await render_prompt(
            "enrich_episode",
            user_id=user_id,
            episode_id=uuid4(),
            session_id=uuid4(),
            db_session_factory=make_fake_session_factory(),
            template_text="Test: {{ conversation }}",
            return_context=True,
        )
        assert isinstance(result, tuple)
        prompt_str, context = result
        # Template text is returned as-is (no Jinja2 rendering).
        assert prompt_str == "Test: {{ conversation }}"
        assert "known_entities" in context
        assert context["known_entities"] == ["e1", "e2"]
        assert "existing_facts" in context
        assert context["existing_facts"] == [{"f1": 1}]

    @pytest.mark.asyncio
    async def test_injects_missing_user_id_no_auto_injection(
        self,
    ) -> None:
        """Without user_id, no providers are called — no context injection."""
        prompt = await render_prompt(
            "fact_extraction",
            template_text="{{ conversation }}",
            conversation="no_db_needed",
        )
        # Template text is returned as-is — no Jinja2 rendering.
        assert prompt == "{{ conversation }}"


# ══════════════════════════════════════════════════════════════════════════════
# user_summary computed variable (episode_count)
# ══════════════════════════════════════════════════════════════════════════════


class TestUserSummaryComputed:
    """user_summary type auto-computes episode_count from episodes list."""

    @pytest.mark.asyncio
    async def test_episode_count_is_computed(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        from services.worker.prompt_renderer import (
            _PROVIDER_DISPATCH,
            DataSource,
        )

        async def mock_episodes(**kwargs: Any) -> dict[str, Any]:
            return {
                "episodes": [
                    {"role": "user", "content": "Hi"},
                    {"role": "assistant", "content": "Hello"},
                ],
            }

        async def mock_provider(**kwargs: Any) -> dict[str, Any]:
            return {}

        # Only USER_EPISODES returns data; all others return empty
        monkeypatch.setitem(
            _PROVIDER_DISPATCH,
            DataSource.USER_EPISODES,
            mock_episodes,
        )
        for source in (
            DataSource.USER_FACTS,
            DataSource.USER_ENTITIES,
            DataSource.USER_CLASSIFICATIONS,
            DataSource.CUSTOM_INSTRUCTIONS,
        ):
            monkeypatch.setitem(_PROVIDER_DISPATCH, source, mock_provider)

        prompt, ctx = await render_prompt(
            "user_summary",
            user_id=user_id,
            db_session_factory=make_fake_session_factory(),
            template_text="Count: {{ episode_count }}",
            return_context=True,
        )
        assert ctx["episode_count"] == 2
        # Template text is returned as-is (no Jinja2 rendering).
        assert prompt == "Count: {{ episode_count }}"


# ══════════════════════════════════════════════════════════════════════════════
# resolve_prompt_template_by_type
# ══════════════════════════════════════════════════════════════════════════════


class TestResolveByType:
    """Sync disk-cache lookup for resolve_prompt_template_by_type."""

    @pytest.mark.unit
    def test_known_type_returns_non_empty_str(self) -> None:
        """Known type resolves to template text from the disk cache."""
        result = resolve_prompt_template_by_type("enrich_episode")
        assert isinstance(result, str)
        assert result != ""

    @pytest.mark.unit
    def test_unknown_type_raises_value_error(self) -> None:
        """Unknown type raises ValueError."""
        with pytest.raises(ValueError, match="No cached prompt template"):
            resolve_prompt_template_by_type("nonexistent_type")


# ══════════════════════════════════════════════════════════════════════════════
# RLS tenant context
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.unit
class TestRlsTenantContext:
    """The renderer binds the tenant before it queries and releases it after.

    Under enforced row-level security a session with no ``app.user_id`` sees
    zero rows, so the binding is not optional — it has to happen *before*
    the first provider query.  The release has to happen *before* the
    session closes: it drops the remembered context and rolls back.  It
    issues no statement, because the context is bound transaction-locally
    and PostgreSQL has already discarded it when the transaction ends.
    """

    @staticmethod
    def _stub_providers(monkeypatch: MonkeyPatch) -> list[list[tuple[str, Any]]]:
        """Replace every provider with one that records the session state.

        Returns:
            One entry per provider call, holding the statements the session
            had already run when the provider was entered.
        """
        from services.worker.prompt_renderer import _PROVIDER_DISPATCH, DataSource

        seen: list[list[tuple[str, Any]]] = []

        async def provider(**kwargs: Any) -> dict[str, Any]:
            seen.append(list(kwargs["db"].executed))
            return {}

        for source in DataSource:
            monkeypatch.setitem(_PROVIDER_DISPATCH, source, provider)
        return seen

    @pytest.mark.asyncio
    async def test_context_is_bound_before_the_first_provider_query(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Every provider sees the tenant already bound."""
        seen = self._stub_providers(monkeypatch)

        await render_prompt(
            "enrich_episode",
            user_id=user_id,
            db_session_factory=make_fake_session_factory(),
            template_text="Extract: {{ conversation }}",
        )

        assert seen, "the providers must have run"
        for executed in seen:
            assert "app.user_id" in executed[0][0]
            assert executed[0][1] == {
                "user_id": str(user_id),
                "bypass_rls": "false",
            }

    @pytest.mark.asyncio
    async def test_context_is_released_before_the_session_closes(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """The release rolls back — it does not issue a reset statement.

        The context is bound transaction-locally, so the end of the
        transaction already discarded it.  There is nothing left standing
        on the pooled connection to reset, and a reset statement would be
        a session-scoped GUC that could outlive the transaction.
        """
        self._stub_providers(monkeypatch)
        factory = make_fake_session_factory()

        await render_prompt(
            "enrich_episode",
            user_id=user_id,
            db_session_factory=factory,
            template_text="Extract: {{ conversation }}",
        )

        session = factory.sessions[0]
        assert session.operations[0] == "execute"
        assert session.operations[-1] == "rollback"
        # The release issued no statement of its own.
        assert session.operations.count("execute") == 1
        assert "commit" not in session.operations


# ══════════════════════════════════════════════════════════════════════════════
# Individual provider functions
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.unit
class TestProviderFetchEpisodeContent:
    """Tests for _fetch_episode_content."""

    @pytest.mark.asyncio
    async def test_with_episode_id(self, user_id: UUID, episode_id: UUID) -> None:
        """Returns conversation content when episode is found."""
        session = FakeAsyncSession(["Hello world"])
        result = await _fetch_episode_content(
            db=session,
            user_id=user_id,
            episode_id=episode_id,
        )
        assert result == {"conversation": "Hello world"}

    @pytest.mark.asyncio
    async def test_without_episode_id(self, user_id: UUID) -> None:
        """Returns empty conversation when episode_id is None."""
        result = await _fetch_episode_content(
            db=FakeAsyncSession(),
            user_id=user_id,
            episode_id=None,
        )
        assert result == {"conversation": ""}

    @pytest.mark.asyncio
    async def test_episode_not_found(self, user_id: UUID, episode_id: UUID) -> None:
        """Returns empty conversation when episode row is None."""
        session = FakeAsyncSession([])
        result = await _fetch_episode_content(
            db=session,
            user_id=user_id,
            episode_id=episode_id,
        )
        assert result == {"conversation": ""}


@pytest.mark.unit
class TestProviderFetchSessionEntities:
    """Tests for _fetch_session_entities."""

    @pytest.mark.asyncio
    async def test_no_session_id(
        self,
        user_id: UUID,
        project_id: UUID,
    ) -> None:
        """session_id is None → empty entities."""
        result = await _fetch_session_entities(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=None,
            graph_backend=None,
            project_id=project_id,
        )
        assert result == {"known_entities": []}

    @pytest.mark.asyncio
    async def test_no_project_id(
        self,
        user_id: UUID,
        session_id: UUID,
    ) -> None:
        """project_id is None → empty entities."""
        result = await _fetch_session_entities(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=session_id,
            graph_backend=None,
            project_id=None,
        )
        assert result == {"known_entities": []}

    @pytest.mark.asyncio
    async def test_no_graph_backend(
        self,
        user_id: UUID,
        session_id: UUID,
        project_id: UUID,
    ) -> None:
        """graph_backend is None → empty entities."""
        result = await _fetch_session_entities(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=session_id,
            graph_backend=None,
            project_id=project_id,
        )
        assert result == {"known_entities": []}

    @pytest.mark.asyncio
    async def test_with_falkor_graph_backend(
        self,
        user_id: UUID,
        session_id: UUID,
        project_id: UUID,
    ) -> None:
        """With an external backend, uses get_entities_for_session directly."""

        class FakeFalkorBackend:
            def __init__(self, db: Any = None) -> None:
                self.db = db

            async def get_entities_for_session(
                self,
                **kwargs: Any,
            ) -> list[dict[str, str]]:
                return [{"name": "Entity1", "entity_type": "Person"}]

        backend = FakeFalkorBackend()
        result = await _fetch_session_entities(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=session_id,
            graph_backend=backend,
            project_id=project_id,
            db_session_factory=make_fake_session_factory(),
        )
        assert result == {
            "known_entities": [{"name": "Entity1", "entity_type": "Person"}],
        }

    @pytest.mark.asyncio
    async def test_with_non_postgres_backend(
        self,
        user_id: UUID,
        session_id: UUID,
        project_id: UUID,
    ) -> None:
        """Uses graph_backend.get_entities_for_session directly."""

        class NonPostgresBackend:
            async def get_entities_for_session(
                self,
                **kwargs: Any,
            ) -> list[dict[str, str]]:
                return [{"name": "E1", "entity_type": "Location"}]

        backend = NonPostgresBackend()
        result = await _fetch_session_entities(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=session_id,
            graph_backend=backend,
            project_id=project_id,
        )
        assert result == {"known_entities": [{"name": "E1", "entity_type": "Location"}]}


@pytest.mark.unit
class TestProviderFetchSessionFacts:
    """Tests for _fetch_session_facts."""

    @pytest.mark.asyncio
    async def test_no_session_id(self, user_id: UUID) -> None:
        """Returns existing_facts as empty list."""
        result = await _fetch_session_facts(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=None,
        )
        assert result == {"existing_facts": []}

    @pytest.mark.asyncio
    async def test_with_session_id(
        self,
        user_id: UUID,
        session_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Mock FactRepository.list_by_session, returns facts."""
        from repositories.fact_repository import FactRepository

        async def mock_list_by_session(
            self: Any,
            user_id: UUID,
            session_id: UUID,
            limit: int,
        ) -> tuple[list[dict[str, str]], Any]:
            return [{"subject": "S", "predicate": "P", "object": "O"}], None

        monkeypatch.setattr(FactRepository, "list_by_session", mock_list_by_session)

        result = await _fetch_session_facts(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=session_id,
        )
        assert result == {
            "existing_facts": [{"subject": "S", "predicate": "P", "object": "O"}],
        }


@pytest.mark.unit
class TestProviderFetchSessionRecentHistory:
    """Tests for _fetch_session_recent_history."""

    @pytest.mark.asyncio
    async def test_no_session_id(self, user_id: UUID) -> None:
        """Returns recent_history as empty list."""
        result = await _fetch_session_recent_history(
            db=FakeAsyncSession(),
            user_id=user_id,
            session_id=None,
            episode_id=None,
        )
        assert result == {"recent_history": []}

    @pytest.mark.asyncio
    async def test_with_episode_id_filter(
        self,
        user_id: UUID,
        session_id: UUID,
        episode_id: UUID,
    ) -> None:
        """Excludes current episode from results."""

        rows = [
            ("assistant", "Hi there"),
            ("user", "Hello"),
        ]
        session = FakeAsyncSession(rows)

        result = await _fetch_session_recent_history(
            db=session,
            user_id=user_id,
            session_id=session_id,
            episode_id=episode_id,
        )
        assert result == {
            "recent_history": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there"},
            ],
        }

    @pytest.mark.asyncio
    async def test_without_episode_id(
        self,
        user_id: UUID,
        session_id: UUID,
    ) -> None:
        """Returns all recent history without episode filter."""

        rows = [("user", "Only message")]
        session = FakeAsyncSession(rows)

        result = await _fetch_session_recent_history(
            db=session,
            user_id=user_id,
            session_id=session_id,
            episode_id=None,
        )
        assert result == {
            "recent_history": [{"role": "user", "content": "Only message"}],
        }


@pytest.mark.unit
class TestProviderFetchEpisodeMetadata:
    """Tests for _fetch_episode_metadata."""

    @pytest.mark.asyncio
    async def test_with_episode_id(self, user_id: UUID, episode_id: UUID) -> None:
        """Returns metadata dict."""
        session = FakeAsyncSession([{"key": "value", "source": "test"}])
        result = await _fetch_episode_metadata(
            db=session,
            user_id=user_id,
            episode_id=episode_id,
        )
        assert result == {"message_metadata": {"key": "value", "source": "test"}}

    @pytest.mark.asyncio
    async def test_without_episode_id(self, user_id: UUID) -> None:
        """Returns empty metadata dict."""
        result = await _fetch_episode_metadata(
            db=FakeAsyncSession(),
            user_id=user_id,
            episode_id=None,
        )
        assert result == {"message_metadata": {}}


@pytest.mark.unit
class TestProviderFetchSimilarEpisodes:
    """Tests for _fetch_similar_episodes."""

    @pytest.mark.asyncio
    async def test_no_episode_id(self, user_id: UUID) -> None:
        """Returns empty list when no episode_id."""
        result = await _fetch_similar_episodes(
            db=FakeAsyncSession(),
            episode_id=None,
            user_id=user_id,
        )
        assert result == {"similar_episodes": []}

    @pytest.mark.asyncio
    async def test_no_user_id(self, user_id: UUID, episode_id: UUID) -> None:
        """Returns empty list when no user_id."""
        result = await _fetch_similar_episodes(
            db=FakeAsyncSession(),
            episode_id=episode_id,
            user_id=None,
        )
        assert result == {"similar_episodes": []}

    @pytest.mark.asyncio
    async def test_with_valid_ids(
        self,
        episode_id: UUID,
        user_id: UUID,
        project_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Uses EpisodeRepository.search_by_bm25, filters out current episode."""
        from repositories.episode_repository import EpisodeRepository

        async def mock_search_by_bm25(
            self: Any,
            query: str,
            project_id: UUID,
            user_id: UUID,
            limit: int,
        ) -> list[dict[str, Any]]:
            return [
                {
                    "id": str(uuid4()),
                    "content": "Similar one",
                    "role": "user",
                    "score": 0.85,
                },
                {"id": str(episode_id), "content": "Self match"},
                {
                    "id": str(uuid4()),
                    "content": "Similar two",
                    "role": "assistant",
                    "score": 0.72,
                },
            ]

        monkeypatch.setattr(EpisodeRepository, "search_by_bm25", mock_search_by_bm25)

        # First DB query returns (content, project_id) for the episode
        session = FakeAsyncSession([("query content", project_id)])
        result = await _fetch_similar_episodes(
            db=session,
            episode_id=episode_id,
            user_id=user_id,
        )
        assert len(result["similar_episodes"]) == 2
        # The current episode_id should be filtered out
        ids = [ep["id"] for ep in result["similar_episodes"]]
        assert str(episode_id) not in ids


@pytest.mark.unit
class TestProviderFetchSimilarFacts:
    """Tests for _fetch_similar_facts."""

    @pytest.mark.asyncio
    async def test_no_episode_id(self, user_id: UUID) -> None:
        """Returns empty list when no episode_id."""
        result = await _fetch_similar_facts(
            db=FakeAsyncSession(),
            episode_id=None,
            user_id=user_id,
        )
        assert result == {"related_facts": []}

    @pytest.mark.asyncio
    async def test_no_user_id(self, user_id: UUID, episode_id: UUID) -> None:
        """Returns empty list when no user_id."""
        result = await _fetch_similar_facts(
            db=FakeAsyncSession(),
            episode_id=episode_id,
            user_id=None,
        )
        assert result == {"related_facts": []}

    @pytest.mark.asyncio
    async def test_with_valid_ids(
        self,
        episode_id: UUID,
        user_id: UUID,
        project_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Uses FactRepository.search_by_bm25."""
        from repositories.fact_repository import FactRepository

        async def mock_search_by_bm25(
            self: Any,
            query: str,
            project_id: UUID,
            user_id: UUID,
            limit: int,
        ) -> list[dict[str, Any]]:
            return [
                {"subject": "S1", "predicate": "P1", "object": "O1", "score": 0.9},
            ]

        monkeypatch.setattr(FactRepository, "search_by_bm25", mock_search_by_bm25)

        session = FakeAsyncSession([("query content", project_id)])
        result = await _fetch_similar_facts(
            db=session,
            episode_id=episode_id,
            user_id=user_id,
        )
        assert result == {
            "related_facts": [
                {"subject": "S1", "predicate": "P1", "object": "O1", "score": 0.9},
            ],
        }


@pytest.mark.unit
class TestProviderFetchOrgEntityTypes:
    """Tests for _fetch_org_entity_types."""

    @pytest.mark.asyncio
    async def test_no_schemas(self, user_id: UUID) -> None:
        """Returns default entity types when no schemas."""
        session = FakeAsyncSession([])
        result = await _fetch_org_entity_types(
            db=session,
            user_id=user_id,
        )
        assert result == {
            "entity_types": [
                "Person",
                "Organization",
                "Product",
                "Location",
                "Date",
                "Custom",
            ],
        }

    @pytest.mark.asyncio
    async def test_with_schemas(self, user_id: UUID) -> None:
        """Returns types from schemas."""
        rows = [({"types": ["Person", "Organization", "Product"]},)]
        session = FakeAsyncSession(rows)
        result = await _fetch_org_entity_types(
            db=session,
            user_id=user_id,
        )
        assert result == {
            "entity_types": ["Person", "Organization", "Product"],
        }

    @pytest.mark.asyncio
    async def test_with_schemas_missing_types_key(self, user_id: UUID) -> None:
        """Schema dict without 'types' key → defaults."""
        rows = [({"name": "custom_schema", "description": "no types"},)]
        session = FakeAsyncSession(rows)
        result = await _fetch_org_entity_types(
            db=session,
            user_id=user_id,
        )
        assert result == {
            "entity_types": [
                "Person",
                "Organization",
                "Product",
                "Location",
                "Date",
                "Custom",
            ],
        }


@pytest.mark.unit
class TestProviderFetchClassificationLabels:
    """Tests for _fetch_classification_labels."""

    @pytest.mark.asyncio
    async def test_no_schemas(self, user_id: UUID) -> None:
        """Returns default labels."""
        session = FakeAsyncSession([])
        result = await _fetch_classification_labels(
            db=session,
            user_id=user_id,
        )
        assert result == {
            "intent_labels": (
                "greeting, question, command, complaint, chit-chat, "
                "farewell, request, confirmation"
            ),
            "emotion_labels": (
                "joy, frustration, sadness, anger, neutral, surprise, fear, disgust"
            ),
            "valence_options": "positive, negative, neutral",
            "arousal_options": "low, medium, high",
        }

    @pytest.mark.asyncio
    async def test_with_schemas(self, user_id: UUID) -> None:
        """Returns merged labels from schemas."""
        rows = [
            (
                {
                    "intent": ["ask", "tell"],
                    "emotion": ["happy", "sad"],
                    "valence": ["pos", "neg"],
                    "arousal": ["high", "low"],
                },
            )
        ]
        session = FakeAsyncSession(rows)
        result = await _fetch_classification_labels(
            db=session,
            user_id=user_id,
        )
        assert result["intent_labels"] == "ask, tell"
        assert result["emotion_labels"] == "happy, sad"
        assert result["valence_options"] == "neg, pos"
        assert result["arousal_options"] == "high, low"

    @pytest.mark.asyncio
    async def test_with_partial_schema(self, user_id: UUID) -> None:
        """Schema with only some fields → only those are customized."""
        rows = [({"intent": ["question"]},)]
        session = FakeAsyncSession(rows)
        result = await _fetch_classification_labels(
            db=session,
            user_id=user_id,
        )
        assert result["intent_labels"] == "question"
        # Other fields fall back to defaults
        assert "frustration" in result["emotion_labels"]
        assert "positive" in result["valence_options"]
        assert "medium" in result["arousal_options"]


@pytest.mark.unit
class TestProviderFetchStructuredSchemas:
    """Tests for _fetch_structured_schemas."""

    @pytest.mark.asyncio
    async def test_returns_schemas(self, user_id: UUID) -> None:
        """Returns list of schemas from DB."""
        rows = [
            (uuid4(), "schema1", {"type": "object"}, "template1"),
            (uuid4(), "schema2", {"type": "array"}, "template2"),
        ]
        session = FakeAsyncSession(rows)
        result = await _fetch_structured_schemas(
            db=session,
            user_id=user_id,
        )
        assert len(result["schemas"]) == 2
        assert result["schemas"][0]["name"] == "schema1"
        assert result["schemas"][1]["name"] == "schema2"
        assert result["schemas"][0]["json_schema"] == {"type": "object"}
        assert result["schemas"][0]["prompt_template"] == "template1"


@pytest.mark.unit
class TestProviderFetchUserEpisodes:
    """Tests for _fetch_user_episodes."""

    @pytest.mark.asyncio
    async def test_no_user_id(self, user_id: UUID) -> None:
        """Returns empty list."""
        result = await _fetch_user_episodes(
            db=FakeAsyncSession(),
            user_id=None,
        )
        assert result == {"episodes": []}

    @pytest.mark.asyncio
    async def test_with_user_id(
        self,
        user_id: UUID,
    ) -> None:
        """Returns episodes from DB."""
        # Rows are (role, content) tuples; result is reversed to chronological
        rows = [("assistant", "Hello"), ("user", "Hi")]
        session = FakeAsyncSession(rows)
        result = await _fetch_user_episodes(
            db=session,
            user_id=user_id,
        )
        assert result == {
            "episodes": [
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
            ],
        }


@pytest.mark.unit
class TestProviderFetchUserFacts:
    """Tests for _fetch_user_facts."""

    @pytest.mark.asyncio
    async def test_no_user_id(self, user_id: UUID) -> None:
        """Returns empty list."""
        result = await _fetch_user_facts(
            db=FakeAsyncSession(),
            user_id=None,
        )
        assert result == {"facts": []}

    @pytest.mark.asyncio
    async def test_with_user_id(
        self,
        user_id: UUID,
    ) -> None:
        """Returns facts from DB."""
        rows = [
            ("Subject1", "Predicate1", "Object1"),
            ("Subject2", "Predicate2", "Object2"),
        ]
        session = FakeAsyncSession(rows)
        result = await _fetch_user_facts(
            db=session,
            user_id=user_id,
        )
        assert result == {
            "facts": [
                {"subject": "Subject1", "predicate": "Predicate1", "object": "Object1"},
                {"subject": "Subject2", "predicate": "Predicate2", "object": "Object2"},
            ],
        }

    @pytest.mark.asyncio
    async def test_query_applies_effective_at_predicate(
        self,
        user_id: UUID,
    ) -> None:
        """The facts query applies the effective-at predicate so superseded
        (valid_to closed) and retracted (invalid_at set) facts do not leak
        into LLM extraction prompts."""

        class _RecordingSession(FakeAsyncSession):
            async def execute(
                self, query: Any, params: Any | None = None
            ) -> MockResult:
                self.executed_sql = str(query.text if hasattr(query, "text") else query)
                return await super().execute(query, params)

        session = _RecordingSession(
            [("Subject1", "Predicate1", "Object1")],
        )
        await _fetch_user_facts(db=session, user_id=user_id)

        assert (
            "(f.invalid_at IS NULL OR f.invalid_at > :effective_at)"
            in session.executed_sql
        )
        assert (
            "(f.valid_from IS NULL OR f.valid_from <= :effective_at)"
            in session.executed_sql
        )
        assert (
            "(f.valid_to IS NULL OR f.valid_to > :effective_at)" in session.executed_sql
        )


@pytest.mark.unit
class TestProviderFetchUserEntities:
    """Tests for _fetch_user_entities."""

    @pytest.mark.asyncio
    async def test_no_user_id(self, user_id: UUID) -> None:
        """Returns empty list without reaching for the graph backend."""
        graph_backend = AsyncMock()

        result = await _fetch_user_entities(
            db=FakeAsyncSession(),
            user_id=None,
            graph_backend=graph_backend,
            project_id=None,
        )
        assert result == {"entities": []}
        # The user_id guard runs before the backend guard
        # (services/worker/prompt_renderer.py:723) — a missing user never
        # reaches the graph, and never fails on a missing backend.
        graph_backend.get_entities_for_user.assert_not_awaited()


@pytest.mark.unit
class TestProviderFetchUserClassifications:
    """Tests for _fetch_user_classifications."""

    @pytest.mark.asyncio
    async def test_no_user_id(self, user_id: UUID) -> None:
        """Returns empty classifications."""
        result = await _fetch_user_classifications(
            db=FakeAsyncSession(),
            user_id=None,
        )
        assert result == {
            "classifications": {"top_intents": [], "top_emotions": []},
        }


@pytest.mark.unit
class TestProviderFetchCustomInstructions:
    """Tests for _fetch_custom_instructions."""

    @pytest.mark.asyncio
    async def test_no_instructions(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Returns empty custom_instructions."""
        from repositories.custom_instruction_repository import (
            CustomInstructionRepository,
        )

        async def mock_get_by_scope(
            self: Any,
            **kwargs: Any,
        ) -> list[Any]:
            return []

        monkeypatch.setattr(
            CustomInstructionRepository,
            "get_by_scope",
            mock_get_by_scope,
        )

        result = await _fetch_custom_instructions(
            db=FakeAsyncSession(),
            user_id=user_id,
        )
        assert result == {"custom_instructions": ""}

    @pytest.mark.asyncio
    async def test_with_instructions(
        self,
        user_id: UUID,
        monkeypatch: MonkeyPatch,
    ) -> None:
        """Uses CustomInstructionRepository.get_by_scope and formats result."""
        from repositories.custom_instruction_repository import (
            CustomInstructionRepository,
        )

        class MockInstruction:
            def __init__(self, name: str, text: str) -> None:
                self.name = name
                self.text = text

        async def mock_get_by_scope(
            self: Any,
            **kwargs: Any,
        ) -> list[Any]:
            return [MockInstruction("style", "Be concise.")]

        monkeypatch.setattr(
            CustomInstructionRepository,
            "get_by_scope",
            mock_get_by_scope,
        )

        # format_custom_instructions is imported lazily — ensure the module
        # is in sys.modules before monkeypatching.
        import services.custom_instruction_service  # noqa: F811

        def mock_format(instructions: list[dict[str, str]]) -> str:
            return "Be concise."

        monkeypatch.setattr(
            services.custom_instruction_service,
            "format_custom_instructions",
            mock_format,
        )

        result = await _fetch_custom_instructions(
            db=FakeAsyncSession(),
            user_id=user_id,
        )
        assert result == {"custom_instructions": "Be concise."}


# ══════════════════════════════════════════════════════════════════════════════
# build_enrichment_prompt tests
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.unit
class TestBuildEnrichmentPrompt:
    """Tests for build_enrichment_prompt — Jinja render of the real template.

    Contract: context sections render inside ``enrich_episode_v1.jinja2``
    (the EXISTING FACTS table keeps the template's ``E{i}`` refs that
    invalidation resolution depends on); per-section ``include_*`` flags
    hide only the OUTPUT SCHEMA blocks, never the context tables.
    """

    @staticmethod
    def _template() -> str:
        """The real ``enrich_episode`` template from the startup disk cache."""
        return resolve_prompt_template_by_type("enrich_episode")

    def test_basic_system_prompt(self) -> None:
        """Just the system prompt, no context sections appended."""
        result = build_enrichment_prompt("You are a helpful assistant.", {})
        assert result == "You are a helpful assistant."

    def test_with_metadata(self) -> None:
        """Adds MESSAGE METADATA section."""
        ctx = {"message_metadata": {"source": "web", "timestamp": "2024-01-01"}}
        result = build_enrichment_prompt("System prompt", ctx)
        assert "## MESSAGE METADATA" in result
        assert '"source"' in result
        assert '"web"' in result

    def test_with_known_entities(self) -> None:
        """KNOWN ENTITIES context table renders; flag hides only the schema."""
        ctx = {
            "known_entities": [
                {"name": "Acme Corp", "entity_type": "Organization"},
                {"name": "John", "entity_type": "Person"},
            ],
        }
        result = build_enrichment_prompt(self._template(), ctx)
        assert "## KNOWN ENTITIES" in result
        assert "| Acme Corp | Organization |" in result
        assert "| John | Person |" in result
        # include_entities=False hides the OUTPUT SCHEMA blocks …
        hidden = build_enrichment_prompt(self._template(), ctx, include_entities=False)
        assert "### 2. entities" not in hidden
        assert "### 3. relationships" not in hidden
        # … but the context table stays (the LLM still sees known entities).
        assert "## KNOWN ENTITIES" in hidden

    def test_with_existing_facts(self) -> None:
        """EXISTING FACTS table keeps the template's ``E{i}`` refs."""
        ctx = {
            "existing_facts": [
                {"subject": "S1", "predicate": "P1", "object": "O1"},
                {"subject": "S2", "predicate": "P2", "object": "O2"},
            ],
        }
        result = build_enrichment_prompt(self._template(), ctx)
        assert "## EXISTING FACTS" in result
        assert "| E1 | S1 | P1 | O1 |" in result
        assert "| E2 | S2 | P2 | O2 |" in result
        # include_facts=False hides the OUTPUT SCHEMA block …
        hidden = build_enrichment_prompt(self._template(), ctx, include_facts=False)
        assert "### 4. facts" not in hidden
        # … but the E{i} context table stays (invalidation needs the refs).
        assert "| E1 | S1 | P1 | O1 |" in hidden

    def test_with_recent_history(self) -> None:
        """RECENT CONVERSATION renders turns chronologically."""
        ctx = {
            "recent_history": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there"},
            ],
        }
        result = build_enrichment_prompt(self._template(), ctx)
        assert "## RECENT CONVERSATION" in result
        assert "[user]" in result
        assert "Hello" in result
        assert "[assistant]" in result
        assert "Hi there" in result

    def test_with_similar_episodes(self) -> None:
        """SIMILAR EPISODES section renders matches with scores."""
        ctx = {
            "similar_episodes": [
                {"role": "user", "content": "Similar query", "score": 0.85},
            ],
        }
        result = build_enrichment_prompt(self._template(), ctx)
        assert "## SIMILAR EPISODES" in result
        assert "Similar query" in result

    def test_with_related_facts(self) -> None:
        """RELATED FACTS table renders."""
        ctx = {
            "related_facts": [
                {"subject": "RS", "predicate": "RP", "object": "RO", "score": 0.95},
            ],
        }
        result = build_enrichment_prompt(self._template(), ctx)
        assert "## RELATED FACTS" in result
        assert "| RS | RP | RO |" in result

    def test_with_conversation(self) -> None:
        """NOW EXTRACT block carries the episode content."""
        ctx = {"conversation": "User said something important."}
        result = build_enrichment_prompt(self._template(), ctx)
        assert "## NOW EXTRACT FROM THIS MESSAGE" in result
        assert "User said something important." in result

    def test_all_sections_together(self) -> None:
        """All-on golden render: every OUTPUT SCHEMA block + E{i} refs."""
        ctx = {
            "message_metadata": {"key": "val"},
            "known_entities": [{"name": "E1", "entity_type": "Type"}],
            "existing_facts": [
                {"subject": "S1", "predicate": "P1", "object": "O1"},
                {"subject": "S2", "predicate": "P2", "object": "O2"},
            ],
            "recent_history": [{"role": "user", "content": "Hi"}],
            "similar_episodes": [
                {"role": "assistant", "content": "Prev answer", "score": 0.8}
            ],
            "related_facts": [
                {"subject": "RS", "predicate": "RP", "object": "RO", "score": 0.9}
            ],
            "conversation": "Extract from this.",
        }
        result = build_enrichment_prompt(self._template(), ctx)
        # Context sections …
        assert "## KNOWN ENTITIES" in result
        assert "## EXISTING FACTS" in result
        assert "| E1 | S1 | P1 | O1 |" in result
        assert "| E2 | S2 | P2 | O2 |" in result
        assert "## RECENT CONVERSATION" in result
        assert "## SIMILAR EPISODES" in result
        assert "## RELATED FACTS" in result
        assert "## NOW EXTRACT FROM THIS MESSAGE" in result
        assert "Extract from this." in result
        # … and every OUTPUT SCHEMA block exactly once.
        for marker in (
            "### 1. classification",
            "### 2. entities",
            "### 3. relationships",
            "### 4. facts",
            "### 5. structured_extractions",
        ):
            assert result.count(marker) == 1, marker

    def test_empty_context(self) -> None:
        """Empty context produces just the system prompt."""
        result = build_enrichment_prompt("Instructions", {})
        assert result == "Instructions"


@pytest.mark.unit
class TestBuildEnrichmentPromptSandbox:
    """build_enrichment_prompt renders disk templates in the sandbox.

    Disk templates are trusted, so a sandbox rejection is a template bug:
    ``SecurityError`` propagates unwrapped (never converted to the core
    ``ValidationError`` used for user-supplied templates).
    """

    @staticmethod
    def _template() -> str:
        """The real ``enrich_episode`` template from the startup disk cache."""
        return resolve_prompt_template_by_type("enrich_episode")

    @staticmethod
    def _representative_ctx() -> dict[str, Any]:
        """Context exercising dict ``.get()``, ``| tojson`` and slicing paths."""
        return {
            "schemas": [
                {
                    "name": "orders_schema",
                    "json_schema": {"total": {"type": "number"}},
                    "prompt_template": "extract the total",
                }
            ],
            "known_entities": [{"name": "Acme Corp", "entity_type": "Organization"}],
            "existing_facts": [{"subject": "S1", "predicate": "P1", "object": "O1"}],
            "conversation": "Order total $42.00.",
        }

    def test_dunder_access_raises_unwrapped_security_error(self) -> None:
        """Dunder access → jinja2 SecurityError, not core ValidationError."""
        from jinja2.exceptions import SecurityError

        from core.exceptions import ValidationError as CoreValidationError

        with pytest.raises(SecurityError) as exc_info:
            build_enrichment_prompt("{{ ''.__class__.__mro__ }}", {})
        assert not isinstance(exc_info.value, CoreValidationError)

    def test_real_disk_template_renders_benign_ctx(self) -> None:
        """Real disk template + representative ctx renders schema fragments."""
        result = build_enrichment_prompt(self._template(), self._representative_ctx())
        assert "orders_schema" in result
        assert '"total"' in result

    def test_mixed_include_flags_variant_still_renders(self) -> None:
        """include_facts=False hides only the facts schema block."""
        result = build_enrichment_prompt(
            self._template(),
            self._representative_ctx(),
            include_facts=False,
        )
        assert "orders_schema" in result
        assert "### 4. facts" not in result


@pytest.mark.unit
class TestEnrichEpisodePromptPredicateRule:
    """v1+v2 templates require single snake_case predicate tokens.

    The relationships and facts sections must both carry the rule
    (prose and JSON placeholder), and the template placeholders must
    still expand — a render that swallows ``{{ conversation }}`` or the
    context tables would silently change extraction behaviour.
    """

    _PROMPTS_DIR: Path = (
        Path(__file__).resolve().parents[2] / "services" / "worker" / "prompts"
    )

    @pytest.mark.parametrize("version", ["v1", "v2"])
    def test_snake_case_rule_in_relationships_and_facts(self, version: str) -> None:
        template = (self._PROMPTS_DIR / f"enrich_episode_{version}.jinja2").read_text(
            encoding="utf-8"
        )
        ctx: dict[str, Any] = {
            "conversation": "PLACEHOLDER_CONVERSATION_TEXT",
            "known_entities": [{"name": "Bob", "entity_type": "Person"}],
            "existing_facts": [
                {"subject": "Alice", "predicate": "works_at", "object": "Acme"}
            ],
        }

        result = build_enrichment_prompt(template, ctx)

        relationships_section = result.split("### 3. relationships", 1)[1].split(
            "### 4. facts", 1
        )[0]
        facts_section = result.split("### 4. facts", 1)[1]
        rule = "single snake_case token matching [a-z0-9_]"
        assert rule in relationships_section
        assert "never spaces or hyphens" in relationships_section
        assert rule in facts_section
        assert "never spaces or hyphens" in facts_section

        # Placeholders expanded: conversation, known entities, facts.
        assert "PLACEHOLDER_CONVERSATION_TEXT" in result
        assert "| Bob | Person |" in result
        assert "| E1 | Alice | works_at | Acme |" in result
        assert "{{" not in result
        assert "{%" not in result
