"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import numpy as np

from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.modeld.constants import ModelConstants

LANE_WIDTH_DEFAULT = 3.6  # m
LANE_WIDTH_CLIP = (2.8, 4.5)  # m
LOOKAHEAD_TIME = 1.5  # s
MIN_LOOKAHEAD = 10.0  # m
MIN_SPEED = 5.0  # m/s
LINE_STD = (0.2, 0.6)
POINT_STD = 0.1
YIELD = (0.2, 0.45)
X_IDXS = np.array(ModelConstants.X_IDXS)

# ---- 车道三态 + 单线右偏（2026-11-15） ----
# 车道线坐标系 y+ 为右：ldw.py 里 index1(左线) 判据是 y > -(1.08+offset)、index2(右线) 是
# y < (1.08-offset)，只有「左线在负 y」才成立；实测 plan.position.y 与 modelV2.action.desiredCurvature
# 正相关 (corr=+0.93, n=4338)，与本机 curvature 正 = 右转一致。故靠右 = y 增大 = 正。
STATE_BOTH, STATE_SINGLE, STATE_LANELESS = 0, 1, 2
RIGHT_SIGN = 1.0
RIGHT_OFFSET_M = 0.20       # 单线 / 无线的目标右偏
RIGHT_MARGIN_M = 1.10       # 距右线保留的余量，仅作保险丝（2.8-4.5 m 车道内不生效）
ERR_HEADROOM_M = 0.05       # 输入误差限幅余量，保证 0.20 m 平衡点可达
BOTH_CLEAR_HI = 0.50        # 双线清晰门限（实测：双线 min(p) 5% 分位 0.528）
BOTH_CLEAR_LO = 0.35        # 双线全失门限（实测：单线 min(p) 99% 分位 0.342）
SINGLE_CONFIRM_S = 2.0      # 连续非双线多久才认定进入单线
BOTH_LATCH_S = 1.5          # 连续双线清晰多久才解除单线锁存
LANELESS_CONFIRM_S = 0.25   # 连续全失多久才认定进入无线
LANELESS_RESUME_S = 0.40    # 从无线恢复到有线的确认时间
BIAS_RAMP_S = 10.0          # 右偏爬升时间（0 -> 0.20 m）
BIAS_RISE_TC = 0.5
BIAS_RELEASE_TC = 0.3       # 双线恢复后归零的时间常数
LANELESS_HOLD_TIME = 1.2    # 无线时保持上一次拟合的时长
LANELESS_BIAS_RAMP_S = 3.0  # 无线分支里右偏的爬升时间（与 1.2 s 衰减包络叠加后峰值约 6 mm）
DAMP_T = 0.0                # 误差速率反馈（D 项）。默认关闭：真实 rlog 回放上它会放大抖动（符号翻转 2->11/72s），
                            # 仅作实验开关；打开前需闭环回放证据，不能靠开环推导。
CENTER_TC = 0.30            # 横向误差速率估计的滤波时间常数
RATE_CLAMP_M = 0.25         # D 项等效位移上限，挡住 model 曲率阶跃造成的尖峰
BLENDFUL_MAX_NUDGE = 0.0005
BLENDFUL_OPPOSE_TOL = 0.0004
BLENDFUL_OPPOSE_RATIO = 0.25
BLENDFUL_CONF_MIN = 0.10
BLENDFUL_CONF_FULL = 0.40


class Blendful:
  def __init__(self):
    self.lane_width = FirstOrderFilter(LANE_WIDTH_DEFAULT, 10.0, DT_MDL, initialized=False)
    # 单线时用模型对「缺失那一侧」的预测宽度做慢滤：4.5 m 宽路切进 2.8 m 单线时，
    # 只靠 min(lane_width, default) 会停在 1.80 半宽，实际是 1.40，车会多往右 0.37 m。
    self.width_single = FirstOrderFilter(LANE_WIDTH_DEFAULT, 3.0, DT_MDL)
    self.line_gone = FirstOrderFilter(np.zeros(2), 2.0, DT_MDL)
    self.line_probs_slow = FirstOrderFilter(np.zeros(2), 3.0, DT_MDL)
    self.line_probs = FirstOrderFilter(np.zeros(2), 0.5, DT_MDL)
    self.usual_offset = FirstOrderFilter(0.0, 10.0, DT_MDL, initialized=False)
    self.going_around = False
    self.since_turning = 0.0
    self.trust = 0.0
    self.line_trust = 0.0
    self.dk = 0.0  # delta kappa; difference between lane center and model plan
    self.l_prob = 0.0
    self.r_prob = 0.0
    self.model_curvature = 0.0
    self.smooth = 0.0  # smoothens lanelines below .53 lat accel
    self.curvature = 0.0
    # 三态与右偏状态
    self.mode = STATE_BOTH
    self.dwell_both = 0.0
    self.dwell_single = 0.0
    self.dwell_none = 0.0
    self.bias_time = 0.0
    self.bias = 0.0
    self.hw_conservative = LANE_WIDTH_DEFAULT / 2
    self.nudge_cap = BLENDFUL_MAX_NUDGE
    self.last_center_dk = 0.0
    self.last_bias_dk = 0.0
    self.hold_center_dk = 0.0
    self.hold_bias_dk = 0.0
    self.hold_expired = False
    self.lost_frames = 0
    # 无线分支需要的几何参数：即使上一帧是 BOTH（bias=0），丢了线也要能组合出右偏
    self.shift_now = 0.0
    self.bias_dk_per_m = 0.0
    self.laneless_cap = BLENDFUL_MAX_NUDGE
    self.err_filt = 0.0
    self.err_rate = 0.0
    self.err_initialized = False

  def _reset_mode(self) -> None:
    self.mode = STATE_BOTH
    self.dwell_both = self.dwell_single = self.dwell_none = 0.0
    self.bias_time = 0.0
    self.bias = 0.0
    self.lost_frames = 0
    self.last_center_dk = self.last_bias_dk = 0.0
    self.hold_center_dk = self.hold_bias_dk = 0.0
    self.hold_expired = False
    self.shift_now = 0.0
    self.bias_dk_per_m = 0.0
    self.laneless_cap = BLENDFUL_MAX_NUDGE
    self.err_initialized = False
    self.err_rate = 0.0
    self.width_single.x = LANE_WIDTH_DEFAULT

  def _update_mode(self, p_lane1: float, p_lane2: float) -> None:
    """三态判定 + 时间去抖。p_lane1/p_lane2 必须是模型原始概率，不能用 line_probs 滤波值。"""
    both = min(p_lane1, p_lane2) > BOTH_CLEAR_HI
    none = max(p_lane1, p_lane2) < BOTH_CLEAR_LO
    single = not both and not none
    self.dwell_both = self.dwell_both + DT_MDL if both else 0.0
    self.dwell_single = self.dwell_single + DT_MDL if single else 0.0
    self.dwell_none = self.dwell_none + DT_MDL if none else 0.0

    if self.mode == STATE_BOTH:
      if self.dwell_none > LANELESS_CONFIRM_S:
        self.mode = STATE_LANELESS
      elif self.dwell_single > SINGLE_CONFIRM_S:
        self.mode = STATE_SINGLE
    elif self.mode == STATE_SINGLE:
      if self.dwell_none > LANELESS_CONFIRM_S:
        self.mode = STATE_LANELESS
      elif self.dwell_both > BOTH_LATCH_S:
        self.mode = STATE_BOTH
    else:  # STATE_LANELESS
      if self.dwell_both > LANELESS_RESUME_S:
        self.mode = STATE_BOTH
      elif self.dwell_single > LANELESS_RESUME_S:
        self.mode = STATE_SINGLE
    if self.mode != STATE_LANELESS:
      # 回到 BOTH/SINGLE 后从零重建，窗口状态不带出来
      self.hold_expired = False
      self.lost_frames = 0

  def _update_bias(self, shift: float) -> None:
    # 只累加「连续单线」时间：离开单线（双线恢复或丢线）就清零。
    # 如果像旧版那样在 LANELESS 里冻结而不清零，几次单线会跨间隙累加，几十秒后
    # 就会锁在满额 0.20 m，之后每次单线一闪都带着整幅偏置出现/消失，就是 0.2 m 摆动。
    # 实测：冻结版 41 次退出单线里 39 次带着 >15 cm；清零版中位 2.5 cm、90% 14 cm。
    if self.mode == STATE_SINGLE:
      self.bias_time += DT_MDL
    else:
      self.bias_time = 0.0
    ramp = float(np.clip(self.bias_time / BIAS_RAMP_S, 0.0, 1.0))
    target = RIGHT_SIGN * shift * ramp
    tc = BIAS_RISE_TC if target > self.bias else BIAS_RELEASE_TC
    self.bias += (target - self.bias) * DT_MDL / (tc + DT_MDL)

  def _hold(self) -> float:
    """无线：沿用最后一次「中心 + 右偏」的拟合值，超时归零。

    双线突然全失时 bias=0、last_bias_dk 也是 0，单靠冻结会输出 0 —— 那等于「无线不靠右」。
    这里用丢线时保存下来的几何系数（bias_dk_per_m × shift）从丢线时刻起按
    LANELESS_BIAS_RAMP_S 补一个右偏，同时乘上保持窗内的线性衰减包络（1 - t/HOLD）：
    峰值约 2 cm 等效位移、1.2 s 末精确归零，入口出口都连续，路口不会额外向右拉。
    cap 也必须切到单线预算：BOTH 的 0.0005 会把这段保持直接夹掉。
    """
    if self.lost_frames == 0:
      self.hold_center_dk = self.last_center_dk
      self.hold_bias_dk = self.last_bias_dk
      # 计时从「丢线那一帧」起算，而不是从进入 LANELESS 起算：中间还有 LANELESS_CONFIRM_S
      # 的确认 dwell，否则实际归还时间会变成 0.25 + 1.2 = 1.45 s。
      self.lost_frames = max(0, int(round(self.dwell_none / DT_MDL)) - 1)
    self.lost_frames += 1
    t = self.lost_frames * DT_MDL
    self.nudge_cap = self.laneless_cap if self.laneless_cap > 0.0 else BLENDFUL_MAX_NUDGE
    self.hold_expired = t >= LANELESS_HOLD_TIME - 1e-9
    if self.hold_expired:
      self.trust = 0.0
      self.dk = 0.0
      return 0.0
    ramp = float(np.clip(t / LANELESS_BIAS_RAMP_S, 0.0, 1.0))
    grow = RIGHT_SIGN * self.shift_now * self.bias_dk_per_m * ramp
    # 保持窗内线性衰减到 0：出口不再有阶跃，且整段等效位移只有 ~1 cm（路口不额外拉右）
    env = float(np.clip(1.0 - t / LANELESS_HOLD_TIME, 0.0, 1.0))
    base = grow if abs(grow) > abs(self.hold_bias_dk) else self.hold_bias_dk
    bias_part = base * env
    self.last_bias_dk = float(bias_part)
    self.dk = float(np.clip(self.hold_center_dk + bias_part, -self.nudge_cap, self.nudge_cap))
    return self.dk

  def update(self, model_output: dict[str, np.ndarray], v_ego: float, active: bool, model_curvature: float, enabled: bool = True) -> float:
    self.l_prob = self.r_prob = 0.0
    self.model_curvature = model_curvature
    if not enabled:
      if self.curvature or self.trust:
        self.__init__()
      return 0.0
    # 换模型护栏：不同模型 bundle（c210m / chestnut / 第三方）的输出规格可能不一致
    # （概率宽度、点数、缺字段）。Blendful 只是可选叠加项，规格不符就整体不介入并清空状态，
    # 绝不让它把 modeld 主循环带崩 —— modeld 挂了横控就全没了，比画龙严重一个量级。
    try:
      ll = model_output['lane_lines']
      pr = model_output['lane_lines_prob']
      st = model_output['lane_lines_stds']
      plan = model_output['plan']
      ok = (ll.ndim == 4 and ll.shape[0] == 1 and ll.shape[1] == 4
            and ll.shape[2] == len(X_IDXS) and ll.shape[3] == 2
            and st.ndim == 4 and st.shape[0] == 1 and st.shape[1] == 4
            and st.shape[2] == len(X_IDXS)
            and pr.ndim == 2 and pr.shape[0] == 1 and pr.shape[1] >= 8
            and plan.ndim == 3 and plan.shape[0] == 1 and plan.shape[2] >= 2)
    except Exception:
      ok = False
    if not ok:
      # 结构不符：只关闭 Blendful，modeld 必须继续跑（modeld 挂了横控全失，比画龙严重一个量级）
      self.trust = self.line_trust = 0.0
      self.smooth = self.curvature = self.dk = 0.0
      self.l_prob = self.r_prob = 0.0
      self._reset_mode()
      return 0.0
    fading = not active or v_ego < MIN_SPEED
    if fading:
      self.trust = self.line_trust = 0.0
      self.usual_offset.initialized = False
      self.lane_width.initialized = False
      self.going_around = False
      self._reset_mode()
    try:
      target = 0.0 if fading else self._target(model_output, v_ego, model_curvature)
    except (KeyError, IndexError, TypeError, ValueError):
      # 只吞「模型输出结构不符」这一类异常；逻辑错误（AttributeError 等）照常抛出，
      # 免得把控制问题伪装成换模型问题。
      self.__init__()
      return 0.0
    if self.hold_expired:
      # 1.2 s 保持窗结束：立即交还模型。不能只让 target=0，否则 smooth 与 build/release
      # 的拖尾会把这个值再吐约 3 s，契约上就没有「1.2 s 归还」。
      self.dk = self.smooth = self.curvature = 0.0
      return 0.0
    target = self.smooth = self.smooth + (target - self.smooth) * DT_MDL / (DT_MDL + np.interp(abs(model_curvature) * v_ego ** 2, [0.18, 0.53], [0.5, 0.0]))
    build = 0.5 / max(v_ego, 1.0) ** 2 * DT_MDL  # jerk over 1 second
    release = (0.5 if fading else 2.0) / max(v_ego, 1.0) ** 2 * DT_MDL  # lets go fast, but past zero it builds like any other pull
    k = self.curvature
    self.curvature = float(np.clip(target, max(k - release, -build) if k > 0 else k - build, min(k + release, build) if k < 0 else k + build))
    return self.curvature

  def _target(self, model_output: dict[str, np.ndarray], v_ego: float, model_curvature: float) -> float:
    lookahead = max(v_ego * LOOKAHEAD_TIME, MIN_LOOKAHEAD)
    lines = model_output['lane_lines'][0, :, :, 0]
    stds = model_output['lane_lines_stds'][0, :, :, 0]

    # 模式判定必须用原始概率：line_probs 被 std 衰减，弯道里必然偏低，不能当模式依据
    raw_prob = model_output['lane_lines_prob'][0, 1::2][1:3]
    self._update_mode(float(raw_prob[0]), float(raw_prob[1]))
    # 单线：用模型预测的「缺失侧」位置补一个宽度先验，慢滤后再取最小值，避免沿用上一段宽路
    w_pred = float(np.interp(lookahead, X_IDXS, lines[2]) - np.interp(lookahead, X_IDXS, lines[1]))
    if self.mode == STATE_SINGLE:
      self.width_single.update(float(np.clip(w_pred, *LANE_WIDTH_CLIP)))
    self.hw_conservative = min(self.lane_width.x, self.width_single.x, LANE_WIDTH_DEFAULT) / 2
    shift = min(RIGHT_OFFSET_M, max(0.05, self.hw_conservative - RIGHT_MARGIN_M))
    self._update_bias(shift)

    # 无线必须在 lane_trust<=0 早退之前处理，且不走 apply() 的置信度门
    if self.mode == STATE_LANELESS:
      return self._hold()
    self.lost_frames = 0

    lone_weight = np.interp(abs(model_curvature) * v_ego ** 2, [0.18, 0.53], [0.5, 1.0])  # 0.5 on straights, 1.0 in curves
    probs = self.line_probs.update(model_output['lane_lines_prob'][0, 1::2][1:3])
    absent = (probs < 0.3) & (lone_weight > 0.5)
    gone = self.line_gone.update((model_output['lane_lines_prob'][0, 1::2][1:3] < 0.3).astype(float))
    missing = np.where(absent, 1.0, gone)
    dropping = bool(np.any((probs < 0.6 * self.line_probs_slow.update(model_output['lane_lines_prob'][0, 1::2][1:3])) & ~absent))
    l_prob = float(probs[0] * np.interp(np.interp(0.5 * lookahead, X_IDXS, stds[1]), LINE_STD, [1.0, 0.0]))
    r_prob = float(probs[1] * np.interp(np.interp(0.5 * lookahead, X_IDXS, stds[2]), LINE_STD, [1.0, 0.0]))
    self.l_prob, self.r_prob = l_prob, r_prob
    # one line steadily on its own still centers at lone_weight. a line that is disappearing gives control back to laneless
    if missing[1] > 0.8 and l_prob > 0.5:
      lane_trust = l_prob * lone_weight
    elif missing[0] > 0.8 and r_prob > 0.5:
      lane_trust = r_prob * lone_weight
    elif dropping:
      lane_trust = min(l_prob, r_prob)
    else:
      lane_trust = l_prob + r_prob - l_prob * r_prob
    if lone_weight > 0.5 and lane_trust < self.line_trust:
      lane_trust = self.line_trust + (lane_trust - self.line_trust) * DT_MDL / (lone_weight - 0.5 + DT_MDL)
    self.line_trust = lane_trust
    if lane_trust <= 0.0:
      self.trust = 0.0
      return 0.0
    if l_prob + r_prob <= 0.0:  # keep the last fit while trust lets go
      self.trust = min(self.trust, lane_trust)
      return float(self.trust * self.dk)

    win = (X_IDXS >= 0.5 * lookahead) & (X_IDXS <= 1.5 * lookahead)
    x = X_IDXS[win]
    # 单线时必须用保守宽度：单线不会走下面的双线宽度更新，直接用 lane_width.x 会沿用上一段
    # 宽路（比如 4.5 m）残留的半宽，center 会被推偏 0.4 m 量级。
    half_width = self.hw_conservative
    if l_prob * r_prob > 0.5:
      width = np.interp(lookahead, X_IDXS, lines[2]) - np.interp(lookahead, X_IDXS, lines[1])
      self.lane_width.update(float(np.clip(width, *LANE_WIDTH_CLIP)))
      half_width = np.clip(lines[2, win] - lines[1, win], *LANE_WIDTH_CLIP) / 2
    l_var = stds[1, win] ** 2 / max(l_prob, 1e-4)
    r_var = stds[2, win] ** 2 / max(r_prob, 1e-4)
    center = (r_var * (lines[1, win] + half_width) + l_var * (lines[2, win] - half_width)) / (l_var + r_var)
    weight = 1.0 / (l_var * r_var / (l_var + r_var) + POINT_STD ** 2)

    # Fit curvature to place the plant in center: e ~ dk x^2 / 2
    # 限的是输入误差而不是输出曲率：输出被 cap 锁死会让平衡点不可达、只能持续漂移
    plan_x = np.interp(x, model_output['plan'][0, :, 0], model_output['plan'][0, :, 1])
    plan_share = np.interp(abs(model_curvature) * lookahead ** 2 / 2, [0.5, 2.0], [0.3, 0.5])  # blending up to 50% plan with action during sharp curvature
    target_y = (1 - plan_share) * model_curvature * x ** 2 / 2 + plan_share * plan_x
    bias = self.bias if self.mode != STATE_BOTH else 0.0
    w_x2 = np.sum(weight * x ** 2)
    w_x4 = np.sum(weight * x ** 4)
    # 误差速率反馈（D 项）。dk=2e/x^2 在无阻尼双积分 plant 上是边缘稳定，任何执行滞后都会
    # 把它推成极限环（实测 ±2 m、周期 ~6.7 s）；这里用横向误差的滤波速率补上阻尼。
    # 必须对「加权误差」求导，不能对绝对车道中心 c_mean 求导：c_mean 里含道路曲率、车道线采样
    # 和 plan 的变化，入弯本身就会激励到这一项。
    e_mean = float(np.sum(weight * (center + bias - target_y)) / np.sum(weight))
    if not self.err_initialized:
      self.err_filt = e_mean
      self.err_initialized = True
    self.err_rate = (e_mean - self.err_filt) / CENTER_TC
    self.err_filt += (e_mean - self.err_filt) * DT_MDL / (CENTER_TC + DT_MDL)
    rate_term = float(np.clip(DAMP_T * self.err_rate, -RATE_CLAMP_M, RATE_CLAMP_M))
    cap_single = 1.2 * 2.0 * (RIGHT_OFFSET_M + ERR_HEADROOM_M) * w_x2 / w_x4
    self.shift_now = float(shift)
    self.bias_dk_per_m = float(2.0 * w_x2 / w_x4)
    self.laneless_cap = float(cap_single)
    if self.mode == STATE_BOTH:
      err = np.clip(center + rate_term - target_y, -1.0, 1.0)
      self.nudge_cap = BLENDFUL_MAX_NUDGE
    else:
      e_max = RIGHT_OFFSET_M + ERR_HEADROOM_M
      err = np.clip(center + bias + rate_term - target_y, -e_max, e_max)
      self.nudge_cap = cap_single
    # 中心分量与右偏分量必须分开算：无线保持时要分别冻结，不能拿总 dk 冒充右偏
    dk_center = 2.0 * np.sum(weight * (err - bias) * x ** 2) / w_x4
    dk_bias = 2.0 * bias * w_x2 / w_x4
    dk_raw = float(np.clip(dk_center + dk_bias, -self.nudge_cap, self.nudge_cap))
    dk = dk_raw

    # A model planning to end up further from its usual spot in the lane than the plant is now is likely going around something
    hw_now = np.clip(lines[2, 0] - lines[1, 0], *LANE_WIDTH_CLIP) / 2 if l_prob * r_prob > 0.5 else self.hw_conservative
    center_now = (l_prob * (lines[1, 0] + hw_now) + r_prob * (lines[2, 0] - hw_now)) / (l_prob + r_prob)
    plan_y = np.interp(lookahead, model_output['plan'][0, :, 0], model_output['plan'][0, :, 1])
    offset = plan_y - np.interp(lookahead, x, center)
    if min(gone) > 0.5:  # both lines gone: turns, intersections, relearn ideal model position
      self.usual_offset.initialized = False
    usual = self.usual_offset.x if self.usual_offset.initialized else offset
    swerve = abs(offset - usual) - 0.25 * abs(model_curvature) * lookahead ** 2 / 2
    away = swerve - abs(-center_now - usual)
    lane_curvature = 2.0 * np.polyfit(x, center, 2)[0]
    inside_curve = abs(lane_curvature) * lookahead ** 2 / 2 > 0.1 and (offset - usual) * lane_curvature > 0
    self.since_turning = 0.0 if abs(model_curvature) * lookahead ** 2 / 2 > 0.5 else self.since_turning + DT_MDL
    if inside_curve:
      self.going_around = False
    elif away > YIELD[0] and self.since_turning > 2.0:
      self.going_around = True
    elif swerve < YIELD[0] / 2:
      self.going_around = False
    self.usual_offset.update_alpha(20.0 if self.going_around else 10.0)
    self.usual_offset.update(offset)

    if inside_curve:
      lane_trust *= np.interp(abs(offset) - abs(center_now) - 0.25 * abs(model_curvature) * lookahead ** 2 / 2, (0.5, 1.0), [1.0, 0.0])
    else:
      lane_trust *= np.interp(swerve, (YIELD[0] / 2, YIELD[0]), [1.0, 0.0]) if self.going_around else np.interp(away, YIELD, [1.0, 0.0])

    if lane_trust < self.trust:
      dk = float(np.clip(dk, min(self.dk, 0.0), max(self.dk, 0.0)))
    self.trust = lane_trust if lane_trust < self.trust else self.trust + (lane_trust - self.trust) * DT_MDL / (1.5 + DT_MDL)
    scale = dk / dk_raw if abs(dk_raw) > 1e-12 else 0.0
    self.last_center_dk = float(self.trust * dk_center * scale)
    self.last_bias_dk = float(self.trust * dk_bias * scale)
    self.dk = dk
    return float(self.trust * dk)

  def apply(self, nudge: float, requested_curvature: float) -> float:
    """把 dk 增量落到最终曲率上：置信度缩放 + 反向抑制 + cap。"""
    if abs(nudge) < 1e-9:
      return 0.0
    if self.mode == STATE_LANELESS:
      if self.hold_expired:
        return 0.0
      # 保持值在生成时已按 trust 缩放，这里不再过置信度门
      return float(np.clip(nudge, -self.nudge_cap, self.nudge_cap))
    if self.trust <= 0.05:
      return 0.0
    both = self.mode == STATE_BOTH
    conf = min(self.l_prob, self.r_prob) if both else max(self.l_prob, self.r_prob)
    if conf < BLENDFUL_CONF_MIN:
      return 0.0
    out = nudge * min(1.0, conf / BLENDFUL_CONF_FULL)
    if both and out * requested_curvature < 0.0:
      limit = max(BLENDFUL_OPPOSE_TOL, BLENDFUL_OPPOSE_RATIO * abs(requested_curvature))
      if abs(out) > limit:
        return 0.0
    return float(np.clip(out, -self.nudge_cap, self.nudge_cap))
