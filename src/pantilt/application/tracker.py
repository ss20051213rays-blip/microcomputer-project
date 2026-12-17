"""视听融合声源定位与目标跟踪应用控制流程。"""
import logging
import time
from typing import Any, Optional

from pantilt.adapters.actuation.servo import ServoController
from pantilt.adapters.perception.audio import AudioPipeline
from pantilt.adapters.perception.vision import VisionPipeline
from pantilt.adapters.runtime.console import ConsoleListener
from pantilt.domain.controller import DeadzoneStepController
from pantilt.domain.state_machine import TrackerStateMachine
from pantilt.domain.types import AudioEvent, SystemState, VisionObservation

logger = logging.getLogger("App")


class PanTiltTrackerApp:
    """
    云台主控应用：生命周期与控制流程管理。
    所有具体感知、执行与控制组件均通过外部依赖注入完成装配。
    """

    def __init__(
        self,
        servo: ServoController,
        audio: AudioPipeline,
        vision: VisionPipeline,
        controller: DeadzoneStepController,
        state_machine: TrackerStateMachine,
        console: Optional[ConsoleListener] = None,
        web: Optional[Any] = None,
        main_loop_hz: int = 30,
        heartbeat_interval_s: float = 2.0,
        dry_run: bool = False,
    ):
        self.servo = servo
        self.audio = audio
        self.vision = vision
        self.controller = controller
        self.state_machine = state_machine
        self.console = console
        self.web = web

        self.main_loop_hz = main_loop_hz
        self.heartbeat_interval_s = heartbeat_interval_s
        self.dry_run = dry_run

        self.running = False
        self.start_mono = 0.0
        self.control_mode = "AUTO"
        self.last_heartbeat_mono = 0.0
        self.last_audio_event: Optional[AudioEvent] = None
        self.last_vision_obs: Optional[VisionObservation] = None

    @property
    def state(self) -> SystemState:
        return self.state_machine.state

    @property
    def turn_settle_s(self) -> float:
        return self.state_machine.turn_settle_s

    @property
    def lost_timeout_s(self) -> float:
        return self.state_machine.lost_timeout_s

    def _handle_console_center(self):
        self.servo.center()
        self.controller.reset()
        self.state_machine.reset(time.monotonic())

    def center(self):
        """双轴安全归中并重置状态机。"""
        self._handle_console_center()

    def set_control_mode(self, mode: str):
        """设置运行模式: AUTO | MANUAL | CALIBRATION。"""
        mode = mode.upper()
        if mode not in ("AUTO", "MANUAL", "CALIBRATION"):
            raise ValueError(f"不支持的运行模式: {mode}")
        prev_mode = self.control_mode
        self.control_mode = mode
        if mode == "AUTO" and prev_mode != "AUTO":
            self.controller.reset()
            self.state_machine.reset(time.monotonic())
        logger.info(f"系统运行模式已切换: {prev_mode} -> {mode}")

    def start(self) -> bool:
        """启动各子系统并准备进入主控循环。"""
        logger.info("正在启动云台主控系统...")
        if not self.servo.home_connected_bus():
            return False
        if not self.audio.start():
            logger.error("音频管线启动失败，系统安全退出。")
            self.stop()
            return False

        self.vision.set_tracking_active(False)
        if not self.vision.start():
            logger.error("视觉管线启动失败，系统安全退出。")
            self.stop()
            return False

        if self.servo.ser is None:
            self.servo.center()
        self.running = True
        now = time.monotonic()
        self.start_mono = now
        self.controller.reset()
        self.state_machine.reset(now)
        self.last_heartbeat_mono = now
        if self.console:
            self.console.start()
        if self.web:
            self.web.start()
        logger.info("云台系统启动成功，当前状态: IDLE (监听环境中...)")
        return True

    def stop(self):
        """安全停机：停止运行时适配器与感知管线，舵机回中并释放扭矩。"""
        if not self.running and not self.audio.running and not self.vision.running and self.servo.ser is None:
            return
        logger.info("正在安全停止系统...")
        was_running = self.running
        self.running = False
        if self.console:
            self.console.stop()
        if self.web:
            try:
                self.web.stop()
            except Exception as e:
                logger.error(f"停止 Web 适配器异常: {e}")

        try:
            self.vision.stop()
        except Exception as e:
            logger.error(f"停止视觉管线异常: {e}")

        try:
            self.audio.stop()
        except Exception as e:
            logger.error(f"停止音频管线异常: {e}")

        try:
            try:
                if was_running and self.servo.min_yaw <= self.servo.current_yaw <= self.servo.max_yaw:
                    self.servo.center()
            finally:
                self.servo.disable()
        except Exception as e:
            logger.error(f"舵机断电安全处理异常: {e}")

        logger.info("所有设备与资源已释放，系统安全退出。")

    def tick(self, now: float):
        """主循环单步演进：拉取感知 -> 状态机演进 -> 执行机构下发。"""
        # 1. 周期心跳日志
        if now - self.last_heartbeat_mono >= self.heartbeat_interval_s:
            self.last_heartbeat_mono = now
            obs_age = (
                f"{now - self.last_vision_obs.timestamp_mono:.2f}s"
                if self.last_vision_obs
                else "无"
            )
            lost_dur = (
                f"{now - self.state_machine.last_face_mono:.1f}s"
                if self.state == SystemState.FOLLOW
                else "N/A"
            )
            logger.info(
                f"[心跳] 状态: {self.state.value:<9s} | 舵机角度: {self.servo.current_angle:>5.1f}° | "
                f"最新事件: {self.last_audio_event.side if self.last_audio_event else '无':<6s} | "
                f"观测时延: {obs_age:<6s} | 丢脸时长: {lost_dur}"
            )

        # 2. 采样输入
        if self.audio.wakeup_active:
            self.audio.set_wakeup_listening(
                self.state == SystemState.IDLE and self.control_mode == "AUTO"
            )
        audio_ev = self.audio.get_latest_event(block=False)
        if audio_ev:
            self.last_audio_event = audio_ev

        obs = self.vision.get_latest_observation()
        if obs:
            self.last_vision_obs = obs

        # 3. 若处于 MANUAL 模式，跳过自主伺服下发，保持人工接管
        if getattr(self, "control_mode", "AUTO") == "MANUAL":
            self.vision.set_tracking_active(False)
            return

        # 4. 状态机演进
        yaw, pitch = self.servo.get_angles()
        position_verified = True
        if self.state == SystemState.TURN_AND_RESPOND and self.servo.ser is not None:
            actual = self.servo.read_bus_angles()
            position_verified = actual is not None
            if actual is not None:
                yaw, pitch = actual
        res = self.state_machine.step(
            now=now,
            audio_event=audio_ev,
            vision_obs=obs,
            current_angle=yaw,
            current_pitch=pitch,
            controller=self.controller,
            position_verified=position_verified,
        )
        if self.audio.wakeup_active:
            self.audio.set_wakeup_listening(
                res.state == SystemState.IDLE and self.control_mode == "AUTO"
            )

        self.vision.set_tracking_active(res.state != SystemState.IDLE)

        # 5. 执行决策
        if res.drain_audio:
            while self.audio.get_latest_event(block=False):
                pass

        if res.servo_action == "set_angles":
            dispatch_started = time.monotonic()
            self.servo.set_angles(yaw=res.target_angle, pitch=res.target_pitch_angle)
            self.state_machine.turn_start_mono += time.monotonic() - dispatch_started
        elif res.servo_action == "set_angle":
            self.servo.set_angle(res.target_angle)
        elif res.servo_action == "step":
            self.servo.step(res.delta_yaw, res.delta_pitch, period_s=self.controller.period_s)
        elif res.servo_action == "center":
            self.servo.set_angles(self.servo.startup_yaw, self.servo.startup_pitch)

    def run(self) -> int:
        """主循环执行体。"""
        if not self.start():
            return 1

        dt = 1.0 / self.main_loop_hz
        try:
            while self.running:
                t0 = time.monotonic()
                self.tick(t0)
                t1 = time.monotonic()
                sleep_dur = dt - (t1 - t0)
                if sleep_dur > 0:
                    time.sleep(sleep_dur)
        except KeyboardInterrupt:
            logger.info("接收到用户中断信号 (Ctrl+C)。")
        finally:
            self.stop()
        return 0


__all__ = ["PanTiltTrackerApp"]
