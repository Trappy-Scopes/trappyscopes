"""
AI Generated (Claude, Anthropic), 2026-12-02 -- Allied Vision (Vimba X /
vmbpy) throughput test, independent of the trappyscopes camera driver.

Streams for N seconds at a given DeviceLinkThroughputLimit and reports what
arrived: frames, fps, incomplete frames, gaps in frame IDs (frames lost on the
way), queue drops (frames the writers could not keep up with), write speed,
and how long the per-frame copy and write take.

    python scripts/debug/alliedvision_throughput.py --seconds 10 --limit 380
    python scripts/debug/alliedvision_throughput.py --out /mnt/ssd/tp --limit 450
    python scripts/debug/alliedvision_throughput.py --out /mnt/ssd/tp --limit 450 --zerocopy --writers 3 --buffers 32

--out omitted: frames are received and dropped (tests the USB link alone).
--out DIR: frames go to DIR/stack_<limit>.raw (pre-sized; frame n at offset
n * frame_bytes) plus DIR/stack_<limit>.csv (slot, id, camera ts ns, host ns).
The raw file is deleted afterwards unless --keep.

Saving paths:
  default     the callback copies the frame (as_numpy_ndarray().copy()), gives
              the buffer straight back, and the writers write the copy.
  --zerocopy  the callback only queues the frame; a writer writes straight
              from the camera's buffer and gives it back afterwards. Needs
              more --buffers, since buffers are held while they are written.
  --writers N N writer threads (os.pwrite releases the GIL).
  --sync-mb M every M MB written: fdatasync + fadvise(DONTNEED), so unwritten
              pages do not pile up in the shared RAM. 0 = off.

Needs GENICAM_GENTL64_PATH (a login shell sets it once Vimba X is installed).
"""
import argparse
import json
import os
import queue
import threading
import time

import vmbpy


def pct(xs, p):
	if not xs:
		return None
	xs = sorted(xs)
	return round(xs[min(len(xs) - 1, int(p / 100 * len(xs)))] * 1e3, 2)


def main():
	ap = argparse.ArgumentParser()
	ap.add_argument("--seconds", type=float, default=10)
	ap.add_argument("--limit", type=float, default=380, help="DeviceLinkThroughputLimit, MB/s")
	ap.add_argument("--pixfmt", default="Mono8")
	ap.add_argument("--exposure-us", type=float, default=5000)
	ap.add_argument("--buffers", type=int, default=16)
	ap.add_argument("--queue", type=int, default=24, help="frames held for the writers (copy mode)")
	ap.add_argument("--out", default=None)
	ap.add_argument("--zerocopy", action="store_true")
	ap.add_argument("--writers", type=int, default=1)
	ap.add_argument("--sync-mb", type=float, default=0)
	ap.add_argument("--keep", action="store_true")
	a = ap.parse_args()

	## zero-copy holds camera buffers while they wait: keep a few for the camera
	qsize = max(1, a.buffers - 4) if a.zerocopy else a.queue
	q = queue.Queue(maxsize=qsize)
	st = {"complete": 0, "incomplete": 0, "queue_drops": 0, "ids": [], "copy_s": []}
	lock = threading.Lock()
	wr = {"frames": 0, "bytes": 0, "write_s": [], "sync_s": [], "slot": 0, "since_sync": 0}

	def handler(cam, stream, frame):
		requeue = True
		try:
			if frame.get_status() != vmbpy.FrameStatus.Complete:
				st["incomplete"] += 1
				return
			st["complete"] += 1
			st["ids"].append(frame.get_id())
			if not a.out:
				return
			meta = (frame.get_id(), frame.get_timestamp(), time.time_ns())
			if a.zerocopy:
				try:
					q.put_nowait((meta, frame, cam))
					requeue = False                    # a writer gives it back
				except queue.Full:
					st["queue_drops"] += 1
			else:
				t = time.perf_counter()
				arr = frame.as_numpy_ndarray().copy()
				st["copy_s"].append(time.perf_counter() - t)
				try:
					q.put_nowait((meta, arr, None))
				except queue.Full:
					st["queue_drops"] += 1
		finally:
			if requeue:
				cam.queue_frame(frame)

	def writer(fd, frame_bytes, csv_rows):
		while True:
			item = q.get()
			if item is None:
				return
			meta, payload, cam = item
			with lock:
				slot = wr["slot"]
				wr["slot"] += 1
			buf = payload.as_numpy_ndarray() if cam is not None else payload
			t = time.perf_counter()
			try:
				os.pwrite(fd, memoryview(buf).cast("B"), slot * frame_bytes)
			finally:
				if cam is not None:
					cam.queue_frame(payload)
			dt = time.perf_counter() - t
			csv_rows.append((slot, *meta))
			do_sync = False
			with lock:
				wr["frames"] += 1
				wr["bytes"] += frame_bytes
				wr["write_s"].append(dt)
				wr["since_sync"] += frame_bytes
				if a.sync_mb and wr["since_sync"] >= a.sync_mb * 1e6:
					wr["since_sync"] = 0
					do_sync = True
			if do_sync:
				t = time.perf_counter()
				os.fdatasync(fd)
				os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
				wr["sync_s"].append(time.perf_counter() - t)

	with vmbpy.VmbSystem.get_instance() as vmb:
		cam = vmb.get_all_cameras()[0]
		with cam:
			f = cam.get_feature_by_name
			cam.set_pixel_format(getattr(vmbpy.PixelFormat, a.pixfmt))
			f("ExposureAuto").set("Off")
			f("ExposureTime").set(a.exposure_us)
			f("AcquisitionFrameRateEnable").set(False)
			f("DeviceLinkThroughputLimitMode").set("On")
			lim = f("DeviceLinkThroughputLimit")
			lo, hi = lim.get_range()
			lim.set(int(min(max(a.limit * 1e6, lo), hi)))
			width, height = f("Width").get(), f("Height").get()
			frame_bytes = width * height * (1 if a.pixfmt == "Mono8" else 2)
			max_fps = f("AcquisitionFrameRate").get()
			info = {
				"model": cam.get_model(), "serial": cam.get_serial(), "pixfmt": a.pixfmt,
				"width": width, "height": height,
				"limit_MBps": lim.get() / 1e6, "camera_max_fps": round(max_fps, 2),
				"buffers": a.buffers, "out": a.out, "zerocopy": a.zerocopy,
				"writers": a.writers, "sync_mb": a.sync_mb,
			}

			threads, csv_rows, fd = [], [], None
			if a.out:
				os.makedirs(a.out, exist_ok=True)
				stem = os.path.join(a.out, f"stack_{int(a.limit)}")
				raw_path = stem + ".raw"
				fd = os.open(raw_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
				max_frames = int(max_fps * a.seconds * 1.2) + 8
				os.posix_fallocate(fd, 0, max_frames * frame_bytes)
				for _ in range(a.writers):
					t = threading.Thread(target=writer, args=(fd, frame_bytes, csv_rows), daemon=True)
					t.start()
					threads.append(t)

			t0 = time.perf_counter()
			cam.start_streaming(handler, buffer_count=a.buffers)
			time.sleep(a.seconds)
			cam.stop_streaming()
			dt = time.perf_counter() - t0
			## with zero-copy the writers still hold camera buffers: drain them
			## while the camera is still open
			if a.out:
				for _ in threads:
					q.put(None)
				for t in threads:
					t.join()
			drain_s = time.perf_counter() - t0 - dt

	ids = st["ids"]
	gaps = sum(b - a_ - 1 for a_, b in zip(ids, ids[1:]) if b - a_ > 1)
	res = dict(info, seconds=round(dt, 2), complete=st["complete"], incomplete=st["incomplete"],
			   missing_ids=gaps, queue_drops=st["queue_drops"],
			   fps=round(st["complete"] / dt, 2),
			   link_MBps=round(st["complete"] * frame_bytes / 1e6 / dt, 1))
	if a.out:
		t = time.perf_counter()
		os.ftruncate(fd, wr["slot"] * frame_bytes)
		os.fsync(fd)
		os.close(fd)
		final_sync_s = time.perf_counter() - t
		with open(stem + ".csv", "w") as c:
			c.write("slot,frame_id,camera_ts_ns,host_ns\n")
			for row in sorted(csv_rows):
				c.write(",".join(map(str, row)) + "\n")
		saved_MBps = wr["bytes"] / 1e6 / dt
		res.update(written_frames=wr["frames"], saved_MBps=round(saved_MBps, 1),
				   drain_after_stop_s=round(drain_s, 2), final_fsync_s=round(final_sync_s, 2),
				   copy_ms_p50=pct(st["copy_s"], 50), copy_ms_p95=pct(st["copy_s"], 95),
				   write_ms_p50=pct(wr["write_s"], 50), write_ms_p95=pct(wr["write_s"], 95),
				   sync_ms_p95=pct(wr["sync_s"], 95), syncs=len(wr["sync_s"]))
		if not a.keep:
			os.remove(raw_path)
	print(json.dumps(res))


if __name__ == "__main__":
	main()
