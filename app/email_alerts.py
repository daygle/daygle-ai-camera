from __future__ import annotations

import contextlib
import logging
import smtplib
import ssl
from contextlib import contextmanager
from email.errors import MessageError
from email.header import Header
from email.message import Message
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from html import escape
from typing import Any
from collections.abc import Iterator

from app import alert_retry
from app.alert_formatting import build_alert_content


class EmailAlertError(Exception):
    pass


class EmailAlertUnavailable(EmailAlertError):
    """The SMTP server could not be reached; no recipient got the alert.

    Separate from ``EmailAlertError`` so the dispatcher can queue the rule's
    email for a later retry (app.alert_outbox). Every other failure -- a
    rejected login, a bad address, a certificate problem -- would only fail
    again, so those stay plain ``EmailAlertError``.
    """


logger = logging.getLogger('daygle.notifications')


def _encode_subject(subject: str) -> str:
    """RFC 2047-encode a Subject header only when it contains non-ASCII chars.

    Pure ASCII Subjects stay as raw ``str`` so:

    - Strict mail clients (Gmail, Outlook) display the subject verbatim
      instead of ``=?utf-8?q?...?=``.
    - Tests can assert exact strings (no decode round-trip needed).

    Non-ASCII Subjects (e.g. Cyrillic, accented Latin camera names) get
    RFC 2047-encoded so the bytes on the wire are safe ASCII and any MTA
    can transport them. ``Header(subject, 'utf-8').encode()`` returns a
    ``str`` of ASCII bytes, so both branches return ``str``.
    """
    # Camera / rule / zone names flow into the Subject. A CR or LF in one is a
    # header-injection attempt that current Pythons refuse to serialise --
    # which would make every alert for that name fail to send -- so fold all
    # line breaks to spaces first.
    subject = ' '.join(str(subject).splitlines())
    if any(ord(c) > 127 for c in subject):
        return Header(subject, 'utf-8').encode()
    return subject


def _is_header_safe_address(value: str) -> bool:
    """True when *value* cannot split or inject a mail header.

    A recipient reaches the ``To:`` header straight from a rule's literal
    entry or from a user account's email, and neither path rejects a control
    character (``normalize_recipient_entry`` only requires an ``@``). The
    ``email`` package refuses to serialise such a value and raises
    ``HeaderParseError``, which is not an ``EmailAlertError`` and so used to
    escape the per-recipient handling and abort the whole batch. Folding is
    not an option here because an address is not free text, so CR, LF and NUL
    (the only characters that can end a header line) are rejected.
    """
    return bool(value) and not any(character in value for character in '\r\n\x00')


def _stamp_originator_headers(message: Message, from_address: str) -> None:
    """Add the RFC 5322 originator headers ``smtplib.send_message`` omits.

    ``send_message`` never adds a ``Date`` header, yet RFC 5322 §3.6 makes
    the origination date a MUST -- a message without one is non-conformant
    and is a well-known spam-filter signal (Gmail / Outlook down-rank it).
    ``Message-ID`` is a SHOULD and additionally helps deliverability,
    threading, and receiver-side de-duplication.

    The ``Message-ID`` domain is derived from the sender address so it
    aligns with the ``From:`` domain (better for DKIM/SPF alignment and
    it avoids leaking the local host FQDN); it falls back to
    ``make_msgid``'s default only when the sender has no usable domain.
    Both headers are added only when absent so callers that set their own
    are never overwritten.
    """
    if 'Date' not in message:
        message['Date'] = formatdate(localtime=True)
    if 'Message-ID' not in message:
        domain = from_address.rsplit('@', 1)[-1].strip() if '@' in from_address else ''
        message['Message-ID'] = make_msgid(domain=domain or None)


class EmailAlertService:
    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings

    def configured(self) -> bool:
        return bool(self.settings.get("enabled") and self.settings.get("host") and self.settings.get("from_address"))

    def send_alert(
        self,
        alert: dict[str, Any],
        *,
        event_id: int,
        recipients: list[str],
        camera_name: str | None = None,
        snapshot_bytes: bytes | None = None,
        triggered_labels: list[str] | None = None,
        detected_at: str | None = None,
    ) -> None:
        recipients = [recipient.strip() for recipient in recipients if recipient and recipient.strip()]
        if not recipients or not self.configured():
            return
        # Drop (and report) any address that would make the ``To:`` header
        # unserialisable, so one bad recipient cannot abort the whole batch.
        invalid_recipients = [recipient for recipient in recipients if not _is_header_safe_address(recipient)]
        if invalid_recipients:
            logger.warning(
                'Skipping %d email recipient(s) with an invalid address for event %s',
                len(invalid_recipients), event_id,
            )
            recipients = [recipient for recipient in recipients if _is_header_safe_address(recipient)]
            if not recipients:
                raise EmailAlertError(
                    'No sendable recipient address: an address contains a line break or NUL character.'
                )

        # Build the shared title + body so the email and the push notification
        # stay byte-identical in layout (see app.alert_formatting).
        content = build_alert_content(
            alert,
            event_id=event_id,
            camera_name=camera_name,
            triggered_labels=triggered_labels,
            detected_at=detected_at,
            motion_state=alert.get('motion_state'),
        )
        subject = content.subject
        headline = content.headline
        subject_label = content.subject_label
        camera_display = content.camera_display
        zone_name = content.zone_name
        detection_type = content.detection_type
        motion_state_display = content.motion_state_display
        rule_display = content.rule_display
        detected_at_display = content.detected_at_display
        all_triggers_line = content.all_triggers_line
        alert_message = content.alert_message
        plain_text = content.plain_text

        cid = f"snapshot_{event_id}"
        img_tag = (
            f'<img src="cid:{cid}" style="max-width:100%;border-radius:8px;margin-top:16px;display:block" alt="Detection snapshot" />'
            if snapshot_bytes else ''
        )
        all_triggers_row = (
            f'<tr><td style="padding:4px 0;color:#888">All triggers</td><td style="padding:4px 0">{escape(subject_label)}</td></tr>'
            if all_triggers_line else ''
        )
        detected_at_row = (
            f'<tr><td style="padding:4px 0;color:#888">Detected</td><td style="padding:4px 0">{escape(detected_at_display)}</td></tr>'
            if detected_at_display else ''
        )
        zone_row = (
            f'<tr><td style="padding:4px 0;color:#888">Zone</td><td style="padding:4px 0">{escape(zone_name)}</td></tr>'
            if zone_name else ''
        )
        confidence_row = (
            f'<tr><td style="padding:4px 0;color:#888">Confidence</td><td style="padding:4px 0">{content.confidence:.2%}</td></tr>'
            if content.confidence is not None else ''
        )
        state_row = (
            f'<tr><td style="padding:4px 0;color:#888">State</td><td style="padding:4px 0">{escape(motion_state_display)}</td></tr>'
            if motion_state_display else ''
        )
        html_content = (
            '<!DOCTYPE html><html><body style="font-family:sans-serif;color:#333;max-width:600px;margin:0 auto;padding:16px">'
            f'<h2 style="margin-top:0">{escape(headline)}</h2>'
            f'<p>{escape(alert_message)}</p>'
            '<table style="border-collapse:collapse;width:100%;margin:12px 0">'
            f'<tr><td style="padding:4px 0;color:#888;width:120px">Camera</td><td style="padding:4px 0">{escape(camera_display)}</td></tr>'
            f'{zone_row}'
            f'<tr><td style="padding:4px 0;color:#888">Detection Type</td><td style="padding:4px 0">{escape(detection_type)}</td></tr>'
            f'{state_row}'
            f'<tr><td style="padding:4px 0;color:#888">Rule</td><td style="padding:4px 0">{escape(rule_display)}</td></tr>'
            f'{detected_at_row}'
            f'{all_triggers_row}'
            f'{confidence_row}'
            f'<tr><td style="padding:4px 0;color:#888">Event ID</td><td style="padding:4px 0">{event_id}</td></tr>'
            f'</table>{img_tag}'
            '</body></html>'
        )

        # Send one envelope per recipient so each subscriber only sees their
        # own address in the To: header. Loop inline (rather than reuse a
        # shared Message) so every multipart structure gets its own boundary
        # and the wires never carry a multi-address To.
        #
        # The whole broadcast reuses ONE SMTP session via
        # ``_create_smtp_session`` so a 10-recipient fan-out performs one
        # TLS handshake + one LOGIN instead of ten. The per-recipient loop
        # routes through ``self._deliver(message, smtp=smtp)`` so existing
        # tests that monkeypatch ``EmailAlertService._deliver`` to capture
        # outbound messages still see each envelope (the lambda ignores the
        # extra ``smtp=...`` kwarg). A single failing recipient does NOT
        # abort the remaining batch -- smtplib can drop the underlying
        # socket mid-loop, so we log each per-recipient failure.
        snapshot_image: MIMEImage | None = None
        if snapshot_bytes:
            snapshot_image = MIMEImage(snapshot_bytes, 'jpeg')
            snapshot_image.add_header('Content-ID', f'<{cid}>')
            snapshot_image.add_header('Content-Disposition', 'inline', filename=f'alert_{event_id}.jpg')
        session_send_errors: list[str] = []
        try:
            with self._create_smtp_session() as smtp:
                # ``active_smtp`` is the canonical reference for the
                # per-recipient loop. If ``_send_via`` reconnects mid-batch
                # on ``SMTPServerDisconnected`` it returns the FRESH
                # handle; we swap it in here so subsequent recipients ride
                # that fresh session instead of triggering one reconnect
                # each. The outer ``with`` block's __exit__ only knows
                # about the ORIGINAL handle (the one captured at session-
                # open via ``_create_smtp_session``'s ``finally``). We
                # therefore close ``active_smtp`` explicitly in the
                # ``finally`` so the active socket -- the ORIGINAL handle
                # when no reconnect happened, or the FRESH handle after
                # a mid-batch reconnect -- is closed deterministically
                # instead of leaking until GC eventually reclaims the
                # suspended ``_create_smtp_session`` generator and
                # surfaces ``GeneratorExit`` into its ``finally`` block.
                # ``or active_smtp`` keeps the active reference when the
                # test fake returns ``None`` (back-compat: previous
                # callers assigned into ``smtp`` and relied on
                # monkeypatched ``_deliver`` returning ``None``).
                active_smtp: smtplib.SMTP = smtp
                try:
                    for recipient in recipients:
                        if snapshot_bytes and snapshot_image is not None:
                            related: Message = MIMEMultipart('related')
                            related.attach(MIMEText(html_content, 'html', 'utf-8'))
                            related.attach(snapshot_image)
                            message: Message = MIMEMultipart('alternative')
                            message.attach(MIMEText(plain_text, 'plain', 'utf-8'))
                            message.attach(related)
                        else:
                            message = MIMEMultipart('alternative')
                            message.attach(MIMEText(plain_text, 'plain', 'utf-8'))
                            message.attach(MIMEText(html_content, 'html', 'utf-8'))

                        # RFC 2047-encode non-ASCII Subjects (camera names like
                        # "Héllo" / "Ворота"). Pure ASCII Subjects stay as raw
                        # text so strict mail clients display them verbatim and
                        # tests can assert exact strings without decoding.
                        message['Subject'] = _encode_subject(subject)
                        message['From'] = str(self.settings.get('from_address'))
                        message['To'] = recipient
                        _stamp_originator_headers(message, str(self.settings.get('from_address') or ''))
                        try:
                            # ``_deliver`` returns the smtp it ended up using;
                            # swap ``active_smtp`` to the returned handle so
                            # after a mid-batch ``SMTPServerDisconnected`` the
                            # ``_send_via`` reconnect handle is the active one
                            # for subsequent recipients. ``or active_smtp``
                            # preserves the active reference when the test
                            # fake returns ``None`` (back-compat).
                            active_smtp = self._deliver(message, smtp=active_smtp) or active_smtp
                        except EmailAlertError as exc:
                            session_send_errors.append(f'{recipient}: {exc}')
                finally:
                    # Deterministic close of the LAST-recipient's SMTP
                    # session. Wrapped in its own try/except so close
                    # errors (already-closed socket, garbage fakes
                    # returned by test mocks) never block the outer
                    # ``with`` __exit__ from running. Same disconnect
                    # graceful-teardown pattern as ``_send_via``'s
                    # reconnect path. Idempotent w.r.t. the outer
                    # ``with``-block's __exit__ (which also calls
                    # ``smtp.quit()`` via ``_create_smtp_session``'s
                    # ``finally``) -- double-quit() on the same handle
                    # is harmless in smtplib.
                    # SMTP cleanup is best-effort after delivery completes.
                    with contextlib.suppress(Exception):
                        active_smtp.quit()
        except EmailAlertError:
            # Session-level failure (connect / TLS / login / quit) -- propagate
            # so the outer ``deliver_email_alerts`` exception handler logs it.
            raise
        if session_send_errors:
            # Best-effort partial delivery: surface per-recipient failures so
            # operators see which addresses bounced in this batch.
            raise EmailAlertError('; '.join(session_send_errors))

    def send_test(self, recipient: str) -> None:
        recipient = recipient.strip()
        if not recipient:
            raise EmailAlertError("Test recipient is required.")
        if not _is_header_safe_address(recipient):
            raise EmailAlertError('Test recipient must not contain a line break or NUL character.')
        if not self.configured():
            raise EmailAlertError("Email alerts are not configured.")

        message: Message = MIMEText(
            "\n".join([
                "This is a test email from Daygle AI Camera.",
                "",
                "If you received this, your alert email settings can send mail.",
            ]),
            'plain',
            'utf-8',
        )
        message['Subject'] = _encode_subject("Daygle AI Camera test email")
        message['From'] = str(self.settings.get('from_address'))
        message['To'] = recipient
        _stamp_originator_headers(message, str(self.settings.get('from_address') or ''))
        self._deliver(message)

    def _deliver(
        self,
        message: Message,
        *,
        smtp: smtplib.SMTP | None = None,
    ) -> smtplib.SMTP | None:
        """Send a single message via SMTP; return the smtp session used.

        When ``smtp`` is provided (e.g. by ``send_alert``'s per-recipient
        loop), the message goes out over the existing session -- this is
        how multi-recipient broadcasts reuse ONE handshake + LOGIN. If
        a mid-batch ``SMTPServerDisconnected`` happens, ``_send_via``
        reconnects and returns the fresh handle so the caller can keep
        batching on it (one reconnect per batch instead of one per
        recipient). The caller should swap its smtp reference to the
        returned value: ``smtp = self._deliver(message, smtp=smtp)``.

        When ``smtp`` is omitted, a fresh one-shot session is opened
        via ``_create_smtp_session`` and ``None`` is returned (used by
        ``send_test`` and other single-envelope callers).

        Kept as an instance method so tests can monkeypatch
        ``EmailAlertService._deliver`` to capture outbound messages
        without an SMTP network setup. The common test signature is
        ``(self, message)``; if the call site adds ``smtp=...`` as a
        kwarg, Python's lazy arg-style acceptance means the test lambda
        continues to capture every message. Test fakes ignore the
        return value (default ``None``), so the ``or smtp`` fallback
        in the call site keeps the live smtp reference intact.
        """
        if smtp is None:
            with self._create_smtp_session() as session:
                used = self._send_via(session, message)
            if used is not session:
                self._discard(used)
            return None
        return self._send_via(smtp, message)

    @staticmethod
    def _discard(smtp: smtplib.SMTP | None) -> None:
        """Close a half-opened session after a failed setup, best effort."""
        if smtp is None:
            return
        with contextlib.suppress(Exception):
            smtp.quit()

    @staticmethod
    def _retry_setup(attempt: int, attempts: int, exc: BaseException, host: str, port: int) -> None:
        """Sleep the backoff for a transient setup failure, or raise on the last try."""
        if attempt >= attempts:
            logger.warning(
                'SMTP session setup failed after %d attempt(s): host=%s port=%s exc=%s: %s',
                attempts, host, port, type(exc).__name__, exc,
            )
            raise EmailAlertUnavailable(str(exc)) from exc
        delay = alert_retry.retry_backoff_seconds(attempt)
        logger.warning(
            'SMTP server unreachable (attempt %d/%d): host=%s port=%s exc=%s: %s; '
            'retrying in %.1fs',
            attempt, attempts, host, port, type(exc).__name__, exc, delay,
        )
        alert_retry.sleep_before_retry(attempt)

    def _connect(self, host: str, port: int, tls_context: ssl.SSLContext) -> smtplib.SMTP:
        """Open, optionally STARTTLS, and log in to the SMTP host.

        A *transient* failure -- the server unreachable (DNS, refused
        connection, connect timeout, dropped greeting) -- is retried with
        exponential backoff by ``app.alert_retry``. Only the setup is
        repeated: no message has been handed to the server yet, so a retry
        cannot send an alert twice. A rejected login, a certificate problem or
        any other failure is raised at once, because waiting cannot fix it.
        """
        username = str(self.settings.get("username") or "")
        password = str(self.settings.get("password") or "")
        attempts = max(1, int(alert_retry.ALERT_DELIVERY_ATTEMPTS))
        for attempt in range(1, attempts + 1):
            smtp: smtplib.SMTP | None = None
            try:
                if self.settings.get("use_ssl"):
                    smtp = smtplib.SMTP_SSL(host, port, timeout=10, context=tls_context)
                else:
                    smtp = smtplib.SMTP(host, port, timeout=10)
                    if self.settings.get("use_tls", True):
                        smtp.starttls(context=tls_context)
                if username:
                    smtp.login(username, password)
                return smtp
            except ssl.SSLCertVerificationError as exc:
                # Name the likely cause: an operator with a self-signed relay
                # or an uninstalled CA otherwise only sees a bare handshake
                # error.
                self._discard(smtp)
                logger.warning(
                    'SMTP TLS certificate verification failed: host=%s %s', host, exc,
                )
                raise EmailAlertError(
                    f'TLS certificate verification failed for {host}: {exc}. Install the mail '
                    'server certificate (or its CA), or turn off "Verify TLS Certificate" in '
                    'Settings > Email Delivery for a self-signed relay.'
                ) from exc
            except ssl.SSLError as exc:
                # TLS negotiation failure: not transient, a retry repeats it.
                self._discard(smtp)
                logger.warning(
                    'SMTP session setup failed: host=%s port=%s exc=%s: %s',
                    host, port, type(exc).__name__, exc,
                )
                raise EmailAlertError(str(exc)) from exc
            except smtplib.SMTPException as exc:
                # ``SMTPException`` is an ``OSError`` subclass, so it must be
                # handled before the socket-error branch: a rejected login or
                # a bad greeting is not fixed by waiting. Only a server that
                # dropped the connection during setup gets another try.
                self._discard(smtp)
                if not isinstance(exc, smtplib.SMTPServerDisconnected):
                    logger.warning(
                        'SMTP session setup failed: host=%s port=%s exc=%s: %s',
                        host, port, type(exc).__name__, exc,
                    )
                    raise EmailAlertError(str(exc)) from exc
                self._retry_setup(attempt, attempts, exc, host, port)
            except OSError as exc:
                # Socket-level failure: DNS, refused connection, timeout.
                self._discard(smtp)
                self._retry_setup(attempt, attempts, exc, host, port)
            except Exception as exc:  # pragma: no cover - depends on external mail servers
                self._discard(smtp)
                logger.warning(
                    'SMTP session setup failed: host=%s port=%s exc=%s: %s',
                    host, port, type(exc).__name__, exc,
                )
                raise EmailAlertError(str(exc)) from exc
        raise EmailAlertError(f'SMTP connection to {host}:{port} failed.')

    @contextmanager
    def _create_smtp_session(self) -> Iterator[smtplib.SMTP]:
        """Open an authenticated SMTP session, quitting cleanly on exit.

        Yields a session suitable for one or more ``_send_via`` calls.
        Connection setup is retried by ``_connect`` when the server is
        temporarily unreachable; every other failure is wrapped in
        ``EmailAlertError`` so callers catch a uniform exception type.
        """
        host = str(self.settings.get("host"))
        port = int(self.settings.get("port") or (465 if self.settings.get("use_ssl") else 587))
        # Verify the server's certificate and hostname unless the operator
        # turned it off for a relay with a self-signed certificate. Passing no
        # context lets smtplib fall back to its own context, which has
        # ``check_hostname=False`` and ``CERT_NONE``: the SMTP password and
        # every alert would then travel over an unauthenticated TLS channel.
        tls_context = ssl.create_default_context()
        if not self.settings.get("verify_tls", True):
            # Documented opt-out for a self-signed relay: order matters, a
            # check_hostname left on would raise when CERT_NONE is set.
            tls_context.check_hostname = False
            tls_context.verify_mode = ssl.CERT_NONE

        smtp = self._connect(host, port, tls_context)
        try:
            yield smtp
        finally:
            try:
                smtp.quit()
            except Exception as exc:  # noqa: BLE001 - closing a finished SMTP session is best-effort
                logger.debug(
                    'SMTP session close failed (resource already gone?): %s: %s',
                    type(exc).__name__, exc,
                )

    def _send_via(self, smtp: smtplib.SMTP, message: Message) -> smtplib.SMTP:
        """Send a single message over an open SMTP session.

        Returns the smtp session used (the input ``smtp`` on a clean
        send, a fresh session on a successful mid-batch reconnect). The
        caller should swap its own smtp reference to the returned value
        so a single mid-batch disconnect costs exactly ONE reconnect
        instead of one per subsequent recipient.

        Errors raised here are wrapped as ``EmailAlertError`` so the
        per-recipient ``except EmailAlertError`` capture in
        ``send_alert`` / ``_deliver_camera_offline_notification``
        records the bounce and continues with the next recipient
        instead of aborting the entire batch on the first failure.

        Mid-batch socket drops (``smtplib.SMTPServerDisconnected`` --
        typically a server-side close after an SMTP error response, an
        idle timeout, or transient network instability) are recovered
        automatically: best-effort quit the dead socket, open a fresh
        session via ``_create_smtp_session``, retry the send once, then
        return the new handle. If the retry ALSO disconnects, the
        retry-time ``SMTPServerDisconnected`` is wrapped as
        ``EmailAlertError(f'SMTP disconnect during retry: {...}')``
        for per-recipient capture; the surviving SMTP session stays
        usable for subsequent recipients.

        Other ``smtplib`` failures (e.g. ``SMTPRecipientsRefused``
        that does NOT tear down the socket) are wrapped as
        ``EmailAlertError(f'SMTP error: {...}')`` so the per-recipient
        catch site in ``send_alert`` /
        ``_deliver_camera_offline_notification`` records this single
        recipient's bounce and continues to the next. The surviving
        SMTP session is returned to the caller so subsequent
        recipients reuse the same connection -- this is what closes
        the Tier-1 batch-abort gap.
        """
        try:
            smtp.send_message(message)
            return smtp
        except smtplib.SMTPServerDisconnected as disconnect_exc:
            # Best-effort quit the dead socket so we don't leak the
            # file descriptor while we open a fresh session below.
            try:
                smtp.quit()
            except Exception as quit_exc:  # noqa: BLE001 - closing a dead SMTP socket is best-effort
                logger.debug(
                    'SMTP dead-socket close failed: %s: %s',
                    type(quit_exc).__name__, quit_exc,
                )
            logger.warning(
                'SMTP mid-batch disconnect, opening fresh session: %s',
                disconnect_exc,
            )
        except (smtplib.SMTPException, OSError, MessageError) as exc:
            # A refused recipient (``SMTPRecipientsRefused``) or a rejected
            # message leaves the session usable: record this recipient's
            # bounce and let the batch carry on. Unwrapped, it escaped the
            # per-recipient loop and aborted delivery to everyone after it.
            # ``MessageError`` covers a header value the ``email`` package
            # refuses to serialise (see ``_is_header_safe_address``).
            raise EmailAlertError(f'SMTP error: {exc}') from exc
        # Use explicit __enter__/__exit__ rather than ``with`` so we can
        # return the fresh session alive after a successful retry. This
        # keeps the reconnect cost at exactly one handshake+login per
        # batch instead of one per recipient.
        #
        # IMPORTANT: ``cm`` must be kept alive for as long as ``new_smtp``
        # is in use. In CPython, reference counting would otherwise close
        # ``cm`` the moment ``_send_via`` returns (``cm`` is a local
        # variable, so its refcount drops to 0 during frame teardown),
        # firing the generator's ``finally: smtp.quit()`` on ``new_smtp``
        # before the caller can reuse it. Attaching ``cm`` as an attribute
        # of ``new_smtp`` ties their lifetimes together: ``cm`` stays alive
        # until the caller drops its reference to ``new_smtp``.
        cm = self._create_smtp_session()
        new_smtp = cm.__enter__()
        try:
            new_smtp.send_message(message)
            new_smtp._daygle_smtp_cm = cm  # keep cm (and its generator) alive
            return new_smtp
        except smtplib.SMTPServerDisconnected as disconnect_exc:
            # Retry ALSO disconnected -- quit the fresh socket and
            # wrap the RETRY-time ``SMTPServerDisconnected`` as
            # ``EmailAlertError`` so the per-recipient loop's
            # ``except EmailAlertError`` capture in ``send_alert`` /
            # ``_deliver_camera_offline_notification`` records this
            # single recipient's bounce and continues to the next.
            # Raw ``smtplib`` types are NOT subclasses of
            # ``EmailAlertError`` so without this wrap the loop would
            # abort on the first failed recipient and skip the rest of
            # the batch. The session-level ``except EmailAlertError:
            # raise`` outer wrapper in ``send_alert`` is unaffected --
            # it sees the converted error and propagates unchanged.
            # The pre-retry ``primary_exc`` is no longer bound here
            # because retry-time information is fresher and more
            # diagnostic for the per-recipient error capture.
            cm.__exit__(None, None, None)
            raise EmailAlertError(f'SMTP disconnect during retry: {disconnect_exc}') from disconnect_exc
        except (smtplib.SMTPException, OSError, MessageError) as exc:
            # Other network-layer failure on the new session --
            # ``SMTPRecipientsRefused`` (recipient blocked but the
            # underlying connection stays alive and reusable for the
            # next recipient) and other ``SMTPException`` subclasses
            # land here. Clean teardown so we don't leak the
            # connection, then wrap as ``EmailAlertError`` so the
            # per-recipient loop's capture records this single
            # recipient's bounce and continues. Narrow catch (NOT
            # plain ``Exception``) so programmer-error exceptions like
            # ``AttributeError`` or ``TypeError`` still surface raw
            # instead of being masked as SMTP drops.
            cm.__exit__(None, None, None)
            raise EmailAlertError(f'SMTP error: {exc}') from exc
