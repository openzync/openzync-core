"""Unit tests for email_service — async SMTP delivery with Jinja2 templates."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jinja2.exceptions import SecurityError
from jinja2.sandbox import ImmutableSandboxedEnvironment

from core.email import EmailConfig
from core.exceptions import ExternalServiceError
from services.email_service import (
    EmailService,
    _env,
    _mask_email,
    render_email_template,
    render_text_template,
)


class TestMaskEmail:
    """Tests for the private _mask_email() helper."""

    def test_typical_email(self) -> None:
        assert _mask_email("user@example.com") == "u**r@example.com"

    def test_short_local_part(self) -> None:
        assert _mask_email("a@b.co") == "a**@b.co"

    def test_single_char_local(self) -> None:
        assert _mask_email("x@domain.com") == "x**@domain.com"

    def test_no_at_sign(self) -> None:
        """No @ sign still formats but with empty domain."""
        result = _mask_email("invalid")
        # partition("invalid", "@") → ("invalid", "", ""), so
        # local="invalid", domain="" → f"{local[0]}**{local[-1]}@{domain}"
        assert result == "i**d@"


class TestRenderEmailTemplate:
    """Tests for the standalone render_email_template() function."""

    async def test_successful_render(self) -> None:
        """Template renders with provided context."""
        mock_template = MagicMock()
        mock_template.render.return_value = "<html>Hello John</html>"

        with patch("services.email_service._env") as mock_env:
            mock_env.get_template.return_value = mock_template
            result = await render_email_template("welcome", {"name": "John"})

        assert result == "<html>Hello John</html>"
        mock_env.get_template.assert_called_once_with("welcome.html.jinja2")
        mock_template.render.assert_called_once_with(name="John")

    async def test_template_not_found_raises_error(self) -> None:
        """Missing template raises ExternalServiceError."""
        with patch("services.email_service._env") as mock_env:
            mock_env.get_template.side_effect = FileNotFoundError("missing")

            with pytest.raises(ExternalServiceError, match="Email template.*not found"):
                await render_email_template("nonexistent")

    async def test_empty_context(self) -> None:
        """Calling without context still works (empty render)."""
        mock_template = MagicMock()
        mock_template.render.return_value = "<html></html>"

        with patch("services.email_service._env") as mock_env:
            mock_env.get_template.return_value = mock_template

            result = await render_email_template("empty")
            assert result == "<html></html>"
            mock_template.render.assert_called_once_with()


class TestRenderTextTemplate:
    """Tests for the standalone render_text_template() function."""

    async def test_returns_plain_text(self) -> None:
        """Existing .txt.jinja2 template returns rendered text."""
        mock_template = MagicMock()
        mock_template.render.return_value = "Hello in plain text"

        with patch("services.email_service._env") as mock_env:
            mock_env.get_template.return_value = mock_template

            result = await render_text_template("welcome")
            assert result == "Hello in plain text"
            mock_env.get_template.assert_called_once_with("welcome.txt.jinja2")

    async def test_missing_text_template_returns_empty(self) -> None:
        """No .txt.jinja2 template returns empty fallback string."""
        with patch("services.email_service._env") as mock_env:
            mock_env.get_template.side_effect = FileNotFoundError("missing")

            result = await render_text_template("welcome")
            assert result == ""


class TestEmailService:
    """Tests for EmailService — send_email with mocked SMTP."""

    def _make_config(self) -> EmailConfig:
        return EmailConfig(
            host="smtp.example.com",
            port=587,
            username="user",
            password="pass",  # noqa: S106 — dummy SMTP creds for test double
            from_addr="noreply@openzync.tech",
            use_tls=False,
            start_tls=True,
        )

    async def test_send_email_with_html_only(self) -> None:
        """send_email dispatches an HTML-only message successfully."""
        config = self._make_config()
        service = EmailService(config)

        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            await service.send_email(
                to="user@example.com",
                subject="Welcome",
                html_body="<h1>Welcome!</h1>",
            )

        mock_send.assert_awaited_once()
        call_kwargs = mock_send.await_args[1]
        assert call_kwargs["hostname"] == "smtp.example.com"
        assert call_kwargs["port"] == 587
        assert call_kwargs["username"] == "user"
        assert call_kwargs["password"] == "pass"  # noqa: S105 — dummy test credential

    async def test_send_email_with_html_and_plain_text(self) -> None:
        """send_email with both HTML and plain text works."""
        config = self._make_config()
        service = EmailService(config)

        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            await service.send_email(
                to="user@example.com",
                subject="Welcome",
                html_body="<h1>Welcome!</h1>",
                text_body="Welcome!",
            )

        mock_send.assert_awaited_once()

    async def test_smtp_error_raises_external_service_error(self) -> None:
        """SMTP failure raises ExternalServiceError — not silently swallowed."""
        config = self._make_config()
        service = EmailService(config)

        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            mock_send.side_effect = ConnectionRefusedError("SMTP refused connection")

            with pytest.raises(ExternalServiceError, match="Failed to send email"):
                await service.send_email(
                    to="user@example.com",
                    subject="Welcome",
                    html_body="<h1>Welcome!</h1>",
                )

    async def test_send_email_no_auth(self) -> None:
        """When username/password are empty, None is passed to aiosmtplib."""
        config = EmailConfig(
            host="smtp.example.com",
            port=25,
            username="",
            password="",
            from_addr="noreply@openzync.tech",
            use_tls=False,
            start_tls=False,
        )
        service = EmailService(config)

        with patch("aiosmtplib.send", new_callable=AsyncMock) as mock_send:
            await service.send_email(
                to="user@example.com",
                subject="Test",
                html_body="<p>Test</p>",
            )

        call_kwargs = mock_send.await_args[1]
        assert call_kwargs["username"] is None
        assert call_kwargs["password"] is None


@pytest.mark.unit
class TestEmailSandboxedEnvironment:
    """Real ``_env`` sandbox behaviour — existing tests above mock ``_env``.

    These tests use the real environment and real disk templates.  They
    assert substitution only: ``select_autoescape()`` evaluates False for
    ``*.html.jinja2`` filenames (a pre-existing quirk, out of scope here),
    so no HTML-escaping claim is made either way.
    """

    def test_env_is_immutable_sandboxed_environment(self) -> None:
        """``_env`` is an ``ImmutableSandboxedEnvironment`` instance."""
        assert isinstance(_env, ImmutableSandboxedEnvironment)

    async def test_otp_email_template_renders_code_with_real_env(self) -> None:
        """Real ``otp`` disk template renders the code via the real env."""
        result = await render_email_template(
            "otp", {"code": "123456", "expiry_minutes": 10}
        )
        assert "123456" in result

    async def test_invite_text_template_renders_org_and_link(self) -> None:
        """Real ``invite`` text template renders org name and link."""
        result = await render_text_template(
            "invite",
            {
                "org_name": "OrgMarker",
                "invitee_name": "Invited User",
                "inviter_name": "Inviter",
                "link": "https://example.com/join",
                "expiry_hours": 24,
            },
        )
        assert "OrgMarker" in result
        assert "https://example.com/join" in result

    def test_env_chained_dunder_access_raises_security_error(self) -> None:
        """Chained dunder access via real ``_env`` raises ``SecurityError``."""
        with pytest.raises(SecurityError):
            _env.from_string("{{ ''.__class__.__mro__ }}").render()

    def test_env_bare_dunder_renders_inert_empty(self) -> None:
        """Bare terminal ``__class__`` renders inert-empty (probe-locked).

        Jinja's sandbox resolves a terminal unsafe attribute to an
        undefined that renders empty — verified by probe against both a
        plain ``ImmutableSandboxedEnvironment`` and this ``_env``; no
        class repr leaks.  Chained access (above) raises ``SecurityError``.
        """
        result = _env.from_string("{{ ''.__class__ }}").render()
        assert result == ""
