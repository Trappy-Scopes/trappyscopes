
import glob
import numpy as np
import os
from skimage import draw, morphology
from skimage.measure import centroid
from matplotlib.gridspec import GridSpec
from rich.panel import Panel

from scripts.alignmenttools.__alignmentfuncs__ import *
from scripts.alignmenttools.trapfit import detect_trap

SAMPLE_IMAGE_PATH = os.path.join(os.path.dirname(__file__), "scripts", "alignmenttools", "sample_frame.png")

global calib_image
calib_image = None


from core.utilities.fim import fim

def create_calib_exp():
	global exp
	exp = Experiment.Construct(["frame_alignment", "calibration"])

def take_calib_image():
	global scope
	scope.cam.read("img", "calib_image.png", tsec=3, show_preview=True)
	print(f"Calibration image taken: \"calib_image.png\"")

def take_blank_image():
	"""Image the device before trapping, without cells: alignment/blank.png. A repeat (e.g. after
	purging bubbles) becomes blank_2.png, blank_3.png... AI generated (Claude), 2026-12."""
	global scope
	os.makedirs("alignment", exist_ok=True)
	filename, n = "alignment/blank.png", 1
	while os.path.exists(filename):
		n += 1
		filename = f"alignment/blank_{n}.png"
	scope.cam.read("img", filename, tsec=1, show_preview=False)
	print(f"Blank image taken: \"{filename}\"")
	return filename

def load_calib_image(path=SAMPLE_IMAGE_PATH, channel_no=0):
	from PIL import Image
	calib_path = "calib_image.png"
	if os.path.exists(calib_path):
		return np.array(Image.open(calib_path))[:,:,channel_no]
	else:
		return np.array(Image.open(path))

def view_all(filenames=None):
	"""View the alignment images, and the blank images if there are any, using fim."""
	if filenames is None:
		plots = ["centroids_plot", "trap_fit_rays", "trap_wall_profile", "intensity_homogeneity", "contrast_histogram"]
		filenames = [f"alignment/{plot}.png" for plot in plots] + sorted(glob.glob("alignment/blank*.png"))
	fim([filename for filename in filenames if os.path.exists(filename)])


def start_alignment(path=SAMPLE_IMAGE_PATH, show=False):
	global scope
	
	take_calib_image()
	calib_image = load_calib_image(path=path)

	print("Beginning frame alignement tests")

	print("Step 1: Trap detection")
	## AI generated (Claude), 2026-12: trackyscope's trap fit (Hough circle, then 720 rays to the
	## wall) instead of edge segmentation.
	trap = detect_trap(calib_image)
	xc, yc, reff = trap.xc, trap.yc, trap.r
	print(f"Trap: centre ({xc:.1f}, {yc:.1f}) px, radius {reff:.1f} px, "
		  f"fit rms {trap.fit_rms:.2f} px, wall found on {trap.fit_coverage*100:.0f}% of the rays")
	clipped = clipped_sides(calib_image.shape, trap)
	if clipped:
		sides = ", ".join(f"{side} ({percent:.0f}% of the wall)" for side, percent in clipped.items())
		print(Panel(f"FOV CLIPPED: the trap wall is outside the image at the {sides}.\n"
					"Centre the trap, then repeat start_alignment().", title="Trap fit", style="white on red"))
	fig = trap_rays_plot(calib_image, trap, clipped)
	os.makedirs("alignment", exist_ok=True)
	print("Emitting: trap_fit_rays.png")
	fig.savefig("alignment/trap_fit_rays.png")

	fig, ax = plt.subplots(figsize=(10, 10))
	ax.imshow(calib_image, origin="lower", cmap="gist_gray")
	theta = np.linspace(0, 2*np.pi, len(trap.wall_profile), endpoint=False)
	ax.plot(xc + trap.wall_profile*np.cos(theta), yc + trap.wall_profile*np.sin(theta),
			color="red", linewidth=0.8, label="Trap wall")
	ax.set_title(f"Trap radius: {reff:.1f} px ({trap.wall_profile.min():.1f} to {trap.wall_profile.max():.1f}); "
				 f"fit rms: {trap.fit_rms:.2f} px; rays used: {trap.fit_coverage*100:.0f}%"
				 + (f"\nFOV CLIPPED: {', '.join(clipped)}" if clipped else ""), color="red" if clipped else "black")
	center_dev_x = np.abs(xc - calib_image.shape[1]/2)
	center_dev_y = np.abs(yc - calib_image.shape[0]/2)

	magnification = define_magnification(reff)
	ax.scatter([xc], [yc], marker="x", label="Trap center", color="red")
	ax.scatter([calib_image.shape[1]/2], [calib_image.shape[0]/2], marker="x", label="FOV center", color="blue")
	
	_, intensity_centroid = image_centroid(calib_image)
	ax.scatter([intensity_centroid[1]], [intensity_centroid[0]], marker="x", label="Intensity center", color="yellow")
	
	## Add the deviation circle
	deviation_threshold = 50
	dev_circle = plt.Circle((int(calib_image.shape[1]/2), int(calib_image.shape[0]/2)), deviation_threshold, color='blue', fill=False)
	ax.add_patch(dev_circle)

	ax.legend(loc='upper right')
	fig.suptitle(fr"""Trap centring errors: $\Delta_x$:{center_dev_x:.1f}; $\Delta_y$:{center_dev_y:.1f}
		Magnification:{magnification:.2f}X;
		Centering-threshold-radius: {deviation_threshold}px""")
	scope.optics["magnification"] = magnification
	scope.optics["trap_fit"] = {**trap.as_dict(), "fov_clipped": clipped}      ## centre, radius, fit quality; px
	print(f"Magnification: {magnification:.2f}X")
	print("Emitting: centroids_plot.png")
	os.makedirs("alignment", exist_ok=True)
	fig.savefig("alignment/centroids_plot.png")
	if show:
		fig.show()
	## Add scope information


	print("Step 2: Trap wall all the way round: shape and sharpness")
	fig = trap_wall_plot(calib_image, trap)
	print("Emitting: trap_wall_profile.png")
	fig.savefig("alignment/trap_wall_profile.png")
	if show:
		fig.show()
	## Update information in the scope settings


	print("Step 3: Intensity centroid and illumination homogeneity")
	fig, centroid_ = image_centroid(calib_image, reff=int(reff))
	print("Emitting: intensity_homogeneity.png")
	fig.savefig("alignment/intensity_homogeneity.png")
	if show:
		fig.show()

	print("Step 4: Intensity histograms and contrast")
	fig = contrast_histogram(calib_image, bins=256, lower_percentile_threshold=1.0)
	print("Emitting: contrast_histogram.png")
	fig.savefig("alignment/contrast_histogram.png")
	if show:
		fig.show()



if __name__ == "__main__":
	print("Please take the calibration image using: take_calib_image()")
	print("Then load the image using: `calib_image = load_calib_image()`")
	print("It is recommended to create a Calibration experiment using: create_calib_exp()")
	print("Image the blank device (no cells) using: take_blank_image()")
	print("Start alignment using: start_alignment()")
	print("Use `view_all()` to view all images in fim.")

