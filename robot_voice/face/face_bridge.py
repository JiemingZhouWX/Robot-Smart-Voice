#!/usr/bin/env python3
"""ELF3 display-only bridge. This node never publishes motor commands."""
import fcntl
import json
import os
import termios
import time
from pathlib import Path

import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from std_msgs.msg import String
from linkage_core import Router, Link, display_face, composite_text


class SerialPort:
    def __init__(self, path, baud):
        self.path, self.baud, self.fd = path, baud, None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def open(self):
        if self.fd is not None:
            return True
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            attrs = termios.tcgetattr(self.fd)
            speed = getattr(termios, 'B' + str(self.baud))
            attrs[:6] = [0, 0, speed | termios.CS8 | termios.CLOCAL | termios.CREAD,
                         0, speed, speed]
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIOFLUSH)
            return True
        except (OSError, AttributeError, termios.error):
            self.close()
            return False

    def write(self, text):
        if not self.open():
            return False
        try:
            data = text.encode('utf-8')
            if os.write(self.fd, data) != len(data):
                self.close()
                return False
            return True
        except OSError:
            self.close()
            return False

    def drain(self):
        if self.fd is None:
            return ''
        try:
            return os.read(self.fd, 4096).decode('utf-8', 'replace')
        except BlockingIOError:
            return ''
        except OSError:
            self.close()
            return ''


class FaceBridge(Node):
    def __init__(self):
        super().__init__('elf3_face_bridge')
        defaults = dict(topic='/hardware/state_machine_info',
                        topic_fallbacks='/simulation/state_machine_info',
                        serial_port='/dev/ttyHEAD', baud=115200,
                        map_file=str(Path(__file__).with_name('expression_map.json')),
                        heartbeat_sec=5.0, retry=12, resend_limit=4,
                        ping_fail_limit=3, state_timeout_sec=2.0,
                        manual_hold_sec=5.0, composite_hold_sec=30.0)
        for key, value in defaults.items():
            self.declare_parameter(key, value)
        p = lambda key: self.get_parameter(key).value
        self.config = json.loads(Path(p('map_file')).read_text(encoding='utf-8'))
        known = set(self.config['expressions'])
        invalid = set(self.config['state_map'].values()) - known
        if invalid or self.config['default_expression'] not in known:
            raise ValueError('Unknown expression in map: ' + repr(invalid))
        self.composites = self.config.get('composite_map', {})
        for name, spec in self.composites.items():
            if name not in known or not isinstance(spec, dict):
                raise ValueError('Invalid composite preset: ' + repr(name))
            face = spec.get('face')
            if face not in known or face in self.composites:
                raise ValueError('Invalid composite face for ' + name + ': ' + repr(face))
            if not isinstance(spec.get('text'), str) or not spec['text'].strip():
                raise ValueError('Composite preset needs warning text: ' + name)
        fallback = [s.strip() for s in p('topic_fallbacks').replace(',', ';').split(';') if s.strip()]
        self.router = Router(self.config, p('topic'), fallback, p('state_timeout_sec'))
        self.port = SerialPort(p('serial_port'), p('baud'))
        self.link = Link(self.port, attempts=int(p('retry')), heartbeat=p('heartbeat_sec'))
        self.manual_hold = float(p('manual_hold_sec'))
        self.composite_hold = float(p('composite_hold_sec'))
        self.last_state = None
        self.last_confirmed = None
        self.last_status = 0.0
        self.last_warning = 0.0
        self.text_pending = None
        self.active_composite = None
        self.composite_text_due = 0.0
        self.subs = [self.create_subscription(String, topic,
                    lambda msg, t=topic: self.on_state(msg, t), qos_profile_sensor_data)
                    for topic in dict.fromkeys([p('topic')] + fallback)]
        self.subs += [self.create_subscription(String, '/head_face/set', self.on_set, 10),
                      self.create_subscription(String, '/head_face/event', self.on_event, 10),
                      self.create_subscription(String, '/head_face/msg', self.on_msg, 10)]
        self.current = self.create_publisher(String, '/head_face/current', 10)
        self.status = self.create_publisher(String, '/head_face/status', 10)
        self.create_timer(0.05, self.tick)
        self.get_logger().info('face bridge v2 ready; domain=' + str(os.getenv('ROS_DOMAIN_ID')))

    def on_state(self, msg, topic):
        if not self.router.receive(msg.data, topic, time.monotonic()):
            now = time.monotonic()
            if now - self.last_warning > 10:
                self.get_logger().warning('Invalid state message on ' + topic)
                self.last_warning = now

    def on_set(self, msg):
        expression = msg.data.strip()
        hold = self.composite_hold if expression in self.composites else self.manual_hold
        if self.router.set_manual(expression, time.monotonic(), hold):
            if expression != 'auto':
                self.link.want(display_face(self.config, expression), force=True)
        else:
            self.get_logger().warning('Unknown expression rejected: ' + expression[:80])

    def on_event(self, msg):
        expression = self.config.get('virtual_map', {}).get(msg.data.strip())
        if expression:
            self.on_set(String(data=expression))
        else:
            self.get_logger().warning('Unknown virtual event: ' + msg.data[:80])

    def on_msg(self, msg):
        # Latest text wins; serialize with FACE/PING rather than racing the UART.
        self.text_pending = ''.join(c for c in msg.data if c >= ' ' and c != '\x7f')[:200]

    def tick(self):
        now = time.monotonic()
        resolved = self.router.resolve(now)
        state_key = (self.router.state or '').rsplit('/', 1)[-1]
        hold_composite = (resolved is None and self.active_composite is not None
                          and (self.router.manual == self.active_composite
                               or self.config['state_map'].get(state_key) == self.active_composite))
        if hold_composite:
            # A stale state feed must not erase the last real safety warning.
            expression = self.active_composite
            composite = self.composites.get(expression)
        else:
            expression = resolved
            composite = self.composites.get(expression)
            if composite and self.active_composite != expression:
                self.active_composite = expression
                self.composite_text_due = 0.0
                self.get_logger().info(
                    'composite=' + expression + ' face=' + display_face(self.config, expression)
                    + ' text=' + str(composite_text(self.config, expression)))
            elif not composite and self.active_composite is not None:
                self.active_composite = None
                self.composite_text_due = 0.0
                self.text_pending = ' '
                self.get_logger().info('composite preset cleared; warning text cleared')
        target = display_face(self.config, expression) if expression else None
        if self.router.state != self.last_state:
            self.last_state = self.router.state
            self.get_logger().info('state=' + str(self.last_state) + ' -> face=' + str(expression))
        self.link.want(target)
        self.link.tick(now)
        if composite and now >= self.composite_text_due and self.link.pending is None:
            self.text_pending = composite_text(self.config, expression)
            self.composite_text_due = now + 2.0
        if self.text_pending is not None and self.link.pending is None:
            if self.port.write('MSG:' + self.text_pending + '\n'):
                self.text_pending = None
        if self.link.confirmed != self.last_confirmed and self.link.confirmed is not None:
            self.last_confirmed = self.link.confirmed
            self.get_logger().info('ACK FACE:' + self.link.confirmed)
        if now - self.last_status >= 1.0:
            self.last_status = now
            if self.link.confirmed is not None:
                self.current.publish(String(data=self.link.confirmed))
            self.status.publish(String(data=json.dumps({
                'state': self.router.state, 'source': self.router.source,
                'stale': self.router.source is None, 'unmapped': self.router.unmapped,
                'requested': expression, 'composite': bool(composite),
                'desired': self.link.desired, 'confirmed': self.link.confirmed,
                'manual': self.router.manual, 'pending': self.link.pending,
                'error': self.link.error, 'writes': self.link.writes, 'acks': self.link.acks,
                'available_states': sorted(self.router.available),
                'missing_mappings': sorted(self.router.available - set(self.config['state_map']))
            }, ensure_ascii=False)))


def main():
    rclpy.init()
    node = None
    try:
        node = FaceBridge()
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        if node is not None:
            node.port.close()
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
