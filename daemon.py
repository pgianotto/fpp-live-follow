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
from modes.live_tracking import LiveTrackingMode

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

def _build_tracking_config(cfg: dict) -> dict:
    return {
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
        },
    }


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
        self._mode = LiveTrackingMode(self._servos, tc)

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

    # ── Tracking control ─────────────────────────────────────────────────────

    def start_tracking(self):
        self._user_stopped = False
        with self._lock:
            if not self._tracking:
                self._mode.start()
                self._tracking = True
        self._overlay_active    = False
        self._overlay_last_seen = 0.0
        print('[LiveFollow] Tracking started.')

    def stop_tracking(self):
        with self._lock:
            if self._tracking:
                self._mode.stop()
                self._tracking = False
        self._overlay_active = False
        # Remove pan/tilt overlays so the sequence resumes control of those channels
        if self._servos and isinstance(self._servos._backend, FppOverlayServoBackend):
            pan_ch  = self.cfg['channel_pan']
            tilt_ch = self.cfg['channel_tilt']
            self._servos._backend.delete_channels([pan_ch, tilt_ch])
        print('[LiveFollow] Tracking stopped.')

    def _handle_overlay_release(self, body_in_frame: bool):
        """Delete pan/tilt overlays when no face/body has been seen for the release timeout.

        While a subject is in frame the servo loop writes overlays continuously.
        When the subject leaves the last overlay value would otherwise freeze the
        servos; this method cleans them up so the sequence resumes control.
        """
        if not isinstance(self._servos._backend, FppOverlayServoBackend):
            return
        now = time.time()
        if body_in_frame:
            self._overlay_active    = True
            self._overlay_last_seen = now
        elif self._overlay_active:
            timeout = float(self.cfg.get('follow_release_timeout', 1.5))
            if now - self._overlay_last_seen >= timeout:
                self._overlay_active = False
                self._servos._backend.delete_channels(
                    [self.cfg['channel_pan'], self.cfg['channel_tilt']]
                )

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
        self.stop_tracking()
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
