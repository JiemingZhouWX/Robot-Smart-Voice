"""Pure routing and non-blocking serial protocol; no ROS or motor control."""
import json

RX_BUFFER_LIMIT = 8192
PING_FAIL_LIMIT = 3
MANUAL_HOLD_MIN = 0.1
MANUAL_HOLD_MAX = 30.0


def display_face(config, expression):
    """Translate a bridge-only composite preset to a firmware face."""
    composite = config.get('composite_map', {}).get(expression)
    if isinstance(composite, dict):
        face = composite.get('face')
        if face in config.get('expressions', {}):
            return face
    return expression


def composite_text(config, expression):
    """Return the warning text associated with a bridge-only preset."""
    composite = config.get('composite_map', {}).get(expression)
    if isinstance(composite, dict) and isinstance(composite.get('text'), str):
        return composite['text']
    return None


class Router:
    def __init__(self, config, primary, fallback, stale_sec=2.0):
        self.config = config
        self.primary = primary
        self.fallback = fallback
        self.stale_sec = stale_sec
        self.samples = {}
        self.manual = None
        self.manual_until = 0.0
        self.manual_state = None
        self.state = None
        self.source = None
        self.unmapped = False
        self.available = set()

    def receive(self, payload, topic, now):
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            return False
        if not isinstance(data, dict):
            return False
        current = data.get('current')
        name = current.get('name') if isinstance(current, dict) else None
        transition = data.get('transition')
        if data.get('in_transition') is True and isinstance(transition, dict):
            target = transition.get('to')
            if isinstance(target, dict) and isinstance(target.get('name'), str):
                name = target['name']
        if not isinstance(name, str) or not name.strip():
            return False
        graph = data.get('graph')
        states = graph.get('states') if isinstance(graph, dict) else None
        names = None
        if isinstance(states, list):
            names = {s['name'].rsplit('/', 1)[-1] for s in states
                     if isinstance(s, dict) and isinstance(s.get('name'), str)}
        self.samples[topic] = (now, name.strip(), names)
        return True

    def resolve(self, now):
        selected = None
        for topic in [self.primary] + self.fallback:
            sample = self.samples.get(topic)
            if sample and now - sample[0] <= self.stale_sec:
                self.source = topic
                selected = sample
                break
        if selected:
            self.state = selected[1]
            if selected[2] is not None:
                self.available = selected[2]
        else:
            self.source = None
        # A new actual action cancels the old manual cue immediately.
        if self.manual and (now >= self.manual_until or
                            (selected and self.state != self.manual_state)):
            self.manual = None
        if self.manual:
            return self.manual
        if not selected:
            return None  # Hold last screen, report stale; do not invent a state.
        key = self.state.rsplit('/', 1)[-1]
        mappings = self.config['state_map']
        self.unmapped = self.state not in mappings and key not in mappings
        return mappings.get(self.state, mappings.get(key, self.config['default_expression']))

    def set_manual(self, name, now, duration=5.0):
        if name == 'auto':
            self.manual = None
            return True
        if name not in self.config['expressions']:
            return False
        self.resolve(now)
        self.manual = name
        self.manual_until = now + max(MANUAL_HOLD_MIN, min(duration, MANUAL_HOLD_MAX))
        self.manual_state = self.state
        return True


class Link:
    """One non-blocking transaction at a time; newest expression replaces old retry."""
    def __init__(self, port, attempts=12, timeout=0.25, heartbeat=5.0):
        self.port = port
        self.attempts = max(1, attempts)
        self.timeout = timeout
        self.heartbeat = max(1.0, heartbeat)
        self.desired = None
        self.confirmed = None
        self.pending = None
        self.sent = 0
        self.deadline = 0.0
        self.next_ping = 0.0
        self.buffer = ''
        self.error = None
        self.writes = 0
        self.acks = 0
        self.ping_failures = 0

    def want(self, expression, force=False):
        if expression is None:
            return
        if expression != self.desired or force:
            self.desired = expression
            self.pending = ('face', expression)
            self.sent = 0
            self.deadline = 0.0
            self.error = None

    def tick(self, now):
        self.buffer = (self.buffer + self.port.drain())[-RX_BUFFER_LIMIT:]
        while '\n' in self.buffer:
            line, self.buffer = self.buffer.split('\n', 1)
            line = line.strip()
            if not self.pending or not self.sent:
                continue
            kind, name = self.pending
            expected = 'OK FACE ' + name if kind == 'face' else 'PONG'
            if line == expected:
                if kind == 'face':
                    self.confirmed = name
                self.pending = None
                self.error = None
                self.acks += 1
                self.ping_failures = 0
                self.next_ping = now + self.heartbeat
        if self.pending:
            if now < self.deadline:
                return
            if self.sent >= self.attempts:
                kind, name = self.pending
                self.error = kind + '_unacknowledged:' + name
                self.pending = None
                self.next_ping = now + self.heartbeat
                if kind == 'ping':
                    self.ping_failures += 1
                    if self.ping_failures >= PING_FAIL_LIMIT:
                        self.confirmed = None
                        self.want(self.desired, force=True)
                return
            kind, name = self.pending
            command = 'FACE:' + name + '\n' if kind == 'face' else 'PING\n'
            self.port.write(command)
            self.writes += 1
            self.sent += 1
            self.deadline = now + self.timeout
        elif self.desired and now >= self.next_ping:
            # Retry an unconfirmed face at heartbeat frequency, not at state Hz.
            if self.confirmed != self.desired:
                self.want(self.desired, force=True)
            else:
                self.pending = ('ping', '')
                self.sent = 0
                self.deadline = 0.0
