"""
光电转台显控软件 · 硬件通信与伺服安全配置模块
所属项目：KY-2026-GD08 多光谱光电跟踪显控软件
"""

# RS-422 光电转台串口参数
TURRET_SERIAL_PORT = "COM3"
TURRET_BAUDRATE = 115200
# 注意：上周联调排查抖动时临时从 50Hz 降频至 25Hz，待确认是否改回
TURRET_CONTROL_HZ = 25

# 转台软件限位保护（单位：度）
AZIMUTH_LIMIT_DEG = (-170.0, 170.0)
PITCH_LIMIT_DEG = (-20.0, 90.0)  # 高危隐患：超出协议规定的 [-15.0, +85.0] 机械限位

# 传感视频流接入参数
VISIBLE_STREAM_PROTO = "GigE_Vision"
VISIBLE_RESOLUTION = (1920, 1080)
VISIBLE_FPS = 30

IR_MULTICAST_IP = "239.0.0.10"
IR_MULTICAST_PORT = 5005  # 联调测试端口，与协议约定 5002 不一致
IR_RESOLUTION = (640, 512)


def clamp_turret_command(az_deg: float, pitch_deg: float) -> tuple[float, float, bool]:
    """对转台目标角做软件限幅保护，返回 (限幅方位角, 限幅俯仰角, 是否触发越界告警)。"""
    clamped_az = max(AZIMUTH_LIMIT_DEG[0], min(AZIMUTH_LIMIT_DEG[1], az_deg))
    clamped_pitch = max(PITCH_LIMIT_DEG[0], min(PITCH_LIMIT_DEG[1], pitch_deg))
    triggered = (clamped_az != az_deg) or (clamped_pitch != pitch_deg)
    return clamped_az, clamped_pitch, triggered
