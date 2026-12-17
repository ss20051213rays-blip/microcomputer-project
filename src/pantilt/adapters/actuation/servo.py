import logging
import time

try:
    import pigpio
except ImportError:
    pigpio = None

try:
    import serial
except ImportError:
    serial = None

logger = logging.getLogger("App")
BUS_STEPS_PER_DEGREE = 4096.0 / 360.0
BUS_TORQUE_ENABLE = 0x28
BUS_GOAL_POSITION = 0x2A
BUS_PRESENT_POSITION = 0x38
BUS_POSITION_OFFSET = 0x1F
BUS_HOME_TOLERANCE = 8

class ServoController:
    """
    通用两轴舵机控制器 (2-DOF Pan-Tilt Servo Controller)
    支持两种执行后端：
    1. 'bus': 微雪通用型 Bus Servo Adapter 串行总线舵机驱动 (支持 2-DOF 双轴: Yaw + Pitch, 协议闭环控制与状态回读)
    2. 'pwm': 旧版树莓派硬件引脚 GPIO 18 + pigpio PWM 兼容驱动 (单轴水平偏航)
    """
    def __init__(self, config_servo, dry_run=False):
        self.config = config_servo
        self.dry_run = dry_run

        self.driver_type = self.config.get("driver_type", "bus")

        # 偏航 (Yaw) 角度状态与别名兼容
        self.current_yaw = 0.0
        self.current_angle = 0.0  # 保持与旧接口及模拟验收测试 100% 兼容

        # 俯仰 (Pitch) 角度状态
        self.current_pitch = 0.0

        # 限位、方向与软件零位偏置参数
        self.min_yaw = float(self.config.get("min_yaw_angle", self.config.get("min_angle", -90.0)))
        self.max_yaw = float(self.config.get("max_yaw_angle", self.config.get("max_angle", 90.0)))
        self.yaw_sign = int(self.config.get("yaw_sign", self.config.get("servo_sign", 1)))
        self.yaw_offset_deg = float(self.config.get("yaw_offset_deg", 0.0))
        self.yaw_encoder_offset_raw = self.config.get("yaw_encoder_offset_raw")
        self.startup_yaw = float(self.config.get("startup_yaw_angle", 0.0))

        self.min_pitch = float(self.config.get("min_pitch_angle", -30.0))
        self.max_pitch = float(self.config.get("max_pitch_angle", 45.0))
        self.pitch_sign = int(self.config.get("pitch_sign", 1))
        self.pitch_offset_deg = float(self.config.get("pitch_offset_deg", 0.0))
        self.startup_pitch = float(self.config.get("startup_pitch_angle", 0.0))

        # 保持旧属性兼容
        self.min_angle = self.min_yaw
        self.max_angle = self.max_yaw
        self.sign = self.yaw_sign

        # PWM 参数（用于兼容 pwm 驱动模式）
        self.gpio = self.config.get("servo_gpio", 18)
        self.pulse_min = self.config.get("pulse_min_us", 500)
        self.pulse_max = self.config.get("pulse_max_us", 2500)
        self.servo_mid = self.config.get("servo_mid", 1500)

        # 串行总线参数（用于 bus 驱动模式）
        self.serial_port = self.config.get("serial_port", "/dev/ttyUSB0")
        self.baudrate = self.config.get("baudrate", 115200)
        # 该半双工总线适配器必须拉高 RTS 才能稳定接收舵机应答，
        # 否则应答丢包率极高（实测 115200bps 下不拉高 RTS 仅 1/12~7/12 命中）。
        self.serial_rts = bool(self.config.get("serial_rts", True))
        self.yaw_id = self.config.get("yaw_id", 1)
        self.pitch_id = self.config.get("pitch_id", 2)

        self.pi = None
        self.ser = None
        self._last_bus_position = {}

        if self.dry_run:
            logger.info(f"Servo running in DRY-RUN mode (driver_type: {self.driver_type}).")
            return

        if self.driver_type == "bus":
            if not serial:
                logger.warning("pyserial 未安装，总线舵机转入模拟模式。请在真机环境安装 pyserial。")
            else:
                try:
                    self.ser = serial.Serial(self.serial_port, self.baudrate, timeout=0.05)
                    # 半双工总线方向控制：RTS 拉高 = 允许接收，DTR 保持低电平
                    self.ser.rts = self.serial_rts
                    self.ser.dtr = False
                    time.sleep(0.3)  # 等待总线上电稳定，过早发包会丢应答
                    logger.info(f"微雪串行总线舵机驱动已连接: {self.serial_port} @ {self.baudrate}bps "
                                f"(Yaw ID={self.yaw_id}, Pitch ID={self.pitch_id}, RTS={self.serial_rts})")
                except Exception as e:
                    logger.warning(f"无法打开总线舵机串口 {self.serial_port}: {e}，转入脱机模拟模式。")
                    self.ser = None
        else:
            # 旧版 PWM 驱动
            if not pigpio:
                logger.warning("Servo running in DRY-RUN mode or pigpio not installed.")
                self.pi = None
            else:
                self.pi = pigpio.pi()
                if not self.pi.connected:
                    logger.error("pigpio daemon not connected! Please run 'sudo pigpiod'.")
                    raise RuntimeError("pigpio daemon not connected")
                logger.info(f"Servo initialized on GPIO {self.gpio}.")

    # ── 总线舵机协议帧生成辅助方法 ───────────────────────────────────────────
    def _send_bus_pos(self, servo_id, angle_deg, time_ms=0, speed=0):
        """
        向微雪/ST/SC 系列串行总线舵机发送目标位置指令
        位置范围：0 ~ 4095，2048 对应中位 0°，每度约 11.378 个步进
        """
        if not self.ser:
            return

        raw_pos = int(2048 + angle_deg * BUS_STEPS_PER_DEGREE)
        raw_pos = max(0, min(4095, raw_pos))
        self._send_bus_position(servo_id, raw_pos, time_ms, speed)

    def _send_bus_position(self, servo_id, raw_pos, time_ms=0, speed=0):
        # 跟踪时避免用同一编码器刻度反复重发目标，打断舵机内部的运动。
        if speed and self._last_bus_position.get(servo_id) == raw_pos:
            return

        # 协议寄存器: 0x2A (GOAL_POSITION)
        # 包格式: 0xFF 0xFF ID LEN INST(0x03) REG(0x2A) POS_L POS_H TIME_L TIME_H SPD_L SPD_H CHKSUM
        pos_l = raw_pos & 0xFF
        pos_h = (raw_pos >> 8) & 0xFF
        time_l = time_ms & 0xFF
        time_h = (time_ms >> 8) & 0xFF
        spd_l = speed & 0xFF
        spd_h = (speed >> 8) & 0xFF

        length = 9  # INST + REG + 6 params + CHKSUM (length = params + 2)
        instruction = 0x03 # WRITE
        reg_addr = BUS_GOAL_POSITION

        packet = [0xFF, 0xFF, servo_id, length, instruction, reg_addr, pos_l, pos_h, time_l, time_h, spd_l, spd_h]
        checksum = (~(sum(packet[2:]) & 0xFF)) & 0xFF
        packet.append(checksum)

        try:
            self.ser.reset_input_buffer()
            self.ser.write(bytes(packet))
            self.ser.flush()
            # 半双工单线总线：留出舵机 6 字节应答与适配器切换时间，防止连发双轴指令撞包
            time.sleep(0.015)
            self.ser.reset_input_buffer()
            self._last_bus_position[servo_id] = raw_pos
        except Exception as e:
            logger.error(f"总线舵机发送指令失败: {e}")

    def _send_bus_torque(self, servo_id, enable=True):
        """使能或关闭总线舵机扭矩"""
        if not self.ser:
            return
        length = 4
        instruction = 0x03
        reg_addr = BUS_TORQUE_ENABLE
        val = 1 if enable else 0
        packet = [0xFF, 0xFF, servo_id, length, instruction, reg_addr, val]
        checksum = (~(sum(packet[2:]) & 0xFF)) & 0xFF
        packet.append(checksum)
        try:
            self.ser.reset_input_buffer()
            self.ser.write(bytes(packet))
            self.ser.flush()
            time.sleep(0.015)
            self.ser.reset_input_buffer()
        except Exception as e:
            logger.error(f"总线舵机设置扭矩失败: {e}")

    def _read_bus_register(self, servo_id, address, size):
        body = bytes((servo_id, 4, 0x02, address, size))
        request = b"\xff\xff" + body + bytes((~sum(body) & 0xFF,))
        frame_size = 6 + size
        header = bytes((0xFF, 0xFF, servo_id, size + 2, 0))
        for _ in range(2):
            self.ser.reset_input_buffer()
            self.ser.write(request)
            self.ser.flush()
            data = self.ser.read(frame_size)
            if data == request[:frame_size]:
                data += self.ser.read(len(request))
            for start in range(len(data) - frame_size + 1):
                frame = data[start:start + frame_size]
                if frame.startswith(header) and (sum(frame[2:]) & 0xFF) == 0xFF:
                    return int.from_bytes(frame[5:-1], "little")
        return None

    def _move_bus_to(self, targets, starting_positions, speed):
        # SP-15S 接收位置命令时会自行使能扭矩，到位后用编码器确认。
        for servo_id, target in targets.items():
            for _ in range(3):
                self._send_bus_position(servo_id, target, speed=speed)
                if self._read_bus_register(servo_id, BUS_GOAL_POSITION, 2) == target:
                    break
                self._last_bus_position.pop(servo_id, None)
            else:
                raise RuntimeError(f"ID {servo_id} 未确认目标位置")

        travel = max(abs(target - starting_positions[sid]) for sid, target in targets.items())
        deadline = time.monotonic() + travel / speed + 2.0
        while True:
            positions = {sid: self._read_bus_register(sid, BUS_PRESENT_POSITION, 2) for sid in targets}
            if all(positions[sid] is not None and abs(positions[sid] - target) <= BUS_HOME_TOLERANCE
                   for sid, target in targets.items()):
                return positions
            if time.monotonic() >= deadline:
                raise RuntimeError(f"舵机转向超时，末次位置回读：{positions}")
            time.sleep(0.15)

    def _bus_yaw_position(self, yaw):
        return int(2048 + (yaw + self.yaw_offset_deg) * self.yaw_sign * BUS_STEPS_PER_DEGREE)

    def home_connected_bus(self):
        """确认两轴上线，将云台移到启动姿态并回读位置。"""
        if self.ser is None:
            return True

        axes = (
            (self.yaw_id, self.yaw_sign, self.yaw_offset_deg, self.startup_yaw, self.min_yaw, self.max_yaw),
            (self.pitch_id, self.pitch_sign, self.pitch_offset_deg, self.startup_pitch, self.min_pitch, self.max_pitch),
        )
        motion_requested = False
        try:
            if self.yaw_encoder_offset_raw is not None:
                offset = self._read_bus_register(self.yaw_id, BUS_POSITION_OFFSET, 2)
                if offset != self.yaw_encoder_offset_raw:
                    raise RuntimeError(f"水平舵机零位标定不匹配：预期 {self.yaw_encoder_offset_raw}，回读 {offset}")
            if not self.min_pitch <= self.startup_pitch <= self.max_pitch:
                raise RuntimeError("俯仰启动角超出软件限位")
            positions = {}
            targets = {}
            for servo_id, sign, offset, home, low, high in axes:
                position = self._read_bus_register(servo_id, BUS_PRESENT_POSITION, 2)
                if position is None or not 0 <= position <= 4095:
                    raise RuntimeError(f"ID {servo_id} 未返回有效位置")
                actual = (position - 2048) / BUS_STEPS_PER_DEGREE * sign - offset
                tolerance = BUS_HOME_TOLERANCE / BUS_STEPS_PER_DEGREE
                if not min(low, home) - tolerance <= actual <= max(high, home) + tolerance:
                    raise RuntimeError(f"ID {servo_id} 当前位置 {actual:.1f}° 超出归位行程")
                targets[servo_id] = int(2048 + (home + offset) * sign * BUS_STEPS_PER_DEGREE)
                if not 0 <= targets[servo_id] <= 4095:
                    raise RuntimeError(f"ID {servo_id} 启动姿态超出编码器范围")
                positions[servo_id] = position

            motion_requested = True
            speed = round(20 * BUS_STEPS_PER_DEGREE)
            yaw_now = positions[self.yaw_id]
            yaw_target = targets[self.yaw_id]
            pitch_target = targets[self.pitch_id]
            self._move_bus_to({self.pitch_id: pitch_target}, positions, speed)
            if abs(yaw_now - yaw_target) >= 150 * BUS_STEPS_PER_DEGREE:
                # 大角度归位分成两段，沿编码器同一侧转到目标。
                intermediate = {self.yaw_id: (yaw_now + yaw_target) // 2}
                positions.update(self._move_bus_to(intermediate, positions, speed))
            self._move_bus_to({self.yaw_id: yaw_target}, positions, speed)
            for servo_id, target in targets.items():
                position = self._read_bus_register(servo_id, BUS_PRESENT_POSITION, 2)
                if position is None or abs(position - target) > BUS_HOME_TOLERANCE:
                    raise RuntimeError(f"ID {servo_id} 未确认到达启动姿态")
            self.current_yaw = self.current_angle = self.startup_yaw
            self.current_pitch = self.startup_pitch
            logger.info("总线舵机已自动归位：Yaw=%g°，Pitch=%g°。", self.startup_yaw, self.startup_pitch)
            return True
        except (OSError, RuntimeError) as exc:
            logger.error("总线舵机自动归位失败：%s", exc)
            if motion_requested:
                self.disable()
            else:
                self.ser.close()
                self.ser = None
            return False

    # ── PWM 驱动分段映射辅助方法 ───────────────────────────────────────────
    def _angle_to_pulse(self, angle):
        """将物理角度映射到 PWM 脉宽，带方向符号处理，且 0° 严格锚定 servo_mid"""
        physical_angle = angle * self.yaw_sign
        if physical_angle >= 0:
            if self.max_yaw > 0:
                ratio = physical_angle / self.max_yaw
                pulse = self.servo_mid + ratio * (self.pulse_max - self.servo_mid)
            else:
                pulse = self.servo_mid
        else:
            if self.min_yaw < 0:
                ratio = physical_angle / self.min_yaw
                pulse = self.servo_mid + ratio * (self.pulse_min - self.servo_mid)
            else:
                pulse = self.servo_mid
        pulse = max(self.pulse_min, min(self.pulse_max, pulse))
        return int(pulse)

    # ── 通用公共控制接口 ───────────────────────────────────────────────────
    def set_angle(self, angle, pitch=None):
        """设置偏航角度 (水平 Yaw) 及可选的俯仰角度 (Pitch)"""
        self.set_angles(yaw=angle, pitch=pitch)

    def set_angles(self, yaw=None, pitch=None, *, yaw_speed=0, pitch_speed=0):
        """同时或单独设置偏航与俯仰角度并进行软件限位拦截"""
        if yaw is not None:
            if yaw < self.min_yaw:
                logger.warning(f"Target yaw {yaw}° clipped to min {self.min_yaw}°")
                yaw = self.min_yaw
            elif yaw > self.max_yaw:
                logger.warning(f"Target yaw {yaw}° clipped to max {self.max_yaw}°")
                yaw = self.max_yaw
            if self.ser is not None and abs(yaw - self.current_yaw) >= 150:
                origin = self._read_bus_register(self.yaw_id, BUS_PRESENT_POSITION, 2)
                if origin is None or not 0 <= origin <= 4095:
                    raise RuntimeError("读取水平位置失败，无法执行大角度转向")
                target = self._bus_yaw_position(yaw)
                if abs(target - origin) >= 150 * BUS_STEPS_PER_DEGREE:
                    # 大角度转向经行程中点，避免舵机跨编码器零点择近路。
                    midpoint = (origin + target) // 2
                    self._move_bus_to({self.yaw_id: midpoint}, {self.yaw_id: origin},
                                      round(90 * BUS_STEPS_PER_DEGREE))
            self.current_yaw = float(yaw)
            self.current_angle = self.current_yaw # 保持向后兼容

        if pitch is not None:
            if pitch < self.min_pitch:
                logger.warning(f"Target pitch {pitch}° clipped to min {self.min_pitch}°")
                pitch = self.min_pitch
            elif pitch > self.max_pitch:
                logger.warning(f"Target pitch {pitch}° clipped to max {self.max_pitch}°")
                pitch = self.max_pitch
            self.current_pitch = float(pitch)

        if not self.dry_run:
            if self.driver_type == "bus" and self.ser:
                if yaw is not None:
                    angle = (self.current_yaw + self.yaw_offset_deg) * self.yaw_sign
                    self._send_bus_pos(self.yaw_id, angle, speed=yaw_speed)
                if pitch is not None:
                    angle = (self.current_pitch + self.pitch_offset_deg) * self.pitch_sign
                    self._send_bus_pos(self.pitch_id, angle, speed=pitch_speed)
            elif self.driver_type == "pwm" and self.pi and yaw is not None:
                pulse = self._angle_to_pulse(self.current_yaw)
                self.pi.set_servo_pulsewidth(self.gpio, pulse)

        logger.debug(f"Servo set to Yaw={self.current_yaw}°, Pitch={self.current_pitch}°")

    def step(self, delta_yaw, delta_pitch=0.0, *, period_s=None):
        """按控制周期限速下发实际变化的轴，避免在限位处重发。"""
        yaw = min(self.max_yaw, max(self.min_yaw, self.current_yaw + delta_yaw))
        pitch = min(self.max_pitch, max(self.min_pitch, self.current_pitch + delta_pitch))
        yaw_delta = yaw - self.current_yaw
        pitch_delta = pitch - self.current_pitch
        if not yaw_delta and not pitch_delta:
            return

        def bus_speed(delta):
            if period_s is None or not delta:
                return 0
            # 速度字段以编码器步数/秒计，给小幅命令保留最低转速。
            speed_deg_s = max(3.0, abs(delta) / period_s)
            return round(speed_deg_s * BUS_STEPS_PER_DEGREE)

        self.set_angles(
            yaw if yaw_delta else None, pitch if pitch_delta else None,
            yaw_speed=bus_speed(yaw_delta), pitch_speed=bus_speed(pitch_delta),
        )

    def center(self):
        """两轴回中 (0°, 0°)"""
        logger.info("Centering 2-DOF servo gimbal.")
        self.set_angles(0.0, 0.0)

    def get_angles(self):
        """获取当前两轴角度 (Yaw, Pitch)"""
        return self.current_yaw, self.current_pitch

    def read_bus_angles(self):
        """回读两轴编码器角度，读回失败时返回 None。"""
        angles = []
        for servo_id, sign, offset in (
            (self.yaw_id, self.yaw_sign, self.yaw_offset_deg),
            (self.pitch_id, self.pitch_sign, self.pitch_offset_deg),
        ):
            position = self._read_bus_register(servo_id, BUS_PRESENT_POSITION, 2)
            if position is None or not 0 <= position <= 4095:
                return None
            angles.append((position - 2048) / BUS_STEPS_PER_DEGREE * sign - offset)
        return tuple(angles)

    def disable(self):
        """安全释放舵机扭矩与输出"""
        logger.info("Disabling servo torque / PWM output.")
        if not self.dry_run:
            if self.driver_type == "bus" and self.ser:
                self._send_bus_torque(self.yaw_id, enable=False)
                self._send_bus_torque(self.pitch_id, enable=False)
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None
            elif self.driver_type == "pwm" and self.pi:
                self.pi.set_servo_pulsewidth(self.gpio, 0)
                self.pi.stop()
                self.pi = None
