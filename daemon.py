"""FPP Live Follow daemon.

Runs as a systemd service on port 5001.
PHP web page and FPP command scripts talk to this via HTTP.

Trigger modes
─────────────
  always_on      — tracking runs whenever the daemon is running
  show_active    — FPP callbacks script calls /api/fpp_event on playlist start/stop
  command        — /api/start and /api/stop called by FPP playlist command scripts
  motion_sensor  — GPIO pin triggers tracking; auto-off after timeout

Servo control strategy
──────────────────────
  FPP's PCA9685 channel output stays enabled at all times.  The daemon never
  touches the I2C bus directly.  Instead, when tracking is active it writes
  per-channel override values into FPP's channel data buffer via the overlay
  range API (PUT /api/overlays/range/{channel}, proxied by Apache to fppd's
  internal API — see etc/apache2.site in the FPP repo). FPP applies those
  overrides every output frame on top of any sequence data, so the sequence
  continues animating all other channels while the daemon steers pan/tilt.
  When tracking stops the overlays are deleted and the sequence resumes control
  of pan/tilt immediately.
"""

import http.client
import collections
import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path

# ── Resolve shared Python core ────────────────────────────────────────────────
PLUGIN_DIR   = Path(__file__).parent
LIB_DIR      = PLUGIN_DIR / 'lib'
PROJECT_ROOT = PLUGIN_DIR.parent.parent  # works when inside the project tree

for search in (LIB_DIR, PROJECT_ROOT):
    if (search / 'core').exists():
        sys.path.insert(0, str(search))
        break

# ── Imports ───────────────────────────────────────────────────────────────────
import cv2
import yaml
from flask import Flask, Response, jsonify, request

from core.camera import Camera
from core.servo_controller import ServoController, ServoBackend, create_backend
from core.tracker import Tracker
from modes.live_tracking import LiveTrackingMode, _SERVO_DT

# ── Logging ───────────────────────────────────────────────────────────────────
# Mirror stdout/stderr into FPP's log directory so this always-on service's
# output shows up in FPP's log viewer and Support Zip, not just journalctl.

class _TeeStream:
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass

    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass


def _init_logging():
    log_dir = '/home/fpp/media/logs'
    try:
        with urllib.request.urlopen('http://localhost/api/settings/logDirectory',
                                     timeout=3) as resp:
            value = json.loads(resp.read()).get('value')
            if value:
                log_dir = value
    except Exception:
        pass  # fall back to the default above
    try:
        log_path = Path(log_dir) / 'plugin-fpp-live-follow.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, 'a', buffering=1)
        sys.stdout = _TeeStream(sys.stdout, log_file)
        sys.stderr = _TeeStream(sys.stderr, log_file)
    except Exception as exc:
        print(f'[LiveFollow] Could not open log file: {exc}')


_init_logging()

# ── Config ────────────────────────────────────────────────────────────────────
# Plugin-owned data lives under FPP's plugindata/ (PLUGIN_GUIDELINES §3.5),
# not loose in FPP's own config/ directory where it used to be.
MEDIA_DIR       = Path(os.environ.get('MEDIADIR', '/home/fpp/media'))
CFG_PATH        = MEDIA_DIR / 'plugindata' / 'fpp-live-follow' / 'config.json'
LEGACY_CFG_PATH = MEDIA_DIR / 'config' / 'animatronic_live_follow.json'
PORT            = 5001

DEFAULTS = {
    'trigger_mode':        'always_on',
    'motion_sensor_pin':   7,
    'motion_timeout_sec':  30,
    'camera_index':        0,
    'camera_width':        640,
    'camera_height':       480,
    'hardware_type':       'fpp_overlay',  # fpp_overlay | smbus2 | mock
    'pca9685_address':     '0x40',
    'pca9685_i2c_bus':     1,
    'pca9685_frequency':   50,
    'channel_pan':         0,
    'channel_tilt':        1,
    'servo_pan_min':       0,
    'servo_pan_max':       180,
    'servo_pan_center':    90,
    'servo_pan_speed':     200,   # degrees/sec at frame edge
    'servo_pan_invert':    False,
    'servo_tilt_min':      30,
    'servo_tilt_max':      150,
    'servo_tilt_center':   90,
    'servo_tilt_speed':    150,   # degrees/sec at frame edge
    'servo_tilt_invert':   False,
    'face_smoothing':         0.6,
    'deadzone_px':            25,
    'tracking_mode':          'face',   # face | body | face_or_body
    'follow_release_timeout': 1.5,
    # Optional third servo: a torso that turns toward the subject along with
    # the head pan.  -1 = no torso.  torso_follow is how much of the head's
    # pan offset from center the torso copies (0.5 = half, 1.0 = all of it).
    'channel_torso':          -1,
    'servo_torso_min':        0,
    'servo_torso_max':        180,
    'servo_torso_center':     90,
    'servo_torso_speed':      45,     # degrees/sec, slower than the head
    'servo_torso_invert':     False,
    'torso_follow':           0.5,
    # Where the camera is mounted.  'head': it turns with the head pan/tilt
    # (the original behaviour — the head turns until the subject is centred).
    # 'body': it is fixed to the torso or the scene, so turning the head does
    # not change the picture; the torso centres the subject instead and the
    # head aims at the subject by its position in the frame.
    'camera_mount':           'head',
    # 'body' mount only: how far (in servo degrees) the head turns from center
    # when the subject is at the left/right or top/bottom edge of the frame.
    'head_aim_pan':           40,
    'head_aim_tilt':          25,
    'camera_hfov':            70,
    # When the subject has been gone for follow_release_timeout (or tracking is
    # stopped while no sequence is playing), pan/tilt/torso glide back to FPP's
    # rest position (90 = the midpoint of each port's calibrated range, where
    # FPP's "Center" zero behaviour parks the servo) at this many degrees/sec,
    # and only then are the overlays released.  Avoids snapping back.
    'return_speed':           20,
}

def _migrate_legacy_cfg():
    """Move settings saved by versions before plugindata/ was used."""
    if CFG_PATH.exists() or not LEGACY_CFG_PATH.exists():
        return
    try:
        CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CFG_PATH.write_text(LEGACY_CFG_PATH.read_text())
        LEGACY_CFG_PATH.unlink()
        print(f'[LiveFollow] Moved settings from {LEGACY_CFG_PATH} to {CFG_PATH}.')
    except Exception as exc:
        print(f'[LiveFollow] Could not migrate legacy settings: {exc}')


def _load_cfg() -> dict:
    _migrate_legacy_cfg()
    if CFG_PATH.exists():
        try:
            return {**DEFAULTS, **json.loads(CFG_PATH.read_text())}
        except Exception:
            pass
    # Fall back to project config.yaml if available
    for search in (LIB_DIR, PROJECT_ROOT):
        yaml_path = search / 'config.yaml'
        if yaml_path.exists():
            try:
                raw = yaml.safe_load(yaml_path.read_text())
                merged = dict(DEFAULTS)
                merged['camera_index']    = raw.get('camera', {}).get('index', 0)
                merged['camera_width']    = raw.get('camera', {}).get('width', 640)
                merged['camera_height']   = raw.get('camera', {}).get('height', 480)
                merged['hardware_type']   = raw.get('hardware', {}).get('type', 'mock')
                merged['deadzone_px']     = raw.get('live_tracking', {}).get('deadzone_px', 25)
                pan  = raw.get('servos', {}).get('pan', {})
                tilt = raw.get('servos', {}).get('tilt', {})
                merged['servo_pan_min']   = pan.get('min_angle',    0)
                merged['servo_pan_max']   = pan.get('max_angle',  180)
                merged['servo_pan_center']= pan.get('center_angle', 90)
                merged['servo_pan_speed'] = pan.get('speed_limit',   8)
                merged['servo_tilt_min']  = tilt.get('min_angle',   30)
                merged['servo_tilt_max']  = tilt.get('max_angle',  150)
                merged['servo_tilt_center']= tilt.get('center_angle',90)
                merged['servo_tilt_speed']= tilt.get('speed_limit',  5)
                return merged
            except Exception:
                pass
    return dict(DEFAULTS)

def _save_cfg(cfg: dict):
    CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CFG_PATH.write_text(json.dumps(cfg, indent=2))

_CO_OTHER_API = 'http://localhost/api/channel/output/co-other'
_CO_PWM_API   = 'http://localhost/api/channel/output/co-pwm'


def _fetch_co_other_cfg() -> dict:
    """Read the co-other channel-output config through FPP's API rather than
    parsing co-other.json directly — the file's format isn't a stable contract
    across FPP releases, the API is."""
    with urllib.request.urlopen(_CO_OTHER_API, timeout=3) as resp:
        return json.loads(resp.read())


def _fetch_co_pwm_cfg() -> dict:
    """Read the Servos-tab (native PWM cape, e.g. K2-Pi-Servo) config."""
    with urllib.request.urlopen(_CO_PWM_API, timeout=3) as resp:
        return json.loads(resp.read())


# ── FPP overlay servo backend ─────────────────────────────────────────────────

def _fpp_center(p: dict, min_us: float, max_us: float) -> float:
    # fppd's own rule (PCA9685.cpp loadPortConfig): "center" if present, else
    # the integer midpoint.  fpp-servo-calibrator's _scCenter is NOT used by
    # fppd, so it must not be used for encoding either.
    if 'center' in p:
        return float(p['center'])
    return float((int(min_us) + int(max_us)) // 2)


def _read_servo_port_configs() -> list:
    """Build the port list for FppOverlayServoBackend.

    Order (indices are what channel_pan / channel_tilt store, and content.php
    builds the same list):
      1. every port of the first PCA9685 output on the PWM tab (co-other),
         so existing configs keep their indices;
      2. every Scaled Servo port of enabled Servos-tab outputs (co-pwm).
    """
    result = []
    try:
        cfg = _fetch_co_other_cfg()
        for out in cfg.get('channelOutputs', []):
            if out.get('type') != 'PCA9685':
                continue
            sc = out.get('startChannel', 1)
            for p in out.get('ports', []):
                # co-other dataType: 0/1 Scaled 8-bit, 2/3 Scaled 16-bit
                # (odd = reversed by fppd), 4/5 Absolute 8/16-bit.
                dt       = p.get('dataType', 0)
                is_16bit = dt in (2, 3, 5)
                min_us   = float(p.get('min', 1000))
                max_us   = float(p.get('max', 2000))
                result.append({
                    'source':            'co-other',
                    'fpp_start_channel': sc,
                    'is_16bit':   is_16bit,
                    'scaled':     dt in (0, 1, 2, 3),
                    'min_us':     min_us,
                    'center_us':  _fpp_center(p, min_us, max_us),
                    'max_us':     max_us,
                    # Historical angle mapping for PWM-tab ports; kept so
                    # existing min/max/center angle settings don't shift.
                    'angle_lo_us': 1000.0,
                    'angle_hi_us': 2000.0,
                })
                sc += 2 if is_16bit else 1
            break
    except Exception as exc:
        print(f'[LiveFollow] Could not read PWM-tab (co-other) ports: {exc}')

    try:
        cfg = _fetch_co_pwm_cfg()
        for out in cfg.get('channelOutputs', []):
            if not out.get('enabled', 0):
                continue
            for p in out.get('outputs', []):
                if p.get('type') != 'Servo' or p.get('dataType', 'Scaled') != 'Scaled':
                    continue
                min_us = float(p.get('min', 1000))
                max_us = float(p.get('max', 2000))
                result.append({
                    'source':            'co-pwm',
                    # co-pwm stores startChannel 0-based; the overlay API is 1-based.
                    'fpp_start_channel': int(p.get('startChannel', 0)) + 1,
                    'is_16bit':   bool(p.get('is16bit', 0)),
                    'scaled':     True,
                    'min_us':     min_us,
                    'center_us':  _fpp_center(p, min_us, max_us),
                    'max_us':     max_us,
                    # 0–180° spans the port's calibrated range, so the whole
                    # range set on the Servos tab / in the calibrator is reachable.
                    'angle_lo_us': min_us,
                    'angle_hi_us': max_us,
                })
    except Exception as exc:
        print(f'[LiveFollow] Could not read Servos-tab (co-pwm) ports: {exc}')
    return result


def _pulse_to_fpp_scaled(pulse_us: float, min_us: float, center_us: float,
                         max_us: float, is_16bit: bool) -> int:
    """Exact inverse of fppd's Scaled decode (PCA9685Port::readValue).

    16-bit: val >= 32768 → center + (val-32768) * (max-center+1) / 32768
            val <  32768 → min    +  val        * (center-min+1) / 32767
     8-bit: same with 128 / 128.  0 is reserved for the zero behavior.
    """
    half  = 32768 if is_16bit else 128
    below = 32767 if is_16bit else 128
    top   = 65535 if is_16bit else 255
    pulse_us = max(min_us, min(max_us, pulse_us))
    if pulse_us >= center_us:
        val = half + round((pulse_us - center_us) * half /
                           max(1.0, max_us - center_us + 1))
    else:
        val = round((pulse_us - min_us) * below /
                    max(1.0, center_us - min_us + 1))
    return max(1, min(top, val))


class FppOverlayServoBackend(ServoBackend):
    """Writes servo angles into FPP's channel buffer via the overlay range API.

    FPP keeps full ownership of the PCA9685 and I2C bus.  The daemon writes
    persistent per-channel overrides that FPP applies every output frame,
    merging them on top of the running sequence.  Calling delete_channels()
    removes those overrides so the sequence regains control instantly.
    """

    # FPP 16-bit SCALED format:  0=zeroBehavior, 1..32767 → min..center,
    #                            32768..65535 → center..max
    # FPP  8-bit SCALED format:  0=zeroBehavior, 1..127  → min..center,
    #                            128..255 → center..max

    def __init__(self, port_configs: list):
        self._ports = port_configs
        self._conn: http.client.HTTPConnection = None
        self._lock = threading.Lock()
        # Last byte written per overlay channel.  Only changed bytes are sent:
        # it halves the HTTP traffic and, since fppd can output a frame between
        # the high- and low-byte PUTs, avoids most torn 16-bit values (jitter).
        self._last: dict = {}
        self._warned_unsupported: set = set()

    # ── HTTP helper ───────────────────────────────────────────────────────────

    def _put(self, path: str, body: str):
        # Goes through Apache's documented proxy for fppd's local API
        # (see etc/apache2.site) rather than hitting port 32322 directly.
        with self._lock:
            try:
                if self._conn is None:
                    self._conn = http.client.HTTPConnection(
                        'localhost', 80, timeout=0.5)
                self._conn.request('PUT', f'/api{path}', body,
                                   {'Content-Type': 'application/json'})
                resp = self._conn.getresponse()
                resp.read()
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    # ── Angle → FPP scaled value ──────────────────────────────────────────────

    def _angle_to_fpp_val(self, angle: float, port: dict) -> int:
        lo, hi   = port['angle_lo_us'], port['angle_hi_us']
        pulse_us = lo + (float(angle) / 180.0) * (hi - lo)
        return _pulse_to_fpp_scaled(pulse_us, port['min_us'], port['center_us'],
                                    port['max_us'], port['is_16bit'])

    def _put_byte(self, fpp_ch: int, value: int):
        if self._last.get(fpp_ch) == value:
            return
        self._last[fpp_ch] = value
        self._put(f'/overlays/range/{fpp_ch}', f'{{"Value": {value}}}')

    # ── ServoBackend interface ────────────────────────────────────────────────

    def set_angle(self, channel: int, angle: float):
        if channel >= len(self._ports):
            return
        port = self._ports[channel]
        if not port['scaled']:
            if channel not in self._warned_unsupported:
                self._warned_unsupported.add(channel)
                print(f'[LiveFollow] WARNING: port {channel} uses an Absolute data '
                      'type; only Scaled ports are supported. Not moving it.')
            return
        fpp_val = self._angle_to_fpp_val(angle, port)
        fpp_ch  = port['fpp_start_channel']
        if port['is_16bit']:
            self._put_byte(fpp_ch,     (fpp_val >> 8) & 0xFF)
            self._put_byte(fpp_ch + 1, fpp_val & 0xFF)
        else:
            self._put_byte(fpp_ch, fpp_val)

    def delete_channels(self, pca9685_channels: list):
        """Remove overlay overrides for the given PCA9685 port numbers."""
        for ch in pca9685_channels:
            if ch >= len(self._ports):
                continue
            port   = self._ports[ch]
            fpp_ch = port['fpp_start_channel']
            self._last.pop(fpp_ch, None)
            self._put(f'/overlays/range/{fpp_ch}', '{"delete": true}')
            if port['is_16bit']:
                self._last.pop(fpp_ch + 1, None)
                self._put(f'/overlays/range/{fpp_ch + 1}', '{"delete": true}')

    def close(self):
        with self._lock:
            if self._conn:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


# ── FPP output check ──────────────────────────────────────────────────────────

def _check_fpp_servo_outputs():
    """Log warnings about FPP's servo outputs — never change them.

    The outputs' on/off state belongs to the user (and to fpp-servo-calibrator,
    which disables the PWM-tab PCA9685 while active and re-enables it itself,
    including after its own crash). Re-enabling it here overrode outputs the
    user disabled on purpose (fpp-live-follow#3).
    """
    try:
        pca_rows = [o for o in _fetch_co_other_cfg().get('channelOutputs', [])
                    if o.get('type') == 'PCA9685']
    except Exception:
        pca_rows = []
    try:
        native = [o for o in _fetch_co_pwm_cfg().get('channelOutputs', [])
                  if o.get('enabled', 0)
                  and any(p.get('type') == 'Servo' for p in o.get('outputs', []))]
    except Exception:
        native = []

    if native and any(o.get('enabled', 1) for o in pca_rows):
        # A PWM-tab PCA9685 row next to a native servo cape usually points at
        # the cape's own chip (K2-Pi-Servo: 0x40).  Two fppd drivers then
        # rewrite the same PCA9685 at different frequencies → servo stutter.
        print('[LiveFollow] WARNING: a PCA9685 output is enabled on the PWM tab '
              'while a native servo cape is configured on the Servos tab. If both '
              'drive the same chip the servos will stutter — disable the PWM-tab '
              'row; Live Follow uses the Servos-tab ports directly.')
    elif pca_rows and not native and not pca_rows[0].get('enabled', 1):
        print('[LiveFollow] WARNING: FPP PCA9685 output is disabled — '
              'servos will not move until it is enabled on the PWM tab.')


# ── Tracking config builder ───────────────────────────────────────────────────

def _torso_channel(cfg: dict) -> int:
    """PCA9685 port for the torso servo, or -1 when no torso is configured."""
    try:
        ch = int(cfg.get('channel_torso', -1))
    except (TypeError, ValueError):
        return -1
    if ch < 0 or ch in (cfg.get('channel_pan'), cfg.get('channel_tilt')):
        return -1
    return ch


def _build_tracking_config(cfg: dict) -> dict:
    tc = {
        'camera':  {'index': cfg['camera_index'],
                    'width': cfg['camera_width'],
                    'height': cfg['camera_height'], 'fps': 30},
        'hardware': {'type': cfg['hardware_type'],
                     'pca9685_address':   cfg['pca9685_address'],
                     'pca9685_frequency': cfg['pca9685_frequency'],
                     'channel_assignments': {'pan':  cfg['channel_pan'],
                                             'tilt': cfg['channel_tilt']}},
        'servos': {
            'pan':  {'min_angle':    cfg['servo_pan_min'],
                     'max_angle':    cfg['servo_pan_max'],
                     'center_angle': cfg['servo_pan_center'],
                     'speed_limit':  cfg['servo_pan_speed'],
                     'invert':       bool(cfg.get('servo_pan_invert', False))},
            'tilt': {'min_angle':    cfg['servo_tilt_min'],
                     'max_angle':    cfg['servo_tilt_max'],
                     'center_angle': cfg['servo_tilt_center'],
                     'speed_limit':  cfg['servo_tilt_speed'],
                     'invert':       bool(cfg.get('servo_tilt_invert', False))},
        },
        'live_tracking': {
            'deadzone_px':    cfg['deadzone_px'],
            'face_smoothing': cfg.get('face_smoothing', 0.25),
            'tracking_mode':  cfg.get('tracking_mode', 'face'),
            'camera_mount':   cfg.get('camera_mount', 'head'),
            'head_aim_pan':   float(cfg.get('head_aim_pan', 40)),
            'head_aim_tilt':  float(cfg.get('head_aim_tilt', 25)),
            'camera_hfov':    float(cfg.get('camera_hfov', 70)),
        },
    }
    torso_ch = _torso_channel(cfg)
    if torso_ch >= 0:
        tc['hardware']['channel_assignments']['torso'] = torso_ch
        tc['servos']['torso'] = {
            'min_angle':    cfg.get('servo_torso_min', 0),
            'max_angle':    cfg.get('servo_torso_max', 180),
            'center_angle': cfg.get('servo_torso_center', 90),
            'speed_limit':  cfg.get('servo_torso_speed', 45),
            'invert':       bool(cfg.get('servo_torso_invert', False)),
        }
    return tc


# ── Body-mounted camera tracking ─────────────────────────────────────────────

class BodyCamTrackingMode(LiveTrackingMode):
    """Tracking for a camera fixed to the torso (or the scene), not the head.

    The head cannot change what the camera sees, so a closed loop on the head
    would just drive it to its limits.  Instead:
      * torso (if configured): closed loop — turns until the subject is
        centred in the frame, at up to servo_torso_speed deg/sec;
      * head pan/tilt: aims at the subject from its position in the frame,
        center + head_aim x 2 x (position - 0.5), rate-limited by each
        servo's speed.  As the torso catches up the subject drifts to the
        middle of the frame and the head eases back to center.
    """

    # Mediapipe only produces ~5 detections/s on a Pi 4 and the picture is
    # already ~0.2 s old when it does.  Steering the torso at a rate taken from
    # that stale error keeps it turning after the person is centered, so it
    # overshoots and hunts left-right.  Instead, each new detection sets a
    # torso *position*: where the torso was when the frame was captured, plus
    # the person's angular offset in that frame.  Repeated frames then agree on
    # the same target and the torso settles instead of oscillating.
    _CAPTURE_LATENCY = 0.2   # s from frame capture to detection result (fallback)
    _SENSOR_LATENCY  = 0.05  # s from exposure to the frame being read
    _TORSO_GAIN      = 0.8   # <1: approach slightly under to avoid overshoot

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._torso_target = None
        self._torso_hist   = collections.deque(maxlen=60)   # (time, angle), ~2 s

    @staticmethod
    def _toward(cur: float, target: float, speed: float, lo: float, hi: float) -> float:
        step = max(-speed * _SERVO_DT, min(speed * _SERVO_DT, target - cur))
        return max(lo, min(hi, cur + step))

    def _torso_angle_at(self, t: float):
        best = None
        for ts, ang in self._torso_hist:
            if ts <= t:
                best = ang
            else:
                break
        if best is None:
            best = self._torso_hist[0][1] if self._torso_hist else None
        return best

    def _raw_subject_x(self, result):
        mode = self._cfg.get('live_tracking', {}).get('tracking_mode', 'face')
        if mode in ('face', 'face_or_body') and getattr(result, 'face_detected', False):
            return result.face_center_x
        if mode in ('body', 'face_or_body') and getattr(result, 'body_detected', False):
            return result.body_center_x
        return None

    def update(self, result):
        if not self._has_subject:
            self._torso_target = None
            self._torso_hist.clear()
        super().update(result)
        torso_cfg = self._cfg.get('servos', {}).get('torso')
        if not (self.active and torso_cfg):
            return
        fx = self._raw_subject_x(result)
        if fx is None:
            return
        lt_cfg   = self._cfg.get('live_tracking', {})
        deadzone = lt_cfg.get('deadzone_px', 25) / self._cfg.get('camera', {}).get('width', 640)
        err      = fx - 0.5
        frame_ts = getattr(self, 'frame_ts', None) or (time.time() - self._CAPTURE_LATENCY)
        ref      = self._torso_angle_at(frame_ts - self._SENSOR_LATENCY)
        if ref is None:
            ref = self._servos.get_angle('torso')
        if abs(err) <= deadzone:
            if self._torso_target is None:
                self._torso_target = ref
            return
        offset = err * float(lt_cfg.get('camera_hfov', 70)) * self._TORSO_GAIN
        if torso_cfg.get('invert', False):
            offset = -offset
        self._torso_target = max(torso_cfg.get('min_angle', 0),
                                 min(torso_cfg.get('max_angle', 180), ref + offset))

    def _step(self, sx: float, sy: float):
        lt_cfg     = self._cfg.get('live_tracking', {})
        servo_cfgs = self._cfg.get('servos', {})
        err_x, err_y = sx - 0.5, sy - 0.5
        # LiveTrackingMode.update() has already flipped sx/sy for the pan/tilt
        # invert settings.  Those belong to the head only.
        raw_err_x = -err_x if servo_cfgs.get('pan', {}).get('invert', False) else err_x
        self.last_frame_x = 0.5 + raw_err_x

        torso_cfg = servo_cfgs.get('torso')
        if torso_cfg:
            cur = self._servos.get_angle('torso')
            self._torso_hist.append((time.time(), cur))
            if self._torso_target is not None:
                self._servos.set_servo('torso', self._toward(
                    cur, self._torso_target, float(torso_cfg.get('speed_limit', 45)),
                    torso_cfg.get('min_angle', 0), torso_cfg.get('max_angle', 180)))

        for name, err, aim_key in (('pan', err_x, 'head_aim_pan'),
                                   ('tilt', err_y, 'head_aim_tilt')):
            cfg = servo_cfgs.get(name, {})
            target = (float(cfg.get('center_angle', 90))
                      + float(lt_cfg.get(aim_key, 30)) * 2.0 * err)
            self._servos.set_servo(name, self._toward(
                self._servos.get_angle(name), target,
                float(cfg.get('speed_limit', 150)),
                cfg.get('min_angle', 0), cfg.get('max_angle', 180)))


# ── Daemon state ──────────────────────────────────────────────────────────────

class LiveFollowDaemon:
    def __init__(self):
        self.cfg         = _load_cfg()
        self._lock       = threading.Lock()
        self._frame_lock = threading.Lock()
        self._latest_jpg = b''
        self._result     = None
        self._tracking   = False
        self._cam_running = False

        self._camera  = None
        self._tracker = None
        self._servos  = None
        self._mode    = None

        self._motion_timer: threading.Timer = None
        self._test_timer:   threading.Timer = None

        # sequence_follow state
        self._sequence_playing = False
        self._body_last_seen   = 0.0
        self._follow_active    = False
        self._body_in_frame    = False
        self._user_stopped     = False  # set by /api/stop; suppresses idle auto-restart

        # overlay release state — tracks whether pan/tilt overlays are live
        self._overlay_active   = False
        self._overlay_last_seen = 0.0

        if self.cfg.get('hardware_type') == 'fpp_overlay':
            _check_fpp_servo_outputs()

        self._fpp_poll_running = False
        self._poll_generation  = 0   # incremented on reload to stop stale threads

        self._start_components()
        self._start_camera_thread()
        self._apply_trigger_mode()
        threading.Thread(target=self._torso_loop, daemon=True,
                         name='torso-follow').start()
        self._homing = False          # gliding home after an explicit stop
        threading.Thread(target=self._home_loop, daemon=True,
                         name='glide-home').start()

    # ── Component management ─────────────────────────────────────────────────

    def _start_components(self):
        tc  = _build_tracking_config(self.cfg)
        hw  = tc['hardware']
        hw_type = hw.get('type', 'mock')

        if hw_type == 'fpp_overlay':
            port_configs = _read_servo_port_configs()
            if port_configs:
                backend = FppOverlayServoBackend(port_configs)
            else:
                print('[LiveFollow] No servo ports found on the PWM or Servos tab; using mock backend.')
                from core.servo_controller import MockServoBackend
                backend = MockServoBackend()
        else:
            try:
                backend = create_backend(hw)
            except Exception:
                from core.servo_controller import MockServoBackend
                backend = MockServoBackend()

        self._servos  = ServoController(backend, tc['servos'],
                                        hw['channel_assignments'])
        self._tracker = Tracker()
        cam_cfg = tc['camera']
        self._camera  = Camera(index=cam_cfg['index'],
                               width=cam_cfg['width'],
                               height=cam_cfg['height'])
        self._tracker.start(cam_cfg['width'], cam_cfg['height'])
        mode_cls = (BodyCamTrackingMode if self.cfg.get('camera_mount') == 'body'
                    else LiveTrackingMode)
        self._mode = mode_cls(self._servos, tc)

    def _stop_components(self):
        if self._tracker:
            self._tracker.stop()
        if self._camera:
            self._camera.stop()
        if self._servos:
            self._servos.close()

    # ── Camera thread ────────────────────────────────────────────────────────

    def _start_camera_thread(self):
        if not self._camera.start():
            print('[LiveFollow] Camera failed to open.')
            return
        try:
            self._camera._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        self._cam_running = True
        self._grab_cond   = threading.Condition()
        self._grab_frame  = None
        self._grab_ts     = 0.0
        self._cam_gen     = getattr(self, '_cam_gen', 0) + 1
        threading.Thread(target=self._grab_loop, args=(self._cam_gen,), daemon=True).start()
        threading.Thread(target=self._cam_loop, args=(self._cam_gen,), daemon=True).start()

    def _grab_loop(self, gen):
        # Read the camera as fast as it delivers and keep only the newest frame.
        # Detection runs far slower than the camera's 30 fps; reading one frame
        # per detection instead takes the oldest frame in the driver's queue,
        # which on a Pi 4 left the picture ~1.5-2 s behind real life.
        cam, cond = self._camera, self._grab_cond
        while self._cam_running and self._cam_gen == gen:
            ok, frame = cam.read()
            if not ok or frame is None:
                time.sleep(0.01)
                continue
            with cond:
                self._grab_frame = frame
                self._grab_ts    = time.time()
                cond.notify()

    def _cam_loop(self, gen):
        cond = self._grab_cond
        while self._cam_running and self._cam_gen == gen:
            with cond:
                while self._grab_frame is None and self._cam_running and self._cam_gen == gen:
                    cond.wait(0.5)
                if self._cam_gen != gen:
                    break
                frame, frame_ts = self._grab_frame, self._grab_ts
                self._grab_frame = None
            if frame is None:
                continue
            if self._mode is not None:
                self._mode.frame_ts = frame_ts
            result = self._tracker.process(frame)
            body_in_frame = self._is_body_in_frame(result)
            with self._lock:
                self._result = result
                self._body_in_frame = body_in_frame
                if self._tracking:
                    self._mode.update(result)
            if self.cfg.get('trigger_mode') == 'sequence_follow':
                self._update_follow_state(body_in_frame)
            if self._tracking:
                self._handle_overlay_release(body_in_frame)
            display = self._tracker.draw_overlay(frame.copy(), result)
            _, buf = cv2.imencode('.jpg', display, [cv2.IMWRITE_JPEG_QUALITY, 70])
            with self._frame_lock:
                self._latest_jpg = buf.tobytes()

    # ── Trigger mode bootstrap ───────────────────────────────────────────────

    def _apply_trigger_mode(self):
        mode = self.cfg.get('trigger_mode', 'always_on')
        if mode == 'always_on':
            self.start_tracking()
        elif mode == 'motion_sensor':
            self._setup_motion_sensor()
        elif mode in ('sequence_follow', 'show_active'):
            self._start_fpp_poll_thread()
        # 'command' mode: do nothing — tracking only starts on explicit command

    def _start_fpp_poll_thread(self):
        """Continuously poll FPP playback status for sequence_follow and show_active modes."""
        if self._fpp_poll_running:
            return
        self._fpp_poll_running = True
        my_gen = self._poll_generation
        def _loop():
            while self._fpp_poll_running and self._poll_generation == my_gen:
                try:
                    with urllib.request.urlopen(
                            'http://localhost/api/fppd/status', timeout=2) as r:
                        data = json.loads(r.read())
                    playing = data.get('status_name', 'idle').lower() in ('playing', 'testing')
                    was_playing = self._sequence_playing
                    self._sequence_playing = playing
                    mode = self.cfg.get('trigger_mode', 'always_on')
                    if mode == 'sequence_follow':
                        if playing and not was_playing:
                            # Sequence just started — hand control to FSEQ
                            self._follow_active = False
                            self.stop_tracking()
                        elif not playing and was_playing:
                            # Sequence stopped — resume free follow
                            self._follow_active = False
                            self.start_tracking()
                        elif not playing and not self._tracking and not self._user_stopped:
                            # Idle on startup — start free follow
                            self.start_tracking()
                    elif mode == 'show_active':
                        if playing and not was_playing:
                            self.start_tracking()
                        elif not playing and was_playing:
                            self.stop_tracking()
                except Exception:
                    pass
                time.sleep(3)
        threading.Thread(target=_loop, daemon=True, name='fpp-status-poll').start()

    # ── Torso follow ─────────────────────────────────────────────────────────

    def _overlay_channels(self) -> list:
        chans = [self.cfg['channel_pan'], self.cfg['channel_tilt']]
        torso_ch = _torso_channel(self.cfg)
        if torso_ch >= 0:
            chans.append(torso_ch)
        return chans

    def _torso_loop(self):
        """Turn the torso toward the subject at 30 Hz, following the head pan.

        Target = torso center + torso_follow x (head pan - head pan center).
        The head does the quick tracking; the torso eases after it, limited
        to servo_torso_speed degrees/sec.  Only runs while a subject is being
        tracked, so the torso's overlay can be released with pan and tilt.
        """
        dt = 1.0 / 30
        while True:
            time.sleep(dt)
            try:
                cfg    = self.cfg
                servos = self._servos
                if (not self._tracking or servos is None
                        or _torso_channel(cfg) < 0
                        or cfg.get('camera_mount') == 'body'):
                    continue   # body-mounted camera: BodyCamTrackingMode drives the torso
                if (isinstance(servos._backend, FppOverlayServoBackend)
                        and not self._overlay_active):
                    continue
                offset = servos.get_angle('pan') - float(cfg.get('servo_pan_center', 90))
                if cfg.get('servo_torso_invert', False):
                    offset = -offset
                follow = max(0.0, min(1.0, float(cfg.get('torso_follow', 0.5))))
                target = float(cfg.get('servo_torso_center', 90)) + follow * offset
                target = max(float(cfg.get('servo_torso_min', 0)),
                             min(float(cfg.get('servo_torso_max', 180)), target))
                cur  = servos.get_angle('torso')
                diff = target - cur
                if abs(diff) < 1.0:        # deadband: don't buzz the servo
                    continue
                max_step = float(cfg.get('servo_torso_speed', 45)) * dt
                step = max(-max_step, min(max_step, diff))
                servos.set_servo('torso', cur + step)
            except Exception:
                pass

    # ── Glide home ───────────────────────────────────────────────────────────

    _REST_ANGLE = 90.0   # FPP's zero-behaviour "Center" = midpoint = 90 here

    def _home_loop(self):
        """Ease pan/tilt/torso back to rest instead of snapping (30 Hz).

        Runs when the subject has been gone for follow_release_timeout while
        tracking, or after stop_tracking(glide=True).  Each servo moves toward
        90 at return_speed deg/sec; once all are there the FPP overlays are
        released, so FPP's own Center output matches where the servos already
        are and nothing jumps.  If a subject reappears mid-glide, tracking
        simply carries on from the current positions.
        """
        tick = 1.0 / 30
        last = time.time()
        while True:
            time.sleep(tick)
            now = time.time()
            # Overlay writes make each pass take longer than the sleep, so step
            # by the real elapsed time to keep the glide at return_speed.
            dt, last = min(0.2, now - last), now
            try:
                servos, mode = self._servos, self._mode
                if servos is None:
                    continue
                homing = self._homing
                if not homing and self._tracking and self._overlay_active:
                    timeout = float(self.cfg.get('follow_release_timeout', 1.5))
                    if (not getattr(mode, '_has_subject', False)
                            and time.time() - self._overlay_last_seen >= timeout):
                        homing = True
                if not homing:
                    continue
                speed = max(1.0, float(self.cfg.get('return_speed', 20)))
                done = True
                for name, cfg in servos._configs.items():
                    target = max(float(cfg.get('min_angle', 0)),
                                 min(float(cfg.get('max_angle', 180)), self._REST_ANGLE))
                    cur  = servos.get_angle(name)
                    diff = target - cur
                    if abs(diff) > 0.5:
                        servos.set_servo(name, cur + max(-speed * dt, min(speed * dt, diff)))
                        done = False
                    elif cur != target:
                        servos.set_servo(name, target)
                if done:
                    if isinstance(servos._backend, FppOverlayServoBackend):
                        servos._backend.delete_channels(self._overlay_channels())
                    self._overlay_active = False
                    self._homing = False
            except Exception:
                pass

    # ── Tracking control ─────────────────────────────────────────────────────

    def start_tracking(self):
        self._user_stopped = False
        self._homing = False
        with self._lock:
            if not self._tracking:
                self._mode.start()
                self._tracking = True
        self._overlay_active    = False
        self._overlay_last_seen = 0.0
        print('[LiveFollow] Tracking started.')

    def stop_tracking(self, glide: bool = True):
        """Stop tracking.  With no sequence playing the servos glide home and
        are released by _home_loop; when a sequence is playing (or glide is
        False) the overlays are released at once so the sequence takes over."""
        glide = glide and not self._sequence_playing and self._servos is not None
        with self._lock:
            if self._tracking:
                if glide:
                    # LiveTrackingMode.stop() minus its instant center_all()
                    self._mode.active = False
                    with self._mode._lock:
                        self._mode._has_subject = False
                else:
                    self._mode.stop()
                self._tracking = False
        if glide:
            self._homing = True
            print('[LiveFollow] Tracking stopped; gliding home.')
            return
        self._homing = False
        self._overlay_active = False
        # Remove pan/tilt/torso overlays so the sequence resumes control of those channels
        if self._servos and isinstance(self._servos._backend, FppOverlayServoBackend):
            self._servos._backend.delete_channels(self._overlay_channels())
        print('[LiveFollow] Tracking stopped.')

    def _handle_overlay_release(self, body_in_frame: bool):
        """Note when a subject was last in frame.

        _home_loop uses this: once no face/body has been seen for
        follow_release_timeout it glides the servos home and then releases the
        overlays, so the sequence resumes control without a jump.
        """
        if body_in_frame:
            self._overlay_active    = True
            self._overlay_last_seen = time.time()

    # ── Motion sensor ────────────────────────────────────────────────────────

    def _setup_motion_sensor(self):
        try:
            import RPi.GPIO as GPIO
            pin = int(self.cfg.get('motion_sensor_pin', 7))
            GPIO.setmode(GPIO.BCM)
            GPIO.setup(pin, GPIO.IN)
            GPIO.add_event_detect(pin, GPIO.RISING,
                                  callback=self._on_motion,
                                  bouncetime=500)
            print(f'[LiveFollow] Motion sensor on GPIO {pin}.')
        except Exception as exc:
            print(f'[LiveFollow] Motion sensor not available: {exc}')

    def _on_motion(self, channel):
        self.start_tracking()
        timeout = float(self.cfg.get('motion_timeout_sec', 30))
        if self._motion_timer:
            self._motion_timer.cancel()
        self._motion_timer = threading.Timer(timeout, self.stop_tracking)
        self._motion_timer.start()

    # ── sequence_follow helpers ──────────────────────────────────────────────

    def _is_body_in_frame(self, result) -> bool:
        if result is None:
            return False
        mode = self.cfg.get('tracking_mode', 'face')
        if mode == 'body':
            return bool(getattr(result, 'body_detected', result.face_detected))
        if mode == 'face_or_body':
            return bool(result.face_detected or getattr(result, 'body_detected', False))
        return bool(result.face_detected)

    def _update_follow_state(self, body_in_frame: bool):
        """Drive sequence_follow mode: take over pan/tilt on body detect, release on timeout."""
        now = time.time()
        if body_in_frame:
            self._body_last_seen = now
        if self._sequence_playing:
            if body_in_frame and not self._follow_active and not self._user_stopped:
                self._follow_active = True
                self.start_tracking()
            elif not body_in_frame and self._follow_active:
                timeout = float(self.cfg.get('follow_release_timeout', 1.5))
                if now - self._body_last_seen >= timeout:
                    self._follow_active = False
                    self.stop_tracking()
        # No sequence playing → free follow (tracking already on from startup / playlist_stop)

    # ── Status ───────────────────────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            r = self._result
            body_in_frame = self._body_in_frame
        return {
            'tracking':         self._tracking,
            'trigger_mode':     self.cfg.get('trigger_mode', 'always_on'),
            'face_detected':    bool(r and r.face_detected),
            'body_in_frame':    body_in_frame,
            'sequence_playing': self._sequence_playing,
            'follow_active':    self._follow_active,
            'pan':              self._servos.get_angle('pan')  if self._servos else 90,
            'tilt':             self._servos.get_angle('tilt') if self._servos else 90,
            'torso':            (self._servos.get_angle('torso')
                                 if self._servos and _torso_channel(self.cfg) >= 0 else None),
            # body-mount mode: subject's smoothed position across the frame,
            # 0 = left edge, 0.5 = centre, 1 = right edge (None until tracked)
            'subject_x':        getattr(self._mode, 'last_frame_x', None),
            'gliding_home':     bool(self._homing or (self._tracking and self._overlay_active
                                     and not getattr(self._mode, '_has_subject', True))),
            'head_yaw':         float(r.head_yaw)   if r else 0.0,
            'head_pitch':       float(r.head_pitch) if r else 0.0,
            'cam_running':      self._cam_running,
        }

    # ── MJPEG stream ─────────────────────────────────────────────────────────

    def mjpeg_frames(self):
        while True:
            with self._frame_lock:
                jpg = self._latest_jpg
            if jpg:
                yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'
                       + jpg + b'\r\n')
            time.sleep(0.033)

    def reload_config(self):
        self.cfg = _load_cfg()
        self.stop_tracking(glide=False)
        self._fpp_poll_running = False
        self._poll_generation += 1   # invalidates any running poll thread immediately
        self._cam_running = False
        time.sleep(0.2)
        self._stop_components()
        if self.cfg.get('hardware_type') == 'fpp_overlay':
            _check_fpp_servo_outputs()
        self._sequence_playing = False
        self._follow_active    = False
        self._body_last_seen   = 0.0
        self._start_components()
        self._start_camera_thread()
        self._apply_trigger_mode()


# ── Flask app ─────────────────────────────────────────────────────────────────

app    = Flask(__name__)
daemon = LiveFollowDaemon()


@app.route('/api/status')
def api_status():
    return jsonify(daemon.status())


@app.route('/api/start', methods=['POST'])
def api_start():
    daemon.start_tracking()
    return jsonify({'ok': True})


@app.route('/api/stop', methods=['POST'])
def api_stop():
    daemon._user_stopped = True
    daemon.stop_tracking()
    return jsonify({'ok': True})


@app.route('/api/test', methods=['POST'])
def api_test():
    """Start tracking for a short duration for verification; auto-stops after duration."""
    data = request.get_json(force=True, silent=True) or {}
    duration = float(data.get('duration', 5))
    if daemon._test_timer:
        daemon._test_timer.cancel()
    daemon.start_tracking()
    daemon._test_timer = threading.Timer(duration, daemon.stop_tracking)
    daemon._test_timer.start()
    return jsonify({'ok': True, 'duration': duration})


@app.route('/api/fpp_event', methods=['POST'])
def api_fpp_event():
    """Called by FPP callbacks (playlist start/stop) for instant response without waiting for poll."""
    data  = request.get_json(force=True, silent=True) or {}
    event = data.get('event', '')
    mode  = daemon.cfg.get('trigger_mode', 'always_on')
    if event == 'playlist_start':
        daemon._sequence_playing = True
        if mode == 'sequence_follow':
            daemon._follow_active = False
            daemon.stop_tracking()
        elif mode == 'show_active':
            daemon.start_tracking()
    elif event == 'playlist_stop':
        daemon._sequence_playing = False
        if mode == 'sequence_follow':
            daemon._follow_active = False
            daemon.start_tracking()
        elif mode == 'show_active':
            daemon.stop_tracking()
    return jsonify({'ok': True})


@app.route('/api/fpp_command', methods=['POST'])
def api_fpp_command():
    """Endpoint for FPP Command playlist items and scripts.

    Accepts JSON body: {"command": "start" | "stop" | "toggle"}
    Also accepts query-string: ?command=start

    Use this in FPP playlists via 'Run Script' items pointing to
    commands/start_tracking.sh or commands/stop_tracking.sh.
    """
    data = request.get_json(force=True, silent=True) or {}
    cmd  = data.get('command') or request.args.get('command', '').lower()
    if cmd == 'start':
        daemon.start_tracking()
    elif cmd == 'stop':
        daemon._user_stopped = True
        daemon.stop_tracking()
    elif cmd == 'toggle':
        if daemon._tracking:
            daemon._user_stopped = True
            daemon.stop_tracking()
        else:
            daemon.start_tracking()
    return jsonify({'ok': True, 'tracking': daemon._tracking})


@app.route('/api/config', methods=['GET'])
def api_get_config():
    return jsonify(daemon.cfg)


@app.route('/api/config', methods=['POST'])
def api_set_config():
    updates = request.get_json(force=True, silent=True) or {}
    daemon.cfg.update(updates)
    _save_cfg(daemon.cfg)
    daemon.reload_config()
    return jsonify({'ok': True})


@app.route('/stream')
def stream():
    return Response(daemon.mjpeg_frames(),
                    mimetype='multipart/x-mixed-replace; boundary=frame')


@app.route('/api/camera/release', methods=['POST'])
def api_cam_release():
    """Stop the camera thread so another daemon can claim the device."""
    daemon._cam_running = False
    time.sleep(0.15)
    if daemon._camera:
        daemon._camera.stop()
    return jsonify({'ok': True})


@app.route('/api/camera/restore', methods=['POST'])
def api_cam_restore():
    """Restart the camera thread after it was released."""
    if not daemon._cam_running:
        daemon._start_camera_thread()
    return jsonify({'ok': True, 'cam_running': daemon._cam_running})


if __name__ == '__main__':
    print(f'[LiveFollow] Daemon starting on port {PORT}')
    # Apache proxies /fpp-live-follow-api/ to this port (see fpp_install.sh);
    # bind to loopback only so it isn't directly reachable on the LAN,
    # bypassing whatever auth Apache adds in front of it.
    app.run(host='127.0.0.1', port=PORT, threaded=True)
