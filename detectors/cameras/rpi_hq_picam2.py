#from abcs.camera import AbstractCamera

from copy import deepcopy
import logging as log
import time
import subprocess
from io import StringIO 
import atexit
import numpy as np
import os
import gc
import logging as log

## libcamera's log -- where "Camera frontend has timed out" and the rest
## appear -- is NOT captured by picamera2. libcamera is a C++ library with its
## own logger, separate from Python logging, and writes to stderr unless
## LIBCAMERA_LOG_FILE is set before it first starts: in the framework that is
## at launch, when this camera is built, so a script setting it is too late.
## Its Python bindings expose only log_set_level, and Picamera2.set_logging()
## covers picamera2's own messages only. The picamera2 maintainer: libcamera's
## logging "simply can't be controlled by us other than through the coarse
## switch of the environment variable", which libcamera "probably only reads
## ... when it starts up"; he suggested redirecting stderr
## (raspberrypi/picamera2 #309, #1074). A limitation, not a design choice.
## Acquisition scripts capture it with detectors/cameras/camlogs.py
## (CameraLogs), which copies stderr into libcamera.log in the experiment.

## picamera2 imports
from picamera2 import Picamera2, Preview
from picamera2.outputs import FileOutput, Output, SplittableOutput
from picamera2.encoders import JpegEncoder, H264Encoder, MJPEGEncoder
from libcamera import controls
import simplejpeg
from picamera2.request import MappedArray
from threading import Event, Lock
## TS imports
from core.bookkeeping.yamlprotocol import YamlProtocol
from core.permaconfig.sharing import Share
from core.idioms.precisetiming import precise_sleep
from detectors.cameras.abstractcamera import Camera as AbstractCamera

from expframework.experiment import Experiment


def _guarded(fn, timeout, what):
    """Run fn on a daemon thread; TimeoutError if it does not return in time.
    For camera calls that can block forever in a stall (the thread is left
    behind). AI generated (Claude, Anthropic), 2026-12."""
    import threading
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as e:
            box["error"] = e

    t = threading.Thread(target=run, daemon=True, name=f"guarded-{what}")
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"{what} did not return within {timeout} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")



class JpegEncoderGrayChannel(JpegEncoder):
    """
    Encodes a single colour channel as a grayscale JPEG, discarding the rest.

    Channel order
    -------------
    With the configured format "BGR888" the array is laid out [R, G, B] --
    libcamera names its formats by byte order within a little-endian word, so
    the name reads backwards relative to the numpy axis. Per the Picamera2
    manual (Appendix A, Table 1): "BGR888 ... Each pixel is laid out as
    [R, G, B]" and "RGB888 ... [B, G, R]". So index 0 is RED here.

    channel: "r", "g" or "b" (or an int index) -- the channel that is encoded.

    intensity_channels: optional, default () == OFF. Names of the *other*
    channels whose mean intensity should be recorded per frame into
    `self.intensities`. This costs a full-frame reduction per channel per
    frame inside the encoder thread, so it is opt-in: leave it empty and this
    class behaves exactly like the single-channel encoder it replaces.

    Intensities are accumulated in memory and must be drained by the caller
    after recording stops. Do NOT write them to a MeasurementStream per frame:
    MeasurementStream.__call__ triggers Experiment.__save__(), i.e. a YAML
    write to disk, which will not keep up with the frame rate.
    """

    CHANNELS = {"r": 0, "g": 1, "b": 2}
    NAMES = ("r", "g", "b")

    def __init__(self, *args, channel="r", intensity_channels=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.channel = self.CHANNELS[channel.lower()] if isinstance(channel, str) else int(channel)
        self.intensity_channels = tuple(
            self.CHANNELS[c.lower()] if isinstance(c, str) else int(c)
            for c in intensity_channels
        )
        ## One record per frame: {"t_ns": <sensor timestamp>, "g": mean, ...}
        ## Empty unless intensity_channels was given. Drain it with drain().
        self.intensities = []
        ## Not `_lock`: that name is picamera2 Encoder's own lock, and stop()
        ## holds it while waiting for the encode threads to finish. Sharing it
        ## meant a frame still being encoded at stop() waited on stop(), and
        ## stop() waited on that frame -- stop_recording() hung forever at the
        ## end of every intensity_continuous run (2026-11-09 and 2026-11-13).
        self._intensity_lock = Lock()

    def __repr__(self):
        """Readable identity for the experiment event log.

        Camera.read() reduces non-primitive kwargs with str() before logging
        them, so without this the recorded encoder is an unhelpful
        `<...JpegEncoderGrayChannel object at 0x...>`.
        """
        return (f"{type(self).__name__}(channel={self.NAMES[self.channel]}, "
                f"intensity_channels="
                f"{tuple(self.NAMES[c] for c in self.intensity_channels)}, "
                f"q={getattr(self, 'q', None)}, "
                f"num_threads={getattr(self, 'num_threads', None)})")

    def encode_func(self, request, name):
        """Performs encoding

        :param request: Request
        :type request: request
        :param name: Name
        :type name: str
        :return: Jpeg image
        :rtype: bytes
        """
        with MappedArray(request, name) as m:
            self.colour_space = self.FORMAT_TABLE[request.config[name]["format"]]
            width, height = request.config[name]['size']
            frame = m.array.reshape(height, width, 3)

            if self.intensity_channels:
                self.__record_intensities__(request, frame)

            ch_frame = frame[..., self.channel:self.channel + 1].copy(order='C')
            return simplejpeg.encode_jpeg(ch_frame,
                quality=self.q, colorspace="GRAY", colorsubsampling='Gray')

    def __record_intensities__(self, request, frame):
        """
        One record per frame, keyed by the sensor timestamp rather than by a
        counter: JpegEncoder runs encode_func on a thread pool, so frames are
        NOT measured in order. Sort by "t_ns" to line the records up with the
        .tpts file; drain() already does that.
        """
        try:
            t_ns = request.get_metadata()["SensorTimestamp"]
        except Exception:
            t_ns = time.monotonic_ns()

        record = {"t_ns": t_ns}
        record.update({self.NAMES[c]: float(frame[..., c].mean())
                       for c in self.intensity_channels})

        with self._intensity_lock:
            self.intensities.append(record)
            batch = self.__take_batch__()
        if batch:
            self.__flush__(batch)

    def __take_batch__(self):
        """
        Called with self._intensity_lock held. Return a list of records to hand to
        __flush__ (and detach from self.intensities), or None to keep
        accumulating. The base class never batches.
        """
        return None

    def __flush__(self, batch):
        """Dispose of a batch taken by __take_batch__. No-op in the base."""
        pass

    def drain(self):
        """
        Take every record accumulated so far, in timestamp order, and reset.
        Call this after stop_recording().
        """
        with self._intensity_lock:
            batch, self.intensities = self.intensities, []
        return sorted(batch, key=lambda r: r["t_ns"])


class JpegEncoderGrayRedCh(JpegEncoderGrayChannel):
    """Backwards-compatible alias: the red channel, no intensity mapping.

    Kept because deployed scripts and the actions below name it directly.
    """
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("channel", "r")
        super().__init__(*args, **kwargs)


class JpegEncoderRedWithBGStats(JpegEncoderGrayChannel):
    """
    Records the RED channel as a grayscale MJPEG while measuring the mean
    intensity of the BLUE and GREEN channels on every frame. This is the
    encoder to pass to `vid_mjpeg_tpts` when the blue/green signal is wanted
    alongside a red-channel recording.

    Cost: two full-frame means per frame, inside the encoder thread pool. If
    the recording starts dropping frames, either reduce `intensity_channels`
    to one channel or raise num_threads.

    flush_fn
        Optional callable invoked with a list of records (oldest first) about
        every `flush_interval_s` seconds, and once more from drain(). It runs
        on an encoder thread, so it must be quick -- a MeasurementStream write
        every 60 s is fine, one per frame is not (MeasurementStream.__call__
        triggers Experiment.__save__(), i.e. a YAML write to disk). Exceptions
        raised by it are logged and swallowed so a bad callback cannot kill a
        recording.

        With flush_fn set, self.intensities only ever holds the records since
        the last flush -- the callback owns the rest.

    Each record is {"t_ns": <SensorTimestamp>, "g": <mean>, "b": <mean>},
    i.e. directly writable as CSV or YAML.

    Example
    -------
        rows = []
        enc = JpegEncoderRedWithBGStats(q=100, num_threads=3,
                                        flush_fn=rows.extend,
                                        flush_interval_s=30)
        scope.cam.read("vid_mjpeg_tpts", "run.mjpeg", tsec=600, encoder=enc)
        enc.drain()          ## flushes the tail into rows
    """

    def __init__(self, *args, flush_fn=None, flush_interval_s=60.0, **kwargs):
        kwargs["channel"] = "r"
        kwargs.setdefault("intensity_channels", ("g", "b"))
        super().__init__(*args, **kwargs)
        self.flush_fn = flush_fn
        self.flush_interval_s = flush_interval_s
        self._next_flush = None

    def __take_batch__(self):
        """Called with self._intensity_lock held."""
        if self.flush_fn is None or not self.flush_interval_s:
            return None

        now = time.monotonic()
        if self._next_flush is None:        ## first frame: start the clock
            self._next_flush = now + self.flush_interval_s
            return None
        if now < self._next_flush:
            return None

        self._next_flush = now + self.flush_interval_s
        batch, self.intensities = self.intensities, []
        return batch

    def __flush__(self, batch):
        if not batch:
            return
        try:
            self.flush_fn(sorted(batch, key=lambda r: r["t_ns"]))
        except Exception as e:
            log.error(f"JpegEncoderRedWithBGStats: flush_fn failed: {e}")

    def drain(self):
        """Take the tail, hand it to flush_fn as well, and return it."""
        batch = super().drain()
        if self.flush_fn is not None:
            self.__flush__(batch)
        return batch


class Camera(AbstractCamera):
    """
    Camera object framework specialised for Raspberry Pi HQ Camera.
    Implementation used Picamera v2 python library.


    config parameter can be used to pass a configuration dict. 
    The default mode is to configure the camera for a "video" mode.

    Development rules:
    1. Create camera -> configure -> start recording, previews, etc.
    2. Normal modes always open and reconfigure the camera. Then they close on exit.
    """

    ## Default encoders
    ENCODERS = {"h264encoder":  H264Encoder,
                "mjpegencoder": MJPEGEncoder,
                "jpegencoder":  JpegEncoder}


    def __init__(self):
         
        #Picamera2.set_logging(Share.logginglevel)
        self.cam = None
        self.cam_fsaddr = None
        self.opentime_ns = None
        self.cam_manager_cleanup = None

        ## Detector actions are specified.
        self.actions = {
                          "preview"       : self.preview,
                          "img"           : self.__image__,
                          "timelapse"     : self.__timelapse__,
                          "vid"           : self.__video__,
                          "vid_noprev"    : self.__video_noprev__,
                          "vid_mjpeg_tpts": self.__vid_mjpeg_tpts__,
                          "vid_mjpeg_tpts_multi":self.__vid_mjpeg_tpts_multi__,
                          "vid_fast"      : self.__vid_fast__,
                          "img_formatted":self.__image_fomatted__,
                          "lux_estimate" : self.__lux_estimate__
                        }

        ## Controls are different than config in this API
        self.options = {"quality":100, "compression":0}
        self.controls = {"ExposureTime": 18*1000, "AnalogueGain": 1.0, "AwbEnable": False, "AeEnable":False, 
                         "ColourGains":(0.0,0.0), "Contrast":2.0, 
                         "NoiseReductionMode":controls.draft.NoiseReductionModeEnum.Fast, 
                         'FrameDurationLimits':(int(1e6/25), int(1e6/25))
                        }
        self.cam = Picamera2(tuning="/usr/share/libcamera/ipa/rpi/vc4/imx477_scientific.json")
        self.config = self.cam.create_video_configuration(buffer_count=10, 
            main={"size":(1520, 1520), "format":"BGR888"}, queue=False,
            controls=self.controls,
            encode="main", display="main")

        # Preview Window Settings
        self.preview_type = Preview.DRM      #Preview.QT # Other options: Preview.DRM, Preview.QT, Preview.QTGL
        self.preview_options = {"height":1080, "width":1080, "x":504, "y":0}
        self.win_title_fields = ["ExposureTime", "FrameDuration"]
        self.cam.close()

    def __getstate__(self):
        """Returns pickalable camera state.
        """
        def picklable(value):
            if isinstance(value, (str, int, float, bool, type(None))):
                return value
            if isinstance(value, dict):
                return {k: picklable(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return type(value)(picklable(v) for v in value)
            return str(value)   ## libcamera Transform / ColorSpace / control enums

        return {key: picklable(value) for key, value in self.config.items()}

    def configure(self, *args, **kwargs):
        # deepcopy breaks on some microscopes
        self.cam.options.update(self.options.copy()) ## Set compression
        self.cam.configure(self.config.copy())
        log.info("Camera configured.")

    def open(self):
        self.opentime_ns = time.perf_counter()
        log.info("TS::Camera::PiCamera2 Camera was opened.")
        self.cam = Picamera2(tuning="/usr/share/libcamera/ipa/rpi/vc4/imx477_scientific.json")
        
        self.cam.configure()
        self.cam.title_fields = self.win_title_fields
        
        #self.cam_fsaddr = None   ## TODO
        self.cam_manager_cleanup = lambda : self.cam.camera_manager.cleanup(self.cam.cam_num) 
        atexit.register(self.close)


    def is_open(self):
        return self.cam.is_open


    def close(self):
        if self.cam.is_open:
            self.cam.close()
        now = time.perf_counter()
        ## opentime_ns is only set by open(); the constructor opens the hardware
        ## but leaves it None, so a close() before any open() would raise here.
        duration = f"{now-self.opentime_ns:.2f} s" if self.opentime_ns else "never opened"
        log.info(f"PiCamera2 Camera was closed: {now} : duration {duration}.")
        #try:
        #    self.cam_manager_cleanup()
        #except Exception as e:
        #    log.error(e)
        atexit.unregister(self.close)


    def preview(self, tsec=10):
        self.cam.start_preview(self.preview_type, **self.preview_options)
        try:
            self.cam.start()
            precise_sleep(tsec)
        except KeyboardInterrupt:
            print("Preview has ended...")
        finally:
            self.cam.stop()
            self.cam.stop_preview()
            gc.collect()

    def rpreview(self, tsec=10, channel="r"):
        """
        Live preview of a single colour channel, as grayscale. Nothing is
        written to file.

        channel: "r" (default), "g" or "b", or an int index. The indices are
        the ones documented on JpegEncoderGrayChannel: with format "BGR888"
        the array is laid out [R, G, B], so "r" is 0.

        No encoder runs in preview mode, so nothing else is reading the frame
        buffer and it can simply be modified in place: the chosen channel is
        broadcast into the other two. That is only safe here -- the same trick
        during a recording would reach the encoder as well, because
        pre_callback and post_callback both run *before* the encoder and the
        preview (Picamera2 manual, 8.2.2).

        post_callback is cleared in the finally block so a grayscale preview
        cannot leak into a later recording or capture_file().

        Cost: two full-frame writes per displayed frame on the camera event
        loop (~4.6 MB at 1520x1520). It cannot be throttled -- skipping frames
        would make the preview flicker between colour and gray.
        """
        ch = JpegEncoderGrayChannel.CHANNELS[channel.lower()] \
             if isinstance(channel, str) else int(channel)
        others = tuple(c for c in (0, 1, 2) if c != ch)

        def to_grayscale(request):
            with MappedArray(request, "main") as m:
                for other in others:
                    m.array[..., other] = m.array[..., ch]

        self.cam.post_callback = to_grayscale
        self.cam.start_preview(self.preview_type, **self.preview_options)
        try:
            self.cam.start()
            precise_sleep(tsec)
        except KeyboardInterrupt:
            print("Preview has ended...")
        finally:
            self.cam.post_callback = None
            self.cam.stop()
            self.cam.stop_preview()
            gc.collect()

    ### ----------------------------- LIVE VIEW (frame level) -----------------------------------------
    ## Used by gui/napari_live.py through snap() / frames() / stop() (abstractcamera.py).
    ## The camera stays started while a live view runs. The read() actions start
    ## and stop the camera themselves, so a GUI pauses its live view around them.

    ## The live view shows the whole 4:3 sensor; recordings keep the middle square of it.
    live_main = (2028, 1520)   ## the whole sensor, 2x2 binned
    live_size = (1344, 1008)   ## the grey "lores" stream that goes to the screen (width a multiple of 64: no padding)

    def _grab(self):
        """One live-view frame: the grey (Y) plane of the lores stream."""
        if not self.cam.started:
            self.__start_live__()
        frame = self.cam.capture_array("lores")
        self._yuv = frame                       ## kept for colour()
        w, h = self.cam.camera_config["lores"]["size"]
        return frame[:h, :w]

    def colour(self):
        """The newest live-view frame in colour: H x W x 3, RGB."""
        if not self._streaming:
            self.snap()
        w, h = self.cam.camera_config["lores"]["size"]
        ## YUV420: the grey picture, then U and V at half the size. Full range (JPEG).
        y = self._yuv[:h, :w].astype(np.float32)
        u, v = (np.kron(half.reshape(h // 2, w // 2), np.ones((2, 2))) - 128.0 for half in self._yuv[h:h * 3 // 2, :w].reshape(2, -1))
        rgb = np.dstack([y + 1.402 * v, y - 0.344 * u - 0.714 * v, y + 1.772 * u])
        return np.clip(rgb.round(), 0, 255).astype(np.uint8)

    def __start_live__(self):
        """The recording controls and format, on the whole sensor, plus lores."""
        if not self.cam.is_open:
            self.open()
        main = {"size": self.live_main, "format": self.config["main"]["format"]}
        live = self.cam.create_video_configuration(main=main, lores={"size": self.live_size},
                                                   controls=self.controls, buffer_count=4, queue=False)
        self.cam.configure(live)
        self.cam.start()

    def _end_stream(self):
        """Stop the camera and put the recording configuration back for read()."""
        if self.cam.started:
            self.cam.stop()
        self.configure()

    def sensor_width_um(self):
        """Width of the imaged part of the sensor. Divided by the width of the
        field of view it gives the magnification. Needs a running live view."""
        crop = self.cam.capture_metadata(wait=2)["ScalerCrop"]          # x, y, width, height in sensor pixels
        return crop[2] * self.cam.camera_properties["UnitCellSize"][0] / 1000   # nm -> um

    def set(self, **controls):
        """
        Change camera controls, e.g. set(ExposureTime=10000, AnalogueGain=2.0).
        Applied at once if the camera is running (a live view), and kept for
        every later capture.
        """
        self.controls.update(controls)
        self.config["controls"].update(controls)
        if self.cam.started:
            self.cam.set_controls(controls)

    ### ----------------------------- ACTION IMPLEMENTATIONS ---------------------------------------------
    def __image__(self, filename, *args, tsec=3, show_preview=False, **kwargs):
        """
        Capture an image. 
        tsec : delay without capture.
        """

        if show_preview:
            self.cam.start_preview()
        precise_sleep(1)
        self.cam.start()
        precise_sleep(tsec)
        self.cam.capture_file(filename)
        self.cam.stop()
        self.cam.stop_preview()


    def __timelapse__(self, filename, *args, show_preview=True, **kwargs):
        """
        Capture a timelapse sequence. Each frame is written next to `filename`
        as <nnn>_<stem>.<ext>, i.e. preceded by the capture sequence number.

        frames  : number of frames to capture.
        delay_s : delay between frames, in seconds.

        Three bugs fixed here:
          * os.makedirs(os.path.basename(...)) created a directory named after
            the FILE, in the cwd. It needs dirname.
          * filenames_ was a format *string*, so filenames_[i] indexed a single
            character of it and every r.save() got a one-character path.
          * self.cam.start() was never called, so capture_request() blocked
            forever on a camera that was not running.
        """
        frames = kwargs["frames"]
        delay_s = kwargs["delay_s"]

        directory = os.path.dirname(os.path.abspath(filename))
        os.makedirs(directory, exist_ok=True)

        stem, _, ext = os.path.basename(filename).rpartition(".")
        if not stem:                       ## no extension in the given name
            stem, ext = os.path.basename(filename), "jpg"
        template = os.path.join(directory, "{:03d}" + f"_{stem}.{ext}")

        if show_preview:
            self.cam.start_preview(self.preview_type, **self.preview_options)
        self.cam.start()

        start_time = time.time()
        try:
            for i in range(0, frames):
                r = self.cam.capture_request()
                r.save("main", template.format(i))
                r.release()
                print(f"Captured image {i+1} of {frames} at {time.time() - start_time:.2f}s")
                precise_sleep(delay_s)
        except KeyboardInterrupt:
            print("Timelapse interrupted.")
        finally:
            self.cam.stop()
            if show_preview:
                self.cam.stop_preview()
            gc.collect()


    def __video__(self, filename, show_preview=True, *args, **kwargs):
        """
        Record a video straight to file with picamera2's own encoder.
        RPi hardware supports processing up to 1080p30.

        encoder: an encoder instance, or one of the names in Camera.ENCODERS.
                 Defaults to H264Encoder.

        self.encodermap was legacy -- it was never defined anywhere, so both
        the `vid` and `vid_noprev` actions raised AttributeError on every call.
        This now uses start_recording(), which drives the encoder and the
        camera together and writes the file itself.
        """
        tsec = kwargs["tsec"]     ## To ensure failure if the time-duration is not specified.

        encoder = kwargs.get("encoder") or H264Encoder()
        if isinstance(encoder, str):
            encoder = Camera.ENCODERS[encoder.lower()]()

        if show_preview:
            self.cam.start_preview(self.preview_type, **self.preview_options)

        try:
            self.cam.start_recording(encoder, FileOutput(filename))
            Experiment.current.delay("acq_delay", tsec)
        except Exception as e:
            ## print_exception() takes no positional arguments; passing one
            ## raised a TypeError that masked the real error. Re-raise so
            ## read() records a cam_acq_failed event and returns False -- the
            ## finally block below still runs. Swallowing here would make a
            ## failed recording look like a successful one to the caller.
            print("TS::Camera::__video__ :: exception raised")
            Camera.console.print_exception()
            raise
        finally:
            try:
                self.cam.stop_recording()
            except Exception as e:
                log.error(f"TS::Camera::__video__ :: stop_recording failed: {e}")
            if show_preview:
                self.cam.stop_preview()
            gc.collect()


    def __video_noprev__(self, filename, *args, **kwargs):
        """
        Record a video without preview in a given format.
        Recommended for high fps recordings.
        """
        self.__video__(filename, show_preview=False, *args, **kwargs)

    def __lux_estimate__(self, filename=None, tsec=10, init_delay_s=3, *args, **kwargs):
        """
        Estimate scene illuminance (Lux, a.u.) from the camera's own metadata,
        sampled for `tsec` seconds and written to `filename` as CSV.

        Lux and FrameDuration are both read-only per-frame metadata, so the
        real sample rate is just the camera's frame rate -- there is nothing to
        set and nothing to sleep for. capture_metadata() already blocks until
        the next frame. FrameDuration is the microseconds since the previous
        frame, so fps = 1e6 / FrameDuration; that is measured here rather than
        assumed.

        Previously this read an undefined `self.fps` and called
        `self.cam.open()`, which Picamera2 does not have, so it raised on the
        first line of its body. It was also not registered in self.actions.
        """
        started_here = not self.cam.started
        if started_here:
            self.cam.start()
        precise_sleep(init_delay_s)

        results, durations = [], []
        try:
            deadline = time.monotonic() + tsec
            while time.monotonic() < deadline:
                md = self.cam.capture_metadata()
                results.append(md["Lux"])
                durations.append(md["FrameDuration"])
        finally:
            if started_here:
                self.cam.stop()

        if not results:
            log.error("TS::Camera::__lux_estimate__ :: no frames captured.")
            return results

        fps = 1e6 / float(np.mean(durations))
        print(f"Lux average: {np.mean(results):.3f}±{np.std(results):.3f} "
              f"[fps: {fps:.2f}, frames: {len(results)}, tsec: {tsec}]")

        if filename:
            with open(filename, "w") as f:
                f.write("frame,frame_duration_us,lux\n")
                for i, (d, lx) in enumerate(zip(durations, results)):
                    f.write(f"{i},{d},{lx}\n")

        return results

    ## AI Generated -- __overlay_preview__ deleted: it was unreachable
    ## (not in self.actions, no callers) and its loop called
    ## self.perf_counter(1.0/update_rate), which is not a method of this class.

    def __image_fomatted__(self, filename, tsec=3, show_preview=True, *args, **kwargs):
        self.open()
        self.cam.start_and_capture_file(filename, delay=tsec, capture_mode="video", show_preview=show_preview)
        self.close()


    def __vid_mjpeg_tpts__(self, filename, tsec=30, show_preview=False, quality=100,
                           encoder=None, **kwargs):
        """
        MJPEG encoded video using a software encoder.

        encoder: optional encoder instance. Pass a JpegEncoderGrayChannel to
        pick a different channel, or a JpegEncoderRedWithBGStats to also
        measure blue/green while recording red. Keep a reference to it: read()
        discards action return values, so the caller drains the stats itself.
        Defaults to the red-channel encoder, unchanged.
        """
        #video_config = self.cam.create_video_configuration(main={"size": self.config.res})
        #self.cam.configure(self.video_config)
        #self.open()
        if show_preview:
            self.cam.start_preview(self.preview_type)
        encoder = encoder or JpegEncoderGrayRedCh(q=quality, num_threads=3)

        tpts_filename = filename.replace(".mjpeg", ".tpts")
        self.cam.start_recording(encoder, filename, pts=tpts_filename)
        time.sleep(tsec)
        self.cam.stop_recording()
        if show_preview:
            self.cam.stop_preview()
        #self.close()


    ## The sensor either reads all of itself at up to 40 fps, or only its middle at
    ## up to 120 fps (both 2x2 binned). name: (video size, sensor mode, bits, fps)
    video_modes = {"1520 x 1520, 40 fps":            ((1520, 1520), (2028, 1520), 12, 40),
                   "1520 x 1520, 25 fps":            ((1520, 1520), (2028, 1520), 12, 25),
                   "whole view 2028 x 1520, 40 fps": ((2028, 1520), (2028, 1520), 12, 40),
                   "middle 990 x 990, 120 fps":      ((990, 990), (1332, 990), 10, 120),
                   "middle 640 x 640, 120 fps":      ((640, 640), (1332, 990), 10, 120)}

    def __vid_fast__(self, filename, tsec=3, mode="1520 x 1520, 40 fps", **kwargs):
        """
        A short video at the camera's highest rate for its size, as .mjpeg and .tpts.
        mode: one of video_modes. A pixel is as large as in "img" in all of them.

        If the exposure is too long for the frame rate it is cut, and the gain makes up
        for it: the brightness stays but the noise goes up.
        """
        size, sensor, bits, fps = self.video_modes[mode]
        exposure = min(self.controls["ExposureTime"], int(0.95e6 / fps))
        gain = self.controls["AnalogueGain"] * self.controls["ExposureTime"] / exposure
        full, crop = self.cam.sensor_resolution, (2 * size[0], 2 * size[1])                # in sensor pixels
        fast = {**self.controls, "ExposureTime": exposure, "AnalogueGain": gain,
                "ScalerCrop": ((full[0] - crop[0]) // 2, (full[1] - crop[1]) // 2, *crop),
                "FrameDurationLimits": (int(1e6 / fps), int(1e6 / fps))}
        self.cam.configure(self.cam.create_video_configuration(
            main={"size": size, "format": self.config["main"]["format"]}, sensor={"output_size": sensor, "bit_depth": bits},
            controls=fast, buffer_count=12, queue=False))
        try:
            self.cam.start()
            self.cam.capture_metadata()          # frames are coming: tsec counts from here
            self.__vid_mjpeg_tpts__(filename, tsec=tsec)
        finally:
            self.configure()          # back to the recording configuration


    def __vid_mjpeg_tpts_multi__(self, filename_fn, no_splits=1, tsec=30, show_preview=False, **kwargs):
        """
        MJPEG encoded video using a software encoder, split into no_splits
        files of tsec each.

        #video_config = self.cam.create_video_configuration(main={"size": self.config.res})
        #self.cam.configure(self.video_config)

        Looks like the encoder can be reused.

        AI generated (Claude, Anthropic), 2026-12 -- stall recovery, opt-in:
            recover_after_s  no new frame for this long = a stall (None: off,
                             the old behaviour, where a stall blocks forever)
            snapshot_before_recovery
                             callable(n, split, stall, frames), called and
                             waited for (60 s limit) at every stall BEFORE
                             recovery starts: the evidence of the stall itself
            on_event         callable(kind, **attribs), told of the outcome
                             ("camera_recovery", "camera_lost")
            recover_attempts attempts per stall (default 3, 20 s apart)
        A stall is caught both mid-split (frames stop) and at the split switch
        (split_output() waits for a frame that never comes; the new file is
        already open, so it stays at 0 bytes). Recovery stops the recording,
        closes, opens and configures the camera, and records on into the NEXT
        split index; the stalled split is left partial. Every camera call in
        recovery has a timeout. If all attempts fail, the run ends cleanly.
        """
        #log.info("Reopening camera...")
        #self.open()
        #self.configure()
        time.sleep(1)
        recover_after_s = kwargs.get("recover_after_s")
        on_event = kwargs.get("on_event") or (lambda kind, **attribs: None)
        snapshot_before_recovery = kwargs.get("snapshot_before_recovery")
        attempts = int(kwargs.get("recover_attempts", 3))

        log.info(f"Splits: {no_splits}")
        if show_preview:
            self.cam.start_preview(self.preview_type)
        encoder = JpegEncoderGrayRedCh(q=self.options["quality"], num_threads=4)
        output = SplittableOutput(output=FileOutput("prerec.mjpeg", pts="prerec.tpts"))
        log.info("Beginning recording...")
        self.cam.start_recording(encoder, output)
        log.info("Beginning splitting...")
        n_recoveries = 0
        try:
            for file_no in range(no_splits):
                
                ## Genrate splitname
                filename = filename_fn(file_no)
                tpts_filename = filename.replace(".mjpeg", ".tpts")
                stalled = None
                if recover_after_s:
                    try:
                        _guarded(lambda: output.split_output(FileOutput(filename, pts=tpts_filename),
                                                             wait_for_keyframe=False),
                                 recover_after_s, "split_output")
                    except TimeoutError:
                        stalled = f"split_output waited {recover_after_s} s for a frame"
                else:
                    output.split_output(FileOutput(filename, pts=tpts_filename), wait_for_keyframe=False)
                log.info(f"Acquiring: {filename}")
                if not stalled and not self.is_open():
                    self.close()
                    self.open()
                    self.configure()
                    log.error("[red]Opps Camera fried! Reopening camera")

                ## Wait for the recording time
                if not stalled:
                    if recover_after_s:
                        stalled = self._wait_frames(tsec, recover_after_s)
                    else:
                        precise_sleep(tsec)
                if stalled:
                    n_recoveries += 1
                    log.error(f"TS::Camera stall in split {file_no}: {stalled}; recovering")
                    ## 1. Snapshot, explicitly and to completion, while the stall
                    ##    is still in place (recovery resets the camera). Not left
                    ##    to any timer. A failed or hung snapshot is logged and
                    ##    recovery goes ahead.
                    if snapshot_before_recovery:
                        try:
                            _guarded(lambda: snapshot_before_recovery(
                                         n=n_recoveries, split=file_no, stall=stalled,
                                         frames=getattr(self.cam, "frames", None)),
                                     60, "snapshot_before_recovery")
                        except Exception as e:
                            log.error(f"TS::Camera stall snapshot failed: {type(e).__name__}: {e}")
                    ## 2. Recover.
                    ok = False
                    for attempt in range(1, attempts + 1):
                        t0 = time.monotonic()
                        encoder, output, ok, steps = self._recover()
                        on_event("camera_recovery", n=n_recoveries, split=file_no,
                                 next_split=file_no + 1, stall=stalled, attempt=attempt,
                                 recovered=ok, recover_s=round(time.monotonic() - t0, 2),
                                 steps=steps)
                        if ok:
                            break
                        time.sleep(20)
                    if not ok:
                        on_event("camera_lost", n=n_recoveries, split=file_no, stall=stalled)
                        log.error("TS::Camera not recovered; ending the recording")
                        break
                gc.collect()      
        ## Stop
        except KeyboardInterrupt:
            print("Recording interrupted!")
        
        finally:    
            if recover_after_s:
                try:
                    _guarded(self.cam.stop_recording, 15, "stop_recording")
                except Exception as e:
                    log.error(f"TS::Camera stop_recording at the end: {e}")
            else:
                self.cam.stop_recording() 
            if show_preview:
                self.cam.stop_preview()
            try:
                _guarded(self.close, 15, "close") if recover_after_s else self.close()
            except Exception as e:
                log.error(f"TS::Camera close at the end: {e}")
            gc.collect()

    def _wait_frames(self, tsec, recover_after_s):
        """Wait tsec, checking every second that frames still arrive. Returns
        None, or a description of the stall once no frame came for
        recover_after_s. AI generated (Claude, Anthropic), 2026-12."""
        deadline = time.monotonic() + tsec
        last, t_last = getattr(self.cam, "frames", None), time.monotonic()
        while True:
            now = time.monotonic()
            if now >= deadline:
                return None
            time.sleep(min(1.0, deadline - now))
            n, now = getattr(self.cam, "frames", None), time.monotonic()
            if n != last:
                last, t_last = n, now
            elif now - t_last >= recover_after_s:
                return f"no new frame for {recover_after_s} s (frames stuck at {n})"

    def _recover(self):
        """stop_recording -> close -> open -> configure -> start_recording into a
        fresh encoder and SplittableOutput. Returns (encoder, output, ok, steps).
        AI generated (Claude, Anthropic), 2026-12."""
        steps = []
        for what, fn, timeout in (("stop_recording", lambda: self.cam.stop_recording(), 15),
                                  ("close", self.close, 15)):
            try:
                _guarded(fn, timeout, what)
                steps.append(what)
            except Exception as e:
                steps.append(f"{what} failed: {type(e).__name__}: {e}")
        encoder = output = None
        try:
            _guarded(self.open, 30, "open")
            steps.append("open")
            _guarded(self.configure, 15, "configure")
            steps.append("configure")
            encoder = JpegEncoderGrayRedCh(q=self.options["quality"], num_threads=4)
            output = SplittableOutput(output=FileOutput("prerec.mjpeg", pts="prerec.tpts"))
            _guarded(lambda: self.cam.start_recording(encoder, output), 15, "start_recording")
            steps.append("start_recording")
        except Exception as e:
            steps.append(f"failed: {type(e).__name__}: {e}")
            return encoder, output, False, steps
        start, t0 = getattr(self.cam, "frames", 0), time.monotonic()
        while time.monotonic() - t0 < 5:
            time.sleep(0.2)
            if getattr(self.cam, "frames", 0) != start:
                steps.append("frames resumed")
                return encoder, output, True, steps
        steps.append("no frames within 5 s")
        return encoder, output, False, steps

