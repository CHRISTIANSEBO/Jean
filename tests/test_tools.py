import base64
import pytest
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _b64(text: str) -> str:
    """Base64url-encode a string the same way Gmail does."""
    return base64.urlsafe_b64encode(text.encode()).decode()


# ---------------------------------------------------------------------------
# _extract_body
# ---------------------------------------------------------------------------

# Import after patching authenticate_gmail so the module loads without OAuth
with patch("agent.file_handler.authenticate_gmail", return_value=MagicMock()):
    from agent.tools import _extract_body, _html_to_text, _header, URGENT_KEYWORDS


class TestExtractBody:
    def test_simple_text_plain(self):
        payload = {"mimeType": "text/plain", "body": {"data": _b64("Hello world")}}
        assert _extract_body(payload) == "Hello world"

    def test_multipart_prefers_plain_over_html(self):
        payload = {
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/html", "body": {"data": _b64("<b>HTML</b>")}},
                {"mimeType": "text/plain", "body": {"data": _b64("Plain text")}},
            ],
        }
        assert _extract_body(payload) == "Plain text"

    def test_multipart_falls_back_to_html(self):
        # HTML-only bodies are stripped to readable text (markup removed).
        payload = {
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/html", "body": {"data": _b64("<b>HTML only</b>")}},
            ],
        }
        assert _extract_body(payload) == "HTML only"

    def test_empty_body_data(self):
        payload = {"mimeType": "text/plain", "body": {"data": ""}}
        assert _extract_body(payload) == ""

    def test_no_matching_mime_type(self):
        payload = {"mimeType": "application/pdf", "body": {}}
        assert _extract_body(payload) == ""

    def test_nested_multipart(self):
        inner = {"mimeType": "text/plain", "body": {"data": _b64("Nested plain")}}
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "multipart/alternative", "parts": [inner]},
            ],
        }
        assert _extract_body(payload) == "Nested plain"


class TestHtmlToText:
    def test_strips_basic_tags(self):
        assert _html_to_text("<b>Hello</b> <i>world</i>") == "Hello world"

    def test_drops_script_and_style(self):
        html = (
            "<html><head><style>.x{color:red}</style></head>"
            "<body><p>Visible</p><script>evil()</script></body></html>"
        )
        out = _html_to_text(html)
        assert "Visible" in out
        assert "evil" not in out
        assert "color:red" not in out

    def test_block_tags_become_newlines(self):
        out = _html_to_text("<p>Line one</p><p>Line two</p>")
        assert "Line one" in out
        assert "Line two" in out
        assert "\n" in out

    def test_unescapes_entities(self):
        assert _html_to_text("Tom &amp; Jerry &lt;3") == "Tom & Jerry <3"

    def test_html_extract_body_strips_markup(self):
        payload = {
            "mimeType": "text/html",
            "body": {"data": _b64("<div>Hi <a href='#'>there</a></div>")},
        }
        assert _extract_body(payload) == "Hi there"

    def test_plain_text_is_untouched(self):
        # A < in plain text must NOT be mangled by HTML parsing.
        payload = {"mimeType": "text/plain", "body": {"data": _b64("a < b and c > d")}}
        assert _extract_body(payload) == "a < b and c > d"


class TestHeaderLookup:
    def test_exact_case_match(self):
        headers = [{"name": "Subject", "value": "Hello"}]
        assert _header(headers, "Subject") == "Hello"

    def test_case_insensitive_match(self):
        # RFC 5322 header names are case-insensitive; senders vary the case.
        headers = [{"name": "subject", "value": "lower"}, {"name": "FROM", "value": "a@b.com"}]
        assert _header(headers, "Subject") == "lower"
        assert _header(headers, "From") == "a@b.com"

    def test_missing_header_returns_default(self):
        assert _header([], "Subject", "(no subject)") == "(no subject)"

    def test_malformed_header_without_name_key(self):
        headers = [{"value": "orphan"}, {"name": "Subject", "value": "ok"}]
        assert _header(headers, "Subject") == "ok"


class TestSummarizeEmail:
    def test_summarize_email_formats_correctly(self):
        msg = {"subject": "Test Subject", "sender": "a@b.com", "body": "Hello there"}
        # Import inside to avoid side effects
        from agent.tools import summarize_email
        result = summarize_email.invoke({"msg": msg})
        assert "Subject: Test Subject" in result
        assert "From: a@b.com" in result
        assert "Body: Hello there" in result


# ---------------------------------------------------------------------------
# open_email — error handling + query robustness
# ---------------------------------------------------------------------------

class TestOpenEmail:
    def _service_with(self, list_result=None, get_result=None, list_side_effect=None):
        svc = MagicMock()
        if list_side_effect is not None:
            svc.users().messages().list().execute.side_effect = list_side_effect
        else:
            svc.users().messages().list().execute.return_value = list_result or {"messages": []}
        if get_result is not None:
            svc.users().messages().get().execute.return_value = get_result
        return svc

    def test_invalid_sender_rejected(self):
        from agent.tools import open_email
        result = open_email.invoke({"sender_email": "not-an-email"})
        assert "Invalid" in result

    def test_gmail_list_failure_returns_friendly_message(self):
        # The reported bug: a Gmail hiccup raised and surfaced as a generic error.
        # It must now return a friendly, non-raising message.
        svc = self._service_with(list_side_effect=RuntimeError("boom"))
        with patch("agent.tools._get_service", return_value=svc):
            from agent.tools import open_email
            result = open_email.invoke({"sender_email": "store@steampowered.com"})
        assert "try again" in result.lower()
        assert "RuntimeError" in result

    def test_no_emails_found(self):
        svc = self._service_with(list_result={"messages": []})
        with patch("agent.tools._get_service", return_value=svc):
            from agent.tools import open_email
            result = open_email.invoke({"sender_email": "store@steampowered.com"})
        assert "No emails found" in result

    def test_successful_open_returns_body(self):
        get_result = {
            "payload": {
                "mimeType": "text/plain",
                "body": {"data": _b64("Manor Lords is 20% off!")},
                "headers": [
                    {"name": "Subject", "value": "Manor Lords on sale"},
                    {"name": "From", "value": "store@steampowered.com"},
                ],
            }
        }
        svc = self._service_with(list_result={"messages": [{"id": "1"}]}, get_result=get_result)
        with patch("agent.tools._get_service", return_value=svc), \
             patch("builtins.input", return_value="y"):
            from agent.tools import open_email
            result = open_email.invoke({
                "sender_email": "store@steampowered.com",
                "subject_hint": "Manor Lords on sale",
            })
        assert "Manor Lords is 20% off!" in result
        assert "Subject: Manor Lords on sale" in result

    def test_user_declines_open(self):
        get_result = {
            "payload": {
                "mimeType": "text/plain",
                "body": {"data": _b64("secret")},
                "headers": [{"name": "Subject", "value": "Hi"}, {"name": "From", "value": "a@b.com"}],
            }
        }
        svc = self._service_with(list_result={"messages": [{"id": "1"}]}, get_result=get_result)
        with patch("agent.tools._get_service", return_value=svc), \
             patch("builtins.input", return_value="n"):
            from agent.tools import open_email
            result = open_email.invoke({"sender_email": "a@b.com"})
        assert result == "User declined to open the email."


# ---------------------------------------------------------------------------
# send_email — email validation
# ---------------------------------------------------------------------------

class TestSendEmailValidation:
    def _call(self, to):
        with patch("agent.tools._get_service", return_value=MagicMock()):
            from agent.tools import send_email
            return send_email.invoke({"to": to, "subject": "Test", "body": "Hi"})

    def test_valid_address_calls_gmail(self):
        mock_svc = MagicMock()
        mock_svc.users().messages().send().execute.return_value = {}
        with patch("agent.tools._get_service", return_value=mock_svc), \
             patch("builtins.input", return_value="y"):
            from agent.tools import send_email
            result = send_email.invoke({"to": "user@example.com", "subject": "Hi", "body": "Hello"})
        assert result == "Email sent successfully."

    def test_user_cancels_send(self):
        with patch("agent.tools._get_service", return_value=MagicMock()), \
             patch("builtins.input", return_value="n"):
            from agent.tools import send_email
            result = send_email.invoke({"to": "user@example.com", "subject": "Hi", "body": "Hello"})
        assert result == "Email cancelled by user."

    def test_invalid_address_rejected(self):
        result = self._call("not-an-email")
        assert "Invalid" in result

    def test_missing_at_symbol_rejected(self):
        result = self._call("userexample.com")
        assert "Invalid" in result

    def test_missing_domain_rejected(self):
        result = self._call("user@")
        assert "Invalid" in result


# ---------------------------------------------------------------------------
# sort_emails — sorting logic
# ---------------------------------------------------------------------------

class TestSortEmails:
    def _make_email(self, subject):
        return {"subject": subject, "sender": "a@b.com"}

    def test_urgent_keyword_in_subject_scores_higher(self):
        emails = [
            self._make_email("Hello"),
            self._make_email("URGENT: review needed"),
        ]
        with patch("agent.tools._fetch_email_headers", return_value=emails):
            from agent.tools import sort_emails
            result = sort_emails.invoke({})
        assert result[0]["subject"] == "URGENT: review needed"

    def test_multiple_keywords_rank_higher(self):
        emails = [
            self._make_email("Deadline and critical issue"),
            self._make_email("Urgent"),
        ]
        with patch("agent.tools._fetch_email_headers", return_value=emails):
            from agent.tools import sort_emails
            result = sort_emails.invoke({})
        assert result[0]["subject"] == "Deadline and critical issue"

    def test_no_keywords_priority_zero(self):
        emails = [self._make_email("Newsletter")]
        with patch("agent.tools._fetch_email_headers", return_value=emails):
            from agent.tools import sort_emails
            result = sort_emails.invoke({})
        assert result[0]["priority"] == 0

    def test_empty_inbox(self):
        with patch("agent.tools._fetch_email_headers", return_value=[]):
            from agent.tools import sort_emails
            result = sort_emails.invoke({})
        assert result == []


# ---------------------------------------------------------------------------
# unsubscribe_from_email — input validation and header parsing
# ---------------------------------------------------------------------------

class TestUnsubscribeFromEmail:
    def _call(self, sender, messages=None, headers=None, confirm="y"):
        mock_service = MagicMock()
        mock_service.users().messages().list().execute.return_value = {
            "messages": messages or []
        }
        if headers is not None:
            mock_service.users().messages().get().execute.return_value = {
                "payload": {"headers": headers}
            }
        with patch("agent.tools._get_service", return_value=mock_service), \
             patch("builtins.input", return_value=confirm):
            from agent.tools import unsubscribe_from_email
            return unsubscribe_from_email.invoke({"sender_email": sender})

    def test_invalid_email_rejected(self):
        result = self._call("not-valid")
        assert "Invalid" in result

    def test_no_emails_found(self):
        result = self._call("sender@example.com", messages=[])
        assert "No emails found" in result

    def test_no_unsubscribe_header(self):
        result = self._call(
            "sender@example.com",
            messages=[{"id": "123"}],
            headers=[{"name": "Subject", "value": "Hi"}],
        )
        assert "No unsubscribe option" in result

    def _send_mailto(self, header_value, confirm="y"):
        """Drive unsubscribe_from_email with a mailto List-Unsubscribe header and
        return (result, sent_message_as_bytes). sent is None when nothing sent."""
        mock_service = MagicMock()
        mock_service.users().messages().list().execute.return_value = {"messages": [{"id": "1"}]}
        mock_service.users().messages().get().execute.return_value = {
            "payload": {"headers": [{"name": "List-Unsubscribe", "value": header_value}]}
        }
        mock_service.users().messages().send().execute.return_value = {}
        with patch("agent.tools._get_service", return_value=mock_service), \
             patch("builtins.input", return_value=confirm):
            from agent.tools import unsubscribe_from_email
            result = unsubscribe_from_email.invoke({"sender_email": "sender@example.com"})
        send_calls = mock_service.users().messages().send.call_args_list
        sent_raw = None
        for call in send_calls:
            body = call.kwargs.get("body") or (call.args[1] if len(call.args) > 1 else None)
            if isinstance(body, dict) and "raw" in body:
                sent_raw = base64.urlsafe_b64decode(body["raw"]).decode()
        return result, sent_raw

    def test_mailto_unsubscribe_sends_email(self):
        mock_service = MagicMock()
        mock_service.users().messages().list().execute.return_value = {"messages": [{"id": "1"}]}
        mock_service.users().messages().get().execute.return_value = {
            "payload": {
                "headers": [
                    {"name": "List-Unsubscribe", "value": "<mailto:unsub@example.com?subject=Unsubscribe>"}
                ]
            }
        }
        mock_service.users().messages().send().execute.return_value = {}
        with patch("agent.tools._get_service", return_value=mock_service), \
             patch("builtins.input", return_value="y"):
            from agent.tools import unsubscribe_from_email
            result = unsubscribe_from_email.invoke({"sender_email": "sender@example.com"})
        assert "Unsubscribe email sent" in result

    def test_mailto_subject_is_percent_decoded(self):
        # RFC 6068 mailto: headers are percent-encoded. The sent subject must be
        # decoded, not the literal "Please%20Unsubscribe%20Me".
        result, sent = self._send_mailto(
            "<mailto:unsub@example.com?subject=Please%20Unsubscribe%20Me>"
        )
        assert "Unsubscribe email sent to unsub@example.com" in result
        assert sent is not None
        assert "subject: Please Unsubscribe Me" in sent
        assert "%20" not in sent

    def test_mailto_extra_params_do_not_leak_into_subject(self):
        # A ?subject=...&body=... URI must not fold the body param into the
        # subject line.
        result, sent = self._send_mailto(
            "<mailto:unsub@example.com?subject=Unsubscribe&body=remove%20me>"
        )
        assert "Unsubscribe email sent to unsub@example.com" in result
        assert sent is not None
        assert "subject: Unsubscribe" in sent
        assert "body=remove" not in sent
        assert "&body" not in sent
        assert "remove me" not in sent

    def test_mailto_without_subject_defaults_to_unsubscribe(self):
        result, sent = self._send_mailto("<mailto:unsub@example.com>")
        assert "Unsubscribe email sent to unsub@example.com" in result
        assert sent is not None
        assert "subject: Unsubscribe" in sent

    def test_mailto_percent_encoded_address_decoded_and_validated(self):
        # The local part may be percent-encoded; after decoding it should be a
        # valid address and accepted.
        result, sent = self._send_mailto(
            "<mailto:un%73ub@example.com?subject=Unsubscribe>"  # %73 == 's'
        )
        assert "Unsubscribe email sent to unsub@example.com" in result
        assert sent is not None

    def test_url_unsubscribe_returns_link(self):
        result = self._call(
            "sender@example.com",
            messages=[{"id": "1"}],
            headers=[
                {"name": "List-Unsubscribe", "value": "<https://example.com/unsub>"}
            ],
        )
        assert "https://example.com/unsub" in result

    def test_url_unsubscribe_cancelled(self):
        mock_service = MagicMock()
        mock_service.users().messages().list().execute.return_value = {"messages": [{"id": "1"}]}
        mock_service.users().messages().get().execute.return_value = {
            "payload": {
                "headers": [
                    {"name": "List-Unsubscribe", "value": "<https://example.com/unsub>"}
                ]
            }
        }
        with patch("agent.tools._get_service", return_value=mock_service), \
             patch("builtins.input", return_value="n"):
            from agent.tools import unsubscribe_from_email
            result = unsubscribe_from_email.invoke({"sender_email": "sender@example.com"})
        assert result == "Unsubscribe cancelled by user."
