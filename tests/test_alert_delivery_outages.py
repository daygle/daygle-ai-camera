"""Alerts survive outages, refusals, restarts and queues, and arrive once.

Runs the real senders against small SMTP and ntfy servers on localhost that
misbehave on request.
"""

from __future__ import annotations

import socketserver
import threading
import time
from datetime import UTC, datetime
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

ALERT = {'rule_name': 'R', 'label': 'person', 'confidence': 0.9, 'message': 'person'}
USERS = [
    {'id': 1, 'is_active': 1, 'ntfy_topic': 'alice', 'email': 'alice@x.test'},
    {'id': 2, 'is_active': 1, 'ntfy_topic': 'bob', 'email': 'bob@x.test'},
]
BOTH = ['user:1', 'user:2']


class _Smtp(socketserver.StreamRequestHandler):
    """Refuses an address with the reply ``server.replies`` holds for it."""

    def handle(self):
        def say(text):
            self.wfile.write(text.encode() + b'\r\n')

        self.server.connections += 1
        say('220 hi')
        recipient = ''
        while line := self.rfile.readline().decode().strip():
            if line.upper().startswith('RCPT'):
                recipient = line.split('<')[1].split('>')[0]
                say(self.server.replies.get(recipient, '250 ok'))
            elif line.upper() == 'DATA':
                say('354 go')
                body = b''
                while (part := self.rfile.readline()) != b'.\r\n':
                    body += part
                self.server.mails.append((recipient, message_from_bytes(body)))
                say('250 ok')
            elif line.upper() == 'QUIT':
                say('221 bye')
                return
            else:
                say('250 ok')


class _Ntfy(BaseHTTPRequestHandler):
    """Answers a topic with the status ``server.replies`` holds for it."""

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode()
        topic = self.path[1:]
        reply = self.server.replies.get(topic, 200)
        if reply == 'garbage':
            self.wfile.write(b'this is not http\r\n\r\n')
            return
        if reply == 200:
            self.server.pushes.append((topic, body))
        self.send_response(reply)
        self.send_header('Content-Length', '0')
        self.end_headers()


class _SmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@pytest.fixture
def world(tmp_path, monkeypatch):
    # Imported here: other tests reload the app modules.
    from app import alert_dispatch, alert_outbox, alert_retry, postprocess_pool, state
    from app.database import EventDatabase

    database = EventDatabase(str(tmp_path / 'alerts.sqlite3'))
    monkeypatch.setattr(state, 'database', database)
    monkeypatch.setattr(state, 'auth', SimpleNamespace(list_users=lambda: USERS))
    monkeypatch.setattr(alert_retry, 'sleep_before_retry', lambda _attempt: None)
    smtp, ntfy = _SmtpServer(('127.0.0.1', 0), _Smtp), ThreadingHTTPServer(('127.0.0.1', 0), _Ntfy)
    smtp.replies, smtp.mails, smtp.connections = {}, [], 0
    ntfy.replies, ntfy.pushes = {}, []
    for server in (smtp, ntfy):
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()

    def reachable(*, mail: bool, push: bool) -> None:
        # Nothing listens on port 1.
        database.set_setting('alert_email', {
            'enabled': True, 'host': '127.0.0.1', 'port': smtp.server_address[1] if mail else 1,
            'use_tls': False, 'from_address': 'camera@x.test',
        }, 'now')
        port = ntfy.server_port if push else 1
        database.set_setting('alert_push', {
            'enabled': True, 'server_url': f'http://127.0.0.1:{port}', 'topic': 'shared',
        }, 'now')

    def event() -> int:
        return database.add_event_with_alerts(
            created_at=datetime.now(UTC).isoformat(), source='rtsp', snapshot_path=None, detections=[],
            alerts=[], alert_triggered=True, metadata={'camera_id': 'cam', 'camera_name': 'Driveway'},
        )

    def rule(**overrides) -> dict:
        return {
            'name': 'R', 'enabled': True, 'push_enabled': True, 'email_enabled': True,
            'email_recipients': BOTH, 'push_recipients': BOTH, **overrides,
        }

    def retry(minutes: float = 0) -> None:
        alert_outbox.retry_due(now=time.time() + minutes * 60 + 1)

    # An earlier test may have left a delivery it never finished under way.
    alert_outbox._in_flight.clear()
    reachable(mail=True, push=True)
    yield SimpleNamespace(
        database=database, dispatch=alert_dispatch, outbox=alert_outbox, pools=postprocess_pool,
        smtp=smtp, ntfy=ntfy, reachable=reachable, event=event, rule=rule, retry=retry,
        deliver=lambda rule: alert_dispatch.deliver_alert_notifications([ALERT], event(), [rule]),
        pushed=lambda: [topic for topic, _body in ntfy.pushes],
        mailed=lambda: [recipient for recipient, _body in smtp.mails],
    )
    postprocess_pool.shutdown_pools(timeout=2)
    alert_outbox._in_flight.clear()
    for server in (smtp, ntfy):
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize('status', [429, 503])
def test_a_push_one_phone_missed_is_sent_to_that_phone_only(world, status):
    world.ntfy.replies = {'alice': status}
    world.deliver(world.rule(email_enabled=False))
    assert world.pushed() == ['bob']

    world.ntfy.replies = {}
    world.retry()
    assert world.pushed() == ['bob', 'alice']
    assert world.outbox.pending_count() == 0


def test_a_push_answered_with_garbage_is_retried(world):
    world.ntfy.replies = {'alice': 'garbage'}
    world.deliver(world.rule(email_enabled=False, push_recipients=['user:1']))
    world.ntfy.replies = {}
    world.retry()
    assert world.pushed() == ['alice']


def test_an_email_the_server_put_off_is_retried(world):
    world.smtp.replies = {'bob@x.test': '451 greylisted, try again later'}
    world.deliver(world.rule(push_enabled=False))
    assert world.mailed() == ['alice@x.test']

    world.smtp.replies = {}
    world.retry()
    assert world.mailed() == ['alice@x.test', 'bob@x.test']
    assert world.outbox.pending_count() == 0


def test_an_address_refused_for_good_is_not_retried(world):
    world.smtp.replies = {'bob@x.test': '550 no such user'}
    world.deliver(world.rule(push_enabled=False))
    assert world.mailed() == ['alice@x.test']
    assert world.outbox.pending_count() == 0


def test_a_retry_with_one_refused_address_sends_the_others_one_copy(world):
    world.reachable(mail=False, push=True)
    world.deliver(world.rule(push_enabled=False))
    assert world.outbox.pending_count() == 1

    world.reachable(mail=True, push=True)
    world.smtp.replies = {'bob@x.test': '550 no such user'}
    for minutes in (0, 60, 120):
        world.retry(minutes)
    assert world.mailed() == ['alice@x.test']
    assert world.outbox.pending_count() == 0


def test_a_dead_mail_server_delays_neither_pushes_nor_later_alerts(world, monkeypatch):
    from app.email_alerts import EmailAlertService

    world.reachable(mail=False, push=True)
    pushed_before_email, connect = [], EmailAlertService._connect
    monkeypatch.setattr(EmailAlertService, '_connect', lambda *args: (
        pushed_before_email.append(len(world.pushed())), connect(*args))[1])
    for _ in range(3):
        world.deliver(world.rule())

    # Push first, and only the first alert waits for the mail server.
    assert pushed_before_email == [2]
    assert len(world.pushed()) == 6
    world.retry()  # still down: one row finds out for all three
    assert len(pushed_before_email) == 2

    world.reachable(mail=True, push=True)
    world.retry(10)
    assert len(world.mailed()) == 6
    assert world.outbox.pending_count() == 0


def test_alerts_waiting_when_daygle_stops_are_sent_after_the_restart(world, monkeypatch):
    from app import ai_verification

    settings = dict(ai_verification.DEFAULT_AI_VERIFICATION_SETTINGS)
    monkeypatch.setattr(ai_verification, 'effective_ai_verification_settings', lambda: settings)
    stopped_pool = SimpleNamespace(submit=lambda *_args, **_kwargs: True)  # takes the job, never runs it
    with monkeypatch.context() as before:
        before.setattr(world.pools, 'verification_pool', lambda: stopped_pool)
        before.setattr(world.pools, 'notification_pool', lambda: stopped_pool)
        ai_verification.submit_alert_notification_with_verification(
            [{**ALERT, 'ai_verify': True, 'ai_verify_skip_above': 1.0}], world.event(),
            [world.rule(email_enabled=False, push_recipients=['user:1'])], camera_id='cam',
        )
        world.dispatch.submit_alert_notification(
            world.dispatch.deliver_alert_notifications, [ALERT], world.event(),
            [world.rule(email_enabled=False, push_recipients=['user:2'])],
        )
    # Alerts being worked on are not "undelivered", and a retry pass leaves them.
    assert world.outbox.pending_count() == 0 and world.outbox.public_entries() == []
    world.retry()
    assert world.pushed() == []

    checked = []
    monkeypatch.setattr(ai_verification, 'verify_and_describe_event', lambda event, labels, *_a, **_k: (
        checked.append(labels), ({'status': 'confirmed', 'labels': {'person': {'present': True}}}, None))[1])
    world.outbox._in_flight.clear()  # a new process
    assert world.outbox.recover_held() == 2
    world.retry()
    world.pools.verification_pool().wait_until_idle(5)
    world.dispatch.wait_for_pending_alert_notifications(5)
    assert sorted(world.pushed()) == ['alice', 'bob']
    assert checked == [['person']]  # still checked by the AI first
    assert world.database.pending_alert_delivery_ids() == []


def test_a_finished_notification_leaves_nothing_behind(world):
    for submit, rules in (
        (world.dispatch.submit_alert_notification, [world.rule()]),
        (world.dispatch.submit_sound_alert_notification, world.rule()),
    ):
        deliver = (
            world.dispatch.deliver_alert_notifications if isinstance(rules, list)
            else world.dispatch.deliver_sound_alert_notifications
        )
        assert submit(deliver, [ALERT], world.event(), rules) is True
    world.dispatch.wait_for_pending_alert_notifications(5)
    assert len(world.pushed()) == len(world.mailed()) == 4
    assert world.database.pending_alert_delivery_ids() == []
    assert world.outbox._in_flight == set()


@pytest.mark.parametrize('kind', ['alert', 'sound'])
def test_an_alert_the_full_queue_refused_is_sent_later(world, monkeypatch, kind):
    rule = world.rule(email_enabled=False)
    with monkeypatch.context() as full:
        full.setattr(world.pools, 'notification_pool', lambda: SimpleNamespace(submit=lambda *_a, **_k: False))
        if kind == 'alert':
            accepted = world.dispatch.submit_alert_notification(None, [ALERT], world.event(), [rule])
        else:
            accepted = world.dispatch.submit_sound_alert_notification(None, [ALERT], world.event(), rule)
    assert accepted is True
    world.retry()
    assert world.pushed() == ['alice', 'bob']
    assert world.database.pending_alert_delivery_ids() == []


def test_the_notify_window_is_judged_when_the_alert_was_raised(world, monkeypatch):
    clock = ['21:59']
    monkeypatch.setattr(world.dispatch, '_now_hm_in_admin_tz', lambda: clock[0])
    rule = world.rule(notify_start='07:00', notify_end='22:00')

    def slow_delivery(*args):
        clock[0] = '22:01'
        world.dispatch.deliver_alert_notifications(*args)

    world.dispatch.submit_alert_notification(slow_delivery, [ALERT], world.event(), [rule])
    world.dispatch.wait_for_pending_alert_notifications(5)
    assert len(world.pushed()) == len(world.mailed()) == 2

    # Raised after the window, it stays quiet.
    world.dispatch.submit_alert_notification(slow_delivery, [ALERT], world.event(), [rule])
    world.dispatch.wait_for_pending_alert_notifications(5)
    assert len(world.pushed()) == len(world.mailed()) == 2


def test_a_camera_offline_notice_waits_for_the_connection(world):
    """What takes the camera down is often the network the notice needs."""
    from app import camera_health

    world.database.set_setting('camera_offline_alert', {
        'enabled': True, 'recipients': ['user:1'], 'push_recipients': ['user:1'],
    }, 'now')
    world.reachable(mail=False, push=False)
    camera_health._deliver_camera_offline_notification('cam', 'Driveway', 'offline')
    assert world.outbox.pending_count() == 2

    world.reachable(mail=True, push=True)
    world.retry()
    assert world.pushed() == ['alice'] and world.mailed() == ['alice@x.test']
    for body in (world.ntfy.pushes[0][1], world.smtp.mails[0][1].get_payload(decode=True).decode()):
        assert 'Camera Driveway (cam) has gone offline.' in body
        assert 'The notification was delayed.' in body
    assert world.outbox.pending_count() == 0


@pytest.mark.parametrize('stopped', [True, False], ids=['restart', 'full queue'])
def test_a_recovery_notice_is_not_lost_with_the_queue(world, monkeypatch, stopped):
    """Nothing raises it again, unlike an offline notice for a camera still down."""
    from app import camera_health, state

    world.database.set_setting('camera_offline_alert', {'enabled': True, 'push_recipients': ['user:1']}, 'now')
    monkeypatch.setattr(state, '_camera_health_state', {
        'cam': {'online': True, 'recovery_pending': True}, 'other': {'online': False},
    })
    with monkeypatch.context() as patched:
        # Takes the job but stops before running it, or has no room for it.
        patched.setattr(world.pools, 'notification_pool', lambda: SimpleNamespace(submit=lambda *_a, **_k: stopped))
        camera_health._submit_camera_notification('cam', 'Driveway', 'recovery')
        camera_health._submit_camera_notification('other', 'Pergola', 'offline')
    assert state._camera_health_state['cam']['recovery_notified'] is True

    world.outbox._in_flight.clear()  # a new process
    world.outbox.recover_held()
    world.retry()
    assert [body.splitlines()[0] for _topic, body in world.ntfy.pushes] == ['Camera Driveway (cam) is back online.']
    assert world.database.pending_alert_delivery_ids() == []
