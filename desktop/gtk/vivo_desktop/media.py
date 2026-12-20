"""Native GTK media surfaces and the bounded private media socket transport."""
import collections
import fcntl
import json
import os
import queue
import re
import select
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('Gst', '1.0')
gi.require_version('GstVideo', '1.0')
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gst, GstVideo, Gtk

Gst.init(None)
RECORD_LIMIT = 16 * 1024 * 1024


class FramedRecords:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        records = []
        while len(self.buffer) >= 5:
            kind, size = struct.unpack_from('!BI', self.buffer)
            limit = {1: 65536, 2: RECORD_LIMIT, 3: 65536, 4: 524288}.get(kind, -1)
            if size > limit:
                raise ValueError('Invalid phone media response.')
            if len(self.buffer) < size + 5:
                break
            records.append((kind, bytes(self.buffer[5:5 + size])))
            del self.buffer[:5 + size]
        return records


def picture_point(x, y, area_width, area_height, width, height, clamp=False):
    if min(area_width, area_height, width, height) <= 0:
        return None
    scale = min(area_width / width, area_height / height)
    left, top = (area_width - width * scale) / 2, (area_height - height * scale) / 2
    x, y = (x - left) / scale, (y - top) / scale
    if not clamp and not (0 <= x < width and 0 <= y < height):
        return None
    return min(width - 1, max(0, int(x + 1e-7))), min(height - 1, max(0, int(y + 1e-7)))


# Touchpad deltas arrive in pixels; keep one step near a short finger move.
SURFACE_SCROLL_PIXELS = 28


def scroll_ticks(dx, dy, remainder, limit=4):
    remainder[0] -= dx
    remainder[1] -= dy
    ticks = []
    while len(ticks) < limit and (abs(remainder[0]) >= 1 or abs(remainder[1]) >= 1):
        horizontal = 0 if abs(remainder[0]) < 1 else (1 if remainder[0] > 0 else -1)
        vertical = 0 if abs(remainder[1]) < 1 else (1 if remainder[1] > 0 else -1)
        remainder[0] -= horizontal
        remainder[1] -= vertical
        ticks.append((horizontal, vertical))
    return ticks


def pinch_points(cx, cy, scale, width, height):
    scale = min(4.0, max(0.25, float(scale)))
    half = max(12.0, min(width, height) * 0.08 * scale)
    left = (min(width - 1, max(0, int(round(cx - half)))), min(height - 1, max(0, int(round(cy)))))
    right = (min(width - 1, max(0, int(round(cx + half)))), min(height - 1, max(0, int(round(cy)))))
    if left == right:
        right = (min(width - 1, left[0] + 1), left[1])
        left = (max(0, right[0] - 1), right[1])
    return left, right


def _push(source, data):
    buffer = Gst.Buffer.new_allocate(None, len(data), None)
    buffer.fill(0, data)
    result = source.emit('push-buffer', buffer)
    if result not in (Gst.FlowReturn.OK, Gst.FlowReturn.FLUSHING):
        raise RuntimeError('Cannot decode phone media.')


def _appsrc(source, caps):
    source.set_property('caps', Gst.Caps.from_string(caps))
    source.set_property('is-live', True)
    source.set_property('do-timestamp', True)
    source.set_property('format', Gst.Format.TIME)
    source.set_property('max-bytes', 4 * 1024 * 1024)
    source.set_property('max-buffers', 8)
    # Preserve compressed reference pictures; overload stops rather than corrupts the stream.
    source.set_property('block', False)


class VideoPipeline:
    def __init__(self, picture, status, geometry_changed=None, force_fallback=False):
        self.picture, self.status = picture, status
        self.geometry_changed = geometry_changed
        self.geometry = (0, 0)
        self.decoded_frames = 0
        self.closed = False
        self.pending = None
        self.pending_idle = False
        self.lock = threading.Lock()
        self.webcam = None
        self.webcam_pad = None
        self.native_sink = None if force_fallback else Gst.ElementFactory.find('gtk4paintablesink')
        sink_description = 'gtk4paintablesink name=preview sync=false async=false' if self.native_sink else 'appsink name=preview sync=false async=false emit-signals=true max-buffers=1 drop=true caps=video/x-raw,format=RGB'
        self.pipeline = Gst.parse_launch(
            'appsrc name=source ! h264parse config-interval=-1 ! avdec_h264 max-threads=2 ! '
            'tee name=decoded decoded. ! queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream ! '
            'valve name=visible drop-mode=transform-to-gap ! videoconvert ! ' + sink_description)
        self.source = self.pipeline.get_by_name('source')
        _appsrc(self.source, 'video/x-h264,stream-format=byte-stream,alignment=au')
        self.tee = self.pipeline.get_by_name('decoded')
        self.valve = self.pipeline.get_by_name('visible')
        self.sink = self.pipeline.get_by_name('preview')
        if self.native_sink:
            self.picture.set_paintable(self.sink.get_property('paintable'))
        else:
            self.sink.connect('new-sample', self._sample)
        self.tee.get_static_pad('sink').add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._caps)
        self.tee.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, self._decoded)
        self.bus = self.pipeline.get_bus()
        self.bus.add_signal_watch()
        self.bus_handler = self.bus.connect('message::error', self._error)
        self.pipeline.set_state(Gst.State.PLAYING)

    def _decoded(self, pad, probe):
        self.decoded_frames += 1
        return Gst.PadProbeReturn.OK

    def _caps(self, pad, probe):
        event = probe.get_event()
        if event.type == Gst.EventType.CAPS:
            caps = event.parse_caps().get_structure(0)
            width, height = caps.get_value('width'), caps.get_value('height')
            if width <= 0 or height <= 0 or width > 4096 or height > 4096 or width * height > 16 * 1024 * 1024:
                GLib.idle_add(self.status, 'Phone video dimensions are unsupported.')
                return Gst.PadProbeReturn.DROP
            self.geometry = (width, height)
            if self.geometry_changed:
                GLib.idle_add(self._geometry_idle, width, height)
        return Gst.PadProbeReturn.OK

    def _geometry_idle(self, width, height):
        if not self.closed:
            self.geometry_changed(width, height)
        return False

    def _sample(self, sink):
        sample = sink.emit('pull-sample')
        if not sample or self.closed:
            return Gst.FlowReturn.OK
        info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
        if not info or info.width > 4096 or info.height > 4096:
            return Gst.FlowReturn.ERROR
        buffer = sample.get_buffer()
        ok, mapped = buffer.map(Gst.MapFlags.READ)
        if ok:
            data = bytes(mapped.data)
            buffer.unmap(mapped)
            with self.lock:
                self.pending = (info.width, info.height, info.stride[0], data)
                if not self.pending_idle:
                    self.pending_idle = True
                    GLib.idle_add(self._present)
        return Gst.FlowReturn.OK

    def _present(self):
        with self.lock:
            frame, self.pending = self.pending, None
            self.pending_idle = False
        if frame and not self.closed:
            width, height, stride, data = frame
            texture = Gdk.MemoryTexture.new(width, height, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(data), stride)
            self.picture.set_paintable(texture)
        return False

    def _error(self, bus, message):
        if self.closed:
            return
        if self.webcam and (message.src == self.webcam or message.src.has_as_ancestor(self.webcam)):
            self.set_webcam('')
            self.status('Camera live · webcam device unavailable')
        else:
            self.status('Cannot decode phone video. Stop and retry.')

    def push(self, body):
        if self.source.get_property('current-level-bytes') > 8 * 1024 * 1024:
            raise RuntimeError('Phone video decoder is overloaded. Stop and retry.')
        _push(self.source, body)

    def set_preview(self, visible):
        self.valve.set_property('drop', not visible)
        self.picture.set_visible(visible)

    def set_webcam(self, path):
        if self.webcam:
            self.webcam.set_state(Gst.State.NULL)
            self.tee.release_request_pad(self.webcam_pad)
            self.pipeline.remove(self.webcam)
            self.webcam, self.webcam_pad = None, None
        if not path:
            return
        if not re.fullmatch(r'/dev/video[0-9]{1,3}', path):
            raise ValueError('Choose a /dev/video webcam loopback device.')
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            capability = bytearray(104)
            fcntl.ioctl(fd, 0x80685600, capability)
            if bytes(capability[:16]).split(b'\0')[0] not in (b'v4l2loopback', b'v4l2 loopback'):
                raise ValueError('The webcam device is not a virtual loopback camera.')
        finally:
            os.close(fd)
        branch = Gst.parse_bin_from_description(
            'queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream ! '
            'videoconvert ! videoscale ! video/x-raw,format=YUY2,width=1280,height=720 ! '
            'v4l2sink name=webcam sync=false async=false', True)
        branch.get_by_name('webcam').set_property('device', path)
        self.pipeline.add(branch)
        pad = self.tee.request_pad_simple('src_%u')
        if pad.link(branch.get_static_pad('sink')) != Gst.PadLinkReturn.OK:
            self.tee.release_request_pad(pad)
            self.pipeline.remove(branch)
            raise RuntimeError('Cannot connect the virtual webcam.')
        self.webcam, self.webcam_pad = branch, pad
        branch.sync_state_with_parent()

    def close(self):
        self.closed = True
        self.pipeline.set_state(Gst.State.NULL)
        self.bus.disconnect(self.bus_handler)
        self.bus.remove_signal_watch()
        with self.lock:
            self.pending = None


class PhoneAudio:
    """Publish a virtual source only after the phone yields valid decoded PCM."""
    def __init__(self):
        self.closed = threading.Event()
        self.pcm = queue.Queue(maxsize=4)
        self.processes = []
        self.status = 'Waiting for phone microphone audio…'
        self.active = False
        self.pipeline = Gst.parse_launch(
            'appsrc name=source ! aacparse ! avdec_aac ! audioconvert ! audioresample ! '
            'audio/x-raw,format=S16LE,rate=48000,channels=1,layout=interleaved ! '
            'appsink name=pcm emit-signals=true sync=false max-buffers=4 drop=true')
        self.source = self.pipeline.get_by_name('source')
        _appsrc(self.source, 'audio/mpeg,mpegversion=4,stream-format=adts')
        self.pipeline.get_by_name('pcm').connect('new-sample', self._sample)
        self.pipeline.set_state(Gst.State.PLAYING)
        self.thread = threading.Thread(target=self._publish, daemon=True)
        self.thread.start()

    def _sample(self, sink):
        sample = sink.emit('pull-sample')
        if sample and not self.closed.is_set():
            data = sample.get_buffer().extract_dup(0, sample.get_buffer().get_size())
            if data and len(data) <= 65536:
                try:
                    self.pcm.put_nowait(data)
                except queue.Full:
                    pass
        return Gst.FlowReturn.OK

    def push(self, data):
        # Each private record contains complete ADTS packets, never arbitrary AAC bytes.
        offset = 0
        while offset < len(data):
            part = data[offset:]
            if len(part) < 7 or part[0] != 255 or part[1] & 0xf6 != 0xf0 or (part[2] >> 2) & 15 >= 13:
                raise ValueError('Phone microphone audio is unavailable.')
            size = ((part[3] & 3) << 11) | (part[4] << 3) | (part[5] >> 5)
            if size <= (7 if part[1] & 1 else 9) or size > len(part):
                raise ValueError('Phone microphone audio is unavailable.')
            offset += size
        if data:
            _push(self.source, data)

    def _publish(self):
        try:
            while not self.closed.is_set():
                try:
                    data = self.pcm.get(timeout=.1)
                except queue.Empty:
                    continue
                if not self.processes:
                    loop, cat = shutil.which('pw-loopback'), shutil.which('pw-cat')
                    if not loop or not cat:
                        raise RuntimeError('Install PipeWire tools to share phone microphone audio.')
                    name = 'vivo-phone-' + uuid.uuid4().hex
                    process = subprocess.Popen([loop, '-n', name, '-c', '1', '-m', 'MONO', '-l', '10',
                        '-i', '{ node.name = ' + name + '-input node.description = "Vivo Phone Microphone Input" media.class = Audio/Sink node.virtual = true node.autoconnect = false }',
                        '-o', '{ node.name = ' + name + '-source node.description = "Vivo Phone Microphone" media.class = Audio/Source node.virtual = true node.autoconnect = false }'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.processes.append(process)
                    if self.closed.wait(.2) or process.poll() is not None:
                        raise RuntimeError('Cannot create the PipeWire microphone source.')
                    feed = subprocess.Popen([cat, '--playback', '--raw', '--target', name + '-input', '--rate', '48000', '--channels', '1', '--format', 's16', '--latency', '20ms', '-'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0)
                    self.processes.append(feed)
                    os.set_blocking(feed.stdin.fileno(), False)
                    self.active = True
                    self.status = 'Microphone: Vivo Phone Microphone'
                feed = self.processes[-1]
                if feed.poll() is not None:
                    raise RuntimeError('Phone microphone audio is unavailable.')
                if select.select([], [feed.stdin], [], .02)[1]:
                    # Keep latency bounded; discard unwritten audio rather than queueing seconds.
                    os.write(feed.stdin.fileno(), data)
        except (OSError, RuntimeError) as error:
            self.status = str(error)
        finally:
            self.active = False
            for process in reversed(self.processes):
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=.5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=.5)

    def close(self):
        self.closed.set()
        self.pipeline.set_state(Gst.State.NULL)


class MediaSession:
    def __init__(self, backend, decoder, status, mode='screen', facing='rear', quality='720p', microphone=False):
        self.backend, self.decoder, self.status_callback = backend, decoder, status
        self.mode, self.quality = mode, quality
        self.init = {'source': mode}
        if mode == 'camera':
            self.init.update(facing=facing, quality=quality)
            if microphone:
                self.init['microphone'] = True
        self.microphone = microphone
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.outgoing = collections.deque()
        self.sock = None
        self.message = None
        self.audio = None
        self.started = time.monotonic()
        self.error = False

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def send(self, event):
        if self.closed.is_set():
            return
        data = json.dumps(event, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
        if len(data) > 8192:
            return
        move = event.get('kind') == 'pointer' and event.get('action') == 'move'
        with self.lock:
            if move and self.outgoing and self.outgoing[-1][1]:
                self.outgoing[-1] = (data, True)
            elif len(self.outgoing) < 64:
                self.outgoing.append((data, move))
            else:
                self.closed.set()
                self._status('Phone input is overloaded. Stop and retry.', True)

    def _status(self, text, error=False):
        if self.error and not error:
            return
        self.error = self.error or error
        if text != self.message:
            self.message = text
            GLib.idle_add(self._status_idle, text)

    def _status_idle(self, text):
        self.status_callback(text)
        return False

    def _live_status(self):
        text = 'Live'
        if self.microphone:
            text += ' · ' + (self.audio.status if self.audio else 'Phone microphone unavailable on this connection.')
            if self.audio and not self.audio.active and time.monotonic() - self.started > 10:
                text = 'Live · No microphone audio received from the phone. Webcam sharing continues.'
        self._status(text)

    def _run(self):
        try:
            if self.microphone:
                self.audio = PhoneAudio()
            sock = socket.socket(socket.AF_UNIX)
            self.sock = sock
            sock.settimeout(3)
            sock.connect(str(self.backend.media_socket))
            sock.sendall(json.dumps(self.init, separators=(',', ':')).encode() + b'\n')
            sock.settimeout(.05)
            self._status('Waiting for phone permission and video…')
            parser = FramedRecords()
            quality_sent = False
            last_data = time.monotonic()
            video = False
            while not self.closed.is_set():
                with self.lock:
                    outgoing = list(self.outgoing)
                    self.outgoing.clear()
                for data, _ in outgoing:
                    sock.sendall(data)
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    if video:
                        self._live_status()
                    if time.monotonic() - last_data > 60:
                        raise RuntimeError('Phone video timed out. Stop and retry.')
                    continue
                if not data:
                    break
                last_data = time.monotonic()
                for kind, body in parser.feed(data):
                    if kind == 2:
                        self.decoder.push(body)
                        video = True
                        self._live_status()
                    elif kind == 4:
                        if self.audio:
                            try:
                                self.audio.push(body)
                            except ValueError:
                                self.audio.close()
                                self.audio = None
                    else:
                        info = json.loads(body)
                        if not isinstance(info, dict):
                            raise ValueError('Invalid phone media response.')
                        if kind == 1:
                            if info.get('microphone_available') is False and self.audio:
                                self.audio.close()
                                self.audio = None
                            if not quality_sent and self.mode in ('screen', 'desktop') and info.get('video_width', 0) > 0 and info.get('video_height', 0) > 0:
                                self.send({'kind':'quality', 'quality':self.quality})
                                quality_sent = True
                        if info.get('error'):
                            self._status(str(info['error'])[:240], True)
                        elif 'denied' in str(info.get('stage', '')):
                            self._status('Phone permission denied. Approve it on the phone and retry.', True)
                        elif any(word in str(info.get('stage', '')) for word in ('error', 'failed')):
                            self._status('Phone media stopped. Check the phone and retry.', True)
                        elif info.get('stage') == 'permission_wait':
                            self._status('Approve screen or camera access on the phone.')
                        elif info.get('stage') == 'starting':
                            self._status('Starting phone video…')
            self._status('Preview stopped.' if self.closed.is_set() else 'Phone media disconnected.')
        except (OSError, ValueError, RuntimeError, GLib.Error) as error:
            if not self.closed.is_set():
                self._status(str(error)[:240] if isinstance(error, (ValueError, RuntimeError)) else 'Phone media service unavailable. Reconnect and retry.', True)
        finally:
            self.closed.set()
            if self.sock:
                self.sock.close()
            if self.audio:
                self.audio.close()
            self.decoder.close()

    def stop(self):
        self.closed.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _button(icon, label, callback):
    button = Gtk.Button.new_from_icon_name(icon)
    button.set_tooltip_text(label)
    button.update_property([Gtk.AccessibleProperty.LABEL], [label])
    button.add_css_class('flat')
    button.connect('clicked', callback)
    return button


class MirrorPicture(Gtk.Picture):
    """Keep window measurements independent of the decoder's full resolution."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.fitted_size = (360, 780)

    def do_measure(self, orientation, for_size):
        size = self.fitted_size[0 if orientation == Gtk.Orientation.HORIZONTAL else 1]
        return size, size, -1, -1

    def fit(self, width, height):
        if self.fitted_size != (width, height):
            self.fitted_size = (width, height)
            self.queue_resize()


class MediaPanel(Gtk.Box):
    def __init__(self, backend, mode='camera'):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.backend, self.mode = backend, mode
        self.session = None
        self.decoder = None
        self.connected = False
        self.pressed = False
        self.point = None
        self.origin = (0, 0)
        self.hover = None
        self.scroll_remainder = [0.0, 0.0]
        self.pinching = False
        self.pinch = None
        self.screen_quality = '720p'
        interactive = mode in ('screen', 'desktop')
        picture_type = MirrorPicture if mode == 'screen' else Gtk.Picture
        self.picture = picture_type(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN, hexpand=True, vexpand=True)
        self.geometry_changed = None
        self.picture.set_focusable(interactive)
        self.picture.update_property([Gtk.AccessibleProperty.LABEL], ['Live phone desktop. Tap, swipe or type.' if mode == 'desktop' else 'Live phone screen. Tap, swipe or type.' if mode == 'screen' else 'Live phone camera'])
        self.frame = Gtk.AspectFrame(ratio=2880 / 1620 if mode == 'desktop' else 720 / 1560 if mode == 'screen' else 16 / 9, obey_child=False, hexpand=True, vexpand=True)
        self.frame.set_child(self.picture)
        self.frame.add_css_class('phone-screen' if interactive else 'camera-preview')
        self.frame.set_overflow(Gtk.Overflow.HIDDEN)
        self.status = Gtk.Label(label='Connect the phone to start.', xalign=0, wrap=True)
        self.status.add_css_class('dim-label')
        self.status.add_css_class('caption')
        if mode == 'camera':
            row = Gtk.Box(spacing=8)
            self.source = Gtk.DropDown.new_from_strings(['Rear camera', 'Front camera'])
            self.source.set_hexpand(True)
            self.source.connect('notify::selected', self._source_changed)
            row.append(self.source)
            self.start_button = Gtk.Button(label='Start camera')
            self.start_button.add_css_class('suggested-action')
            self.start_button.connect('clicked', lambda *_: self.start())
            row.append(self.start_button)
            self.stop_button = Gtk.Button(label='Stop')
            self.stop_button.connect('clicked', lambda *_: self.stop())
            row.append(self.stop_button)
            self.append(row)
            quality_row = Gtk.Box(spacing=8)
            quality_row.append(Gtk.Label(label='Camera quality', xalign=0, hexpand=True))
            self.quality = Gtk.DropDown.new_from_strings(['720p · Low latency', '1080p'])
            quality_row.append(self.quality)
            self.append(quality_row)
        self.append(self.frame)
        if mode == 'camera':
            self.preview_toggle = Gtk.CheckButton(label='Show camera preview', active=True)
            self.preview_toggle.connect('toggled', self._preview_changed)
            self.append(self.preview_toggle)
            row = Gtk.Box(spacing=8)
            self.webcam = Gtk.CheckButton(label='Use as webcam')
            self.webcam.connect('toggled', self._webcam_changed)
            row.append(self.webcam)
            self.device = Gtk.Entry(text='/dev/video10', hexpand=True)
            self.device.set_tooltip_text('Virtual webcam output device')
            row.append(self.device)
            self.append(row)
            self.microphone = Gtk.CheckButton(label='Share phone microphone')
            self.microphone.set_tooltip_text('Creates Vivo Phone Microphone only when the phone supplies microphone audio.')
            self.append(self.microphone)
        else:
            self._input_controllers()
            if mode == 'screen':
                row = Gtk.Box(homogeneous=True, spacing=12)
                for icon, label, code in [('view-list-symbolic', 'Recents', 187), ('go-home-symbolic', 'Home', 3), ('go-previous-symbolic', 'Back', 4)]:
                    row.append(_button(icon, label, lambda button, key=code: self._navigate(key)))
                self.append(row)
        self.append(self.status)
        self.set_connected(False)

    def _set_status(self, text):
        self.status.set_text(text)
        self.status.set_visible(self.mode not in ('screen', 'desktop') or text != 'Live')
        self.status.set_tooltip_text(text)
        self._update_controls()
        return False

    def _update_controls(self):
        active = bool(self.session and not self.session.closed.is_set())
        if self.mode == 'camera':
            self.start_button.set_sensitive(self.connected and not active)
            self.stop_button.set_sensitive(active)
            self.quality.set_sensitive(not active)
            self.microphone.set_sensitive(not active)
            self.device.set_sensitive(not active and self.webcam.get_active())

    def set_connected(self, connected):
        self.connected = connected
        if not connected:
            self.stop()
        self._update_controls()

    def start(self):
        if not self.connected or self.session and not self.session.closed.is_set():
            return
        try:
            self.decoder = VideoPipeline(self.picture, self._set_status, self._geometry)
        except (GLib.Error, RuntimeError) as error:
            self._set_status('Video decoder unavailable. Install the GStreamer H.264 and GTK plugins.')
            return
        camera = self.mode == 'camera'
        if camera:
            self.decoder.set_preview(self.preview_toggle.get_active())
            self._webcam_changed()
        session = MediaSession(self.backend, self.decoder, lambda text: self._session_status(session, text), self.mode,
            'front' if camera and self.source.get_selected() == 1 else 'rear',
            ('1080p' if self.quality.get_selected() == 1 else '720p') if camera else self.screen_quality,
            camera and self.microphone.get_active())
        self.session = session
        session.start()
        self._update_controls()

    def stop(self):
        self._release()
        if self.session:
            self.session.stop()
            self.session = None
        self.decoder = None
        self.picture.set_paintable(None)
        self._set_status('Preview stopped.' if self.connected else 'Connect the phone to start.')
        self._update_controls()

    def _session_status(self, session, text):
        if self.session is session:
            self._set_status(text)

    def _geometry(self, width, height):
        self.frame.set_ratio(width / height)
        if self.geometry_changed:
            self.geometry_changed(width, height)

    def _source_changed(self, *_):
        if self.session:
            self.session.send({'kind':'camera', 'facing':'front' if self.source.get_selected() else 'rear'})

    def _preview_changed(self, *_):
        visible = self.preview_toggle.get_active()
        self.frame.set_visible(visible)
        if self.decoder:
            self.decoder.set_preview(visible)

    def _webcam_changed(self, *_):
        if self.decoder:
            try:
                self.decoder.set_webcam(self.device.get_text() if self.webcam.get_active() else '')
            except (OSError, ValueError, RuntimeError, GLib.Error):
                self._set_status('Camera live · webcam device unavailable. Choose a v4l2loopback device.')
        self._update_controls()

    def set_quality(self, quality):
        if quality in ('480p', '720p', '1080p', 'auto'):
            self.screen_quality = quality
            if self.session:
                self.session.quality = quality
                self.session.send({'kind':'quality', 'quality':quality})

    def _send(self, event):
        if self.connected and self.mode in ('screen', 'desktop') and self.session:
            self.session.send(event)

    def _navigate(self, code):
        self._send({'kind':'key', 'action':'down', 'keycode':code})
        self._send({'kind':'key', 'action':'up', 'keycode':code})
        self.picture.grab_focus()

    def _position(self, x, y, clamp=False):
        width, height = self.decoder.geometry if self.decoder else (0, 0)
        return picture_point(x, y, self.picture.get_width(), self.picture.get_height(), width, height, clamp)

    def _pointer(self, action, point):
        width, height = self.decoder.geometry
        self._send({'kind':'pointer', 'action':action, 'buttons':1, 'x':point[0], 'y':point[1], 'width':width, 'height':height})

    def _drag_begin(self, gesture, x, y):
        if self.pinching:
            return
        point = self._position(x, y)
        if point is None or not self.session:
            return
        self.picture.grab_focus()
        self.origin = (x, y)
        self.point, self.pressed = point, True
        self._pointer('down', point)

    def _drag_update(self, gesture, x, y):
        if self.pressed:
            self.point = self._position(self.origin[0] + x, self.origin[1] + y, True)
            if self.point:
                self._pointer('move', self.point)

    def _release(self, *_):
        if self.pinching:
            self._pinch_end()
        if self.pressed and self.decoder and self.point:
            self._pointer('up', self.point)
        self.pressed = False

    def _event_point(self, event=None, clamp=False):
        if event is not None:
            ok, x, y = event.get_position()
            if ok:
                self.hover = (x, y)
                point = self._position(x, y, clamp)
                if point:
                    return point
        if self.hover:
            return self._position(*self.hover, clamp)
        return None

    def _scroll(self, controller, dx, dy):
        point = self._event_point(controller.get_current_event())
        if not point or not self.decoder:
            return False
        width, height = self.decoder.geometry
        if controller.get_unit() == Gdk.ScrollUnit.SURFACE:
            dx, dy = dx / SURFACE_SCROLL_PIXELS, dy / SURFACE_SCROLL_PIXELS
        for horizontal, vertical in scroll_ticks(dx, dy, self.scroll_remainder):
            self._send({'kind':'scroll', 'x':point[0], 'y':point[1], 'width':width, 'height':height,
                'hscroll':horizontal, 'vscroll':vertical})
        return True

    def _send_touch(self, action, index, points):
        if not self.decoder:
            return
        width, height = self.decoder.geometry
        self._send({'kind':'touch', 'action':action, 'index':index, 'width':width, 'height':height,
            'points':[{'id':i, 'x':point[0], 'y':point[1]} for i, point in enumerate(points)]})

    def _pinch_start(self, x, y):
        point = self._position(x, y, True)
        if point is None or not self.session or not self.decoder:
            return False
        if self.pressed:
            self.pressed = False
            if self.point:
                self._pointer('up', self.point)
        self.picture.grab_focus()
        width, height = self.decoder.geometry
        left, right = pinch_points(point[0], point[1], 1.0, width, height)
        self.pinching = True
        self.pinch = {'center': point, 'width': width, 'height': height, 'left': left, 'right': right}
        self._send_touch('down', 0, [left])
        self._send_touch('pointer-down', 1, [left, right])
        return True

    def _pinch_update(self, scale):
        if not self.pinch:
            return
        center, width, height = self.pinch['center'], self.pinch['width'], self.pinch['height']
        left, right = pinch_points(center[0], center[1], scale, width, height)
        self.pinch['left'], self.pinch['right'] = left, right
        self._send_touch('move', 0, [left, right])

    def _pinch_end(self):
        pinch = self.pinch
        self.pinch = None
        self.pinching = False
        if pinch:
            self._send_touch('pointer-up', 1, [pinch['left'], pinch['right']])
            self._send_touch('up', 0, [pinch['left']])

    def _legacy(self, controller, event=None):
        # PyGObject passes None for the event argument; read the live event from the controller.
        if event is None:
            event = controller.get_current_event()
        if event is None or event.get_event_type() != Gdk.EventType.TOUCHPAD_PINCH:
            return False
        phase = event.get_gesture_phase()
        if phase == Gdk.TouchpadGesturePhase.BEGIN:
            ok, x, y = event.get_position()
            return bool(ok and self._pinch_start(x, y))
        if not self.pinching:
            return False
        if phase == Gdk.TouchpadGesturePhase.UPDATE:
            self._pinch_update(event.get_pinch_scale())
            return True
        if phase in (Gdk.TouchpadGesturePhase.END, Gdk.TouchpadGesturePhase.CANCEL):
            self._pinch_end()
            return True
        return False

    def _zoom_begin(self, gesture, *_):
        ok, x, y = gesture.get_bounding_box_center()
        if ok:
            self._pinch_start(x, y)

    def _commit(self, context, text):
        text = text.replace('\r', '\n')
        if text and all(ord(char) >= 32 or char == '\n' for char in text) and len(text.encode()) <= 4096:
            self._send({'kind':'text', 'text':text})

    def _key(self, controller, keyval, keycode, state):
        if keyval == Gdk.KEY_Escape:
            self._navigate(4)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._commit(None, '\n')
            return True
        return False

    def _input_controllers(self):
        drag = Gtk.GestureDrag(button=1)
        drag.connect('drag-begin', self._drag_begin)
        drag.connect('drag-update', self._drag_update)
        drag.connect('drag-end', lambda gesture, x, y: (self._drag_update(gesture, x, y), self._release()))
        drag.connect('cancel', self._release)
        self.picture.add_controller(drag)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', lambda controller, x, y: setattr(self, 'hover', (x, y)))
        self.picture.add_controller(motion)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect('scroll', self._scroll)
        self.picture.add_controller(scroll)
        zoom = Gtk.GestureZoom()
        zoom.connect('begin', self._zoom_begin)
        zoom.connect('scale-changed', lambda gesture, scale: self._pinch_update(scale))
        zoom.connect('end', lambda gesture, sequence: self._pinch_end())
        zoom.connect('cancel', lambda gesture, sequence: self._pinch_end())
        self.picture.add_controller(zoom)
        legacy = Gtk.EventControllerLegacy()
        legacy.connect('event', self._legacy)
        self.picture.add_controller(legacy)
        im = Gtk.IMMulticontext()
        im.set_client_widget(self.picture)
        im.connect('commit', self._commit)
        keys = Gtk.EventControllerKey()
        keys.set_im_context(im)
        keys.connect('key-pressed', self._key)
        self.picture.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect('enter', lambda *_: im.focus_in())
        focus.connect('leave', lambda *_: (self._release(), im.focus_out()))
        self.picture.add_controller(focus)


class MirrorWindow(Adw.Window):
    def __init__(self, app, backend, mode='screen'):
        super().__init__(application=app, title='Phone desktop' if mode == 'desktop' else 'Phone mirror', resizable=mode == 'desktop')
        self.mode = mode
        self.set_size_request(0, 0)
        self.panel = MediaPanel(backend, mode=mode)
        if mode == 'desktop':
            self.panel.frame.set_vexpand(True)
            self.panel.frame.set_hexpand(True)
            self.panel.frame.set_halign(Gtk.Align.FILL)
            self.panel.frame.set_valign(Gtk.Align.FILL)
        else:
            self.panel.geometry_changed = self._fit_phone
            self.panel.frame.set_vexpand(False)
            self.panel.frame.set_hexpand(False)
            self.panel.frame.set_halign(Gtk.Align.CENTER)
            self.panel.frame.set_valign(Gtk.Align.START)
        self.panel.set_spacing(4)
        self.panel.set_margin_start(4)
        self.panel.set_margin_end(4)
        self.panel.set_margin_bottom(4)
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.add_css_class('flat')
        header.set_title_widget(Gtk.Label(label=''))
        header.set_decoration_layout(':minimize,close')
        menu = Gio.Menu()
        quality_menu = Gio.Menu()
        self.actions = Gio.SimpleActionGroup()
        quality_action = Gio.SimpleAction.new_stateful('quality', GLib.VariantType.new('s'), GLib.Variant('s', '720p'))
        def quality_changed(action, value):
            action.set_state(value)
            self.panel.set_quality(value.get_string())
        quality_action.connect('activate', quality_changed)
        self.actions.add_action(quality_action)
        for label, value in [('480p', '480p'), ('720p', '720p'), ('1080p', '1080p'), ('Phone automatic', 'auto')]:
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value('mirror.quality', GLib.Variant('s', value))
            quality_menu.append_item(item)
        menu.append_submenu('Screen quality', quality_menu)
        for name, label, callback in [('start', 'Start mirroring', self.start), ('stop', 'Stop mirroring', self.stop)]:
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', lambda action, parameter, fn=callback: fn())
            self.actions.add_action(action)
            menu.append(label, 'mirror.' + name)
        self.insert_action_group('mirror', self.actions)
        button = Gtk.MenuButton(icon_name='view-more-symbolic', menu_model=menu, tooltip_text='Mirror settings')
        header.pack_end(button)
        toolbar.add_top_bar(header)
        toolbar.set_content(self.panel)
        self.set_content(toolbar)
        self.connect('close-request', self._close)
        if mode != 'desktop':
            self._fit_phone(720, 1560)

    def _fit_phone(self, width, height):
        display = self.get_display()
        surface = self.get_surface()
        monitor = display.get_monitor_at_surface(surface) if surface else display.get_monitors().get_item(0)
        bounds = monitor.get_geometry() if monitor else None
        max_width = min(800, (bounds.width - 80) if bounds else 800)
        max_height = min(1000, (bounds.height - 160) if bounds else 800)
        scale = min(400 / min(width, height), max_width / width, max_height / height)
        fitted = (max(1, round(width * scale)), max(1, round(height * scale)))
        self.panel.picture.fit(*fitted)
        self.set_default_size(fitted[0] + 8, -1)

    def _close(self, *_):
        self.stop()
        self.set_visible(False)
        return True

    def set_connected(self, connected):
        self.panel.set_connected(connected)
        self.actions.lookup_action('start').set_enabled(connected)

    def start(self):
        if self.mode == 'desktop':
            self.fullscreen()
        self.panel.start()

    def stop(self):
        self.panel.stop()


def valid_stream_url(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme == 'http' and url.hostname == '127.0.0.1' and url.port is not None
                and url.username is None and url.password is None and not url.query and not url.fragment
                and re.fullmatch(r'/preview/[0-9a-f]{64}', url.path) is not None)
    except ValueError:
        return False


def release_stream(url):
    if not valid_stream_url(url):
        return
    def release():
        try:
            request = urllib.request.Request(url, method='DELETE')
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=3):
                pass
        except (OSError, ValueError):
            pass
    threading.Thread(target=release, daemon=True).start()


class MediaViewer(Adw.Window):
    """Memory-only images and seekable GStreamer HTTP video; no file cache."""
    def __init__(self, app, path, mime, on_close=None):
        super().__init__(application=app, title='Media viewer', default_width=960, default_height=720)
        self.on_close = on_close
        self.closed = threading.Event()
        self.pipeline = None
        self.timer = 0
        self.video = None  # retained for callers that inspect an image viewer
        self.updating_seek = False
        self.streaming = valid_stream_url(path)
        if not self.streaming and not Path(path).is_file():
            raise ValueError('Invalid media source')
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar.add_top_bar(header)
        self.media = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True,
                                 hexpand=True, vexpand=True)
        self.message = Gtk.Label(label='Opening media…', halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        overlay = Gtk.Overlay(child=self.media)
        overlay.add_overlay(self.message)
        toolbar.set_content(overlay)
        if mime.startswith('image/'):
            if self.streaming:
                threading.Thread(target=self._load_image, args=(path,), daemon=True).start()
            else:
                self.media.set_filename(str(path))
                self.message.set_visible(False)
        else:
            self._start_video(path)
            controls = Gtk.Box(spacing=12, margin_start=16, margin_end=16, margin_top=10, margin_bottom=10)
            self.play_button = Gtk.Button(icon_name='media-playback-pause-symbolic', tooltip_text='Play or pause')
            self.play_button.connect('clicked', self._toggle_play)
            controls.append(self.play_button)
            self.seek = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, .1)
            self.seek.set_hexpand(True)
            self.seek.set_draw_value(False)
            self.seek.set_sensitive(False)
            self.seek.set_tooltip_text('Playback position')
            self.seek.connect('value-changed', self._seek)
            controls.append(self.seek)
            self.time_label = Gtk.Label(label='0:00')
            controls.append(self.time_label)
            toolbar.add_bottom_bar(controls)
            self.timer = GLib.timeout_add(200, self._tick)
        self.set_content(toolbar)
        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self._key)
        self.add_controller(keys)
        self.connect('close-request', self._close)

    def _load_image(self, url):
        loader = GdkPixbuf.PixbufLoader()
        invalid = []
        def dimensions(current, width, height):
            if width < 1 or height < 1 or width * height > 100 * 1024 * 1024:
                invalid.append(True)
            scale = min(1, 3200 / max(width, height, 1))
            current.set_size(max(1, int(width * scale)), max(1, int(height * scale)))
        loader.connect('size-prepared', dimensions)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=5) as response:
                total = 0
                while not self.closed.is_set():
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 32 * 1024 * 1024 or invalid:
                        raise ValueError('Image exceeds preview limit')
                    loader.write(chunk)
            loader.close()
            pixbuf = loader.get_pixbuf()
            if pixbuf is None or invalid:
                raise ValueError('Unsupported image')
            def display():
                if not self.closed.is_set():
                    self.media.set_paintable(Gdk.Texture.new_for_pixbuf(pixbuf))
                    self.message.set_visible(False)
                return GLib.SOURCE_REMOVE
            GLib.idle_add(display)
        except (OSError, ValueError, GLib.Error):
            try:
                loader.close()
            except GLib.Error:
                pass
            GLib.idle_add(self._error, 'This image could not be streamed. Check phone access and image format.')

    def _error(self, text):
        if not self.closed.is_set():
            self.message.set_text(text)
            self.message.set_visible(True)
        return GLib.SOURCE_REMOVE

    def _start_video(self, source):
        self.pipeline = Gst.ElementFactory.make('playbin3')
        sink = Gst.ElementFactory.make('gtk4paintablesink')
        if not self.pipeline or not sink:
            raise RuntimeError('GStreamer GTK video support is required')
        self.media.set_paintable(sink.get_property('paintable'))
        self.pipeline.set_property('video-sink', sink)
        # Explicitly disable GStreamer's download-to-disk mode.
        self.pipeline.set_property('flags', int(self.pipeline.get_property('flags')) & ~0x80)
        self.pipeline.set_property('buffer-size', 4 * 1024 * 1024)
        self.pipeline.set_property('uri', source if self.streaming else Path(source).resolve().as_uri())
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect('message', self._bus_message)
        self.pipeline.set_state(Gst.State.PLAYING)

    def _bus_message(self, bus, message):
        if self.closed.is_set():
            return
        if message.type == Gst.MessageType.ERROR:
            self._error('This video could not be streamed. Check phone access and video format.')
            self.pipeline.set_state(Gst.State.NULL)
        elif message.type == Gst.MessageType.ASYNC_DONE:
            self.message.set_visible(False)
        elif message.type == Gst.MessageType.EOS:
            self.pipeline.set_state(Gst.State.PAUSED)
            self.play_button.set_icon_name('media-playback-start-symbolic')

    def _toggle_play(self, *_):
        if not self.pipeline:
            return
        state = self.pipeline.get_state(0).state
        playing = state == Gst.State.PLAYING
        if not playing:
            ok, position = self.pipeline.query_position(Gst.Format.TIME)
            duration_ok, duration = self.pipeline.query_duration(Gst.Format.TIME)
            if ok and duration_ok and position >= duration:
                self.pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, 0)
        self.pipeline.set_state(Gst.State.PAUSED if playing else Gst.State.PLAYING)
        self.play_button.set_icon_name('media-playback-start-symbolic' if playing else 'media-playback-pause-symbolic')

    def _seek(self, scale):
        if self.pipeline and not self.updating_seek:
            self.pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                      int(scale.get_value() * Gst.SECOND))

    def _tick(self):
        if self.closed.is_set() or not self.pipeline:
            return GLib.SOURCE_REMOVE
        ok, duration = self.pipeline.query_duration(Gst.Format.TIME)
        position_ok, position = self.pipeline.query_position(Gst.Format.TIME)
        if ok and duration > 0:
            self.updating_seek = True
            self.seek.set_range(0, duration / Gst.SECOND)
            if position_ok:
                self.seek.set_value(position / Gst.SECOND)
                seconds = int(position / Gst.SECOND)
                self.time_label.set_text(f'{seconds // 60}:{seconds % 60:02d}')
            self.updating_seek = False
            self.seek.set_sensitive(True)
        return GLib.SOURCE_CONTINUE

    def _key(self, controller, keyval, keycode, state):
        if keyval == Gdk.KEY_F11:
            self.unfullscreen() if self.is_fullscreen() else self.fullscreen()
            return True
        if keyval == Gdk.KEY_Escape and self.is_fullscreen():
            self.unfullscreen()
            return True
        return False

    def _close(self, *_):
        self.closed.set()
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        if self.pipeline:
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        if self.on_close:
            callback, self.on_close = self.on_close, None
            callback()
        return False
