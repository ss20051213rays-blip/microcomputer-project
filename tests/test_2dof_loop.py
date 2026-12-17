"""阶段 4 四态状态机与 2-DOF 云台脱机联调测试。"""
import time

import pytest

from pantilt.adapters.actuation import servo as servo_module
from pantilt.adapters.actuation.servo import ServoController
from pantilt.bootstrap import create_app
from pantilt.domain.types import AudioEvent, SystemState, VisionObservation
from pantilt.infrastructure.config import load_config
from pantilt.infrastructure.paths import DEFAULT_CONFIG


def test_2dof_face_tracking_state_flow():
    app = create_app(load_config(DEFAULT_CONFIG), dry_run=True, web=False)
    assert app.start()
    try:
        now = time.monotonic()
        assert app.state == SystemState.IDLE
        assert not app.vision._tracking_active
        assert app.servo.get_angles() == (0.0, 0.0)
        assert not hasattr(app, "laser")

        app.audio.event_queue.put(AudioEvent(now, 25.0, "right", 0.9, "test"))
        app.tick(now)
        assert app.state == SystemState.TURN_AND_RESPOND
        assert app.vision._tracking_active
        assert app.servo.current_yaw == 25.0
        assert app.servo.current_pitch == 30.0

        app.tick(now + 0.01)
        now += app.turn_settle_s + 0.02
        app.tick(now)
        assert app.state == SystemState.SEARCH_FACE

        # 寻脸到位即切 TRACK_FACE，并对水平/垂直误差同时作比例跟随。
        obs = VisionObservation(now, True, 80.0, (360, 160, 70, 70), 0.95, 20.0, dy_px=-50.0)
        app.vision.set_mock_observation(obs)
        app.tick(now)
        assert app.state == SystemState.TRACK_FACE
        yaw, pitch = app.servo.get_angles()
        assert yaw > 25.0
        assert pitch > 0.0

        # 丢脸后不回中，恢复入画后继续跟随。
        held = app.servo.get_angles()
        lost_at = now + 4.0
        missing = VisionObservation(lost_at, False, 0, (0, 0, 0, 0), 0, 20)
        app.vision.set_mock_observation(missing)
        app.tick(lost_at)
        assert app.state == SystemState.TRACK_FACE
        assert app.servo.get_angles() == held

        now = lost_at + 0.05
        app.vision.set_mock_observation(VisionObservation(now, True, -70, (150, 160, 70, 70),
                                                         0.95, 20.0, dy_px=35.0))
        app.tick(now)
        assert app.servo.current_yaw < held[0]
        assert app.servo.current_pitch < held[1]
    finally:
        app.stop()


def test_bus_tracking_limits_speed_and_skips_repeated_position(monkeypatch):
    frames = []

    class FakeSerial:
        def reset_input_buffer(self):
            pass

        def write(self, packet):
            frames.append(packet)

        def flush(self):
            pass

    monkeypatch.setattr(servo_module.time, "sleep", lambda _delay: None)
    servo = ServoController({"driver_type": "bus", "max_yaw_angle": 1.0}, dry_run=True)
    servo.dry_run = False
    servo.ser = FakeSerial()
    servo.center()
    assert [int.from_bytes(frame[10:12], "little") for frame in frames] == [0, 0]
    frames.clear()

    servo.step(0.01, period_s=1 / 30)
    assert frames == []  # 子刻度命令留在软件角度中，避免重发相同位置
    servo.step(0.99, period_s=1 / 30)
    servo.step(0.50, period_s=1 / 30)
    assert len(frames) == 1  # 只写水平轴，到限位后不重复发送
    assert frames[0][2] == servo.yaw_id
    assert int.from_bytes(frames[0][10:12], "little") == 338


@pytest.mark.parametrize(("pitch_online", "already_home"), [(True, False), (False, False), (True, True)])
def test_bus_startup_homing_checks_both_axes_and_moves_counterclockwise(monkeypatch, pitch_online, already_home):
    class FakeSerial:
        def __init__(self):
            self.positions = {1: 2423, 2: 2195} if already_home else {1: 3447, 2: 1890}
            self.goals = self.positions.copy()
            self.writes = []
            self.closed = False

        def reset_input_buffer(self):
            pass

        def write(self, packet):
            self.request = packet
            if packet[4] == 0x03:
                servo_id = packet[2]
                if packet[5] == servo_module.BUS_GOAL_POSITION:
                    self.goals[servo_id] = int.from_bytes(packet[6:8], "little")
                    self.positions[servo_id] = self.goals[servo_id]
                    self.writes.append((servo_id, self.goals[servo_id]))
                else:
                    pytest.fail("写位置命令已经触发运动，无需单独写扭矩使能")

        def read(self, _size):
            servo_id, _, _, register, size = self.request[2:-1]
            if servo_id == 2 and not pitch_online:
                return self.request
            value = {
                servo_module.BUS_GOAL_POSITION: self.goals[servo_id],
                servo_module.BUS_PRESENT_POSITION: self.positions[servo_id],
                servo_module.BUS_POSITION_OFFSET: 0,
            }[register]
            body = bytes((servo_id, size + 2, 0)) + value.to_bytes(size, "little")
            return self.request + b"\xff\xff" + body + bytes((~sum(body) & 0xFF,))

        def flush(self):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setattr(servo_module.time, "sleep", lambda _delay: None)
    config = load_config(DEFAULT_CONFIG)["servo"]
    servo = ServoController(config, dry_run=True)
    bus = FakeSerial()
    servo.ser = bus
    servo.dry_run = False

    assert servo.home_connected_bus() is pitch_online
    if pitch_online:
        assert servo.get_angles() == (0.0, 30.0)
        assert bus.writes == [(2, 2195), (1, 2423)]
        servo.set_angles(yaw=-11.0, pitch=30.0)
        assert bus.writes[-2:] == [(1, 2298), (2, 2195)]
        assert servo.read_bus_angles() == pytest.approx((-11.0, 30.0), abs=0.1)
        servo.set_angles(yaw=100.0)
        assert bus.writes[-1] == (1, 3447)
        servo.set_angles(yaw=-100.0)
        assert bus.writes[-2:] == [(1, 2423), (1, 1399)]
    else:
        assert not bus.writes
        assert bus.closed


def test_site_limits_apply_to_audio_turn_and_vision_tracking():
    app = create_app(load_config(DEFAULT_CONFIG), dry_run=True, web=False)
    assert app.start()
    try:
        now = time.monotonic()
        app.audio.event_queue.put(AudioEvent(now, -11.0, "left", 0.9, "gcc_phat"))
        app.tick(now)
        assert app.state == SystemState.TURN_AND_RESPOND
        assert app.servo.get_angles() == (-11.0, 30.0)

        app.state_machine.reset(now)
        app.servo.set_angle(-90.0)
        app.audio.event_queue.put(AudioEvent(now, 20.0, "right", 0.9, "gcc_phat"))
        app.vision.set_mock_observation(VisionObservation(now, True, -130.0, (150, 160, 70, 70), 0.95, 20.0))
        app.tick(now + 0.02)
        assert app.state == SystemState.TRACK_FACE
        assert app.servo.current_yaw == -90.0
    finally:
        app.stop()
