"""
AI Generated (Claude, Anthropic), 2026-12-02 -- Allied Vision (Vimba X /
vmbpy) throughput test, independent of the trappyscopes camera driver.

Streams for N seconds at a given DeviceLinkThroughputLimit and reports what
arrived: frames, fps, incomplete frames, gaps in frame IDs (frames lost on the
way), queue drops (frames the writer could not keep up with) and write speed.

    python scripts/debug/alliedvision_throughput.py --seconds 10 --limit 380
    python scripts/debug/alliedvision_throughput.py --out /mnt/ssd/tp --limit 380
    python scripts/debug/alliedvision_throughput.py --out /dev/shm/tp --seconds 4

--out omitted: frames are received and dropped (tests the USB link alone).
--out DIR: frames are appended raw to DIR/stack_<limit>.raw by a writer thread,
with DIR/stack_<limit>.csv (id, camera ts ns, host ns). The raw file is deleted
afterwards unless --keep.

Needs GENICAM_GENTL64_PATH (a login shell sets it once Vimba X is installed).
"""
import argparse
import json
import os
import queue
import threading
import time

import vmbpy


def main():
	ap = argparse.ArgumentParser()
	ap.add_argument("--seconds", type=float, default=10)
	ap.add_argument("--limit", type=float, default=380, help="DeviceLinkThroughputLimit, MB/s")
	ap.add_argument("--pixfmt", default="Mono8")
	ap.add_argument("--exposure-us", type=float, default=5000)
	ap.add_argument("--buffers", type=int, default=16)
	ap.add_argument("--queue", type=int, default=24, help="frames held for the writer")
	ap.add_argument("--out", default=None)
	ap.add_argument("--keep", action="store_true")
	a = ap.parse_args()

	q = queue.Queue(maxsize=a.queue)
	st = {"complete": 0, "incomplete": 0, "queue_drops": 0, "ids": []}

	def handler(cam, stream, frame):
		try:
			if frame.get_status() == vmbpy.FrameStatus.Complete:
				st["complete"] += 1
				st["ids"].append(frame.get_id())
				if a.out:
					try:
						q.put_nowait((frame.get_id(), frame.get_timestamp(), time.time_ns(),
									  frame.as_numpy_ndarray().copy()))
					except queue.Full:
						st["queue_drops"] += 1
			else:
				st["incomplete"] += 1
		finally:
			cam.queue_frame(frame)          # always last, always

	written = {"frames": 0, "bytes": 0, "seconds": 0.0}

	def writer(raw_path, csv_path):
		t0 = time.perf_counter()
		with open(raw_path, "wb") as raw, open(csv_path, "w") as csv:
			csv.write("frame_id,camera_ts_ns,host_ns\n")
			while True:
				item = q.get()
				if item is None:
					break
				fid, cts, hts, arr = item
				raw.write(arr.data)
				csv.write(f"{fid},{cts},{hts}\n")
				written["frames"] += 1
				written["bytes"] += arr.nbytes
			raw.flush()
			os.fsync(raw.fileno())
		written["seconds"] = time.perf_counter() - t0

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
			info = {
				"model": cam.get_model(), "serial": cam.get_serial(),
				"pixfmt": str(cam.get_pixel_format()),
				"width": f("Width").get(), "height": f("Height").get(),
				"limit_MBps": lim.get() / 1e6, "limit_range_MBps": [lo / 1e6, hi / 1e6],
				"exposure_us": f("ExposureTime").get(),
				"camera_max_fps": round(f("AcquisitionFrameRate").get(), 2),
				"buffers": a.buffers, "out": a.out,
			}

			wt = None
			if a.out:
				os.makedirs(a.out, exist_ok=True)
				stem = os.path.join(a.out, f"stack_{int(a.limit)}")
				raw_path, csv_path = stem + ".raw", stem + ".csv"
				wt = threading.Thread(target=writer, args=(raw_path, csv_path), daemon=True)
				wt.start()

			t0 = time.perf_counter()
			cam.start_streaming(handler, buffer_count=a.buffers)
			time.sleep(a.seconds)
			cam.stop_streaming()
			dt = time.perf_counter() - t0

	if wt:
		q.put(None)
		wt.join()

	ids = st["ids"]
	gaps = sum(b - a_ - 1 for a_, b in zip(ids, ids[1:]) if b - a_ > 1)
	frame_mb = info["width"] * info["height"] * (1 if a.pixfmt == "Mono8" else 2) / 1e6
	res = dict(info, seconds=round(dt, 2), complete=st["complete"], incomplete=st["incomplete"],
			   missing_ids=gaps, queue_drops=st["queue_drops"],
			   fps=round(st["complete"] / dt, 2), link_MBps=round(st["complete"] * frame_mb / dt, 1))
	if a.out:
		res.update(written_frames=written["frames"],
				   write_MBps=round(written["bytes"] / 1e6 / max(written["seconds"], 1e-9), 1))
		if not a.keep:
			os.remove(raw_path)
	print(json.dumps(res))


if __name__ == "__main__":
	main()
